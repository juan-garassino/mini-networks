"""The pure parts of scripts/train_loop.py: what the dashboard shows and where runs land."""
from __future__ import annotations

import importlib.util
import math
import sys
from pathlib import Path

import pytest

_path = Path(__file__).resolve().parent.parent / "scripts" / "train_loop.py"
_spec = importlib.util.spec_from_file_location("train_loop", _path)
loop = importlib.util.module_from_spec(_spec)
sys.modules["train_loop"] = loop
_spec.loader.exec_module(loop)


def test_sparkline_scales_to_its_own_range_and_ignores_nan():
    assert loop.sparkline([1.0, 2.0, 3.0]) == "▁▅█"
    assert loop.sparkline([math.nan, 1.0, math.inf, 2.0]) == "▁█"
    assert loop.sparkline([]) == ""
    assert len(loop.sparkline(range(100), width=10)) == 10


@pytest.mark.parametrize(
    "value,bar,higher,expected",
    [(2.1, 2.0, False, False), (1.9, 2.0, False, True), (0.6, 0.5, True, True), (0.4, 0.5, True, False), (None, 2.0, False, None), (1.0, None, False, None)],
)
def test_bar_verdict(value, bar, higher, expected):
    assert loop.bar_verdict(value, bar, higher) is expected


def test_tracked_loader_caps_counts_and_passes_attributes_through():
    class _StubLoader:
        dataset = "corpus"

        def __len__(self):
            return 5

        def __iter__(self):
            return iter(range(5))

    seen = []
    tracked = loop.TrackedLoader(_StubLoader(), limit=3, on_batch=lambda: seen.append(1))
    assert len(tracked) == 3
    assert list(tracked) == [0, 1, 2]
    assert len(seen) == 3
    assert tracked.dataset == "corpus"
    assert len(loop.TrackedLoader(_StubLoader(), limit=None)) == 5


def test_latest_weights_uses_the_newest_real_session_and_skips_nano(tmp_path):
    for session in ("20260101-000000", "20260102-000000", "20260103-000000-nano"):
        weights = tmp_path / "training" / session / "gan" / "artifacts" / "model.pt"
        weights.parent.mkdir(parents=True)
        weights.write_bytes(b"x")
    (tmp_path / "training" / "latest").symlink_to("20260103-000000-nano")
    assert loop.latest_weights(str(tmp_path), "gan").parts[-4] == "20260102-000000"
    assert loop.latest_weights(str(tmp_path), "vae") is None


def test_every_trainer_gets_one_headline_number():
    assert loop.choose_primary({"accuracy": 0.9, "loss": 1.0}) == "loss"
    assert loop.choose_primary({"d_loss": 1.0, "g_loss": 2.0}) == "g_loss"
    assert loop.choose_primary({"episode_reward": 3.0}) == "episode_reward"
    assert loop.choose_primary({"train_accuracy": 0.5}) == "train_accuracy"
    assert loop.choose_primary({}) is None
    assert loop.numeric_metrics({"loss": 1, "epoch": 3, "note": "x", "ok": True}) == {"loss": 1.0}


def test_direction_of_good_change():
    assert loop.lower_is_better("ppo_loss")
    assert not loop.lower_is_better("episode_reward")
    assert not loop.lower_is_better("val_accuracy")


def test_estimate_uses_batches_unless_the_loader_is_not_the_real_loop():
    assert loop.estimate_seconds(10.0, 1000, 10, 5.0, 2) == (1000.0, False)
    assert loop.estimate_seconds(10.0, 1, 400, 4.0, 2) == (800.0, True)
    assert loop.estimate_seconds(None, 1000, 10, 4.0, 2) == (20.0, True)
    assert loop.estimate_seconds(None, 1000, 10, None, 2) == (None, True)


def test_clock_reads_days_for_long_trains():
    assert loop.clock(59) == "59s"
    assert loop.clock(3700) == "1h 01m"
    assert loop.clock(90000) == "1d 01h"
    assert loop.clock(None) == "--"


def test_thumbnail_is_small_and_keeps_the_top_of_tall_grids(tmp_path):
    from PIL import Image

    path = tmp_path / "grid.png"
    Image.new("L", (240, 480), 128).save(path)
    lines = loop.thumbnail(path, max_cols=96, max_rows=5).plain.split("\n")
    assert len(lines) == 5
    assert all(len(line) == 96 for line in lines)  # halved, and within max_cols
    assert all(len(line) == 48 for line in loop.thumbnail(path, max_cols=48, max_rows=5).plain.split("\n"))
    tiny = tmp_path / "maze.png"
    Image.new("RGB", (40, 20), (10, 200, 10)).save(tiny)
    assert len(loop.thumbnail(tiny).plain.split("\n")[0]) == 40  # tiny images keep their size


def test_nano_preset_is_small_and_on_the_m_tier():
    args = loop.parse_args(["--nano"])
    assert (args.rounds, args.steps, args.tier) == (2, 20, "M")
    assert loop.parse_args(["--steps", "0"]).steps is None


def test_own_loop_models_scale_from_what_they_actually_ran():
    assert loop.estimate_seconds(None, 0, 100_000, 180.0, 20_000) == (900.0, True)
    assert loop.estimate_seconds(None, 4, 10, 0.0, 2) == (0.0, True)  # too quick to measure


def test_passes_count_the_pretrain_phase_not_the_default_epochs():
    class Plain:
        effective_epochs = 10

    class Pretrained(Plain):
        pretrain_epochs, finetune_epochs = 3, 2

    assert loop.passes_over_loader(Plain()) == 10
    assert loop.passes_over_loader(Pretrained()) == 5


def test_step_cap_also_reaches_trainers_that_build_their_own_loader():
    from torch.utils.data import DataLoader

    full = list(range(1000))
    capped = loop.TrackedLoader(DataLoader(full, batch_size=10), limit=5)
    assert len(capped) == 5 and len(capped.dataset) == 50
    assert set(capped.dataset[i] for i in range(50)) <= set(full)
    assert loop.TrackedLoader(DataLoader(full, batch_size=10)).dataset is full
    assert loop.TrackedLoader(DataLoader(full, batch_size=10), limit=500).dataset is full


def test_progress_survives_a_crash_and_names_who_caused_it(tmp_path):
    p = loop.Progress(tmp_path)
    t = loop.Track(name="vae", status="done", finished_training=True, run_dir=str(tmp_path / "vae"))
    p.trained(t)
    p.begin("clip", "training")
    again = loop.Progress(tmp_path)  # what the supervisor sees after the worker died
    assert again.note_crash() == "clip"
    final = loop.Progress(tmp_path)
    assert final.crashed == {"clip": "training"}
    assert final.tracks["vae"]["finished_training"] is True
    assert final.current is None
    assert loop.Progress(tmp_path).note_crash() is None  # nothing was running: no one to blame


def test_picked_models_exist_and_are_28():
    from mini_networks.core.registry import MODEL_NAMES

    assert len(loop.PICKED) == 28 == len(set(loop.PICKED))
    assert set(loop.PICKED) <= set(MODEL_NAMES)


def test_own_evidence_reads_the_new_models_extra_numbers():
    assert "1.000 → 0.500" in loop.own_evidence({"eval_loss": 0.5, "eval_loss_loop_1": 1.0, "eval_loss_loop_2": 0.5})
    assert "40%" in loop.own_evidence({"eval_loss": 1.0, "gate_open": 0.4})
    assert loop.own_evidence({"eval_loss": 1.0}) == ""


def _archive_args(**over):
    import argparse

    return argparse.Namespace(**{**dict(nano=False, calibrate=False, no_archive=False, session="s"), **over})


def test_looks_and_timings_stay_out_of_the_archive(monkeypatch):
    for over in ({"nano": True}, {"calibrate": True}, {"no_archive": True}):
        monkeypatch.setenv(loop.TRACKING_URI_ENV, "http://somewhere")
        loop.open_archive(_archive_args(**over))
        assert loop.TRACKING_URI_ENV not in loop.os.environ


def test_real_sessions_use_the_service_when_it_is_up_and_a_tracker_you_set(monkeypatch):
    monkeypatch.delenv(loop.TRACKING_URI_ENV, raising=False)
    monkeypatch.setattr(loop, "tracker_is_up", lambda: True)
    loop.open_archive(_archive_args())
    assert loop.os.environ[loop.TRACKING_URI_ENV] == loop.LOCAL_TRACKER
    monkeypatch.setenv(loop.TRACKING_URI_ENV, "http://my-tracker")
    loop.open_archive(_archive_args())
    assert loop.os.environ[loop.TRACKING_URI_ENV] == "http://my-tracker"


def test_no_service_means_files_only_not_an_error(monkeypatch):
    monkeypatch.delenv(loop.TRACKING_URI_ENV, raising=False)
    monkeypatch.setattr(loop, "tracker_is_up", lambda: False)
    loop.open_archive(_archive_args())
    assert loop.TRACKING_URI_ENV not in loop.os.environ
