"""The map data shipped in maps/, picked by game build: the parser's fog file (with the rune spawners) and the build's
ground-height grid.

maps/<id>/ holds the data extracted from one game map archive (game/dota/maps/dota.vpk) by scripts/map_extract.py; <id>
is the first 16 hex digits of the archive's sha256 (meta.json has the whole digest). MAPS says which builds run on
which archive. $DOTAPARSE_FOW and $DOTAPARSE_GROUND, when set, override the shipped files for every build.
"""
from __future__ import annotations

import functools
import gzip
import os
import struct
from pathlib import Path

DIR = Path(__file__).resolve().parents[1] / "maps"
# (archive id, first build, last build), the ranges of the KV sets (vocab.KVS). Builds 6987 and 6997 ship the same
# dota.vpk (equal sha256). 6980-6986 have no archive at hand: their replays (6984, 6986) show the same map, the same
# 2394 tree bits, cut trees beside the heroes at this map's tree cells and unit heights on this map's ground grid
# (docs/map-extract.md)
MAPS = (("7fc24ff13fcbe684", 6980, 6993), ("7fc24ff13fcbe684", 6995, 6997))
FOW, GROUND = "fow.bin.gz", "ground.json.gz"


def map_id(build: int) -> str:
    """The map archive id of a game build.

    Raises:
        ValueError: no shipped map covers the build.
    """
    for k, lo, hi in MAPS:
        if lo <= int(build) <= hi:
            return k
    raise ValueError(f"build {build}: no shipped map data covers it {MAPS}; extract it (docs/map-extract.md) and set "
                     "DOTAPARSE_FOW / DOTAPARSE_GROUND")


def fow_file(build: int | None = None) -> str:
    """The parser's fog file: $DOTAPARSE_FOW, else the shipped one of the build's map."""
    if os.environ.get("DOTAPARSE_FOW"):
        return os.environ["DOTAPARSE_FOW"]
    if build is None:
        raise RuntimeError("no fog file: pass the replay's build or set DOTAPARSE_FOW (docs/inputs.md)")
    return str(DIR / map_id(build) / FOW)


def ground_file(build: int | None = None) -> str:
    """The ground-height grid: $DOTAPARSE_GROUND, else the shipped one of the build's map."""
    if os.environ.get("DOTAPARSE_GROUND"):
        return os.environ["DOTAPARSE_GROUND"]
    if build is None:
        raise RuntimeError("no ground grid: pass the game's build or set DOTAPARSE_GROUND (docs/inputs.md)")
    return str(DIR / map_id(build) / GROUND)


def rune_spots(build: int | None = None) -> tuple[tuple[tuple[float, float, float], ...], tuple[tuple[float, float, float], ...]]:
    """The rune spawners of the build's map, from its fog file (fow_file: the parser reads the same ones).

    Returns:
        (power, bounty): each the (x, y, z) of the top and the bottom spawner (power: RUNE_POWERUP_1, _2).
    """
    return _spots(fow_file(build))


@functools.lru_cache(maxsize=8)
def _spots(path: str) -> tuple:
    """The rune spawners of a fog file (FOW3, scripts/fow_pack.py)."""
    with open(path, "rb") as f:
        b = gzip.decompress(f.read()) if path.endswith(".gz") else f.read()
    if b[:4] != b"FOW3":
        raise ValueError(f"{path}: not a FOW3 fog file (scripts/fow_pack.py)")
    n, nt = struct.unpack_from("<ii", b, 4)
    o = 12 + n * n + 12 * nt
    ns, = struct.unpack_from("<i", b, o)
    if ns != 4:
        raise ValueError(f"{path}: {ns} rune spawners (expected 4)")
    s = [struct.unpack_from("<ddd", b, o + 4 + 24 * i) for i in range(ns)]
    return (s[0], s[1]), (s[2], s[3])
