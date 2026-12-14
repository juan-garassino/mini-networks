"""Tile diffusion: the Game Boy dataset builder, the model and the trainer.

No game data: the builder is tested on a tiny made-up repository laid out
like pret/pokered, everything else on the synthetic world."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
import pytest
import torch

from mini_networks.core.data import gameboy as gb
from mini_networks.core.logging.logger import Logger
from mini_networks.models.tile_diffusion.config import TileDiffusionConfig
from mini_networks.models.tile_diffusion.model import TileDiffusionModel
from mini_networks.models.tile_diffusion.trainer import (
    TileDiffusionTrainer,
    make_tile_diffusion_dataloader,
    distinct_tiles,
    nearest_visible_fill,
)

GREYS = np.array([255, 170, 85, 0], dtype=np.uint8)


# ---------------------------------------------------------------------------
# A made-up repository shaped like pret/pokered
# ---------------------------------------------------------------------------

def _png(tiles: list[np.ndarray]) -> bytes:
    from PIL import Image

    sheet = np.zeros((8, 8 * 16), dtype=np.uint8)
    for i, t in enumerate(tiles):
        sheet[:, 8 * i: 8 * i + 8] = GREYS[t]
    buf = io.BytesIO()
    Image.fromarray(sheet[:, : 8 * len(tiles)] if len(tiles) < 16 else sheet, mode="L").save(buf, format="PNG")
    return buf.getvalue()


def _tile(shade: int, mark: int | None = None) -> np.ndarray:
    t = np.full((8, 8), shade, dtype=np.uint8)
    if mark is not None:
        t[mark % 8, :] = 3 - shade
    return t


FIELD_TILES = [_tile(0), _tile(1), _tile(2, 0), _tile(2, 0), _tile(3, 5)]   # tiles 2 and 3 are the same picture
ROOM_TILES = [_tile(0), _tile(1, 3)]                                         # tile 0 is shared with field
FIELD_BLOCKS = [[0] * 16, [1] * 16, [2, 3, 4, 0] * 4, [9] * 16]              # tile 9 is past the image: blank
ROOM_BLOCKS = [[0] * 16, [1, 0] * 8]
MAPS = {  # label: (const, tileset const, width, height, block ids, border)
    "TownA": ("TOWN_A", "FIELD", 3, 2, [0, 1, 2, 1, 0, 2], 1),
    "TownB": ("TOWN_B", "FIELD", 2, 2, [2, 2, 0, 1], 0),
    "TownC": ("TOWN_C", "FIELD", 2, 3, [1, 1, 0, 0, 2, 2], 1),
    "Hut": ("HUT", "ROOM", 2, 2, [0, 1, 1, 0], 1),
}
CONNECTIONS = {  # label: connection lines of its header (TownC: TownB above it one column left, TownA to its right one row up)
    "TownC": ["connection north, TownB, TOWN_B, -1", "connection east, TownA, TOWN_A, -1"],
    "TownB": ["connection south, Hut, HUT, 0"],     # another tileset: skipped, the border stays
}


def make_fake_pokered(root: Path) -> Path:
    files = {
        "constants/map_constants.asm": "".join(f"\tmap_const {c}, {w}, {h} ; $00\n" for c, _, w, h, _, _ in MAPS.values()),
        "constants/tileset_constants.asm": "\tconst_def\n\tconst FIELD ; 0\n\tconst ROOM ; 1\nDEF NUM_TILESETS EQU const_value\n",
        "data/tilesets/tileset_headers.asm": "Tilesets:\n\ttileset Field, -1, -1, -1, -1, TILEANIM_NONE\n"
                                             "\ttileset Room, -1, -1, -1, -1, TILEANIM_NONE\n",
        "gfx/tilesets.asm": 'Field_GFX:: INCBIN "gfx/tilesets/field.2bpp"\nField_Block:: INCBIN "gfx/blocksets/field.bst"\n'
                            'Room_GFX::\nRoomTwo_GFX:: INCBIN "gfx/tilesets/room.2bpp"\n'
                            'Room_Block:: INCBIN "gfx/blocksets/room.bst"\n',
        "maps.asm": "".join(f'{label}_Blocks: INCBIN "maps/{label}.blk"\n' for label in MAPS),
    }
    binaries = {
        "gfx/tilesets/field.png": _png(FIELD_TILES),
        "gfx/tilesets/room.png": _png(ROOM_TILES),
        "gfx/blocksets/field.bst": bytes(sum(FIELD_BLOCKS, [])),
        "gfx/blocksets/room.bst": bytes(sum(ROOM_BLOCKS, [])),
    }
    for label, (const, ts, w, h, blocks, border) in MAPS.items():
        links = "".join(f"\t{line}\n" for line in CONNECTIONS.get(label, []))
        files[f"data/maps/headers/{label}.asm"] = f"\tmap_header {label}, {const}, {ts}\n{links}\tend_map_header\n"
        files[f"data/maps/objects/{label}.asm"] = f"{label}_Object:\n\tdb ${border:x} ; border block\n"
        binaries[f"maps/{label}.blk"] = bytes(blocks)
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    for path, data in binaries.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(data)
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(git + ["add", "."], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "fake"], check=True)
    return root


@pytest.fixture(scope="module")
def fake_world():
    with tempfile.TemporaryDirectory() as tmp:
        root = make_fake_pokered(Path(tmp) / "pokered")
        (root / "maps/TownA.blk").write_bytes(bytes([3] * 6))   # an uncommitted edit: must be ignored
        world, extra = gb.read_pokered(root)
        yield world, extra, root


class TestPokeredReader:
    def test_pictures_are_deduplicated_within_and_across_tilesets(self, fake_world):
        world, _, _ = fake_world
        # field: 5 tiles with one duplicate -> 4; room adds 1 new; the blank drawn
        # for the tile past the image is all white, the same picture as field tile 0
        assert len(world.tiles) == 4 + 1
        field, room = world.blocks
        assert field[2][0] == field[2][1]                     # tiles 2 and 3 became one picture
        assert field[2][1] != field[2][2]                     # tile 4 is a different picture
        assert field[0][0] == room[0][0]                      # the shared white tile
        assert (world.tiles[field[3][0]] == 0).all()          # a tile past the image is drawn blank
        assert field[3][0] == field[0][0]

    def test_allowed_lists_each_tilesets_pictures(self, fake_world):
        world, _, _ = fake_world
        for ts, blocks in enumerate(world.blocks):
            used = {p for b in blocks for p in b}
            assert used <= set(np.flatnonzero(world.allowed[ts]))
        assert not world.allowed[1, world.blocks[0][1][0]]    # field's grey tile is not a room picture

    def test_maps_are_read_at_head_not_from_the_working_tree(self, fake_world):
        world, extra, root = fake_world
        town = next(m for m in world.maps if m.name == "TownA")
        block_ids = np.array(MAPS["TownA"][4]).reshape(2, 3)
        inner = town.grid[gb.MARGIN: gb.MARGIN + 8, gb.MARGIN: gb.MARGIN + 12]
        expected = np.array(world.blocks[0])[block_ids].reshape(2, 3, 4, 4).transpose(0, 2, 1, 3).reshape(8, 12)
        assert (inner == expected).all()
        assert extra["source_commit"] == subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                                                        capture_output=True, text=True).stdout.strip()

    def test_the_margin_is_the_border_block(self, fake_world):
        world, _, _ = fake_world
        town = next(m for m in world.maps if m.name == "TownA")
        border = np.array(world.blocks[0][1]).reshape(4, 4)
        assert town.grid.shape == (8 + 2 * gb.MARGIN, 12 + 2 * gb.MARGIN)
        assert (town.grid[:4, :4] == border).all()
        assert (town.grid[-4:, -4:] == border).all()

    def test_connected_maps_show_in_the_margin(self, fake_world):
        world, extra, _ = fake_world
        town = next(m for m in world.maps if m.name == "TownC")

        def block(r, c):                                  # padded block (r, c) of TownC as pictures
            return town.grid[4 * r: 4 * r + 4, 4 * c: 4 * c + 4]

        def picture(b):
            return np.array(world.blocks[0][b]).reshape(4, 4)

        border = picture(1)
        # TownC is 3x2 blocks at padded rows 3-5, columns 3-4.
        # TownB (2x2: [2, 2], [0, 1]) above it, one column left: padded rows 1-2, columns 2-3
        assert (block(1, 2) == picture(2)).all() and (block(1, 3) == picture(2)).all()
        assert (block(2, 2) == picture(0)).all() and (block(2, 3) == picture(1)).all()
        # TownA (2x3: [0, 1, 2], [1, 0, 2]) to the east, one row up: padded rows 2-3, columns 5-7
        assert (block(2, 5) == picture(0)).all() and (block(2, 6) == picture(1)).all()
        assert (block(3, 5) == picture(1)).all() and (block(3, 7) == picture(2)).all()
        # everything else in the margin is still the border block
        for r, c in [(0, 3), (2, 4), (1, 4), (0, 5), (4, 5), (3, 2), (8, 4)]:
            assert (block(r, c) == border).all(), (r, c)
        assert (block(3, 3) == picture(1)).all() and (block(5, 4) == picture(2)).all()   # the map itself
        assert extra["connections"] == 2 and extra["skipped_connections"] == ["TownB south Hut"]
        town_b = next(m for m in world.maps if m.name == "TownB")
        assert (town_b.grid[4 * 5: 4 * 6, 4 * 4: 4 * 5] == np.array(world.blocks[0][0]).reshape(4, 4)).all()  # border 0

    def test_a_short_block_file_is_padded_with_the_border(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fake_pokered(Path(tmp) / "pokered")
            (root / "maps/TownA.blk").write_bytes(bytes([0, 1, 2, 1, 0]))      # one block short
            git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
            subprocess.run(git + ["commit", "-qam", "short"], check=True)
            world, extra = gb.read_pokered(root)
            town = next(m for m in world.maps if m.name == "TownA")
            last = town.grid[gb.MARGIN + 4: gb.MARGIN + 8, gb.MARGIN + 8: gb.MARGIN + 12]
            assert MAPS["TownA"][5] == 1
            assert (last == np.array(world.blocks[0][1]).reshape(4, 4)).all()   # TownA's border block, 1
            assert extra["short_block_files"] == ["TownA 5/6"]


class TestScreens:
    def test_one_screen_per_player_step_inside_the_map(self, fake_world):
        world, _, _ = fake_world
        for m in world.maps:
            assert len(gb.map_screens(m)) == (m.height * gb.BLOCK // gb.STEP) * (m.width * gb.BLOCK // gb.STEP)

    def test_screens_follow_the_camera(self, fake_world):
        world, _, _ = fake_world
        town = next(m for m in world.maps if m.name == "TownA")
        screens = gb.map_screens(town)
        top = gb.MARGIN - gb.PLAYER_ROW
        assert (screens[0] == town.grid[top: top + 18, top: top + 20]).all()
        assert (screens[1][:, :-gb.STEP] == screens[0][:, gb.STEP:]).all()   # one step right
        per_row = town.width * gb.BLOCK // gb.STEP
        assert (screens[per_row][:-gb.STEP] == screens[0][gb.STEP:]).all()   # one step down

    def test_held_out_maps_never_reach_training(self, fake_world):
        world, _, _ = fake_world
        with tempfile.TemporaryDirectory() as tmp:
            meta = gb.write_world(world, tmp, "fake", test_share=0.34, seed=0)
            split = {m["name"]: m["split"] for m in meta["maps"]}
            train, test = (np.load(Path(tmp) / f"screens_{s}.npz") for s in ("train", "test"))
            names = [m.name for m in world.maps]
            assert {names[i] for i in np.unique(train["map"])} == {n for n, s in split.items() if s == "train"}
            assert {names[i] for i in np.unique(test["map"])} == {n for n, s in split.items() if s == "test"}
            assert split["Hut"] == "train"                        # a tileset with one map is never held out
            assert sum(s == "test" for s in split.values()) == 1  # a third of the 3 field maps
            assert meta["train_screens"] + meta["test_screens"] == sum(len(gb.map_screens(m)) for m in world.maps)


class TestScores:
    def test_distinct_tiles_counts_different_tiles_per_screen(self):
        one = np.zeros((2, 18, 20), dtype=np.int64)
        assert distinct_tiles(one) == 1.0
        mixed = one.copy()
        mixed[0, 0, :3] = [1, 2, 3]
        mixed[1, 5, 5] = 7
        assert distinct_tiles(mixed) == (4 + 2) / 2

    def test_real_screens_are_valid_and_random_tiles_are_not(self):
        world = gb.synthetic_world()
        real = np.concatenate([gb.map_screens(m) for m in world.maps if m.tileset == 0])[:40]
        assert gb.block_validity(real, world.blocks[0]).min() == 1.0
        noise = np.random.default_rng(0).choice(np.flatnonzero(world.allowed[0]), size=(40, 18, 20))
        assert gb.block_validity(noise, world.blocks[0]).mean() < 0.1

    def test_a_copy_has_distance_zero(self):
        world = gb.synthetic_world()
        screens = gb.map_screens(world.maps[0])
        assert (gb.nearest_distance(screens[:5], screens) == 0).all()
        changed = screens[:1].copy()
        changed[0, :, :4] = (changed[0, :, :4] + 1) % len(world.tiles)
        assert gb.nearest_distance(changed, screens[:1])[0] == pytest.approx(4 / 20)

    def test_the_baseline_copies_the_nearest_visible_tile_preferring_the_row(self):
        screens = torch.arange(18 * 20).view(1, 18, 20)
        hidden = torch.zeros(1, 18, 20, dtype=torch.bool)
        hidden[0, 5, 5:8] = True       # 5 and 7 have a visible row neighbour; 6 is two away in the row
        out = nearest_visible_fill(screens, hidden)
        assert out[0, 5, 5] == screens[0, 5, 4]
        assert out[0, 5, 7] == screens[0, 5, 8]
        assert out[0, 5, 6] == screens[0, 4, 6]   # above and below are at distance 1: closer than the row
        assert (out[~hidden] == screens[~hidden]).all()


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------

def _model(n_pictures=13, n_tilesets=2):
    torch.manual_seed(0)
    return TileDiffusionModel(n_pictures, n_tilesets, d_model=32, n_heads=2, n_layers=1, d_ff=64, dropout=0.0)


class TestModel:
    def test_the_tileset_token_is_never_hidden(self):
        model = _model()
        tokens = model.sequence(torch.randint(0, 13, (8, 18, 20)), torch.randint(0, 2, (8,)))
        loss, hidden = model.masked_loss(tokens)
        assert torch.isfinite(loss)
        assert not hidden[:, 0].any()
        assert hidden[:, 1:].any(1).all()

    def test_drawing_uses_only_the_tilesets_pictures(self):
        model = _model()
        allowed = torch.zeros(2, 13, dtype=torch.bool)
        allowed[0, :5] = True
        allowed[1, 5:] = True
        tileset = torch.tensor([0, 1, 0, 1])
        out = model.generate(tileset, allowed, steps=4)
        assert out.shape == (4, 18, 20)
        for b in range(4):
            assert allowed[tileset[b], out[b].flatten()].all()

    def test_known_tiles_never_change(self):
        model = _model()
        allowed = torch.ones(2, 13, dtype=torch.bool)
        known = torch.full((2, 18, 20), -1)
        known[:, :, :10] = torch.randint(0, 13, (2, 18, 10))
        out = model.generate(torch.tensor([0, 1]), allowed, known, steps=5)
        assert (out[:, :, :10] == known[:, :, :10]).all()
        assert (out < 13).all()

    def test_each_round_keeps_a_noisy_choice_not_just_the_surest_tiles(self):
        class Ramp(TileDiffusionModel):
            """Every tile prefers picture 0, more surely the further down the
            screen it is; records what each round could see."""
            def __init__(self):
                super().__init__(n_pictures=13, n_tilesets=2, d_model=16, n_heads=2, n_layers=1, d_ff=32, dropout=0.0)
                self.seen = []

            def forward(self, tokens):
                self.seen.append(tokens.clone())
                logits = torch.zeros(*tokens.shape, self.n_pictures)
                logits[..., 0] = torch.linspace(4, 12, tokens.shape[1])
                return logits

        surest = set(range(360 - 100, 360))
        allowed = torch.ones(2, 13, dtype=torch.bool)
        kept = {}
        for noise in (0.0, 1.0):
            torch.manual_seed(0)
            model = Ramp()
            model.generate(torch.tensor([0]), allowed, steps=4, order_noise=noise)
            after_first = model.seen[1][0, 1:] != model.mask_id
            assert int(after_first.sum()) == 90
            kept[noise] = set(after_first.nonzero().flatten().tolist())
        assert kept[0.0] <= surest
        assert len(kept[1.0] & surest) < 60

    def test_positions_are_two_dimensional(self):
        model = _model()
        assert model.row_embed.num_embeddings == 18 and model.col_embed.num_embeddings == 20


# ---------------------------------------------------------------------------
# Trainer, on the synthetic world
# ---------------------------------------------------------------------------

def _config(tmp: str, **kw) -> TileDiffusionConfig:
    base = dict(fast_demo=True, data_root=f"{tmp}/data", output_dir=tmp, checkpoint_root=tmp,
                d_model=32, n_heads=2, n_layers=1, d_ff=64, resume=False)
    base.update(kw)
    return TileDiffusionConfig(**base)


class TestTrainer:
    def test_train_evaluate_draw_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = _config(tmp)
            trainer, logger = TileDiffusionTrainer(), Logger(run_name="tiles", output_dir=tmp)
            trainer.train(config, make_tile_diffusion_dataloader(config, "train"), logger)
            metrics = trainer.evaluate(config, make_tile_diffusion_dataloader(config, "test"), logger)
            assert set(metrics) == {"eval_loss", "infill_acc", "infill_baseline", "block_validity", "novelty",
                                    "distinct_tiles", "distinct_tiles_real"}
            assert all(np.isfinite(v) for v in metrics.values())
            first = trainer.infer(config, {"n_samples": 2, "tileset": "room", "seed": 3})
            assert first["images"].shape == (2, 1, 144, 160) and first["tilesets"] == ["room", "room"]
            again = TileDiffusionTrainer()
            again.load_checkpoint(config, logger.artifact_path("model.pt").parent)
            second = again.infer(config, {"n_samples": 2, "tileset": "room", "seed": 3})
            assert torch.equal(first["screens"], second["screens"])

    def test_inpainting_keeps_what_it_is_given(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = _config(tmp)
            trainer, logger = TileDiffusionTrainer(), Logger(run_name="tiles", output_dir=tmp)
            dl = make_tile_diffusion_dataloader(config, "train")
            trainer.train(config, dl, logger)
            screen, tileset = dl.dataset[0]
            keep = torch.ones(18, 20, dtype=torch.bool)
            keep[4:10, 4:12] = False
            out = trainer.infer(config, {"screen": screen, "keep": keep, "tileset": tileset})["screens"][0]
            assert (out[keep] == screen[keep]).all()

    def test_scrolling_pins_the_shifted_screen_and_draws_only_new_columns(self, monkeypatch):
        trainer = TileDiffusionTrainer()
        seen = []

        def fake_draw(config, tileset, known=None, temperature=None):
            seen.append(known[0].clone())
            return torch.where(known >= 0, known, 99)

        monkeypatch.setattr(trainer, "_draw", fake_draw)
        screen = torch.arange(360).view(18, 20)
        strip = trainer.scroll(None, screen, 0, 6, 2)
        assert strip.shape == (18, 20 + 2 * 6)
        assert (seen[0][:, :14] == screen[:, 6:]).all() and (seen[0][:, 14:] == -1).all()
        assert (strip[:, :20] == screen).all() and (strip[:, 20:] == 99).all()

    def test_drawing_uses_the_configured_order_noise(self):
        class Recorder:
            def __init__(self):
                self.noise = []

            def generate(self, tileset, allowed, known=None, steps=32, temperature=1.0, order_noise=1.0):
                self.noise.append(order_noise)
                return torch.zeros(len(tileset), 18, 20, dtype=torch.long)

        trainer = TileDiffusionTrainer()
        trainer.model, trainer.allowed = Recorder(), np.ones((2, 13), dtype=bool)
        for noise in (0.0, 0.7):
            with tempfile.TemporaryDirectory() as tmp:
                trainer._draw(_config(tmp, order_noise=noise), torch.tensor([0, 1]))
        assert trainer.model.noise == [0.0, 0.7]

    def test_showcase_writes_three_pictures(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = _config(tmp)
            trainer, logger = TileDiffusionTrainer(), Logger(run_name="tiles", output_dir=tmp)
            trainer.train(config, make_tile_diffusion_dataloader(config, "train"), logger)
            lines = trainer.write_showcase(config, make_tile_diffusion_dataloader(config, "test"), Path(tmp))
            for name in ("real_vs_drawn.png", "inpaint.png", "scroll.png"):
                assert (Path(tmp) / name).stat().st_size > 0
            assert len(lines) == 3

    def test_pokered_without_data_says_how_to_build_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            with pytest.raises(FileNotFoundError, match="gameboy build"):
                make_tile_diffusion_dataloader(_config(tmp, tile_source="pokered"), "train")


def test_the_cli_builds_from_a_pokered_checkout():
    with tempfile.TemporaryDirectory() as tmp:
        root = make_fake_pokered(Path(tmp) / "pokered")
        out = Path(tmp) / "out"
        done = subprocess.run([sys.executable, "main.py", "gameboy", "build", "--source", str(root), "--out", str(out)],
                              capture_output=True, text=True, cwd=Path(__file__).parents[1])
        assert done.returncode == 0, done.stderr
        meta = json.loads((out / "world.json").read_text())
        assert meta["source"] == "pokered" and len(meta["maps"]) == 4
