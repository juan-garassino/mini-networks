#!/usr/bin/env python
"""Train the zoo on this machine, one model after another, with a live terminal dashboard.

    uv run python scripts/train_loop.py --calibrate   # time every model on GPU and CPU, estimate the full train
    uv run python scripts/train_loop.py --nano        # a few minutes: see every model's logs and outputs
    uv run python scripts/train_loop.py --tier M      # every model on the budget its champion got
    uv run python scripts/train_loop.py               # the full train
    uv run python scripts/train_loop.py --models gan,dino --rounds 20

Every model prints the same one-line report per round, whatever its trainer logs. When all
models have trained, inference runs for all of them: its quality against the gate's bar on
data it never saw, and a strip of pictures or a sample of what it makes.

Everything one session produces lives in one folder (runs/training/latest points at the
newest; champions in runs/champions/ are never touched):

    runs/training/<timestamp>/
      session.log  rounds.jsonl  settings.json  session.svg (the terminal, as you saw it)  prints/
      <model>/  metrics.jsonl  config.yaml  artifacts/  inference/

Trainers are not modified. Each <model>/ is a normal run, so the playground reads it. Live
progress comes from a counting wrapper around the dataloader and a hook on Tensor.backward,
because trainers report only once per epoch and some build their own loops.
"""
from __future__ import annotations

import argparse
import contextlib
import gc
import json
import logging
import math
import random
import re
import os
import shutil
import signal
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from itertools import islice, zip_longest
from pathlib import Path
from typing import Any, Callable, Iterable

from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from mini_networks.core.logging.mlflow_sink import (
    LOCAL_TRACKER,
    TRACKING_URI_ENV,
    attach_results,
    close_abandoned_runs,
    is_mlflow_enabled,
    tracker_is_up,
)

log = logging.getLogger(__name__)

# The playground's warm dusk palette.
PEACH, LILAC, MINT, ROSE, BUTTER, DIM = "#f4c9a8", "#c6b8f0", "#9fe6cf", "#f4a0b0", "#fdeccb", "#857f9c"
EDGE = "#4b4868"
RAMP = ((28, 24, 44), (74, 54, 104), (138, 95, 158), (224, 163, 168), (253, 236, 203))  # dark to light
SPARKS = "▁▂▃▄▅▆▇█"

# Which logged number headlines a round, in order of preference.
PRIMARY = ("loss", "ppo_loss", "grpo_loss", "dpo_loss", "finetune_loss", "pretrain_loss", "g_loss", "policy_loss", "episode_reward")
NOT_METRICS = {"epoch", "stage", "step", "n_pairs", "epsilon"}

METRIC_WORDS = {
    "judge_score": "a classifier's belief in its samples x digits it covers",
    "eval_loss": "error on data it never saw",
    "accuracy": "share it gets right on data it never saw",
    "eval_accuracy": "share it gets right on data it never saw",
    "eval_iou": "overlap with the true mask on data it never saw",
    "success_rate": "share of episodes it wins",
    "psnr": "image fidelity in decibels",
}
CHARACTER_MODELS = {"transformer", "moe", "mamba", "delta_attention", "compressed_attention", "rnn", "rag", "rlhf", "grpo", "dpo", "text_seq2seq", "engram", "looped_transformer", "looped_transformer_v2"}
TEXT_CARDS = CHARACTER_MODELS | {"text_diffusion", "grokking", "alphazero"}  # no picture: they fill the card with text


# ---------------------------------------------------------------- pure helpers

def sparkline(values: Iterable[float], width: int = 24) -> str:
    """Unicode sparkline of the last `width` values, scaled to their own range."""
    vals = [v for v in list(values)[-width:] if math.isfinite(v)]
    if not vals:
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    return "".join(SPARKS[min(len(SPARKS) - 1, int((v - lo) / span * len(SPARKS)))] for v in vals)


def clock(seconds: float | None) -> str:
    if seconds is None or seconds != seconds or seconds < 0:
        return "--"
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    if s < 86400:
        return f"{s // 3600}h {s % 3600 // 60:02d}m"
    return f"{s // 86400}d {s % 86400 // 3600:02d}h"


def number(v: float) -> str:
    return f"{v:,.0f}" if abs(v) >= 1000 else f"{v:.4f}"


def bar_verdict(value: float | None, bar: float | None, higher_is_better: bool) -> bool | None:
    """True/False against the bar; None when there is no value or no bar at this tier."""
    if value is None or bar is None:
        return None
    return value >= bar if higher_is_better else value <= bar


def numeric_metrics(metrics: dict) -> dict[str, float]:
    return {k: float(v) for k, v in metrics.items() if k not in NOT_METRICS and isinstance(v, (int, float)) and not isinstance(v, bool)}


def choose_primary(metrics: dict[str, float]) -> str | None:
    """The number that headlines a round: the training objective if we recognise it."""
    for key in PRIMARY:
        if key in metrics:
            return key
    return next(iter(metrics), None)


def lower_is_better(key: str) -> bool:
    return not any(word in key for word in ("reward", "accuracy", "success", "psnr", "iou"))


def estimate_seconds(rate: float | None, batches_per_epoch: int, epochs: int, run_seconds: float | None, run_epochs: int) -> tuple[float | None, bool]:
    """Time for `epochs`, and whether it is rough. Models whose loader isn't their real
    loop (RL, graphs, games) scale from the measured run instead of from batches/s."""
    if rate and batches_per_epoch >= 10:
        return batches_per_epoch * epochs / rate, False
    if run_seconds is not None:
        return run_seconds * epochs / max(1, run_epochs), True
    return None, True


# what `make train` trains: the models where more budget has something to show. `--models all` is the whole zoo.
# models whose output is a picture: they train first, and show how a sample improves round by round
PICTURE_MODELS = ("unet_ae", "segmentation", "detection", "vae", "pixelcnn", "gan", "diffusion", "tile_diffusion", "dit", "sam", "nerf", "simclr", "vision_embed", "clip", "dino")
# text models whose rounds are real passes: their writing is captured round by round too
WRITING_MODELS = ("transformer", "moe", "mamba", "rnn", "text_diffusion", "engram", "looped_transformer", "looped_transformer_v2", "loopformer", "rayuela", "compressed_attention", "delta_attention")
# its masked-token loss is another unit than next-token loss, so the transformer can't be its yardstick
NOT_NEXT_TOKEN = ("text_diffusion",)
PICKED = (
    *PICTURE_MODELS,
    "transformer", "moe", "mamba", "rnn", "text_diffusion", "engram", "looped_transformer", "loopformer", "rayuela",
    "compressed_attention", "delta_attention", "grokking", "gnn", "alphazero",
    "rl_maze", "reinforce", "rlhf", "grpo", "dpo", "lora",
)
TILE_PX = 16  # 8 text rows of half-blocks
FIT_MAX_PX = 28  # MNIST's own size: larger only blurs
CARD_TILES = 4
CARD_WIDTH = CARD_TILES * TILE_PX + CARD_TILES - 1 + 4  # the strip, a space either side, the border
CARD_ROWS = 14  # the border, 2 rows of score, 8 of picture, 2 of notes
TEXT_CARD_LINES = 6  # of what a model wrote; a game board or a list of sums can run long
GRID_PAD = 2  # torchvision make_grid's default padding
# what a card shows when a model saves more than one sheet, or several that read best interleaved
CARD_PICTURES = {"vae": ("recon_pairs.png",), "segmentation": ("inputs.png", "masks.png"), "unet_ae": ("inputs.png", "recon.png"), "detection": ("boxes.png",), "nerf": ("turntable.png",)}
# Game Boy models save rows of "real screen | gap | drawn screen": their cards show the drawn ones
DRAWN_SHEETS = {"tile_diffusion": "real_vs_drawn.png", "dit": "real_vs_drawn.png"}
# in a round-by-round strip: which tile of a model's card changes as it learns. Those past the
# first show their input (tile 0) once, before the rounds
ROUND_TILE = {"segmentation": 1, "unet_ae": 1, "vae": 1, "sam": 1, "simclr": 1, "vision_embed": 1, "dino": 1}
OVERNIGHT_STEPS = 2000  # batches per round for `make train`: a full pass of MNIST, but a sane cut of the text models' 34,853
# models that count their own steps, games or episodes: (config field, its M cap in the trainer)
OWN_LOOPS = {"grokking": ("n_train_steps", 20_000), "alphazero": ("n_games", 200), "rl_maze": ("n_episodes", 300), "reinforce": ("n_episodes", 300)}


def passes_over_loader(config: Any) -> int:
    """Full passes a trainer makes over its loader: those with a pretrain phase count that, not epochs."""
    pretrain = getattr(config, "pretrain_epochs", 0) + getattr(config, "finetune_epochs", 0)
    return pretrain or config.effective_epochs


def ramp_rgb(v: float) -> tuple[int, int, int]:
    v = max(0.0, min(1.0, float(v))) * (len(RAMP) - 1)
    i = min(int(v), len(RAMP) - 2)
    k = v - i
    a, b = RAMP[i], RAMP[i + 1]
    return (round(a[0] + (b[0] - a[0]) * k), round(a[1] + (b[1] - a[1]) * k), round(a[2] + (b[2] - a[2]) * k))


def tiles_of(path: str | Path) -> list[Any]:
    """A saved picture as a list of images: a make_grid sheet splits into its tiles,
    anything else is one tile. A grid is told by its evenly spaced rows and columns of padding."""
    from PIL import Image

    img = Image.open(path).convert("RGB")
    w, h = img.size
    px = img.load()
    pad = px[0, 0]
    for pitch in range(12, min(w, h)):
        if (w - GRID_PAD) % pitch or (h - GRID_PAD) % pitch:
            continue
        lines_x = [x + d for x in range(0, w - 1, pitch) for d in range(GRID_PAD)]
        lines_y = [y + d for y in range(0, h - 1, pitch) for d in range(GRID_PAD)]
        if all(px[x, y] == pad for x in lines_x for y in range(h)) and all(px[x, y] == pad for y in lines_y for x in range(w)):
            return [img.crop((x + GRID_PAD, y + GRID_PAD, x + pitch, y + pitch)) for y in range(0, h - GRID_PAD, pitch) for x in range(0, w - GRID_PAD, pitch)]
    return [img]


def drawn_screens(path: str | Path) -> list[Any]:
    """The drawn screens of a "real | gap | drawn" sheet: 160 + 8 + 160 Game Boy pixels across, 144 down."""
    from PIL import Image

    img = Image.open(path).convert("RGB")
    w, h = img.size
    sw, sh = round(160 * w / 328), round(144 * w / 328)
    return [img.crop((w - sw, y, w, y + sh)) for y in range(0, h - sh + 1, sh)]


def choose_tiles(name: str, pictures: list[Path]) -> list[Any]:
    """The tiles a model's card shows. Most models save one sheet; some save several, or show best in pairs."""
    by_name = {p.name: p for p in pictures}
    if DRAWN_SHEETS.get(name) in by_name:
        return drawn_screens(by_name[DRAWN_SHEETS[name]])
    wanted = [by_name[n] for n in CARD_PICTURES.get(name, ()) if n in by_name] or pictures[:1]
    sheets = [tiles_of(p) for p in wanted]
    return [tile for group in zip_longest(*sheets) for tile in group if tile is not None]


def evenly(items: list, count: int) -> list:
    """At most `count` items spread evenly, always keeping the first and the last."""
    if len(items) <= count:
        return items
    if count == 1:
        return items[-1:]
    return [items[round(i * (len(items) - 1) / (count - 1))] for i in range(count)]


def filmstrip(tiles: list[Any], count: int = CARD_TILES) -> Text:
    """Tiles as half-block characters, always the same rectangle: `count` square tiles of
    TILE_PX on a dark ground, greyscale drawn in the dusk ramp, fewer tiles centred."""
    from PIL import Image

    width = count * TILE_PX + count - 1
    sheet = Image.new("RGB", (width, TILE_PX), (0, 0, 0))
    shown = tiles[:count]
    used = len(shown) * TILE_PX + len(shown) - 1
    x = (width - used) // 2
    for tile in shown:
        sheet.paste(tile.resize((TILE_PX, TILE_PX), Image.BOX), (x, 0))
        x += TILE_PX + 1
    return half_blocks(sheet)


def half_blocks(sheet: Any) -> Text:
    """An image as half-block characters, greyscale drawn in the dusk ramp."""
    px = sheet.load()
    width, height = sheet.size

    def colour(x: int, y: int) -> tuple[int, int, int]:
        r, g, b = px[x, y]
        return ramp_rgb(r / 255) if abs(r - g) < 6 and abs(g - b) < 6 else (r, g, b)

    out = Text(no_wrap=True)
    for y in range(0, height, 2):
        for x in range(width):
            t, b = colour(x, y), colour(x, y + 1)
            out.append("▀", style=f"rgb({t[0]},{t[1]},{t[2]}) on rgb({b[0]},{b[1]},{b[2]})")
        if y + 2 < height:
            out.append("\n")
    return out


def slots_across(width: int) -> int:
    """How many tiles fit a width at the usual size or larger."""
    return max(1, (width + 1) // (TILE_PX + 1))


def fit_strip(tiles: list[Any], width: int, slots: int | None = None, max_px: int = FIT_MAX_PX) -> Text:
    """Tiles spread over exactly `width` characters, grown to fill it. `slots` sets the tile size,
    so strips side by side stay level even when one has fewer tiles; those sit centred."""
    from PIL import Image

    slots = slots or len(tiles)
    px = max(2, min(max_px, (width - (slots - 1)) // slots))
    px -= px % 2  # half-blocks draw two pixels per row
    sheet = Image.new("RGB", (width, px), (0, 0, 0))
    pitch = min((width - px) / (slots - 1), px * 1.5) if slots > 1 else 0.0  # a few tiles stay together
    shown = tiles[:slots]
    start = (width - px - (len(shown) - 1) * pitch) / 2
    for i, tile in enumerate(shown):
        sheet.paste(tile.resize((px, px), Image.BOX), (round(start + i * pitch), 0))
    return half_blocks(sheet)


def tidy_line(line: str) -> str:
    """Summary lines read better without float noise: 0.041666666666666664 is 0.0417."""
    return re.sub(r"-?\d+\.\d{4,}", lambda m: f"{float(m.group()):.4g}", line)


def card_notes(lines: list[str]) -> list[str]:
    """Numbers before captions: the caption of a picture you're looking at says the least."""
    # a card shows only the drawn half of a "real | drawn" sheet, so its caption says so
    lines = [line.replace("left real held-out screen, right drawn with the same tileset", "screens drawn with the tilesets of real held-out ones") for line in lines]
    keep = [tidy_line(line) for line in lines if line.strip() and not line.startswith("saved") and not line.rstrip().endswith(".png") and "image grid" not in line]
    return sorted(keep, key=lambda line: ".png:" in line)


class Gallery:
    """Inference cards, one row at a time as they finish, as many across as the terminal fits."""

    def __init__(self, dash: Any):
        self.dash, self.row = dash, []
        self.across = max(1, (dash.console.width + 1) // (CARD_WIDTH + 1))
        self.width = (dash.console.width + 1) // self.across - 1  # cards share the whole terminal

    def add(self, card: Any) -> None:
        self.row.append(card)
        if len(self.row) >= self.across:
            self.flush()

    def full_width(self, card: Any) -> None:
        self.flush()
        self.dash.show(card)

    def flush(self) -> None:
        if self.row:
            grid = Table.grid(padding=(0, 1))
            for card in self.row:
                grid.add_column(width=self.width)
            grid.add_row(*self.row)
            self.dash.show(grid)
            self.row = []


class NonFiniteLoss(RuntimeError):
    """Training produced NaN or infinity; carrying on would only waste the time."""


class TimeLimit(Exception):
    """A calibration run reached its time limit; its measurements still count."""


class CappedDataset:
    """A fixed random part of a dataset, for trainers that build their own loader from
    `dataloader.dataset`: without it they'd ignore the step cap. Attributes pass through."""

    def __init__(self, dataset: Any, size: int, seed: int = 0):
        self._dataset = dataset
        self._order = random.Random(seed).sample(range(len(dataset)), min(size, len(dataset)))

    def __len__(self) -> int:
        return len(self._order)

    def __getitem__(self, i: int) -> Any:
        return self._dataset[self._order[i]]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._dataset, name)


class TrackedLoader:
    """A dataloader that counts batches and can stop early; everything else passes through."""

    def __init__(self, loader: Any, limit: int | None = None, on_batch: Callable[[], None] | None = None):
        self._loader = loader
        self._limit = limit
        self._on_batch = on_batch

    def __len__(self) -> int:
        n = len(self._loader)
        return n if self._limit is None else min(n, self._limit)

    def __iter__(self):
        for batch in islice(iter(self._loader), len(self)):
            yield batch
            if self._on_batch is not None:
                self._on_batch()

    @property
    def dataset(self) -> Any:
        full = self._loader.dataset
        if self._limit is None or self._limit >= len(self._loader):
            return full
        return CappedDataset(full, self._limit * self._loader.batch_size)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._loader, name)


@dataclass
class Track:
    """Everything the dashboard knows about one model's training."""

    name: str
    device: str = "cpu"
    label: str = ""
    status: str = "waiting"  # waiting | training | inference | done | failed | stopped
    rounds: int = 0
    round: int = 0
    batches: int = 0
    backwards: int = 0
    expected: int | None = None
    live_key: str | None = None
    live_value: float | None = None
    trend: list = field(default_factory=list)
    history: dict = field(default_factory=dict)
    first_primary: tuple | None = None
    last_primary: tuple | None = None
    started: float | None = None
    finished: float | None = None
    warm_at: tuple | None = None  # (time, count) once warmed up, for a clean rate
    last_print: float = 0.0
    last_save: float = 0.0
    speed_mark: tuple | None = None
    speed: float = 0.0
    config: Any = None
    run_dir: str | None = None
    mlflow_run_id: str | None = None
    round_input: Any = None
    round_tiles: list = field(default_factory=list)
    finished_training: bool = False
    metric_key: str | None = None
    quality: float | None = None
    bar: float | None = None
    bar_from: str | None = None  # a model whose result is the bar (the transformer on Cortázar), else the gate's
    higher_is_better: bool = False
    error: str | None = None

    @property
    def count(self) -> int:
        """Training steps so far; own-loop trainers bypass the loader, so fall back to backward()."""
        return self.batches or self.backwards

    @property
    def seconds(self) -> float:
        if self.started is None:
            return 0.0
        return (self.finished or time.perf_counter()) - self.started

    def clean_rate(self) -> float | None:
        """Steps per second after warm-up, so loading the data doesn't drag the number down."""
        if self.warm_at is None or self.finished is None:
            return None
        steps = self.count - self.warm_at[1]
        spent = self.finished - self.warm_at[0]
        return steps / spent if steps > 0 and spent > 0 else None


# ---------------------------------------------------------------- the dashboard

class Dashboard:
    VISIBLE_ROWS = 7

    def __init__(self, tracks: list[Track], args: argparse.Namespace, machine: str, log_path: Path):
        self.tracks = tracks
        self.args = args
        self.machine = machine
        self.console = Console()
        # the SVG records only what scrolls, not every redraw of the live panel
        self.recorder = Console(record=True, file=open(os.devnull, "w"), width=self.console.width, force_terminal=True, color_system="truecolor")
        self._file = open(log_path, "a")  # a restart after a crash carries on in the same log
        self.plain = Console(file=self._file, width=170, no_color=True, force_terminal=False)
        self.start = time.perf_counter()
        self._cpu = (time.process_time(), time.perf_counter())
        self.cpu_cores = 0.0
        self.note = ""
        self._note_since = time.perf_counter()

    def close(self) -> None:
        self._file.close()

    def print(self, renderable: Any, plain: str | None = None) -> None:
        """Scroll something above the live panel; `plain` is its text for session.log."""
        self.show(renderable)
        self.log_plain(plain if plain is not None else renderable)

    def show(self, renderable: Any) -> None:
        self.console.print(renderable)
        self.recorder.print(renderable)

    def log_plain(self, renderable: Any) -> None:
        self.plain.print(renderable)
        self._file.flush()

    def set_note(self, text: str) -> None:
        self.note, self._note_since = text, time.perf_counter()

    def _system(self) -> str:
        import resource

        import torch

        cpu, wall = time.process_time(), time.perf_counter()
        if wall - self._cpu[1] > 0.8:
            self.cpu_cores = (cpu - self._cpu[0]) / (wall - self._cpu[1])
            self._cpu = (cpu, wall)
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1 << 30)
        if sys.platform != "darwin":
            peak *= 1024
        parts = [f"CPU {self.cpu_cores:.1f} cores", f"RAM peak {peak:.1f} GB"]
        if torch.backends.mps.is_available():
            parts.append(f"GPU memory {torch.mps.driver_allocated_memory() / (1 << 30):.1f} GB")
        return "  ·  ".join(parts)

    def __rich__(self) -> Any:
        try:
            return self._panel()
        except Exception:  # a drawing glitch must never stop a training run
            log.debug("dashboard frame skipped", exc_info=True)
            return Text("training...", style=DIM)

    def _window(self) -> tuple[list[Track], int, int]:
        """Only a few rows fit: recent, current, next."""
        cur = next((i for i, t in enumerate(self.tracks) if t.status in ("training", "inference")), None)
        if cur is None:
            cur = sum(t.status != "waiting" for t in self.tracks)
        lo = max(0, min(cur - 2, len(self.tracks) - self.VISIBLE_ROWS))
        hi = min(len(self.tracks), lo + self.VISIBLE_ROWS)
        return self.tracks[lo:hi], lo, len(self.tracks) - hi

    def _panel(self) -> Panel:
        table = Table.grid(padding=(0, 2))
        for _ in range(7):
            table.add_column(no_wrap=True)
        shown, before, after = self._window()
        for t in shown:
            colour = {"training": MINT, "inference": PEACH, "done": LILAC, "failed": ROSE, "stopped": ROSE}.get(t.status, DIM)
            table.add_row(
                f"[bold {colour}]{t.label or t.name}[/]",
                f"[{colour}]{t.status}[/]",
                f"[{DIM}]{t.device}[/]" if t.started else "",
                f"{t.live_key} {number(t.live_value)}" if t.live_value is not None and t.live_key else "",
                f"[{PEACH}]{sparkline(t.trend, 16)}[/]",
                f"{t.speed:.1f}/s" if t.status == "training" and t.speed else "",
                f"[{DIM}]{clock(t.seconds)}[/]" if t.started else "",
            )
        rows: list[Any] = []
        if before:
            rows.append(Text(f"{before} finished above", style=DIM))
        rows.append(table)
        if after:
            rows.append(Text(f"{after} more waiting", style=DIM))
        cur = next((t for t in self.tracks if t.status in ("training", "inference")), None)
        rows.append(Text(""))
        if cur is not None and cur.status == "training":
            self._update_speed(cur)
            if cur.expected and cur.count <= cur.expected:
                eta = (cur.expected - cur.count) / cur.speed if cur.speed else None
                line = Table.grid(padding=(0, 1))
                line.add_column(width=34)
                line.add_column(no_wrap=True)
                line.add_row(
                    ProgressBar(total=cur.expected, completed=cur.count, width=34, complete_style=MINT, finished_style=MINT, style="#3a3650"),
                    f"[{BUTTER}]{cur.count:,}/{cur.expected:,}[/] steps  ·  [{BUTTER}]{cur.speed:.1f}[/]/s  ·  {cur.name} ends in [{BUTTER}]{clock(eta)}[/]",
                )
                rows.append(line)
            else:
                rows.append(Text.from_markup(f"[{BUTTER}]{cur.count:,}[/] steps  ·  [{BUTTER}]{cur.speed:.1f}[/]/s"))
        elif cur is not None:
            rows.append(Text(f"{cur.name}: {self.note}  ({clock(time.perf_counter() - self._note_since)})", style=PEACH))
        rows.append(Text(self._system(), style=DIM))
        title = f"[bold {BUTTER}]train loop[/]  [{DIM}]{self.machine}  ·  tier {self.args.tier}  ·  {clock(time.perf_counter() - self.start)}[/]"
        return Panel(Group(*rows), title=title, title_align="left", border_style=EDGE, padding=(0, 1))

    @staticmethod
    def _update_speed(t: Track) -> None:
        now = time.perf_counter()
        if t.speed_mark is None:
            t.speed_mark = (now, t.count)
        elif now - t.speed_mark[0] >= 1.0:
            t.speed = (t.count - t.speed_mark[1]) / (now - t.speed_mark[0])
            t.speed_mark = (now, t.count)


def round_line(t: Track, width: int, step: int, metrics: dict[str, float]) -> Text:
    """One model's round, in the same columns for every model in the zoo."""
    key = choose_primary(metrics) or "?"
    value = metrics.get(key, float("nan"))
    previous = t.history.get(key, [None])[-1]
    for k, v in metrics.items():
        t.history.setdefault(k, []).append(v)
    if t.first_primary is None or t.first_primary[0] != key:
        t.first_primary = (key, value)
    t.last_primary = (key, value)
    t.trend = t.history[key]

    change, change_style = "", DIM
    is_round = step + 1 <= t.rounds  # past that it's an episode counter, and episodes are noise
    if previous and is_round:
        pct = (value - previous) / abs(previous) * 100
        change = f"{'▼' if pct < 0 else '▲'} {min(abs(pct), 999):.0f}%"
        change_style = MINT if (pct < 0) == lower_is_better(key) else ROSE
    extras = "  ".join(f"{k} {number(v)}" for k, v in metrics.items() if k != key)
    position = f"{step + 1}/{t.rounds}" if is_round else f"{step + 1}"
    out = Text(no_wrap=True, overflow="ellipsis")
    out.append(f"{t.name:<{width}}  ", style=f"bold {LILAC}")
    out.append(f"{position:>7}  ", style=DIM)
    out.append(f"{key:<14}", style=DIM)
    out.append(f"{number(value):>9}  ", style=f"bold {BUTTER}")
    out.append(f"{change:<7}", style=change_style)
    out.append(f"{sparkline(t.history[key], 10):<11}", style=PEACH)
    out.append(f"{t.count:>8,} steps {clock(t.seconds):>8}  ", style=DIM)
    out.append(extras, style=DIM)
    return out


def resolve_device(wanted: str, name: str = "", calibration: dict | None = None) -> str:
    """auto = the faster device measured for this model, else the best this machine has."""
    import torch

    if wanted != "auto":
        return wanted
    best = (calibration or {}).get("models", {}).get(name, {}).get("best")
    if best:
        return best
    if torch.backends.mps.is_available():
        return "mps"
    return "cuda" if torch.cuda.is_available() else "cpu"


def latest_weights(root: str, name: str) -> Path | None:
    """`name`'s weights from the newest real session, or None. Nano runs don't count."""
    base = Path(root) / "training"
    if not base.is_dir():
        return None
    real = (p for p in base.iterdir() if p.is_dir() and not p.is_symlink() and not p.name.endswith(("-nano", "-calibration")))
    for session in sorted(real, reverse=True):
        weights = session / name / "artifacts" / "model.pt"
        if weights.exists():
            return weights
    return None


# ---------------------------------------------------------------- training one model

def snapshot(trainer: Any, logger: Any) -> None:
    """Best-effort weights mid-run, so a stop loses minutes, not hours. Trainers overwrite these."""
    import torch

    for attribute, filename in (("model", "model.pt"), ("generator", "generator.pt"), ("discriminator", "discriminator.pt")):
        model = getattr(trainer, attribute, None)
        if isinstance(model, torch.nn.Module):
            torch.save(model.state_dict(), logger.artifact_path(filename))
    ema = getattr(trainer, "ema", None)
    if ema is not None and hasattr(ema, "state_dict"):
        torch.save(ema.state_dict(), logger.artifact_path("model_ema.pt"))
    tokenizer = getattr(trainer, "tokenizer", None)
    if tokenizer is not None and hasattr(tokenizer, "save"):
        tokenizer.save(str(logger.artifact_path("tokenizer.json")))


def capture_round(t: Track, trainer: Any, logger: Any, config: Any, fn: Callable, TrainerClass: Any, still_training: bool = True) -> None:
    """What the model draws right now, on the same sample each round. A copy loaded from a mid-run
    save does the drawing, and the random state is put back, so training carries on as if nothing
    happened. Never allowed to stop a training."""
    import numpy as np
    import torch

    from mini_networks.colab.showcase import save_model_showcase

    states = (torch.get_rng_state(), random.getstate(), np.random.get_state(), torch.mps.get_rng_state() if torch.backends.mps.is_available() else None)
    try:
        if still_training:  # once trained, what's on disk is final: EMA weights, not the live ones
            snapshot(trainer, logger)
        artist = TrainerClass()
        artist.load_checkpoint(config, logger.artifacts_dir)
        dest = Path(logger.run_dir) / "rounds" / f"r{t.round:03d}"
        torch.manual_seed(config.seed)
        save_model_showcase(t.name, artist, config, fn, dest)
        if t.name not in PICTURE_MODELS:  # its summary.txt has this round's writing
            return
        tiles = choose_tiles(t.name, sorted(dest.glob("*.png")))
        index = ROUND_TILE.get(t.name, 0)
        if index and t.round_input is None:
            t.round_input = tiles[0]
        t.round_tiles.append(tiles[index])
        del artist
    except Exception:
        log.debug("no round picture for %s", t.name, exc_info=True)
    finally:
        torch.set_rng_state(states[0])
        random.setstate(states[1])
        np.random.set_state(states[2])
        if states[3] is not None:
            torch.mps.set_rng_state(states[3])


def round_panel(t: Track, console_width: int) -> Panel:
    inner = console_width - 4
    lead = [t.round_input] if t.round_input is not None else []
    tiles = lead + evenly(t.round_tiles, max(1, slots_across(inner) - len(lead)))
    caption = "The input, then what it makes of it after each round." if lead else "The same sample after each round."
    return Panel(Text.assemble((caption + "\n", DIM), fit_strip(tiles, inner)), title=f"[bold {LILAC}]{t.name}, round by round[/]", title_align="left", border_style=EDGE, padding=(0, 1), width=console_width)


def corpus_yardstick(session: Path) -> float | None:
    """The plain transformer's held-out loss in this session: the bar for the other writing models on Cortázar."""
    value = None
    with contextlib.suppress(OSError):
        for line in (session / "rounds.jsonl").read_text().splitlines():
            with contextlib.suppress(ValueError):
                event = json.loads(line)
                if event.get("model") == "transformer" and event.get("inference"):
                    value = event.get("value")
    return value


def make_config(t: Track, args: argparse.Namespace, session: Path) -> Any:
    from mini_networks.core.registry import get_model_registry

    ConfigClass = get_model_registry()[t.name][0]
    output_dir = str(session / (t.label.replace(" · ", "-") if t.label else t.name))
    overrides: dict[str, Any] = {}
    if args.rounds:
        overrides["epochs"] = args.rounds
    if args.batch_size:
        overrides["batch_size"] = args.batch_size
    if args.lr:
        overrides["learning_rate"] = args.lr
    if t.name in WRITING_MODELS and args.corpus == "cortazar":
        overrides["dataset"] = "cortazar"
    if args.nano and "n_train_steps" in ConfigClass.model_fields:
        overrides["n_train_steps"] = 1000  # counts its own steps, so --steps can't shorten it
    return ConfigClass(training_tier=args.tier, device=t.device, checkpoint_root=args.root, output_dir=output_dir, run_name=Path(output_dir).name, resume=False, seed=args.seed, **overrides)


def train_one(t: Track, args: argparse.Namespace, dash: Dashboard, session: Path, events: Any, width: int, quiet: bool = False) -> None:
    import torch
    import numpy as np

    from mini_networks.core.evalspec import get_eval_spec
    from mini_networks.core.logging.logger import Logger
    from mini_networks.core.registry import get_model_registry

    _, TrainerClass, fn = get_model_registry()[t.name]
    config = make_config(t, args, session)
    output_dir, run_name = config.output_dir, config.run_name
    t.config, t.rounds = config, config.effective_epochs

    spec = get_eval_spec(t.name)
    t.metric_key, t.higher_is_better = spec.metric, spec.higher_is_better
    # a nano run is too short for the quality bars to mean anything: noise can clear them
    t.bar = None if args.nano else spec.thresholds.get(config.effective_tier)
    if t.name in WRITING_MODELS and args.corpus == "cortazar":
        # the gate's bars were set on Shakespeare; on Cortázar the bar is this session's plain transformer
        t.bar = None if args.nano or t.name == "transformer" or t.name in NOT_NEXT_TOKEN else corpus_yardstick(session)
        t.bar_from = "transformer" if t.bar is not None else None

    torch.manual_seed(config.seed)
    random.seed(config.seed)  # RL agents explore with python's random
    np.random.seed(config.seed)
    trainer = TrainerClass()
    if args.from_latest:
        weights = latest_weights(args.root, t.name)
        if weights is not None:
            original = trainer._build

            def warm(cfg: Any) -> Any:
                built = original(cfg)
                model = built[0] if isinstance(built, tuple) else built
                model.load_state_dict(torch.load(weights, map_location=cfg.device, weights_only=True))
                return built

            trainer._build = warm
            dash.print(Text(f"{t.name}: continuing from session {weights.parent.parent.parent.name}. Weights carry over; the optimizer starts fresh.", style=LILAC))

    def on_batch() -> None:
        logger.flush_round()
        t.batches += 1
        if t.warm_at is None and t.count >= args.warmup:
            t.warm_at = (time.perf_counter(), t.count)

    loader = TrackedLoader(fn(config, split="train"), limit=args.steps, on_batch=on_batch)
    t.expected = len(loader) * t.rounds

    finished = {"training": False}  # the last round reports after train() returns, with the final weights saved

    def on_round(step: int, raw: dict) -> None:
        metrics = numeric_metrics(raw)
        if not metrics:
            return
        key = choose_primary(metrics)
        if key is not None and not math.isfinite(metrics[key]):
            raise NonFiniteLoss(f"{key} became {metrics[key]} at round {step + 1} on {t.device}")
        t.round = step + 1
        line = round_line(t, width, step, metrics)
        events.write(json.dumps({"model": t.name, "device": t.device, "round": step + 1, "metrics": metrics, "steps": t.count, "seconds": round(t.seconds, 2), "time": datetime.now().isoformat(timespec="seconds")}) + "\n")
        events.flush()
        now = time.perf_counter()
        # fast loops (an RL episode, a graph epoch) would flood the terminal: every value is
        # in metrics.jsonl and rounds.jsonl either way
        if not quiet and ((step + 1 <= t.rounds and t.rounds <= 50) or now - t.last_print >= args.log_every):
            t.last_print = now
            whole = line.plain  # session.log keeps every number; the terminal keeps one line per round
            line.truncate(dash.console.width, overflow="ellipsis")
            dash.print(line, plain=whole)
        if not quiet and t.name in (*PICTURE_MODELS, *WRITING_MODELS) and step + 1 <= t.rounds <= 50:
            dash.set_note("drawing this round's picture" if t.name in PICTURE_MODELS else "writing this round's sample")
            capture_round(t, trainer, logger, config, fn, TrainerClass, still_training=not finished["training"])
            t.last_save = time.perf_counter()
        if now - t.last_save >= args.save_every and not finished["training"]:
            t.last_save = now
            try:
                snapshot(trainer, logger)
            except Exception:
                log.debug("snapshot skipped for %s", t.name, exc_info=True)

    class RoundLogger(Logger):
        """The run contract, plus a report the moment a round's logging is over: at its next
        batch or backward, so a line shows that round's own steps and time, not the next one's."""

        _step: int | None = None
        _pending: dict | None = None
        _reported: int | None = None

        def log_metric(self, step: int, key: str, value: Any) -> None:
            super().log_metric(step, key, value)
            if step == self._reported:
                return  # a straggler for a line already printed: it stays in metrics.jsonl
            if step != self._step:
                self.flush_round()
                self._step, self._pending = step, {}
            self._pending[key] = value

        def flush_round(self) -> None:
            if self._pending:
                pending, self._pending = self._pending, {}
                self._reported = self._step
                on_round(self._step, pending)

    logger = RoundLogger(output_dir=output_dir, run_name=run_name)
    t.run_dir = str(logger.run_dir)
    t.mlflow_run_id = logger.mlflow_run_id
    logger.set_tags({"model": t.name, "session": session.name, "tier": args.tier, "device": t.device, "steps_cap": args.steps or "none", "torch": torch.__version__, "git": git_version()})

    original_backward = torch.Tensor.backward

    def backward(self: Any, *a: Any, **k: Any) -> Any:
        logger.flush_round()
        t.backwards += 1
        if t.warm_at is None and not t.batches and t.backwards >= args.warmup:
            t.warm_at = (time.perf_counter(), t.count)
        if self.numel() == 1:
            value = float(self.detach())
            if not math.isfinite(value):
                raise NonFiniteLoss(f"loss became {value} at step {t.count + 1} on {t.device}")
            t.live_key, t.live_value = "loss", value
        return original_backward(self, *a, **k)

    t.status, t.started, t.last_save = "training", time.perf_counter(), time.perf_counter()
    if not quiet:
        dash.print(Rule(Text(f"{t.name}  {t.device}  {t.rounds} rounds", style=f"bold {BUTTER}"), align="left", style=EDGE), plain=f"--- {t.name}  {t.device}  {t.rounds} rounds")
    torch.Tensor.backward = backward  # type: ignore[method-assign]
    closed = "FAILED"
    try:
        trainer.train(config, loader, logger)
        finished["training"] = True
        logger.flush_round()
        if not (logger.run_dir / "config.yaml").exists():  # not every trainer records its config
            logger.log_config(config.model_dump())
        t.finished_training, t.status, closed = True, "done", "FINISHED"
    finally:
        torch.Tensor.backward = original_backward  # type: ignore[method-assign]
        t.finished = time.perf_counter()
        logger.close(status=closed)
        del trainer, loader
        gc.collect()
        if torch.backends.mps.is_available():
            torch.mps.empty_cache()


# ---------------------------------------------------------------- inference, all at the end

def own_evidence(metrics: dict) -> str:
    """The extra number a model's evaluate reports: what each loop adds, how much the memory is used."""
    loops = [metrics[k] for k in sorted(metrics) if k.startswith("eval_loss_loop_")]
    if loops:
        return "loss per pass, same weights: " + " → ".join(f"{v:.2f}" for v in loops)
    if "gate_open" in metrics:
        return f"memory gate open {metrics['gate_open']:.0%} of the way, on average"
    return ""


class ChampionJudge:
    """gate.judge_samples' judge: the local classifier champion, loaded once on first use."""

    def __init__(self, root: str, device: str):
        self.root, self.device = root, device
        self._loaded: tuple[Any, Any] | None = None

    def get(self) -> tuple[Any, Any]:
        if self._loaded is None:
            from mini_networks.core.registry import get_model_registry

            artifacts = Path(self.root) / "champions" / "classifier" / "artifacts"
            if not (artifacts / "model.pt").exists():
                raise FileNotFoundError(f"no classifier champion at {artifacts}")
            ConfigClass, TrainerClass, _ = get_model_registry()["classifier"]
            config = ConfigClass(device=self.device, resume=False)
            trainer = TrainerClass()
            trainer.load_checkpoint(config, artifacts)
            self._loaded = (trainer, config)
        return self._loaded


def infer_one(t: Track, args: argparse.Namespace, dash: Dashboard, judge: ChampionJudge, events: Any, gallery: Gallery) -> None:
    """Load what was saved, measure it on unseen data, show what it makes. All at one size."""
    import torch

    from mini_networks.colab.gate import SCORE_FNS, _extract_metric
    from mini_networks.colab.showcase import save_model_showcase
    from mini_networks.core.evalspec import get_eval_spec
    from mini_networks.core.logging.logger import Logger
    from mini_networks.core.registry import get_model_registry

    _, TrainerClass, fn = get_model_registry()[t.name]
    spec = get_eval_spec(t.name)
    config = t.config
    run_dir = Path(t.run_dir)
    dest = run_dir / "inference"
    t.status = "inference"
    dash.set_note("loading the saved weights")
    trainer = TrainerClass()
    trainer.load_checkpoint(config, run_dir / "artifacts")

    problems: list[str] = []
    evidence = ""
    dash.set_note("measuring it on data it never saw")
    torch.manual_seed(config.seed)
    logger = Logger(output_dir=str(run_dir), run_name=run_dir.name, mirror=False)  # results join the training run below
    measured: dict = {}
    try:
        if spec.score_fn:
            t.quality = float(SCORE_FNS[spec.score_fn](trainer, config, judge, None))
        elif spec.metric:
            try:
                dl = fn(config, split="test")
            except Exception:
                dl = fn(config, split="train")
            metrics = trainer.evaluate(config, TrackedLoader(dl, limit=args.eval_batches), logger)
            value = _extract_metric(spec.metric, metrics or {}, logger.read_metrics())
            t.quality = None if value is None else float(value)
            evidence = own_evidence(metrics or {})
            measured = dict(metrics or {})
        if t.quality is not None and spec.metric:
            logger.log_metric(max(0, t.round - 1), spec.metric, t.quality)
        # the rest of the check (loss per number of passes, with the memory off, ...) for the prints
        rest = {k: v for k, v in numeric_metrics(measured).items() if k != spec.metric}
        if rest:
            logger.log_metrics(max(0, t.round - 1), rest)
    except Exception as exc:
        problems.append(f"quality check failed: {type(exc).__name__}: {exc}")
        log.debug("quality check failed for %s", t.name, exc_info=True)

    dash.set_note("making something to show you")
    torch.manual_seed(config.seed)
    try:
        save_model_showcase(t.name, trainer, config, fn, dest)
    except Exception as exc:
        problems.append(f"showcase failed: {type(exc).__name__}: {exc}")
    logger.close()
    if t.mlflow_run_id:
        if t.quality is not None:
            measured[t.metric_key or "quality"] = t.quality
        attach_results(t.mlflow_run_id, measured, dest, "inference")

    verdict = bar_verdict(t.quality, t.bar, t.higher_is_better)
    score = Text(no_wrap=True, overflow="ellipsis")
    words = ""
    if t.quality is not None:
        score.append(f"{t.metric_key} {number(t.quality)}", style=f"bold {BUTTER}")
        if t.bar is not None:
            yardstick = f" (the plain {t.bar_from}'s)" if t.bar_from else ""
            score.append(f"   {'at least' if t.higher_is_better else 'at most'} {t.bar:g}{yardstick}  ", style=DIM)
            score.append("✓ clears it" if verdict else "not there yet", style=MINT if verdict else ROSE)
        words = METRIC_WORDS.get(t.metric_key or "", "")
        if t.name in CHARACTER_MODELS and t.metric_key == "eval_loss":
            words = f"like choosing among {math.exp(t.quality):.1f} equally likely characters"
    else:
        score.append("no quality number", style=DIM)
    parts: list[Any] = [score, Text(evidence or words, style=DIM, no_wrap=True, overflow="ellipsis")]

    summary = dest / "summary.txt"
    notes = card_notes(summary.read_text().splitlines()[1:]) if summary.exists() else []
    plain = [f"{t.name}: {score.plain}", evidence or words]
    pictures = sorted(dest.glob("*.png"))
    strip = None
    if pictures:
        try:
            strip = fit_strip(choose_tiles(t.name, pictures), gallery.width - 4, slots=slots_across(gallery.width - 4))
            plain.append(f"picture: {pictures[0].relative_to(run_dir)}")
        except Exception as exc:
            problems.append(f"picture failed: {exc}")
    if strip is not None:
        parts.append(strip)
        parts.extend(Text(line, style=BUTTER, no_wrap=True, overflow="ellipsis") for line in notes[:2])
    else:  # text models fill the same space with what they wrote
        parts.append(Text("\n".join([line for line in notes if not line.startswith("prompt:")][:TEXT_CARD_LINES]), style=BUTTER))  # generated: repeats the prompt
    plain.extend(notes[:3])
    for problem in problems:
        parts.append(Text(problem, style=ROSE, no_wrap=True, overflow="ellipsis"))
        plain.append(problem)
    events.write(json.dumps({"model": t.name, "inference": True, "metric": t.metric_key, "value": t.quality, "bar": t.bar, "bar_from": t.bar_from, "cleared": verdict, "problems": problems}) + "\n")
    events.flush()
    dash.log_plain("\n".join(line for line in plain if line))
    title = f"[bold {LILAC}]{t.name}[/]"
    if strip is not None:
        gallery.add(Panel(Group(*parts), title=title, title_align="left", border_style=EDGE, padding=(0, 1), width=gallery.width, height=CARD_ROWS - TILE_PX // 2 + len(strip.plain.split("\n"))))
    else:  # text reads better on one long measure, as tall as it needs
        gallery.full_width(Panel(Group(*parts), title=title, title_align="left", border_style=EDGE, padding=(0, 1), width=dash.console.width))
    t.status = "done"
    del trainer
    gc.collect()
    if torch.backends.mps.is_available():
        torch.mps.empty_cache()


# ---------------------------------------------------------------- calibration

def calibrate(names: list[str], args: argparse.Namespace, dash_factory: Callable, session: Path, width: int) -> int:
    """Time a short real run per model on GPU and CPU, then estimate M-budget and full trains."""
    import torch

    from mini_networks.core.registry import get_model_registry
    from mini_networks.core.tiers import budget

    args.tier, args.rounds, args.steps, args.nano = "M", 2, args.steps or 40, True
    devices = [d for d in ("mps", "cpu") if d != "mps" or torch.backends.mps.is_available()]
    tracks = [Track(name=n, device=d, label=f"{n} · {d}") for n in names for d in devices]
    dash: Dashboard = dash_factory(tracks)
    registry = get_model_registry()
    results: dict[str, dict] = {n: {} for n in names}
    saved = Path(args.root) / "training" / "calibration.json"
    if saved.exists():  # re-timing a few models keeps everyone else's measurements
        for n, m in json.loads(saved.read_text()).get("models", {}).items():
            results.setdefault(n, m.get("results", {}))
    everyone = [n for n in registry if n in results]

    def alarm(*_: Any) -> None:
        raise TimeLimit()

    signal.signal(signal.SIGALRM, alarm)
    code = 0
    with open(session / "rounds.jsonl", "a") as events, Live(dash, console=dash.console, refresh_per_second=4, transient=True):
        for t in tracks:
            signal.alarm(args.time_limit)
            note = ""
            try:
                train_one(t, args, dash, session, events, width, quiet=True)
            except TimeLimit:
                t.status, note = "done", "reached the time limit"
            except KeyboardInterrupt:
                signal.alarm(0)
                t.status, code = "stopped", 130
                break
            except Exception as exc:
                t.status, t.error, note = "failed", str(exc), f"{type(exc).__name__}: {exc}"
            finally:
                signal.alarm(0)
            if t.finished is None:
                t.finished = time.perf_counter()
            rate = t.clean_rate()
            results[t.name][t.device] = {"rate": rate, "seconds": round(t.seconds, 2), "steps": t.count, "failed": t.status == "failed", "note": note, "epochs_done": t.round}
            if t.run_dir:
                shutil.rmtree(t.run_dir, ignore_errors=True)  # only the timing matters
            colour = ROSE if t.status == "failed" else LILAC
            text = f"{t.name:<{width}}  {t.device:<4} " + (f"{rate:8.1f} steps/s" if rate else f"{'-':>8} steps/s") + f"  {clock(t.seconds):>7}  {note[:70]}"
            dash.print(Text(text, style=colour), plain=text)

    table = Table(title="what a full train would cost on this machine", title_justify="left", title_style=f"bold {BUTTER}", border_style=EDGE, header_style=DIM)
    for col, justify in (("model", "left"), ("best", "left"), ("GPU /s", "right"), ("CPU /s", "right"), ("M budget", "right"), (f"{OVERNIGHT_STEPS:,} a round", "right"), ("full train", "right"), ("", "left")):
        table.add_column(col, justify=justify)  # type: ignore[arg-type]
    models: dict[str, dict] = {}
    total_m = total_l = total_capped = 0.0
    for name in everyone:
        r = results[name]
        usable = {d: v for d, v in r.items() if not v.get("failed") and (v.get("rate") or v.get("seconds") is not None)}
        if not usable:
            table.add_row(name, "-", "", "", "", "", "", f"[{ROSE}]failed on every device[/]")
            models[name] = {"results": r}
            continue
        best = max(usable, key=lambda d: usable[d].get("rate") or 0) if any(v.get("rate") for v in usable.values()) else min(usable, key=lambda d: usable[d]["seconds"])
        m = usable[best]
        ConfigClass, _, fn = registry[name]
        cfg_l = ConfigClass(training_tier="L", resume=False)
        cfg_m = ConfigClass(training_tier="M", resume=False)
        n_l, n_m = len(fn(cfg_l, split="train")), len(fn(cfg_m, split="train"))
        cap = budget(name, "M", "train_batches")
        n_m = min(n_m, cap) if cap else n_m
        ep_l, ep_m = passes_over_loader(cfg_l), passes_over_loader(cfg_m)
        run_epochs = max(1, m.get("epochs_done") or 2)
        if name in OWN_LOOPS:
            field, m_cap = OWN_LOOPS[name]
            units = getattr(cfg_l, field)
            sec_l, rough_l = estimate_seconds(None, 0, units, m.get("seconds"), run_epochs)
            sec_m, rough_m = estimate_seconds(None, 0, min(units, m_cap), m.get("seconds"), run_epochs)
            sec_capped, steps_full, steps_m = sec_l, units, min(units, m_cap)
        else:
            sec_l, rough_l = estimate_seconds(m.get("rate"), n_l, ep_l, m.get("seconds"), min(run_epochs, 2))
            sec_m, rough_m = estimate_seconds(m.get("rate"), n_m, ep_m, m.get("seconds"), min(run_epochs, 2))
            sec_capped, _ = estimate_seconds(m.get("rate"), min(n_l, OVERNIGHT_STEPS), ep_l, m.get("seconds"), min(run_epochs, 2))
            steps_full, steps_m = n_l * ep_l, n_m * ep_m
        total_l += sec_l or 0
        total_m += sec_m or 0
        total_capped += sec_capped or 0
        models[name] = {"best": best, "results": r, "steps_full": steps_full, "steps_m": steps_m, "seconds_full": sec_l, "seconds_m": sec_m, "seconds_capped": sec_capped, "rough": rough_l}

        def rate_of(d: str) -> str:
            if d not in r:
                return ""
            return f"{r[d]['rate']:.1f}" if r[d].get("rate") else ("failed" if r[d].get("failed") else "")

        notes = "  ".join(f"{d}: {v['note'][:44]}" for d, v in r.items() if v.get("failed"))
        table.add_row(name, best, rate_of("mps"), rate_of("cpu"), ("~" if rough_m else "") + clock(sec_m), ("~" if rough_l else "") + clock(sec_capped), ("~" if rough_l else "") + clock(sec_l), f"[{ROSE}]{notes}[/]" if notes else "")
    table.add_section()
    table.add_row("all of them", "", "", "", clock(total_m), clock(total_capped), clock(total_l), "")
    dash.print(table)
    dash.print(Text("~ marks models that count their own steps, games or episodes: scaled from a short run, so treat it as rough. Timed at the M batch size; inference at the end comes on top.", style=DIM))
    path = saved
    path.write_text(json.dumps({"measured": datetime.now().isoformat(timespec="seconds"), "total_full_seconds": total_l, "total_m_seconds": total_m, "total_capped_seconds": total_capped, "models": models}, indent=2))
    dash.print(Text(f"Saved to {path}. From now on --device auto picks each model's faster device.", style=DIM))
    save_terminal(dash, session)
    dash.close()
    return code


# ---------------------------------------------------------------- the loop

def summary_table(tracks: list[Track]) -> Table:
    table = Table(title="where it ended", title_justify="left", title_style=f"bold {BUTTER}", border_style=EDGE, header_style=DIM)
    for col, justify in (("model", "left"), ("device", "left"), ("state", "left"), ("training loss", "right"), ("quality", "right"), ("bar", "right"), ("", "left"), ("time", "right")):
        table.add_column(col, justify=justify)  # type: ignore[arg-type]
    for t in tracks:
        verdict = bar_verdict(t.quality, t.bar, t.higher_is_better)
        trained = ""
        if t.first_primary and t.last_primary:
            trained = f"{number(t.first_primary[1])} → {number(t.last_primary[1])}" if t.first_primary[0] == t.last_primary[0] and t.first_primary[1] != t.last_primary[1] else number(t.last_primary[1])
        table.add_row(
            t.name, t.device, t.status if not t.error else f"[{ROSE}]{t.status}[/]", trained,
            number(t.quality) if t.quality is not None else "",
            f"{t.bar:g}" if t.bar is not None else "",
            {True: f"[{MINT}]✓[/]", False: f"[{ROSE}]not yet[/]", None: ""}[verdict],
            clock(t.seconds) if t.started else "",
        )
    return table


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Train the zoo with a live dashboard; inference for all at the end.", formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("--models", default="picked", help="'picked' (the ones worth a real train, pictures first), 'pictures', 'all', or a comma-separated list; trained one after another")
    p.add_argument("--tier", choices=["S", "M", "L"], default="L", help="budget: L is each model's full config, M what its champion got, S one batch")
    p.add_argument("--rounds", type=int, default=None, help="rounds per model (default: the model's own epochs)")
    p.add_argument("--steps", type=int, default=None, help="batches per round for trainers that use the given loader (default: a full pass; 0 also means a full pass)")
    p.add_argument("--batch-size", type=int, default=None, help="default: the model's own")
    p.add_argument("--device", default="auto", help="auto (each model's faster device once calibrated), mps, cpu or cuda")
    p.add_argument("--lr", type=float, default=None, help="learning rate (default: the model's own)")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--corpus", choices=["cortazar", "shakespeare"], default="cortazar", help="what the writing models learn from: Cortázar's books (data/spanish/authors/cortazar) or Tiny Shakespeare")
    p.add_argument("--from-latest", action="store_true", help="start from the newest real session of each model instead of from scratch")
    p.add_argument("--nano", action="store_true", help="5 rounds of 20 batches per model on the M tier: see the logs and outputs, no quality bars")
    p.add_argument("--calibrate", action="store_true", help="time every model on GPU and CPU and estimate the full train")
    p.add_argument("--time-limit", type=int, default=180, help="calibration: seconds allowed per model per device")
    p.add_argument("--warmup", type=int, default=5, help="steps ignored when measuring speed")
    p.add_argument("--log-every", type=float, default=2.0, help="at least this many seconds between round lines per model")
    p.add_argument("--save-every", type=float, default=60.0, help="seconds between mid-run weight saves")
    p.add_argument("--eval-batches", type=int, default=50, help="held-out batches for the final quality check")
    p.add_argument("--root", default=os.path.join(os.getcwd(), "runs"), help="runs folder; sessions go in <root>/training")
    p.add_argument("--no-archive", action="store_true", help="don't log this session to the MLflow archive service")
    p.add_argument("--session", default=None, help=argparse.SUPPRESS)  # set by the supervisor: the worker's session folder
    args = p.parse_args(argv)
    if args.nano:
        args.rounds, args.steps, args.tier, args.eval_batches = args.rounds or 5, args.steps or 20, "M", 5
    args.steps = args.steps or None
    return args


class Progress:
    """progress.json in the session folder: what a restarted worker must not do twice."""

    def __init__(self, session: Path):
        self.path = session / "progress.json"
        saved = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.current: dict | None = saved.get("current")
        self.crashed: dict[str, str] = saved.get("crashed", {})
        self.tracks: dict[str, dict] = saved.get("tracks", {})
        self.inferred: dict[str, float | None] = saved.get("inferred", {})

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"current": self.current, "crashed": self.crashed, "tracks": self.tracks, "inferred": self.inferred}, indent=1))
        tmp.replace(self.path)

    def begin(self, name: str | None, phase: str) -> None:
        self.current = {"model": name, "phase": phase} if name else None
        self._save()

    def trained(self, t: Track) -> None:
        self.tracks[t.name] = {
            "status": t.status, "error": t.error, "finished_training": t.finished_training, "run_dir": t.run_dir,
            "first_primary": t.first_primary, "last_primary": t.last_primary, "seconds": t.seconds, "bar": t.bar, "bar_from": t.bar_from, "rounds": t.rounds, "mlflow_run_id": t.mlflow_run_id,
        }
        self._save()

    def inferred_one(self, t: Track) -> None:
        self.inferred[t.name] = t.quality
        self._save()

    def note_crash(self) -> str | None:
        """Called by the supervisor after a worker died. Returns who was at fault."""
        if not self.current:
            return None
        name, phase = self.current["model"], self.current["phase"]
        self.crashed[name] = phase
        self.current = None
        self._save()
        return name

    def restore(self, tracks: list[Track], args: argparse.Namespace, session: Path) -> bool:
        """Put finished models back on the board. True if this worker is a restart."""
        from mini_networks.core.evalspec import get_eval_spec

        for t in tracks:
            saved = self.tracks.get(t.name)
            if saved:
                t.status, t.error, t.finished_training, t.run_dir = saved["status"], saved["error"], saved["finished_training"], saved["run_dir"]
                t.first_primary = tuple(saved["first_primary"]) if saved["first_primary"] else None
                t.last_primary = tuple(saved["last_primary"]) if saved["last_primary"] else None
                t.bar, t.rounds, t.started, t.finished = saved["bar"], saved["rounds"], 1.0, 1.0 + saved["seconds"]
                t.bar_from = saved.get("bar_from")
                t.mlflow_run_id = saved.get("mlflow_run_id")
                t.config = make_config(t, args, session)
                spec = get_eval_spec(t.name)
                t.metric_key, t.higher_is_better = spec.metric, spec.higher_is_better
            elif t.name in self.crashed:  # died mid-train: never retrain, but a mid-run save can still show something
                t.status, t.error = "failed", "crashed the GPU driver"
                t.run_dir = str(session / t.name)
                t.config = make_config(t, args, session)
                spec = get_eval_spec(t.name)
                t.metric_key, t.higher_is_better = spec.metric, spec.higher_is_better
            if t.name in self.inferred:
                t.quality = self.inferred[t.name]
            elif self.crashed.get(t.name) == "inference" and saved:
                t.status = "no inference"
                t.error = "crashed the GPU driver during inference"
        return bool(self.tracks or self.crashed)


def crash_for_test(name: str, phase: str) -> None:
    """TRAIN_LOOP_CRASH_AT=model:phase dies the way an MPS assertion does, to prove the recovery."""
    if os.environ.get("TRAIN_LOOP_CRASH_AT") == f"{name}:{phase}":
        os.abort()


def supervise(session: Path, argv: list[str]) -> int:
    """Run the training in a worker process, restarting it past any model that kills it."""
    crashes = 0
    while True:
        worker = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), *argv, "--session", str(session)])
        while True:
            try:
                code = worker.wait()
                break
            except KeyboardInterrupt:
                continue  # Ctrl-C reaches the worker too: it stops cleanly and reports back
        if code >= 0:
            return 1 if crashes and code == 0 else code
        print("\x1b[?25l\x1b[?25h", end="", flush=True)  # the dead worker's live panel hid the cursor
        name = Progress(session).note_crash()
        crashes += 1
        if is_mlflow_enabled():
            close_abandoned_runs(session.name)
        print(f"\n{name or 'The worker'} crashed the process (signal {-code}). Restarting with the models that are left.", flush=True)
        if name is None or crashes > 8:
            return 1


def open_archive(args: argparse.Namespace) -> None:
    """Real sessions log to the archive service (or a tracker you set yourself). Nano and
    calibration runs are looks and timings, so they stay out. No service, no problem: the
    session folder is the source of truth either way."""
    if args.nano or args.calibrate or args.no_archive:
        os.environ.pop(TRACKING_URI_ENV, None)
        return
    if os.environ.get(TRACKING_URI_ENV):
        os.environ.setdefault("MLFLOW_TRACKING_URI", os.environ[TRACKING_URI_ENV])
        return
    if not tracker_is_up():
        if args.session is None:
            print(f"The MLflow archive isn't running at {LOCAL_TRACKER}, so this session stays in its folder only. Start it with: make mlflow", flush=True)
        return
    os.environ[TRACKING_URI_ENV] = LOCAL_TRACKER
    os.environ["MLFLOW_TRACKING_URI"] = LOCAL_TRACKER  # artifact uploads read this one, whatever the client was given
    # MLflow's defaults retry for minutes per call: a stopped container shouldn't stall the training
    os.environ.setdefault("MLFLOW_HTTP_REQUEST_MAX_RETRIES", "1")
    os.environ.setdefault("MLFLOW_HTTP_REQUEST_TIMEOUT", "60")


def git_version() -> str:
    try:
        sha = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], text=True, stderr=subprocess.DEVNULL).strip()
        dirty = subprocess.run(["git", "diff", "--quiet"], stderr=subprocess.DEVNULL).returncode != 0
        return f"{sha}+dirty" if dirty else sha
    except OSError:
        return "unknown"


def save_terminal(dash: Dashboard, session: Path) -> None:
    """The scrollback as you saw it, colours and pictures included. A restart after a crash keeps both."""
    path = session / "session.svg"
    index = 2
    while path.exists():
        path = session / f"session-{index}.svg"
        index += 1
    dash.recorder.save_svg(str(path), title=f"train loop {session.name}", clear=False)


def save_prints(session: Path, tracks: list[Track], dash: Dashboard) -> None:
    """The designed sheets of this session, into <session>/prints/ and the archive. Never stops a session."""
    try:
        from training_prints import draw_session

        with dash.console.status("drawing the prints", spinner="line"):
            out = draw_session(session)
        if is_mlflow_enabled():
            for t in tracks:
                if t.mlflow_run_id and (out / f"{t.name}.png").exists():
                    attach_results(t.mlflow_run_id, {}, out / f"{t.name}.png", "prints")
        dash.print(Text.assemble(("Prints, one sheet per model and the session at a glance:\n", DIM), (str(out), BUTTER)), plain=f"Prints: {out}")
    except Exception as exc:
        log.debug("no prints", exc_info=True)
        dash.print(Text(f"No prints this time ({type(exc).__name__}: {exc}). Try: make prints", style=DIM), plain=f"No prints: {exc}")


def use_performance_cores() -> None:
    """Apple Silicon: torch's default of one thread per core also spends efficiency cores, and
    measured slower for it (M5, 6P + 12E: 18 threads lost 20% on small models and 5% on a convnet)."""
    import torch

    try:
        torch.set_num_threads(int(subprocess.check_output(["sysctl", "-n", "hw.perflevel0.logicalcpu"], text=True)))
    except (OSError, ValueError, subprocess.CalledProcessError):
        pass  # not a Mac: keep torch's default


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    use_performance_cores()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    open_archive(args)

    import platform

    from mini_networks.core.registry import MODEL_NAMES, get_model_registry

    groups = {"all": list(MODEL_NAMES), "picked": list(PICKED), "pictures": list(PICTURE_MODELS)}
    names = groups.get(args.models) or [n.strip() for n in args.models.split(",") if n.strip()]
    unknown = [n for n in names if n not in get_model_registry()]
    if unknown:
        print(f"Unknown model(s): {', '.join(unknown)}", file=sys.stderr)
        return 2

    suffix = "-calibration" if args.calibrate else "-nano" if args.nano else ""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + suffix
    session = Path(args.session) if args.session else Path(args.root).resolve() / "training" / stamp
    session.mkdir(parents=True, exist_ok=True)
    if not args.calibrate:
        if args.session is None:  # a GPU driver abort can't be caught from inside, so train in a child that can die
            return supervise(session, sys.argv[1:] if argv is None else argv)
        latest = session.parent / "latest"
        if latest.is_symlink():
            latest.unlink()
        if not latest.exists():
            latest.symlink_to(session.name)
    machine = f"{platform.machine()} · {os.cpu_count()} cores"
    width = max(len(n) for n in names)
    (session / "settings.json").write_text(json.dumps(vars(args), indent=2))

    def make_dash(tracks: list[Track]) -> Dashboard:
        return Dashboard(tracks, args, machine, session / "session.log")

    if args.calibrate:
        return calibrate(names, args, make_dash, session, width)

    calibration: dict = {}
    path = Path(args.root) / "training" / "calibration.json"
    if path.exists():
        try:
            calibration = json.loads(path.read_text())
        except ValueError:
            calibration = {}
    known = calibration.get("models", {})
    estimate_key = "seconds_m" if args.tier == "M" else "seconds_capped" if args.steps == OVERNIGHT_STEPS else "seconds_full"
    if args.models in groups:  # pictures first, then quickest first, so finished models pile up early
        names.sort(key=lambda n: (n not in PICTURE_MODELS, math.inf if known.get(n, {}).get(estimate_key) is None else known[n][estimate_key]))
    if args.corpus == "cortazar" and "transformer" in names:  # the yardstick trains before the writing models it judges
        names.remove("transformer")
        names.insert(next((i for i, n in enumerate(names) if n in WRITING_MODELS), len(names)), "transformer")

    tracks = [Track(name=n, device=resolve_device(args.device, n, calibration)) for n in names]
    dash = make_dash(tracks)
    progress = Progress(session)
    restarted = progress.restore(tracks, args, session)
    judge_device = resolve_device("auto") if args.device == "auto" else args.device
    judge = ChampionJudge(args.root, judge_device)

    for name, phase in progress.crashed.items():
        dash.print(Text(f"{name} crashed the GPU driver during {phase}. Carrying on with the others.", style=ROSE))
    plan = f"{len(names)} model(s) on the {args.tier} budget"
    if args.rounds or args.steps:
        plan += f", {args.rounds or 'own'} rounds of {args.steps or 'all'} batches"
    plan += ". Inference for all of them at the end."
    if args.nano:
        plan += "\nNano: a look at the logs and outputs, not training. Quality bars are hidden and the playground ignores this run."
    elif not (args.rounds or args.batch_size):
        total = sum(known.get(n, {}).get(estimate_key) or 0 for n in names)
        plan += f"\nCalibration estimates about {clock(total)}." if total else "\nRun --calibrate first for a time estimate."
    if not restarted:
        dash.print(Panel(Text(plan, style=BUTTER), title=f"[bold {BUTTER}]train loop[/]", title_align="left", border_style=EDGE, expand=False), plain=plan)

    code = 1 if progress.crashed else 0
    with open(session / "rounds.jsonl", "a") as events, Live(dash, console=dash.console, refresh_per_second=4, transient=True):
        for t in tracks:
            if t.status != "waiting":  # finished, or crashed, before this restart
                continue
            progress.begin(t.name, "training")
            try:
                crash_for_test(t.name, "training")
                train_one(t, args, dash, session, events, width)
            except KeyboardInterrupt:
                t.status, code = "stopped", 130
                progress.begin(None, "")
                dash.print(Text("Stopped. Models that finished keep their weights, and the one in progress keeps its last save.", style=ROSE))
                break
            except NonFiniteLoss as exc:
                t.status, t.error, code = "failed", str(exc), 1
                dash.print(Text(f"{t.name}: {exc}. Moving on.", style=ROSE))
            except Exception as exc:  # one model failing must not cost the others their turn
                t.status, t.error, code = "failed", str(exc), 1
                log.debug("%s failed", t.name, exc_info=True)
                dash.print(Panel(Text(traceback.format_exc(limit=3), style=ROSE), title=f"{t.name} failed; moving on", border_style=ROSE), plain=traceback.format_exc())
            if t.round_tiles:
                dash.print(round_panel(t, dash.console.width), plain=f"{t.name}: round pictures in {t.name}/rounds/")
            progress.trained(t)

        ready = [t for t in tracks if (t.finished_training or (t.run_dir and (Path(t.run_dir) / "artifacts" / "model.pt").exists())) and t.name not in progress.inferred and progress.crashed.get(t.name) != "inference"]
        ready.sort(key=lambda t: t.name in TEXT_CARDS)  # pictures together, then text
        gallery = Gallery(dash)
        if ready and not progress.inferred:
            dash.print(Rule(Text("what they can do now", style=f"bold {BUTTER}"), align="left", style=EDGE), plain="--- what they can do now")
        try:
            for t in ready:
                final_status = t.status
                progress.begin(t.name, "inference")
                try:
                    crash_for_test(t.name, "inference")
                    infer_one(t, args, dash, judge, events, gallery)
                except Exception as exc:
                    log.debug("inference failed for %s", t.name, exc_info=True)
                    dash.print(Text(f"{t.name}: inference failed: {type(exc).__name__}: {exc}", style=ROSE))
                t.status = final_status
                progress.inferred_one(t)
            gallery.flush()
            progress.begin(None, "")
        except KeyboardInterrupt:
            gallery.flush()
            code = 130
            progress.begin(None, "")
            dash.print(Text("Stopped during inference. All weights are saved.", style=ROSE))

    dash.print(summary_table(tracks))
    save_prints(session, tracks, dash)
    dash.print(Text.assemble(("Everything from this session is in\n", DIM), (f"{session}\n", BUTTER), ("session.log, rounds.jsonl, and a folder per model with its weights, metrics and inference outputs", DIM)))
    save_terminal(dash, session)
    dash.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
