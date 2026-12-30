"""Config for the mini Engram language model."""
from __future__ import annotations

from pydantic import Field

from mini_networks.models.transformer.config import TransformerConfig


class EngramConfig(TransformerConfig):
    """Mini Engram (arXiv 2601.07372): `transformer` plus a hashed n-gram memory.

    Same corpus, tokenizer, sizes and trainer as `transformer`, so eval_loss is
    a direct comparison, and eval_loss_no_memory shows what the memory carries.
    """

    model_name: str = "engram"

    # lists, not tuples: yaml.dump writes tuples as !!python/tuple tags
    memory_layers: list[int] = Field(default_factory=lambda: [0, 1])   # blocks that read the memory first
    ngram_orders: list[int] = Field(default_factory=lambda: [2, 3])    # suffix n-gram lengths
    hash_heads: int = 4                                                # K hash functions per order
    # first prime of each order's K tables; small on purpose so slots collide
    table_sizes: list[int] = Field(default_factory=lambda: [509, 1021])
    hash_seed: int = 0                                                 # fixes the hash multipliers
