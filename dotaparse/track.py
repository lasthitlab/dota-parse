"""Lossless Track Store: Track-Delta observation streams (u, m, a, g) + sparse event Parquets.

A Track Store is the single lossless, compression-friendly, training-ready output of dota-parse:

  - Dense per-step observation tables (u units, m modifiers, a abilities, g globals) are cut into blocks of
    BLOCK = 300 steps (with a repeated leading boundary step for delta features) and coded as Track-Delta binary
    streams ({t}.{tk,tn,rs,rl,base,mode,ev,d8}.bin + {t}.cnt.npy), directly mmap-able and GPU-decodable.
  - Sparse lossless event tables (orders, swings, mods_inst, attacks, kills, items, item_labels, clicks, vecs) are
    stored beside them as Zstd-compressed Parquets with matching episode indices (ep).
  - episodes.json, blocks.npy, fi.npy, dirs.txt, meta.json, and done hold the episode metadata and layout index.

Downstream training code (e.g. BC label cleaning) computes only the label layer (small_*.npz + standing-order stream h)
from orders.parquet + swings.parquet + the decoded u/m/a streams, without ever re-parsing replays or re-encoding u/m/a/g.

Usage:
    python -m dotaparse.track merge --out OUT SHARD...
    python -m dotaparse.track info STORE
"""
from __future__ import annotations

import argparse
import functools
import gzip
import hashlib
import io
import json
import math
import os
import shutil
import subprocess
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from dotatables import maps as dt_maps
from dotatables.vocab import kv_set
from dotaparse import stepdata, vocab

BLOCK = 300
LOSS = 300
STORED_LAYOUT = 2
NGROUND = 32

UCOLS = ("kind", "side", "x", "y", "z", "hp", "health", "seen", "fx", "fy", "act", "lage", "inc", "sp", "sx", "sy",
         "dmg", "spa", "apt", "proj", "rng", "rngb", "armor", "hlvl", "bdp")
WHOLE_UCOLS = ("wx", "wy", "wfx", "wfy", "wsx", "wsy", "fog", "vh", "vmh", "vm", "vmm", "vhr", "vmr", "rst", "rty",
               "rsn")
MCOLS = ("rem", "st")
ACOLS = ("ab", "lvl", "ph", "cd", "mc", "ok", "ch", "hd", "ac", "au", "tg")
GCOLS = tuple(f"g{i}" for i in range(NGROUND)) + ("mana",)

OBS_TABLES = {
    "u": (("ent",), UCOLS + WHOLE_UCOLS),
    "m": (("ut", "mod"), MCOLS),
    "a": (("who", "slot"), ACOLS),
    "g": ((), GCOLS + tuple(f"w{i}" for i in range(NGROUND)) + ("tod", "alive")),
}
STREAMS = ("tk", "tn", "rs", "rl", "base", "mode", "ev", "d8")
CNT = ("tracks", "runs", "rows", "events", "d8")
TRAIN_PARQUETS = ("items", "item_labels", "kills", "vecs", "attacks", "orders", "swings")
DEBUG_PARQUETS = ("clicks", "mods_inst")
EVENT_PARQUETS = TRAIN_PARQUETS + DEBUG_PARQUETS
STARTUP_META_NAMES = (
    "meta.json", "labels_meta.json", "episodes.json", "blocks.npy", "fi.npy",
    "u.cnt.npy", "g.cnt.npy", "m.cnt.npy", "a.cnt.npy", "h.cnt.npy",
    "rune_codes_lane.npy", "rune_codes_world.npy", "items.parquet", "item_labels.parquet",
)


def _i16(v: np.ndarray, what: str) -> np.ndarray:
    if len(v) and (v.min() < -32768 or v.max() > 32767):
        raise ValueError(f"{what}: values outside int16 ({v.min()}, {v.max()})")
    return v.astype(np.int16)


def _i16_arr(a: np.ndarray) -> np.ndarray:
    return np.clip(np.rint(a), -32768, 32767).astype(np.int16)


# ---------------------------------------------------------------------------
# Block cutting & world->lane + static ground rings
# ---------------------------------------------------------------------------

def offset(e: dict[str, Any]) -> int:
    return int(hashlib.md5(f"{e['match']}:{e['pov']}".encode()).hexdigest(), 16) % LOSS


def grid(e: dict[str, Any]) -> int:
    return int(e["grid"]) if "grid" in e else offset(e)


def starts_of(e: dict[str, Any]) -> np.ndarray:
    return np.unique(np.r_[0, np.arange(grid(e), e["steps"], BLOCK)])


def blocks(D: dict[str, Any]) -> tuple[dict[str, Any], list[tuple[int, int]]]:
    """Cut episodes into blocks of at most BLOCK + 1 steps (local step 0 repeats previous block's last step)."""
    B = [starts_of(e) for e in D["episodes"]]
    nb = np.array([len(b) for b in B], np.int64)
    first = np.cumsum(nb) - nb
    out: dict[str, Any] = {
        "episodes": [
            {**e, "ep": int(first[g] + k), "block": k}
            for g, e in enumerate(D["episodes"])
            for k in range(nb[g])
        ]
    }
    b_concat = np.concatenate(B) if B else np.zeros(0, np.int64)
    for t, tb in D.items():
        if t == "episodes" or not isinstance(tb, dict) or "step" not in tb:
            continue
        ep = np.asarray(tb["ep"], np.int64)
        st = np.asarray(tb["step"], np.int64)
        if len(st) == 0:
            out[t] = {c: np.asarray(v)[:0] for c, v in tb.items()}
            continue
        k = np.zeros(len(st), np.int64)
        nxt = np.full(len(st), -1, np.int64)
        for g, b in enumerate(B):
            m = ep == g
            if not m.any():
                continue
            k[m] = np.searchsorted(b, st[m], "right") - 1
            nxt[m] = np.r_[b, -1][k[m] + 1]
        dup = st == nxt - 1
        r = np.r_[np.arange(len(st)), np.flatnonzero(dup)]
        kb = np.r_[k, k[dup] + 1]
        b0 = b_concat[first[ep[r]] + kb]
        loc = st[r] - np.where(b0 > 0, b0 - 1, 0)
        ep_new = first[ep[r]] + kb
        o = np.lexsort((loc, ep_new))
        out[t] = {c: np.asarray(v)[r[o]] for c, v in tb.items()}
        out[t]["ep"] = ep_new[o].astype(np.asarray(tb["ep"]).dtype)
        out[t]["step"] = loc[o].astype(np.asarray(tb["step"]).dtype)
    return out, list(zip(first.tolist(), nb.tolist()))


@functools.lru_cache(maxsize=8)
def _ground_np(path: str):
    p = Path(path)
    g = json.loads(gzip.decompress(p.read_bytes()) if p.name.endswith(".gz") else p.read_bytes())
    origin, step, cells = int(g["origin"]), int(g["step"]), int(g["cells"])
    G = np.asarray(g["rows"], np.int64)
    ang = np.repeat(np.arange(16) * math.pi / 8, 2)
    r = np.tile([200.0, 400.0], 16)
    da = r * np.array([math.cos(a) for a in ang])
    db = r * np.array([math.sin(a) for a in ang])
    return origin, step, cells, G, da, db


def _ground_rings_np(xs: np.ndarray, ys: np.ndarray, dx: np.ndarray | float, dy: np.ndarray | float, ground_path: str) -> np.ndarray:
    origin, step, cells, G, da, db = _ground_np(ground_path)
    x = np.asarray(xs, np.float64)[:, None]
    y = np.asarray(ys, np.float64)[:, None]
    dx_ = np.asarray(dx, np.float64)
    dy_ = np.asarray(dy, np.float64)
    if dx_.ndim == 1:
        dx_, dy_ = dx_[:, None], dy_[:, None]
    wx = x + dx_ * da - dy_ * db
    wy = y + dy_ * da + dx_ * db
    gx = np.clip(np.rint((wx - origin) / step).astype(np.int64), 0, cells - 1)
    gy = np.clip(np.rint((wy - origin) / step).astype(np.int64), 0, cells - 1)
    return np.clip(G[gy, gx], -32768, 32767).astype(np.int16).reshape(-1, len(da))


def add_lane_and_rings(units: dict[str, np.ndarray], ground: dict[str, np.ndarray], episodes: list[dict]) -> None:
    """Derive lane-frame unit columns (x, y, fx, fy, sx, sy) and static ground rings (g0..g31, w0..w31) in place."""
    if "x" not in units:
        n = len(units["ep"])
        if n == 0:
            for c in ("x", "y", "fx", "fy", "sx", "sy"):
                units[c] = np.zeros(0, np.int16)
        else:
            F = np.asarray([e["frame"] for e in episodes], np.float64)
            ep = units["ep"].astype(np.int64)
            ox, oy, dx, dy = F[ep, 0], F[ep, 1], F[ep, 2], F[ep, 3]
            rx = units["wx"].astype(np.float64) - ox
            ry = units["wy"].astype(np.float64) - oy
            units["x"] = _i16_arr(rx * dx + ry * dy)
            units["y"] = _i16_arr(-rx * dy + ry * dx)
            wfx, wfy = units["wfx"].astype(np.float64), units["wfy"].astype(np.float64)
            units["fx"] = _i16_arr(wfx * dx + wfy * dy)
            units["fy"] = _i16_arr(-wfx * dy + wfy * dx)
            wsx, wsy = units["wsx"].astype(np.float64), units["wsy"].astype(np.float64)
            units["sx"] = _i16_arr(wsx * dx + wsy * dy)
            units["sy"] = _i16_arr(-wsx * dy + wsy * dx)

    if "g0" not in ground:
        n = len(ground["ep"])
        if n == 0:
            for p in ("g", "w"):
                for i in range(NGROUND):
                    ground[f"{p}{i}"] = np.zeros(0, np.int16)
            return
        ours = units["ent"] == -1
        uep = units["ep"][ours].astype(np.int64)
        ust = units["step"][ours].astype(np.int64)
        uwx = units["wx"][ours].astype(np.float64)
        uwy = units["wy"][ours].astype(np.float64)
        T_stride = int(max(ust.max(initial=0), ground["step"].max(initial=0))) + 1
        ukey = uep * T_stride + ust
        order = np.argsort(ukey)
        ukey_s = ukey[order]
        gkey = ground["ep"].astype(np.int64) * T_stride + ground["step"].astype(np.int64)
        idx = np.clip(np.searchsorted(ukey_s, gkey), 0, max(0, len(ukey_s) - 1))
        hit = order[idx]
        xs, ys = uwx[hit], uwy[hit]
        F = np.asarray([e["frame"] for e in episodes], np.float64)
        gep = ground["ep"].astype(np.int64)
        dx, dy = F[gep, 2], F[gep, 3]
        paths = [dt_maps.ground_file(e.get("build")) for e in episodes]
        ep_path = [paths[e] for e in gep.tolist()]
        G_lane = np.zeros((n, NGROUND), np.int16)
        G_world = np.zeros((n, NGROUND), np.int16)
        for gp in sorted(set(paths)):
            mask = np.fromiter((p == gp for p in ep_path), bool, count=n)
            if not mask.any():
                continue
            G_lane[mask] = _ground_rings_np(xs[mask], ys[mask], dx[mask], dy[mask], gp)
            G_world[mask] = _ground_rings_np(xs[mask], ys[mask], 1.0, 0.0, gp)
        for i in range(NGROUND):
            ground[f"g{i}"] = G_lane[:, i]
            ground[f"w{i}"] = G_world[:, i]


def mods_from_inst(mi: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    """Aggregate mods_inst into one row per (ep, step, ent, mod), first-seen order and latest values."""
    n = len(mi["ep"])
    if n == 0:
        return {c: np.zeros(0, np.int32 if c == "ep" else np.int16) for c in ("ep", "step", "ent", "mod", "rem", "st")}
    ep = np.asarray(mi["ep"], np.int64)
    st = np.asarray(mi["step"], np.int64)
    en = np.asarray(mi["ent"], np.int64)
    md = np.asarray(mi["mod"], np.int64)
    rm = np.asarray(mi["rem"], np.int16)
    sk = np.asarray(mi["st"], np.int16)
    if (ep.min() >= 0 and ep.max() < 32768 and st.min() >= 0 and st.max() < 16384
            and en.min() >= -32768 and en.max() < 32768 and md.min() >= 0 and md.max() < 65536):
        grp_key = ((ep << 14) | st) << 16 | (en + 32768)
        chg = np.flatnonzero(grp_key[1:] != grp_key[:-1]) + 1
        starts = np.concatenate(([0], chg))
        g_vals = grp_key[starts]
        if len(g_vals) == len(np.unique(g_vals)):
            full_key = (grp_key << 16) | md
            _, first_idx = np.unique(full_key, return_index=True)
            if len(first_idx) == n:
                return {
                    "ep": ep.astype(np.int32), "step": st.astype(np.int16), "ent": en.astype(np.int16),
                    "mod": md.astype(np.int16), "rem": np.where(rm < 0, np.int16(-1), rm), "st": sk,
                }
            _, rev_idx = np.unique(full_key[::-1], return_index=True)
            last_idx = (n - 1) - rev_idx
            order = np.argsort(first_idx)
            fi, li = first_idx[order], last_idx[order]
            rm_out = rm[li]
            return {
                "ep": ep[fi].astype(np.int32), "step": st[fi].astype(np.int16), "ent": en[fi].astype(np.int16),
                "mod": md[fi].astype(np.int16), "rem": np.where(rm_out < 0, np.int16(-1), rm_out), "st": sk[li],
            }
    ep_a, st_a, en_a, md_a, rm_a, sk_a = ep.tolist(), st.tolist(), en.tolist(), md.tolist(), rm.tolist(), sk.tolist()
    out_ep, out_st, out_en, out_md, out_rm, out_sk = [], [], [], [], [], []
    i = 0
    while i < n:
        e0, s0, u0 = ep_a[i], st_a[i], en_a[i]
        grp: dict[int, tuple[int, int]] = {}
        while i < n and ep_a[i] == e0 and st_a[i] == s0 and en_a[i] == u0:
            r = rm_a[i]
            grp[md_a[i]] = (-1 if r < 0 else r, sk_a[i])
            i += 1
        for m_id, (r_val, s_val) in grp.items():
            out_ep.append(e0); out_st.append(s0); out_en.append(u0)
            out_md.append(m_id); out_rm.append(r_val); out_sk.append(s_val)
    return {
        "ep": np.asarray(out_ep, np.int32), "step": np.asarray(out_st, np.int16), "ent": np.asarray(out_en, np.int16),
        "mod": np.asarray(out_md, np.int16), "rem": np.asarray(out_rm, np.int16), "st": np.asarray(out_sk, np.int16),
    }


# ---------------------------------------------------------------------------
# Track-Delta encoder & pure-NumPy decoder
# ---------------------------------------------------------------------------

def _order(ep: np.ndarray, step: np.ndarray, keys: list[np.ndarray]) -> np.ndarray:
    n = len(ep)
    fits = (
        n == 0
        or (ep.min() >= 0 and ep.max() < (1 << (62 - 16 * (len(keys) + 1)))
            and step.min() >= 0 and step.max() < (1 << 16)
            and all(k.min() >= -32768 and k.max() < 32768 for k in keys))
    )
    if not fits:
        return np.lexsort((step, *reversed(keys), ep))
    key = ep << 16
    for k in keys:
        key = (key + (k + 32768)) << 16
    return np.argsort(key + step, kind="stable")


def encode_table(ep, step, keys, vals, E: int, what: str = "", C: int = 0) -> tuple[dict[str, np.ndarray], np.ndarray]:
    """Encode a table's rows into Track-Delta binary streams."""
    ep = np.asarray(ep, np.int64)
    step = np.asarray(step, np.int64)
    keys = [np.asarray(k, np.int64) for k in keys]
    vals = np.asarray(vals)
    vals = vals.reshape(len(ep), C or -1)
    n, C = vals.shape
    vmin, vmax = (vals.min(0).astype(np.int64), vals.max(0).astype(np.int64)) if n else (np.zeros(C, np.int64), np.zeros(C, np.int64))
    small = n == 0 or (vmin.min() > -(1 << 30) and vmax.max() < (1 << 30))
    o = _order(ep, step, keys)
    ep, step, keys = ep[o], step[o], [k[o] for k in keys]
    vT = np.take(vals.T, o, axis=1).astype(np.int32 if small else np.int64, copy=False)
    K = np.stack([ep, *keys], 1)
    dup = np.r_[False, (K[1:] == K[:-1]).all(1) & (step[1:] == step[:-1])]
    if dup.any():
        run = np.maximum.accumulate(np.where(~dup, np.arange(n), 0))
        occ = np.arange(n) - run
        o2 = np.lexsort((step, occ, *reversed(keys), ep))
        ep, step, keys, vT, occ = ep[o2], step[o2], [k[o2] for k in keys], vT[:, o2], occ[o2]
        K = np.stack([ep, *keys, occ], 1)
    newt = np.r_[True, (K[1:] != K[:-1]).any(1)] if n else np.zeros(0, bool)
    tid = np.cumsum(newt) - 1
    nt = int(newt.sum())
    ts = np.flatnonzero(newt)
    tl = np.diff(np.r_[ts, n])
    newrun = newt | np.r_[True, step[1:] != step[:-1] + 1] if n else newt
    rstart = np.flatnonzero(newrun)
    rl = np.diff(np.r_[rstart, n])
    d = np.empty_like(vT)
    if n:
        d[:, 0] = 0
        np.subtract(vT[:, 1:], vT[:, :-1], out=d[:, 1:])
        d[:, ts] = 0
    e0 = d != 0
    esc = np.abs(d) > 127
    e1 = np.zeros_like(e0)
    if n:
        np.not_equal(d[:, 1:], d[:, :-1], out=e1[:, 1:])
        e1[:, ts] = False
    w = np.where((vmin >= -128) & (vmax <= 127), 1, 2) if n else np.ones(C, np.int64)
    cnt_fn = lambda m: np.add.reduceat(m.view(np.uint8), ts, axis=1, dtype=np.int32).T if n else np.zeros((0, C), np.int32)
    n0, n1, ne = cnt_fn(e0), cnt_fn(e1), cnt_fn(esc)
    cost = np.stack([np.where(n0 == 0, w, 1 << 40), w + n0 * (2 + w), w + n1 * (2 + w), w + (tl[:, None] - 1) + ne * (2 + w)], 2)
    mode = cost.argmin(2) if nt else np.zeros((0, C), np.int64)
    mT = np.ascontiguousarray(mode.T.astype(np.int8))[:, tid]
    d_ev = (mT == 2) & e1
    ev = ((mT == 1) & e0) | ((mT == 3) & esc) | d_ev
    ec, er = np.nonzero(ev)
    ro = np.argsort(er * C + ec, kind="stable")
    er, ec = er[ro], ec[ro]
    ek = d_ev[ec, er].astype(np.int64)
    rowstart = np.searchsorted(ep, np.arange(E))
    m3 = mT == 3
    m3[:, ts] = False
    c8, r8 = np.nonzero(m3)
    t8 = tid[r8]
    o8 = np.lexsort((r8, c8, t8))
    r8, c8 = r8[o8], c8[o8]
    S = {
        "tk": np.stack([_i16(k[ts], what) for k in keys], 1) if keys else np.zeros((nt, 0), np.int16),
        "tn": np.bincount(tid[rstart], minlength=nt).astype(np.uint16) if n else np.zeros(0, np.uint16),
        "rs": step[rstart].astype(np.uint16),
        "rl": rl.astype(np.uint16),
        "base": _i16(np.ascontiguousarray(vT[:, ts].T), what),
        "mode": mode.astype(np.uint8),
        "ev": (
            np.stack([
                (er - rowstart[ep[er]]).astype(np.uint16).view(np.int16),
                (ec * 2 + ek).astype(np.int16),
                _i16(np.where(ek == 1, d[ec, er], vT[ec, er]), what),
            ], 1)
            if len(er)
            else np.zeros((0, 3), np.int16)
        ),
        "d8": d[c8, r8].astype(np.int8),
    }
    if (rl > 65535).any() or (np.bincount(ep, minlength=E) > 65535).any():
        raise ValueError(f"{what}: an episode with more than 65535 rows")
    c = (
        np.stack([
            np.bincount(ep[ts], minlength=E),
            np.bincount(ep[rstart], minlength=E),
            np.bincount(ep, minlength=E),
            np.bincount(ep[er], minlength=E),
            np.bincount(ep[r8], minlength=E),
        ], 1)
        if n
        else np.zeros((E, 5), np.int64)
    )
    return S, c


def encode_obs_tables(Db: dict[str, Any], T: int = BLOCK + 1) -> dict[str, Any]:
    """Encode a chunk's block-cut observation tables (u, m, a, g) into Track-Delta streams."""
    E = len(Db["episodes"])
    U = {c: np.asarray(v) for c, v in Db["units"].items()}
    col = lambda T_, c, n: np.asarray(T_[c]) if c in T_ else np.zeros(n, np.int64)
    rows = lambda cols_: np.stack(cols_, 0).T
    out: dict[str, tuple[dict[str, np.ndarray], np.ndarray]] = {}
    out["u"] = encode_table(U["ep"], U["step"], [U["ent"]], rows([col(U, c, len(U["ep"])) for c in OBS_TABLES["u"][1]]), E, "units")
    Su, cu = out["u"]
    ukey = np.repeat(np.arange(E), cu[:, 0]).astype(np.int64) * 65536 + Su["tk"][:, 0].astype(np.int64) + 32768
    ufirst = np.cumsum(cu[:, 0]) - cu[:, 0]
    emp = lambda cols_: {c: np.zeros(0, np.int64) for c in cols_}
    M = Db.get("mods") or emp(("ep", "step", "ent", "mod", *MCOLS))
    M = {c: np.asarray(v) for c, v in M.items()}
    mk = M["ep"].astype(np.int64) * 65536 + M["ent"].astype(np.int64) + 32768
    j = np.minimum(np.searchsorted(ukey, mk), max(len(ukey) - 1, 0))
    found = (ukey[j] == mk) if len(ukey) else np.zeros(len(mk), bool)
    ut = np.where(found, j - ufirst[M["ep"].astype(np.int64)], -1)
    out["m"] = encode_table(M["ep"], M["step"], [ut, M["mod"]], rows([M[c] for c in MCOLS]), E, "mods", len(MCOLS))
    A = Db.get("abil") or emp(("ep", "step", "who", "slot", *ACOLS))
    A = {c: np.asarray(v) for c, v in A.items()}
    ok = A["step"] < T
    out["a"] = encode_table(A["ep"][ok], A["step"][ok], [A["who"][ok], A["slot"][ok]], rows([A[c][ok] for c in ACOLS]), E, "abil", len(ACOLS))
    Gr = Db["ground"]
    gc_ = OBS_TABLES["g"][1]
    out["g"] = encode_table(Gr["ep"], Gr["step"], [], rows([np.asarray(Gr[c]) for c in gc_]), E, "ground", len(gc_))
    if (out["g"][1][:, 0] > 1).any():
        raise ValueError("track: duplicate (episode, step) rows in g")
    per = np.bincount(U["ep"].astype(np.int64) * T + U["step"].astype(np.int64), minlength=E * T)
    return {"tables": out, "T": T, "E": E, "pmax": int(-(-max(int(per.max()), 1) // 8) * 8)}


def decode_block(
    streams: dict[str, np.ndarray],
    cnt: np.ndarray,
    starts: np.ndarray,
    b_idx: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Decode one block (episode index b_idx in streams) -> (step [R], tk [R, K], vals [R, C])."""
    ct, cr, cn, ce, cd = (int(cnt[b_idx, j]) for j in range(5))
    st, sr, sn, se, sd = (int(starts[b_idx, j]) for j in range(5))
    K = streams["tk"].shape[1]
    C = streams["base"].shape[1]
    if cn == 0:
        return np.zeros(0, np.int16), np.zeros((0, K), np.int16), np.zeros((0, C), np.int16)
    tk = np.asarray(streams["tk"][st:st + ct], np.int16)
    tn = np.asarray(streams["tn"][st:st + ct], np.int64)
    rs = np.asarray(streams["rs"][sr:sr + cr], np.int64)
    rl = np.asarray(streams["rl"][sr:sr + cr], np.int64)
    base = np.asarray(streams["base"][st:st + ct], np.int32)
    mode = np.asarray(streams["mode"][st:st + ct], np.uint8)
    ev = np.asarray(streams["ev"][se:se + ce], np.int16)
    d8 = np.asarray(streams["d8"][sd:sd + cd], np.int32)

    # Reconstruct step and track index per row
    run_tid = np.repeat(np.arange(ct, dtype=np.int64), tn)
    row_run = np.repeat(np.arange(cr, dtype=np.int64), rl)
    run_off = np.cumsum(rl) - rl
    step = (rs[row_run] + (np.arange(cn, dtype=np.int64) - run_off[row_run])).astype(np.int16)
    tid = run_tid[row_run]
    tl = np.bincount(tid, minlength=ct)
    ts = np.cumsum(tl) - tl

    # Decode column values
    vals = np.empty((cn, C), np.int32)
    # Pre-index events by column
    if ce:
        er = ev[:, 0].astype(np.uint16).astype(np.int64)
        ec_ek = ev[:, 1].astype(np.int64)
        ec = ec_ek >> 1
        ek = ec_ek & 1
        eval_ = ev[:, 2].astype(np.int32)
    else:
        er = ec = ek = eval_ = np.zeros(0, np.int64)

    # Track d8 offset per (track, col) where mode == 3
    m3_mask = mode == 3
    if m3_mask.any():
        m3_len = np.where(m3_mask, np.maximum(tl[:, None] - 1, 0), 0)
        d8_off = np.cumsum(m3_len.ravel()).reshape(ct, C) - m3_len
    else:
        d8_off = None

    for c in range(C):
        mc = mode[:, c]
        col = np.repeat(base[:, c], tl)
        if (mc != 0).any():
            # Mode 1: value events (piecewise constant)
            m1_tracks = mc == 1
            if m1_tracks.any() and ce:
                sel = (ec == c) & (ek == 0) & m1_tracks[tid[er]]
                if sel.any():
                    r_ev = er[sel]
                    v_ev = eval_[sel]
                    # Segment-wise fill within each track using diffs or index propagation
                    has = np.zeros(cn, bool)
                    has[ts[m1_tracks]] = True
                    has[r_ev] = True
                    src_val = np.zeros(cn, np.int32)
                    src_val[ts[m1_tracks]] = base[m1_tracks, c]
                    src_val[r_ev] = v_ev
                    idx_last = np.maximum.accumulate(np.where(has, np.arange(cn), 0))
                    m1_rows = m1_tracks[tid]
                    col[m1_rows] = src_val[idx_last[m1_rows]]
            # Mode 2: delta events (piecewise linear)
            m2_tracks = mc == 2
            if m2_tracks.any():
                m2_rows = m2_tracks[tid]
                has_d = np.zeros(cn, bool)
                has_d[ts[m2_tracks]] = True
                d_val = np.zeros(cn, np.int32)
                if ce:
                    sel = (ec == c) & (ek == 1) & m2_tracks[tid[er]]
                    if sel.any():
                        has_d[er[sel]] = True
                        d_val[er[sel]] = eval_[sel]
                idx_d = np.maximum.accumulate(np.where(has_d, np.arange(cn), 0))
                deltas = d_val[idx_d]
                deltas[ts[m2_tracks]] = 0
                cs = np.cumsum(deltas)
                cs_base = cs[ts[tid]]
                col[m2_rows] = (base[tid, c] + (cs - cs_base))[m2_rows]
            # Mode 3: int8 deltas with value escapes
            m3_tracks = mc == 3
            if m3_tracks.any():
                assert d8_off is not None
                t_ids = np.flatnonzero(m3_tracks)
                # Build per-row delta array for mode-3 tracks
                # Track-local row index (0..tl-1)
                for t_i in t_ids.tolist():
                    s0, ln = int(ts[t_i]), int(tl[t_i])
                    if ln <= 1:
                        continue
                    o0 = int(d8_off[t_i, c])
                    arr = np.empty(ln, np.int32)
                    arr[0] = base[t_i, c]
                    arr[1:] = d8[o0:o0 + ln - 1]
                    col[s0:s0 + ln] = np.cumsum(arr)
                if ce:
                    sel = (ec == c) & (ek == 0) & m3_tracks[tid[er]]
                    if sel.any():
                        # Value escape replaces the running value at er[sel] and shifts subsequent rows in that track
                        for r_i, v_i in zip(er[sel].tolist(), eval_[sel].tolist()):
                            t_i = int(tid[r_i])
                            s1 = int(ts[t_i] + tl[t_i])
                            diff = v_i - int(col[r_i])
                            col[r_i:s1] += diff
        vals[:, c] = col

    return step, tk[tid], vals.astype(np.int16)


class TrackReader:
    """Fast mmap-backed reader for a Track Store directory."""

    def __init__(self, store_dir: str | Path, tables: Sequence[str] = ("u", "m", "a", "g")) -> None:
        self.root = Path(store_dir)
        self.meta = json.loads((self.root / "meta.json").read_text())
        self.episodes: list[dict] = json.loads((self.root / "episodes.json").read_text())
        self.blk: np.ndarray = np.load(self.root / "blocks.npy")
        self.tables: dict[str, tuple[dict[str, np.ndarray], np.ndarray, np.ndarray]] = {}
        for k in tables:
            cnt = np.load(self.root / f"{k}.cnt.npy").astype(np.int64)
            starts = np.cumsum(cnt, axis=0) - cnt
            st: dict[str, np.ndarray] = {}
            for s_ in STREAMS:
                nm = f"{k}.{s_}"
                dt, sh, n = self.meta["files"][nm]
                if n * int(np.prod(sh)) > 0:
                    st[s_] = np.memmap(self.root / f"{nm}.bin", dtype=dt, mode="r", shape=(n, *sh))
                else:
                    st[s_] = np.zeros((n, *sh), dt)
            self.tables[k] = (st, cnt, starts)

    def decode_episodes(
        self,
        ep_ids: Sequence[int],
        tables: Sequence[str] | None = None,
    ) -> dict[str, dict[str, np.ndarray]]:
        """Decode whole episodes (deduplicating block-boundary step 0) into {table: {col: ndarray}}."""
        tabs = tuple(tables) if tables is not None else tuple(self.tables.keys())
        need_u_tk = "m" in tabs
        out: dict[str, dict[str, list[np.ndarray]]] = {}
        for k in tabs:
            key_cols, val_cols = OBS_TABLES[k]
            if k == "m":
                cols = ("ep", "step", "ent", "mod", *val_cols)
            else:
                cols = ("ep", "step", *key_cols, *val_cols)
            out[k] = {c: [] for c in cols}

        for local_ep, g_idx in enumerate(ep_ids):
            e = self.episodes[g_idx]
            b_starts = starts_of(e)
            b_first, b_num = int(self.blk[g_idx, 0]), int(self.blk[g_idx, 1])
            for bi in range(b_num):
                b_idx = b_first + bi
                b0 = int(b_starts[bi])
                # Block > 0 repeats b0 - 1 as local step 0; drop local step 0 when reconstructing whole episode
                drop0 = bi > 0
                step_shift = (b0 - 1) if drop0 else 0
                u_tk_block = None
                if need_u_tk:
                    u_st, u_cnt, u_starts = self.tables["u"]
                    ust0 = int(u_starts[b_idx, 0])
                    uct0 = int(u_cnt[b_idx, 0])
                    u_tk_block = np.asarray(u_st["tk"][ust0:ust0 + uct0, 0], np.int16)

                for k in tabs:
                    st_d, cnt, starts = self.tables[k]
                    step, tk, vals = decode_block(st_d, cnt, starts, b_idx)
                    if len(step) == 0:
                        continue
                    if drop0:
                        keep = step > 0
                        step, tk, vals = step[keep], tk[keep], vals[keep]
                        if len(step) == 0:
                            continue
                    g_step = (step.astype(np.int32) + step_shift).astype(np.int16)
                    ep_arr = np.full(len(g_step), local_ep, np.int32)
                    key_cols, val_cols = OBS_TABLES[k]
                    out[k]["ep"].append(ep_arr)
                    out[k]["step"].append(g_step)
                    if k == "m":
                        assert u_tk_block is not None
                        ut = tk[:, 0].astype(np.int64)
                        ent = np.where((ut >= 0) & (ut < len(u_tk_block)), u_tk_block[np.clip(ut, 0, max(len(u_tk_block) - 1, 0))], np.int16(-1))
                        out[k]["ent"].append(ent.astype(np.int16))
                        out[k]["mod"].append(tk[:, 1])
                    else:
                        for j, kc in enumerate(key_cols):
                            out[k][kc].append(tk[:, j])
                    for j, vc in enumerate(val_cols):
                        out[k][vc].append(vals[:, j])

        res: dict[str, dict[str, np.ndarray]] = {}
        for k in tabs:
            res[k] = {}
            for c, parts in out[k].items():
                dt = np.int32 if c == "ep" else np.int16
                res[k][c] = np.concatenate(parts) if parts else np.zeros(0, dt)
        return res


def read_episode(store_dir: str | Path, ep: int, tables: Sequence[str] = ("u", "m", "a", "g")) -> dict[str, dict[str, np.ndarray]]:
    """Decode one episode from a Track Store into {table: {col: ndarray}}."""
    return TrackReader(store_dir, tables=tables).decode_episodes([ep], tables=tables)


# ---------------------------------------------------------------------------
# Producer metadata & Track Store writer / merger
# ---------------------------------------------------------------------------

def producer() -> dict[str, Any]:
    root = Path(__file__).resolve().parent.parent
    version = "unknown"
    try:
        import tomllib
        version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    except Exception:
        pass
    commit, dirty = os.environ.get("DOTAPARSE_COMMIT", "").strip(), False
    if not commit:
        git = lambda *a: subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True, timeout=30)
        try:
            top = git("rev-parse", "--show-toplevel")
            head = git("rev-parse", "--verify", "HEAD^{commit}")
            if top.returncode or head.returncode or Path(top.stdout.strip()).resolve() != root:
                raise OSError("not a git checkout")
            st = git("status", "--porcelain")
            if st.returncode:
                raise OSError("git status failed")
            commit, dirty = head.stdout.strip(), bool(st.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            commit, dirty = "unknown", True
    return {"name": "dotaparse", "commit": commit, "version": version, "dirty": dirty}


def write_store(
    out: str | Path,
    side_tables: Sequence[tuple[str, dict[str, Any], dict[str, pa.Table]]],
    chunk: int = 4,
) -> dict[str, Any]:
    """Write a Track Store directly from in-memory build tables (zero intermediate units/ground/abil Parquet).

    Args:
        out: output Track Store directory.
        side_tables: sequence of (rel_dir, obs_dict, event_parquets) in deterministic sorted order.
            obs_dict has {"episodes", "units", "mods", "abil", "ground"} (numpy dicts, ep 0..n-1).
            event_parquets maps sidecar name (in EVENT_PARQUETS) -> pa.Table (ep 0..n-1).
        chunk: games per block-encoding batch.
    """
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    G: list[dict] = []
    fi_parts: list[np.ndarray] = []
    rel_dirs: list[str] = []
    for k, (rel_dir, obs_d, _) in enumerate(side_tables):
        eps = obs_d["episodes"]
        if not eps:
            continue
        base = len(G)
        G.extend({**e, "ep": e["ep"] + base} for e in eps)
        fi_parts.append(np.full(len(eps), len(rel_dirs), np.int32))
        rel_dirs.append(rel_dir)

    if not G:
        (out / "episodes.json").write_text("[]")
        return {"G": 0, "E": 0, "bytes": 0}

    Tg = max(e["steps"] for e in G)
    files: dict[str, Any] = {}
    dts: dict[str, tuple[str, list[int]]] = {}
    rows: dict[str, int] = {}
    cnts: dict[str, list[np.ndarray]] = {k: [] for k in OBS_TABLES}
    bis: list[tuple[int, int]] = []
    pmax = 8
    nblk = 0

    for _, obs_d, _ in side_tables:
        eps = obs_d["episodes"]
        n = len(eps)
        if n == 0:
            continue
        # Ensure lane coords and static ground rings are present
        add_lane_and_rings(obs_d["units"], obs_d["ground"], eps)
        # Pre-index episode row ranges for chunk slicing
        ep_ranges: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        for tname in ("units", "mods", "abil", "ground"):
            tb = obs_d[tname]
            ep_a = np.asarray(tb["ep"], np.int64)
            s0 = np.searchsorted(ep_a, np.arange(n))
            s1 = np.searchsorted(ep_a, np.arange(n), "right")
            ep_ranges[tname] = (s0, s1)
        for i in range(0, n, chunk):
            j = min(n, i + chunk)
            sub: dict[str, Any] = {"episodes": [{**e, "ep": idx} for idx, e in enumerate(eps[i:j])]}
            for tname in ("units", "mods", "abil", "ground"):
                s0, s1 = ep_ranges[tname]
                a0, a1 = int(s0[i]), int(s1[j - 1])
                tb = obs_d[tname]
                sub[tname] = {c: v[a0:a1] for c, v in tb.items()}
                sub[tname]["ep"] = (sub[tname]["ep"] - i).astype(tb["ep"].dtype)
            Db, bi = blocks(sub)
            S = encode_obs_tables(Db, BLOCK + 1)
            for k, (st_d, c) in S["tables"].items():
                cnts[k].append(c)
                for s_, v in st_d.items():
                    nm = f"{k}.{s_}"
                    if nm not in files:
                        files[nm] = open(out / f"{nm}.bin", "wb")
                        dts[nm] = (v.dtype.name, list(v.shape[1:]))
                        rows[nm] = 0
                    files[nm].write(np.ascontiguousarray(v).data)
                    rows[nm] += len(v)
            bis.extend((f + nblk, b) for f, b in bi)
            nblk += S["E"]
            pmax = max(pmax, S["pmax"])

    for fh in files.values():
        fh.close()
    for k in OBS_TABLES:
        np.save(out / f"{k}.cnt.npy", np.concatenate(cnts[k]))
    fi_arr = np.concatenate(fi_parts)
    np.save(out / "blocks.npy", np.asarray(bis, np.int64))
    np.save(out / "fi.npy", fi_arr)
    (out / "episodes.json").write_text(json.dumps(G))
    (out / "dirs.txt").write_text("".join(f"{r}\n" for r in rel_dirs))

    # Write concatenated sparse event Parquets with renumbered ep
    non_empty = [(obs_d, ev_pqs) for _, obs_d, ev_pqs in side_tables if obs_d["episodes"]]
    for nm in EVENT_PARQUETS:
        if all(nm in ev_pqs for _, ev_pqs in non_empty):
            ts = []
            ep_off = 0
            for obs_d, ev_pqs in non_empty:
                t = ev_pqs[nm]
                j = t.column_names.index("ep")
                ts.append(t.set_column(j, "ep", pc.add(t.column(j), pa.scalar(ep_off, t.schema.field(j).type))))
                ep_off += len(obs_d["episodes"])
            pq.write_table(pa.concat_tables(ts), out / f"{nm}.parquet", compression="zstd")

    nb = sum((out / f"{nm}.bin").stat().st_size for nm in files)
    ep_meta = {
        "match": [int(e["match"]) for e in G],
        "build": [int(e.get("build", 0)) for e in G],
        "kvs": [kv_set(int(e["build"])) if e.get("build") else "" for e in G],
    }
    meta = {
        "input": {
            "vocab": vocab.vocab_hash(),
            "layout_version": STORED_LAYOUT,
            "view": stepdata.get_view(),
            "producer": producer(),
        },
        "T": BLOCK + 1,
        "Tg": Tg,
        "E": nblk,
        "G": len(G),
        "pmax": pmax,
        "files": {nm: [*dts[nm], rows[nm]] for nm in files},
        "bytes": nb,
        "dirs": rel_dirs,
        "ep_meta": ep_meta,
    }
    (out / "meta.json").write_text(json.dumps(meta, indent=1))
    (out / "done").write_text("ok")
    return {"G": len(G), "E": nblk, "bytes": nb}


def merge(out: str | Path, shards: Sequence[str | Path], workers: int = 16) -> dict[str, Any]:
    """Merge Track Store shards into one Track Store (preserves all streams and event Parquets)."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    dirs = [Path(s) for s in shards]
    nw = max(1, int(workers))

    def _map(fn, xs):
        if nw <= 1 or len(xs) <= 1:
            return [fn(x) for x in xs]
        with ThreadPoolExecutor(max_workers=nw) as ex:
            return list(ex.map(fn, xs))

    ms = _map(lambda d: json.loads((d / "meta.json").read_text()), dirs)
    vocab_ref = ms[0]["input"]["vocab"]
    for d, m in zip(dirs[1:], ms[1:]):
        if m["input"]["vocab"] != vocab_ref:
            raise ValueError(f"merge: {d} vocab differs from {dirs[0]}")
        if m["input"].get("layout_version") != ms[0]["input"].get("layout_version"):
            raise ValueError(f"merge: {d} layout_version differs from {dirs[0]}")

    file_names = list(ms[0]["files"].keys())
    tab_names = sorted({nm.split(".", 1)[0] for nm in file_names})

    # Concatenate .bin streams (parallel across streams; skip stat/open when row count is 0)
    dts: dict[str, tuple[str, list[int]]] = {
        nm: (ms[0]["files"][nm][0], ms[0]["files"][nm][1]) for nm in file_names
    }

    def _merge_bin(nm: str) -> tuple[str, int]:
        tot = 0
        with open(out / f"{nm}.bin", "wb") as dst:
            for d, m in zip(dirs, ms):
                n_rows = m["files"][nm][2]
                tot += n_rows
                if n_rows:
                    with open(d / f"{nm}.bin", "rb") as src:
                        shutil.copyfileobj(src, dst, 8 << 20)
        return nm, tot

    rows: dict[str, int] = dict(_map(_merge_bin, file_names))

    for k in tab_names:
        cnts = _map(lambda d, k=k: np.load(d / f"{k}.cnt.npy"), dirs)
        np.save(out / f"{k}.cnt.npy", np.concatenate(cnts))

    # Concatenate episodes, blocks, fi, dirs.txt, ep_meta
    def _read_ep(dm: tuple[Path, dict[str, Any]]):
        d, m = dm
        eps = json.loads((d / "episodes.json").read_text())
        blk = np.load(d / "blocks.npy")
        fi = np.load(d / "fi.npy")
        dp = d / "dirs.txt"
        try:
            dlines = [line for line in dp.read_text().splitlines() if line]
        except FileNotFoundError:
            dlines = list(m.get("dirs", []))
        return eps, blk, fi, dlines

    ep_parts = _map(_read_ep, list(zip(dirs, ms)))
    G: list[dict] = []
    blks: list[np.ndarray] = []
    fis: list[np.ndarray] = []
    all_dirs: list[str] = []
    ep_meta: dict[str, list] = {"match": [], "build": [], "kvs": []}
    has_ep_meta = all("ep_meta" in m for m in ms)
    ne = 0
    for (eps, blk, fi, dlines), m in zip(ep_parts, ms):
        base = len(G)
        G.extend({**e, "ep": e["ep"] + base} for e in eps)
        blks.append(blk + [ne, 0])
        ne += m["E"]
        fis.append(fi + len(all_dirs))
        all_dirs.extend(dlines)
        if has_ep_meta:
            for k_m in ep_meta:
                ep_meta[k_m].extend(m["ep_meta"][k_m])

    np.save(out / "blocks.npy", np.concatenate(blks))
    np.save(out / "fi.npy", np.concatenate(fis))
    (out / "episodes.json").write_text(json.dumps(G))
    (out / "dirs.txt").write_text("".join(f"{r}\n" for r in all_dirs))

    # Concatenate sidecar Parquets (streamed in chunks via ParquetWriter -> bounded RAM)
    chunk_sz = max(64, nw * 4)
    for nm in (*EVENT_PARQUETS, "label_src", "cast_src", "labels_all"):
        if not (dirs[0] / f"{nm}.parquet").exists():
            continue

        def _read_pq(d: Path, nm: str = nm):
            try:
                return pq.read_table(d / f"{nm}.parquet")
            except FileNotFoundError:
                return None

        out_p = out / f"{nm}.parquet"
        writer = None
        missing = False
        ep_off = 0
        try:
            for start in range(0, len(dirs), chunk_sz):
                sub_dirs = dirs[start : start + chunk_sz]
                sub_ms = ms[start : start + chunk_sz]
                raw_ts = _map(_read_pq, sub_dirs)
                if any(t is None for t in raw_ts):
                    missing = True
                    break
                ts = []
                for t, m in zip(raw_ts, sub_ms):
                    j = t.column_names.index("ep")
                    ts.append(t.set_column(j, "ep", pc.add(t.column(j), pa.scalar(ep_off, t.schema.field(j).type))))
                    ep_off += m["G"]
                chunk_tbl = pa.concat_tables(ts)
                if writer is None:
                    writer = pq.ParquetWriter(out_p, chunk_tbl.schema, compression="zstd")
                writer.write_table(chunk_tbl)
        finally:
            if writer is not None:
                writer.close()
        if missing and out_p.exists():
            out_p.unlink()

    nb = sum((out / f"{nm}.bin").stat().st_size for nm in file_names)
    Tg = max(m["Tg"] for m in ms)
    meta: dict[str, Any] = {
        "input": {**ms[0]["input"], "vocab": vocab.vocab_hash(), "producer": producer()},
        "T": ms[0]["T"],
        "Tg": Tg,
        "E": ne,
        "G": len(G),
        "pmax": max(m["pmax"] for m in ms),
        "files": {nm: [*dts[nm], rows[nm]] for nm in file_names},
        "bytes": nb,
        "dirs": all_dirs,
    }
    if has_ep_meta:
        meta["ep_meta"] = ep_meta
    (out / "meta.json").write_text(json.dumps(meta, indent=1))
    (out / "done").write_text("ok")
    print(f"track merge: {len(dirs)} shards -> {len(G)} eps, {ne} blocks, {nb / 2 ** 30:.2f} GiB in {time.time() - t0:.1f}s -> {out}", flush=True)
    return meta


def _write_tar_from_files(files: list[Path], dst_tar: Path) -> dict[str, list[int]]:
    """Pack regular files into an uncompressed .tar and return {name: [offset_data, size]}."""
    dst_tar.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(dst_tar, mode="w:") as tf:
        for f in sorted(files, key=lambda p: p.name):
            if f.is_file():
                tf.add(f, arcname=f.name)
    members: dict[str, list[int]] = {}
    with tarfile.open(dst_tar, mode="r:") as tf:
        for m in tf.getmembers():
            if m.isfile():
                nm = m.name[2:] if m.name.startswith("./") else m.name
                members[nm] = [m.offset_data, m.size]
    return members


def _compress_file_zst(src_path: Path, dst_zst: Path, level: int = 6) -> str:
    """Compress src_path -> dst_zst atomically (pyarrow Codec or zstd CLI) and return sha256 hex."""
    dst_zst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst_zst.parent / f".{dst_zst.name}.tmp.{os.getpid()}"
    try:
        if shutil.which("zstd"):
            subprocess.run(["zstd", "-q", "-T1", f"-{level}", str(src_path), "-o", str(tmp)], check=True)
        else:
            raw = src_path.read_bytes()
            comp = pa.Codec("zstd", compression_level=level).compress(raw, asbytes=False)
            tmp.write_bytes(memoryview(comp).tobytes())
        h = hashlib.sha256()
        with open(tmp, "rb") as f:
            while chunk := f.read(8 * 1024 * 1024):
                h.update(chunk)
        os.replace(tmp, dst_zst)
        return h.hexdigest()
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise


def pack_store_to_zst(
    src_dir: Path,
    dst_zst: Path,
    level: int = 6,
    exclude_debug: bool = False,
    debug_dst_zst: Path | None = None,
) -> dict[str, Any]:
    """Pack a Track Store directory directly into a HF-ready .tar.zst (optionally splitting debug parquets)."""
    src_dir = Path(src_dir)
    dst_zst = Path(dst_zst)
    debug_names = {f"{nm}.parquet" for nm in DEBUG_PARQUETS}
    all_files = sorted(f for f in src_dir.iterdir() if f.is_file() and not f.name.startswith("."))
    main_files = [f for f in all_files if not (exclude_debug and f.name in debug_names)]
    dbg_files = [f for f in all_files if f.name in debug_names]

    pq_rows: dict[str, int] = {}
    for nm in ("kills.parquet", "vecs.parquet", "attacks.parquet"):
        p = src_dir / nm
        if p.is_file() and p in main_files:
            pq_rows[nm] = pq.read_metadata(p).num_rows

    tmp_tar = dst_zst.parent / f".{dst_zst.name}.raw.tmp.{os.getpid()}"
    try:
        members = _write_tar_from_files(main_files, tmp_tar)
        raw_size = tmp_tar.stat().st_size
        sha256 = _compress_file_zst(tmp_tar, dst_zst, level=level)
    finally:
        if tmp_tar.exists():
            tmp_tar.unlink()

    if debug_dst_zst is not None and dbg_files:
        tmp_dbg = debug_dst_zst.parent / f".{debug_dst_zst.name}.raw.tmp.{os.getpid()}"
        try:
            _write_tar_from_files(dbg_files, tmp_dbg)
            _compress_file_zst(tmp_dbg, debug_dst_zst, level=level)
        finally:
            if tmp_dbg.exists():
                tmp_dbg.unlink()

    return {
        "name": dst_zst.name,
        "size": dst_zst.stat().st_size,
        "raw_size": raw_size,
        "sha256": sha256,
        "members": members,
        "parquet_rows": pq_rows,
    }


def finalize_zst_dir(
    zst_dir: Path,
    pack_metas: list[dict[str, Any]] | None = None,
    level: int = 6,
) -> dict[str, Any]:
    """Build _tar_index.json, _meta.tar.zst startup sidecar, and dataset_manifest.json for a .tar.zst directory."""
    zst_dir = Path(zst_dir)
    zsts = sorted(p for p in zst_dir.iterdir() if p.is_file() and p.name.endswith(".tar.zst") and not p.name.startswith("_"))
    if not zsts:
        raise FileNotFoundError(f"no .tar.zst packs found in {zst_dir}")

    meta_by_name = {m["name"]: m for m in (pack_metas or [])}
    codec = pa.Codec("zstd")
    idx_payload: dict[str, Any] = {}
    manifest_packs: list[dict[str, Any]] = []
    meta_buf = io.BytesIO()
    first_meta: dict[str, Any] = {}

    with tarfile.open(fileobj=meta_buf, mode="w:") as out_tf:
        for zp in zsts:
            zbytes = zp.read_bytes()
            sha256 = meta_by_name[zp.name]["sha256"] if (zp.name in meta_by_name and "sha256" in meta_by_name[zp.name]) else hashlib.sha256(zbytes).hexdigest()
            raw_hint = meta_by_name[zp.name].get("raw_size") if zp.name in meta_by_name else None
            if raw_hint:
                raw_buf = codec.decompress(zbytes, raw_hint, asbytes=False)
            else:
                with pa.input_stream(pa.BufferReader(zbytes), compression="zstd") as zin:
                    raw_buf = zin.readall()
            raw_mv = memoryview(raw_buf)
            raw_size = len(raw_mv)
            prefix = zp.name[:-8]
            members: dict[str, list[int]] = {}
            pq_rows: dict[str, int] = {}
            with tarfile.open(fileobj=io.BytesIO(raw_mv), mode="r:") as in_tf:
                for m in in_tf.getmembers():
                    if not m.isfile():
                        continue
                    nm = m.name[2:] if m.name.startswith("./") else m.name
                    members[nm] = [m.offset_data, m.size]
                    if nm in STARTUP_META_NAMES:
                        data = raw_mv[m.offset_data:m.offset_data + m.size].tobytes()
                        ti = tarfile.TarInfo(name=f"{prefix}/{nm}")
                        ti.size = len(data)
                        out_tf.addfile(ti, io.BytesIO(data))
                        if nm == "meta.json" and not first_meta:
                            first_meta = json.loads(data.decode("utf-8"))
                    if nm in ("kills.parquet", "vecs.parquet", "attacks.parquet"):
                        pq_rows[nm] = pq.read_metadata(pa.BufferReader(raw_mv[m.offset_data:m.offset_data + m.size])).num_rows
            idx_payload[zp.name] = {
                "size": len(zbytes),
                "raw_size": raw_size,
                "members": members,
                "parquet_rows": pq_rows,
            }
            manifest_packs.append({
                "name": zp.name,
                "size": len(zbytes),
                "raw_size": raw_size,
                "sha256": sha256,
            })

    tmp_idx = zst_dir / f"._tar_index.json.tmp.{os.getpid()}"
    tmp_idx.write_text(json.dumps(idx_payload))
    os.replace(tmp_idx, zst_dir / "_tar_index.json")

    comp_meta = pa.Codec("zstd", compression_level=level).compress(meta_buf.getvalue(), asbytes=False)
    tmp_m = zst_dir / f"._meta.tar.zst.tmp.{os.getpid()}"
    tmp_m.write_bytes(memoryview(comp_meta).tobytes())
    os.replace(tmp_m, zst_dir / "_meta.tar.zst")

    manifest = {
        "schema_version": 2,
        "format": "track-delta-tar-zst",
        "zstd_level": level,
        "view": first_meta.get("input", {}).get("view", stepdata.get_view()),
        "vocab_hash": first_meta.get("input", {}).get("vocab", vocab.vocab_hash()),
        "producer": producer(),
        "n_packs": len(manifest_packs),
        "raw_bytes": sum(p["raw_size"] for p in manifest_packs),
        "zst_bytes": sum(p["size"] for p in manifest_packs),
        "meta_sidecar_bytes": (zst_dir / "_meta.tar.zst").stat().st_size,
        "packs": manifest_packs,
    }
    tmp_mf = zst_dir / f".dataset_manifest.json.tmp.{os.getpid()}"
    tmp_mf.write_text(json.dumps(manifest, indent=2))
    os.replace(tmp_mf, zst_dir / "dataset_manifest.json")
    return manifest


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="dotaparse.track", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("merge", help="merge Track Store shards into one Track Store (dir or .tar.zst)")
    m.add_argument("--out", type=Path, required=True)
    m.add_argument("--workers", type=int, default=16)
    m.add_argument("--out-zst", type=Path, help="pack merged store directly into this .tar.zst and remove temp dir")
    m.add_argument("--debug-zst", type=Path, help="optional separate .tar.zst for debug parquets (clicks/orders/swings/mods_inst)")
    m.add_argument("--exclude-debug", action="store_true", help="omit debug parquets from --out-zst")
    m.add_argument("--level", type=int, default=6, help="zstd compression level (default: 6)")
    m.add_argument("shards", type=Path, nargs="+")
    pz = sub.add_parser("pack-zst", help="pack an existing Track Store dir into .tar.zst")
    pz.add_argument("src", type=Path)
    pz.add_argument("dst_zst", type=Path)
    pz.add_argument("--level", type=int, default=6)
    pz.add_argument("--exclude-debug", action="store_true")
    pz.add_argument("--debug-zst", type=Path)
    fz = sub.add_parser("finalize-zst", help="build _tar_index.json, _meta.tar.zst, and dataset_manifest.json")
    fz.add_argument("zst_dir", type=Path)
    fz.add_argument("--level", type=int, default=6)
    inf = sub.add_parser("info", help="print Track Store summary")
    inf.add_argument("store", type=Path)
    args = ap.parse_args(argv)
    if args.cmd == "merge":
        merge(args.out, args.shards, workers=args.workers)
        if args.out_zst is not None:
            res = pack_store_to_zst(args.out, args.out_zst, level=args.level,
                                    exclude_debug=args.exclude_debug, debug_dst_zst=args.debug_zst)
            print(f"pack-zst: {res['raw_size']/1e6:.1f} MB -> {res['size']/1e6:.1f} MB ({res['raw_size']/max(1,res['size']):.2f}x) -> {args.out_zst}")
    elif args.cmd == "pack-zst":
        res = pack_store_to_zst(args.src, args.dst_zst, level=args.level,
                                exclude_debug=args.exclude_debug, debug_dst_zst=args.debug_zst)
        print(f"pack-zst: {res['raw_size']/1e6:.1f} MB -> {res['size']/1e6:.1f} MB ({res['raw_size']/max(1,res['size']):.2f}x) -> {args.dst_zst}")
    elif args.cmd == "finalize-zst":
        mf = finalize_zst_dir(args.zst_dir, level=args.level)
        print(f"finalize-zst: {mf['n_packs']} packs, {mf['raw_bytes']/1024**3:.2f} GiB -> {mf['zst_bytes']/1024**3:.2f} GiB, _meta={mf['meta_sidecar_bytes']/1e6:.1f} MB")
    elif args.cmd == "info":
        meta = json.loads((args.store / "meta.json").read_text())
        print(json.dumps({k: v for k, v in meta.items() if k not in ("dirs", "ep_meta")}, indent=2))


if __name__ == "__main__":
    main()
