"""Config for the mini looped transformer v2 (Inkling 2 Mini's loop + H-Net chunking)."""
from __future__ import annotations

from pydantic import Field

from mini_networks.models.looped_transformer.config import LoopedTransformerConfig


class LoopedTransformerV2Config(LoopedTransformerConfig):
    """v1's corpus, trainer contract and stage loss, with Inkling's loop around it.

    Defaults keep v1's effective depth: 1 prelude + 2 shared x 3 passes + 1 coda = 8
    layer calls. Each idea has its own switch, so a run with one off says what it buys.
    """

    model_name: str = "looped_transformer_v2"

    n_layers: int = 2               # layers in the shared loop block
    n_loops: int = 3                # passes through it (Inkling 2 Mini: 3)
    n_prelude: int = 1              # unshared layers run once before the loop
    n_coda: int = 1                 # unshared layers run once after it

    depth_attn: bool = True         # depth-wise attention: each sublayer reads a learned mix of earlier blocks
    layers_per_block: int = 1       # layers per depth-attention block (Inkling: 6 of 24; here every layer)
    cross_loop: bool = True         # cross-loop attention: passes restart from the prelude and hear the previous pass through a shut gate
    gate_rank: int = 16             # width of the gate's narrow z

    hnet: bool = False              # H-Net dynamic chunking: the loop runs on learned chunks of the input units
    hnet_encoder_layers: int = 1    # unit-level layers before the router
    hnet_decoder_layers: int = 1    # unit-level layers after dechunking
    hnet_target_ratio: float = 0.25  # wanted share of chunk starts (1/4 = 4 units per chunk on average)
    hnet_ratio_weight: float = 0.03  # weight of the ratio loss (H-Net's alpha)

    # eval_loss_loop_k is reported for every k <= n_loops; these extra budgets run past it
    eval_extra_loops: list[int] = Field(default_factory=list)
