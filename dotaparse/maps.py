"""The map data shipped in maps/, picked by game build: the parser's fog file and the build's ground-height grid.

maps/<id>/ holds the data extracted from one game map archive (game/dota/maps/dota.vpk) by scripts/map_extract.py; <id>
is the first 16 hex digits of the archive's sha256 (meta.json has the whole digest). MAPS says which builds run on
which archive. $DOTAPARSE_FOW and $DOTAPARSE_GROUND, when set, override the shipped files for every build.
"""
from __future__ import annotations

import os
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
