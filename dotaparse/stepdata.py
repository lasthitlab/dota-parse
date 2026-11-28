"""The base layout of the step tables, the label rule, and reading the tables back.

dotaparse.build writes a dataset as a directory of parquet files (zstd, small integer columns), one episode being one
window of one hero's game sampled every STEP seconds. This module defines the columns every dataset shares (build adds
its own after them: dotaparse.obs.EXTRA_COLS and STAT_COLS on units, the world-frame columns, a label mask), the rule
that turns cleaned orders into step labels (step_rows), and read(), which loads a directory back.

  units.parquet   a row per unit per step: ep (episode index), step, ent (entity index; -1 our hero, -2 their hero),
                  kind (0 our hero, 1 their hero, 2 melee, 3 ranged, 4 siege creep; build adds 5 tower and 6 rune
                  spot), side (0 us, 1 them), x y z (lane frame, world units: +x toward their tower, +y to the left;
                  z the height), hp (health fraction x 255), health (raw health, creeps and towers only), tgt (the
                  attack target; always -1 in tables built from replays, which do not network attack targets), seen
                  (a hero: visible to the other team; other rows 1), fx fy (facing in the lane frame x 100)
  steps.parquet   a row per step that has a label (the rest are no-ops): ep, step, type (1 move, 2 attack, 3 hold,
                  4 cast, 5 stop; move_to and attack_move count as move), tgt (an attack's target entity index, -2
                  their hero, -1 unresolved; a cast's raze index 0-2, -1 another ability), px py (a move's
                  destination, lane frame), n (the orders in the step)
  ground.parquet  a row per step: ep, step, g0..g31 (the ground height at 16 directions x 200 and 400 units around
                  our hero), then RAZE_COLS
  episodes.json   one record per episode

Two orders in one step: the later one is the step's label, because it is what stands after the step. Moving it to the
next step instead put 22% of aligned attack labels a frame after their click. What the network sees at a step (positions
relative to our hero, changes since the previous step) is derived at load time, not stored.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterator

import numpy as np

from dotaparse.consts import NRAZE, RAZE_CD

STEP = 0.1  # s between steps
KIND = {"m": 2, "r": 3, "s": 4}
TYPE = {"move": 1, "move_to": 1, "attack_move": 1, "attack": 2, "hold": 3, "cast": 4, "cast_pos": 4, "cast_target": 4, "stop": 5}
# What became of a hero click (clicks.parquet fate): its step's label, replaced by a later click in the same step, a
# repeat of the hero's previous attack (dropped), a wind-up repeat of a cast (dropped), dropped by the label cleaning's
# rep rule, an order type with no label, a move without a destination, at or past the episode's end, before the
# episode's start (the pre-horn part), or before the replay's first frame of the window.
FATE = {"label": 0, "overwritten": 1, "attack_rep": 2, "windup": 3, "clean_rep": 4, "no_type": 5, "no_pos": 6,
        "outside": 7, "pre_window": 8, "no_frame": 9,
        "inserted": 10}  # (labels_all.parquet only: an attack label the cleaning inserted, not a click)
UNIT_COLS = ("ep", "step", "ent", "kind", "side", "x", "y", "z", "hp", "health", "tgt", "seen", "fx", "fy")
NGROUND = 32  # the ground around our hero: 16 directions x (200, 400)
GROUND_COLS = ("ep", "step") + tuple(f"g{i}" for i in range(NGROUND))
STEP_COLS = ("ep", "step", "type", "tgt", "px", "py", "n")  # a cast's tgt: its raze (0-2, consts.RAZE_NAMES), -1 another
RAZE_COLS = ("mana", "cd1", "cd2", "cd3", "learned")  # ground.parquet's, after GROUND_COLS: our mana, each Shadow Fiend
# raze's cooldown left in 0.01 s, razes learnt. Legacy columns kept for the layout (consts.RAZE's globals; 0 for other heroes)


def schemas():
    """The parquet schemas of the base columns.

    Returns:
        (units, steps, ground) pyarrow schemas: UNIT_COLS, STEP_COLS and GROUND_COLS with their integer types.
    """
    import pyarrow as pa
    u = pa.schema([("ep", pa.int32()), ("step", pa.uint16()), ("ent", pa.int16()), ("kind", pa.uint8()), ("side", pa.uint8()),
                   ("x", pa.int16()), ("y", pa.int16()), ("z", pa.int16()), ("hp", pa.uint8()), ("health", pa.uint16()),
                   ("tgt", pa.int16()), ("seen", pa.uint8()), ("fx", pa.int8()), ("fy", pa.int8())])
    g = pa.schema([("ep", pa.int32()), ("step", pa.uint16())] + [(f"g{i}", pa.int16()) for i in range(NGROUND)])
    s = pa.schema([("ep", pa.int32()), ("step", pa.uint16()), ("type", pa.uint8()), ("tgt", pa.int16()), ("px", pa.int16()),
                   ("py", pa.int16()), ("n", pa.uint8())])
    return u, s, g


def i16(v: float) -> int:
    """v rounded and clipped to the int16 range."""
    return max(-32768, min(32767, int(round(v))))


VIEW = 1600  # the bot's view: lane creeps within this distance of our hero, of those the units our team's vision shows


def step_rows(ep: int, trace: dict[str, Any], orders: list[dict[str, Any]], n_steps: int, mask: bool = False,
              src: bool = False, fate: dict | None = None) -> Iterator[tuple]:
    """The steps.parquet rows of one episode: the cleaned orders at their steps.

    An order goes to step round(dt / STEP); of several in one step the latest is the label and n counts them. Orders at
    or past n_steps, of a type not in TYPE, or moves without a destination (a move to a unit whose position the window
    does not have) are dropped.

    Args:
        ep: the episode index.
        trace: {"frames": [{"creeps": [{"ent", "ref"}]}]}, used to resolve an attack target given by creep "ref".
        orders: the cleaned orders (dicts with "dt", "order" and optionally "pos", "target_ent", "target", "raze",
            "lm"), in any order.
        n_steps: the episode's steps.
        mask: add a last column lm, the label order's "lm" (dotaparse.clean_labels: 1 means no type, cell or target
            loss).
        src: add the label order's source columns (rk, tc, nu, seq) after lm (build sets them on every order).
        fate: when given, filled with cid -> FATE code for every order carrying a "cid" (label, overwritten,
            outside, no_type, no_pos).

    Yields:
        (ep, step, type, tgt, px, py, n) tuples in step order, plus (lm,) when mask is set, plus (rk, tc, nu, seq)
        when src is set.
    """
    frames = trace["frames"]
    at = lambda step: frames[min(len(frames) - 1, step)]
    taken: dict[int, tuple] = {}
    per_step: dict[int, int] = {}
    won: dict[int, Any] = {}  # step -> the cid of its label order
    f_ = fate if fate is not None else {}
    for o in sorted(({**o, "n": 1} for o in orders), key=lambda o: o["dt"]):
        cid = o.get("cid")
        step = int(round(o["dt"] / STEP))
        if step >= n_steps:
            if cid is not None:
                f_[cid] = FATE["outside"]
            continue
        ty = TYPE.get(o["order"])
        if ty is None:
            if cid is not None:
                f_[cid] = FATE["no_type"]
            continue
        tgt, px, py = -1, 0, 0
        if ty == 2:
            f = at(step)
            if "target_ent" in o:
                tgt = i16(o["target_ent"])
            elif o.get("target") == "h":
                tgt = -2
            else:
                ref = str(o.get("target"))
                tgt = next((i16(c["ent"]) for c in f["creeps"] if str(c.get("ref")) == ref), -1)
        if ty == 1:
            if not o.get("pos"):
                if cid is not None:
                    f_[cid] = FATE["no_pos"]
                continue
            px, py = i16(o["pos"][0]), i16(o["pos"][1])
        if ty == 4:
            tgt = int(o.get("raze", -1))
        per_step[step] = per_step.get(step, 0) + 1
        prev = won.get(step)
        if prev is not None:
            f_[prev] = FATE["overwritten"]
        won[step] = cid
        if cid is not None:
            f_[cid] = FATE["label"]
        taken[step] = (ty, tgt, px, py, per_step[step], int(o.get("lm", 0)),  # sorted by time: a step's later order replaces its earlier
                       (o.get("rk", 0), o.get("tc", 0), o.get("nu", 0), o.get("seq", 0)))
    for step in sorted(taken):
        ty, tgt, px, py, n, lm, sc = taken[step]
        yield (ep, step, ty, tgt, px, py, min(255, n)) + ((lm,) if mask else ()) + (sc if src else ())


def read(out: Path) -> dict[str, Any]:
    """Load a dataset directory.

    Args:
        out: the directory with episodes.json, units.parquet, steps.parquet and optionally ground.parquet.

    Returns:
        {"episodes": [records], "units": {col: numpy array}, "steps": {col: list}} and, when present,
        "ground": {col: numpy array}. Units without facing columns get fx = fy = 0 (int8).
    """
    import pyarrow.parquet as pq
    out = Path(out)
    cols = lambda t: {c: t.column(c).to_numpy() for c in t.column_names}  # numpy columns: a units table can have tens of millions of rows
    d = {"episodes": json.loads((out / "episodes.json").read_text()),
         "units": cols(pq.read_table(out / "units.parquet")), "steps": pq.read_table(out / "steps.parquet").to_pydict()}
    if (out / "ground.parquet").exists():
        d["ground"] = cols(pq.read_table(out / "ground.parquet"))
    n = len(d["units"]["ep"])
    for c in ("fx", "fy"):  # older datasets: no facing
        d["units"].setdefault(c, np.zeros(n, np.int8))
    return d


def raze_globals(Gr) -> np.ndarray:
    """The ground table's RAZE_COLS as the legacy raze globals (consts.RAZE), as build and expand use them.

    Args:
        Gr: the ground table's columns (a mapping with cd1..cd3, mana and learned).

    Returns:
        float32 [n, NRAZE + 2]: each raze's cooldown left / RAZE_CD, mana / 1000, learned.
    """
    cd = np.column_stack([np.asarray(Gr[f"cd{k + 1}"], np.float32) / 100 / RAZE_CD for k in range(NRAZE)])
    return np.column_stack([cd, np.asarray(Gr["mana"], np.float32) / 1000, np.asarray(Gr["learned"], np.float32)])
