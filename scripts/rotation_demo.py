"""Pictures with two faces: train a class-conditioned diffusion model, then draw combinations.

Each picture reads as one class as it is and as another turned upside down or mirrored. The
model only has to learn plain classes; the two faces come from sampling. tri_mnist trains one
model on digits, clothes and Japanese characters together, so a sneaker can turn into a 7.

    make train-cond-diffusion                    train on MNIST, then draw
    make train-cond-diffusion DATASET=tri_mnist  the same with all 30 classes
    make train-cond-diffusion TIER=M             a quick look
    make rotation-draw                           new combinations from the saved weights, no training
    make rotation-draw COMBOS=36 SEED=7          more of them, a different draw

A small classifier, trained on the same data, scores each face. Combinations appear best first,
each as the diffusion process in steps for the sample that reads best both ways: noise to
picture, then the same picture turned. Weights land in runs/rotation/<stamp>-<dataset>/, and
draws in draws/<stamp>/ inside it: every sample of every combination, its steps, the terminal
as you saw it (terminal.svg) and a designed sheet (print.png).
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from rich.console import Console
from rich.panel import Panel
from rich.text import Text

from train_loop import (
    BUTTER,
    DIM,
    EDGE,
    LILAC,
    MINT,
    PEACH,
    ROSE,
    TILE_PX,
    clock,
    filmstrip,
    number,
    open_archive,
    resolve_device,
    sparkline,
    use_performance_cores,
)

from mini_networks.core.logging.mlflow_sink import attach_results, is_mlflow_enabled

DIGITS = [str(i) for i in range(10)]
CLOTHES = ["t-shirt", "trousers", "pullover", "dress", "coat", "sandal", "shirt", "sneaker", "bag", "boot"]
KANA = ["kana o", "kana ki", "kana su", "kana tsu", "kana na", "kana ha", "kana ma", "kana ya", "kana re", "kana wo"]
CLASS_NAMES = {"mnist": DIGITS, "fashion_mnist": CLOTHES, "kmnist": KANA, "tri_mnist": DIGITS + CLOTHES + KANA}
TURN_NAMES = {2: "half turn", "mirror": "mirror", 1: "quarter turn"}
# the pairs people come for; the rest of a draw is random
FIRST_PICKS = {
    "mnist": [(6, 9, 2), (3, 8, 2), (2, 6, "mirror"), (3, 5, "mirror"), (4, 7, 2), (2, 5, 2)],
    "fashion_mnist": [(7, 9, "mirror"), (1, 3, 2), (0, 6, 2), (5, 7, 2), (8, 0, 2), (2, 4, "mirror")],
    "kmnist": [(0, 5, 2), (1, 2, "mirror"), (3, 6, 2), (4, 7, "mirror"), (8, 9, 2), (0, 9, "mirror")],
    "tri_mnist": [(17, 7, 2), (11, 1, 2), (6, 18, 2), (0, 18, "mirror"), (3, 23, "mirror"), (19, 2, 2), (26, 8, 2), (13, 25, "mirror")],
}
JUDGE_EPOCHS = 2  # a judge only has to tell upright classes apart; MNIST's reaches about 0.98
SAMPLES = 32  # per combination; the strip follows the one that reads best both ways


def class_family(dataset: str, label: int) -> int:
    return label // 10 if dataset == "tri_mnist" else 0


def choose_combos(dataset: str, count: int, seed: int) -> list[tuple[int, int, int | str]]:
    """First picks, then random pairs; in tri_mnist the random ones cross families, for the weird ones.
    Half turns and mirrors mostly: a quarter turn rarely gets through, but sometimes it's lovely."""
    names = CLASS_NAMES[dataset]
    combos = list(FIRST_PICKS[dataset])[:count]
    rng = random.Random(seed)
    seen = {(a, b, t) for a, b, t in combos}
    while len(combos) < count:
        a, b = rng.randrange(len(names)), rng.randrange(len(names))
        if a == b or (dataset == "tri_mnist" and class_family(dataset, a) == class_family(dataset, b)):
            continue
        turn = rng.choice([2, 2, "mirror", "mirror", 1])
        if (a, b, turn) not in seen:
            seen.add((a, b, turn))
            combos.append((a, b, turn))
    return combos


def find_weights(root: Path, dataset: str) -> Path | None:
    """The newest run with weights for this dataset. MNIST also accepts the older clip_guided_diffusion runs."""
    runs = list((root / "rotation").glob(f"*-{dataset}"))
    if dataset == "mnist":
        runs += [p for p in (root / "clip_guided_diffusion").glob("*") if p.name >= "20261106"]
    runs = [r for r in runs if (r / "artifacts" / "unet.pt").exists()]
    return max(runs, key=lambda r: r.name[:15], default=None)


def denoising_steps(frames: list, count: int) -> list:
    """`count` frames for a strip, first and last kept. Denoising shows late, so they crowd towards
    the end: evenly spaced ones would be a row of plain noise and then, suddenly, a picture."""
    if len(frames) <= count:
        return frames
    if count == 1:
        return frames[-1:]
    return [frames[round((i / (count - 1)) ** 0.5 * (len(frames) - 1))] for i in range(count)]


def rank_key(card: dict) -> tuple[float, float]:
    """How often a picture reads both ways; then the weaker face, which breaks ties."""
    return card["both_ways"], min(card["face_a"], card["face_b"])


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, text in (("train", "train, then draw"), ("draw", "draw from the newest saved weights")):
        q = sub.add_parser(name, help=text)
        q.add_argument("--dataset", choices=sorted(CLASS_NAMES), default="mnist")
        q.add_argument("--combos", type=int, default=18, help="how many combinations to draw")
        q.add_argument("--seed", type=int, default=42, help="change it for a different draw")
        q.add_argument("--device", default="auto", help="auto (the best this machine has), mps, cpu or cuda")
        q.add_argument("--root", default="runs", help="runs folder")
        q.add_argument("--no-archive", action="store_true", help="don't log to the MLflow archive service")
        if name == "train":
            q.add_argument("--tier", choices=["S", "M", "L"], default="L", help="L is the full budget, M a quick look, S one batch")
    args = p.parse_args(argv)

    use_performance_cores()
    open_archive(argparse.Namespace(nano=False, calibrate=False, no_archive=args.no_archive, session=None))

    import numpy as np
    import torch
    import torch.nn.functional as F
    from torchvision.utils import make_grid, save_image

    from mini_networks.compositions.clip_guided_diffusion import CLIPGuidedDiffusion, CLIPGuidedDiffusionConfig, turn_view
    from mini_networks.core.logging.logger import Logger
    from mini_networks.core.registry import get_model_registry

    console = Console()
    # everything shown is also saved, as terminal.svg in the draw's folder
    recording = Console(record=True, file=open(os.devnull, "w"), width=console.width, force_terminal=True, color_system="truecolor")

    def show(renderable: Any) -> None:
        console.print(renderable)
        recording.print(renderable)

    device = resolve_device(args.device)
    root = Path(args.root).resolve()
    names = CLASS_NAMES[args.dataset]
    started = time.perf_counter()

    def working(what: str):
        return console.status(what, spinner="line")

    def epoch_logger(label: str, epochs: int, folder: Path, mirror: bool) -> Logger:
        history: list[float] = []

        class EpochLogger(Logger):
            """The run contract, plus one line per epoch in the training loop's columns."""

            def log_metric(self, step: int, key: str, value) -> None:
                super().log_metric(step, key, value)
                if not isinstance(value, (int, float)) or not key.endswith("loss"):
                    return
                before = history[-1] if history else None
                history.append(float(value))
                line = Text(no_wrap=True)
                line.append(f"{label:<12}", style=LILAC)
                line.append(f"{step + 1:>3}/{epochs:<3} ", style=DIM)
                line.append(f"{number(value):>10}  ", style=f"bold {BUTTER}")
                change = (value - before) / abs(before) * 100 if before else None
                line.append(f"{'▼' if change < 0 else '▲'} {min(abs(change), 999):.0f}%".ljust(8) if before else " " * 8, style=MINT if before and change < 0 else ROSE)
                line.append(f"{sparkline(history, 10):<11}", style=PEACH)
                line.append(f"{clock(time.perf_counter() - started):>8}", style=DIM)
                show(line)

        return EpochLogger(output_dir=str(folder), run_name=folder.name, mirror=mirror)

    def judge_config(tier: str, run: Path) -> tuple:
        Config, Trainer, make_loader = get_model_registry()["classifier"]
        return Config(training_tier=tier, dataset=args.dataset, num_classes=len(names), epochs=JUDGE_EPOCHS, device=device, resume=False, output_dir=str(run / "judge"), run_name="judge"), Trainer, make_loader

    def train_judge(tier: str, run: Path) -> None:
        config, Trainer, make_loader = judge_config(tier, run)
        logger = epoch_logger("judge", config.effective_epochs, run / "judge", mirror=False)
        Trainer().train(config, make_loader(config, split="train"), logger)
        logger.close()

    # ---- weights
    run_id = None
    if args.cmd == "train":
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        run = root / "rotation" / f"{stamp}-{args.dataset}"
        config = CLIPGuidedDiffusionConfig(training_tier=args.tier, dataset=args.dataset, n_classes=len(names), device=device, seed=args.seed, resume=False)
        show(Panel(Text(f"{args.dataset} on {device}, tier {args.tier}: a judge, then {config.effective_epochs} epochs of diffusion on {len(names)} classes.", style=BUTTER), title=f"[bold {BUTTER}]rotation[/]", title_align="left", border_style=EDGE, expand=False))
        logger = epoch_logger("diffusion", config.effective_epochs, run, mirror=True)
        logger.set_tags({"model": "rotation", "dataset": args.dataset, "session": run.name, "tier": args.tier, "device": device, "torch": torch.__version__})
        torch.manual_seed(args.seed)
        random.seed(args.seed)
        np.random.seed(args.seed)
        pipeline = CLIPGuidedDiffusion()
        status = "FAILED"
        try:
            with working("training"):
                logger.log_config(config.model_dump())
                train_judge(args.tier, run)
                pipeline.train_diffusion(config, logger)
            status = "FINISHED"
        finally:
            logger.close(status=status)
        run_id = logger.mlflow_run_id
        (run / "run.json").write_text(json.dumps({"mlflow_run_id": run_id}))
    else:
        run = find_weights(root, args.dataset)
        if run is None:
            show(Text(f"No saved weights for {args.dataset} yet. Train some with: make train-cond-diffusion DATASET={args.dataset}", style=ROSE))
            return 1
        saved = yaml.safe_load((run / "config.yaml").read_text())
        config = CLIPGuidedDiffusionConfig(training_tier=saved["training_tier"], dataset=args.dataset, n_classes=len(names), device=device, resume=False)
        pipeline = CLIPGuidedDiffusion()
        pipeline.unet = pipeline._build_unet(config)
        pipeline.unet.load_state_dict(torch.load(run / "artifacts" / "unet.pt", map_location=device, weights_only=True))
        pipeline.scheduler = pipeline._build_scheduler(config)
        if (run / "run.json").exists():
            run_id = json.loads((run / "run.json").read_text()).get("mlflow_run_id")
        show(Text(f"Drawing from {run.name}, tier {saved['training_tier']}.", style=DIM))
        if not (run / "judge" / "artifacts" / "model.pt").exists():
            with working("training a judge"):
                train_judge(saved["training_tier"], run)

    # ---- the judge
    judge_cfg, Trainer, _ = judge_config(config.training_tier, run)
    judge_trainer = Trainer()
    judge_trainer.load_checkpoint(judge_cfg, run / "judge" / "artifacts")
    judge = judge_trainer.model.eval()

    @torch.no_grad()
    def read(x: torch.Tensor, label: int) -> torch.Tensor:
        return F.softmax(judge(x.to(device)), dim=-1)[:, label].cpu()

    # ---- draw
    draw_dir = run / "draws" / datetime.now().strftime("%Y%m%d-%H%M%S")
    draw_dir.mkdir(parents=True)
    torch.manual_seed(args.seed)
    across = max(6, (console.width - 3) // (TILE_PX + 1))

    def sheet_tiles(images: torch.Tensor) -> list:
        from PIL import Image

        pixels = (images.clamp(0, 1) * 255).byte().squeeze(1).numpy()
        return [Image.fromarray(a).convert("RGB") for a in pixels]

    cards = []
    combos = choose_combos(args.dataset, args.combos, args.seed)
    for i, (a, b, turn) in enumerate(combos):
        with working(f"combination {i + 1} of {len(combos)}: {names[a]} and {names[b]}"):
            images, frames = pipeline.two_faces(a, b, turn, config, n_samples=SAMPLES, return_frames=True)
            turned = turn_view(images, turn)
            face_a, face_b = read(images, a), read(turned, b)
        order = torch.min(face_a, face_b).argsort(descending=True)
        good = ((face_a > 0.5) & (face_b > 0.5)).float().mean().item()
        slug = f"{names[a]}__{names[b]}__{TURN_NAMES[turn]}".replace(" ", "-")
        save_image(make_grid(torch.cat([images[order], turned[order]]), nrow=SAMPLES // 2), str(draw_dir / f"{slug}.png"))
        cards.append({"a": names[a], "b": names[b], "turn": TURN_NAMES[turn], "face_a": face_a.mean().item(), "face_b": face_b.mean().item(), "both_ways": good, "slug": slug, "steps": [f[order[0]] for f in frames], "final": images[order[0]], "final_turned": turned[order[0]]})

    cards.sort(key=rank_key, reverse=True)
    (draw_dir / "ranking.json").write_text(json.dumps([{k: v for k, v in c.items() if k not in ("steps", "final", "final_turned")} for c in cards], indent=1))
    for card in cards:
        strip = torch.stack(denoising_steps(card["steps"], across - 2) + [card["final"], card["final_turned"]])
        saved = torch.stack(denoising_steps(card["steps"], 8) + [card["final"], card["final_turned"]])
        save_image(make_grid(saved, nrow=saved.size(0)), str(draw_dir / f"{card['slug']}-steps.png"))
        info = Text(no_wrap=True, overflow="ellipsis")
        info.append(f"{card['face_a']:.2f} / {card['face_b']:.2f}", style=f"bold {BUTTER}")
        info.append(f"  {card['both_ways']:.0%} read both ways. Noise to picture, then the same picture, {card['turn']}.", style=MINT if card["both_ways"] >= 0.5 else DIM)
        show(Panel(Text.assemble(info, "\n", filmstrip(sheet_tiles(strip), count=strip.size(0))), title=f"[bold {LILAC}]{card['a']} ↔ {card['b']}[/]", title_align="left", border_style=EDGE, padding=(0, 1), expand=False))

    if run_id and is_mlflow_enabled():
        attach_results(run_id, {f"both_ways_{c['a']}_{c['b']}".replace(" ", "_").replace("-", "_"): c["both_ways"] for c in cards}, draw_dir, f"draws/{draw_dir.name}")
    show(Text.assemble((f"{clock(time.perf_counter() - started)}. Numbers: how surely a classifier reads each face. Every sample is in\n", DIM), (str(draw_dir), BUTTER)))
    try:
        from training_prints import draw_rotation

        with working("drawing the print"):
            show(Text.assemble(("The print: ", DIM), (str(draw_rotation(draw_dir)), BUTTER)))
    except Exception as exc:
        show(Text(f"No print this time ({type(exc).__name__}: {exc}).", style=DIM))
    recording.save_svg(str(draw_dir / "terminal.svg"), title=f"two faces {draw_dir.name}", clear=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
