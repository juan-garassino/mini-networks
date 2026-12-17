"""Reusable attention blocks."""
from __future__ import annotations

import torch
import torch.nn as nn


def causal_mask(size: int, device: torch.device | str | None = None) -> torch.Tensor:
    """Boolean causal attention mask: True above the diagonal means "may not look".

    Not nn.Transformer.generate_square_subsequent_mask: nn.MultiheadAttention on
    Apple's MPS backend returned NaN from its -inf float mask (torch 2.2). This one
    gives the same result on CPU within rounding, and stores nothing in a checkpoint.
    """
    return torch.triu(torch.ones(size, size, dtype=torch.bool, device=device), diagonal=1)


class EncoderLayer(nn.TransformerEncoderLayer):
    """nn.TransformerEncoderLayer that trains on Apple's GPU with attention dropout.

    The stock layer asks for no attention weights, which takes the scaled-dot-product
    path, and on MPS that path refuses dropout (torch 2.15: NotImplementedError). Asking
    for weights takes the path every device implements. Same parameters, same checkpoints.
    """

    def _sa_block(self, x, attn_mask, key_padding_mask, is_causal=False):
        x = self.self_attn(x, x, x, attn_mask=attn_mask, key_padding_mask=key_padding_mask, need_weights=True, is_causal=is_causal)[0]
        return self.dropout1(x)


class TransformerEncoderBlock(nn.Module):
    """One batch-first ``nn.TransformerEncoderLayer`` wrapped as a block.

    ``d_ff`` defaults to ``4 * d_model``. Input/output shape is
    ``(batch, seq, d_model)``. Currently has no consumers (see blocks/__init__).
    """

    def __init__(self, d_model: int, n_heads: int, d_ff: int | None = None, dropout: float = 0.1):
        super().__init__()
        if d_ff is None:
            d_ff = d_model * 4
        layer = EncoderLayer(
            d_model=d_model,
            nhead=n_heads,
            dim_feedforward=d_ff,
            dropout=dropout,
            batch_first=True,
        )
        self.enc = nn.TransformerEncoder(layer, num_layers=1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """Apply the encoder layer; shape-preserving ``(B, T, d_model)``."""
        return self.enc(x)
