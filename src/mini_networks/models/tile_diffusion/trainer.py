"""Tile diffusion trainer: Game Boy screens drawn tile by tile."""
from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn.functional as F
import torch.optim as optim
from torch.utils.data import DataLoader, Dataset

from mini_networks.core.config import BaseConfig
from mini_networks.core.data import gameboy
from mini_networks.core.logging.logger import Logger
from mini_networks.core.runtime import BaseTrainer
from mini_networks.models.tile_diffusion.config import TileDiffusionConfig
from mini_networks.models.tile_diffusion.model import TileDiffusionModel

log = logging.getLogger(__name__)

WORLD_FILES = ("tiles.npy", "allowed.npy", "world.json")
NOVEL = 0.1  # a drawn screen is new when over a tenth of its tiles differ from every training screen


class TileScreens(Dataset):
    """(screen [18, 20] picture ids, tileset id) for one split of a world folder."""

    def __init__(self, folder: Path, split: str, sample_limit: int | None = None, seed: int = 0):
        data = np.load(folder / f"screens_{'train' if split == 'train' else 'test'}.npz")
        self.screens, self.tileset = data["screens"], data["tileset"]
        if sample_limit is not None and len(self.screens) > sample_limit:
            keep = np.sort(np.random.default_rng(seed).choice(len(self.screens), sample_limit, replace=False))
            self.screens, self.tileset = self.screens[keep], self.tileset[keep]
        self.folder = folder
        self.tiles = np.load(folder / "tiles.npy")
        self.allowed = np.load(folder / "allowed.npy")
        self.world = json.loads((folder / "world.json").read_text())

    def __len__(self) -> int:
        return len(self.screens)

    def __getitem__(self, i: int):
        return torch.from_numpy(self.screens[i].astype(np.int64)), int(self.tileset[i])


def make_tile_diffusion_dataloader(config: TileDiffusionConfig, split: str = "train") -> DataLoader:
    folder = gameboy.ensure_world(config.data_root, config.tile_source)
    ds = TileScreens(folder, split, config.dataset_sample_limit, config.seed)
    return DataLoader(ds, batch_size=config.effective_batch_size, shuffle=split == "train")


def nearest_visible_fill(screens: torch.Tensor, hidden: torch.Tensor) -> torch.Tensor:
    """Baseline painter: every hidden tile copies the closest visible tile
    (grid distance, same row preferred). screens/hidden [B, H, W]."""
    B, H, W = screens.shape
    r, c = torch.meshgrid(torch.arange(H), torch.arange(W), indexing="ij")
    r, c = r.flatten().float(), c.flatten().float()
    dr, dc = (r[:, None] - r[None]).abs(), (c[:, None] - c[None]).abs()
    dist = (dr + dc + 0.01 * dr).to(screens.device)                          # [HW, HW]
    flat_hidden = hidden.flatten(1)
    cost = dist.unsqueeze(0) + torch.where(flat_hidden, float("inf"), 0.0).unsqueeze(1)
    source = cost.argmin(-1)                                                   # [B, HW]
    filled = screens.flatten(1).gather(1, source)
    return torch.where(flat_hidden, filled, screens.flatten(1)).view(B, H, W)


def distinct_tiles(screens: np.ndarray) -> float:
    """Mean number of different tiles per screen. A screen of one repeated
    block can score block_validity 1; this number shows the collapse."""
    return float(np.mean([len(np.unique(s)) for s in screens]))


def to_images(screens: torch.Tensor, tiles: np.ndarray) -> torch.Tensor:
    """[B, H, W] picture ids -> [B, 1, 8H, 8W] floats in [0, 1] (white = 1)."""
    return torch.stack([torch.from_numpy(gameboy.render(s, tiles)).float() / 255.0
                        for s in screens.cpu().numpy()]).unsqueeze(1)


def save_png(image: np.ndarray, path: Path, scale: int = 2) -> None:
    from PIL import Image

    Image.fromarray(image).resize((image.shape[1] * scale, image.shape[0] * scale), Image.NEAREST).save(path)


class TileDiffusionTrainer(BaseTrainer):
    def __init__(self):
        self.model: TileDiffusionModel | None = None
        self.tiles: np.ndarray | None = None
        self.allowed: np.ndarray | None = None
        self.world: dict | None = None
        self._train_screens: tuple[np.ndarray, np.ndarray] | None = None

    def _build(self, config: TileDiffusionConfig) -> TileDiffusionModel:
        return TileDiffusionModel(len(self.tiles), len(self.world["tilesets"]), config.d_model, config.n_heads,
                                  config.n_layers, config.d_ff, config.dropout).to(config.device)

    def _take_world(self, ds: TileScreens) -> None:
        self.tiles, self.allowed, self.world = ds.tiles, ds.allowed, ds.world

    def train(self, config: BaseConfig, dataloader: DataLoader, logger: Logger) -> None:
        assert isinstance(config, TileDiffusionConfig)
        self._take_world(dataloader.dataset)
        for name in WORLD_FILES:  # first, so a mid-run save can already be loaded and drawn from
            shutil.copy(dataloader.dataset.folder / name, logger.artifact_path(name))
        model = self.model = self._build(config)
        optimizer = optim.AdamW(model.parameters(), lr=config.learning_rate)
        logger.log_config(config.model_dump())
        log.info("  [tile_diffusion] %s: %d training screens, %d pictures, %d tilesets, %.2fM parameters",
                 config.tile_source, len(dataloader.dataset), len(self.tiles), len(self.world["tilesets"]),
                 sum(p.numel() for p in model.parameters()) / 1e6)
        for epoch in range(config.effective_epochs):
            model.train()
            total, n = 0.0, 0
            for screens, tileset in self._iter_train_batches(dataloader, config):
                tokens = model.sequence(screens.to(config.device), tileset.to(config.device))
                loss, _ = model.masked_loss(tokens, t_min=config.mask_ratio_min)
                optimizer.zero_grad()
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                optimizer.step()
                total, n = total + loss.item(), n + 1
            logger.log_metrics(epoch, {"loss": total / max(1, n), "epoch": epoch})
            log.info("  epoch %d  loss %.4f", epoch, total / max(1, n))
        torch.save(model.state_dict(), logger.artifact_path("model.pt"))

    # ------------------------------------------------------------------
    # Evaluation
    # ------------------------------------------------------------------

    def _training_screens(self, config: TileDiffusionConfig) -> tuple[np.ndarray, np.ndarray]:
        if self._train_screens is None:
            data = np.load(gameboy.ensure_world(config.data_root, config.tile_source) / "screens_train.npz")
            self._train_screens = (data["screens"], data["tileset"])
        return self._train_screens

    def evaluate(self, config: BaseConfig, dataloader: DataLoader, logger: Logger) -> dict:
        """On held-out maps: masked CE at t=0.5 (eval_loss), one-shot infill
        accuracy against the copy-the-nearest-visible-tile baseline, and,
        on freshly drawn screens, block_validity, novelty and distinct_tiles
        (beside distinct_tiles_real, the same count on the held-out screens)."""
        assert isinstance(config, TileDiffusionConfig)
        ds = dataloader.dataset
        if self.model is None:
            self._take_world(ds)
            self.model = self._build(config)
        model = self.model
        model.eval()
        allowed = torch.from_numpy(self.allowed).to(config.device)
        g = torch.Generator().manual_seed(0)
        loss = correct = baseline = total = 0.0
        n_batches = 0
        with torch.no_grad():
            for screens, tileset in self._iter_eval_batches(dataloader, config):
                screens, tileset = screens.to(config.device), tileset.to(config.device)
                hidden = (torch.rand(screens.shape, generator=g) < 0.5).to(config.device)
                hidden.view(len(screens), -1)[:, 0] |= ~hidden.view(len(screens), -1).any(1)
                tokens = model.sequence(screens, tileset)
                corrupted = model.sequence(torch.where(hidden, model.mask_id, screens), tileset)
                logits = model(corrupted)[:, 1:]
                ce = F.cross_entropy(logits.reshape(-1, model.n_pictures), tokens[:, 1:].reshape(-1),
                                     reduction="none").view(len(screens), -1)
                flat = hidden.flatten(1)
                loss += ((ce * flat).sum() / flat.sum()).item()
                guess = logits.masked_fill(~allowed[tileset].unsqueeze(1), float("-inf")).argmax(-1)
                correct += ((guess == screens.flatten(1)) & flat).sum().item()
                baseline += ((nearest_visible_fill(screens, hidden) == screens) & hidden).sum().item()
                total += flat.sum().item()
                n_batches += 1
        out = {"eval_loss": loss / max(1, n_batches), "infill_acc": correct / max(1, total),
               "infill_baseline": baseline / max(1, total)}
        out.update(self._score_drawings(config, ds))
        return out

    def _score_drawings(self, config: TileDiffusionConfig, ds: TileScreens) -> dict:
        n = config.limit_steps(config.eval_samples, s_cap=4, m_cap=64)
        rng = np.random.default_rng(config.seed)
        picked = rng.choice(len(ds), size=n) if len(ds) else None
        tilesets = ds.tileset[picked] if len(ds) else rng.integers(0, len(self.world["tilesets"]), n)
        torch.manual_seed(config.seed)
        drawn = self._draw(config, torch.from_numpy(tilesets.astype(np.int64))).numpy()
        train_screens, train_tilesets = self._training_screens(config)
        validity, distance = [], []
        for ts in np.unique(tilesets):
            mine = drawn[tilesets == ts]
            validity.append(gameboy.block_validity(mine, self.world["blocks"][ts]))
            distance.append(gameboy.nearest_distance(mine, train_screens[train_tilesets == ts]))
        validity, distance = np.concatenate(validity), np.concatenate(distance)
        out = {"block_validity": float(validity.mean()), "novelty": float((distance > NOVEL).mean()),
               "distinct_tiles": distinct_tiles(drawn)}
        if len(ds):
            out["distinct_tiles_real"] = distinct_tiles(ds.screens[picked])
        return out

    # ------------------------------------------------------------------
    # Drawing
    # ------------------------------------------------------------------

    def _draw(self, config: TileDiffusionConfig, tileset: torch.Tensor, known: torch.Tensor | None = None,
              temperature: float | None = None) -> torch.Tensor:
        allowed = torch.from_numpy(self.allowed).to(config.device)
        out = []
        for start in range(0, len(tileset), 64):
            part = None if known is None else known[start:start + 64].to(config.device)
            out.append(self.model.generate(tileset[start:start + 64].to(config.device), allowed, part,
                                           steps=config.effective_timesteps,
                                           temperature=config.temperature if temperature is None else temperature,
                                           order_noise=config.order_noise).cpu())
        return torch.cat(out)

    def _tileset_id(self, value) -> int:
        if isinstance(value, str):
            return self.world["tilesets"].index(value)
        return int(value)

    def infer(self, config: BaseConfig, inputs: Any) -> Any:
        """{"n_samples", "tileset"?, "seed"?, "temperature"?} draws new screens;
        {"screen", "keep", "tileset"} inpaints the tiles where keep is False;
        {"screen", "tileset", "scroll": columns, "count"?} scrolls right."""
        assert isinstance(config, TileDiffusionConfig)
        if self.model is None:
            raise RuntimeError("Model not loaded.")
        inputs = inputs if isinstance(inputs, dict) else {}
        torch.manual_seed(int(inputs.get("seed", config.seed)))
        temperature = inputs.get("temperature")
        if "screen" in inputs:
            screen = torch.as_tensor(np.asarray(inputs["screen"]), dtype=torch.long)
            ts = torch.tensor([self._tileset_id(inputs.get("tileset", 0))])
            if "scroll" in inputs:
                panorama = self.scroll(config, screen, int(ts), int(inputs["scroll"]), int(inputs.get("count", 4)))
                return {"panorama": panorama, "image": to_images(panorama[None], self.tiles)}
            keep = torch.as_tensor(np.asarray(inputs["keep"]), dtype=torch.bool)
            filled = self._draw(config, ts, torch.where(keep, screen, -1)[None], temperature)
            return {"screens": filled, "images": to_images(filled, self.tiles)}
        n = int(inputs.get("n_samples", 4))
        if "tileset" in inputs:
            ts = torch.full((n,), self._tileset_id(inputs["tileset"]), dtype=torch.long)
        else:
            ts = torch.randint(0, len(self.world["tilesets"]), (n,))
        drawn = self._draw(config, ts, None, temperature)
        return {"screens": drawn, "tilesets": [self.world["tilesets"][i] for i in ts.tolist()],
                "images": to_images(drawn, self.tiles)}

    def scroll(self, config: TileDiffusionConfig, screen: torch.Tensor, tileset: int, columns: int,
               count: int) -> torch.Tensor:
        """Walk right: shift the screen `columns` tiles left, draw the new
        columns with the rest pinned, repeat. Returns the whole strip [H, W']."""
        strip, current = [screen], screen
        for _ in range(count):
            known = torch.full_like(current, -1)
            known[:, :-columns] = current[:, columns:]
            current = self._draw(config, torch.tensor([tileset]), known[None])[0]
            strip.append(current[:, -columns:])
        return torch.cat(strip, dim=1)

    def load_checkpoint(self, config: BaseConfig, artifacts_dir) -> None:
        assert isinstance(config, TileDiffusionConfig)
        path = Path(artifacts_dir)
        self.tiles = np.load(path / "tiles.npy")
        self.allowed = np.load(path / "allowed.npy")
        self.world = json.loads((path / "world.json").read_text())
        self.model = self._build(config)
        self.model.load_state_dict(torch.load(path / "model.pt", map_location=config.device, weights_only=True))
        self.model.eval()

    # ------------------------------------------------------------------
    # Showcase
    # ------------------------------------------------------------------

    def write_showcase(self, config: TileDiffusionConfig, dataloader: DataLoader, dest: Path) -> list[str]:
        """Real held-out screens beside drawn ones of the same tilesets,
        inpainted screens, and a scrolling strip."""
        ds = dataloader.dataset
        rng = np.random.default_rng(config.seed)
        pick = rng.choice(len(ds), size=min(8, len(ds)), replace=False)
        real = torch.from_numpy(ds.screens[pick].astype(np.int64))
        tilesets = torch.from_numpy(ds.tileset[pick].astype(np.int64))
        torch.manual_seed(config.seed)
        drawn = self._draw(config, tilesets)
        rows = [np.concatenate([gameboy.render(r.numpy(), self.tiles), np.full((144, 8), 255, np.uint8),
                                gameboy.render(d.numpy(), self.tiles)], axis=1) for r, d in zip(real, drawn)]
        save_png(np.concatenate(rows, axis=0), dest / "real_vs_drawn.png")
        names = [self.world["tilesets"][int(t)] for t in tilesets]

        keep = torch.ones(18, 20, dtype=torch.bool)
        keep[5:13, 5:15] = False
        filled = self._draw(config, tilesets[:4], torch.where(keep, real[:4], -1))
        panels = []
        for r, f in zip(real[:4], filled):
            masked = gameboy.render(r.numpy(), self.tiles).copy()
            masked[5 * 8:13 * 8, 5 * 8:15 * 8] = 128
            panels.append(np.concatenate([gameboy.render(r.numpy(), self.tiles), np.full((144, 8), 255, np.uint8),
                                          masked, np.full((144, 8), 255, np.uint8),
                                          gameboy.render(f.numpy(), self.tiles)], axis=1))
        save_png(np.concatenate(panels, axis=0), dest / "inpaint.png")

        strip = self.scroll(config, real[0], int(tilesets[0]), 10, 6)
        save_png(gameboy.render(strip.numpy(), self.tiles), dest / "scroll.png")
        return [f"real_vs_drawn.png: left real held-out screen, right drawn with the same tileset ({', '.join(names)})",
                "inpaint.png: real | centre hidden | centre drawn",
                f"scroll.png: one real screen then 6 drawn steps of 10 columns ({names[0]})"]
