"""One pack of parsed games -> built directories and conversion shards (datacheck, build, convert shard, attacks).

A pack is a directory of raw parse files (ID.jsonl, ID.items.jsonl, ID.abil.jsonl per game, see docs/raw-format.md)
plus the games' records. build_pack runs, each step in its own Python process (a build's peak memory is returned to the
system when the step ends):

1. datacheck on every game; the games that fail a check are left out and listed in the result's "fail";
2. the kept games in chunks of `chunk` (game i of the chunk count k goes to chunk i % k), each chunk built into
   out/cK (dotaparse.build: train/ and test/ directories, see docs/built-tables.md);
3. each chunk converted into the shard out7/cK (dotaparse.convert shard; ep_meta from the chunk's manifest), then its
   attack labels (dotaparse.attacks games + merge -> out7/cK/attacks.parquet).

The shards of all packs are merged later with `python -m dotaparse.convert merge`.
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
from dataclasses import dataclass
from pathlib import Path

SIDE = (".jsonl", ".items.jsonl", ".abil.jsonl")  # a game's raw parse files: lane, items sidecar, abilities sidecar


@dataclass(frozen=True)
class Recipe:
    """The builder settings (environment of the build steps). The defaults are the settings the published data uses."""
    until: str = "360"        # seconds of game read by datacheck and the build
    towers: str = "1"         # the mid tier 1 and 2 towers as unit rows
    horn: str = "1"           # episodes start at the horn (the game clock's zero)
    v6: str = "1"             # the whole-game build the conversion reads
    min_share: str = "0"      # (lane windows only; unused by the whole-game build)
    clean: str = "all"        # the label-cleaning rules (dotaparse.clean_labels)
    chunk: int = 10           # games per built chunk / shard

    def env(self) -> dict[str, str]:
        """os.environ plus these settings, for the build steps' processes."""
        return {**os.environ, "DOTAPARSE_UNTIL": self.until, "DOTAPARSE_TOWERS": self.towers, "DOTAPARSE_HORN": self.horn,
                "DOTAPARSE_V6": self.v6, "DOTAPARSE_MIN_SHARE": self.min_share, "DOTAPARSE_CLEAN": self.clean}


def _run(args: list[str], what: str, env: dict | None = None) -> subprocess.CompletedProcess:
    """Run python -m dotaparse.<args> and return the completed process (stdout captured).

    Raises:
        RuntimeError: a non-zero exit, with the stderr's tail; `what` names the pack or chunk.
    """
    r = subprocess.run([sys.executable, "-m", *args], capture_output=True, text=True, env=env)
    if r.returncode != 0:
        raise RuntimeError(f"{what}: {args[0]} rc {r.returncode}: {r.stderr[-800:]}")
    return r


def build_pack(d: Path, rel: str, recs: list, recipe: Recipe = Recipe()) -> dict:
    """A pack's games (raw parse files in d/raw) -> d/out/cK built chunks and d/out7/cK shards.

    Args:
        d: the pack's work directory; d/raw holds the raw files of every game in recs.
        rel: the pack's name, the prefix of its shards' directory names (rel/cK/train, rel/cK/test).
        recs: the games' records (dicts with at least "id" and "build", the game's server build).
        recipe: the builder settings.

    Returns:
        {"fail": {game id: [failed checks]}, "towers", "until", "out": the build's per-split summary lines,
         "shard7": one dict per chunk (games, label table row counts, attack-match stats)}.

    Raises:
        RuntimeError: a step's process failed, or datacheck reported a pack-level failure (duplicate, missing or extra
            files).
    """
    d = d.resolve()  # the chunk inputs are symlinks into d/raw
    raw = d / "raw"; env = recipe.env()
    (raw / "manifest").write_text(json.dumps({"pack": rel or str(d), "games": recs}))
    r = _run(["dotaparse.datacheck", "pack", str(raw / "manifest"), str(raw), "--until", recipe.until], d.name, env)
    rows = [json.loads(x) for x in r.stdout.splitlines() if x.strip()]
    fail = {str(x["id"]): x["fail"] for x in rows if "id" in x and x["fail"]}
    packfail = [x for x in rows if "id" not in x and x.get("fail")]
    if packfail:  # a pack-level failure (duplicate / missing / extra files) is a bug upstream, not a bad game
        raise RuntimeError(f"{d.name}: datacheck pack-level {packfail[0]}")
    (d / "excl").write_text("".join(f"{i}\n" for i in fail))
    games = [x for x in recs if str(x["id"]) not in fail]
    k_ = max(1, -(-len(games) // recipe.chunk)); outs = []; shards = []
    for k in range(k_):
        c = d / "in" / f"c{k}"; c.mkdir(parents=True)
        ch = games[k::k_]
        (c / "manifest").write_text(json.dumps({"pack": f"{rel}/c{k}", "games": ch}))
        for x in ch:
            for s_ in SIDE:
                (c / f"{x['id']}{s_}").symlink_to(raw / f"{x['id']}{s_}")
        r = _run(["dotaparse.build", "build", str(d / "out" / f"c{k}"), str(c)], f"{d.name}/c{k}", env)
        outs += [x for x in r.stdout.splitlines() if x.startswith(("train:", "test:"))]
        shards.append(shard7(d, k, c, f"{rel}/c{k}", env))
    shutil.rmtree(d / "in", ignore_errors=True)
    return {"fail": fail, "towers": recipe.towers, "until": recipe.until, "out": outs, "shard7": shards}


def shard7(d: Path, k: int, c: Path, prefix: str, env: dict) -> dict:
    """Chunk k's built directory d/out/cK -> the conversion shard d/out7/cK and its attacks.parquet.

    Args:
        d: the pack's work directory.
        k: the chunk index.
        c: the chunk's input directory (its manifest and raw files).
        prefix: the shard's directory prefix (its dirs.txt lists prefix/test, prefix/train).
        env: the build steps' environment.

    Returns:
        {"c": k, "G": games, "rows": row counts of kills / vecs / attacks / items, "attacks_stats": attack-match
        counts, "s": seconds}, or {"c": k, "empty": True} when the build kept no game of the chunk.

    Raises:
        RuntimeError: a step's process failed, or the shard got no attacks rows.
    """
    s = d / "out7" / f"c{k}"; s.parent.mkdir(parents=True, exist_ok=True); t0 = time.time()
    with tempfile.TemporaryDirectory(prefix=f"s7c{k}_", dir=d) as td:
        subprocess.run(["tar", "-C", str(d / "out" / f"c{k}"), "-cf", f"{td}/c.tar", "."], check=True)
        _run(["dotaparse.convert", "shard", "--out", str(s), "--tmp", td, "--manifest", str(c / "manifest"), f"{prefix}={td}/c.tar"],
             f"{d.name}/c{k}", env)
        if (s / "empty").exists():  # every game of the chunk skipped by the build: an empty shard, the merge skips it
            return {"c": k, "empty": True}
        st = {}
        for cmd in (["games", str(s / "episodes.json"), str(c), f"{td}/a.parquet"],
                    ["merge", str(s / "episodes.json"), str(s / "attacks.parquet"), f"{td}/a.parquet"]):
            r = _run(["dotaparse.attacks", *cmd], f"{d.name}/c{k}", env)
            if cmd[0] == "games":
                line = next(x for x in r.stdout.splitlines() if x.startswith("attacks games:"))
                st = ast.literal_eval(line.split("; ", 1)[1])
    import pyarrow.parquet as pq
    m = json.loads((s / "meta.json").read_text())
    rows = {nm: pq.read_metadata(s / f"{nm}.parquet").num_rows if (s / f"{nm}.parquet").exists() else None
            for nm in ("kills", "vecs", "attacks", "items")}
    if not rows["attacks"]:
        raise RuntimeError(f"{d.name}/c{k}: no attacks rows for {m['G']} games")
    return {"c": k, "G": m["G"], "rows": rows, "attacks_stats": st, "s": round(time.time() - t0, 1)}
