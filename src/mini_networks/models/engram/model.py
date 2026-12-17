"""Mini Engram — a transformer LM with a hashed n-gram lookup memory.

Faithful mini of Engram (arXiv 2601.07372; in production in DeepSeek
V4.1-Flash, arXiv 2609.19969). The zoo's plain ``TransformerLM`` plus exactly
one thing: before attention in the first blocks, each position looks up the
n-grams that END at it in hashed embedding tables, and a gate computed from the
hidden state decides how much of what came back to add.

    canonical ids  z_t = canon[token_t]          (lowercase, whitespace folded)
    n-gram         g_{t,n} = (z_{t-n+1}, …, z_t)             n in {2, 3}
    K hash heads   i_{t,n,k} = (XOR_j  z_{t-j} * m_{n,k,j})  mod  P_{n,k}
    memory         e_t = concat_{n,k}  E_{n,k}[i_{t,n,k}]
    gate           s_t = <rms(W_K e_t), rms(h_t)> / sqrt(d)
                   s_t <- sign(s_t) * sqrt(|s_t|)
    write          h_t <- h_t + sigmoid(s_t) * W_V e_t

Why the gate exists: a hash table collides, so a slot holds a blend of every
n-gram that landed there. The lookup is context-free; the hidden state is not.
The gate lets context veto a retrieved vector that does not fit.

Deliberately simplified
- Character vocabulary (65 symbols), where a 2-gram is a weak key. The tables
  are kept small on purpose (509 and 1021 slots, prime-sized) so collisions are
  real and the gate has work to do.
- No short convolution after the gate (the production model dropped it).
- One AdamW for everything (the paper trains tables on Adam at 5x LR with no
  weight decay).
- No multi-branch (mHC) hidden state: one gate per position.
- Our choice, not the paper's: the tables are shared by the insertion points;
  each insertion point has its own W_K and W_V.
"""
from __future__ import annotations

import math

import torch
import torch.nn as nn

from mini_networks.models.transformer.model import TransformerLM


def rms(x: torch.Tensor, eps: float = 1e-6) -> torch.Tensor:
    """Parameter-free RMS normalization over the last dimension."""
    return x * torch.rsqrt(x.pow(2).mean(dim=-1, keepdim=True) + eps)


def primes_from(start: int, count: int) -> list[int]:
    """The first ``count`` primes >= start (one table size per hash head)."""
    found: list[int] = []
    n = max(2, start)
    while len(found) < count:
        if all(n % p for p in range(2, int(math.isqrt(n)) + 1)):
            found.append(n)
        n += 1
    return found


class NgramMemory(nn.Module):
    """Hashed n-gram embedding tables: token ids [B, T] -> memory e [B, T, d]."""

    def __init__(
        self,
        vocab_size: int,
        d_model: int,
        orders: tuple[int, ...] = (2, 3),
        hash_heads: int = 4,
        table_sizes: tuple[int, ...] = (509, 1021),
        seed: int = 0,
    ):
        super().__init__()
        if len(orders) != len(table_sizes):
            raise ValueError("one table size per n-gram order")
        n_heads_total = len(orders) * hash_heads
        if d_model % n_heads_total:
            raise ValueError(f"d_model {d_model} must divide by orders x hash_heads = {n_heads_total}")
        self.orders = tuple(orders)
        self.hash_heads = hash_heads

        # token id -> canonical id; identity until the trainer installs the
        # tokenizer's case/whitespace folding. Saved with the checkpoint.
        self.register_buffer("canon", torch.arange(vocab_size))

        gen = torch.Generator().manual_seed(seed)
        sizes: list[int] = []
        for n, start in zip(self.orders, table_sizes):
            # odd multipliers, one per (head, position in the n-gram)
            mult = torch.randint(1, 2**20, (hash_heads, n), generator=gen) * 2 + 1
            self.register_buffer(f"mult_{n}", mult)
            self.register_buffer(f"primes_{n}", torch.tensor(primes_from(start, hash_heads)))
            sizes.extend(primes_from(start, hash_heads))
        offsets = torch.tensor([0] + sizes[:-1]).cumsum(0)
        self.register_buffer("offsets", offsets.view(len(self.orders), hash_heads))
        # every head's table lives in one embedding, addressed by offset
        self.tables = nn.Embedding(sum(sizes), d_model // n_heads_total)
        nn.init.normal_(self.tables.weight, std=0.02)

    def hash_ids(self, tokens: torch.Tensor) -> torch.Tensor:
        """Slot index per (order, head): [B, T, orders, hash_heads], each in its own table."""
        z = self.canon[tokens] + 1                     # 0 is the left-padding id
        out = []
        for row, n in enumerate(self.orders):
            mult = getattr(self, f"mult_{n}")          # [K, n]
            h = torch.zeros(*z.shape, self.hash_heads, dtype=torch.long, device=z.device)
            for j in range(n):                         # j tokens back; never forward
                back = torch.nn.functional.pad(z, (j, 0))[:, : z.shape[1]]
                h = h ^ (back.unsqueeze(-1) * mult[:, j])
            out.append(h % getattr(self, f"primes_{n}") + self.offsets[row])
        return torch.stack(out, dim=2)

    def forward(self, tokens: torch.Tensor) -> torch.Tensor:
        return self.tables(self.hash_ids(tokens)).flatten(2)


class MemoryGate(nn.Module):
    """Context-aware write: h += sigmoid(s) * W_V e, with s from <W_K e, h>."""

    def __init__(self, d_model: int):
        super().__init__()
        # no biases: an all-zero memory writes exactly nothing
        self.key = nn.Linear(d_model, d_model, bias=False)
        self.value = nn.Linear(d_model, d_model, bias=False)

    def read(self, h: torch.Tensor, e: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """(what to add to h, the gate in (0, 1) that scaled it)."""
        s = (rms(self.key(e)) * rms(h)).sum(-1, keepdim=True) / math.sqrt(h.shape[-1])
        s = torch.sign(s) * torch.sqrt(s.abs() + 1e-12)
        gate = torch.sigmoid(s)
        return gate * self.value(e), gate

    def forward(self, h: torch.Tensor, e: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        write, gate = self.read(h, e)
        return h + write, gate


class EngramLM(TransformerLM):
    """TransformerLM that reads the n-gram memory before the listed blocks."""

    def __init__(
        self,
        vocab_size: int,
        d_model: int = 128,
        n_heads: int = 4,
        n_layers: int = 4,
        d_ff: int = 256,
        seq_len: int = 128,
        dropout: float = 0.1,
        memory_layers: tuple[int, ...] = (0, 1),
        ngram_orders: tuple[int, ...] = (2, 3),
        hash_heads: int = 4,
        table_sizes: tuple[int, ...] = (509, 1021),
        hash_seed: int = 0,
    ):
        super().__init__(vocab_size, d_model, n_heads, n_layers, d_ff, seq_len, dropout)
        if any(not 0 <= i < n_layers for i in memory_layers):
            raise ValueError(f"memory_layers {memory_layers} outside 0..{n_layers - 1}")
        self.memory = NgramMemory(vocab_size, d_model, ngram_orders, hash_heads, table_sizes, hash_seed)
        self.gates = nn.ModuleDict({str(i): MemoryGate(d_model) for i in memory_layers})
        self.memory_enabled = True        # False = the same backbone with the memory unplugged
        self.last_gate_mean = torch.tensor(0.0)

    def forward(self, tokens: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """Returns (logits [B, T, V], 0) — there is no auxiliary loss."""
        positions = torch.arange(tokens.shape[1], device=tokens.device).unsqueeze(0)
        x = self.token_embed(tokens) + self.pos_embed(positions)
        e = self.memory(tokens) if self.memory_enabled else None
        gates = []
        for i, block in enumerate(self.blocks):
            if e is not None and str(i) in self.gates:
                x, gate = self.gates[str(i)](x, e)
                gates.append(gate.detach().mean())
            x, _ = block(x)
        if gates:
            self.last_gate_mean = torch.stack(gates).mean()
        return self.lm_head(self.norm(x)), torch.tensor(0.0, device=tokens.device)
