"""Engram trainer: TransformerTrainer with an EngramLM build and faster table rows."""
from __future__ import annotations

import torch

from mini_networks.core.config import BaseConfig
from mini_networks.core.logging.logger import Logger
from mini_networks.models.engram.config import EngramConfig
from mini_networks.models.engram.model import EngramLM
from mini_networks.models.transformer.trainer import (
    TransformerTrainer,
    make_transformer_dataloader,
)

make_engram_dataloader = make_transformer_dataloader


class EngramTrainer(TransformerTrainer):
    """Inherits train/infer/load_checkpoint; evaluate also reports how open the gate is."""

    def _build(self, config: EngramConfig) -> EngramLM:  # type: ignore[override]
        return EngramLM(
            vocab_size=config.vocab_size,
            d_model=config.d_model,
            n_heads=config.n_heads,
            n_layers=config.n_layers,
            d_ff=config.d_ff,
            seq_len=config.seq_len,
            dropout=config.dropout,
            use_engram=config.use_engram,
            engram_layer=config.engram_layer,
            engram_orders=config.engram_orders,
            engram_tables=config.engram_tables,
            engram_heads=config.engram_heads,
            engram_dim=config.engram_dim,
        ).to(config.device)

    def _optimizer(self, model: EngramLM, config: EngramConfig) -> torch.optim.Optimizer:  # type: ignore[override]
        if model.engram is None:
            return super()._optimizer(model, config)
        rows = list(model.engram.rows.parameters())
        ids = {id(p) for p in rows}
        return torch.optim.AdamW([
            {"params": [p for p in model.parameters() if id(p) not in ids]},
            {"params": rows, "lr": config.learning_rate * config.engram_lr_scale, "weight_decay": 0.0},
        ], lr=config.learning_rate)

    def evaluate(self, config: BaseConfig, dataloader, logger: Logger) -> dict:
        metrics = super().evaluate(config, dataloader, logger)
        if self.model.engram is not None:
            metrics["gate_open"] = self.model.engram.last_gate
        return metrics
