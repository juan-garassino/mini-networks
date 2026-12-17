"""Engram trainer — TransformerTrainer with an EngramLM build and memory evidence."""
from __future__ import annotations

import torch
import torch.nn.functional as F
from torch.utils.data import DataLoader

from mini_networks.core.config import BaseConfig
from mini_networks.core.logging.logger import Logger
from mini_networks.models.engram.config import EngramConfig
from mini_networks.models.engram.model import EngramLM
from mini_networks.models.transformer.trainer import (
    TransformerTrainer,
    make_transformer_dataloader,
    with_bpc,
)

make_engram_dataloader = make_transformer_dataloader


def canonical_ids(tokenizer, vocab_size: int) -> torch.Tensor:
    """token id -> canonical id: tokens equal after lowercasing and turning
    every whitespace character into a space share the id of the first one."""
    first: dict[str | bytes, int] = {}
    canon = []
    for i in range(vocab_size):
        text = _token_text(tokenizer, i)
        key = text if isinstance(text, bytes) else "".join(" " if c.isspace() else c for c in text.lower())
        canon.append(first.setdefault(key, i))
    return torch.tensor(canon, dtype=torch.long)


def _token_text(tokenizer, i: int) -> str | bytes:
    """A token's text. A BPE token that is only part of a UTF-8 character has
    no text: it is returned as its bytes, so it folds with nothing."""
    raw = getattr(tokenizer, "vocab", {}).get(i)
    if raw is None:
        return tokenizer.decode([i])
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw


class EngramTrainer(TransformerTrainer):
    """Inherits the training loop, the plain CE objective, infer and load_checkpoint."""

    def _build(self, config: EngramConfig) -> EngramLM:  # type: ignore[override]
        model = EngramLM(
            vocab_size=config.vocab_size,
            d_model=config.d_model,
            n_heads=config.n_heads,
            n_layers=config.n_layers,
            d_ff=config.d_ff,
            seq_len=config.seq_len,
            dropout=config.dropout,
            memory_layers=tuple(config.memory_layers),
            ngram_orders=tuple(config.ngram_orders),
            hash_heads=config.hash_heads,
            table_sizes=tuple(config.table_sizes),
            hash_seed=config.hash_seed,
        )
        # train() sets the tokenizer before building; load_checkpoint restores
        # the folding from the saved `memory.canon` buffer instead.
        if self.tokenizer is not None:
            model.memory.canon.copy_(canonical_ids(self.tokenizer, config.vocab_size))
        return model.to(config.device)

    def evaluate(self, config: BaseConfig, dataloader: DataLoader, logger: Logger) -> dict:
        """eval_loss (the gate metric), the same loss with the memory unplugged,
        and the mean gate opening."""
        assert isinstance(config, EngramConfig)
        ds = dataloader.dataset
        vocab_size = ds.vocab_size if hasattr(ds, "vocab_size") else config.vocab_size
        if self.model is None:
            self.model = self._build(config.model_copy(update={"vocab_size": vocab_size}))
        model = self.model
        model.eval()

        with_memory = without = gate = 0.0
        try:
            with torch.no_grad():
                for x, y in dataloader:
                    x, y = x.to(config.device), y.to(config.device)
                    model.memory_enabled = True
                    logits, _ = model(x)
                    with_memory += F.cross_entropy(logits.view(-1, vocab_size), y.view(-1)).item()
                    gate += model.last_gate_mean.item()
                    model.memory_enabled = False
                    logits, _ = model(x)
                    without += F.cross_entropy(logits.view(-1, vocab_size), y.view(-1)).item()
        finally:
            model.memory_enabled = True
        n = max(1, len(dataloader))
        return with_bpc({
            "eval_loss": with_memory / n,
            "eval_loss_no_memory": without / n,
            "gate_mean": gate / n,
        }, ds)
