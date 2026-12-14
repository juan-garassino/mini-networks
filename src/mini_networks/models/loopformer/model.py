"""Mini LoopFormer: one small block applied many times, at any depth you ask for.

Key idea (LoopFormer, Jeddi, Ciccone & Taati, ICLR 2026, arXiv 2602.11451):
a looped transformer reuses the SAME k blocks L times instead of stacking k*L
different ones. Plain looped models only work at the depth they were trained
at. LoopFormer makes depth elastic: the loop is treated as a trajectory through
"time" t in [0, 1], every pass is told where it is (t) and how big a step it is
taking (dt), and training asks a SHORT trajectory (few big steps) to land where
the FULL one (L small steps) lands. At inference you pick any budget M <= L.

This implementation (defaults): k=2 shared pre-norm blocks x L=8 loops,
d_model=128, 4 heads, d_ff=320 (the paper's 2.5x ratio), learned positions,
head tied to the token embedding, no input re-injection.

Key equations:
  Conditioning  c = MLP_t(sin(t)) + MLP_dt(sin(dt))            one vector per pass
  Modulation    [g_a, g_m, s_a, s_m] = Linear(SiLU(c))          per block
  Block         x <- x + g_a * Attn(rms(x) * (1 + s_a))
                x <- x + g_m * MLP (rms(x) * (1 + s_m))         rms has no weights
  Trajectory    h_i = Block_k(h_{i-1}; t_{i-1}, dt_i),  sum_i dt_i = 1
  Objective     CE(full) + 0.1 * CE(short) + 0.1 * MSE(h_short, stopgrad(h_full))
                (the objective lives in trainer.py; h is the final normed state)

Deliberately simplified vs the paper: char-level vocabulary and tiny sizes
(paper: 3 blocks x 8 loops at d=2048 on ~25B tokens); sinusoid width 64 (paper
256). Two places where the paper text and the released code disagree, and this
file follows the CODE: the consistency term compares final hidden states (the
text says logits), and the modulation layer starts from N(0, 0.02) weights (the
text says zero — exact zero would make every pass an identity at step 0).
"""
from __future__ import annotations

import math
from typing import Callable

import torch
import torch.nn as nn
import torch.nn.functional as F

from mini_networks.core.blocks.norm import RMSNorm


def rms(x: torch.Tensor, eps: float = 1e-6) -> torch.Tensor:
    """Parameter-free RMS norm (the blocks' norm; the modulation supplies the scale)."""
    return x * torch.rsqrt(x.pow(2).mean(-1, keepdim=True) + eps)


def uniform_schedule(loops: int) -> list[float]:
    """The default trajectory: `loops` equal steps covering t in [0, 1]."""
    return [1.0 / loops] * loops


def sample_short_schedule(max_loops: int, generator: torch.Generator | None = None) -> list[float]:
    """A random trajectory with fewer than `max_loops` steps, on the 1/L grid.

    Pick the number of steps S in [1, L-1], then draw each step size from the
    multiples of 1/L that still leave at least 1/L for every remaining step;
    the last step takes whatever is left, so the steps always sum to 1.
    """
    L = max_loops
    if L < 2:
        return [1.0]

    def randint(low: int, high: int) -> int:  # inclusive bounds
        return int(torch.randint(low, high + 1, (1,), generator=generator).item())

    n_steps = randint(1, L - 1)
    remaining = L                      # in grid units of 1/L
    units: list[int] = []
    for j in range(n_steps - 1):
        cap = remaining - (n_steps - 1 - j)
        step = randint(1, cap)
        units.append(step)
        remaining -= step
    units.append(remaining)
    return [u / L for u in units]


class TimeEmbedder(nn.Module):
    """Scalar in [0, 1] -> d_model vector: sinusoid features, then a 2-layer MLP."""

    def __init__(self, d_model: int, freq_dim: int = 64):
        super().__init__()
        half = freq_dim // 2
        self.register_buffer(
            "freqs", torch.exp(-math.log(10000.0) * torch.arange(half) / half), persistent=False
        )
        self.mlp = nn.Sequential(nn.Linear(freq_dim, d_model), nn.SiLU(), nn.Linear(d_model, d_model))

    def forward(self, value: float) -> torch.Tensor:
        angles = value * self.freqs
        return self.mlp(torch.cat([angles.cos(), angles.sin()]))        # [d_model]


class CausalSelfAttention(nn.Module):
    def __init__(self, d_model: int, n_heads: int, dropout: float):
        super().__init__()
        assert d_model % n_heads == 0
        self.n_heads = n_heads
        self.qkv = nn.Linear(d_model, 3 * d_model)
        self.out = nn.Linear(d_model, d_model)
        self.dropout = dropout

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        B, T, C = x.shape
        q, k, v = self.qkv(x).view(B, T, 3, self.n_heads, C // self.n_heads).permute(2, 0, 3, 1, 4)
        y = F.scaled_dot_product_attention(
            q, k, v, is_causal=True, dropout_p=self.dropout if self.training else 0.0
        )
        return self.out(y.transpose(1, 2).reshape(B, T, C))


class LoopBlock(nn.Module):
    """One shared block. The conditioning vector c gates and rescales both sublayers."""

    def __init__(self, d_model: int, n_heads: int, d_ff: int, dropout: float):
        super().__init__()
        self.attn = CausalSelfAttention(d_model, n_heads, dropout)
        self.mlp = nn.Sequential(nn.Linear(d_model, d_ff), nn.GELU(), nn.Linear(d_ff, d_model))
        self.modulation = nn.Linear(d_model, 4 * d_model)
        self.drop = nn.Dropout(dropout)

    def forward(self, x: torch.Tensor, c: torch.Tensor) -> torch.Tensor:
        gate_a, gate_m, scale_a, scale_m = self.modulation(F.silu(c)).chunk(4, dim=-1)
        x = x + gate_a * self.drop(self.attn(rms(x) * (1 + scale_a)))
        x = x + gate_m * self.drop(self.mlp(rms(x) * (1 + scale_m)))
        return x


class LoopFormerLM(nn.Module):
    """Looped decoder-only LM with time/step-size conditioning (elastic depth)."""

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
        block: Callable[..., nn.Module] = LoopBlock,
        n_prelude: int = 0,
        n_coda: int = 0,
    ):
        """`block` builds one shared block from (d_model, n_heads, d_ff, dropout);
        models/rayuela passes a richer block and keeps everything else."""
        super().__init__()
        self.seq_len = seq_len
        self.max_loops = max_loops
        self.inference_loops: int | None = None                # budget used by generate()
        self.token_embed = nn.Embedding(vocab_size, d_model)
        self.pos_embed = nn.Embedding(seq_len, d_model)
        self.embed_t = TimeEmbedder(d_model, time_freq_dim)
        self.embed_dt = TimeEmbedder(d_model, time_freq_dim)
        self.blocks = nn.ModuleList(
            [block(d_model, n_heads, d_ff, dropout) for _ in range(n_shared)]
        )
        # Optional ordinary layers around the loop, each with its OWN weights and
        # run once: the prelude reads the tokens in, the coda writes the answer
        # out, and only the middle is reused. 0 and 0 = the paper's model.
        self.prelude = nn.ModuleList([block(d_model, n_heads, d_ff, dropout) for _ in range(n_prelude)])
        self.coda = nn.ModuleList([block(d_model, n_heads, d_ff, dropout) for _ in range(n_coda)])
        self.norm = RMSNorm(d_model)
        self.lm_head = nn.Linear(d_model, vocab_size, bias=False)
        self.apply(self._init_weights)
        self.lm_head.weight = self.token_embed.weight          # weight tying

    @staticmethod
    def _init_weights(module: nn.Module) -> None:
        if isinstance(module, (nn.Linear, nn.Embedding)):
            nn.init.normal_(module.weight, mean=0.0, std=0.02)
            if isinstance(module, nn.Linear) and module.bias is not None:
                nn.init.zeros_(module.bias)

    def run(self, tokens: torch.Tensor, steps: list[float]) -> tuple[torch.Tensor, torch.Tensor]:
        """Follow one trajectory. `steps` are the dt of each pass and must sum to 1.

        Returns (logits [B, T, V], final normed hidden state [B, T, d]).
        """
        positions = torch.arange(tokens.shape[1], device=tokens.device)
        x = self.token_embed(tokens) + self.pos_embed(positions)
        for block in self.prelude:                              # before the loop: t=0, no step
            x = block(x, self.embed_t(0.0) + self.embed_dt(0.0))
        t = 0.0
        for dt in steps:
            c = self.embed_t(t) + self.embed_dt(dt)
            for block in self.blocks:                           # the SAME blocks every pass
                x = block(x, c)
            t += dt
        for block in self.coda:                                 # after the loop: t=1, no step
            x = block(x, self.embed_t(1.0) + self.embed_dt(0.0))
        h = self.norm(x)
        return self.lm_head(h), h

    def forward(self, tokens: torch.Tensor, loops: int | None = None) -> tuple[torch.Tensor, torch.Tensor]:
        """Returns (logits, aux_loss=0) at a budget of `loops` equal passes (default: all)."""
        logits, _ = self.run(tokens, uniform_schedule(loops or self.max_loops))
        return logits, logits.new_tensor(0.0)

    @torch.no_grad()
    def generate(
        self,
        prompt: torch.Tensor,
        max_new_tokens: int = 64,
        temperature: float = 1.0,
    ) -> torch.Tensor:
        self.eval()
        x = prompt
        for _ in range(max_new_tokens):
            logits, _ = self(x[:, -self.seq_len:], loops=self.inference_loops)
            probs = F.softmax(logits[:, -1, :] / temperature, dim=-1)
            x = torch.cat([x, torch.multinomial(probs, num_samples=1)], dim=1)
        return x
