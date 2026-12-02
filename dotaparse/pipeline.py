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
    view: int = 3200          # creep observation radius (v2 default 3200; set 1600 for v1 parity)

    def env(self) -> dict[str, str]:
        """os.environ plus these settings."""
        return {**os.environ, "DOTAPARSE_UNTIL": self.until, "DOTAPARSE_VIEW": str(self.view)}


def _check_one(args: tuple[Path, dict, float]) -> tuple[str, list[str]]:
    raw, g, until = args
    r = datacheck.game(raw, g["id"], g["pair"], until, g["build"])
    return str(g["id"]), r["fail"]


def _build_one(args: tuple[int, Path, Path, list[dict], str, str, str]) -> tuple[int, list[str], dict]:
    k, out_k, raw, ch, until, fmt, rel_prefix = args
    t0 = time.time()
    os.environ["DOTAPARSE_UNTIL"] = until
    build_mod.UNTIL = float(until)
    res = build_mod.build(out_k, [raw], None, recs=ch, quiet=True, fmt=fmt, rel_prefix=rel_prefix)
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


def _check_and_build_one(args: tuple[int, Path, Path, list[dict], str, str, str]) -> tuple[int, dict[str, list[str]], list[str], dict]:
    k, out_k, raw, ch, until, fmt, rel_prefix = args
    t0 = time.time()
    until_f = float(until)
    os.environ["DOTAPARSE_UNTIL"] = until
    build_mod.UNTIL = until_f
    fail: dict[str, list[str]] = {}

    def _precheck(d: Path, g: dict):
        r, parsed = datacheck.game(d, g["id"], g["pair"], until_f, g["build"], _return_parsed=True)
        if r["fail"]:
            fail[str(g["id"])] = r["fail"]
            return False, None
        return True, parsed

    res = build_mod.build(out_k, [raw], None, recs=ch, quiet=True, precheck=_precheck, fmt=fmt, rel_prefix=rel_prefix)
    if res["G"] == 0:
        return k, fail, res["out"], {"c": k, "empty": True}
    if not res["attacks_rows"]:
        raise RuntimeError(f"{out_k.parent.parent.name}/c{k}: no attacks rows for {res['G']} episodes")
    return k, fail, res["out"], {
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


def build_pack(d: Path, rel: str, recs: list, recipe: Recipe = Recipe(), workers: int | None = None, fmt: str = "parquet") -> dict:
    """A pack's games (raw parse files in d/raw) -> d/out/cK (parquet) or d/shards/cK (track) chunks."""
    import shutil
    d = d.resolve()
    raw = d / "raw"
    (raw / "manifest").write_text(json.dumps({"pack": rel or str(d), "games": recs}))
    pack_chk = datacheck.pack_membership(recs, raw, rel or str(d))
    if pack_chk["fail"]:
        raise RuntimeError(f"{d.name}: datacheck pack-level {pack_chk}")

    w_count = _default_workers() if workers is None else max(1, int(workers))
    sub_dir = "shards" if fmt == "track" else "out"

    os.environ["DOTAPARSE_VIEW"] = str(recipe.view)
    # Single-pass datacheck + build per chunk (reads and parses each JSONL file once).
    k_ = max(1, -(-len(recs) // recipe.chunk))
    tasks = [(k, d / sub_dir / f"c{k}", raw, recs[k::k_], recipe.until, fmt, f"{rel}/c{k}" if rel else f"c{k}") for k in range(k_)]
    if w_count == 1 or len(tasks) <= 1:
        res_list = [_check_and_build_one(t) for t in tasks]
    else:
        with ProcessPoolExecutor(max_workers=min(w_count, len(tasks)), max_tasks_per_child=2) as pool:
            res_list = list(pool.map(_check_and_build_one, tasks))

    fail: dict[str, list[str]] = {}
    for _, fl, _, _ in res_list:
        fail.update(fl)
    # Preserve manifest order for fail keys
    fail = {str(g["id"]): fail[str(g["id"])] for g in recs if str(g["id"]) in fail}
    (d / "excl").write_text("".join(f"{i}\n" for i in fail))

    # Rare fallback: if any game failed datacheck in a multi-chunk pack, rebuild with exact games[k::k_new] chunking
    if fail and k_ > 1:
        games = [x for x in recs if str(x["id"]) not in fail]
        k_new = max(1, -(-len(games) // recipe.chunk))
        if (d / sub_dir).exists():
            shutil.rmtree(d / sub_dir)
        bld_tasks = [(k, d / sub_dir / f"c{k}", raw, games[k::k_new], recipe.until, fmt, f"{rel}/c{k}" if rel else f"c{k}") for k in range(k_new)]
        if w_count == 1 or len(bld_tasks) <= 1:
            bld_res = [_build_one(t) for t in bld_tasks]
        else:
            with ProcessPoolExecutor(max_workers=min(w_count, len(bld_tasks)), max_tasks_per_child=2) as pool:
                bld_res = list(pool.map(_build_one, bld_tasks))
        bld_res.sort(key=lambda x: x[0])
        outs, chunks = [], []
        for _, lines, info in bld_res:
            outs.extend(lines)
            chunks.append(info)
        return {"fail": fail, "until": recipe.until, "out": outs, "chunks": chunks}

    res_list.sort(key=lambda x: x[0])
    outs: list[str] = []
    chunks: list[dict] = []
    for _, _, lines, info in res_list:
        outs.extend(lines)
        chunks.append(info)
    return {"fail": fail, "until": recipe.until, "out": outs, "chunks": chunks}
