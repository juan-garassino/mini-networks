"""Config for the mini looped transformer."""
from __future__ import annotations

from mini_networks.models.transformer.config import TransformerConfig


class LoopedTransformerConfig(TransformerConfig):
    """Weight-tied recurrence on the `transformer` chassis and corpus.

    The eval_loss column compares directly with `transformer`: half its blocks,
    twice its effective depth. Evaluation also reports the loss after each pass.
    """

    model_name: str = "looped_transformer"

    n_layers: int = 2             # layers in the shared block; 2 x n_loops = 8 effective layers
    n_loops: int = 4              # passes through the shared block
    loop_loss_weight: float = 0.5  # weight of the earlier passes' mean CE, so every pass is usable (0 = last pass only)
