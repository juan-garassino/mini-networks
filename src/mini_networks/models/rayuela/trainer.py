"""Rayuela trainer — LoopformerTrainer with a RayuelaLM build and two more readings."""
from __future__ import annotations

import torch
import torch.nn.functional as F
from torch.utils.data import DataLoader

from mini_networks.core.config import BaseConfig
from mini_networks.core.logging.logger import Logger
from mini_networks.models.engram.trainer import canonical_ids
from mini_networks.models.loopformer.trainer import LoopformerTrainer
from mini_networks.models.rayuela.config import RayuelaConfig
from mini_networks.models.rayuela.model import RayuelaLM
from mini_networks.models.transformer.trainer import make_transformer_dataloader

make_rayuela_dataloader = make_transformer_dataloader


class RayuelaTrainer(LoopformerTrainer):
    """Inherits LoopFormer's three-term objective unchanged."""

    def _build(self, config: RayuelaConfig) -> RayuelaLM:  # type: ignore[override]
        self.config = config
        model = RayuelaLM(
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
            use_memory=config.use_memory,
            use_experts=config.use_experts,
            num_experts=config.num_experts,
            expert_top_k=config.expert_top_k,
            expert_d_ff=config.expert_d_ff,
            ngram_orders=tuple(config.ngram_orders),
            hash_heads=config.hash_heads,
            table_sizes=tuple(config.table_sizes),
            hash_seed=config.hash_seed,
        )
        # as in engram: train() has the tokenizer; load_checkpoint restores the buffer
        if model.memory is not None and self.tokenizer is not None:
            model.memory.canon.copy_(canonical_ids(self.tokenizer, config.vocab_size))
        return model.to(config.device)

    def evaluate(self, config: BaseConfig, dataloader: DataLoader, logger: Logger) -> dict:
        """LoopFormer's elastic-depth curve, plus eval_loss_no_memory and gate_mean
        (when the memory is on) and route_switch_rate (when the experts are on)."""
        metrics = super().evaluate(config, dataloader, logger)
        model = self.model
        vocab_size = model.token_embed.num_embeddings
        no_memory = gate = switch = 0.0
        try:
            with torch.no_grad():
                for x, y in dataloader:
                    x, y = x.to(config.device), y.to(config.device)
                    if model.memory is not None:
                        model(x)
                        gate += model.last_gate_mean.item()
                        model.memory_enabled = False
                        logits, _ = model(x)
                        no_memory += F.cross_entropy(logits.view(-1, vocab_size), y.view(-1)).item()
                        model.memory_enabled = True
                    if model.blocks[0].experts is not None:
                        switch += model.route_switch_rate(x)
        finally:
            model.memory_enabled = True
        n = max(1, len(dataloader))
        if model.memory is not None:
            metrics["eval_loss_no_memory"] = no_memory / n
            metrics["gate_mean"] = gate / n
        if model.blocks[0].experts is not None:
            metrics["route_switch_rate"] = switch / n
        return metrics
