"""Config for tile diffusion (Game Boy screens as grids of tiles)."""
from __future__ import annotations

from typing import Literal

from mini_networks.core.config import BaseConfig


class TileDiffusionConfig(BaseConfig):
    """Masked diffusion over 20x18 tile grids, sibling of `text_diffusion`.

    `tile_source="synthetic"` (default) trains on a procedurally drawn world
    built on first use, so the gate and cloud sweeps never need a game.
    `"pokered"` reads `data/gameboy/pokered/`, built by
    `python main.py gameboy build --source <pret/pokered checkout>`.
    """

    model_name: str = "tile_diffusion"
    tile_source: Literal["synthetic", "pokered"] = "synthetic"

    d_model: int = 256
    n_heads: int = 8
    n_layers: int = 6
    d_ff: int = 1024
    dropout: float = 0.1

    batch_size: int = 64
    epochs: int = 30
    learning_rate: float = 3e-4

    mask_ratio_min: float = 0.05  # t ~ U(min, 1); avoids the 1/t blow-up at t -> 0
    timesteps: int = 32           # reveal rounds when drawing; effective_timesteps caps per tier
    temperature: float = 1.0
    # Noise on each tile's confidence when a round chooses which drawn tiles to
    # keep, annealed to 0 over the rounds (MaskGIT). 0 keeps the most confident
    # tiles, and on Pokémon Red that collapses a screen into one repeated tile.
    order_noise: float = 1.0
    eval_samples: int = 256       # screens drawn by evaluate() for block_validity / novelty (tier-capped)
