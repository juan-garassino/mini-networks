"""Copy this project's run history from the global tracker into the local MLflow archive.

Read-only on the tracker. Copies params, tags and full metric curves, not checkpoints (those
stay on GCS; `main.py pull-champions` fetches the ones that matter). Safe to run again: runs
already copied are skipped. Browse the result with `make mlflow`.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

GLOBAL_TRACKER = "https://garassino-mlflow-mjz4n7eeia-ew.a.run.app"
INTO = "cloud history"  # kept apart from the `mini-networks` experiment local sessions log to

log = logging.getLogger(__name__)


def model_of(run_dir: str, fallback: str) -> str:
    """Cloud runs are named by timestamp; the model is the folder above it: /tmp/runs/<model>/<ts>."""
    parts = Path(run_dir).parts
    return parts[-2] if len(parts) >= 2 else fallback


def chunks(items: list, size: int) -> list[list]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def fetch(source, run) -> tuple:
    return run, [m for key in run.data.metrics for m in source.get_metric_history(run.info.run_id, key)]


def pull(source_uri: str, target_uri: str, artifact_root: str | None, experiment: str = "mini-networks", into: str = INTO, limit: int | None = None) -> tuple[int, int]:
    """Returns (copied, already there)."""
    from mlflow.entities import Param, RunTag
    from mlflow.tracking import MlflowClient

    source, target = MlflowClient(tracking_uri=source_uri), MlflowClient(tracking_uri=target_uri)
    origin = source.get_experiment_by_name(experiment)
    if origin is None:
        raise SystemExit(f"No experiment {experiment!r} on {source_uri}")
    home = target.get_experiment_by_name(into)
    home_id = home.experiment_id if home else target.create_experiment(into, artifact_location=artifact_root)

    runs, token = [], None
    while True:
        page = source.search_runs([origin.experiment_id], max_results=1000, page_token=token)
        runs += list(page)
        token = page.token
        if not token:
            break
    have = {r.data.tags.get("source_run") for r in target.search_runs([home_id], max_results=50000)}
    todo = [r for r in runs if r.info.run_id not in have][:limit]

    copied = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        for run, history in pool.map(lambda r: fetch(source, r), todo):
            tags = {k: v for k, v in run.data.tags.items() if not k.startswith("mlflow.")}
            model = model_of(tags.get("run_dir", ""), run.info.run_name or "unknown")
            made = target.create_run(home_id, start_time=run.info.start_time, run_name=model, tags={**tags, "model": model, "source_run": run.info.run_id})
            run_id = made.info.run_id
            for part in chunks([Param(k, v) for k, v in run.data.params.items()], 100):
                target.log_batch(run_id, params=part)
            for part in chunks(history, 1000):
                target.log_batch(run_id, metrics=part)
            with contextlib.redirect_stdout(io.StringIO()):  # MLflow prints a "View run" link per run
                target.set_terminated(run_id, status=run.info.status, end_time=run.info.end_time)
            copied += 1
            if copied % 50 == 0:
                print(f"  {copied}/{len(todo)}", flush=True)
    return copied, len(runs) - len(todo) if limit is None else len(have)


def main(argv: list[str] | None = None) -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    from mini_networks.core.logging.mlflow_sink import LOCAL_TRACKER, tracker_is_up

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--source", default=os.environ.get("MN_MLFLOW_SOURCE", GLOBAL_TRACKER), help="tracker to copy from")
    p.add_argument("--experiment", default="mini-networks")
    p.add_argument("--target", default=LOCAL_TRACKER, help="archive to copy into")
    p.add_argument("--limit", type=int, default=None, help="copy at most this many runs")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if not tracker_is_up(args.target):
        print(f"The archive isn't running at {args.target}. Start it with: make mlflow", file=sys.stderr)
        return 1
    copied, existing = pull(args.source, args.target, None, args.experiment, limit=args.limit)
    print(f"Copied {copied} run(s), {existing} were already here. Browse with: make mlflow")
    return 0


if __name__ == "__main__":
    sys.exit(main())
