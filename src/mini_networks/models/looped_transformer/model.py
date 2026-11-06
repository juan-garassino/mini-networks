"""Mini looped transformer: one block of shared weights, run for several passes.

Key idea (recurrent-depth models, e.g. Ouro/LoopLM, arXiv 2510.25741): depth and
parameters don't have to grow together. Instead of a stack of distinct layers,
reuse one weight-tied block T times, re-injecting the input on every pass, so
the same parameters buy more computation and "how deep" becomes a choice made
at run time rather than a fact of the architecture.

Key equations:
  Input injection  z_k = W [h_{k-1} ; e],  h_0 = e  (e = token + position)
  Shared block     h_k = Block(z_k), the same weights for every k
  Stage loss       L = CE(h_T) + w * mean_{k<T} CE(h_k), so an early pass is a
                   real answer, not just a step on the way to the last one

Deliberately simplified vs the papers: T is fixed, with no learned exit gate
(Ouro) and no elastic training over T (LoopFormer); no prelude or coda stacks;
strict weight tying, without the per-layer LoRA of Relaxed Recursive
Transformers (arXiv 2410.20672). `evaluate` reports eval_loss_loop_k per pass,
which is the thing to read: does another pass through the same weights still help?
"""
from __future__ import annotations

import torch
import torch.nn as nn
import torch.nn.functional as F

from mini_networks.models.transformer.model import TransformerLM


class LoopedLM(TransformerLM):
    """TransformerLM whose `blocks` run n_loops times with input injection."""

    def __init__(
        self,
        vocab_size: int,
        d_model: int = 128,
        n_heads: int = 4,
        n_layers: int = 2,
        d_ff: int = 256,
        seq_len: int = 128,
        dropout: float = 0.1,
        n_loops: int = 4,
        loop_loss_weight: float = 0.5,
    ):
        super().__init__(vocab_size, d_model, n_heads, n_layers, d_ff, seq_len, dropout)
        self.inject = nn.Linear(2 * d_model, d_model)
        self.n_loops = n_loops
        self.loop_loss_weight = loop_loss_weight

    def passes(self, tokens: torch.Tensor) -> list[torch.Tensor]:
        """Logits after each pass, first to last."""
        positions = torch.arange(tokens.shape[1], device=tokens.device).unsqueeze(0)
        e = self.token_embed(tokens) + self.pos_embed(positions)
        h, out = e, []
        for _ in range(self.n_loops):
            h = self.inject(torch.cat([h, e], dim=-1))
            for block in self.blocks:
                h, _ = block(h)
            out.append(self.lm_head(self.norm(h)))
        return out

    def forward(self, tokens: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """Returns (last pass's logits [B, T, V], weighted CE of the earlier passes)."""
        passes = self.passes(tokens)
        aux = torch.tensor(0.0, device=tokens.device)
        if self.training and self.loop_loss_weight > 0 and len(passes) > 1 and tokens.shape[1] > 1:
            # the target is the input shifted by one, so the model can score itself here
            earlier = [F.cross_entropy(p[:, :-1].reshape(-1, p.shape[-1]), tokens[:, 1:].reshape(-1)) for p in passes[:-1]]
            aux = self.loop_loss_weight * torch.stack(earlier).mean()
        return passes[-1], aux
