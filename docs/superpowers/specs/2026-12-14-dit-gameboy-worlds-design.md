# dit — pixel diffusion on Game Boy screens that grows connected worlds

Approved in conversation on 2026-12-14. The owner wanted diffusion on pixels
(the first build, `tile_diffusion`, diffused tile ids). They want new worlds
whose tiles connect: paths, water edges and buildings run on across 8×8 tiles
and from one screen to the next.

## Intent

- **Goal:** draw new Game Boy screens pixel by pixel (160×144, 4 shades) and
  grow them into large connected maps.
- **Non-goal:** copying maps from the game; whole-map global layout (towns
  where a town should be).
- **Anti-goal:** screens whose tiles do not join. This includes seams between
  screens, or a world that turns into one repeated texture.

## Approaches considered

1. **Classic DDPM with a UNet** on 160×144. The best-known recipe, but nothing
   in it matches the 8×8 tile grid.
2. **Mini DiT (Peebles & Xie 2023) with 8×8 patches.** One patch is one Game Boy
   tile, so the 360 tokens are exactly the screen's tiles. It still paints
   pixels, so it can invent tiles. **Chosen**: it is tile-aware by
   construction, and it is directly comparable with `tile_diffusion`'s grid.
3. **Masked diffusion over pixel shades.** Discrete like the tile model, but
   pixel-level. Rejected because the owner asked for the classic noise-on-pixels
   kind.

## Design

- DiT-S/8 sizes (d 384, 12 blocks, 6 heads), adaLN-Zero conditioning on the
  noise level and the tileset (the class label, dropped 10% of the time for
  classifier-free guidance). Epsilon prediction, cosine schedule (the tier
  caps the chain length, and cosine reaches pure noise at any length), DDIM
  sampling.
- **Known pixels as input channels** (noisy screen, known pixels, known mask),
  in the style of Stable Diffusion's inpainting model. Training hides random
  tile-aligned regions: nothing known, a strip on one side, an L of top and
  left, a box hole, or scattered tiles. The loss covers the unknown pixels
  only. One model therefore draws, repairs and extends.
- **Worlds:** a canvas filled in screen-sized windows, stepping half a screen
  (10 columns, 9 rows) in raster order. Each window is drawn knowing what is
  already there: nothing, the left half, the top half, or both.
- **Data:** the `core/data/gameboy.py` screens rendered to pixels on the GPU.
  Pokémon Red stays local, and the synthetic world is the default. Margins
  show connected maps (fixed the same night), so map exits no longer lead into
  endless border trees.
- **Scores**, on drawn screens with each tile snapped to the nearest picture
  of the tileset:
  - `tile_pairs_seen`: share of neighbouring tile pairs that occur next to each
    other in training, the "tiles connect" number, beside the real rate;
  - `seam_pairs_seen`: the same rate across the seam when the right half is
    drawn from the left;
  - `exact_tiles`: share of drawn tiles that are game tiles, against invented
    ones;
  - `block_validity`, `novelty` and `distinct_tiles`, as for the tile model;
  - gate metric: held-out masked epsilon MSE.

## Left to the builder

Mask mixture weights, sampling steps, guidance scale, epochs: set from the runs.

## Build order

Model, then trainer, then tests (with planted bugs), then zoo wiring and docs.
Then a RunPod run: a synthetic M run for the gate bar, Pokémon Red at L with
the best held-out checkpoint kept, and the showcase with worlds. The separate
writing-plans step was skipped: the owner was asleep and asked for results by
morning.
