"""Looped transformer v2 trainer: TransformerTrainer with a LoopedLMv2 build, per-pass evaluation and loop budgets."""
from __future__ import annotations

from typing import Any

import torch
import torch.nn.functional as F

from mini_networks.core.config import BaseConfig
from mini_networks.core.logging.logger import Logger
from mini_networks.models.looped_transformer_v2.config import LoopedTransformerV2Config
from mini_networks.models.looped_transformer_v2.model import LoopedLMv2
from mini_networks.models.transformer.trainer import (
    TransformerTrainer,
    make_transformer_dataloader,
    with_bpc,
)

make_looped_transformer_v2_dataloader = make_transformer_dataloader


class LoopedTransformerV2Trainer(TransformerTrainer):
    """Inherits train/load_checkpoint; logs the loss parts, scores every pass, reports what the gates and router do."""

    def _build(self, config: LoopedTransformerV2Config) -> LoopedLMv2:  # type: ignore[override]
        return LoopedLMv2(
            vocab_size=config.vocab_size,
            d_model=config.d_model,
            n_heads=config.n_heads,
            n_layers=config.n_layers,
            d_ff=config.d_ff,
            seq_len=config.seq_len,
            dropout=config.dropout,
            n_loops=config.n_loops,
            loop_loss_weight=config.loop_loss_weight,
            n_prelude=config.n_prelude,
            n_coda=config.n_coda,
            depth_attn=config.depth_attn,
            layers_per_block=config.layers_per_block,
            cross_loop=config.cross_loop,
            gate_rank=config.gate_rank,
            hnet=config.hnet,
            hnet_encoder_layers=config.hnet_encoder_layers,
            hnet_decoder_layers=config.hnet_decoder_layers,
            hnet_target_ratio=config.hnet_target_ratio,
            hnet_ratio_weight=config.hnet_ratio_weight,
        ).to(config.device)

    def _loss(self, model: LoopedLMv2, x: torch.Tensor, y: torch.Tensor, vocab_size: int):  # type: ignore[override]
        logits, aux = model(x)
        ce = F.cross_entropy(logits.view(-1, vocab_size), y.view(-1))
        return ce + aux, {"ce": ce.item(), **model.last_parts}

    def evaluate(self, config: BaseConfig, dataloader, logger: Logger) -> dict:
        """eval_loss after the last trained pass (the gate metric), eval_loss_loop_k after each
        pass and each extra budget, eval_bpc, and the mean gate opening / depth-read entropy / chunk ratio."""
        assert isinstance(config, LoopedTransformerV2Config)
        ds = dataloader.dataset
        vocab = ds.vocab_size if hasattr(ds, "vocab_size") else config.vocab_size
        if self.model is None:
            self.model = self._build(config.model_copy(update={"vocab_size": vocab}))
        model = self.model
        model.eval()
        most = max([model.n_loops, *config.eval_extra_loops])
        totals = [0.0] * most
        diag: dict[str, float] = {}
        with torch.no_grad():
            for x, y in dataloader:
                x, y = x.to(config.device), y.to(config.device)
                for k, logits in enumerate(model.passes(x, loops=most)):
                    totals[k] += F.cross_entropy(logits.view(-1, vocab), y.view(-1)).item()
                model.passes(x)                    # the diagnostics at the trained budget
                for key, value in model.diagnostics().items():
                    diag[key] = diag.get(key, 0.0) + value
        n = max(1, len(dataloader))
        losses = [t / n for t in totals]
        metrics = {
            "eval_loss": losses[model.n_loops - 1],
            **{f"eval_loss_loop_{k + 1}": v for k, v in enumerate(losses)},
            **{key: value / n for key, value in diag.items()},
        }
        return with_bpc(metrics, ds)

    def infer(self, config: BaseConfig, inputs: Any) -> Any:
        """The transformer's infer, plus an optional {"loops": M} budget."""
        if self.model is not None and isinstance(inputs, dict) and inputs.get("loops"):
            self.model.inference_loops = int(inputs["loops"])
        try:
            return super().infer(config, inputs)
        finally:
            if self.model is not None:
                self.model.inference_loops = None
