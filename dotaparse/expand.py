"""A built directory's sparse tables, sorted and indexed for the conversion's label pass.

Sparse holds the units, steps and ground tables of a dataset (dotaparse.stepdata's units, steps, ground) sorted by
(episode, step), with each episode's row range and lookup indices of the steps and ground rows. dotaparse.convert's
light_batch reads it to pick each step's unit slots and to build the labels and the standing order. The module also
fixes the input conventions the conversion records in meta.json (RNGB, HLVL, THEM_R) and the move-cell coding
(cells).
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from dotaparse.stepdata import NGROUND, read
from dotaparse.consts import MAXU, NDIR, NF, RADII
NO_ENT = -32768  # Sparse.last_ent of an empty slot
RNGB = True  # units' rng is the total attack range: the stored base range plus rngb (meta.json input "RNGB")
THEM_R = 1600  # their hero gets a slot only within this 2D distance of ours: a bot sees it through
# GetNearbyHeroes, whose radius is capped at 1600, so replay inputs match what a bot can read (0: no cap)
TOWER1_DMG_MAX = 131  # a tower with attack damage at most this is tier 1 (90; tier 2 172): no backdoor protection
HLVL = True  # units' hlvl / bdp feed unit features 36 / 37 (absent columns read 0; meta.json input "HLVL")
LABEL_MASKED = -2  # Yg of a step whose label is masked (the steps' lm column, set by dotaparse.clean_labels):
# no type / cell / target loss; Yc is -1 there. The step still counts for the standing order.


def cells(dx: np.ndarray, dy: np.ndarray) -> np.ndarray:
    """The move cells of offsets from our hero.

    Args:
        dx, dy: [n] float, the target point minus our hero's position.

    Returns:
        [n] int64: direction * len(RADII) + radius, the direction the nearest of NDIR sectors (0 along +x,
        counter-clockwise) and the radius the nearest of RADII in log distance (distance at least 1).
    """
    d = np.rint(np.arctan2(dy, dx) / (2 * math.pi / NDIR)).astype(np.int64) % NDIR
    r = np.abs(np.log(RADII[None, :] / np.maximum(np.hypot(dx, dy), 1.0)[:, None])).argmin(1)
    return d * len(RADII) + r


def index(keys: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """A lookup table over keys, built once for a fixed table.

    Args:
        keys: [n] int keys.

    Returns:
        (k, rev): k the distinct keys sorted, rev [len(k)] the index of each one's last occurrence (as a dict filled
        in order would keep).
    """
    rev = len(keys) - 1 - np.unique(keys[::-1], return_index=True)[1]
    return keys[rev], rev  # np.unique's values come sorted


def lookup(keys, query: np.ndarray) -> np.ndarray:
    """Each query's index among keys.

    Args:
        keys: [n] int keys, or index(keys).
        query: [m] int keys to find.

    Returns:
        [m] int: the index of the last equal key, -1 when absent.
    """
    k, rev = keys if isinstance(keys, tuple) else index(keys)
    if not len(k):
        return np.full(len(query), -1)
    j = np.clip(np.searchsorted(k, query), 0, len(k) - 1)
    return np.where(k[j] == query, rev[j], -1)


class Sparse:
    """A dataset's units, steps and ground tables sorted by (ep, step) and indexed by episode.

    Attributes set here: E the episode records, T the longest episode's steps, U the units' columns sorted (ustart /
    uend [E] each episode's row range), S / S_key the steps' columns and their (ep, step) lookup index, gkey / gm the
    ground rows' index and ground ring [rows, NGROUND] float32, rz the raze globals (None without them), os [E] each
    episode's order_dt in steps. convert.light_batch also sets last_ent and last_hist.

    Args:
        D: the tables (stepdata.read's dict), or a built directory to read.
        history: the standing-order mode: "click" or "events".
    """

    def __init__(self, D, history: str = "click"):
        D = read(D) if isinstance(D, (str, Path)) else D
        self.history = history  # "click" or "events": how the standing order is derived (convert.light_batch)
        self.maxu, self.nf = MAXU, NF  # (whole.v6_sparse: consts.MAXU_V6, NF_V6)
        assert "act" in D["units"] and "dmg" in D["units"], "lane data with the attack stats"
        self.E = D["episodes"]
        self.T = max(e["steps"] for e in self.E)
        U = {c: np.asarray(v) for c, v in D["units"].items()}
        if RNGB and "rngb" in U:  # the range input is the total, as the bot's GetAttackRange reports it: rng (the
            U["rng"] = U["rng"].astype(np.int32) + U["rngb"]  # replay's base m_iAttackRange) + rngb (the bonus)
        o = np.lexsort((U["step"], U["ep"]))  # stable: a step's rows keep the file's order
        self.U = {c: v[o] for c, v in U.items()}
        n = len(self.E)
        self.ustart = np.searchsorted(self.U["ep"], np.arange(n)); self.uend = np.searchsorted(self.U["ep"], np.arange(n), "right")
        S = {c: np.asarray(v) for c, v in D["steps"].items()}
        self.S_key = index(S["ep"].astype(np.int64) * 65536 + S["step"]); self.S = S
        Gr = D.get("ground")
        self.gkey = index(np.asarray(Gr["ep"], np.int64) * 65536 + np.asarray(Gr["step"]) if Gr else np.zeros(0, np.int64))
        self.gm = np.column_stack([np.asarray(Gr[f"g{i}"], np.float32) for i in range(NGROUND)]) if Gr else np.zeros((0, NGROUND), np.float32)
        from dotaparse.stepdata import raze_globals  # the Shadow Fiend raze globals (stepdata.RAZE_COLS)
        self.rz = raze_globals(Gr) if Gr and "cd1" in Gr else None
        self.os = np.array([int(round(e["order_dt"] / 0.1)) for e in self.E])
