"""The whole-game layout: one episode per (match, side), stored as blocks of track streams.

A whole-game built directory (dotaparse.build) holds one episode per game seen from one side. The conversion cuts each
game into blocks and stores every block as an episode of the track streams (dotaparse.traj), so a reader can decode a
crop of a game from the few blocks that cover it, never the whole game densely. dotabc reads the result; blocks and
crops are specified in its docs/spec.md ("Blocks, crops and the split").

Blocks: a game's blocks start at starts(e): 0, then the crop grid d + LOSS j, with d = offset(e) a fixed draw in
[0, LOSS) from the match and side (so every training run sees the same crops). Block k holds the game steps
[start_k - 1, start_k+1) (block 0 from 0): its local step 0 repeats the last step of the block before. That step is not
a token; it only supplies the previous-step values of the delta features. A block has at most BLOCK + 1 steps.

Per game rather than per block: the standing order (computed over the whole game, in both frames: h's HCOLS in the
lane frame, w* in the world frame) and the labels and per-step counts (SMALL, in small_lane.npz / small_world.npz).

This module has the layout (TABLES, SMALL), the block cut (offset, starts, blocks), the world-frame view of a
directory's tables, and the meta.json additions; dotaparse.convert does the encoding.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np

from dotaparse.traj import ACOLS, GCOLS, HCOLS, MCOLS, UCOLS

BLOCK = 300  # a block's steps (plus the leading repeated step)
LOSS = 300   # a crop's loss steps
LAYOUT_VERSION = 2  # the stored layout's version (meta.json input "layout_version"; 2: ground.parquet's mana alone)
WHOLE_UCOLS = ("wx", "wy", "wfx", "wfy", "wsx", "wsy", "fog", "vh", "vmh", "vm", "vmm", "vhr", "vmr", "rst", "rty", "rsn")  # build.WHOLE_UCOLS
# table -> (key columns, value columns): u the units with the world-frame / fog / vitals / rune columns, m the modifiers
# (key ut: their unit's track index in the episode, -1 none), a the abilities, g the globals with the world ground
# ring, the time of day and their hero alive, h both frames' standing order
TABLES = {"u": (("ent",), UCOLS + WHOLE_UCOLS), "m": (("ut", "mod"), MCOLS), "a": (("who", "slot"), ACOLS),
          "g": ((), GCOLS + tuple(f"w{i}" for i in range(32)) + ("tod", "alive")),
          "h": ((), HCOLS + tuple("w" + c for c in HCOLS))}
# small_lane.npz / small_world.npz, per game [G, Tg]: M Yt Yg Yc V cp Ys Yu Yq, then the per-step token counts NATS NMPS NATHS
SMALL = ("M", "Yt", "Yg", "Yc", "V", "cp", "Ys", "Yu", "Yq", "NATS", "NMPS", "NATHS")


def world(D: dict) -> dict:
    """D's world-frame view.

    Args:
        D: a whole-game directory's tables (traj.read_dir's dict).

    Returns:
        A shallow copy of D whose units' x, y, fx, fy, sx, sy, ground ring g0..g31 and click points px, py (steps and
        casts) are the w* columns' values.
    """
    W = dict(D)
    W["units"] = {**D["units"], **{c: D["units"]["w" + c] for c in ("x", "y", "fx", "fy", "sx", "sy")}}
    W["ground"] = {**D["ground"], **{f"g{i}": D["ground"][f"w{i}"] for i in range(32)}}
    W["steps"] = {**D["steps"], "px": D["steps"]["wpx"], "py": D["steps"]["wpy"]}
    if "casts" in D:
        W["casts"] = {**D["casts"], "px": D["casts"]["wpx"], "py": D["casts"]["wpy"]}
    return W


def offset(e: dict) -> int:
    """A game's crop grid offset.

    Args:
        e: the game's episodes.json record (uses `match` and `pov`).

    Returns:
        md5("{match}:{pov}") mod LOSS, in [0, LOSS): fixed by the match and side.
    """
    return int(hashlib.md5(f"{e['match']}:{e['pov']}".encode()).hexdigest(), 16) % LOSS


def starts(e: dict) -> np.ndarray:
    """A game's block starts.

    Args:
        e: the game's episodes.json record (uses `match`, `pov`, `steps`).

    Returns:
        [blocks] int64, sorted: 0, then offset(e) + BLOCK j below the game's steps. A crop's loss window is then whole
        blocks, so no block is decoded for a few of its steps.
    """
    return np.unique(np.r_[0, np.arange(offset(e), e["steps"], BLOCK)])


def blocks(D: dict) -> tuple[dict, list]:
    """Cut a chunk's games into blocks.

    Args:
        D: the chunk's tables: "episodes" and tables of columns with "ep" and "step" (others are dropped).

    Returns:
        (Db, bi). Db: the blocks as episodes of at most BLOCK + 1 steps, each table's rows re-keyed to (block, local
        step) and sorted by them; a row on the step before a block's start (not block 0) is also copied as that
        block's step 0. Db["episodes"] has one record per block (the game's, with "ep" the block index and "block" k).
        bi: per game, (first block, number of blocks).
    """
    B = [starts(e) for e in D["episodes"]]; nb = np.array([len(b) for b in B]); first = np.cumsum(nb) - nb
    out = {"episodes": [{**e, "ep": int(first[g] + k), "block": k} for g, e in enumerate(D["episodes"]) for k in range(nb[g])]}
    for t, tb in D.items():
        if t == "episodes" or not isinstance(tb, dict) or "step" not in tb:
            continue
        ep, st = np.asarray(tb["ep"]).astype(np.int64), np.asarray(tb["step"]).astype(np.int64)
        k = np.zeros(len(st), np.int64); nxt = np.full(len(st), -1, np.int64)
        for g, b in enumerate(B):
            m = ep == g; k[m] = np.searchsorted(b, st[m], "right") - 1
            nxt[m] = np.r_[b, -1][k[m] + 1]
        dup = st == nxt - 1  # (also the next block's step 0)
        r = np.r_[np.arange(len(st)), np.flatnonzero(dup)]; kb = np.r_[k, k[dup] + 1]
        b0 = np.concatenate([b for b in B])[first[ep[r]] + kb]
        loc = st[r] - np.where(b0 > 0, b0 - 1, 0)
        o = np.lexsort((loc, first[ep[r]] + kb))
        out[t] = {c: np.asarray(v)[r[o]] for c, v in tb.items()}
        out[t]["ep"] = (first[ep[r]] + kb)[o].astype(np.asarray(tb["ep"]).dtype); out[t]["step"] = loc[o].astype(np.asarray(tb["step"]).dtype)
    return out, list(zip(first.tolist(), nb.tolist()))


def hist_join(hl, hw) -> dict:
    """The two frames' standing-order rows as one table.

    Args:
        hl, hw: the lane and world frame's rows (convert.small_game's H: ep, step, then the HCOLS columns), over the
            same valid steps.

    Returns:
        {"ep", "step", *HCOLS, *("w" + c for c in HCOLS)}: arrays [rows].
    """
    assert all(np.array_equal(a, b) for a, b in zip(hl[:2], hw[:2])), "whole: the frames' valid steps differ"
    return {"ep": hl[0], "step": hl[1], **dict(zip(HCOLS, hl[2:])), **{"w" + c: v for c, v in zip(HCOLS, hw[2:])}}


def whole_meta(meta: dict) -> dict:
    """traj.input_meta's record plus the layout version ("layout_version") and whole_md5, this file's md5 (informational)."""
    return {**meta, "layout_version": LAYOUT_VERSION, "whole_md5": hashlib.md5(Path(__file__).read_bytes()).hexdigest()}
