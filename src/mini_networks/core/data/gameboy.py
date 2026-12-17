"""Game Boy screens as grids of tiles: the dataset behind `tile_diffusion`.

A Game Boy background is a grid of 8x8 tiles, 20 wide and 18 high on screen,
each tile drawn in 4 shades and taken from one tileset (at most 96 tiles in
Pokémon Red). Pokémon Red paints its maps with 4x4-tile blocks. So a screen
is 360 tile numbers, and a model that picks tiles can only draw screens the
hardware could show.

Two sources write the same files:

- `pokered`: Pokémon Red's maps, read from a checkout of the pret/pokered
  disassembly. Every file is read through `git show HEAD:<path>`, so edits in
  the working tree are ignored and the data is the released game. The
  owner's copy, never committed: everything lands under the gitignored
  `data/` folder.
- `synthetic`: a small world of procedurally drawn tiles (grass, paths, water,
  trees, houses, rooms), so tests, the quality gate and cloud sweeps run
  anywhere without the game.

What gets written to `<out>/`:

- `tiles.npy`        uint8 [V, 8, 8]: every distinct tile picture (shade 0..3,
                     0 = lightest). A token is a picture.
- `allowed.npy`      bool [n_tilesets, V]: the pictures each tileset has.
- `screens_<split>.npz`  `screens` uint16 [N, 18, 20] picture ids, `tileset`
                     uint8 [N], `map` uint16 [N].
- `world.json`       tileset names, each tileset's blocks as 16 picture ids,
                     map names and their split, counts.

Screens: each map is surrounded by 3 blocks of its border block (the margin
the game keeps), and a screen is the 20x18 window the camera shows with the
player on each 2-tile step inside the map. Whole maps are held out for
testing, because neighbouring screens overlap almost entirely.
"""
from __future__ import annotations

import io
import json
import logging
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

SCREEN_H, SCREEN_W = 18, 20   # tiles on screen
BLOCK = 4                     # a block is 4x4 tiles
MARGIN = 3 * BLOCK            # tiles of border block around each map
STEP = 2                      # the player moves 2 tiles (16 pixels) at a time
PLAYER_ROW, PLAYER_COL = 8, 8 # top-left tile of the player on screen


@dataclass
class GameMap:
    name: str
    tileset: int
    grid: np.ndarray          # picture ids [MARGIN + 4h + MARGIN, MARGIN + 4w + MARGIN]
    height: int               # in blocks
    width: int


@dataclass
class TileWorld:
    tiles: np.ndarray                      # uint8 [V, 8, 8]
    tilesets: list[str]
    allowed: np.ndarray                    # bool [n_tilesets, V]
    blocks: list[list[list[int]]]          # per tileset: blocks as 16 picture ids
    maps: list[GameMap] = field(default_factory=list)


class _Pictures:
    """Deduplicates 8x8 pictures into one vocabulary."""

    def __init__(self):
        self.ids: dict[bytes, int] = {}
        self.pictures: list[np.ndarray] = []

    def id(self, picture: np.ndarray) -> int:
        key = picture.astype(np.uint8).tobytes()
        if key not in self.ids:
            self.ids[key] = len(self.pictures)
            self.pictures.append(picture.astype(np.uint8))
        return self.ids[key]

    def array(self) -> np.ndarray:
        return np.stack(self.pictures)


def connect(padded: np.ndarray, h: int, w: int, direction: str, target: np.ndarray, offset: int) -> None:
    """Copy a connected map's edge into the margin, as the game does: the
    target sits beyond `direction`, shifted `offset` blocks along that edge.
    padded is the [h + 6, w + 6] block grid; only margin cells change."""
    m = MARGIN // BLOCK
    th, tw = target.shape
    if direction in ("north", "south"):
        rows = np.arange(th) + (m - th if direction == "north" else m + h)
        cols = np.arange(tw) + m + offset
    else:
        rows = np.arange(th) + m + offset
        cols = np.arange(tw) + (m - tw if direction == "west" else m + w)
    in_rows = (rows >= 0) & (rows < h + 2 * m)
    in_cols = (cols >= 0) & (cols < w + 2 * m)
    inside = np.zeros_like(padded, dtype=bool)
    inside[m: m + h, m: m + w] = True
    r, c = np.meshgrid(rows[in_rows], cols[in_cols], indexing="ij")
    keep = ~inside[r, c]
    padded[r[keep], c[keep]] = target[np.ix_(in_rows, in_cols)][keep]


def expand_map(block_ids: np.ndarray, blocks: list[list[int]], border: int,
               connections: list[tuple[str, np.ndarray, int]] = ()) -> np.ndarray:
    """Block ids [h, w] -> picture grid with a 3-block margin on every side:
    the border block, except where a connected map's edge shows."""
    h, w = block_ids.shape
    padded = np.full((h + 2 * MARGIN // BLOCK, w + 2 * MARGIN // BLOCK), border, dtype=np.int64)
    padded[MARGIN // BLOCK: MARGIN // BLOCK + h, MARGIN // BLOCK: MARGIN // BLOCK + w] = block_ids
    for direction, target, offset in connections:
        connect(padded, h, w, direction, target, offset)
    table = np.array(blocks, dtype=np.int64).reshape(-1, BLOCK, BLOCK)
    tiles = table[padded]                                   # [H, W, 4, 4]
    return tiles.transpose(0, 2, 1, 3).reshape(padded.shape[0] * BLOCK, padded.shape[1] * BLOCK)


def map_screens(game_map: GameMap) -> np.ndarray:
    """Every screen the camera shows as the player walks the map, [N, 18, 20]."""
    out = []
    for y in range(0, game_map.height * BLOCK, STEP):
        for x in range(0, game_map.width * BLOCK, STEP):
            top, left = MARGIN + y - PLAYER_ROW, MARGIN + x - PLAYER_COL
            out.append(game_map.grid[top: top + SCREEN_H, left: left + SCREEN_W])
    return np.stack(out)


def split_maps(maps: list[GameMap], n_tilesets: int, test_share: float = 0.1, seed: int = 0) -> set[str]:
    """Names of the held-out maps: a seeded tenth of the maps of each tileset
    that has at least 3 maps (a tileset with fewer stays whole in training)."""
    rng = np.random.default_rng(seed)
    held = set()
    for ts in range(n_tilesets):
        names = sorted(m.name for m in maps if m.tileset == ts)
        if len(names) < 3:
            continue
        n_test = max(1, round(test_share * len(names)))
        held.update(names[i] for i in rng.permutation(len(names))[:n_test])
    return held


def write_world(world: TileWorld, out: str | Path, source: str, test_share: float = 0.1,
                seed: int = 0, extra: dict | None = None) -> dict:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    held = split_maps(world.maps, len(world.tilesets), test_share, seed)
    counts = {}
    for split in ("train", "test"):
        chosen = [(i, m) for i, m in enumerate(world.maps) if (m.name in held) == (split == "test")]
        parts = [map_screens(m) for _, m in chosen]
        screens = np.concatenate(parts) if parts else np.zeros((0, SCREEN_H, SCREEN_W), dtype=np.uint16)
        tilesets = np.concatenate([np.full(len(p), m.tileset) for p, (_, m) in zip(parts, chosen)]) if parts else np.zeros(0)
        map_ids = np.concatenate([np.full(len(p), i) for p, (i, _) in zip(parts, chosen)]) if parts else np.zeros(0)
        np.savez_compressed(out / f"screens_{split}.npz", screens=screens.astype(np.uint16),
                            tileset=tilesets.astype(np.uint8), map=map_ids.astype(np.uint16))
        counts[f"{split}_screens"] = int(len(screens))
        counts[f"{split}_maps"] = len(chosen)
    np.save(out / "tiles.npy", world.tiles)
    np.save(out / "allowed.npy", world.allowed)
    meta = {"source": source, "tilesets": world.tilesets, "blocks": world.blocks,
            "maps": [{"name": m.name, "tileset": m.tileset, "height": m.height, "width": m.width,
                      "split": "test" if m.name in held else "train"} for m in world.maps],
            "pictures": int(len(world.tiles)), **counts, **(extra or {})}
    (out / "world.json").write_text(json.dumps(meta, indent=1))
    return meta


# ---------------------------------------------------------------------------
# Pokémon Red, from the pret/pokered disassembly
# ---------------------------------------------------------------------------

class _GitTree:
    """Reads files as committed at HEAD, never the working tree."""

    def __init__(self, root: str | Path):
        self.root = str(root)

    def read(self, path: str) -> bytes:
        return subprocess.run(["git", "-C", self.root, "show", f"HEAD:{path}"],
                              capture_output=True, check=True).stdout

    def text(self, path: str) -> str:
        return self.read(path).decode("utf-8")

    def list(self, folder: str) -> list[str]:
        out = subprocess.run(["git", "-C", self.root, "ls-tree", "--name-only", "HEAD", folder.rstrip("/") + "/"],
                             capture_output=True, check=True, text=True).stdout
        return out.split()

    def commit(self) -> str:
        return subprocess.run(["git", "-C", self.root, "rev-parse", "HEAD"],
                              capture_output=True, check=True, text=True).stdout.strip()


def _labels_to_files(asm: str, suffix: str) -> dict[str, str]:
    """`A_Blocks:` / `B_Blocks: INCBIN "maps/x.blk"` -> {A: maps/x.blk, B: maps/x.blk}."""
    found, pending = {}, []
    for line in asm.splitlines():
        m = re.match(rf"\s*(\w+){suffix}::?\s*(INCBIN\s+\"([^\"]+)\")?", line)
        if not m:
            continue
        pending.append(m.group(1))
        if m.group(3):
            for label in pending:
                found[label] = m.group(3)
            pending = []
    return found


def tileset_pictures(png: bytes) -> np.ndarray:
    """A tileset image (16 tiles per row, 4 grey levels) -> shades [n, 8, 8], 0 = white."""
    from PIL import Image

    grey = np.array(Image.open(io.BytesIO(png)).convert("L"), dtype=np.int64)
    shades = np.rint((255 - grey) / 85).astype(np.uint8)
    rows, cols = shades.shape[0] // 8, shades.shape[1] // 8
    return shades[: rows * 8, : cols * 8].reshape(rows, 8, cols, 8).transpose(0, 2, 1, 3).reshape(-1, 8, 8)


def read_pokered(source: str | Path) -> tuple[TileWorld, dict]:
    tree = _GitTree(source)
    sizes = {m.group(1): (int(m.group(2)), int(m.group(3)))
             for m in re.finditer(r"map_const\s+(\w+),\s*(\d+),\s*(\d+)", tree.text("constants/map_constants.asm"))}
    ts_consts = re.findall(r"^\s*const\s+(\w+)", tree.text("constants/tileset_constants.asm"), re.M)
    ts_labels = re.findall(r"^\s*tileset\s+(\w+),", tree.text("data/tilesets/tileset_headers.asm"), re.M)
    if len(ts_consts) != len(ts_labels):
        raise ValueError(f"{len(ts_consts)} tileset constants but {len(ts_labels)} tileset headers")
    gfx_asm = tree.text("gfx/tilesets.asm")
    gfx_files, block_files = _labels_to_files(gfx_asm, "_GFX"), _labels_to_files(gfx_asm, "_Block")
    map_files = _labels_to_files(tree.text("maps.asm"), "_Blocks")

    pictures, allowed_sets, blocks = _Pictures(), [], []
    blank = np.zeros((8, 8), dtype=np.uint8)
    missing_tiles = 0
    for label in ts_labels:
        gfx = tileset_pictures(tree.read(gfx_files[label].replace(".2bpp", ".png")))
        ids = [pictures.id(p) for p in gfx]
        bst = np.frombuffer(tree.read(block_files[label]), dtype=np.uint8).reshape(-1, BLOCK * BLOCK)
        ts_blocks = []
        for block in bst:
            row = []
            for t in block:
                if t < len(ids):
                    row.append(ids[t])
                else:  # a tile the tileset image does not have: drawn blank
                    missing_tiles += 1
                    row.append(pictures.id(blank))
            ts_blocks.append(row)
        blocks.append(ts_blocks)
        allowed_sets.append({pid for b in ts_blocks for pid in b} | set(ids))

    parsed, short = [], []
    for header in tree.list("data/maps/headers"):
        text = tree.text(header)
        m = re.search(r"map_header\s+(\w+),\s*(\w+),\s*(\w+)", text)
        if not m:
            continue
        label, const, ts_const = m.groups()
        links = re.findall(r"^\s*connection\s+(north|south|west|east),\s*(\w+),\s*\w+,\s*(-?\d+)", text, re.M)
        w, h = sizes[const]
        ts = ts_consts.index(ts_const)
        raw = np.frombuffer(tree.read(map_files[label]), dtype=np.uint8)
        border = int(re.search(r"db\s+\$([0-9a-fA-F]+)\s*;\s*border block",
                               tree.text(f"data/maps/objects/{label}.asm")).group(1), 16)
        if len(raw) != w * h:
            # a few block files are shorter than the map (the game reads on into
            # whatever follows in the ROM): the missing cells get the border block
            short.append(f"{label} {len(raw)}/{w * h}")
            raw = np.concatenate([raw, np.full(max(0, w * h - len(raw)), border, dtype=np.uint8)])[: w * h]
        parsed.append((label, ts, raw.reshape(h, w).astype(np.int64), border, links))

    # the margin shows each connected neighbour's edge (block ids drawn with
    # this map's own blockset, as the game copies ids, not pictures)
    # (a neighbour with another tileset is skipped: its block ids mean nothing
    # in this blockset; in Red that is only Route22 <-> Route23)
    by_label = {label: (ts, ids) for label, ts, ids, _, _ in parsed}
    maps, n_links, skipped = [], 0, []
    for label, ts, ids, border, links in parsed:
        conns = [(d, by_label[t][1], int(o)) for d, t, o in links if t in by_label and by_label[t][0] == ts]
        skipped += [f"{label} {d} {t}" for d, t, _ in links if t in by_label and by_label[t][0] != ts]
        n_links += len(conns)
        maps.append(GameMap(label, ts, expand_map(ids, blocks[ts], border, conns), *ids.shape))

    tiles = pictures.array()
    allowed = np.zeros((len(ts_labels), len(tiles)), dtype=bool)
    for i, s in enumerate(allowed_sets):
        allowed[i, sorted(s)] = True
    names = [c.lower() for c in ts_consts]
    log.info("pokered: %d maps, %d tilesets, %d distinct tile pictures (%d block tiles past the image, drawn blank)",
             len(maps), len(names), len(tiles), missing_tiles)
    if short:
        log.info("pokered: block files shorter than their map, padded with the border block: %s", ", ".join(short))
    log.info("pokered: %d map connections drawn into the margins", n_links)
    return TileWorld(tiles, names, allowed, blocks, maps), {"source_commit": tree.commit(),
                                                            "connections": n_links,
                                                            "skipped_connections": skipped,
                                                            "block_tiles_past_image": missing_tiles,
                                                            "short_block_files": short}


def build_pokered(source: str | Path, out: str | Path, test_share: float = 0.1, seed: int = 0) -> dict:
    world, extra = read_pokered(source)
    return write_world(world, out, "pokered", test_share, seed, extra)


# ---------------------------------------------------------------------------
# Synthetic world: no game needed
# ---------------------------------------------------------------------------

def _draw(kind: str) -> np.ndarray:
    t = np.zeros((8, 8), dtype=np.uint8)
    y, x = np.mgrid[0:8, 0:8]
    if kind == "grass":
        t[(y * 3 + x * 5) % 7 == 0] = 1
    elif kind == "path":
        t[:] = 1
    elif kind == "water":
        t[:] = 2
        t[(y + (x // 2) % 2) % 4 == 0] = 1
    elif kind == "tree_tl":
        t[(y - 8) ** 2 + (x - 8) ** 2 < 64] = 3
    elif kind == "tree_tr":
        t[(y - 8) ** 2 + (x + 1) ** 2 < 64] = 3
    elif kind == "tree_bl":
        t[(y + 1) ** 2 + (x - 8) ** 2 < 64] = 3
    elif kind == "tree_br":
        t[(y + 1) ** 2 + (x + 1) ** 2 < 64] = 3
    elif kind == "roof":
        t[:] = 2
        t[y % 2 == 0] = 3
    elif kind == "wall":
        t[:] = 1
        t[(y % 4 == 0) | ((x + 4 * (y // 4)) % 8 == 0)] = 3
    elif kind == "door":
        t[:] = 3
        t[1:, 2:6] = 0
    elif kind == "floor":
        t[(x + y) % 4 == 0] = 1
    elif kind == "table":
        t[1:7, 1:7] = 2
        t[1, 1:7] = 3
    return t


def synthetic_world(seed: int = 0, maps_per_tileset: int = 12) -> TileWorld:
    """Two tilesets ("field", "room"), 4x4 blocks built from drawn tiles, and
    maps made by simple rules: grass with paths, ponds, trees and houses;
    rooms with walls, a door and tables."""
    rng = np.random.default_rng(seed)
    pictures = _Pictures()
    p = {k: pictures.id(_draw(k)) for k in ("blank", "grass", "path", "water", "tree_tl", "tree_tr",
                                           "tree_bl", "tree_br", "roof", "wall", "door", "floor", "table")}

    def fill(a, b=None, c=None, d=None):  # a block from 4 quadrants of 2x2 tiles
        quads = [a] + [a if q is None else q for q in (b, c, d)]
        grid = np.zeros((4, 4), dtype=np.int64)
        for q, (r, s) in zip(quads, [(0, 0), (0, 2), (2, 0), (2, 2)]):
            grid[r:r + 2, s:s + 2] = q
        return grid.flatten().tolist()

    tree = np.array([[p["tree_tl"], p["tree_tr"]], [p["tree_bl"], p["tree_br"]]])
    field_blocks = [fill(np.full((2, 2), p["grass"])), fill(np.full((2, 2), p["path"])),
                    fill(np.full((2, 2), p["water"])), fill(tree),
                    fill(np.full((2, 2), p["roof"]), None, np.full((2, 2), p["wall"]),
                         np.array([[p["wall"], p["wall"]], [p["door"], p["wall"]]]))]
    room_blocks = [fill(np.full((2, 2), p["floor"])), fill(np.full((2, 2), p["wall"])),
                   fill(np.full((2, 2), p["floor"]), np.array([[p["table"], p["floor"]], [p["floor"], p["floor"]]])),
                   fill(np.full((2, 2), p["wall"]), None, np.array([[p["door"], p["wall"]], [p["wall"], p["wall"]]]),
                        np.full((2, 2), p["wall"]))]
    GRASS, PATH, WATER, TREE, HOUSE = range(5)
    FLOOR, WALL, TABLE, DOOR = range(4)

    maps = []
    for i in range(maps_per_tileset):
        h, w = rng.integers(5, 10, size=2)
        b = np.full((h, w), GRASS)
        b[rng.integers(h), :] = PATH
        b[:, rng.integers(w)] = PATH
        ph, pw = rng.integers(1, 3, size=2)
        r, c = rng.integers(0, h - ph), rng.integers(0, w - pw)
        b[r:r + ph, c:c + pw] = WATER
        for _ in range(int(rng.integers(2, 6))):
            r, c = rng.integers(h), rng.integers(w)
            if b[r, c] == GRASS:
                b[r, c] = TREE if rng.random() < 0.7 else HOUSE
        maps.append(GameMap(f"field_{i}", 0, expand_map(b, field_blocks, TREE), int(h), int(w)))
    for i in range(maps_per_tileset):
        h, w = rng.integers(3, 7, size=2)
        b = np.full((h, w), FLOOR)
        b[0, :] = WALL
        b[0, rng.integers(w)] = DOOR
        for _ in range(int(rng.integers(1, 4))):
            r, c = rng.integers(1, h), rng.integers(w)
            b[r, c] = TABLE
        maps.append(GameMap(f"room_{i}", 1, expand_map(b, room_blocks, WALL), int(h), int(w)))

    tiles = pictures.array()
    allowed = np.zeros((2, len(tiles)), dtype=bool)
    for ts, bl in enumerate((field_blocks, room_blocks)):
        allowed[ts, sorted({t for blk in bl for t in blk})] = True
    return TileWorld(tiles, ["field", "room"], allowed, [field_blocks, room_blocks], maps)


def build_synthetic(out: str | Path, seed: int = 0) -> dict:
    return write_world(synthetic_world(seed), out, "synthetic", seed=seed)


# ---------------------------------------------------------------------------
# Reading it back
# ---------------------------------------------------------------------------

def world_dir(data_root: str | Path, source: str) -> Path:
    return Path(data_root) / "gameboy" / source


def ensure_world(data_root: str | Path, source: str) -> Path:
    """The folder holding `source`'s files; the synthetic world is built on
    first use, Pokémon Red has to be built by the owner."""
    folder = world_dir(data_root, source)
    if (folder / "world.json").exists():
        return folder
    if source == "synthetic":
        build_synthetic(folder)
        return folder
    raise FileNotFoundError(
        f"No Game Boy data at {folder}. Build it from your pret/pokered checkout:\n"
        f"  python main.py gameboy build --source <path to pokered> --out {folder}")


def block_validity(screens: np.ndarray, blocks: list[list[int]]) -> np.ndarray:
    """Per screen [N, 18, 20]: over the 16 ways to lay a 4x4 block grid on it,
    the best share of whole cells that are real blocks of the tileset. A real
    screen scores 1; tiles placed at random score near 0."""
    known = {tuple(b) for b in blocks}
    scores = np.zeros(len(screens))
    for i, s in enumerate(screens):
        best = 0.0
        for dy in range(BLOCK):
            for dx in range(BLOCK):
                cells = [tuple(s[r:r + BLOCK, c:c + BLOCK].flatten())
                         for r in range(dy, SCREEN_H - BLOCK + 1, BLOCK)
                         for c in range(dx, SCREEN_W - BLOCK + 1, BLOCK)]
                best = max(best, sum(c in known for c in cells) / len(cells))
        scores[i] = best
    return scores


def nearest_distance(samples: np.ndarray, reference: np.ndarray, chunk: int = 4096) -> np.ndarray:
    """Per sample [N, 18, 20]: the share of tiles that differ from its closest
    reference screen [M, 18, 20]. 0 means the sample is a copy."""
    if len(reference) == 0:
        return np.ones(len(samples))
    a = samples.reshape(len(samples), -1)
    best = np.full(len(samples), np.inf)
    for start in range(0, len(reference), chunk):
        ref = reference[start:start + chunk].reshape(-1, a.shape[1])
        diff = (a[:, None, :] != ref[None, :, :]).mean(axis=2)
        best = np.minimum(best, diff.min(axis=1))
    return best


SHADES = np.array([255, 170, 85, 0], dtype=np.uint8)  # the original Game Boy's 4 greys, lightest first


def render(screen: np.ndarray, tiles: np.ndarray) -> np.ndarray:
    """Picture ids [H, W] -> greyscale image [8H, 8W] uint8."""
    h, w = screen.shape
    img = tiles[screen.astype(np.int64)]                  # [H, W, 8, 8]
    return SHADES[img.transpose(0, 2, 1, 3).reshape(h * 8, w * 8)]
