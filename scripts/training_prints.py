"""Printable sheets of a training session: one per model, plus the session at a glance.

Everything here reads what a session saved (metrics, rounds, pictures, writing), so a sheet can be
redrawn at any time without training: `make prints` for the newest session, `make prints
SESSION=<folder>` for another. train_loop.py draws them when a session ends. Files land in
<session>/prints/: 00-session.png, <model>.png, and book.pdf with all of them.

The sheets explain as well as show: each chart's title is what its data says, in words computed
from that data, and the copy comes from playground/lib/lessons.ts, so every design in the repo
says the same thing about a model. Colours passed the dataviz validator on this surface
(dark, all pairs): keep SERIES in that order.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import yaml  # noqa: E402
from matplotlib.backends.backend_pdf import PdfPages  # noqa: E402
from matplotlib.ticker import FuncFormatter, MaxNLocator  # noqa: E402

from types import SimpleNamespace  # noqa: E402

from mini_networks.colab.showcase import text_prompt  # noqa: E402
from mini_networks.core.evalspec import get_eval_spec  # noqa: E402
from mini_networks.core.taxonomy import MODEL_TAXONOMY  # noqa: E402
from train_loop import (  # noqa: E402
    CHARACTER_MODELS,
    METRIC_WORDS,
    PICTURE_MODELS,
    RAMP,
    ROUND_TILE,
    card_notes,
    choose_primary,
    choose_tiles,
    clock,
    number,
    tiles_of,
)

log = logging.getLogger(__name__)
logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)
logging.getLogger("fontTools").setLevel(logging.ERROR)  # it complains about system fonts while embedding them in the PDF

# ---------------------------------------------------------------- tokens
SURFACE = "#1c182c"  # RAMP's darkest: the pictures' own ground, so tiles sit in the page
RULE = "#3a3550"
GRID = "#2b2640"
QUIET_BAR = "#4d4764"  # the rest, when one bar is the point
INK = "#fdeccb"
INK_2 = "#c3bbd2"
INK_3 = "#8f88a6"
SERIES = ("#c67f44", "#8878e6", "#2f9bb8")  # validated, dark, all pairs
GOOD, NOT_YET = "#7bd3a8", "#ee8295"  # status only, always with an icon and a word
SANS = ["Avenir Next", "Helvetica Neue", "DejaVu Sans"]
MONO = ["Menlo", "DejaVu Sans Mono"]
PAGE = (13.6, 8.5)  # inches, wide A-series-ish
DPI = 200
LEFT, RIGHT = 0.042, 0.958
MAX_TILE_ROUNDS = 12

# what the chart shows for models whose story isn't one loss; keys drawn together share a scale
MAIN = {
    "gan": ("g_loss", "d_loss"),
    "grokking": ("train_accuracy", "val_accuracy"),
    "lora": ("finetune_loss",),
    # the alignment trio first learns to write: that's the curve that says how well it reads
    "rlhf": ("pretrain_loss",), "grpo": ("pretrain_loss",), "dpo": ("pretrain_loss",),
}
PARTS = {
    "vae": [(("recon",), "Reconstruction", "how close the copy is"), (("kl",), "KL", "how tidy the hidden code is")],
    "grokking": [(("loss",), "Training loss", "it falls first; accuracy on unseen sums follows")],
    "alphazero": [(("policy_loss", "value_loss"), "Policy and value", "which move, and who is winning")],
    "rl_maze": [(("success",), "Reached the goal", "share of recent episodes"), (("epsilon",), "Exploring", "chance of a random move")],
    "reinforce": [(("success",), "Reached the goal", "share of recent episodes")],
    "gnn": [(("train_accuracy",), "Training accuracy", "on the nodes it may see")],
    "lora": [(("pretrain_loss",), "Before: pretraining", "the full model learns digits")],
    "rlhf": [(("ppo_loss",), "PPO", "steering by the reward"), (("avg_reward",), "Reward", "what the reward model gives")],
    "grpo": [(("grpo_loss",), "GRPO", "compared within each group")],
    "dpo": [(("dpo_loss",), "DPO", "preferring the better answer")],
    "loopformer": [(("consistency",), "Short runs agree", "gap to the full run"),
                   (("eval_loss_m1", "eval_loss_m2", "eval_loss_m4", "eval_loss_m8"), "Stopping early", "unseen text, by passes")],
    "rayuela": [(("eval_loss_m1", "eval_loss_m2", "eval_loss_m4", "eval_loss_m8"), "Stopping early", "unseen text, by passes"),
                (("eval_loss", "eval_loss_no_memory"), "Its memory", "unseen text, on and off")],
    "engram": [(("eval_loss", "eval_loss_no_memory"), "Its memory", "unseen text, on and off")],
    "looped_transformer": [(("eval_loss_loop_1", "eval_loss_loop_2", "eval_loss_loop_4", "eval_loss_loop_8"), "Stopping early", "unseen text, by passes")],
}
KEY_NAMES = {"ce_full": "all 8 passes", "ce_short": "a shorter run", "eval_loss": "as trained", "eval_loss_no_memory": "memory off",
             **{f"eval_loss_m{m}": f"{m} pass{'es' if m > 1 else ''}" for m in (1, 2, 4, 8)},
             **{f"eval_loss_loop_{m}": f"{m} pass{'es' if m > 1 else ''}" for m in range(1, 9)},
             "g_loss": "generator", "d_loss": "discriminator", "train_accuracy": "training data", "val_accuracy": "unseen data", "policy_loss": "policy", "value_loss": "value"}

WATCH = {
    "unet_ae": "Round one is already close, because skip connections carry fine strokes straight across. Watch the haze around the digit clear.",
    "segmentation": "Finding the digit is easy; the outline is hard. Watch the edges of the mask tighten against the strokes.",
    "detection": "Two jobs at once: where the digit is, and which it is. Watch the box settle onto the digit as rounds pass.",
    "sam": "It should find what was clicked, not just any digit. A mask that ignores the click would be a plain segmenter in disguise.",
    "nerf": "It only ever saw some of the views. Each tile here is a view it has to imagine, and detail comes out of the blur.",
    "vae": "Two losses pull apart: a faithful copy against a tidy code. The soft edges are the price of that tidy code.",
    "pixelcnn": "It draws one pixel at a time, each from those before it. Early rounds scatter; later ones hold together as strokes.",
    "gan": "Neither loss should reach zero: that would mean one side won and learning stopped. Judge it by the pictures.",
    "diffusion": "The same noise goes in every round, so changes come from the model alone. Watch noise settle into something like strokes.",
    "simclr": "No labels here. The nearest match is chosen by similarity alone, so a match of the same digit means it found the idea itself.",
    "vision_embed": "Each tile is the closest match to the input in embedding space. Watch whether it becomes the same digit.",
    "clip": "It learns to match pictures and captions. Each tile is its best picture for a caption, so read it as an answer.",
    "dino": "Its loss can fall or barely move, since student and teacher chase each other. Judge it by the neighbours it finds.",
    "transformer": "Early text is letter soup. Watch spaces and real short words arrive first, while the meaning never does at this size.",
    "moe": "Same task as the transformer, so compare the numbers directly. The question is whether routing to experts pays for itself.",
    "mamba": "No attention at all: it scans with a gated memory. Compare its text and loss with the transformer's on the same data.",
    "rnn": "The oldest idea here, reading one character at a time. It is the baseline the attention models have to beat.",
    "text_diffusion": "It fills in masked text rather than writing left to right, so it improves in a different way. Blanks mean it is still unsure.",
    "engram": "Same chassis as the transformer plus a lookup of recent letter groups. The memory gate shows how much it leans on it.",
    "looped_transformer": "One block, used several times. The loss per pass answers the real question: does another pass through the same weights help?",
    "loopformer": "One block run up to 8 times. Training asks a short run to land where the full one does, so the loss after 1, 2 and 4 passes should stay close to the loss after 8.",
    "rayuela": "LoopFormer's block, reading the n-gram memory and choosing experts on every pass. The loss with the memory off shows how much it leans on the lookup.",
    "tile_diffusion": "It fills a Game Boy screen tile by tile, keeping its surest guesses each round. Scattered tiles should turn into rooms, walls and paths.",
    "dit": "It paints the same kind of screens pixel by pixel from noise, one 8x8 patch per tile. Blur should sharpen into tiles that line up.",
    "compressed_attention": "It reads a compressed summary of the past, not every character. Compare its loss and speed with the transformer's.",
    "delta_attention": "Mostly a fast running memory, with full attention now and then. It is slow here because the memory runs as a plain loop.",
    "grokking": "The gap between the two lines is the lesson: how long it knows the training sums before it can do new ones. The longer the gap, the stranger.",
    "gnn": "A plain network sees only each node's own features; this one also asks its neighbours. The baseline shows what that adds.",
    "alphazero": "It plays itself with no human games. Search gives it strong moves, and the network slowly learns to predict them.",
    "rl_maze": "Single episodes are noisy, so read the smoothed line. Reward rises as the agent stops wandering and exploring dies down.",
    "reinforce": "It nudges up whatever worked, with nothing but its own attempts to learn from, which is why the line is so noisy.",
    "rlhf": "First it learns to write, then a reward model steers it. Text that changes in the reward's direction is the point.",
    "grpo": "It samples a group of answers and rewards those above the group's own average, with no value network.",
    "dpo": "Instead of a reward signal, it learns from which of two answers was preferred.",
    "lora": "The main curve is fine-tuning on clothing, with most weights frozen. Small adapters learn the new job, which is why it is so cheap.",
}
EXTRA_LESSONS = {
    "engram": {"what": "A transformer with a memory ahead of attention: a learned lookup table of recent letter groups.", "why": "Models spend depth rebuilding facts that never change.", "idea": "Hash each recent n-gram to a table row and gate it by the hidden state. Compute what depends on context, look up the rest."},
    "looped_transformer": {"what": "One small block of shared weights, run for several passes instead of stacking many layers.", "why": "Depth and parameters don't have to grow together.", "idea": "Feed the input back in on every pass, and score every pass, so an early one is a real answer."},
    "loopformer": {"what": "One small block run up to 8 times, told how far along the loop it is and how big a step it takes.", "why": "A plain looped model only works at the depth it was trained at.", "idea": "Train a short run of big steps to land where the full run lands, so any number of passes gives an answer."},
    "rayuela": {"what": "The one network: a looped block that re-reads an n-gram memory and routes to experts on every pass.", "why": "Depth, memory and experts usually live in separate models.", "idea": "LoopFormer's shared block with Engram's lookup in front and a few routed experts as its feed-forward."},
    "tile_diffusion": {"what": "Game Boy screens drawn tile by tile by masked diffusion.", "why": "A screen is a grid of reusable 8x8 tiles, much like a sentence is a row of words.", "idea": "Mask tiles, predict them all, keep the surest, repeat: the text diffusion recipe on a grid of tiles."},
    "dit": {"what": "A diffusion transformer that paints Game Boy screens pixel by pixel, then grows them into bigger worlds.", "why": "Denoising pictures doesn't need convolutions: attention over patches can do it.", "idea": "Cut the noisy screen into 8x8 patches, one per tile, and denoise them together, told the noise level and the tileset."},
}


@dataclass
class Sheet:
    """What a session saved about one model."""

    name: str
    folder: Path
    curves: dict[str, list[tuple[float, float]]] = field(default_factory=dict)
    rounds: list[dict] = field(default_factory=list)
    quality: float | None = None
    bar: float | None = None
    bar_from: str | None = None  # the model whose result is the bar (the transformer on Cortázar)
    yardstick: bool = False       # this model's result is the others' bar
    metric: str | None = None
    tier: str = ""
    prompt: str = "To be, or not to be"  # what its writing continues
    device: str = ""
    notes: list[str] = field(default_factory=list)
    evidence: dict[str, float] = field(default_factory=dict)
    higher_is_better: bool = True
    cleared: bool | None = None

    @property
    def seconds(self) -> float:
        return max((r.get("seconds", 0.0) for r in self.rounds), default=0.0)

    @property
    def steps(self) -> int:
        return max((r.get("steps", 0) for r in self.rounds), default=0)

    @property
    def title(self) -> str:
        return self.name.replace("_", " ")


# ---------------------------------------------------------------- reading a session

def read_lessons(path: Path | None = None) -> dict[str, dict[str, str]]:
    """lessons.ts's what, why, idea per model; the one source of a model's plain words."""
    path = path or Path(__file__).resolve().parent.parent / "playground" / "lib" / "lessons.ts"
    lessons = dict(EXTRA_LESSONS)
    if path.exists():
        for name, body in re.findall(r"^  (\w+): \{\n(.*?)^  \},", path.read_text(), re.M | re.S):
            found = {k: json.loads(v) for k, v in re.findall(r'^\s+(what|why|idea|analogy): ("(?:[^"\\]|\\.)*"),?\s*$', body, re.M)}
            if found:
                lessons[name] = found
    return lessons


def read_sheet(session: Path, name: str, events: list[dict]) -> Sheet:
    folder = session / name
    sheet = Sheet(name=name, folder=folder, higher_is_better=get_eval_spec(name).higher_is_better)
    metrics = folder / "metrics.jsonl"
    if metrics.exists():
        for line in metrics.read_text().splitlines():
            row = json.loads(line)
            if isinstance(row.get("value"), (int, float)) and not isinstance(row["value"], bool) and math.isfinite(row["value"]):
                sheet.curves.setdefault(row["key"], []).append((row["step"], float(row["value"])))
    for event in events:
        if event.get("model") != name:
            continue
        if event.get("inference"):
            sheet.quality, sheet.bar, sheet.metric, sheet.cleared = event.get("value"), event.get("bar"), event.get("metric"), event.get("cleared")
            sheet.bar_from = event.get("bar_from")
        else:
            sheet.rounds.append(event)
            sheet.device = event.get("device", sheet.device)
    config = folder / "config.yaml"
    if config.exists():
        saved = yaml.safe_load(config.read_text()) or {}
        sheet.tier = str(saved.get("training_tier", ""))
        sheet.prompt = text_prompt(SimpleNamespace(dataset=saved.get("dataset", "")))
    summary = folder / "inference" / "summary.txt"
    if summary.exists():
        sheet.notes = card_notes(summary.read_text().splitlines()[1:])
    sheet.evidence = {k: v[-1][1] for k, v in sheet.curves.items() if k.startswith("eval_loss_loop_") or k == "gate_open"}
    return sheet


def round_folders(sheet: Sheet) -> list[Path]:
    return sorted(p for p in (sheet.folder / "rounds").glob("r*") if p.is_dir())


def round_pictures(sheet: Sheet) -> tuple[Any, list[tuple[int, Any]]]:
    """(the input, or None; [(round, tile)]) for a picture model."""
    lead, tiles = None, []
    index = ROUND_TILE.get(sheet.name, 0)
    for folder in round_folders(sheet):
        pictures = sorted(folder.glob("*.png"))
        if pictures:
            found = choose_tiles(sheet.name, pictures)
            if len(found) > index:
                lead = found[0] if index else None
                tiles.append((int(folder.name[1:]), found[index]))
    return lead, tiles


def round_writing(sheet: Sheet) -> list[tuple[int, str]]:
    out = []
    for folder in round_folders(sheet):
        summary = folder / "summary.txt"
        if summary.exists():
            found = re.search(r"^generated: (.*)$", summary.read_text(), re.M)
            if found:
                out.append((int(folder.name[1:]), found.group(1)))
    return out


def final_tiles(sheet: Sheet) -> list[Any]:
    pictures = sorted((sheet.folder / "inference").glob("*.png"))
    return choose_tiles(sheet.name, pictures) if pictures else []


# ---------------------------------------------------------------- drawing helpers

PERCENT_METRICS = ("success_rate", "accuracy", "eval_accuracy")


def hero_number(sheet: Sheet) -> str:
    return f"{sheet.quality:.0%}" if sheet.metric in PERCENT_METRICS else short(float(sheet.quality))


def short(value: float) -> str:
    """A number at the precision a reader can use: 0.0582, 1.24, 12.4, 1,280."""
    if abs(value) >= 1000:
        return f"{value:,.0f}"
    return f"{value:.3g}"


def human_note(note: str) -> str:
    """A saved note in reading words: its file name and field names are for the folder, not the page."""
    note = re.sub(r"^\w+\.png: ", "", note)
    note = note.removeprefix("generated: ")
    note = re.sub(r"^knn1_accuracy: ([\d.]+) over (\d+) samples \(chance ~([\d.]+)\)", lambda m: f"Nearest neighbour finds the right class {float(m[1]):.0%} of the time (chance: {float(m[3]):.0%}).", note)
    note = note.replace("rows of [input | reconstruction]", "Pairs: the input, then its reconstruction.")
    note = re.sub(r"^(\w+): ", lambda m: m[1].replace("_", " ").capitalize() + ": ", note)
    return note[:1].upper() + note[1:]


def flat_bar(ax: Any, row: float, value: float, colour: str, thickness: float = 9.0) -> None:
    """A thin bar with a rounded end: the axes clip its other end flat at the baseline."""
    ax.plot([0, value], [row, row], color=colour, lw=thickness, solid_capstyle="round", zorder=2)



def dusk(tile: Any) -> np.ndarray:
    """A tile in the page's colours: greys through the dusk ramp, real colour left alone."""
    rgb = np.asarray(tile.convert("RGB"), dtype=float)
    grey = (np.abs(rgb[..., 0] - rgb[..., 1]) < 6) & (np.abs(rgb[..., 1] - rgb[..., 2]) < 6)
    stops = np.linspace(0, 255, len(RAMP))
    mapped = np.stack([np.interp(rgb[..., 0], stops, [c[i] for c in RAMP]) for i in range(3)], axis=-1)
    return np.where(grey[..., None], mapped, rgb) / 255


def contact(tiles: list[Any], columns: int, gap: int = 2) -> np.ndarray:
    """Tiles laid out on the page's ground at their own resolution, for imshow with crisp pixels."""
    px = max(t.width for t in tiles)
    rows = math.ceil(len(tiles) / columns)
    ground = np.array(matplotlib.colors.to_rgb(SURFACE))
    sheet = np.ones((rows * px + (rows - 1) * gap, columns * px + (columns - 1) * gap, 3)) * ground
    for i, tile in enumerate(tiles):
        r, c = divmod(i, columns)
        y, x = r * (px + gap), c * (px + gap)
        sheet[y:y + px, x:x + px] = dusk(tile.resize((px, px), resample=0))
    return sheet


def best_columns(count: int, width: float, height: float) -> int:
    """The number of columns that makes tiles largest in a box."""
    return max(range(1, count + 1), key=lambda c: min(width / c, height / math.ceil(count / c)))


def wrap(fig: Any, text: str, width_inches: float, size: float, **font: Any) -> list[str]:
    """Greedy word wrap measured with the real font, so lines fit whatever the face is."""
    renderer = fig.canvas.get_renderer()
    prop = matplotlib.font_manager.FontProperties(size=size, **font)
    limit = width_inches * fig.dpi
    lines, current = [], ""
    for word in text.split():
        trial = f"{current} {word}".strip()
        if renderer.get_text_width_height_descent(trial, prop, False)[0] <= limit or not current:
            current = trial
        else:
            lines.append(current)
            current = word
    return lines + ([current] if current else [])


def write(fig: Any, x: float, y: float, text: str, size: float = 10, color: str = INK_2, weight: int = 400, width: float | None = None, max_lines: int | None = None, leading: float = 1.42, family: list[str] | None = None, ha: str = "left") -> float:
    """Text at figure coordinates, wrapped to `width` (a figure fraction). Returns the y below it."""
    family = family or SANS
    lines = wrap(fig, text, width * fig.get_figwidth(), size, family=family, weight=weight) if width else [text]
    if max_lines and len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(" ,.;:") + "…"
    step = size * leading / 72 / fig.get_figheight()
    for i, line in enumerate(lines):
        fig.text(x, y - i * step, line, fontsize=size, color=color, fontweight=weight, family=family, va="top", ha=ha)
    return y - len(lines) * step


def rule(fig: Any, y: float, x0: float = LEFT, x1: float = RIGHT, color: str = RULE) -> None:
    fig.add_artist(plt.Line2D([x0, x1], [y, y], color=color, lw=0.7, transform=fig.transFigure))


def style_axes(ax: Any, integer_x: bool = True) -> None:
    ax.set_facecolor(SURFACE)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(RULE)
    ax.spines["bottom"].set_linewidth(0.7)
    ax.tick_params(colors=INK_3, labelsize=8, length=0, pad=5)
    ax.grid(axis="y", color=GRID, linewidth=0.7)
    ax.set_axisbelow(True)
    ax.yaxis.set_major_locator(MaxNLocator(nbins=4))
    ax.xaxis.set_major_locator(MaxNLocator(nbins=6, integer=integer_x))
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:,.0f}" if abs(v) >= 100 else f"{v:g}"))


def smooth(values: np.ndarray, window: int) -> np.ndarray:
    if window < 2 or len(values) < window:
        return values
    kernel = np.ones(window) / window
    head = np.cumsum(values[: window - 1]) / np.arange(1, window)
    return np.concatenate([head, np.convolve(values, kernel, mode="valid")])


def draw_curves(ax: Any, sheet: Sheet, keys: tuple[str, ...], from_round_one: bool = True, label_ends: bool = True, x_name: str | None = None) -> None:
    """Thin lines on one scale: an end-dot on each, a wash under a lone line, smoothing when noisy."""
    style_axes(ax)
    many = len(keys) > 1
    for slot, key in enumerate(keys):
        data = sheet.curves.get(key, [])
        if not data:
            continue
        x = np.array([d[0] for d in data], dtype=float) + (1 if from_round_one else 0)
        y = np.array([d[1] for d in data])
        colour = SERIES[slot % len(SERIES)]
        noisy = len(y) > 60
        shown = smooth(y, max(2, len(y) // 25)) if noisy else y
        if noisy:
            ax.plot(x, y, color=colour, lw=0.5, alpha=0.22, solid_joinstyle="round", zorder=2)
        ax.plot(x, shown, color=colour, lw=1.8, solid_capstyle="round", solid_joinstyle="round", zorder=3, label=KEY_NAMES.get(key, key.replace("_", " ")))
        if not many and not noisy:  # a wash under spikes is only mud
            ax.fill_between(x, shown, min(shown.min(), 0 if shown.min() > 0 and shown.min() < shown.max() * 0.2 else shown.min()), color=colour, alpha=0.10, lw=0, zorder=1)
        ax.scatter(x[-1:], shown[-1:], s=34, color=colour, edgecolors=SURFACE, linewidths=1.6, zorder=4, clip_on=False)
        if label_ends:
            ax.annotate(short(float(shown[-1])), (x[-1], shown[-1]), xytext=(7, 0), textcoords="offset points", color=INK, fontsize=8.5, va="center", annotation_clip=False)
            if not many and not noisy and len(y) > 1:
                ax.annotate(short(float(shown[0])), (x[0], shown[0]), xytext=(6, 3), textcoords="offset points", color=INK_2, fontsize=8.5, va="bottom", annotation_clip=False)
    if many:
        legend = ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncols=len(keys), frameon=False, fontsize=8.5, handlelength=1.4, columnspacing=1.2, borderaxespad=0, borderpad=0)
        for text in legend.get_texts():
            text.set_color(INK_2)
    if x_name:
        ax.set_xlabel(x_name, color=INK_3, fontsize=8, labelpad=4)
    ax.margins(x=0.02, y=0.12)


def primary_key(sheet: Sheet) -> str:
    if sheet.name in MAIN:
        return MAIN[sheet.name][0]
    usable = {k: v[-1][1] for k, v in sheet.curves.items() if k not in ("eval_loss", "accuracy", "eval_iou", "psnr", "judge_score", "success_rate", "gate_open", "eval_accuracy") and not k.startswith(("eval_loss_loop", "head", "final"))}
    return choose_primary(usable) or "loss"


def x_label(sheet: Sheet) -> str:
    key = primary_key(sheet)
    if key == "episode_reward":
        return "episode"
    if sheet.name in ("grokking", "gnn"):
        return "training step"
    if sheet.name == "alphazero":
        return "game"
    return "round"


# ---------------------------------------------------------------- what the data says, in words

def half_way_round(values: list[float]) -> int | None:
    """The first point (counting from 1) by which half of the total drop had happened."""
    if len(values) < 3 or values[-1] >= values[0]:
        return None
    goal = values[0] - (values[0] - values[-1]) / 2
    return next((i + 1 for i, v in enumerate(values) if v <= goal), None)


def x_positions(sheet: Sheet, key: str) -> list[float]:
    """Where a curve's points sit on its x axis: rounds count from 1, steps and games from 0."""
    shift = 1 if x_label(sheet) == "round" else 0
    return [x + shift for x, _ in sheet.curves.get(key, [])]


def first_at(data: list[tuple[float, float]], level: float) -> float | None:
    return next((x for x, y in data if y >= level), None)


def headline(sheet: Sheet) -> tuple[str, str]:
    """The main chart's title, saying what its data shows, and what is plotted."""
    key = primary_key(sheet)
    data = sheet.curves.get(key, [])
    values = [v for _, v in data]
    if sheet.name == "grokking":
        train, val = sheet.curves.get("train_accuracy", []), sheet.curves.get("val_accuracy", [])
        memorised, understood = first_at(train, 0.9), first_at(val, 0.5)
        if memorised is not None and understood is not None:
            return f"It memorised by step {memorised:,.0f} and understood by step {understood:,.0f}", "Accuracy on training data and on sums it never saw"
        if memorised is not None and val:
            return f"It memorised by step {memorised:,.0f}, but unseen sums are still at {val[-1][1]:.0%}", "Accuracy on training data and on sums it never saw"
        return "Still learning the training sums", "Accuracy on training data and on sums it never saw"
    if sheet.name == "gan":
        return "A duel: the two losses push against each other", "Generator and discriminator loss after each round"
    if key == "episode_reward" and len(values) > 10:
        n = max(5, len(values) // 10)
        return f"Reward went from {np.mean(values[:n]):.2f} to {np.mean(values[-n:]):.2f}", "Reward per episode, smoothed; the faint line is every episode"
    if not values:
        return "No training curve was saved", ""
    plotted = f"{key.replace('_', ' ').capitalize()} after each {x_label(sheet)}"
    if len(values) < 2:
        return f"{key.replace('_', ' ').capitalize()} ended at {number(values[-1])}", plotted
    if sheet.name == "dino" and abs(values[-1] - values[0]) / max(abs(values[0]), 1e-9) < 0.15:
        return "The loss barely moves, and that is expected", plotted
    if values[-1] < values[0]:
        drop = (values[0] - values[-1]) / abs(values[0])
        if sheet.name in CHARACTER_MODELS and key in ("loss", "pretrain_loss") and values[0] < 12:
            return f"From guessing among {math.exp(values[0]):.0f} characters to {math.exp(values[-1]):.1f}", plotted
        xs = x_positions(sheet, key)
        unit = x_label(sheet)
        rounds = unit == "round"  # count rounds; a phase that starts late (lora's fine-tuning) still has few
        total = len(values) if rounds else int(xs[-1]) + 1
        half = half_way_round(values)
        if half and half < len(values) * 0.5:
            where = half if rounds else int(xs[half - 1])
            return f"Loss fell {drop:.0%}, and half of that came by {unit} {where:,} of {total:,}", plotted
        return f"Loss fell {drop:.0%} over {total:,} {unit}s", plotted
    return f"Loss rose from {number(values[0])} to {number(values[-1])}", plotted


def verdict_words(sheet: Sheet) -> tuple[str, str, str]:
    """(icon, words, colour) for how the quality compares with its bar, from the gate's own verdict."""
    if sheet.quality is None:
        return "", "No quality number", INK_3
    if sheet.yardstick:
        return "", "The yardstick: the other writing models must beat it", INK_3
    if sheet.bar is None:
        return "", "No bar for this run", INK_3
    if sheet.bar_from:
        if sheet.cleared:
            return "✓", f"Beats the plain {sheet.bar_from}: {sheet.bar:g}", GOOD
        return "×", f"Not below the plain {sheet.bar_from} yet: {sheet.bar:g}", NOT_YET
    direction = "at least" if sheet.higher_is_better else "at most"
    if sheet.cleared:
        return "✓", f"Clears its bar: {direction} {sheet.bar:g}", GOOD
    return "×", f"Not there yet: {direction} {sheet.bar:g}", NOT_YET


def plain_metric(sheet: Sheet) -> str:
    if sheet.metric == "eval_loss" and sheet.quality is not None and (sheet.name in CHARACTER_MODELS):
        return f"error on unseen text: like choosing among {math.exp(sheet.quality):.1f} characters"
    if sheet.metric == "judge_score":
        return "how sure a classifier is of its pictures, times the digits it covers"
    return METRIC_WORDS.get(sheet.metric or "", "")


def bar_progress(sheet: Sheet) -> float | None:
    """How far along the way to its bar: 1 is exactly at it, whatever the metric's direction."""
    if sheet.bar is None or sheet.quality is None or sheet.bar == 0:
        return None
    if not sheet.higher_is_better:
        return sheet.bar / sheet.quality if sheet.quality > 0 else None
    return sheet.quality / sheet.bar


# ---------------------------------------------------------------- one model

def lineage(name: str) -> str:
    """Where a model sits in the zoo, from the taxonomy."""
    taxon = MODEL_TAXONOMY.get(name)
    if taxon is None:
        return ""
    adds = ", ".join(m.replace("-", " ") for m in taxon.introduces)
    parents = " and ".join(p.replace("_", " ") for p in taxon.builds_on)
    if parents:
        return f"Built on {parents}." + (f" Adds {adds}." if adds else "")
    return f"One of the zoo's atoms. Introduces {adds}." if adds else "One of the zoo's atoms."


def draw_header(fig: Any, sheet: Sheet, lessons: dict) -> None:
    lesson = lessons.get(sheet.name, {})
    fig.text(LEFT, 0.962, sheet.title, fontsize=33, color=INK, fontweight=600, family=SANS, va="top")
    y = write(fig, LEFT, 0.893, lesson.get("what", ""), size=12, color=INK_2, width=0.60, max_lines=2, leading=1.36)
    write(fig, LEFT, y - 0.002, lineage(sheet.name), size=9, color=INK_3, width=0.60, max_lines=1)
    hero_x = 0.70
    if sheet.quality is not None:
        fig.text(hero_x, 0.962, hero_number(sheet), fontsize=33, color=INK, fontweight=600, family=SANS, va="top")
    write(fig, hero_x, 0.893, plain_metric(sheet), size=9.5, color=INK_2, width=RIGHT - hero_x, max_lines=2)
    icon, words, colour = verdict_words(sheet)
    if icon:
        fig.text(hero_x, 0.845, icon, fontsize=11, color=colour, family=SANS, va="top", fontweight=600)
    fig.text(hero_x + (0.016 if icon else 0), 0.845, words, fontsize=9.5, color=INK, family=SANS, va="top", fontweight=500)
    rule(fig, 0.806)


def section_title(fig: Any, x: float, y: float, title: str, subtitle: str, width: float) -> float:
    y = write(fig, x, y, title, size=12, color=INK, weight=600, width=width, max_lines=2, leading=1.3)
    return write(fig, x, y - 0.004, subtitle, size=8.5, color=INK_3, width=width, max_lines=1) if subtitle else y


def draw_strip(fig: Any, x: float, y: float, width: float, height: float, lead: Any, tiles: list[tuple[int, Any]], sheet: Sheet) -> None:
    """A row of tiles with their rounds and losses underneath, sized to the box."""
    if len(tiles) > MAX_TILE_ROUNDS:
        picks = [round(i * (len(tiles) - 1) / (MAX_TILE_ROUNDS - 1)) for i in range(MAX_TILE_ROUNDS)]
        tiles = [tiles[i] for i in picks]
    shown = ([lead] if lead is not None else []) + [t for _, t in tiles]
    labels = (["input"] if lead is not None else []) + [f"round {r}" if i == 0 else str(r) for i, (r, _) in enumerate(tiles)]
    count = len(shown)
    fig_w, fig_h = fig.get_size_inches()
    tile_in = min(width * fig_w / count, height * fig_h)
    side_w, side_h = tile_in * count / fig_w, tile_in / fig_h
    ax = fig.add_axes([x, y - side_h, side_w, side_h])
    ax.imshow(contact(shown, columns=count), interpolation="nearest", aspect="auto")
    ax.axis("off")
    key = primary_key(sheet)
    by_round = {i + 1: v for i, (_, v) in enumerate(sheet.curves.get(key, []))}
    for i, label in enumerate(labels):
        cx = x + (i + 0.5) * side_w / count
        fig.text(cx, y - side_h - 0.008, label, fontsize=8, color=INK_2, family=SANS, ha="center", va="top")
    start = 1 if lead is not None else 0
    for i, (r, _) in enumerate(tiles):
        if r in by_round:
            cx = x + (i + start + 0.5) * side_w / count
            fig.text(cx, y - side_h - 0.026, short(by_round[r]), fontsize=7.5, color=INK_3, family=SANS, ha="center", va="top")


def draw_writing(fig: Any, x: float, y: float, width: float, writing: list[tuple[int, str]], sheet: Sheet, rows: int = 6) -> None:
    """What it wrote after each round, cut to one line, so the text can be read as it improves."""
    if len(writing) > rows:
        picks = sorted({round(i * (len(writing) - 1) / (rows - 1)) for i in range(rows)})
        writing = [writing[i] for i in picks]
    key = primary_key(sheet)
    by_round = {i + 1: v for i, (_, v) in enumerate(sheet.curves.get(key, []))}
    step = 0.0375
    for i, (r, text) in enumerate(writing):
        row = y - i * step
        fig.text(x, row, f"round {r}", fontsize=8.5, color=INK_2, family=SANS, va="top")
        if r in by_round:
            fig.text(x + 0.066, row, short(by_round[r]), fontsize=8.5, color=INK_3, family=SANS, va="top", ha="right")
        write(fig, x + 0.078, row + 0.0005, text.replace(sheet.prompt, "", 1).strip(), size=8.8, color=INK, width=width - 0.078, max_lines=1, family=MONO)


def draw_final(fig: Any, x: float, y: float, width: float, height: float, sheet: Sheet) -> None:
    """What it can do now: its saved pictures, or the text it wrote, with its own notes beside them."""
    game = read_game(sheet) if sheet.name == "alphazero" else []
    if game:
        draw_game(fig, x, y, width, height, game)
        return
    tiles = final_tiles(sheet)[:24]
    notes = [human_note(n) for n in sheet.notes if not n.startswith("prompt:")]
    fig_w, fig_h = fig.get_size_inches()
    if tiles:
        box_w = width * (0.62 if notes else 1.0)
        cols = best_columns(len(tiles), box_w * fig_w, height * fig_h)
        rows = math.ceil(len(tiles) / cols)
        tile_in = min(box_w * fig_w / cols, height * fig_h / rows)
        w, h = tile_in * cols / fig_w, tile_in * rows / fig_h
        ax = fig.add_axes([x, y - h, w, h])
        ax.imshow(contact(tiles, columns=cols), interpolation="nearest", aspect="auto")
        ax.axis("off")
        below = y
        for note in notes[:4]:
            below = write(fig, x + w + 0.016, below, note, size=9, color=INK_2, width=x + width - (x + w + 0.016), max_lines=3) - 0.007
        return
    below = y
    for note in notes[:8]:
        below = write(fig, x, below, note, size=9, color=INK, width=width, max_lines=5, family=MONO, leading=1.5) - 0.004


def read_game(sheet: Sheet) -> list[dict]:
    """A saved game as moves: who played, where, and the board after it."""
    summary = sheet.folder / "inference" / "summary.txt"
    if not summary.exists():
        return []
    moves = []
    for who, where, rest, a, b, c in re.findall(r"([XO]) -> (\d+)([^\n]*)\n\s*([.XO ]+)\n\s*([.XO ]+)\n\s*([.XO ]+)", summary.read_text()):
        value = re.search(r"value ([+-][\d.]+)", rest)
        moves.append({"who": who, "where": int(where), "value": value.group(1) if value else None, "board": [a.split(), b.split(), c.split()]})
    return moves


def draw_game(fig: Any, x: float, y: float, width: float, height: float, moves: list[dict]) -> None:
    """A game as a row of boards, the last move lit, each caption saying who moved."""
    count = max(1, len(moves))
    fig_w, fig_h = fig.get_size_inches()
    size = min(width * fig_w / count - 0.12, height * fig_h - 0.42, 1.0)
    for i, move in enumerate(moves):
        px = x + i * (width / count)
        ax = fig.add_axes([px, y - 0.024 - size / fig_h, size / fig_w, size / fig_h])
        ax.set_xlim(0, 3)
        ax.set_ylim(3, 0)
        ax.axis("off")
        for line in (1, 2):
            ax.plot([line, line], [0, 3], color=RULE, lw=0.8)
            ax.plot([0, 3], [line, line], color=RULE, lw=0.8)
        for r, row in enumerate(move["board"][:3]):
            for c, mark in enumerate(row[:3]):
                if mark in "XO":
                    fresh = r * 3 + c == move["where"]
                    if fresh:
                        ax.add_patch(plt.Rectangle((c + 0.06, r + 0.06), 0.88, 0.88, color=SERIES[0] if mark == "X" else QUIET_BAR, lw=0, zorder=1))
                    ax.text(c + 0.5, r + 0.5, mark, ha="center", va="center", fontsize=max(8, size * 15), color=INK if fresh or mark == "X" else INK_2, fontweight=600, family=SANS, zorder=2)
        who = "The model" if move["who"] == "X" else "Random"
        fig.text(px, y, who, fontsize=8, color=INK_2, family=SANS, va="top")
        if move["value"]:
            fig.text(px, y - 0.024 - size / fig_h - 0.006, f"expects {move['value']}", fontsize=7.5, color=INK_3, family=SANS, va="top")


def draw_lesson(fig: Any, sheet: Sheet, lessons: dict) -> None:
    lesson = lessons.get(sheet.name, {})
    rule(fig, 0.205)
    columns = [("Why it exists", lesson.get("why", "")), ("The idea", lesson.get("idea", "")), ("What to look for", WATCH.get(sheet.name, ""))]
    gap = 0.024
    width = (RIGHT - LEFT - 2 * gap) / 3
    for i, (head, body) in enumerate(columns):
        x = LEFT + i * (width + gap)
        y = write(fig, x, 0.191, head, size=9.5, color=INK, weight=600)
        write(fig, x, y - 0.002, body, size=9.5, color=INK_2, width=width, max_lines=5, leading=1.38)


def draw_footer(fig: Any, sheet: Sheet, session: Path, nano: bool) -> None:
    facts = [f"{sheet.tier} tier" if sheet.tier else "", f"{sheet.steps:,} training steps" if sheet.steps else "", clock(sheet.seconds) if sheet.seconds else "", sheet.device, f"session {session.name}"]
    text = "   ".join(f for f in facts if f)
    if nano:
        text = "A nano run: the layout is real, the numbers and pictures are only a first look.   " + text
    fig.text(LEFT, 0.019, text, fontsize=7.5, color=INK_3, family=SANS, va="bottom")
    fig.text(RIGHT, 0.019, "mini_networks", fontsize=7.5, color=INK_3, family=SANS, va="bottom", ha="right")


def model_page(sheet: Sheet, lessons: dict, session: Path, nano: bool) -> Any:
    fig = plt.figure(figsize=PAGE, dpi=DPI, facecolor=SURFACE)
    fig.canvas.get_renderer()
    draw_header(fig, sheet, lessons)
    lead, tiles = round_pictures(sheet) if sheet.name in PICTURE_MODELS else (None, [])
    writing = round_writing(sheet)
    parts = [p for p in PARTS.get(sheet.name, []) if any(k in sheet.curves for k in p[0])]
    main_keys = tuple(k for k in MAIN.get(sheet.name, (primary_key(sheet),)) if k in sheet.curves)

    left_w = 0.385
    right_x = LEFT + left_w + 0.045
    right_w = RIGHT - right_x
    top, bottom = 0.783, 0.235
    title, subtitle = headline(sheet)
    y = section_title(fig, LEFT, top, title, subtitle, left_w)
    legend_room = 0.025 if len(main_keys) > 1 else 0
    parts_h = 0.165 if parts and (tiles or writing) else 0
    main_ax = fig.add_axes([LEFT + 0.026, bottom + parts_h + (0.03 if parts_h else 0.018), left_w - 0.058, y - 0.012 - legend_room - (bottom + parts_h + (0.03 if parts_h else 0.018))])
    if main_keys:
        draw_curves(main_ax, sheet, main_keys, from_round_one=x_label(sheet) == "round", x_name=x_label(sheet) if not parts_h else None)
        values = [v for _, v in sheet.curves[main_keys[0]]]
        half = half_way_round(values) if len(main_keys) == 1 and x_label(sheet) == "round" else None
        if half and half < len(values) - 1 and len(values) >= 5:
            at = x_positions(sheet, main_keys[0])[half - 1]
            main_ax.axvline(at, color=INK_3, lw=0.7, zorder=1)
            main_ax.annotate("half the drop by here", (at, main_ax.get_ylim()[1]), xytext=(5, -2), textcoords="offset points", fontsize=8, color=INK_2, va="top")
    else:
        main_ax.axis("off")

    if parts_h:
        draw_parts(fig, sheet, parts, LEFT, bottom, left_w, parts_h)

    has_rounds = bool(tiles or writing)
    if has_rounds:
        middle = 0.53 if tiles else 0.455  # six rows of writing need more room than a strip
        if tiles:
            sub = "The input first, then what it made of it after each round. Loss underneath." if lead is not None else "The same starting point after each round. Loss underneath."
            y = section_title(fig, right_x, top, "Watch it learn, round by round", sub, right_w)
            draw_strip(fig, right_x, y - 0.012, right_w, y - 0.012 - middle - 0.052, lead, tiles, sheet)
        else:
            y = section_title(fig, right_x, top, "Watch it learn to write", f"What it wrote after each round, from the prompt “{sheet.prompt}”.", right_w)
            draw_writing(fig, right_x, y - 0.012, right_w, writing, sheet)
        y = section_title(fig, right_x, middle - 0.005, "What it can do now", "", right_w) - 0.008
        draw_final(fig, right_x, y, right_w, y - bottom, sheet)
    elif parts:
        middle = 0.51
        y_top = top
        draw_parts(fig, sheet, parts, right_x, middle + 0.02, right_w, y_top - middle - 0.02, titled=True)
        y = section_title(fig, right_x, middle - 0.005, "What it can do now", "", right_w) - 0.008
        draw_final(fig, right_x, y, right_w, y - bottom, sheet)
    else:
        y = section_title(fig, right_x, top, "What it can do now", "", right_w) - 0.008
        draw_final(fig, right_x, y, right_w, y - bottom, sheet)
    draw_lesson(fig, sheet, lessons)
    draw_footer(fig, sheet, session, nano)
    return fig


def draw_parts(fig: Any, sheet: Sheet, parts: list, x: float, y: float, width: float, height: float, titled: bool = True) -> None:
    """Small multiples: each part of the story on its own scale, never a second axis."""
    gap = 0.035
    each = (width - gap * (len(parts) - 1)) / len(parts)
    for i, (keys, title, sub) in enumerate(parts):
        px = x + i * (each + gap)
        below = write(fig, px, y + height, title, size=9.5, color=INK, weight=600)
        below = write(fig, px, below + 0.002, sub, size=8, color=INK_3, width=each, max_lines=1)
        present = tuple(k for k in keys if k in sheet.curves)
        if all(len(sheet.curves[k]) == 1 for k in present):  # numbers from the final check, not curves
            ax = fig.add_axes([px + 0.045, y, each - 0.075, below - 0.008 - y])  # room for the names left, the numbers right
            draw_values(ax, sheet, present)
            continue
        legend = 0.022 if len(present) > 1 else 0
        ax = fig.add_axes([px + 0.024, y, each - 0.05, below - 0.008 - legend - y])
        draw_curves(ax, sheet, present, from_round_one=x_label(sheet) == "round")


def draw_values(ax: Any, sheet: Sheet, keys: tuple[str, ...]) -> None:
    """One thin bar per number of the final check, the lowest loss lit, on one scale from zero."""
    style_axes(ax)
    values = [sheet.curves[k][-1][1] for k in keys]
    best = min(values) if not sheet.higher_is_better else max(values)
    for row, (key, value) in enumerate(zip(keys, values)):
        flat_bar(ax, row, value, SERIES[0] if value == best else QUIET_BAR, thickness=5.0)
        ax.annotate(short(value), (value, row), xytext=(7, 0), textcoords="offset points", color=INK, fontsize=8.5, va="center", annotation_clip=False)
    ax.set_yticks(range(len(keys)))
    ax.set_yticklabels([KEY_NAMES.get(k, k.replace("_", " ")) for k in keys], fontsize=8.5, color=INK_2)
    ax.tick_params(axis="y", length=0)
    ax.set_xticks([])
    ax.set_xlim(0, max(values) * 1.25)
    ax.set_ylim(len(keys) - 0.5, -0.5)


# ---------------------------------------------------------------- the whole session

def session_page(sheets: list[Sheet], session: Path, nano: bool) -> Any:
    fig = plt.figure(figsize=PAGE, dpi=DPI, facecolor=SURFACE)
    fig.canvas.get_renderer()
    fig.text(LEFT, 0.962, "The session at a glance", fontsize=30, color=INK, fontweight=600, family=SANS, va="top")
    when = re.match(r"(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})", session.name)
    stamp = datetime(*map(int, when.groups())).strftime("%-d %B %Y, %H:%M") if when else session.name
    write(fig, LEFT, 0.9, f"{stamp}. One sheet per model follows, with the full story of each.", size=11, color=INK_2, width=0.55)

    measured = [s for s in sheets if bar_progress(s) is not None]
    cleared = [s for s in measured if bar_progress(s) >= 1]
    total = sum(s.seconds for s in sheets)
    tiles = [("Models trained", str(len(sheets))), ("Cleared their bar", f"{len(cleared)} of {len(measured)}" if measured else "no bars"), ("Training time", clock(total)), ("Training steps", f"{sum(s.steps for s in sheets):,}")]
    for i, (label, value) in enumerate(tiles):
        x = 0.585 + i * 0.095
        fig.text(x, 0.962, value, fontsize=17, color=INK, fontweight=600, family=SANS, va="top")
        fig.text(x, 0.925, label, fontsize=8.5, color=INK_3, family=SANS, va="top")
    rule(fig, 0.868)

    top, floor = 0.845, 0.055
    col1, w1 = LEFT, 0.285
    col2, w2 = col1 + w1 + 0.04, 0.3
    col3 = col2 + w2 + 0.04
    w3 = RIGHT - col3

    # how close each got to its bar
    ordered = sorted(measured or sheets, key=lambda s: bar_progress(s) or 0, reverse=True)
    y = section_title(fig, col1, top, "How close each got to its bar" if measured else "Every model's result", "1 means exactly at the bar, whichever way its metric runs" if measured else "A nano run has no bars", w1)
    ax = fig.add_axes([col1 + 0.105, floor, w1 - 0.135, y - 0.012 - floor])
    ax.set_facecolor(SURFACE)
    for side in ("top", "right", "left", "bottom"):
        ax.spines[side].set_visible(False)
    ax.set_yticks([])
    ax.tick_params(colors=INK_3, labelsize=8, length=0)
    limit = 1.6
    ax.set_xlim(0, limit)
    ax.set_ylim(len(ordered) - 0.4, -0.6)
    for i, s in enumerate(ordered):
        progress = bar_progress(s)
        ax.text(-0.03, i, s.title, fontsize=8.5, color=INK_2, ha="right", va="center", family=SANS, transform=ax.get_yaxis_transform())
        if progress is None:
            ax.text(0.02, i, f"{short(float(s.quality))}  {(s.metric or '').replace('_', ' ')}" if s.quality is not None else "", fontsize=8.5, color=INK, va="center", family=SANS)
            continue
        ok = progress >= 1
        shown = min(progress, limit)
        flat_bar(ax, i, shown, GOOD if ok else NOT_YET, thickness=4.0)
        ax.annotate(f"{'✓' if ok else '×'} {hero_number(s)}", (shown, i), xytext=(6, 0), textcoords="offset points", fontsize=8, color=INK, va="center", family=SANS, bbox={"boxstyle": "square,pad=0.15", "fc": SURFACE, "ec": "none"}, zorder=4)
    if measured:
        ax.axvline(1, color=INK_3, lw=0.8, zorder=1)
        ax.set_xticks([0, 1])
        ax.set_xticklabels(["0", "its bar"], fontsize=8, color=INK_3)
    else:
        ax.set_xticks([])

    # text models on the same task
    # text_diffusion stays out: it fills in masked characters, which is a different exam
    readers = sorted((s for s in sheets if s.metric == "eval_loss" and s.name in CHARACTER_MODELS and s.quality is not None), key=lambda s: s.quality)
    next_top = top
    if readers:
        best = readers[0]
        y = section_title(fig, col2, next_top, f"Same text, same task: {best.title} leads", "Error on unseen text, as characters to choose among. Lower is better", w2)
        height = min(0.3, 0.03 * len(readers) + 0.02)
        ax = fig.add_axes([col2 + 0.105, y - 0.012 - height, w2 - 0.145, height])
        ax.set_facecolor(SURFACE)
        for side in ax.spines.values():
            side.set_visible(False)
        ax.set_xticks([])
        ax.set_yticks([])
        ax.set_ylim(len(readers) - 0.5, -0.5)
        values = [math.exp(s.quality) for s in readers]
        ax.set_xlim(0, max(values) * 1.02)
        for i, (s, v) in enumerate(zip(readers, values)):
            flat_bar(ax, i, v, SERIES[0] if i == 0 else QUIET_BAR)
            ax.text(-0.02, i, s.title, fontsize=8.5, color=INK_2, ha="right", va="center", transform=ax.get_yaxis_transform(), family=SANS)
            ax.annotate(f"{v:.1f}", (v, i), xytext=(8, 0), textcoords="offset points", fontsize=8.5, color=INK, va="center", family=SANS)
        next_top = y - 0.012 - height - 0.04

    # where the time went
    slow = sorted(sheets, key=lambda s: s.seconds, reverse=True)[:8]
    if slow and slow[0].seconds > 0:
        share = sum(s.seconds for s in slow[:2]) / max(total, 1e-9)
        y = section_title(fig, col2, next_top, f"Where the time went: {slow[0].title} and {slow[1].title if len(slow) > 1 else ''} took {share:.0%}", "Training time, slowest eight", w2)
        height = max(0.08, y - 0.012 - floor)
        ax = fig.add_axes([col2 + 0.105, floor, w2 - 0.145, height])
        ax.set_facecolor(SURFACE)
        for side in ax.spines.values():
            side.set_visible(False)
        ax.set_xticks([])
        ax.set_yticks([])
        ax.set_ylim(len(slow) - 0.5, -0.5)
        longest = slow[0].seconds
        ax.set_xlim(0, longest * 1.02)
        for i, s in enumerate(slow):
            flat_bar(ax, i, s.seconds, SERIES[0])
            ax.text(-0.02, i, s.title, fontsize=8.5, color=INK_2, ha="right", va="center", transform=ax.get_yaxis_transform(), family=SANS)
            ax.annotate(clock(s.seconds), (s.seconds, i), xytext=(8, 0), textcoords="offset points", fontsize=8.5, color=INK, va="center", family=SANS)

    # what the picture models make now
    gallery = [(s, final_tiles(s)) for s in sheets if s.name in PICTURE_MODELS]
    gallery = [(s, t) for s, t in gallery if t]
    if gallery:
        y = section_title(fig, col3, top, "What the picture models make", "One sample from each, now that training is over", w3)
        cols = best_columns(len(gallery), w3 * PAGE[0], (y - 0.012 - floor) * PAGE[1] * 0.86)
        rows = math.ceil(len(gallery) / cols)
        cell_w = w3 / cols
        cell_h = (y - 0.012 - floor) / rows
        for i, (s, t) in enumerate(gallery):
            r, c = divmod(i, cols)
            size_w = cell_w - 0.012
            size_h = size_w * PAGE[0] / PAGE[1]
            if size_h > cell_h - 0.03:
                size_h = cell_h - 0.03
                size_w = size_h * PAGE[1] / PAGE[0]
            cx = col3 + c * cell_w
            cy = y - 0.012 - r * cell_h
            ax = fig.add_axes([cx, cy - size_h, size_w, size_h])
            ax.imshow(dusk(t[min(ROUND_TILE.get(s.name, 0), len(t) - 1)]), interpolation="nearest", aspect="auto")
            ax.axis("off")
            fig.text(cx, cy - size_h - 0.005, s.title, fontsize=8, color=INK_2, family=SANS, va="top")
    if nano:
        fig.text(LEFT, 0.019, "A nano run: the layout is real, the numbers and pictures are only a first look.", fontsize=7.5, color=INK_3, family=SANS, va="bottom")
    fig.text(RIGHT, 0.019, "mini_networks", fontsize=7.5, color=INK_3, family=SANS, va="bottom", ha="right")
    return fig


# ---------------------------------------------------------------- the book

def draw_session(session: Path) -> Path:
    """Every sheet of a session, into <session>/prints/. Returns that folder."""
    plt.rcParams.update({"font.family": SANS, "axes.unicode_minus": False, "pdf.fonttype": 42})
    session = Path(session).resolve()
    events = [json.loads(line) for line in (session / "rounds.jsonl").read_text().splitlines()] if (session / "rounds.jsonl").exists() else []
    order = list(dict.fromkeys(e["model"] for e in events if e.get("model")))
    lessons = read_lessons()
    settings = session / "settings.json"
    chosen = json.loads(settings.read_text()) if settings.exists() else {}
    nano = bool(chosen.get("nano"))
    sheets = [read_sheet(session, name, events) for name in order if (session / name).is_dir()]
    for sheet in sheets:
        sheet.yardstick = sheet.name == "transformer" and any(s.bar_from == "transformer" for s in sheets)
    out = session / "prints"
    out.mkdir(exist_ok=True)
    with PdfPages(out / "book.pdf") as book:
        fig = session_page(sheets, session, nano)
        fig.savefig(out / "00-session.png", facecolor=SURFACE)
        book.savefig(fig, facecolor=SURFACE)
        plt.close(fig)
        for sheet in sheets:
            fig = model_page(sheet, lessons, session, nano)
            fig.savefig(out / f"{sheet.name}.png", facecolor=SURFACE)
            book.savefig(fig, facecolor=SURFACE)
            plt.close(fig)
    return out


def draw_rotation(draw: Path) -> Path:
    """One draw of two-faced pictures as a sheet: the best combinations, each in steps."""
    plt.rcParams.update({"font.family": SANS, "axes.unicode_minus": False})
    draw = Path(draw).resolve()
    ranking = json.loads((draw / "ranking.json").read_text())
    run = draw.parent.parent
    config = yaml.safe_load((run / "config.yaml").read_text()) if (run / "config.yaml").exists() else {}
    fig = plt.figure(figsize=PAGE, dpi=DPI, facecolor=SURFACE)
    fig.canvas.get_renderer()
    fig.text(LEFT, 0.962, "Pictures with two faces", fontsize=30, color=INK, fontweight=600, family=SANS, va="top")
    write(fig, LEFT, 0.9, "Each picture reads as one thing as it is, and as another turned or mirrored. The model never saw such a picture: it only learned plain classes. The faces come from switching what it is asked for, and which way up it looks, every ten denoising steps.", size=10.5, color=INK_2, width=0.62, max_lines=3)
    good = sum(c["both_ways"] >= 0.5 for c in ranking)
    ranking = sorted(ranking, key=lambda c: (c["both_ways"], min(c["face_a"], c["face_b"])), reverse=True)
    samples = 32
    tiles = [("Combinations drawn", str(len(ranking))), ("Read both ways half the time", str(good)), ("Trained on", str(config.get("dataset", "mnist")).replace("_", " "))]
    for i, (label, value) in enumerate(tiles):
        x = 0.652 + i * 0.106
        fig.text(x, 0.962, value, fontsize=17, color=INK, fontweight=600, family=SANS, va="top")
        write(fig, x, 0.925, label, size=8.5, color=INK_3, width=0.09, max_lines=2, leading=1.25)
    rule(fig, 0.815)
    shown = [c for c in ranking if (draw / f"{c.get('slug')}-steps.png").exists()][:14]
    rows, gap = math.ceil(len(shown) / 2) or 1, 0.03
    width = (RIGHT - LEFT - gap) / 2
    top, floor = 0.795, 0.05
    cell = (top - floor) / rows
    for i, card in enumerate(shown):
        r, c = divmod(i, 2)
        x, y = LEFT + c * (width + gap), top - r * cell
        fig.text(x, y, f"{card['a']} ↔ {card['b']}", fontsize=10.5, color=INK, fontweight=600, family=SANS, va="top")
        words = f"{card['turn']}, read both ways in {card['both_ways']:.0%} of {samples} samples"
        fig.text(x + width, y - 0.002, words, fontsize=8, color=INK_3, family=SANS, va="top", ha="right")
        steps = tiles_of(draw / f"{card['slug']}-steps.png")
        side_h = cell - 0.036
        side_w = min(width, side_h * PAGE[1] * len(steps) / PAGE[0])
        ax = fig.add_axes([x, y - 0.024 - side_h, side_w, side_h])
        ax.imshow(contact(steps, columns=len(steps)), interpolation="nearest", aspect="auto")
        ax.axis("off")
    fig.text(LEFT, 0.019, f"Each row: noise to picture, then the same picture turned. {run.name}, draw {draw.name}.", fontsize=7.5, color=INK_3, family=SANS, va="bottom")
    fig.text(RIGHT, 0.019, "mini_networks", fontsize=7.5, color=INK_3, family=SANS, va="bottom", ha="right")
    out = draw / "print.png"
    fig.savefig(out, facecolor=SURFACE)
    plt.close(fig)
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("session", nargs="?", default="runs/training/latest", help="a session folder; the newest one by default")
    args = p.parse_args(argv)
    session = Path(args.session)
    if (session / "ranking.json").exists():
        print(f"Print saved as {draw_rotation(session)}")
        return 0
    if not (session / "rounds.jsonl").exists():
        print(f"No training session at {session}. Nothing to print yet: run make train-nano or make train.", file=sys.stderr)
        return 1
    out = draw_session(session)
    print(f"Prints are in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
