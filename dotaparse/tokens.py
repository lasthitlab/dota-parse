"""Modifier tokens, ability tokens and cast labels from a built directory's mods / abil / casts tables.

Tokens reads mods.parquet (each unit's modifiers per step), abil.parquet (the 12 ability rows per step: our slots 0-5,
theirs 0-5 when seen) and casts.parquet (ability clicks) of one or more datasets, with the same episode numbering as the units
(the datasets in order, each one's episodes after the last's). Its lookups join on the unit slots that the label pass
picked (Sparse.last_ent: each slot's unit ent), so the modifiers and cast targets follow the slot order:

    v = Tokens(dirs, T)
    MI, MR, MS = v.mods(ids, ENT)      # [B, T, MAXU, KMOD] int16: vocab id (0 none), remaining (0.1 s, -1 permanent), stacks
    A, AI, AM = v.abil(ids)            # [B, T, NA, KA] float16, [B, T, NA] int32 ability id, [B, T, NA] bool present
    Ys, Yu, Yq = v.labels(ids, ENT, Yt, AM)   # [B, T] int32: our slot (-1 none), unit token (-1), move cell (-1)

The conversion uses Tokens for the cast labels (Ys, Yu, Yq) and the per-step token counts; dotabc derives the model's
modifier and ability arrays itself from the stored streams. The module-level KV and subset state below is what
meta.json's `input` records: this package never fills it, so a conversion stores every modifier and no static KV value
(mod_keep and kv_md5 null), and dotabc applies the modifier subset and the per-build KV values at load time.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np

from dotaparse.consts import NDIR, RADII

KMOD = 8                        # a unit's modifiers kept per step (observed: at most 7, p99 5)
NSLOT = 6
NA = 2 * NSLOT                  # ability tokens: ours 0..5, theirs 6..11
BEH_BITS = ("NO_TARGET", "UNIT_TARGET", "POINT", "AOE", "CHANNELLED", "TOGGLE", "AUTOCAST", "PASSIVE")
KA = 2 + NSLOT + 11 + len(BEH_BITS)  # present, who, slot one-hot, state (11), behaviour bits
NO_ENT = -32768
TOWER_T2_MIN_DMG = 130          # a tower's base damage above this: tier 2+ (npc_units.txt: T1 88-92, T2-T4 170-174)


KEEP: set[int] | None = None     # a modifier-id subset: the other modifiers dropped from the rows. None here (every
                                 # modifier stored; meta.json mod_keep null)


# the static KV tables: facts known from the game's KV files and constant during a game, as static features of their
# carrier (ability, hero, unit type). Never filled here: dotabc looks them up at load time (KV None, meta.json kv_md5
# null)
KV: dict | None = None
ABKV = np.zeros((1, 1, 0), np.float32)   # [ability id, level, cols] (level 0 = the level-1 row; above its max the max)
HKV = np.zeros((1, 0), np.float32)       # [hero id, cols], row 0 unknown (zeros)
HERO_ID: dict[str, int] = {}             # the KV hero key (obs.hero_key) -> id from 1
UKV = np.zeros((7, 0), np.float32)       # unit types: 0 none, 1 tower1, 2 tower2, 3 melee, 4 ranged, 5 siege, 6 flagbearer
UNIT_KEYS = ("tower1", "tower2", "melee", "ranged", "siege", "flagbearer")


# per-build KV sets (the set axis first). Unused here: the conversion records each game's set name in meta.json ep_meta
# (convert.episode_meta) and dotabc picks the values at load time
KVS: list[str] | None = None
KV_MD5S: dict[str, str] = {}
ABKV_S = HKV_S = UKV_S = None


def ka() -> int:
    """The ability token's feature count: KA plus the KV row's columns (0 here: ABKV is empty)."""
    return KA + ABKV.shape[2]


# True: the ability's KV row is not part of A (A has KA columns); the model looks it up by (ability id, level).
# meta.json input "kv_device"
KV_DEVICE = True


def a_cols() -> int:
    """A's column count as Tokens.abil gives it (meta.json input "a_cols")."""
    return KA if KV_DEVICE else ka()


KINDS: list[str] = []            # modifier kind names (a static kind per modifier; ids from 1, 0 unknown); empty here
KIND = np.zeros(1, np.int32)     # [vocab + 1] each vocab id's kind id
AURA_FIXED = (0.0, 0.0)          # an aura's remaining-time and permanent inputs, fixed (the kind carries the meaning; a
                                 # bot sees a refreshed 0.5 s, the replay no duration)


DROP_MODS = {"modifier_tower_aura_bonus", "modifier_path_movespeed", "modifier_invulnerable"}  # out of every subset:
# each is seen on one side only. tower_aura_bonus and path_movespeed are in the replay but not in a bot's
# GetModifierList; invulnerable (on towers) is in GetModifierList but not in the replay's modifier stream.


def _cell(dx: np.ndarray, dy: np.ndarray) -> np.ndarray:
    """expand.cells: the move cell of offsets (dx, dy) from our hero."""
    d = np.rint(np.arctan2(dy, dx) / (2 * math.pi / NDIR)).astype(np.int64) % NDIR
    r = np.abs(np.log(RADII[None, :] / np.maximum(np.hypot(dx, dy), 1.0)[:, None])).argmin(1)
    return d * len(RADII) + r


class Tokens:
    """One or more datasets' modifier, ability and cast rows, sorted for per-batch lookups.

    Args:
        dirs: built directories, or dicts of tables ("episodes", "mods", "abil", "casts", "units": traj.subset's), in
            episode-numbering order.
        T: the step axis length of the batches (ability rows at steps >= T are dropped).

    Attributes:
        HI: [episodes, 2] int32, each episode's (our hero, theirs) KV hero id (0 when unknown; all 0 here, HERO_ID is
            empty).
        ak, aslot: [rows] the ability rows' episode * T + step keys (sorted) and token index (who * NSLOT + slot).
    """

    def __init__(self, dirs, T: int):
        import pyarrow.parquet as pq
        from dotaparse.build import ABILITIES, BEH, beh
        self.T = T
        cols = lambda t: {c: t.column(c).to_numpy() for c in t.column_names}
        M_, Ab, C, H = [], [], [], []
        off = 0; HI = []
        from dotaparse.obs import hero_key
        def hid(name):
            try:
                return HERO_ID.get(hero_key(name), 0)
            except KeyError:
                return 0
        for d in dirs:  # a directory, or a dict of the tables (episodes, mods, abil, casts, units: traj.subset's)
            if isinstance(d, dict):
                eps = d["episodes"]; tb = lambda n, columns=None: {c: np.asarray(v) for c, v in d[n].items() if columns is None or c in columns}
            else:
                d = Path(d); eps = json.loads((d / "episodes.json").read_text())
                tb = lambda n, columns=None, d=d: cols(pq.read_table(d / f"{n}.parquet", columns=columns))
            n = len(eps)
            HI += [(hid(e.get("hero", "")), hid(e.get("them", ""))) for e in eps]
            m = tb("mods"); m["ep"] = m["ep"].astype(np.int64) + off; M_.append(m)
            a = tb("abil"); a["ep"] = a["ep"].astype(np.int64) + off; Ab.append(a)
            c = tb("casts"); c["ep"] = c["ep"].astype(np.int64) + off; C.append(c)
            u = tb("units", ["ep", "step", "kind", "x", "y"])
            k0 = u["kind"] == 0
            H.append({"ep": u["ep"][k0].astype(np.int64) + off, "step": u["step"][k0], "x": u["x"][k0], "y": u["y"][k0]})
            off += n
        self.HI = np.asarray(HI, np.int32).reshape(-1, 2)  # each episode's (our hero, theirs) KV hero id (0 unknown)
        cat = lambda L: {k: np.concatenate([x[k] for x in L]) for k in L[0]}
        m, a, c, h = cat(M_), cat(Ab), cat(C), cat(H)
        mk = (m["ep"] << 32) | (m["step"].astype(np.int64) << 16) | (m["ent"].astype(np.int64) + 32768)
        if KEEP is not None:  # the subset's rows only (the first KMOD of what is kept)
            on = np.isin(m["mod"], np.fromiter(KEEP, np.int64)); mk = mk[on]; m = {k: v[on] for k, v in m.items()}
        o = np.argsort(mk, kind="stable")
        self.mk, self.mod, self.rem, self.st = mk[o], m["mod"][o].astype(np.int16), m["rem"][o].astype(np.int16), m["st"][o].astype(np.int16)
        # the ability rows' features, in the KA layout
        ok = a["step"] < T
        a = {k: v[ok] for k, v in a.items()}
        who, sl = a["who"].astype(np.int64), a["slot"].astype(np.int64)
        g = {k: a[k].astype(np.float32) for k in ("lvl", "ph", "cd", "mc", "ok", "ch", "hd", "ac", "au", "tg")}
        ab_beh = np.array([0] + [beh(n_) for n_ in ABILITIES], np.int64)
        ids = np.clip(a["ab"].astype(np.int64), 0, len(ab_beh) - 1)
        f = np.zeros((len(who), KA), np.float32)
        f[:, 0] = 1; f[:, 1] = who; f[np.arange(len(who)), 2 + sl] = 1
        o_ = 2 + NSLOT
        f[:, o_] = g["lvl"] / 4; f[:, o_ + 1] = g["lvl"] > 0; f[:, o_ + 2] = g["ph"]; f[:, o_ + 3] = g["cd"] >= 0
        f[:, o_ + 4] = np.maximum(g["cd"], 0) / 100; f[:, o_ + 5] = g["mc"] / 200; f[:, o_ + 6] = g["ok"]; f[:, o_ + 7] = g["ch"] / 5
        f[:, o_ + 8] = g["hd"]; f[:, o_ + 9] = g["ac"]; f[:, o_ + 10] = g["au"]
        for j, name in enumerate(BEH_BITS):
            f[:, o_ + 11 + j] = (ab_beh[ids] & BEH[name]) > 0
        th = who == 1  # theirs: the inputs are what the replay, the bot API and a human player all see; a human does not
        f[th, o_] = 0; f[th, o_ + 1] = 0  # see an enemy's ability levels, so their level and learnt, the mana cost (per
        f[th, o_ + 5] = 0; f[th, o_ + 6] = 0; f[th, o_ + 7] = 0  # level), castable and charges are 0; cooldown is already -1.
        if KV is not None and not KV_DEVICE:  # (never here) the KV row at the ability's level (unlearned and theirs: level 1's)
            lv = np.clip(np.where(th, 1, a["lvl"].astype(np.int64)), 0, ABKV.shape[1] - 1)
            f = np.concatenate([f, ABKV[np.clip(ids, 0, ABKV.shape[0] - 1), lv]], 1)
        ak = a["ep"] * T + a["step"].astype(np.int64)
        o = np.argsort(ak, kind="stable")
        self.ak, self.af, self.aid, self.aslot = ak[o], f[o].astype(np.float16), ids[o].astype(np.int32), (who * NSLOT + sl)[o]
        self.n_ab = len(ab_beh)  # ability ids incl. 0 unknown
        # each step's last cast click (item casts are filtered out in labels())
        ck = c["ep"] * T + c["step"].astype(np.int64)
        o = np.lexsort((c["dt"], ck)); last = np.r_[ck[o][1:] != ck[o][:-1], True][:len(o)]  # (no casts: empty)
        o = o[last]
        self.ck = ck[o]; self.c = {k: c[k][o] for k in ("ty", "slot", "item", "tgt", "px", "py")}
        hk = h["ep"] * T + h["step"].astype(np.int64)
        o = np.argsort(hk, kind="stable"); first = np.r_[True, hk[o][1:] != hk[o][:-1]][:len(o)]
        self.hk, self.hx, self.hy = hk[o][first], h["x"][o][first].astype(np.float64), h["y"][o][first].astype(np.float64)

    def mods(self, ids, ENT):
        """Each slot's unit's modifiers.

        Args:
            ids: [B] episode indices.
            ENT: [B, T, MAXU] int16, each slot's unit ent (NO_ENT empty).

        Returns:
            MI, MR, MS [B, T, MAXU, KMOD] int16: vocab id (0 none), remaining time, stacks; the unit's first KMOD
            modifiers in the table's order.
        """
        ids = np.asarray(ids, np.int64); B, T, U = ENT.shape
        MI = np.zeros((B, T, U, KMOD), np.int16); MR = np.zeros_like(MI); MS = np.zeros_like(MI)
        b, t, u = np.nonzero(ENT != NO_ENT)
        k = (ids[b] << 32) | (t.astype(np.int64) << 16) | (ENT[b, t, u].astype(np.int64) + 32768)
        lo, hi = np.searchsorted(self.mk, k), np.searchsorted(self.mk, k, "right")
        for j in range(KMOD):
            on = lo + j < hi; r = lo[on] + j
            MI[b[on], t[on], u[on], j] = self.mod[r]; MR[b[on], t[on], u[on], j] = self.rem[r]; MS[b[on], t[on], u[on], j] = self.st[r]
        return MI, MR, MS

    def abil(self, ids):
        """The episodes' ability tokens.

        Args:
            ids: [B] episode indices.

        Returns:
            A [B, T, NA, KA] float16 features, AI [B, T, NA] int32 ability ids, AM [B, T, NA] bool present.
        """
        ids = np.asarray(ids, np.int64); B, T = len(ids), self.T
        A = np.zeros((B, T, NA, self.af.shape[1]), np.float16); AI = np.zeros((B, T, NA), np.int32); AM = np.zeros((B, T, NA), bool)
        lo, hi = np.searchsorted(self.ak, ids * T), np.searchsorted(self.ak, ids * T + T)
        r = np.concatenate([np.arange(x, y) for x, y in zip(lo, hi)]) if B else np.zeros(0, np.int64)
        b = np.repeat(np.arange(B), hi - lo); t = self.ak[r] - ids[b] * T; k = self.aslot[r]
        A[b, t, k] = self.af[r]; AI[b, t, k] = self.aid[r]; AM[b, t, k] = True
        return A, AI, AM


    def labels(self, ids, ENT, Yt, AM):
        """The cast labels.

        A step gets them when it is a cast step (Yt == 4) whose last cast click is an ability (not an item) in one of
        our slots and that slot's token is present.

        Args:
            ids: [B] episode indices.
            ENT: [B, T, MAXU] each slot's unit ent.
            Yt: [B, T] the order-type labels.
            AM: [B, T, NA] bool, abil()'s presence.

        Returns:
            Ys, Yu, Yq [B, T] int32 (-1 none): our ability slot; the unit target's token (0 our hero, 1 theirs when in
            slot 1, else the unit's slot); a point target's move cell from our hero.
        """
        ids = np.asarray(ids, np.int64); B, T = Yt.shape
        Ys = np.full((B, T), -1, np.int32); Yu = np.full((B, T), -1, np.int32); Yq = np.full((B, T), -1, np.int32)
        b, t = np.nonzero(Yt == 4)
        k = ids[b] * T + t; j = np.minimum(np.searchsorted(self.ck, k), max(len(self.ck) - 1, 0))
        hit = (len(self.ck) > 0) & (self.ck[j] == k) if len(self.ck) else np.zeros(len(k), bool)
        b, t, j = b[hit], t[hit], j[hit]
        sl = self.c["slot"][j].astype(np.int64)
        on = (self.c["item"][j] == 0) & (sl >= 0) & (sl < NSLOT)
        on[on] = AM[b[on], t[on], sl[on]]
        b, t, j, sl = b[on], t[on], j[on], sl[on]
        Ys[b, t] = sl
        ty, tg = self.c["ty"][j].astype(np.int64), self.c["tgt"][j].astype(np.int64)
        u = ty == 6
        if u.any():
            E_ = ENT[b[u], t[u]].astype(np.int64)                       # [n, MAXU]
            eq = E_ == tg[u][:, None]
            Yu[b[u], t[u]] = np.where(eq.any(1), eq.argmax(1), -1)       # the heroes' -1 / -2 sit in slots 0 / 1
        q = ty == 5
        if q.any():
            hk = ids[b[q]] * T + t[q]; hj = np.minimum(np.searchsorted(self.hk, hk), len(self.hk) - 1)
            okh = self.hk[hj] == hk
            cell = _cell(self.c["px"][j[q]].astype(np.float64) - self.hx[hj], self.c["py"][j[q]].astype(np.float64) - self.hy[hj])
            Yq[b[q][okh], t[q][okh]] = cell[okh]
        return Ys, Yu, Yq


