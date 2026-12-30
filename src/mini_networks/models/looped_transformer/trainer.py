"""Looped transformer trainer: TransformerTrainer with a LoopedLM build and per-pass evaluation."""
from __future__ import annotations

import torch
import torch.nn.functional as F

from mini_networks.core.config import BaseConfig
from mini_networks.core.logging.logger import Logger
from mini_networks.models.looped_transformer.config import LoopedTransformerConfig
from mini_networks.models.looped_transformer.model import LoopedLM
from mini_networks.models.transformer.trainer import (
    TransformerTrainer,
    make_transformer_dataloader,
)

make_looped_transformer_dataloader = make_transformer_dataloader


class LoopedTransformerTrainer(TransformerTrainer):
    """Inherits train/infer/load_checkpoint; evaluate scores every pass."""

    def _build(self, config: LoopedTransformerConfig) -> LoopedLM:  # type: ignore[override]
        return LoopedLM(
            vocab_size=config.vocab_size,
            d_model=config.d_model,
            n_heads=config.n_heads,
            n_layers=config.n_layers,
            d_ff=config.d_ff,
            seq_len=config.seq_len,
            dropout=config.dropout,
            n_loops=config.n_loops,
            loop_loss_weight=config.loop_loss_weight,
        ).to(config.device)

    def evaluate(self, config: BaseConfig, dataloader, logger: Logger) -> dict:
        assert isinstance(config, LoopedTransformerConfig)
        ds = dataloader.dataset
        vocab = ds.vocab_size if hasattr(ds, "vocab_size") else config.vocab_size
        if self.model is None:
            self.model = self._build(config.model_copy(update={"vocab_size": vocab}))
        self.model.eval()
        totals = [0.0] * self.model.n_loops
        with torch.no_grad():
            for x, y in dataloader:
                x, y = x.to(config.device), y.to(config.device)
                for k, logits in enumerate(self.model.passes(x)):
                    totals[k] += F.cross_entropy(logits.view(-1, vocab), y.view(-1)).item()
        losses = [t / max(1, len(dataloader)) for t in totals]
        return {"eval_loss": losses[-1], **{f"eval_loss_loop_{k + 1}": v for k, v in enumerate(losses)}}
