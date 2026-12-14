"""Config for the mini DiT on Game Boy screens (pixel diffusion, patch = tile)."""
from __future__ import annotations

from typing import Literal

from mini_networks.core.config import BaseConfig


class DiTConfig(BaseConfig):
    """DiT-S/8 sizes: an 8x8 patch is one Game Boy tile.

    Same data as `tile_diffusion`, rendered to pixels: `tile_source="synthetic"`
    (default, built on first use) or `"pokered"` (built locally by
    `python main.py gameboy build --source <pret/pokered checkout>`).
    """

    model_name: str = "dit"
    tile_source: Literal["synthetic", "pokered"] = "synthetic"

    d_model: int = 384
    n_heads: int = 6
    n_layers: int = 12
    mlp_ratio: float = 4.0

    batch_size: int = 128
    epochs: int = 40
    learning_rate: float = 1e-4   # DiT: AdamW at 1e-4, no weight decay
    max_grad_norm: float | None = 1.0
    ema_decay: float = 0.999      # DiT uses 0.9999 over 400k steps; ours run tens of thousands (warmed up from 0.1)

    timesteps: int = 1000         # noise levels in training; effective_timesteps caps per tier
    sample_steps: int = 100       # DDIM steps when drawing (at most effective_timesteps)
    eta: float = 0.0              # 0 = deterministic DDIM, 1 = ancestral
    class_dropout: float = 0.1    # tileset label hidden this often, for classifier-free guidance
    guidance: float = 1.0         # 1 = plain conditional sampling

    heldout_every: int = 0        # >0: score held-out maps every N epochs and keep the best EMA weights
    eval_samples: int = 128       # screens drawn by evaluate() (tier-capped)
