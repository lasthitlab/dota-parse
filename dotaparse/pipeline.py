"""One pack of parsed games -> built Parquet directories (datacheck, build, attacks).

A pack is a directory of raw parse files (ID.jsonl, ID.items.jsonl, ID.abil.jsonl per game, see docs/raw-format.md)
plus the games' records. build_pack runs each step in its own Python process so peak memory is returned to the OS:

1. datacheck on every game; failing games are left out and listed in the result's "fail";
2. kept games split into chunks of `chunk`, each built into out/cK/{train,test} (dotaparse.build);
3. attack labels computed for each non-empty split into out/cK/{train,test}/attacks.parquet (dotaparse.attacks).
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

SIDE = (".jsonl", ".items.jsonl", ".abil.jsonl")  # a game's raw parse files: lane, items sidecar, abilities sidecar


@dataclass(frozen=True)
class Recipe:
    """Builder settings (environment of the build steps)."""
    until: str = "360"        # seconds of game read by datacheck and build
    chunk: int = 10           # games per built chunk

    def env(self) -> dict[str, str]:
        """os.environ plus these settings, for the build steps' processes."""
        return {**os.environ, "DOTAPARSE_UNTIL": self.until}


def _run(args: list[str], what: str, env: dict | None = None) -> subprocess.CompletedProcess:
    """Run python -m <args> and return the completed process (stdout captured)."""
    r = subprocess.run([sys.executable, "-m", *args], capture_output=True, text=True, env=env)
    if r.returncode != 0:
        raise RuntimeError(f"{what}: {args[0]} rc {r.returncode}: {r.stderr[-800:]}")
    return r


def _attacks_chunk(d: Path, k: int, c: Path, env: dict) -> dict:
    """Compute attacks.parquet for each non-empty split in d/out/cK."""
    import pyarrow.parquet as pq
    t0 = time.time()
    out_k = d / "out" / f"c{k}"
    splits = [s for s in ("test", "train") if (out_k / s / "episodes.json").exists()
              and len(json.loads((out_k / s / "episodes.json").read_text())) > 0]
    if not splits:
        return {"c": k, "empty": True}
    total_g = 0
    total_att = 0
    agg: Counter[str] = Counter()
    with tempfile.TemporaryDirectory(prefix=f"att_c{k}_", dir=d) as td:
        for sp in splits:
            ep_path = out_k / sp / "episodes.json"
            total_g += len(json.loads(ep_path.read_text()))
            part = f"{td}/{sp}.parquet"
            r = _run(["dotaparse.attacks", "games", str(ep_path), str(c), part], f"{d.name}/c{k}/{sp}", env)
            line = next(x for x in r.stdout.splitlines() if x.startswith("attacks games:"))
            for key, val in ast.literal_eval(line.split("; ", 1)[1]).items():
                if isinstance(val, (int, float)):
                    agg[key] += val
            _run(["dotaparse.attacks", "merge", str(ep_path), str(out_k / sp / "attacks.parquet"), part],
                 f"{d.name}/c{k}/{sp}", env)
            total_att += pq.read_metadata(out_k / sp / "attacks.parquet").num_rows
    if not total_att:
        raise RuntimeError(f"{d.name}/c{k}: no attacks rows for {total_g} episodes")
    return {"c": k, "G": total_g, "attacks_rows": total_att, "attacks_stats": dict(agg), "s": round(time.time() - t0, 1)}


def build_pack(d: Path, rel: str, recs: list, recipe: Recipe = Recipe()) -> dict:
    """A pack's games (raw parse files in d/raw) -> d/out/cK built Parquet chunks (including attacks.parquet)."""
    d = d.resolve()
    raw = d / "raw"; env = recipe.env()
    (raw / "manifest").write_text(json.dumps({"pack": rel or str(d), "games": recs}))
    r = _run(["dotaparse.datacheck", "pack", str(raw / "manifest"), str(raw), "--until", recipe.until], d.name, env)
    rows = [json.loads(x) for x in r.stdout.splitlines() if x.strip()]
    fail = {str(x["id"]): x["fail"] for x in rows if "id" in x and x["fail"]}
    packfail = [x for x in rows if "id" not in x and x.get("fail")]
    if packfail:
        raise RuntimeError(f"{d.name}: datacheck pack-level {packfail[0]}")
    (d / "excl").write_text("".join(f"{i}\n" for i in fail))
    games = [x for x in recs if str(x["id"]) not in fail]
    k_ = max(1, -(-len(games) // recipe.chunk)); outs = []; chunks = []
    for k in range(k_):
        c = d / "in" / f"c{k}"; c.mkdir(parents=True)
        ch = games[k::k_]
        (c / "manifest").write_text(json.dumps({"pack": f"{rel}/c{k}", "games": ch}))
        for x in ch:
            for s_ in SIDE:
                (c / f"{x['id']}{s_}").symlink_to(raw / f"{x['id']}{s_}")
        r = _run(["dotaparse.build", "build", str(d / "out" / f"c{k}"), str(c)], f"{d.name}/c{k}", env)
        outs += [x for x in r.stdout.splitlines() if x.startswith(("train:", "test:"))]
        chunks.append(_attacks_chunk(d, k, c, env))
    shutil.rmtree(d / "in", ignore_errors=True)
    return {"fail": fail, "until": recipe.until, "out": outs, "chunks": chunks}
