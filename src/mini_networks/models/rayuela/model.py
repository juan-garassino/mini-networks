"""Rayuela — the one network: a looped block that re-reads an n-gram memory
and routes to experts, on every pass.

Named after Cortázar's novel, which can be read at several lengths and whose
reading order ends in a loop. It is not a new idea; it is three minis of this
zoo in ONE block, trained with LoopFormer's objective and nothing else:

    loopformer   the block is shared and applied L times, conditioned on (t, dt)
    engram       hashed n-gram tables read through a gate the context controls
    compressed_attention  the feed-forward is a few routed experts plus one shared

One pass of the shared block, with c = emb(t) + emb(dt):

    memory   x += g_e(c) * sigmoid(s) * W_V e      s = <rms(W_K e), rms(x)(1+a_e(c))>
    attend   x += g_a(c) * Attention(rms(x) * (1 + a_a(c)))
    experts  x += g_m(c) * Experts(rms(x) * (1 + a_m(c)))

What the combination adds that the parts cannot show alone:
- The memory vector e depends only on the tokens, so it is looked up once. The
  GATE is recomputed on every pass against the current hidden state: the model
  re-reads the same memory with a better-informed question each time.
- The same expert pool serves every pass, so a token can be sent to different
  experts as it is refined. `route_switch_rate` measures how often that
  happens between adjacent passes.

With `use_memory=False, use_experts=False` this IS LoopFormerLM: same modules,
same initialization, same logits (asserted in tests/test_rayuela.py).

Deliberately simplified
- Everything the three source minis simplify (see their docstrings).
- Experts are balanced by the bias rule only (`seq_balance_alpha=0`), so no
  loss term is added.
- Routing is per token per pass, with no memory of the previous pass's choice.
"""
from __future__ import annotations

from functools import partial

import torch
import torch.nn as nn
import torch.nn.functional as F

from mini_networks.models.compressed_attention.model import FineGrainedMoEFFN
from mini_networks.models.engram.model import MemoryGate, NgramMemory
from mini_networks.models.loopformer.model import LoopBlock, LoopFormerLM, rms


def switch_rate(passes: torch.Tensor) -> float:
    """passes[p] = each token's first-choice expert on pass p. Share of entries
    that differ from the SAME entry one pass earlier."""
    return (passes[1:] != passes[:-1]).float().mean().item()


class RayuelaBlock(LoopBlock):
    """LoopBlock + an optional gated memory read first and optional routed experts last."""

    def __init__(
        self,
        d_model: int,
        n_heads: int,
        d_ff: int,
        dropout: float,
        use_memory: bool = True,
        use_experts: bool = True,
        num_experts: int = 8,
        expert_top_k: int = 2,
        expert_d_ff: int = 96,
    ):
        super().__init__(d_model, n_heads, d_ff, dropout)
        self.last_route: torch.Tensor | None = None       # top expert per token, last call
        self.last_gate: torch.Tensor | None = None        # mean memory gate, last call
        self.experts = None
        self.memory_gate = None
        if use_experts:
            del self.mlp
            self.experts = FineGrainedMoEFFN(
                d_model, expert_d_ff, num_experts=num_experts, top_k=expert_top_k,
                num_shared=1, seq_balance_alpha=0.0,
            )
        if use_memory:
            self.memory_gate = MemoryGate(d_model)
            self.memory_modulation = nn.Linear(d_model, 2 * d_model)

    def forward(self, x: torch.Tensor, c: torch.Tensor, e: torch.Tensor | None = None) -> torch.Tensor:
        gate_a, gate_m, scale_a, scale_m = self.modulation(F.silu(c)).chunk(4, dim=-1)
        if self.memory_gate is not None and e is not None:
            gate_e, scale_e = self.memory_modulation(F.silu(c)).chunk(2, dim=-1)
            write, gate = self.memory_gate.read(rms(x) * (1 + scale_e), e)
            x = x + gate_e * write
            self.last_gate = gate.detach().mean()
        x = x + gate_a * self.drop(self.attn(rms(x) * (1 + scale_a)))
        inner = rms(x) * (1 + scale_m)
        if self.experts is None:
            return x + gate_m * self.drop(self.mlp(inner))
        with torch.no_grad():                              # the router's first choice
            affinity = torch.sqrt(F.softplus(self.experts.router(inner)) + 1e-9)
            self.last_route = (affinity + self.experts.route_bias).argmax(-1)
        out, _ = self.experts(inner)                       # its aux term is 0 (alpha=0)
        return x + gate_m * self.drop(out)


class RayuelaLM(LoopFormerLM):
    """LoopFormerLM whose shared block also reads an n-gram memory and routes to experts."""

    def __init__(
        self,
        vocab_size: int,
        d_model: int = 128,
        n_heads: int = 4,
        n_shared: int = 2,
        max_loops: int = 8,
        d_ff: int = 320,
        seq_len: int = 128,
        dropout: float = 0.1,
        time_freq_dim: int = 64,
        use_memory: bool = True,
        use_experts: bool = True,
        num_experts: int = 8,
        expert_top_k: int = 2,
        expert_d_ff: int = 96,
        ngram_orders: tuple[int, ...] = (2, 3),
        hash_heads: int = 4,
        table_sizes: tuple[int, ...] = (509, 1021),
        hash_seed: int = 0,
        n_prelude: int = 0,
        n_coda: int = 0,
    ):
        block = partial(
            RayuelaBlock, use_memory=use_memory, use_experts=use_experts,
            num_experts=num_experts, expert_top_k=expert_top_k, expert_d_ff=expert_d_ff,
        )
        super().__init__(vocab_size, d_model, n_heads, n_shared, max_loops, d_ff, seq_len,
                         dropout, time_freq_dim, block=block, n_prelude=n_prelude, n_coda=n_coda)
        # built after the LoopFormer part so that part initializes identically
        self.memory = (
            NgramMemory(vocab_size, d_model, ngram_orders, hash_heads, table_sizes, hash_seed)
            if use_memory else None
        )
        self.memory_enabled = True          # False = same weights, memory unplugged
        self.route_log: list[torch.Tensor] | None = None   # set to [] to record routes
        self.last_gate_mean = torch.tensor(0.0)

    def run(self, tokens: torch.Tensor, steps: list[float]) -> tuple[torch.Tensor, torch.Tensor]:
        """One trajectory, as LoopFormerLM.run, passing the memory to every pass."""
        positions = torch.arange(tokens.shape[1], device=tokens.device)
        x = self.token_embed(tokens) + self.pos_embed(positions)
        e = self.memory(tokens) if self.memory is not None and self.memory_enabled else None
        gates = []
        for block in self.prelude:
            x = block(x, self.embed_t(0.0) + self.embed_dt(0.0), e)
        t = 0.0
        for dt in steps:
            c = self.embed_t(t) + self.embed_dt(dt)
            routes = []
            for block in self.blocks:
                x = block(x, c, e)
                if block.experts is not None:
                    routes.append(block.last_route)
                if e is not None:
                    gates.append(block.last_gate)
            if self.route_log is not None and routes:
                self.route_log.append(torch.stack(routes))   # [blocks, B, T]
            t += dt
        for block in self.coda:
            x = block(x, self.embed_t(1.0) + self.embed_dt(0.0), e)
        if gates:
            self.last_gate_mean = torch.stack(gates).mean()
        h = self.norm(x)
        return self.lm_head(h), h

    def route_switch_rate(self, tokens: torch.Tensor) -> float:
        """Share of (block, token) whose first-choice expert changes between
        adjacent passes of the full trajectory."""
        self.route_log = []
        try:
            with torch.no_grad():
                self(tokens)
            passes = torch.stack(self.route_log)             # [passes, blocks, B, T]
        finally:
            self.route_log = None
        return switch_rate(passes)
