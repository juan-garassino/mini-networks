# Chapter 05 — Diffusion Models: Denoising as Generation

## Theory recap

A DDPM destroys data with noise, then learns to reverse the destruction. The
**forward process** adds Gaussian noise over T timesteps following a beta schedule;
thanks to the closed form `x_t = sqrt(ᾱ_t)·x_0 + sqrt(1-ᾱ_t)·ε`, any `x_t` can be
produced in one shot. The model — a UNet — is trained on **epsilon prediction**:
given `x_t` and `t`, predict the noise `ε` that was added, with a plain MSE loss.
Sampling runs the chain backwards: start from pure noise `x_T` and repeatedly apply
the learned reverse step `p(x_{t-1} | x_t)` until `x_0` emerges.

Unlike a GAN there is no adversary, so training is stable — the price is that
sampling needs T sequential network calls.

## In this repo

Code lives in `src/mini_networks/models/diffusion/`. Registry name: `diffusion`.

- **NoiseScheduler** (`models/diffusion/scheduler.py`): precomputes `betas` (linear or
  cosine schedule, set by `DiffusionConfig.schedule`), `alphas_cumprod`, and the
  posterior variance. `add_noise(x0, noise, t)` is the closed-form forward process;
  `step(model_output, t, x_t)` is one DDPM reverse step (deterministic mean at `t == 0`,
  mean + posterior noise otherwise).
- **UNet** (`models/diffusion/model.py`): a small encoder–bottleneck–decoder with
  `ResBlock`s, sinusoidal time embeddings injected per block, and a `SelfAttention`
  layer in the bottleneck. It predicts ε, same shape as the input.
- **Trainer** (`models/diffusion/trainer.py`, `DDPMTrainer`): scales images to `[-1, 1]`,
  samples random `t`, applies `add_noise`, and minimizes `F.mse_loss(pred_noise, noise)`.

### EMA, curriculum, warmup

All three are options on `DiffusionConfig` (`models/diffusion/config.py`):

- **EMA** (`ema_decay`, default 0.9999; 0.0 disables): an `EMA` class keeps a shadow
  copy of the weights updated as `shadow = decay·shadow + (1-decay)·model` each step.
  The shadow is saved as `model_ema.pt` next to `model.pt`, and
  `load_checkpoint()` **prefers `model_ema.pt` when present** — EMA weights give
  sharper, less noisy samples. `infer()` also uses the EMA model when available.
- **Curriculum** (`curriculum: bool`): sorts each batch hardest-first by pixel
  variance (`_image_complexity` / `_sort_batch_by_complexity`).
- **Warmup** (`warmup_steps`): linear LR ramp via `LambdaLR`.

### The shared sample loop

All diffusion-style sampling in the repo goes through one driver:
`sample_loop()` in `src/mini_networks/core/diffusion/sampling.py`. It walks
`t = T-1 … 0`, calling a `predict_noise(x, t_batch, t, state)` function, an optional
`guidance_fn(x, t_batch, t, eps, state)` that can rewrite the predicted noise (this is
how CLIP guidance and classifier guidance plug in), and an optional `step_callback`
that can replace `x` after each step. `DDPMTrainer.infer()` uses it with a plain
lambda; the guided compositions pass real guidance functions.

### Tier-capped timesteps

`BaseConfig.effective_timesteps` (`core/config.py`) caps the chain length by training
tier using the budget table in `core/tiers.py`: **S = 25, M = 200, L = uncapped**
(full `timesteps`, default 1000). The trainer builds its `NoiseScheduler`, draws
training `t`, and runs `sample_loop` all from `config.effective_timesteps` — train and
sample **must share the chain length**, because the schedule's `ᾱ_t` values depend on
T: a model trained on a 25-step chain has never seen the noise levels of a 1000-step
chain, and sampling with mismatched T walks through noise statistics the model
cannot denoise.

## Variants in the repo

- **ConditionedUNet** (`models/diffusion/model.py`): class + time conditioned UNet for
  **classifier-free guidance** — class labels are one-hot embedded and randomly dropped
  with `drop_prob` during training so the model learns both conditional and
  unconditional prediction; at sampling, the two predictions are blended. Used by the
  guided compositions (e.g. `compositions/transformer_clip_diffusion.py`).
- **Latent diffusion** (`compositions/latent_diffusion.py`): runs the same DDPM machinery
  inside a VAE's latent space — see the compositions chapter.
- **tabular_diffusion** (`models/tabular_diffusion/`): the same epsilon-prediction recipe
  on tabular rows. `TabularDenoiser` is a 3-layer MLP (it currently ignores `t`), with a
  minimal `TabularNoiseScheduler` and a simplified ancestral reverse step — a toy that
  shows diffusion is not image-specific.
- **pixelcnn** (`models/pixelcnn/`): the autoregressive contrast. `MaskedConv2d` (mask
  types A/B) ensures each pixel only sees pixels above/left of it — generation order is
  baked into the architecture rather than into a noise chain. The repo's trainer keeps
  it deliberately simple (MSE reconstruction, one-pass refinement in `infer()`).

`diffusion` and `pixelcnn` are `JUDGED_MODELS` in `colab/gate.py`: the quality gate
scores their samples with the classifier judge (confidence × class coverage, see
chapter 04). Thresholds in `core/evalspec.py`: diffusion judge_score ≥ 0.25 (M) /
0.50 (L); pixelcnn ≥ 0.10 (M) / 0.30 (L); tabular_diffusion gates on `eval_loss`.

## Try it

```bash
uv run python main.py train --model diffusion --fast_demo
uv run python main.py sweep --check --models diffusion,tabular_diffusion,pixelcnn --fast_demo
```

## Latest results

<!-- results:start items=diffusion,tabular_diffusion,pixelcnn -->

_Latest sweep: tier S on cpu_

| Item | Status | Metric | Value | Threshold |
|---|---|---|---|---|
| diffusion | pass | judge_score | 0.0223 | n/a |
| tabular_diffusion | pass | eval_loss | 1.1316 | n/a |
| pixelcnn | pass | judge_score | 0.0111 | n/a |

<!-- results:end -->

> Diffusion is not images-only: `text_diffusion` (chapter 06) applies the same
> corrupt-and-denoise idea to language via token masking (LLaDA, arXiv 2502.09992).

## Tile diffusion: Game Boy screens drawn tile by tile

`tile_diffusion` (`models/tile_diffusion/`) is `text_diffusion` moved onto a
grid. A Game Boy background is 20×18 tiles of 8×8 pixels in 4 shades, each
taken from one tileset (Pokémon Red's hold at most 96 pictures), and the game
paints maps with 4×4-tile blocks. So a screen is 360 picture ids. The model
picks tiles, not pixels: every screen it draws is one the hardware could show,
and a training step costs about what a step of a small text model costs.

- **Objective**: the LLaDA bound unchanged. Hide each tile with probability
  t ~ U(t_min, 1), predict the hidden tiles, weight by 1/t. One idea, one loss.
- **What the grid changes**: the sequence is `[tileset] + 360 tiles`; positions
  are a row embedding plus a column embedding; drawing is limited to the
  chosen tileset's pictures; known tiles can be pinned. Pinning gives
  **inpainting** and **scrolling** (shift the screen, draw only the new
  columns) without any extra training.
- **Which tiles to keep each round**: LLaDA keeps the tiles it is surest of.
  On Pokémon Red that fails: the surest tile on an empty screen is the most
  common pattern, and every copy of it makes the next copy surer, so whole
  screens fill with one tile. Adding Gumbel noise to the confidence, annealed
  to zero over the rounds (MaskGIT, `order_noise=1.0`), fixes it. At epoch 4
  of the Pokémon run: overworld 1.0 distinct tiles per screen with pure
  confidence, 9.8 with noise, 19.6 with a random order (real screens 28.3).
  The random order gives more variety, but fewer of its 4×4 areas are real
  blocks (0.52 against 0.77 with noise).
- **Data** (`core/data/gameboy.py`): a token is a distinct 8×8 picture. A
  screen is the camera's 20×18 window at every 2-tile player step inside a map,
  with the map surrounded, as in the game, by the edge of each connected
  map (Route 1 above Pallet Town) and by its border block elsewhere. Whole maps are
  held out for testing, because neighbouring screens overlap almost entirely.
  The default `tile_source="synthetic"` draws a small world procedurally
  (grass, paths, water, trees, houses, rooms), so tests, the gate and cloud
  sweeps never need a game.
- **Pokémon Red** (opt-in, local only): `python main.py gameboy build --source
  <pret/pokered checkout>` reads the disassembly's maps, blocksets and
  tilesets at `HEAD` (working-tree edits are ignored) into the gitignored
  `data/gameboy/pokered/`: 223 maps, 24 tilesets, 1,149 distinct pictures,
  87,876 training and 7,064 held-out screens (24 maps held out). Nothing
  from the game is committed. Runs trained on it stay out of the model
  registry and the public app.
- **Evidence** (`evaluate`, on held-out maps):
  - `eval_loss`: masked CE at t=0.5 (the gate metric, its own unit);
  - `infill_acc` beside `infill_baseline`: half the tiles hidden, filled in one
    shot, against copying the nearest visible tile (a strong baseline on maps);
  - on freshly drawn screens, `block_validity` is the best share, over the 16
    ways to lay a 4×4 grid, of cells that are real blocks of the tileset (real
    screens 1, random tiles about 0), and `novelty` is the share of screens
    differing in more than 10% of tiles from every training screen (0 =
    copying);
  - `distinct_tiles` beside `distinct_tiles_real`: different tiles per drawn
    screen, against the same count on held-out screens. A screen of one
    repeated block scores `block_validity` 1, and this number exposes it.
- The showcase writes `real_vs_drawn.png`, `inpaint.png` and `scroll.png`.

```bash
uv run python main.py train --model tile_diffusion --fast_demo     # synthetic world
uv run python main.py gameboy build --source ~/path/to/pokered     # once, local
uv run python main.py train --model tile_diffusion --training_tier L --set tile_source=pokered
```

## Mini DiT: Game Boy screens painted pixel by pixel, grown into worlds

`dit` (`models/dit/`) is the classic kind of diffusion: Gaussian noise on
pixels, removed step by step. It runs on the same Game Boy screens as
`tile_diffusion`, rendered to 160×144 pixels in 4 shades. The network is a mini
Diffusion Transformer (Peebles & Xie, arXiv 2212.09748) at DiT-S/8 sizes
(32.6M parameters).

- **One patch is one tile.** DiT cuts the image into patches; with 8×8
  patches, the 360 tokens are exactly the screen's 20×18 hardware tiles.
  Attention runs between tiles and the head paints each tile's 64 pixels at
  once. Because it paints pixels, it can invent tiles the game does not have.
- **adaLN-Zero.** Every block's LayerNorm takes its shift, scale and residual
  gate from the noise level plus the tileset (the class label, hidden 10% of
  the time so classifier-free guidance works). These are initialised to zero,
  so each block starts as the identity.
- **Known pixels as input.** Two extra channels carry pixels that are already
  there and a mask of where they are (as in Stable Diffusion's inpainting
  model). Training hides random tile-aligned regions:
  - 25% nothing known;
  - 30% a strip on one side;
  - 20% an L along two sides;
  - 15% a box hole;
  - 10% scattered tiles.

  The loss counts only the pixels to draw. One network then draws, repairs
  and extends. Known pixels are re-noised to the current level at every
  sampling step, as the model saw them in training.
- **Worlds** (`grow_world`): a canvas filled one screen-sized window at a time,
  half a screen apart (10 columns, 9 rows), left to right and top to bottom.
  Each window knows what is already drawn: nothing, its left half, its top
  half, or both. That is exactly the L and strip cases from training.
- **Schedule.** A cosine schedule (it reaches pure noise at any chain length,
  so the tier caps are safe), shifted toward noise (`noise_shift=4`, every
  level's signal-to-noise ratio divided by 16, as in "simple diffusion" and
  SD3). An 8×8 patch averages 64 pixels, so a tile keeps its identity under
  noise that buries single pixels. On the plain schedule, almost no training
  happens at levels where the layout is still undecided. After about 5k steps
  on Pokémon Red, those weights drew correct tiles in no layout: a bag of
  tiles.
- **Sampling.** Epsilon prediction, ancestral steps (`eta=1`, 250 steps),
  classifier-free guidance 3 on the tileset. Measured on those same weights:
  plain DDIM at guidance 1 gave 0.3% exact game tiles, these settings 89%.
  On the synthetic world at M tier, shift plus these settings raised exact
  tiles from 0.35 to 0.76 and real 4×4 blocks from 0.04 to 0.21.
- **EMA warmup.** The averaged weights warm up as (1+step)/(10+step), up to
  0.999. Without that, a short M run scored weights that were still mostly
  their zero init: held-out 0.65 against 0.022 for the raw weights.
- **Scores** (`evaluate`). Drawn tiles are snapped to the nearest picture of
  the tileset, then measured:
  - `tile_pairs_seen` beside `tile_pairs_seen_real`: share of neighbouring
    tile pairs that sit next to each other somewhere in training. This is the
    "tiles connect" number;
  - `seam_pairs_seen`: the same rate across the seam when right halves are
    drawn from real left halves;
  - `exact_tiles`: share of drawn tiles that are game tiles, not invented;
  - `block_validity`, `novelty` and `distinct_tiles`, as for `tile_diffusion`;
  - the gate metric `eval_loss`: held-out masked epsilon MSE.

  The showcase adds `extend.png`, `world_<tileset>.png` and `new_tiles.png`
  (invented tiles beside their nearest game tile).

First Pokémon Red run (2026-12-15, RTX 4090, 50 epochs, ~34k steps, 82 min of
training). Same sampler for every row; held-out maps; real
screens give 0.99 for pairs and 15.0 distinct tiles:

| weights | eval_loss | tile_pairs_seen | seam_pairs_seen | exact_tiles | block_validity |
|---|---|---|---|---|---|
| plain cosine, epoch 8 | 0.0168 | 0.70 | 0.71 | 0.71 | 0.09 |
| noise_shift 4, epoch 8 | 0.0083 | 0.78 | 0.79 | 0.76 | 0.21 |
| noise_shift 4, epoch 50 | 0.0022 | 0.97 | 0.92 | 1.00 | 0.67 |

The loss columns are not comparable across rows with different schedules.
Novelty is 0.88: one drawn screen in eight is within 10% of a training
screen. Grown 72×80-tile worlds keep 97–99% of their tile pairs seen in the
game. Starting from an empty canvas, they lean toward wide open grass.
Seeded with a real screen, they grow towns, houses, the sea and tree lines.

```bash
uv run python main.py train --model dit --fast_demo                       # synthetic world
uv run python main.py train --model dit --training_tier L --set tile_source=pokered --set heldout_every=2
```
