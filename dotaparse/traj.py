"""The track-stream tables of a conversion, reading built directories, and the conversion's meta.json and sidecars.

A conversion stores each episode's raw per-step tables (u units, m modifiers, a abilities, g globals, h standing order)
re-coded per track rather than as dense model arrays; dotabc decodes and expands them on the device. The coding is
specified in dotabc's docs/spec.md ("The track streams"); in short:

  - a table's rows are grouped into tracks: units by (episode, ent), modifiers by (episode, unit track, mod,
    occurrence), abilities by (episode, who, slot), the globals and the standing order by episode;
  - a track's steps are runs of consecutive steps;
  - each (track, column) is stored in the cheapest of four modes: constant, value events, step-delta events (counters,
    countdowns), int8 deltas with value escapes;
  - every stream is a flat fixed-width array over the episodes in order, with per-episode counts.

The standing order (the previous label's type, its move cell from this step's hero, the steps since it changed, the
attack target) is stored per step rather than derived by the reader, because its cell takes float64 atan2 / log at
sector edges. Everything else the model reads (slots, hero-relative features, previous-step deltas, the globals, the
modifier and ability tokens) is derived by dotabc.

Row order: a step's unit rows are stored in ent order (the slots' tie-break), a unit's modifiers in (mod, occurrence)
order; the model sums a slot's modifiers, so their order within the slot does not matter.

This module holds the tables' base columns (dotaparse.whole.TABLES adds the whole-game ones), the helpers that read a built directory and cut it into episode subsets,
and the conversion's meta.json `input` record and sidecar tables. The encoder itself is dotaparse.convert.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from dotaparse.consts import NGROUND

UCOLS = ("kind", "side", "x", "y", "z", "hp", "health", "seen", "fx", "fy", "act", "lage", "inc", "sp", "sx", "sy",
         "dmg", "spa", "apt", "proj", "rng", "rngb", "armor", "hlvl", "bdp")
MCOLS = ("rem", "st")
ACOLS = ("ab", "lvl", "ph", "cd", "mc", "ok", "ch", "hd", "ac", "au", "tg")
GCOLS = tuple(f"g{i}" for i in range(NGROUND)) + ("mana", "cd1", "cd2", "cd3", "learned")
HCOLS = ("la_t", "cell", "age", "tgt")  # la_t 0 no standing order, else 1 + its type; cell its move cell; age the steps since it changed
STREAMS = ("tk", "tn", "rs", "rl", "base", "mode", "ev", "d8")  # track keys, runs per track; run starts, run lengths; base, mode per (track, column); events; int8 deltas
CNT = ("tracks", "runs", "rows", "events", "d8")  # per-episode counts of a table, in this order
NSLOT, NA = 6, 12
DEN = (60, 255, 10, 100, 1000, "raze")  # the divisors of the reader's quotient tables ("raze": / 100 / RAZE_CD in float32)


def _i16(v: np.ndarray, what: str) -> np.ndarray:
    """v as int16; a value outside the int16 range raises ValueError (what names the table)."""
    if len(v) and (v.min() < -32768 or v.max() > 32767):
        raise ValueError(f"{what}: values outside int16 ({v.min()}, {v.max()})")
    return v.astype(np.int16)


def _hero_key(name: str) -> str:
    """obs.hero_key(name), or "" for a name it does not know."""
    from dotaparse.obs import hero_key
    try:
        return hero_key(name)
    except KeyError:
        return ""


_POOLS = {}  # (unused in this package)


# ---------------------------------------------------------------------------------------------------- built directories and meta.json

STEP_COUNTS = False  # no per-step count arrays beyond small_*.npz's NATS / NMPS / NATHS; recorded in meta.json input
# (dotabc requires False)
DIR_TABLES = ("units", "steps", "ground", "mods", "abil", "casts")
# the conversion's sidecar parquets (finish), and the two that are column subsets of a built table
SIDECARS = ("items", "item_labels", "kills", "vecs", "attacks", "clicks", "label_src", "cast_src", "labels_all", "mods_inst")
SRC_COLS = {"label_src": ("steps", ("ep", "step", "rk", "tc", "nu", "seq")),
            "cast_src": ("casts", ("ep", "step", "dt", "ty", "tgt", "tc", "seq", "nu", "temp", "tpx", "tpy"))}


def read_dir(d: str | Path) -> dict:
    """Read one built directory's tables.

    Args:
        d: a built directory (episodes.json, units / steps / ground / mods / abil / casts .parquet).

    Returns:
        stepdata.read's dict ({"episodes": [...], "units": {col: array}, "steps": ..., "ground": ...}) plus "mods",
        "abil" and "casts" ({col: array}) for the files that exist.
    """
    import pyarrow.parquet as pq
    from dotaparse.stepdata import read
    d = Path(d); D = read(d)
    for n in ("mods", "abil", "casts"):
        if (d / f"{n}.parquet").exists():
            t = pq.read_table(d / f"{n}.parquet"); D[n] = {c: t.column(c).to_numpy() for c in t.column_names}
    return D


def episode_rows(D: dict) -> dict:
    """Index every table of D by episode.

    Args:
        D: a directory's tables (read_dir's dict).

    Returns:
        {table: (o, lo, hi)}: o [rows] int64 the rows ordered by episode (stable: file order within an episode), lo / hi
        [episodes] each episode's first and end positions in o.
    """
    n = len(D["episodes"]); out = {}
    for k in DIR_TABLES:
        if k in D:
            e = np.asarray(D[k]["ep"]).astype(np.int64); o = np.argsort(e, kind="stable"); e = e[o]
            out[k] = (o, np.searchsorted(e, np.arange(n)), np.searchsorted(e, np.arange(n), "right"))
    return out


def subset(D: dict, R: dict, ids: np.ndarray) -> dict:
    """Some episodes of D as their own dataset.

    Args:
        D: a directory's tables (read_dir's dict).
        R: episode_rows(D).
        ids: [n] int, the episodes to keep, in the order they get.

    Returns:
        A dict like D with episodes renumbered 0..n-1 (episode records with the new "ep"), each table's rows in file
        order within an episode.
    """
    S = {"episodes": [{**D["episodes"][i], "ep": k} for k, i in enumerate(ids)]}
    for k, (o, lo, hi) in R.items():
        r = np.concatenate([o[lo[i]:hi[i]] for i in ids]) if len(ids) else np.zeros(0, np.int64)
        epn = np.repeat(np.arange(len(ids)), hi[ids] - lo[ids])
        S[k] = {c: (epn.astype(np.asarray(v).dtype) if c == "ep" else np.asarray(v)[r]) for c, v in D[k].items()}
    return S


def input_meta(dirs, self_mask, history: str) -> dict:
    """The `input` record of a conversion's meta.json: what its arrays depend on (dotabc's docs/spec.md, "meta.json").

    The record holds the source directories' episodes.json md5s (not their paths), the id vocabularies' hash, the
    settings, the layout flags dotabc checks and the producer (producer(): this package's commit and version; a merge
    keeps it and refuses shards of different producers). mod_keep and kv_md5 are null here: the conversion stores every
    modifier name and no static KV value, and dotabc applies the modifier subset and the per-build KV values at load
    time. src_md5 (the md5s of this package's deriving sources) is informational.

    Args:
        dirs: the built directories, in conversion order.
        self_mask: an optional sequence of floats recorded as is (None: null).
        history: the standing-order mode ("events").

    Returns:
        The `input` dict.

    Raises:
        ValueError: a directory's vocab.json is not this package's vocabularies (vocab.check_dir).
    """
    import hashlib
    from dotaparse import vocab
    from dotaparse import expand
    from dotaparse import tokens
    md5 = lambda b: hashlib.md5(b).hexdigest(); here = Path(__file__).resolve().parent
    for d in dirs:
        vocab.check_dir(d)
    return {"episodes_md5": [md5((Path(d) / "episodes.json").read_bytes()) for d in dirs], "vocab": vocab.vocab_hash(),
            "history": history, "self_mask": None if self_mask is None else [float(v) for v in self_mask],
            "mod_keep": None if tokens.KEEP is None else sorted(int(v) for v in tokens.KEEP), "mod_kinds": list(tokens.KINDS), "mod_kind_md5": md5(tokens.KIND.tobytes()),
            "kv_md5": None if tokens.KV is None else md5(json.dumps(tokens.KV, sort_keys=True).encode()), "kv_device": tokens.KV_DEVICE, "a_cols": tokens.a_cols(),
            "RNGB": expand.RNGB, "HLVL": expand.HLVL, "THEM_R": expand.THEM_R, "STEP_COUNTS": STEP_COUNTS,
            "src_md5": {f.name: md5(f.read_bytes()) for f in (here / "expand.py", here / "tokens.py", here / "consts.py", here / "traj.py")},
            "producer": producer()}


def producer() -> dict:
    """The code that wrote a conversion (meta.json input "producer"): this package's name, commit, version and whether
    its checkout had changes.

    commit is $DOTAPARSE_COMMIT when set (code shipped without its .git, e.g. a `git archive` of that commit: dirty
    false), else the commit of the git checkout this package sits in (its top level holding dotaparse/), dirty when
    `git status --porcelain` lists anything, else "unknown" (dirty true: the code is not known to be a commit's).
    version is pyproject.toml's beside the package, else the installed distribution's, else "unknown".
    """
    import os
    import subprocess
    root = Path(__file__).resolve().parent.parent
    version = "unknown"
    try:
        import tomllib
        version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    except (OSError, KeyError, ValueError):
        try:
            from importlib.metadata import version as dist_version
            version = dist_version("dotaparse")
        except Exception:
            pass
    commit, dirty = os.environ.get("DOTAPARSE_COMMIT", "").strip(), False
    if not commit:
        git = lambda *a: subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True, timeout=30)
        try:
            top = git("rev-parse", "--show-toplevel")
            head = git("rev-parse", "--verify", "HEAD^{commit}")
            if top.returncode or head.returncode or Path(top.stdout.strip()).resolve() != root:
                raise OSError("not a git checkout of this package")
            st = git("status", "--porcelain")
            if st.returncode:
                raise OSError("git status failed")
            commit, dirty = head.stdout.strip(), bool(st.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            commit, dirty = "unknown", True
    return {"name": "dotaparse", "commit": commit, "version": version, "dirty": dirty}


def finish(out: str | Path, dirs) -> None:
    """Add the sidecar tables and meta.json's "dirs" to a written conversion (convert.convert calls it last).

    Each sidecar parquet (dotabc's docs/spec.md, "Sidecar parquets") is copied when every directory has it: the
    directories' tables concatenated in order, their `ep` renumbered as the conversion's episodes.json:

      items.parquet, item_labels.parquet  our hero's inventory spans and item-use labels
      kills.parquet                       lane-creep deaths (dotaparse.build)
      vecs.parquet                        vector-targeted casts (dotaparse.build)
      attacks.parquet                     who attacks whom (dotaparse.attacks)
      clicks.parquet                      every hero click and its fate (dotaparse.build)
      labels_all.parquet                  every hero click's resolved label and the inserted labels (dotaparse.build)
      mods_inst.parquet                   each modifier instance on the unit rows (dotaparse.build)
      label_src.parquet                   steps.parquet's ep, step and label source columns (rk, tc, nu, seq)
      cast_src.parquet                    casts.parquet's ep, step, dt, ty, tgt and source columns (tc, seq, nu,
                                          temp, tpx, tpy)

    The last two are column subsets of the built tables, written only when the built tables have the columns. None of
    the three feeds the encoded streams.

    Args:
        out: the conversion directory (its fi.npy and meta.json written).
        dirs: the built directories it was converted from, in order.
    """
    import pyarrow as pa, pyarrow.compute as pc, pyarrow.parquet as pq
    out = Path(out); fi = np.load(out / "fi.npy")
    for nm in SIDECARS:
        src, keep = SRC_COLS.get(nm, (nm, None))
        if all((Path(d) / f"{src}.parquet").exists() for d in dirs) and (
                keep is None or all(set(keep) <= set(pq.read_schema(Path(d) / f"{src}.parquet").names) for d in dirs)):
            ts = []
            for k, d in enumerate(dirs):
                t = pq.read_table(Path(d) / f"{src}.parquet", columns=list(keep) if keep else None); j = t.column_names.index("ep")
                ts.append(t.set_column(j, "ep", pc.add(t.column(j), pa.scalar(int((fi < k).sum()), t.schema.field(j).type))))
            pq.write_table(pa.concat_tables(ts), out / f"{nm}.parquet")
    m = json.loads((out / "meta.json").read_text()); m["dirs"] = [str(Path(d)) for d in dirs]
    (out / "meta.json").write_text(json.dumps(m, indent=1))
