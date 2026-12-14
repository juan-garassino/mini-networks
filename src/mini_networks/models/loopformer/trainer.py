"""LoopFormer trainer — TransformerTrainer with the shortcut-consistency objective."""
from __future__ import annotations

from typing import Any

import torch
import torch.nn.functional as F
from torch.utils.data import DataLoader

from mini_networks.core.config import BaseConfig
from mini_networks.core.logging.logger import Logger
from mini_networks.models.loopformer.config import LoopformerConfig
from mini_networks.models.loopformer.model import (
    LoopFormerLM,
    sample_short_schedule,
    uniform_schedule,
)
from mini_networks.models.transformer.trainer import (
    TransformerTrainer,
    make_transformer_dataloader,
    with_bpc,
)

make_loopformer_dataloader = make_transformer_dataloader


class LoopformerTrainer(TransformerTrainer):
    """Inherits the training loop, infer and load_checkpoint; changes the loss."""

    def __init__(self):
        super().__init__()
        self.config: LoopformerConfig | None = None

    def _build(self, config: LoopformerConfig) -> LoopFormerLM:  # type: ignore[override]
        self.config = config
        return LoopFormerLM(
            vocab_size=config.vocab_size,
            d_model=config.d_model,
            n_heads=config.n_heads,
            n_shared=config.n_layers,
            max_loops=config.max_loops,
            d_ff=config.d_ff,
            seq_len=config.seq_len,
            dropout=config.dropout,
            time_freq_dim=config.time_freq_dim,
            n_prelude=config.n_prelude,
            n_coda=config.n_coda,
        ).to(config.device)

    def _loss(self, model: LoopFormerLM, x: torch.Tensor, y: torch.Tensor, vocab_size: int):
        """The whole method: run the full trajectory and one random short one on
        the same batch; the short one must predict the text AND land where the
        full one landed."""
        assert self.config is not None
        logits_full, h_full = model.run(x, uniform_schedule(model.max_loops))
        logits_short, h_short = model.run(x, sample_short_schedule(model.max_loops))

        ce_full = F.cross_entropy(logits_full.view(-1, vocab_size), y.view(-1))
        ce_short = F.cross_entropy(logits_short.view(-1, vocab_size), y.view(-1))
        consistency = F.mse_loss(h_short, h_full.detach())

        loss = (
            ce_full
            + self.config.short_ce_weight * ce_short
            + self.config.consistency_weight * consistency
        )
        return loss, {
            "ce_full": ce_full.item(),
            "ce_short": ce_short.item(),
            "consistency": consistency.item(),
        }

    def evaluate(self, config: BaseConfig, dataloader: DataLoader, logger: Logger) -> dict:
        """eval_loss at full depth (the gate metric) plus eval_loss_m<M> at each
        smaller budget — the elastic-depth curve."""
        assert isinstance(config, LoopformerConfig)
        ds = dataloader.dataset
        vocab_size = ds.vocab_size if hasattr(ds, "vocab_size") else config.vocab_size
        if self.model is None:
            self.model = self._build(config.model_copy(update={"vocab_size": vocab_size}))
        model = self.model
        model.eval()

        budgets = [m for m in config.eval_budgets if m <= model.max_loops]
        if model.max_loops not in budgets:
            budgets.append(model.max_loops)
        totals = {m: 0.0 for m in budgets}
        with torch.no_grad():
            for x, y in dataloader:
                x, y = x.to(config.device), y.to(config.device)
                for m in budgets:
                    logits, _ = model(x, loops=m)
                    totals[m] += F.cross_entropy(logits.view(-1, vocab_size), y.view(-1)).item()
        n = max(1, len(dataloader))
        metrics = {f"eval_loss_m{m}": totals[m] / n for m in budgets}
        metrics["eval_loss"] = totals[model.max_loops] / n
        return with_bpc(metrics, ds)

    def infer(self, config: BaseConfig, inputs: Any) -> Any:
        """Same as the transformer's infer, plus an optional {"loops": M} budget."""
        if self.model is not None and isinstance(inputs, dict) and inputs.get("loops"):
            self.model.inference_loops = int(inputs["loops"])
        try:
            return super().infer(config, inputs)
        finally:
            if self.model is not None:
                self.model.inference_loops = None
