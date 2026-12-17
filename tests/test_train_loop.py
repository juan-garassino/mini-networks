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


def _sheet(tmp_path, rows, cols, size=28):
    import torch
    from torchvision.utils import make_grid, save_image

    path = tmp_path / f"sheet{rows}x{cols}.png"
    save_image(make_grid(torch.rand(rows * cols, 1, size, size), nrow=cols), path)
    return path


def test_a_grid_sheet_splits_into_its_tiles(tmp_path):
    tiles = loop.tiles_of(_sheet(tmp_path, 4, 4))
    assert len(tiles) == 16 and all(t.size == (28, 28) for t in tiles)
    assert len(loop.tiles_of(_sheet(tmp_path, 1, 3, size=56))) == 3
    assert [t.size for t in loop.tiles_of(_sheet(tmp_path, 2, 4, size=32))][:1] == [(32, 32)]


def test_a_plain_image_is_one_tile(tmp_path):
    from PIL import Image

    path = tmp_path / "maze.png"
    Image.effect_noise((256, 256), 80).save(path)
    assert len(loop.tiles_of(path)) == 1


def test_every_picture_is_the_same_rectangle(tmp_path):
    from PIL import Image

    width = loop.CARD_TILES * loop.TILE_PX + loop.CARD_TILES - 1
    for n in (1, 2, 4, 16):
        lines = loop.filmstrip([Image.new("RGB", (28, 28), (200, 200, 200))] * n).plain.split("\n")
        assert len(lines) == loop.TILE_PX // 2
        assert all(len(line) == width for line in lines)
    assert width + 4 == loop.CARD_WIDTH


def test_several_sheets_interleave_on_a_card(monkeypatch):
    from pathlib import Path

    monkeypatch.setattr(loop, "tiles_of", lambda path: [f"{Path(path).stem}{i}" for i in range(2)])
    tiles = loop.choose_tiles("segmentation", [Path("inputs.png"), Path("masks.png")])
    assert tiles == ["inputs0", "masks0", "inputs1", "masks1"]
    assert loop.choose_tiles("vae", [Path("recon_pairs.png"), Path("samples.png")]) == ["recon_pairs0", "recon_pairs1"]
    assert loop.choose_tiles("gan", [Path("samples.png")]) == ["samples0", "samples1"]


def test_notes_lose_float_noise_and_put_numbers_before_captions():
    notes = loop.card_notes(["neighbors.png: rows of digits", "reward: 0.041666666666666664", "saved to x", "", "grid.png"])
    assert notes == ["reward: 0.04167", "neighbors.png: rows of digits"]
    assert loop.tidy_line("click at [30.999998092651367, 14.0]") == "click at [31, 14.0]"


def test_nano_preset_is_small_and_on_the_m_tier():
    args = loop.parse_args(["--nano"])
    assert (args.rounds, args.steps, args.tier) == (5, 20, "M")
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


def test_picked_models_exist_and_pictures_are_among_them():
    from mini_networks.core.registry import MODEL_NAMES

    assert len(loop.PICKED) == 35 == len(set(loop.PICKED))
    assert set(loop.PICKED) <= set(MODEL_NAMES)
    assert set(loop.PICTURE_MODELS) <= set(loop.PICKED)
    assert set(loop.ROUND_TILE) <= set(loop.PICTURE_MODELS)


def test_own_evidence_reads_the_new_models_extra_numbers():
    assert "1.00 → 0.50" in loop.own_evidence({"eval_loss": 0.5, "eval_loss_loop_1": 1.0, "eval_loss_loop_2": 0.5})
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


def test_evenly_keeps_the_ends():
    assert loop.evenly(list(range(18)), 4) == [0, 6, 11, 17]
    assert loop.evenly([1, 2, 3], 4) == [1, 2, 3]
    assert loop.evenly([1, 2, 3], 1) == [3]


def test_a_wider_strip_stays_one_rectangle():
    from PIL import Image

    lines = loop.filmstrip([Image.new("RGB", (28, 28))] * 10, count=10).plain.split("\n")
    assert all(len(line) == 10 * loop.TILE_PX + 9 for line in lines)


def _rotation():
    import importlib.util
    from pathlib import Path

    scripts = Path(__file__).resolve().parent.parent / "scripts"
    sys.path.insert(0, str(scripts))
    spec = importlib.util.spec_from_file_location("rotation_demo", scripts / "rotation_demo.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_combinations_are_reproducible_and_tri_mnist_crosses_families():
    rot = _rotation()
    first = rot.choose_combos("tri_mnist", 30, seed=1)
    assert first == rot.choose_combos("tri_mnist", 30, seed=1)
    assert first != rot.choose_combos("tri_mnist", 30, seed=2)
    assert len(first) == len({tuple(c) for c in first}) == 30
    picks = len(rot.FIRST_PICKS["tri_mnist"])
    assert all(a // 10 != b // 10 for a, b, _ in first[picks:])
    assert all(a != b for a, b, _ in first)
    for dataset, names in rot.CLASS_NAMES.items():
        assert all(a < len(names) and b < len(names) for a, b, _ in rot.choose_combos(dataset, 20, seed=3))


def test_saved_weights_are_found_newest_first_and_mnist_accepts_the_older_runs(tmp_path):
    rot = _rotation()

    def run(folder):
        (tmp_path / folder / "artifacts").mkdir(parents=True)
        (tmp_path / folder / "artifacts" / "unet.pt").write_bytes(b"x")
        return tmp_path / folder

    assert rot.find_weights(tmp_path, "kmnist") is None
    old = run("clip_guided_diffusion/20261106-213722")
    assert rot.find_weights(tmp_path, "mnist") == old
    assert rot.find_weights(tmp_path, "tri_mnist") is None
    new = run("rotation/20261107-090000-mnist")
    assert rot.find_weights(tmp_path, "mnist") == new
    tri = run("rotation/20261107-100000-tri_mnist")
    assert rot.find_weights(tmp_path, "tri_mnist") == tri
    assert rot.find_weights(tmp_path, "mnist") == new


def test_reading_both_ways_ranks_a_combination_and_the_weaker_face_breaks_ties():
    rot = _rotation()
    assert rot.rank_key({"both_ways": 0.3, "face_a": 0.4, "face_b": 0.4}) > rot.rank_key({"both_ways": 0.0, "face_a": 0.5, "face_b": 0.5})
    assert rot.rank_key({"both_ways": 0.3, "face_a": 0.9, "face_b": 0.2}) < rot.rank_key({"both_ways": 0.3, "face_a": 0.6, "face_b": 0.5})


def test_two_faces_returns_pictures_in_the_first_view():
    import torch

    from mini_networks.compositions.clip_guided_diffusion import (
        CLIPGuidedDiffusion,
        CLIPGuidedDiffusionConfig,
        turn_back,
        turn_view,
    )

    x = torch.rand(2, 1, 4, 4)
    for turn in (1, 2, "mirror"):
        assert torch.equal(turn_back(turn_view(x, turn), turn), x)
    config = CLIPGuidedDiffusionConfig(training_tier="S", device="cpu", n_feat=8, resume=False)
    pipeline = CLIPGuidedDiffusion()
    pipeline.unet, pipeline.scheduler = pipeline._build_unet(config), pipeline._build_scheduler(config)
    final, frames = pipeline.two_faces(6, 9, 2, config, n_samples=2, flip_every=3, return_frames=True)
    assert final.shape == (2, 1, 28, 28) and 0 <= final.min() and final.max() <= 1
    assert frames and frames[0].shape == final.shape


def test_denoising_steps_keep_the_ends_and_crowd_towards_the_end():
    rot = _rotation()
    frames = list(range(49))
    steps = rot.denoising_steps(frames, 10)
    assert steps[0] == 0 and steps[-1] == 48 and len(steps) == 10
    assert steps == sorted(set(steps))
    assert steps[-1] - steps[-2] < steps[1] - steps[0]
    assert rot.denoising_steps([1, 2], 10) == [1, 2]


def test_a_round_strip_leads_with_the_input_only_when_there_is_one():
    from PIL import Image

    tile = Image.new("RGB", (28, 28))
    with_input = loop.Track(name="unet_ae", round_input=tile, round_tiles=[tile] * 3)
    assert "The input" in loop.round_panel(with_input, 150).renderable.plain
    samples = loop.Track(name="diffusion", round_tiles=[tile] * 3)
    assert "same sample" in loop.round_panel(samples, 150).renderable.plain
    many = loop.Track(name="diffusion", round_tiles=[tile] * 100)
    assert all(len(line) == 150 - 4 for line in loop.round_panel(many, 150).renderable.plain.split("\n")[1:])
    assert loop.round_panel(samples, 150).width == 150


def test_the_last_round_never_overwrites_the_final_weights(monkeypatch, tmp_path):
    saves = []
    monkeypatch.setattr(loop, "snapshot", lambda trainer, logger: saves.append(1))

    class Artist:
        def load_checkpoint(self, config, artifacts):
            pass

    class Log:
        run_dir, artifacts_dir = tmp_path, tmp_path

    class Config:
        seed = 1

    monkeypatch.setattr("mini_networks.colab.showcase.save_model_showcase", lambda *a, **k: None)
    t = loop.Track(name="gan")
    loop.capture_round(t, object(), Log(), Config(), None, Artist, still_training=False)
    assert saves == []
    loop.capture_round(t, object(), Log(), Config(), None, Artist)
    assert saves == [1]


def test_mid_run_saves_cover_models_with_a_generator(tmp_path):
    import torch

    class Trainer:
        generator = torch.nn.Linear(1, 1)
        discriminator = torch.nn.Linear(1, 1)

    class Log:
        def artifact_path(self, name):
            return tmp_path / name

    loop.snapshot(Trainer(), Log())
    assert (tmp_path / "generator.pt").exists() and (tmp_path / "discriminator.pt").exists()
    assert not (tmp_path / "model.pt").exists()


def test_nano_defaults_can_be_raised_for_a_longer_look():
    args = loop.parse_args(["--nano"])
    assert (args.rounds, args.steps, args.tier) == (5, 20, "M")
    args = loop.parse_args(["--nano", "--rounds", "3", "--steps", "40"])
    assert (args.rounds, args.steps, args.tier) == (3, 40, "M")


def test_a_fitted_strip_fills_its_width_and_stays_level():
    from PIL import Image

    tile = Image.new("RGB", (28, 28), (200, 200, 200))
    for width in (67, 118, 212):
        for count in (1, 3, 6, 11):
            lines = loop.fit_strip([tile] * count, width).plain.split("\n")
            assert all(len(line) == width for line in lines)
    assert len(loop.fit_strip([tile] * 6, 212).plain.split("\n")) == loop.FIT_MAX_PX // 2
    # the same slots give the same height however many tiles a model has
    full = loop.fit_strip([tile] * 6, 118, slots=6).plain.split("\n")
    few = loop.fit_strip([tile] * 2, 118, slots=6).plain.split("\n")
    assert len(full) == len(few)
    assert loop.slots_across(118) == 7


def test_a_few_tiles_stay_together_in_the_middle():
    from PIL import Image

    tile = Image.new("RGB", (28, 28), (255, 255, 255))
    row = loop.fit_strip([tile] * 2, 200).spans
    assert len(loop.fit_strip([tile] * 2, 200).plain.split("\n")[0]) == 200
    lit = [i for i, span in enumerate(row[:200]) if "rgb(244" in str(span.style) or "rgb(25" in str(span.style)]
    assert lit and lit[0] > 40 and lit[-1] < 160


def _prints():
    import importlib.util

    pytest.importorskip("matplotlib")
    scripts = Path(__file__).resolve().parent.parent / "scripts"
    sys.path.insert(0, str(scripts))
    spec = importlib.util.spec_from_file_location("training_prints", scripts / "training_prints.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up while it loads
    spec.loader.exec_module(module)
    return module


def test_every_picked_model_has_words_for_its_sheet():
    prints = _prints()
    lessons = prints.read_lessons()
    for name in loop.PICKED:
        assert lessons[name]["what"] and lessons[name]["idea"], name
        assert name in prints.WATCH, name
    assert "kimi" not in lessons and "deepseek" not in lessons


def test_chart_titles_say_what_the_data_says():
    prints = _prints()
    falling = prints.Sheet(name="vae", folder=Path("."), curves={"loss": [(i, v) for i, v in enumerate([1.0, 0.4, 0.3, 0.25, 0.2, 0.2])]})
    assert "80%" in prints.headline(falling)[0]
    assert prints.half_way_round([1.0, 0.4, 0.3, 0.25, 0.2]) == 2
    assert prints.half_way_round([1.0, 2.0, 3.0]) is None
    grok = prints.Sheet(name="grokking", folder=Path("."), curves={"train_accuracy": [(10, 0.5), (20, 0.95)], "val_accuracy": [(10, 0.01), (900, 0.8)]})
    assert prints.headline(grok)[0] == "It memorised by step 20 and understood by step 900"
    words = prints.Sheet(name="transformer", folder=Path("."), curves={"loss": [(0, 3.0), (1, 2.0)]})
    assert "guessing among 20 characters to 7.4" in prints.headline(words)[0]
    steps = prints.Sheet(name="gnn", folder=Path("."), curves={"loss": [(i * 20, 1.0 - i * 0.04) for i in range(21)]})
    assert prints.headline(steps)[0] == "Loss fell 80% over 401 training steps"
    aligned = prints.Sheet(name="rlhf", folder=Path("."), curves={"pretrain_loss": [(0, 3.0), (1, 2.0)], "ppo_loss": [(2, 0.4), (3, 0.5)]})
    assert prints.primary_key(aligned) == "pretrain_loss" and "characters" in prints.headline(aligned)[0]
    late = prints.Sheet(name="lora", folder=Path("."), curves={"finetune_loss": [(3, 0.8), (4, 0.4)]})
    assert prints.headline(late)[0] == "Loss fell 50% over 2 rounds"


def test_bar_progress_respects_each_metrics_direction():
    prints = _prints()
    lower = prints.Sheet(name="x", folder=Path("."), quality=0.04, bar=0.08, higher_is_better=False)
    higher = prints.Sheet(name="x", folder=Path("."), quality=0.45, bar=0.9, higher_is_better=True)
    assert prints.bar_progress(lower) == 2.0 and prints.bar_progress(higher) == 0.5
    assert prints.bar_progress(prints.Sheet(name="x", folder=Path("."), quality=1.0)) is None


def test_notes_read_like_words_and_numbers_stay_usable():
    prints = _prints()
    assert prints.human_note("generated: To be") == "To be"
    assert prints.human_note("neighbors.png: 6 rows of digits") == "6 rows of digits"
    assert "56%" in prints.human_note("knn1_accuracy: 0.5586 over 512 samples (chance ~0.1)")
    assert [prints.short(v) for v in (0.05823, 1.2411, 12.4246, 1280.0)] == ["0.0582", "1.24", "12.4", "1,280"]


def test_a_session_becomes_a_book(tmp_path):
    import json

    from PIL import Image

    prints = _prints()
    session = tmp_path / "20261107-090000"
    for name, key in (("vae", "loss"), ("rl_maze", "episode_reward")):
        folder = session / name
        (folder / "inference").mkdir(parents=True)
        (folder / "metrics.jsonl").write_text("".join(json.dumps({"step": i, "key": key, "value": 1.0 / (i + 1)}) + "\n" for i in range(5)))
        Image.new("RGB", (30, 30), (120, 120, 120)).save(folder / "inference" / "samples.png")
    events = [{"model": "vae", "device": "mps", "round": 1, "metrics": {"loss": 1.0}, "steps": 5, "seconds": 1.0}, {"model": "vae", "inference": True, "metric": "eval_loss", "value": 0.1, "bar": 0.2, "cleared": True}, {"model": "rl_maze", "device": "cpu", "round": 1, "metrics": {}, "steps": 5, "seconds": 1.0}]
    (session / "rounds.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    out = prints.draw_session(session)
    assert sorted(p.name for p in out.iterdir()) == ["00-session.png", "book.pdf", "rl_maze.png", "vae.png"]
    assert all(p.stat().st_size > 1000 for p in out.iterdir())


def test_on_cortazar_the_writing_models_read_the_books_and_answer_to_the_transformer(tmp_path):
    import argparse
    import json

    args = argparse.Namespace(rounds=None, batch_size=None, lr=None, nano=False, corpus="cortazar", tier="L", root=str(tmp_path), seed=42)
    config = loop.make_config(loop.Track(name="engram", device="cpu"), args, tmp_path)
    assert config.dataset == "cortazar"
    assert loop.make_config(loop.Track(name="gan", device="cpu"), args, tmp_path).dataset != "cortazar"
    shakespeare = argparse.Namespace(**{**vars(args), "corpus": "shakespeare"})
    assert loop.make_config(loop.Track(name="engram", device="cpu"), shakespeare, tmp_path).dataset != "cortazar"

    assert loop.corpus_yardstick(tmp_path) is None
    (tmp_path / "rounds.jsonl").write_text("\n".join(json.dumps(e) for e in [
        {"model": "transformer", "round": 1, "loss": 2.0},
        {"model": "transformer", "inference": True, "metric": "eval_loss", "value": 1.36},
    ]) + "\n")
    assert loop.corpus_yardstick(tmp_path) == 1.36


def test_prints_name_the_transformer_as_the_bar_on_cortazar():
    prints = _prints()
    beaten = prints.Sheet(name="engram", folder=Path("."), quality=1.33, bar=1.36, bar_from="transformer", cleared=True, higher_is_better=False)
    assert prints.verdict_words(beaten)[1] == "Beats the plain transformer: 1.36"
    behind = prints.Sheet(name="mamba", folder=Path("."), quality=1.5, bar=1.36, bar_from="transformer", cleared=False, higher_is_better=False)
    assert prints.verdict_words(behind)[0] == "×"
    yardstick = prints.Sheet(name="transformer", folder=Path("."), quality=1.36, yardstick=True)
    assert "yardstick" in prints.verdict_words(yardstick)[1]


def test_game_boy_cards_show_the_drawn_screens(tmp_path):
    from PIL import Image

    sheet = Image.new("RGB", (656, 576), (0, 0, 0))   # two rows of real | gap | drawn, at 2x
    for row in range(2):
        sheet.paste((255, 255, 255), (336, row * 288, 656, row * 288 + 288))
    path = tmp_path / "real_vs_drawn.png"
    sheet.save(path)
    tiles = loop.choose_tiles("dit", [tmp_path / "extend.png", path])
    assert len(tiles) == 2 and all(t.size == (320, 288) and t.getextrema() == ((255, 255),) * 3 for t in tiles)
