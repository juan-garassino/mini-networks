"""Config for Rayuela, the one network."""
from __future__ import annotations

from pydantic import Field

from mini_networks.models.loopformer.config import LoopformerConfig


class RayuelaConfig(LoopformerConfig):
    """LoopFormer's block + n-gram memory re-read on every pass + routed experts.

    Same objective, corpus and trainer as `loopformer`; with both switches off
    it builds exactly that model.
    """

    model_name: str = "rayuela"

    use_memory: bool = True      # read the hashed n-gram memory at the start of every pass
    use_experts: bool = True     # routed experts in place of the block's MLP

    # --- routed experts (the compressed_attention mini's layer; bias-rule balancing, no loss term) ---
    num_experts: int = 8         # routed experts in the shared pool
    expert_top_k: int = 2        # experts mixed per token per pass
    expert_d_ff: int = 96        # shared expert width; each routed expert is half of it

    # --- n-gram memory (the engram mini's tables; lists because yaml.dump tags tuples) ---
    ngram_orders: list[int] = Field(default_factory=lambda: [2, 3])
    hash_heads: int = 4
    table_sizes: list[int] = Field(default_factory=lambda: [509, 1021])
    hash_seed: int = 0
