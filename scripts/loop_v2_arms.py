"""Train looped_transformer_v2's arms and their baselines on one fixed budget, one after another.

Each arm is a registry model plus config overrides. Every arm gets the same
optimizer, batch, steps and held-out batches, so the eval_loss / eval_bpc columns
compare. Char arms compare by eval_loss; the byte (H-Net) arm only by eval_bpc.

  PYTHONPATH=src python scripts/loop_v2_arms.py --out runs/loop-v2 --steps 1000 --epochs 10
  PYTHONPATH=src python scripts/loop_v2_arms.py --out /tmp/smoke --steps 3 --epochs 1 --eval-batches 2 --arms v2,v2-hnet

Writes <out>/<arm>/{config.yaml,metrics.jsonl,artifacts/{model.pt,tokenizer.json}} and
one RESULT line per arm in <out>/results.jsonl (metrics, parameters, seconds, samples).
"""
from __future__ import annotations

import argparse
import itertools
import json
import logging
import time
from pathlib import Path

import torch

from mini_networks.core.logging.logger import Logger
from mini_networks.core.registry import get_model_registry

log = logging.getLogger(__name__)

ARMS: dict[str, tuple[str, dict]] = {
    "transformer": ("transformer", {}),
    "v1": ("looped_transformer", {}),
    "v2-plain": ("looped_transformer_v2", {"depth_attn": False, "cross_loop": False}),
    "v2-depth": ("looped_transformer_v2", {"cross_loop": False}),
    "v2-cross": ("looped_transformer_v2", {"depth_attn": False}),
    "v2": ("looped_transformer_v2", {}),
    "v2-hnet": ("looped_transformer_v2", {"hnet": True, "tokenizer_type": "byte"}),
}
PROMPTS = ["La Maga ", "Oliveira ", "—¿Te das cuenta? —dijo "]


def run_arm(name: str, args: argparse.Namespace) -> dict:
    model_name, overrides = ARMS[name]
    config_cls, trainer_cls, loader_fn = get_model_registry()[model_name]
    config = config_cls(
        dataset="cortazar", data_root=args.data_root, device=args.device, batch_size=args.batch,
        learning_rate=args.lr, training_tier="L", seed=args.seed, **overrides,
    )
    torch.manual_seed(args.seed)
    train_dl, test_dl = loader_fn(config, "train"), loader_fn(config, "test")
    trainer = trainer_cls()
    trainer.tokenizer = train_dl.dataset.tokenizer
    config = config.model_copy(update={"vocab_size": train_dl.dataset.vocab_size})
    model = trainer.model = trainer._build(config)
    optimizer = trainer._optimizer(model, config)
    logger = Logger(output_dir=str(args.out), run_name=name)
    logger.log_config(config.model_dump())
    params = sum(p.numel() for p in model.parameters())
    log.info("ARM %s: %s, %d parameters, vocab %d", name, model_name, params, config.vocab_size)

    held_out = list(itertools.islice(test_dl, args.eval_batches))
    batches = iter(())
    start = time.time()
    for epoch in range(args.epochs):
        model.train()
        totals: dict[str, float] = {}
        for _ in range(args.steps):
            try:
                x, y = next(batches)
            except StopIteration:
                batches = iter(train_dl)
                x, y = next(batches)
            x, y = x.to(args.device), y.to(args.device)
            loss, parts = trainer._loss(model, x, y, config.vocab_size)
            optimizer.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
            for key, value in {"loss": loss.item(), **parts}.items():
                totals[key] = totals.get(key, 0.0) + value
        metrics = trainer.evaluate(config, held_out_loader(held_out, test_dl.dataset), logger)
        logger.log_metrics(epoch, {**{k: v / args.steps for k, v in totals.items()}, **metrics})
        print("EPOCH", name, json.dumps({"epoch": epoch, "train_loss": round(totals["loss"] / args.steps, 4),
                                         **{k: round(v, 4) for k, v in metrics.items()}}), flush=True)
    seconds = time.time() - start
    torch.save(model.state_dict(), logger.artifact_path("model.pt"))
    trainer.tokenizer.save(str(logger.artifact_path("tokenizer.json")))
    samples = {p: trainer.infer(config, {"prompt": p, "max_new_tokens": 300, "temperature": 0.8})["generated"] for p in PROMPTS}
    result = {"run": name, "model": model_name, "params": params, "secs": round(seconds), **{k: round(v, 4) for k, v in metrics.items()}, "samples": samples}
    with open(Path(args.out) / "results.jsonl", "a") as f:
        f.write("RESULT " + json.dumps(result, ensure_ascii=False) + "\n")
    print("RESULT", json.dumps({k: v for k, v in result.items() if k != "samples"}), flush=True)
    return result


class held_out_loader(list):
    """A fixed list of held-out batches that still exposes the dataset (vocab, chars_per_token) to evaluate()."""

    def __init__(self, batches: list, dataset):
        super().__init__(batches)
        self.dataset = dataset


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--arms", default=",".join(ARMS), help=f"comma-separated, from: {', '.join(ARMS)}")
    p.add_argument("--epochs", type=int, default=10)
    p.add_argument("--steps", type=int, default=1000, help="batches per epoch")
    p.add_argument("--batch", type=int, default=128)
    p.add_argument("--lr", type=float, default=1e-3)
    p.add_argument("--eval-batches", type=int, default=200)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    p.add_argument("--data_root", default="data")
    args = p.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    for name in args.arms.split(","):
        run_arm(name.strip(), args)


if __name__ == "__main__":
    main()
