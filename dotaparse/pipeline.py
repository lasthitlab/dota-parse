"""One pack of parsed games -> built Parquet directories (datacheck + build + attacks in parallel workers).

A pack is a directory of raw parse files (ID.jsonl, ID.items.jsonl, ID.abil.jsonl per game, see docs/raw-format.md)
plus the games' records. build_pack runs:

1. pack-level membership check + parallel per-game datacheck (failing games are left out and listed in "fail");
2. kept games split into chunks of `chunk`, built in parallel via ProcessPoolExecutor(max_tasks_per_child=4), where
   each game's lane file is parsed once to produce all Parquet tables including attacks.parquet.
"""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from dotaparse import build as build_mod
from dotaparse import datacheck

SIDE = (".jsonl", ".items.jsonl", ".abil.jsonl")  # a game's raw parse files: lane, items sidecar, abilities sidecar


@dataclass(frozen=True)
class Recipe:
    """Builder settings."""
    until: str = "360"        # seconds of game read by datacheck and build
    chunk: int = 10           # games per built chunk

    def env(self) -> dict[str, str]:
        """os.environ plus these settings."""
        return {**os.environ, "DOTAPARSE_UNTIL": self.until}


def _check_one(args: tuple[Path, dict, float]) -> tuple[str, list[str]]:
    raw, g, until = args
    r = datacheck.game(raw, g["id"], g["pair"], until, g["build"])
    return str(g["id"]), r["fail"]


def _build_one(args: tuple[int, Path, Path, list[dict], str]) -> tuple[int, list[str], dict]:
    k, out_k, raw, ch, until = args
    t0 = time.time()
    os.environ["DOTAPARSE_UNTIL"] = until
    build_mod.UNTIL = float(until)
    res = build_mod.build(out_k, [raw], None, recs=ch, quiet=True)
    if res["G"] == 0:
        return k, res["out"], {"c": k, "empty": True}
    if not res["attacks_rows"]:
        raise RuntimeError(f"{out_k.parent.parent.name}/c{k}: no attacks rows for {res['G']} episodes")
    return k, res["out"], {
        "c": k,
        "G": res["G"],
        "attacks_rows": res["attacks_rows"],
        "attacks_stats": res["attacks_stats"],
        "s": round(time.time() - t0, 1),
    }


def _default_workers() -> int:
    env_w = os.environ.get("DOTAPARSE_WORKERS")
    if env_w:
        return max(1, int(env_w))
    return max(1, os.cpu_count() or 1)


def build_pack(d: Path, rel: str, recs: list, recipe: Recipe = Recipe(), workers: int | None = None) -> dict:
    """A pack's games (raw parse files in d/raw) -> d/out/cK built Parquet chunks (including attacks.parquet)."""
    d = d.resolve()
    raw = d / "raw"
    (raw / "manifest").write_text(json.dumps({"pack": rel or str(d), "games": recs}))
    pack_chk = datacheck.pack_membership(recs, raw, rel or str(d))
    if pack_chk["fail"]:
        raise RuntimeError(f"{d.name}: datacheck pack-level {pack_chk}")

    until_f = float(recipe.until)
    w_count = _default_workers() if workers is None else max(1, int(workers))

    # 1. Per-game datacheck (parallel across workers)
    chk_tasks = [(raw, g, until_f) for g in recs]
    if w_count == 1 or len(chk_tasks) <= 1:
        chk_res = [_check_one(t) for t in chk_tasks]
    else:
        with ProcessPoolExecutor(max_workers=min(w_count, len(chk_tasks))) as pool:
            chk_res = list(pool.map(_check_one, chk_tasks))
    fail = {gid: fl for gid, fl in chk_res if fl}
    (d / "excl").write_text("".join(f"{i}\n" for i in fail))

    # 2. Build chunks in parallel (recycled workers bound peak RSS; zero symlinks, single JSONL pass per game)
    games = [x for x in recs if str(x["id"]) not in fail]
    k_ = max(1, -(-len(games) // recipe.chunk))
    bld_tasks = [(k, d / "out" / f"c{k}", raw, games[k::k_], recipe.until) for k in range(k_)]
    if w_count == 1 or len(bld_tasks) <= 1:
        bld_res = [_build_one(t) for t in bld_tasks]
    else:
        with ProcessPoolExecutor(max_workers=min(w_count, len(bld_tasks)), max_tasks_per_child=4) as pool:
            bld_res = list(pool.map(_build_one, bld_tasks))

    bld_res.sort(key=lambda x: x[0])
    outs: list[str] = []
    chunks: list[dict] = []
    for _, lines, info in bld_res:
        outs.extend(lines)
        chunks.append(info)
    return {"fail": fail, "until": recipe.until, "out": outs, "chunks": chunks}
