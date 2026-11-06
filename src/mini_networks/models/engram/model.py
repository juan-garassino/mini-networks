"""Mini Engram: a transformer with a hashed n-gram memory ahead of attention.

Key idea (Conditional Memory via Scalable Lookup, DeepSeek, arXiv 2601.07372):
a model spends early depth rebuilding static facts about multi-token sequences.
Give it a lookup instead. Every suffix n-gram is hashed to a row of a learned
table, the rows are gated by the current hidden state, and the result joins the
residual stream before attention runs. Computation handles what depends on
context; memory handles what doesn't. It is not a vector database: the index is
a fixed hash (O(1), no nearest-neighbour search), and only the rows are learned,
by ordinary backprop.

Key equations:
  Suffix n-gram  g_{t,n} = (x_{t-n+1}, ..., x_t)
  Multi-head     e_t = concat over n, k of E_{n,k}[phi_{n,k}(g_{t,n})]     (Eqs 1-2)
  Gate           a_t = sigma(RMSNorm(h_t)' RMSNorm(W_K e_t) / sqrt(d)),
                 v_t = a_t W_V e_t                                         (Eqs 3-4)
  Causal conv    Y = SiLU(Conv1D(RMSNorm(V))) + V, zero-init conv          (Eq 5)
  Residual       H <- H + Y, then the usual attention and FFN

Deliberately simplified vs the paper: no tokenizer compression (it merges
subword variants, and a char vocabulary has none worth merging); one Engram
layer and one branch, so no per-branch W_K and no mHC; no MoE, so the paper's
U-shaped MoE-vs-memory trade (best near 20-25% of the sparse budget) isn't
reproduced; the sharding and prefetch machinery is what makes 100B-parameter
tables practical and has no job here. The paper reports no char-level results,
and a char n-gram is a much weaker fact than a multi-token entity, so a small
gain here is an honest outcome: `use_engram=False` is the control.
"""
from __future__ import annotations

import math

import torch
import torch.nn as nn
import torch.nn.functional as F

from mini_networks.core.blocks.norm import RMSNorm
from mini_networks.models.transformer.model import TransformerLM

_BASE = 257  # one more than any byte id, so a padded (empty) slot can't alias a real token


class EngramMemory(nn.Module):
    """Learned n-gram tables behind a fixed hash, gated by the hidden state."""

    def __init__(
        self,
        d_model: int,
        orders: list[int],
        tables: list[int],
        heads: int = 2,
        dim: int = 16,
        kernel: int = 4,
    ):
        super().__init__()
        self.orders, self.heads = list(orders), heads
        self.sizes = [m for m in tables for _ in range(heads)]
        self.rows = nn.ModuleList([nn.Embedding(m, dim) for m in self.sizes])
        # phi_{n,k}: odd multipliers, kept in the checkpoint so a reload hashes the same way
        seed = torch.Generator().manual_seed(0)
        self.register_buffer("multipliers", torch.randint(1 << 15, 1 << 30, (len(self.rows),), generator=seed) * 2 + 1)
        width = dim * len(self.rows)
        self.w_k = nn.Linear(width, d_model, bias=False)
        self.w_v = nn.Linear(width, d_model, bias=False)
        self.norm_h = RMSNorm(d_model)
        self.norm_k = RMSNorm(d_model)
        self.norm_v = RMSNorm(d_model)
        self.d_model = d_model
        self.pad = (kernel - 1) * max(orders)
        self.conv = nn.Conv1d(d_model, d_model, kernel, padding=self.pad, dilation=max(orders), groups=d_model)
        nn.init.zeros_(self.conv.weight)  # starts as the gated lookup alone
        nn.init.zeros_(self.conv.bias)
        self.last_gate = 0.0

    def indices(self, tokens: torch.Tensor) -> list[torch.Tensor]:
        """Table row per position, per order and head. Deterministic: only the rows learn."""
        out = []
        for i, order in enumerate(self.orders):
            code = tokens + 1
            for back in range(1, order):
                code = code * _BASE + F.pad(tokens[:, :-back] + 1, (back, 0)) if back < tokens.shape[1] else code * _BASE
            for head in range(self.heads):
                slot = i * self.heads + head
                out.append(((code * self.multipliers[slot]) ^ (code // 128)) % self.sizes[slot])
        return out

    def forward(self, tokens: torch.Tensor, hidden: torch.Tensor) -> torch.Tensor:
        e = torch.cat([row(ix) for row, ix in zip(self.rows, self.indices(tokens))], dim=-1)
        k = self.w_k(e)
        gate = torch.sigmoid((self.norm_h(hidden) * self.norm_k(k)).sum(-1, keepdim=True) / math.sqrt(self.d_model))
        self.last_gate = float(gate.detach().mean())
        v = gate * self.w_v(e)
        T = tokens.shape[1]
        return F.silu(self.conv(self.norm_v(v).transpose(1, 2))[:, :, :T].transpose(1, 2)) + v


class EngramLM(TransformerLM):
    """TransformerLM with the memory added to one early block's input."""

    def __init__(
        self,
        vocab_size: int,
        d_model: int = 128,
        n_heads: int = 4,
        n_layers: int = 4,
        d_ff: int = 256,
        seq_len: int = 128,
        dropout: float = 0.1,
        use_engram: bool = True,
        engram_layer: int = 1,
        engram_orders: list[int] | None = None,
        engram_tables: list[int] | None = None,
        engram_heads: int = 2,
        engram_dim: int = 16,
    ):
        super().__init__(vocab_size, d_model, n_heads, n_layers, d_ff, seq_len, dropout)
        self.engram_layer = engram_layer
        self.engram = (
            EngramMemory(d_model, engram_orders or [2, 3], engram_tables or [1021, 4093], engram_heads, engram_dim)
            if use_engram else None
        )

    def forward(self, tokens: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """Returns (logits [B, T, V], total_aux_loss scalar)."""
        positions = torch.arange(tokens.shape[1], device=tokens.device).unsqueeze(0)
        x = self.token_embed(tokens) + self.pos_embed(positions)
        total_aux = torch.tensor(0.0, device=tokens.device)
        for i, block in enumerate(self.blocks):
            if self.engram is not None and i == self.engram_layer:
                x = x + self.engram(tokens, x)
            x, aux = block(x)
            total_aux = total_aux + aux
        return self.lm_head(self.norm(x)), total_aux
