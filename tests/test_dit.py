"""Mini DiT on Game Boy screens: pixel diffusion, patch = tile, worlds grown window by window."""
from __future__ import annotations

import tempfile
from pathlib import Path

import numpy as np
import torch

from mini_networks.core.data import gameboy as gb
from mini_networks.core.logging.logger import Logger
from mini_networks.models.dit.config import DiTConfig
from mini_networks.models.dit.model import (CosineDiffusion, DiT, ddim_sample, masked_eps_loss, to_shades,
                                            to_signal)
from mini_networks.models.dit.trainer import (COLS, ROWS, DiTTrainer, make_dit_dataloader, pair_keys, pixel_mask,
                                              random_known, render_pixels)

H, W = 144, 160


def _config(tmp: str, **kw) -> DiTConfig:
    base = dict(fast_demo=True, data_root=f"{tmp}/data", output_dir=tmp, checkpoint_root=tmp,
                d_model=32, n_heads=2, n_layers=1, resume=False)
    base.update(kw)
    return DiTConfig(**base)


class Recorder(torch.nn.Module):
    """Stands in for DiT: returns `value(x_t, y, known, mask)` and records each call."""

    def __init__(self, value, n_classes: int = 2):
        super().__init__()
        self.value, self.n_classes, self.calls = value, n_classes, []

    def forward(self, x_t, t, y, known, mask):
        self.calls.append({"x_t": x_t.clone(), "y": y.clone(), "mask": mask.clone()})
        return self.value(x_t, y, known, mask)


# ---------------------------------------------------------------------------
# The network and the diffusion
# ---------------------------------------------------------------------------

class TestModel:
    def test_one_patch_is_one_tile(self):
        model = DiT(n_classes=2, d_model=32, n_heads=2, n_layers=1)
        assert model.patch_embed.kernel_size == (8, 8) and model.patch_embed.stride == (8, 8)
        assert model.pos.shape == (1, ROWS * COLS, 32)

    def test_adaln_zero_starts_every_block_as_the_identity(self):
        torch.manual_seed(0)
        model = DiT(n_classes=2, d_model=32, n_heads=2, n_layers=2)
        x = torch.randn(2, 1, H, W)
        out = model(x, torch.tensor([10.0, 500.0]), torch.tensor([0, 2]), torch.zeros_like(x), torch.zeros_like(x))
        assert out.shape == (2, 1, H, W) and (out == 0).all()

    def test_the_head_paints_each_tiles_pixels_in_place(self):
        torch.manual_seed(0)
        model = DiT(n_classes=2, d_model=32, n_heads=2, n_layers=0)
        torch.nn.init.normal_(model.head.weight)
        torch.nn.init.zeros_(model.final_ada[-1].weight)
        x = torch.zeros(1, 1, H, W)
        changed = x.clone()
        changed[0, 0, 16:24, 40:48] = 1.0                       # tile (row 2, column 5) only
        args = (torch.tensor([100.0]), torch.tensor([0]), torch.zeros_like(x), torch.zeros_like(x))
        diff = (model(changed, *args) - model(x, *args)).abs()[0, 0] > 0
        assert diff[16:24, 40:48].all() and diff.sum() == 64    # no blocks: tiles cannot talk yet

    def test_shades_round_trip(self):
        shades = torch.arange(4, dtype=torch.uint8)
        assert torch.equal(to_shades(to_signal(shades)), shades)
        assert torch.allclose(to_signal(shades), torch.tensor([1.0, 1 / 3, -1 / 3, -1.0]), atol=1e-7, rtol=0)

    def test_the_cosine_chain_ends_in_pure_noise_at_any_length(self):
        for steps in (25, 200, 1000):
            plain = CosineDiffusion(steps).abar
            assert (plain[1:] < plain[:-1]).all() and plain[-1] < 1e-3 and plain[0] > 0.99
            shifted = CosineDiffusion(steps, shift=4.0).abar          # its first level: the ratio test below
            assert (shifted[1:] < shifted[:-1]).all() and shifted[-1] < 1e-3

    def test_the_shift_divides_every_signal_to_noise_ratio(self):
        plain, shifted = CosineDiffusion(1000).abar.double(), CosineDiffusion(1000, shift=4.0).abar.double()
        ratio = (shifted / (1 - shifted)) / (plain / (1 - plain))
        assert torch.allclose(ratio[:-1], torch.full_like(ratio[:-1], 1 / 16), rtol=1e-3)

    def test_the_trainer_uses_the_configured_shift(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = _config(tmp, noise_shift=2.5)
            got = DiTTrainer._diffusion(config).abar
            assert torch.equal(got, CosineDiffusion(config.effective_timesteps, shift=2.5).abar)

    def test_the_loss_only_counts_pixels_to_draw(self):
        x0 = torch.zeros(2, 1, H, W)
        mask = torch.zeros_like(x0)
        mask[:, :, :, :80] = 1.0                                # left half known
        eps = torch.randn_like(x0)
        stub = Recorder(lambda x_t, y, known, m: eps + torch.where(m > 0, 5.0, 0.5))
        loss = masked_eps_loss(stub, CosineDiffusion(25), x0, torch.tensor([0, 1]), mask,
                               t=torch.tensor([3, 20]), eps=eps)
        assert abs(loss.item() - 0.25) < 1e-6

    def test_drawing_keeps_known_pixels_and_shows_them_noised_like_in_training(self):
        torch.manual_seed(0)
        known = torch.full((1, 1, H, W), -1.0)
        mask = torch.zeros_like(known)
        mask[:, :, :72] = 1.0                                   # top half known (black)
        stub = Recorder(lambda x_t, y, k, m: torch.zeros_like(x_t))
        out = ddim_sample(stub, CosineDiffusion(25), torch.tensor([0]), known, mask, steps=10)
        assert (out[:, :, :72] == -1.0).all()
        last = stub.calls[-1]["x_t"][:, :, :72]                 # nearly clean at the last level
        first = stub.calls[0]["x_t"][:, :, :72]                 # nearly pure noise at the first
        assert last.mean() < -0.9 and abs(first.mean()) < 0.1

    def test_guidance_asks_again_without_the_tileset(self):
        stub = Recorder(lambda x_t, y, k, m: torch.zeros_like(x_t), n_classes=5)
        zeros = torch.zeros(2, 1, H, W)
        ddim_sample(stub, CosineDiffusion(25), torch.tensor([1, 3]), zeros, zeros, steps=4, guidance=1.0)
        assert len(stub.calls) == 4
        stub.calls.clear()
        ddim_sample(stub, CosineDiffusion(25), torch.tensor([1, 3]), zeros, zeros, steps=4, guidance=2.0)
        assert len(stub.calls) == 8
        assert stub.calls[0]["y"].tolist() == [1, 3] and stub.calls[1]["y"].tolist() == [5, 5]


# ---------------------------------------------------------------------------
# Training masks and pixels
# ---------------------------------------------------------------------------

class TestMasks:
    def test_the_mixture_covers_scratch_strips_corners_and_holes(self):
        masks = random_known(3000, rng=np.random.default_rng(0)).numpy()
        flat = masks.reshape(len(masks), -1)
        assert 0.22 < (~flat.any(1)).mean() < 0.28
        assert not flat.all(1).any()

        def top_left_l(m):
            rows = int(m[:, -1].sum())
            cols = int(m[-1].sum())
            expect = np.zeros_like(m)
            expect[:rows] = True
            expect[:, :cols] = True
            return rows > 0 and cols > 0 and (m == expect).all() and not m.all()

        def left_strip(m):
            cols = int(m[0].sum())
            return 0 < cols < COLS and (m[:, :cols]).all() and not m[:, cols:].any()

        assert sum(top_left_l(m) for m in masks) > 100
        assert sum(left_strip(m) for m in masks) > 100

    def test_pixels_come_from_the_tile_pictures(self):
        world = gb.synthetic_world()
        screen = gb.map_screens(world.maps[0])[:1]
        pixels = render_pixels(torch.from_numpy(screen.astype(np.int64)), torch.from_numpy(world.tiles))
        assert pixels.shape == (1, H, W)
        assert np.array_equal(np.asarray(gb.SHADES, np.uint8)[pixels[0].numpy()], gb.render(screen[0], world.tiles))
        tile_mask = torch.zeros(1, ROWS, COLS, dtype=torch.bool)
        tile_mask[0, 2, 3] = True
        px = pixel_mask(tile_mask)[0]
        assert px[16:24, 24:32].all() and px.sum() == 64


# ---------------------------------------------------------------------------
# Worlds
# ---------------------------------------------------------------------------

class WindowRecorder(DiTTrainer):
    """Draws each window as its own number in the unknown tiles; records what it was given."""

    def __init__(self):
        super().__init__()
        self.windows = []

    def _draw(self, config, tileset, known=None, keep=None):
        self.windows.append(keep[0].clone())
        out = known.clone()
        out[~pixel_mask(keep)] = len(self.windows) % 4
        return out


class TestWorld:
    def test_windows_go_half_a_screen_at_a_time_knowing_what_is_there(self):
        trainer = WindowRecorder()
        world = trainer.grow_world(None, 0, rows=ROWS + 9, cols=COLS + 10, n=1)
        assert world.shape == (1, (ROWS + 9) * 8, (COLS + 10) * 8)
        first, right, below, corner = trainer.windows
        assert not first.any()
        assert right[:, :10].all() and not right[:, 10:].any()
        assert below[:9].all() and not below[9:].any()
        assert corner[:9].all() and corner[:, :10].all() and not corner[9:, 10:].any()
        assert (world[0, :ROWS * 8, :COLS * 8] == 1).all()                  # the first window stays
        assert (world[0, :ROWS * 8, COLS * 8:] == 2).all()                  # the second only drew new tiles
        assert (world[0, 9 * 8: (9 + ROWS) * 8, :10 * 8][ROWS * 8 - 9 * 8:] == 3).all()

    def test_sizes_round_up_to_whole_half_screens_and_a_start_screen_stays(self):
        trainer = WindowRecorder()
        start = torch.full((H, W), 3, dtype=torch.uint8)
        world = trainer.grow_world(None, 0, rows=ROWS + 1, cols=COLS + 1, n=2, start=start)
        assert world.shape == (2, (ROWS + 9) * 8, (COLS + 10) * 8)
        assert (world[:, :H, :W] == 3).all()
        assert trainer.windows[0][:, :10].all()                             # the start is known to the next window
        assert len(trainer.windows) == 3                                    # the start window is not redrawn


# ---------------------------------------------------------------------------
# Scores and the trainer, on the synthetic world
# ---------------------------------------------------------------------------

def _trained(tmp: str, **kw) -> tuple[DiTTrainer, DiTConfig, Logger]:
    config = _config(tmp, **kw)
    trainer, logger = DiTTrainer(), Logger(run_name="dit", output_dir=tmp)
    trainer.train(config, make_dit_dataloader(config, "train"), logger)
    return trainer, config, logger


class TestScores:
    def test_snapping_finds_each_tiles_picture_within_its_tileset(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = _config(tmp)
            ds = make_dit_dataloader(config, "train").dataset
            trainer = DiTTrainer()
            trainer._take_world(ds)
            room = int(np.flatnonzero(ds.tileset == 1)[0])
            ids = ds.screens[[0, room]].astype(np.int64)
            ts = torch.from_numpy(ds.tileset[[0, room]].astype(np.int64))
            pixels = render_pixels(torch.from_numpy(ids), torch.from_numpy(trainer.tiles))
            snapped, exact = trainer.snap(pixels, ts)
            assert exact.all() and (trainer.tiles[snapped] == trainer.tiles[ids]).all()
            nudged = pixels.clone()
            nudged[0, 0, 0] = (int(nudged[0, 0, 0]) + 1) % 4
            snapped, exact = trainer.snap(nudged, ts)
            assert not exact[0, 0, 0] and exact.sum() == exact.size - 1
            only_field = torch.zeros_like(ts)                               # the room screen snapped as field
            snapped, _ = trainer.snap(pixels, only_field)
            assert trainer.allowed[0][snapped].all()

    def test_training_screens_connect_and_unseen_neighbours_do_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = _config(tmp)
            ds = make_dit_dataloader(config, "train").dataset
            trainer = DiTTrainer()
            trainer._take_world(ds)
            assert trainer.pairs_seen(config, ds.screens, ds.tileset) == 1.0
            seen, P = set(trainer._seen_pairs(config).tolist()), len(trainer.tiles)
            field = np.flatnonzero(trainer.allowed[0])
            # columns alternating a, b: every horizontal pair (a, b) / (b, a) never
            # occurs in training, every vertical pair (a, a) / (b, b) does
            choice = next(((a, b) for a in field for b in field
                           if (a * P + b) * 2 not in seen and (b * P + a) * 2 not in seen
                           and (a * P + a) * 2 + 1 in seen and (b * P + b) * 2 + 1 in seen), None)
            assert choice is not None
            screen = np.where(np.arange(COLS) % 2 == 0, choice[0], choice[1])[None, None].repeat(ROWS, 1)
            vertical, horizontal = (ROWS - 1) * COLS, ROWS * (COLS - 1)
            assert trainer.pairs_seen(config, screen, np.array([0])) == vertical / (vertical + horizontal)
            # a pair is only "seen" within its own tileset
            in_field, in_room = pair_keys(screen, np.array([0]), P), pair_keys(screen, np.array([1]), P)
            assert not np.isin(in_field[0], in_room[0]).any() and not np.isin(in_field[1], in_room[1]).any()


class TestTrainer:
    def test_train_evaluate_draw_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            trainer, config, logger = _trained(tmp)
            # one S-tier step: the warming-up average takes 90% of the new weights
            raw = torch.load(logger.artifact_path("model.pt"), weights_only=True)
            assert (raw["head.weight"] != 0).any()
            assert torch.allclose(trainer.model.head.weight, 0.9 * raw["head.weight"], atol=1e-7)
            metrics = trainer.evaluate(config, make_dit_dataloader(config, "test"), logger)
            assert set(metrics) == {"eval_loss", "tile_pairs_seen", "tile_pairs_seen_real", "seam_pairs_seen",
                                    "exact_tiles", "block_validity", "novelty", "distinct_tiles",
                                    "distinct_tiles_real"}
            assert all(np.isfinite(v) for v in metrics.values())
            first = trainer.infer(config, {"n_samples": 2, "tileset": "room", "seed": 3})
            assert first["screens"].shape == (2, H, W) and first["screens"].max() <= 3
            assert first["images"].shape == (2, 1, H, W) and first["tilesets"] == ["room", "room"]
            again = DiTTrainer()
            again.load_checkpoint(config, logger.artifact_path("model.pt").parent)
            second = again.infer(config, {"n_samples": 2, "tileset": "room", "seed": 3})
            assert torch.equal(first["screens"], second["screens"])

    def test_repair_and_world_through_infer(self):
        with tempfile.TemporaryDirectory() as tmp:
            trainer, config, _ = _trained(tmp)
            screen = torch.randint(0, 4, (H, W), dtype=torch.uint8)
            keep = torch.ones(ROWS, COLS, dtype=torch.bool)
            keep[4:8, 4:10] = False
            out = trainer.infer(config, {"screen": screen, "keep": keep, "tileset": 0})["screens"][0]
            px = pixel_mask(keep[None])[0]
            assert (out[px] == screen[px]).all()
            world = trainer.infer(config, {"world": {"rows": ROWS + 9, "cols": COLS}, "tileset": "field"})
            assert world["worlds"].shape == (1, (ROWS + 9) * 8, W) and world["tileset"] == "field"

    def test_held_out_scoring_keeps_the_best_weights(self):
        with tempfile.TemporaryDirectory() as tmp:
            trainer, config, logger = _trained(tmp, heldout_every=1)
            saved = torch.load(logger.artifact_path("model_ema.pt"), weights_only=True)
            assert all(torch.equal(v, trainer.model.state_dict()[k]) for k, v in saved.items())

    def test_showcase_writes_its_pictures(self):
        with tempfile.TemporaryDirectory() as tmp:
            trainer, config, _ = _trained(tmp)
            lines = trainer.write_showcase(config, make_dit_dataloader(config, "test"), Path(tmp))
            for name in ("real_vs_drawn.png", "inpaint.png", "extend.png", "world_field.png"):
                assert (Path(tmp) / name).stat().st_size > 0
            assert len(lines) >= 5
