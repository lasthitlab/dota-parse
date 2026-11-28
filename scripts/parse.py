"""Parse local replays into raw files, and report each game's mid pair.

    python scripts/parse.py [--until 360] [--threads N] [--fow FILE] REPLAY.dem ...

Each REPLAY.dem gets REPLAY.jsonl, REPLAY.items.jsonl and REPLAY.abil.jsonl beside it (docs/raw-format.md). Compressed
replays (.dem.bz2 / .dem.zst) are decompressed next to themselves first. The fog file is --fow or $DOTAPARSE_FOW when
given, else the shipped one of each replay's map (dotaparse.maps, by the build in the replay header): one parser JVM per
map.
"""
from __future__ import annotations

import argparse
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from dotaparse import maps
from dotaparse.mid import mid_pair
from dotaparse.parse import Parser, dem_build, lane_ok
from dotaparse.util import print0


def plain(p: Path) -> Path:
    """p itself, or its decompressed .dem beside it."""
    for ext, tool in ((".bz2", "bzip2"), (".zst", "zstd")):
        if p.name.endswith(".dem" + ext):
            out = p.with_name(p.name[:-len(ext)])
            if not out.exists():
                with out.open("wb") as f:  # a cut replay: the tool fails at its end, having written what it decoded
                    subprocess.run([tool, "-dc", str(p)], stdout=f, stderr=subprocess.DEVNULL)
            return out
    return p


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("replays", type=Path, nargs="+"); ap.add_argument("--until", type=float, default=360.0)
    ap.add_argument("--threads", type=int, default=2); ap.add_argument("--fow"); ap.add_argument("--xmx", default="4g")
    a = ap.parse_args()
    dems = [plain(p) for p in a.replays]
    groups: dict[str, list[Path]] = {}  # fog file -> its replays, in order
    for dem in dems:
        groups.setdefault(a.fow or maps.fow_file(dem_build(dem)), []).append(dem)
    for fow, group in groups.items():
        parser = Parser(a.until, a.threads, fow, a.xmx)

        def one(dem: Path) -> dict:
            kind, why = parser.run(dem)
            rec = {"replay": str(dem), "build": dem_build(dem), "parse": kind, "why": why}
            if kind == "OK":
                lane = dem.with_suffix(".jsonl")
                c_ok, h_ok = lane_ok(lane)
                rec.update(clock_ok=c_ok, heroes_ok=h_ok, pair=mid_pair(lane)["pair"])
            return rec
        with ThreadPoolExecutor(a.threads) as ex:
            for rec in ex.map(one, group):
                print0(json.dumps(rec))
        parser.close()


if __name__ == "__main__":
    main()
