"""DiT trainer: Game Boy screens painted pixel by pixel, worlds grown window by window."""
from __future__ import annotations

import contextlib
import copy
import json
import logging
import math
import shutil
from pathlib import Path
from typing import Any

import numpy as np
import torch
from torch.utils.data import DataLoader

from mini_networks.core.config import BaseConfig
from mini_networks.core.data import gameboy
from mini_networks.core.logging.logger import Logger
from mini_networks.core.runtime import BaseTrainer
from mini_networks.models.dit.config import DiTConfig
from mini_networks.models.dit.model import (PATCH, CosineDiffusion, DiT, ddim_sample, masked_eps_loss,
                                            to_shades, to_signal)
from mini_networks.models.tile_diffusion.trainer import (NOVEL, WORLD_FILES, TileScreens, distinct_tiles,
                                                         save_png)

log = logging.getLogger(__name__)

ROWS, COLS = gameboy.SCREEN_H, gameboy.SCREEN_W        # a screen in tiles: 18 x 20
STEP_ROWS, STEP_COLS = ROWS // 2, COLS // 2            # worlds grow half a screen at a time


def make_dit_dataloader(config: DiTConfig, split: str = "train") -> DataLoader:
    folder = gameboy.ensure_world(config.data_root, config.tile_source)
    ds = TileScreens(folder, split, config.dataset_sample_limit, config.seed)
    return DataLoader(ds, batch_size=config.effective_batch_size, shuffle=split == "train")


def render_pixels(screens: torch.Tensor, tiles: torch.Tensor) -> torch.Tensor:
    """[B, R, C] picture ids -> [B, 8R, 8C] shades, using `tiles` [P, 8, 8]."""
    B, R, C = screens.shape
    return tiles[screens].permute(0, 1, 3, 2, 4).reshape(B, R * PATCH, C * PATCH)


def pixel_mask(tile_mask: torch.Tensor) -> torch.Tensor:
    """[B, R, C] tile mask -> [B, 8R, 8C]."""
    return tile_mask.repeat_interleave(PATCH, dim=1).repeat_interleave(PATCH, dim=2)


def random_known(n: int, rows: int = ROWS, cols: int = COLS,
                 rng: np.random.Generator | None = None) -> torch.Tensor:
    """Which tiles a training screen starts with, [n, rows, cols] bool:
    25% nothing (draw from scratch), 30% a strip on one side (extend
    sideways), 20% a top-and-left L (half of them turned to another corner;
    the top-left one is what growing a world asks for), 15% everything but
    a box (inpaint), 10% scattered tiles."""
    rng = np.random.default_rng() if rng is None else rng
    out = np.zeros((n, rows, cols), dtype=bool)
    for i, k in enumerate(rng.random(n)):
        m = out[i]
        if k < 0.25:
            continue
        if k < 0.55:
            side, w, h = rng.integers(4), rng.integers(2, cols - 1), rng.integers(2, rows - 1)
            if side == 0:
                m[:, :w] = True
            elif side == 1:
                m[:, cols - w:] = True
            elif side == 2:
                m[:h, :] = True
            else:
                m[rows - h:, :] = True
        elif k < 0.75:
            m[:rng.integers(2, rows - 1), :] = True
            m[:, :rng.integers(2, cols - 1)] = True
            if rng.random() < 0.5:
                out[i] = np.flip(m, axis=[(0,), (1,), (0, 1)][rng.integers(3)])
        elif k < 0.90:
            h, w = rng.integers(2, rows - 3), rng.integers(2, cols - 3)
            r, c = rng.integers(0, rows - h + 1), rng.integers(0, cols - w + 1)
            m[:] = True
            m[r: r + h, c: c + w] = False
        else:
            m[:] = rng.random((rows, cols)) < rng.uniform(0.2, 0.8)
    return torch.from_numpy(out)


def pair_keys(screens: np.ndarray, tilesets: np.ndarray, n_pictures: int) -> tuple[np.ndarray, np.ndarray]:
    """Codes for every horizontally and vertically adjacent tile pair, per
    tileset: ([B, R, C-1], [B, R-1, C])."""
    s = screens.astype(np.int64)
    t = np.asarray(tilesets, dtype=np.int64)[:, None, None]
    horizontal = ((t * n_pictures + s[:, :, :-1]) * n_pictures + s[:, :, 1:]) * 2
    vertical = ((t * n_pictures + s[:, :-1, :]) * n_pictures + s[:, 1:, :]) * 2 + 1
    return horizontal, vertical


def to_grey(shades: torch.Tensor) -> torch.Tensor:
    """Shades -> [..., 1, H, W] floats in [0, 1], white = 1."""
    return (3.0 - shades.float()).div(3.0).unsqueeze(-3)


class DiTTrainer(BaseTrainer):
    def __init__(self):
        self.model: DiT | None = None          # the EMA weights: what evaluate, infer and the showcase use
        self.tiles: np.ndarray | None = None
        self.allowed: np.ndarray | None = None
        self.world: dict | None = None
        self._tiles_on: dict[str, torch.Tensor] = {}
        self._train_screens: tuple[np.ndarray, np.ndarray] | None = None
        self._pairs: np.ndarray | None = None

    # ------------------------------------------------------------------
    # Building blocks
    # ------------------------------------------------------------------

    def _build(self, config: DiTConfig) -> DiT:
        return DiT(len(self.world["tilesets"]), config.d_model, config.n_heads, config.n_layers,
                   config.mlp_ratio).to(config.device)

    def _take_world(self, ds: TileScreens) -> None:
        self.tiles, self.allowed, self.world = ds.tiles, ds.allowed, ds.world
        self._tiles_on = {}

    def _tiles(self, device: str) -> torch.Tensor:
        if str(device) not in self._tiles_on:
            self._tiles_on[str(device)] = torch.from_numpy(self.tiles).to(device)
        return self._tiles_on[str(device)]

    @staticmethod
    def _autocast(config: DiTConfig):
        if str(config.device).startswith("cuda"):
            return torch.autocast("cuda", dtype=torch.bfloat16)
        return contextlib.nullcontext()

    @staticmethod
    def _diffusion(config: DiTConfig) -> CosineDiffusion:
        return CosineDiffusion(config.effective_timesteps, config.device, config.noise_shift)

    def _tileset_id(self, value) -> int:
        return self.world["tilesets"].index(value) if isinstance(value, str) else int(value)

    # ------------------------------------------------------------------
    # Training
    # ------------------------------------------------------------------

    def train(self, config: BaseConfig, dataloader: DataLoader, logger: Logger) -> None:
        assert isinstance(config, DiTConfig)
        self._take_world(dataloader.dataset)
        for name in WORLD_FILES:  # first, so a mid-run save can already be loaded and drawn from
            shutil.copy(dataloader.dataset.folder / name, logger.artifact_path(name))
        net = self._build(config)
        ema = self.model = copy.deepcopy(net).requires_grad_(False).eval()
        diffusion = self._diffusion(config)
        optimizer = torch.optim.AdamW(net.parameters(), lr=config.learning_rate, weight_decay=0.0)
        logger.log_config(config.model_dump())
        log.info("  [dit] %s: %d training screens, %d tilesets, %.2fM parameters, %d noise levels",
                 config.tile_source, len(dataloader.dataset), len(self.world["tilesets"]),
                 sum(p.numel() for p in net.parameters()) / 1e6, diffusion.steps)
        heldout = make_dit_dataloader(config, "test") if config.heldout_every > 0 else None
        best, step = math.inf, 0
        tiles = self._tiles(config.device)
        for epoch in range(config.effective_epochs):
            net.train()
            total, n = torch.zeros((), device=config.device), 0
            for screens, tileset in self._iter_train_batches(dataloader, config):
                screens, tileset = screens.to(config.device), tileset.to(config.device)
                x0 = to_signal(render_pixels(screens, tiles))[:, None]
                mask = pixel_mask(random_known(len(screens))).to(config.device)[:, None].float()
                hide = torch.rand(len(tileset), device=config.device) < config.class_dropout
                y = torch.where(hide, torch.full_like(tileset, net.n_classes), tileset)
                with self._autocast(config):
                    loss = masked_eps_loss(net, diffusion, x0, y, mask)
                optimizer.zero_grad(set_to_none=True)
                loss.backward()
                if config.max_grad_norm:
                    torch.nn.utils.clip_grad_norm_(net.parameters(), config.max_grad_norm)
                optimizer.step()
                # the average warms up: early on it follows the net, or a short
                # run (M tier: ~800 steps) would score barely trained weights
                decay = min(config.ema_decay, (1 + step) / (10 + step))
                with torch.no_grad():
                    for e, p in zip(ema.parameters(), net.parameters()):
                        e.lerp_(p, 1.0 - decay)
                step += 1
                total, n = total + loss.detach(), n + 1
            metrics = {"loss": float(total) / max(1, n), "epoch": epoch}
            if heldout is not None and (epoch + 1) % config.heldout_every == 0:
                metrics["heldout_loss"] = self._heldout_loss(config, heldout)
                if metrics["heldout_loss"] < best:
                    best = metrics["heldout_loss"]
                    torch.save(ema.state_dict(), logger.artifact_path("model_ema.pt"))
            logger.log_metrics(epoch, metrics)
            log.info("  epoch %d  %s", epoch, "  ".join(f"{k} {v:.4f}" for k, v in metrics.items() if k != "epoch"))
        torch.save(net.state_dict(), logger.artifact_path("model.pt"))
        if math.isinf(best):
            torch.save(ema.state_dict(), logger.artifact_path("model_ema.pt"))
        else:
            log.info("  [dit] keeping the EMA weights with the best held-out loss, %.4f", best)
            ema.load_state_dict(torch.load(logger.artifact_path("model_ema.pt"), map_location=config.device,
                                           weights_only=True))

    @torch.no_grad()
    def _heldout_loss(self, config: DiTConfig, dataloader: DataLoader) -> float:
        """Masked epsilon MSE with seeded masks, noise levels and noise."""
        model = self.model
        diffusion = self._diffusion(config)
        tiles = self._tiles(config.device)
        g, rng = torch.Generator().manual_seed(0), np.random.default_rng(0)
        total, n = 0.0, 0
        for screens, tileset in self._iter_eval_batches(dataloader, config):
            b = len(screens)
            x0 = to_signal(render_pixels(screens.to(config.device), tiles))[:, None]
            mask = pixel_mask(random_known(b, rng=rng)).to(config.device)[:, None].float()
            t = torch.randint(0, diffusion.steps, (b,), generator=g).to(config.device)
            eps = torch.randn(x0.shape, generator=g).to(config.device)
            with self._autocast(config):
                loss = masked_eps_loss(model, diffusion, x0, tileset.to(config.device), mask, t, eps)
            total, n = total + loss.item() * b, n + b
        return total / max(1, n)

    # ------------------------------------------------------------------
    # Drawing
    # ------------------------------------------------------------------

    def _draw(self, config: DiTConfig, tileset: torch.Tensor, known: torch.Tensor | None = None,
              keep: torch.Tensor | None = None) -> torch.Tensor:
        """Draw screens [B, 144, 160] shades (uint8, CPU). known [B, 144, 160]
        shades and keep [B, 18, 20] tiles say what is already there."""
        diffusion = self._diffusion(config)
        H, W = ROWS * PATCH, COLS * PATCH
        out = []
        for start in range(0, len(tileset), 64):
            y = tileset[start: start + 64].to(config.device)
            if keep is None:
                k_px = torch.zeros(len(y), 1, H, W, device=config.device)
                mask = torch.zeros_like(k_px)
            else:
                k_px = to_signal(known[start: start + 64].to(config.device))[:, None]
                mask = pixel_mask(keep[start: start + 64]).to(config.device)[:, None].float()
            with self._autocast(config):
                x = ddim_sample(self.model, diffusion, y, k_px, mask, config.sample_steps, config.guidance, config.eta)
            out.append(to_shades(x.float())[:, 0].cpu())
        return torch.cat(out)

    def grow_world(self, config: DiTConfig, tileset: int, rows: int, cols: int, n: int = 1,
                   start: torch.Tensor | None = None) -> torch.Tensor:
        """A world [n, 8 rows, 8 cols] of shades, filled one screen-sized
        window at a time, half a screen apart, left to right then top to
        bottom. Each window is drawn knowing what is already there: nothing,
        its left half, its top half, or both. rows/cols (tiles) round up to
        whole half-screen steps. start [144, 160] fixes the top-left screen."""
        rows = ROWS + STEP_ROWS * max(0, math.ceil((rows - ROWS) / STEP_ROWS))
        cols = COLS + STEP_COLS * max(0, math.ceil((cols - COLS) / STEP_COLS))
        canvas = torch.zeros(n, rows * PATCH, cols * PATCH, dtype=torch.uint8)
        filled = torch.zeros(n, rows, cols, dtype=torch.bool)
        if start is not None:
            canvas[:, : ROWS * PATCH, : COLS * PATCH] = start
            filled[:, :ROWS, :COLS] = True
        ts = torch.full((n,), tileset, dtype=torch.long)
        for r in range(0, rows - ROWS + 1, STEP_ROWS):
            for c in range(0, cols - COLS + 1, STEP_COLS):
                keep = filled[:, r: r + ROWS, c: c + COLS]
                if keep.all():
                    continue
                window = (slice(None), slice(r * PATCH, (r + ROWS) * PATCH), slice(c * PATCH, (c + COLS) * PATCH))
                canvas[window] = self._draw(config, ts, canvas[window], keep.clone())
                filled[:, r: r + ROWS, c: c + COLS] = True
        return canvas

    # ------------------------------------------------------------------
    # Scores
    # ------------------------------------------------------------------

    def snap(self, drawn: torch.Tensor, tilesets: torch.Tensor) -> tuple[np.ndarray, np.ndarray]:
        """Each drawn 8x8 tile -> the nearest picture of its tileset (fewest
        differing shades). Returns ids [B, 18, 20] and whether the match is exact."""
        B = drawn.shape[0]
        patches = drawn.view(B, ROWS, PATCH, COLS, PATCH).permute(0, 1, 3, 2, 4).reshape(B, ROWS * COLS, -1).float()
        pictures = torch.from_numpy(self.tiles).view(len(self.tiles), -1).float()
        ids = np.zeros((B, ROWS * COLS), dtype=np.int64)
        exact = np.zeros((B, ROWS * COLS), dtype=bool)
        for t in torch.unique(tilesets).tolist():
            rows = (tilesets == t).nonzero().flatten()
            candidates = torch.from_numpy(np.flatnonzero(self.allowed[t]))
            dist = torch.cdist(patches[rows].reshape(-1, PATCH * PATCH), pictures[candidates], p=1)
            best = dist.min(dim=1)
            ids[rows.numpy()] = candidates[best.indices].view(len(rows), -1).numpy()
            exact[rows.numpy()] = (best.values == 0).view(len(rows), -1).numpy()
        return ids.reshape(B, ROWS, COLS), exact.reshape(B, ROWS, COLS)

    def _training_screens(self, config: DiTConfig) -> tuple[np.ndarray, np.ndarray]:
        if self._train_screens is None:
            data = np.load(gameboy.ensure_world(config.data_root, config.tile_source) / "screens_train.npz")
            self._train_screens = (data["screens"], data["tileset"])
        return self._train_screens

    def _seen_pairs(self, config: DiTConfig) -> np.ndarray:
        """Sorted codes of every adjacent tile pair in the training screens."""
        if self._pairs is None:
            screens, tilesets = self._training_screens(config)
            seen = np.zeros(0, dtype=np.int64)
            for start in range(0, len(screens), 4096):
                h, v = pair_keys(screens[start: start + 4096], tilesets[start: start + 4096], len(self.tiles))
                seen = np.union1d(seen, np.concatenate([h.ravel(), v.ravel()]))
            self._pairs = seen
        return self._pairs

    def pairs_seen(self, config: DiTConfig, screens: np.ndarray, tilesets: np.ndarray) -> float:
        """Share of adjacent tile pairs that sit next to each other somewhere
        in the training screens: do the tiles connect the way the game's do."""
        h, v = pair_keys(screens, tilesets, len(self.tiles))
        keys = np.concatenate([h.ravel(), v.ravel()])
        return float(np.isin(keys, self._seen_pairs(config), assume_unique=False).mean())

    def evaluate(self, config: BaseConfig, dataloader: DataLoader, logger: Logger) -> dict:
        """On held-out maps: masked epsilon MSE (eval_loss); then, on drawn
        screens snapped to the tileset's pictures, tile_pairs_seen (beside
        tile_pairs_seen_real, the held-out screens' rate), seam_pairs_seen
        (right halves drawn from real left halves: pairs across the seam),
        exact_tiles (share that are game tiles, not invented), block_validity,
        novelty and distinct_tiles (beside distinct_tiles_real)."""
        assert isinstance(config, DiTConfig)
        ds = dataloader.dataset
        if self.model is None:
            self._take_world(ds)
            self.model = self._build(config).eval()
        out = {"eval_loss": self._heldout_loss(config, dataloader)}
        n = config.limit_steps(config.eval_samples, s_cap=4, m_cap=32)
        rng = np.random.default_rng(config.seed)
        picked = rng.choice(len(ds), size=n)
        real = ds.screens[picked].astype(np.int64)
        tilesets = ds.tileset[picked].astype(np.int64)
        ts = torch.from_numpy(tilesets)
        torch.manual_seed(config.seed)
        ids, exact = self.snap(self._draw(config, ts), ts)

        real_px = render_pixels(torch.from_numpy(real), torch.from_numpy(self.tiles))
        keep = torch.zeros(n, ROWS, COLS, dtype=torch.bool)
        keep[:, :, : COLS // 2] = True
        extended, _ = self.snap(self._draw(config, ts, real_px, keep), ts)
        h, _ = pair_keys(extended[:, :, COLS // 2 - 1: COLS // 2 + 1], tilesets, len(self.tiles))

        train_screens, train_tilesets = self._training_screens(config)
        validity, distance = [], []
        for t in np.unique(tilesets):
            mine = ids[tilesets == t]
            validity.append(gameboy.block_validity(mine, self.world["blocks"][t]))
            distance.append(gameboy.nearest_distance(mine, train_screens[train_tilesets == t]))
        out.update({
            "tile_pairs_seen": self.pairs_seen(config, ids, tilesets),
            "tile_pairs_seen_real": self.pairs_seen(config, real, tilesets),
            "seam_pairs_seen": float(np.isin(h.ravel(), self._seen_pairs(config)).mean()),
            "exact_tiles": float(exact.mean()),
            "block_validity": float(np.concatenate(validity).mean()),
            "novelty": float((np.concatenate(distance) > NOVEL).mean()),
            "distinct_tiles": distinct_tiles(ids),
            "distinct_tiles_real": distinct_tiles(real),
        })
        return out

    # ------------------------------------------------------------------
    # Inference
    # ------------------------------------------------------------------

    def infer(self, config: BaseConfig, inputs: Any) -> Any:
        """{"n_samples", "tileset"?, "seed"?} draws new screens;
        {"screen": shades [144, 160], "keep": tiles [18, 20], "tileset"} redraws
        the tiles where keep is False; {"world": {"rows", "cols", "n"?},
        "tileset", "start"?: shades [144, 160]} grows worlds (sizes in tiles)."""
        assert isinstance(config, DiTConfig)
        if self.model is None:
            raise RuntimeError("Model not loaded.")
        inputs = inputs if isinstance(inputs, dict) else {}
        torch.manual_seed(int(inputs.get("seed", config.seed)))
        if "world" in inputs:
            spec, ts = inputs["world"], self._tileset_id(inputs.get("tileset", 0))
            start = inputs.get("start")
            start = None if start is None else torch.as_tensor(np.asarray(start), dtype=torch.uint8)
            worlds = self.grow_world(config, ts, int(spec.get("rows", 36)), int(spec.get("cols", 40)),
                                     int(spec.get("n", 1)), start)
            return {"worlds": worlds, "tileset": self.world["tilesets"][ts], "images": to_grey(worlds)}
        if "screen" in inputs:
            screen = torch.as_tensor(np.asarray(inputs["screen"]), dtype=torch.uint8)[None]
            keep = torch.as_tensor(np.asarray(inputs["keep"]), dtype=torch.bool)[None]
            ts = torch.tensor([self._tileset_id(inputs.get("tileset", 0))])
            drawn = self._draw(config, ts, screen, keep)
            return {"screens": drawn, "images": to_grey(drawn)}
        n = int(inputs.get("n_samples", 4))
        if "tileset" in inputs:
            ts = torch.full((n,), self._tileset_id(inputs["tileset"]), dtype=torch.long)
        else:
            ts = torch.randint(0, len(self.world["tilesets"]), (n,))
        drawn = self._draw(config, ts)
        return {"screens": drawn, "tilesets": [self.world["tilesets"][i] for i in ts.tolist()],
                "images": to_grey(drawn)}

    def load_checkpoint(self, config: BaseConfig, artifacts_dir) -> None:
        assert isinstance(config, DiTConfig)
        path = Path(artifacts_dir)
        self.tiles = np.load(path / "tiles.npy")
        self.allowed = np.load(path / "allowed.npy")
        self.world = json.loads((path / "world.json").read_text())
        self._tiles_on = {}
        self.model = self._build(config).eval()
        weights = path / "model_ema.pt" if (path / "model_ema.pt").exists() else path / "model.pt"
        self.model.load_state_dict(torch.load(weights, map_location=config.device, weights_only=True))

    # ------------------------------------------------------------------
    # Showcase
    # ------------------------------------------------------------------

    def write_showcase(self, config: DiTConfig, dataloader: DataLoader, dest: Path) -> list[str]:
        """Real held-out screens beside drawn ones, repaired holes, right
        halves drawn from real left halves, grown worlds, and the most common
        invented tiles beside their nearest game tile."""
        ds = dataloader.dataset
        rng = np.random.default_rng(config.seed)
        pick = rng.choice(len(ds), size=min(8, len(ds)), replace=False)
        real_ids = torch.from_numpy(ds.screens[pick].astype(np.int64))
        real = render_pixels(real_ids, torch.from_numpy(self.tiles))
        ts = torch.from_numpy(ds.tileset[pick].astype(np.int64))
        names = [self.world["tilesets"][int(t)] for t in ts]
        torch.manual_seed(config.seed)
        drawn = self._draw(config, ts)
        gap = np.full((ROWS * PATCH, 8), 255, np.uint8)

        def img(shades: torch.Tensor) -> np.ndarray:
            return np.asarray(gameboy.SHADES, dtype=np.uint8)[shades.numpy()]

        save_png(np.concatenate([np.concatenate([img(r), gap, img(d)], 1) for r, d in zip(real, drawn)]),
                 dest / "real_vs_drawn.png")

        hole = torch.ones(ROWS, COLS, dtype=torch.bool)
        hole[5:13, 5:15] = False
        k = min(4, len(pick))
        filled = self._draw(config, ts[:k], real[:k], hole.expand(k, -1, -1).clone())
        rows = []
        for r, f in zip(real[:k], filled):
            masked = img(r).copy()
            masked[5 * PATCH: 13 * PATCH, 5 * PATCH: 15 * PATCH] = 128
            rows.append(np.concatenate([img(r), gap, masked, gap, img(f)], 1))
        save_png(np.concatenate(rows), dest / "inpaint.png")

        half = torch.zeros(k, ROWS, COLS, dtype=torch.bool)
        half[:, :, : COLS // 2] = True
        extended = self._draw(config, ts[:k], real[:k], half)
        save_png(np.concatenate([np.concatenate([img(r), gap, img(e)], 1) for r, e in zip(real[:k], extended)]),
                 dest / "extend.png")

        lines = [f"real_vs_drawn.png: left real held-out screen, right drawn with the same tileset ({', '.join(names)})",
                 "inpaint.png: real | centre hidden | centre drawn",
                 "extend.png: real | left half kept, right half drawn"]
        steps = config.limit_steps(5, s_cap=1, m_cap=2)
        counts = np.bincount(self._training_screens(config)[1], minlength=len(self.world["tilesets"]))
        for t in np.argsort(-counts)[:2]:
            world = self.grow_world(config, int(t), ROWS + STEP_ROWS * steps, COLS + STEP_COLS * steps, n=1)[0]
            name = self.world["tilesets"][int(t)]
            save_png(img(world), dest / f"world_{name}.png", scale=1)
            lines.append(f"world_{name}.png: a {world.shape[1]}x{world.shape[0]} world grown half a screen at a time")

        ids, exact = self.snap(drawn, ts)
        patches = drawn.view(len(drawn), ROWS, PATCH, COLS, PATCH).permute(0, 1, 3, 2, 4).reshape(-1, PATCH, PATCH)
        invented = patches[torch.from_numpy(~exact.reshape(-1))]
        if len(invented):
            unique, counts = torch.unique(invented.reshape(len(invented), -1), dim=0, return_counts=True)
            top = unique[torch.argsort(counts, descending=True)[:32]].view(-1, PATCH, PATCH)
            nearest = ids.reshape(-1)[~exact.reshape(-1)]
            pairs = []
            for tile in top:
                match = (invented.reshape(len(invented), -1) == tile.reshape(1, -1)).all(1).nonzero()[0, 0]
                pairs.append(np.concatenate([img(tile), np.full((PATCH, 2), 128, np.uint8),
                                             np.asarray(gameboy.SHADES, np.uint8)[self.tiles[nearest[int(match)]]]], 1))
            sheet = np.concatenate([np.pad(p, 2, constant_values=255) for p in pairs], 1)
            save_png(sheet, dest / "new_tiles.png", scale=6)
            lines.append(f"new_tiles.png: the {len(pairs)} most common invented tiles, each beside its nearest game tile")
        return lines
