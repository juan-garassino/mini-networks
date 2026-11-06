"""Config for the mini Engram language model."""
from __future__ import annotations

from pydantic import Field

from mini_networks.models.transformer.config import TransformerConfig


class EngramConfig(TransformerConfig):
    """Conditional memory (arXiv 2601.07372) on the `transformer` chassis.

    Same char-level corpus, tokenizer and trainer contract as `transformer`, so
    the eval_loss column is a direct comparison, and `use_engram=False` is the
    plain transformer: the ablation that says what the memory is worth.
    """

    model_name: str = "engram"

    use_engram: bool = True       # ablation flag: False -> a plain transformer
    engram_layer: int = 1         # block whose input gets the memory (paper: early layers, then attention + FFN)
    engram_orders: list[int] = Field(default_factory=lambda: [2, 3])  # suffix n-gram orders (paper ablation: {2,3})
    engram_tables: list[int] = Field(default_factory=lambda: [1021, 4093])  # prime rows per head, one per order
    engram_heads: int = 2         # hash heads per order; a collision in one head rarely repeats in the other
    engram_dim: int = 16          # row width; orders x heads x dim = 64 = d_model / 2
    engram_lr_scale: float = 5.0  # table rows learn this much faster, with no weight decay (paper: 5x)
