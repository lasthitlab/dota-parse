"""One hero's observations of a replay, from its lane file alone: the rows of stepdata's units and ground tables.

Demo reads one replay's lane file (dotaparse.lane.load) for one side: our hero (the `ours` argument) against the enemy
mid hero (`them`), in the lane frame from our mid tier 1 toward theirs. Demo.episode(ep, start, seconds) cuts a window
into steps of STEP seconds, each step taking its nearest frame, and returns per step:

  units   our hero; their hero when alive and seen by our team; the lane creeps within VIEW of our hero (ours, and theirs
          when our team sees them); with towers=True each team's mid tier 1 and 2 (kind TOWER). The columns are
          stepdata.UNIT_COLS, then EXTRA_COLS, then STAT_COLS, and WORLD_COLS in Demo.world_rows.
  ground  the 32 ground heights around our hero (ground_rings_np) and our mana (stepdata.GROUND_COLS).

Demo.orders gives the window's orders of our hero in the label form stepdata.step_rows reads.

The observation holds only what a replay networks and the bot scripting API also gives. A replay has no attack target
(the bot API's GetAttackTarget has no networked counterpart), so in its place each unit carries its activity, the time
since its last attack and the attack projectiles launched at and by it (TE_Projectile). In the game a projectile shows in
GetIncomingTrackingProjectiles from the step of its caster's attack (306 of 308 measured launches), so the launch time is
the same in both. The flights' ends are not used: a replay's combat log has no damage between creeps, and speeds fitted
from the hits on heroes scatter (ranged creeps' median 1285 against 900).

EXTRA_COLS:
  act      the unit's activity (ACT_DOTA_*: m_NetworkActivity in the replay, GetAnimActivity in the bot API)
  lage     the time since its last attack in 1/30 s (LAGE_MAX: none or longer)
  inc      attack projectiles launched at it in the last INC_WINDOW s
  sp       1 when its last attack projectile was launched within SHOT_WINDOW s at a unit of the step's rows
  sx sy    that target's place less its own (lane frame)
STAT_COLS: the unit's attack stats (see the comment at STAT_COLS).

Where a replay and the game can differ: `seen` is the game's own visibility, the lane file's frame "vis" field (it
agreed with the bot API's in 98% of measured cases). The bot API also lists a projectile only where our team sees it,
which the launches here do not model.

horn_offset and horn_fields map stored frame times to true game time, measured from the horn.
"""
from __future__ import annotations

import bisect
import gzip
import itertools
import json
import math
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Any

from dotatables.vocab import ATTACK_ACTS, hero_key as _hero_key
from dotaparse.lane import MID_CENTRE, ORDER, Frame, Vision, load, mid_towers
from dotaparse import vocab
from dotaparse.stepdata import KIND, STEP, get_view, i16

INC_WINDOW = 1.0    # s: the launches at a unit counted
SHOT_WINDOW = 2.0   # s: a unit's last launch kept as its shot
LAGE_MAX = 255      # 1/30 s
EXTRA_COLS = ("act", "lage", "inc", "sp", "sx", "sy")
# each unit's attack, from the lane file's "s" lines and the game build's dotabc tables (vocab.unit_attack: attack point
# and projectile speed of the game's KV set; the bot API's GetAttackDamage,
# GetSecondsPerAttack, GetAttackPoint, GetAttackProjectileSpeed, GetAttackRange): damage (the mean of min and max, plus
# the bonus), seconds per attack (ms, at its attack speed), attack point (ms, the KV value: GetAttackPoint does not scale
# it with attack speed), projectile speed (0 melee), range, armor x 10 (a creep's; 0 for a hero: the bot API gives no
# hero armor). All 0 from a lane file without "s" lines.
STAT_COLS = ("dmg", "spa", "apt", "proj", "rng", "armor")
KIND_LETTER = {2: "m", 3: "r", 4: "s"}
# the mid towers' rows (kind TOWER): each team's mid tier 1 and 2 while alive, wherever they are (the bot API's
# GetTower; the replay's towers). Without them a policy cannot see the towers that kill it in a whole game. What a replay
# networks of a tower is its place, health and attack projectiles (the launches); the rest is constant: max health and
# the attack stats of the game's KV set (dotabc game.json "towers", from npc_units.txt *_tower1_mid, *_tower2_mid: damage
# the mean of min and max, seconds per attack x 1000 at base attack speed, attack point, projectile, range, armor x 10;
# tower_stats), no activity, no last attack time, facing 0, height the ground's
TOWER = 5


def tower_stats(kvs: str) -> dict[int, dict]:
    """The mid towers' max health and attack stats by tier: {tier: {"hp", "stats": STAT_COLS' values}}."""
    return {int(k): {"hp": v["hp"], "stats": tuple(v[c] for c in ("dmg", "spa", "apt", "proj", "rng", "armor"))}
            for k, v in vocab.game(kvs)["towers"].items()}


RUNE = 6  # a rune spot's row (written by dotaparse.build, see dotaparse.rune_obs)
WORLD_COLS = ("wx", "wy", "wfx", "wfy", "wsx", "wsy")  # Demo.world_rows: world place, facing x 100, shot target less place


def mid_tower_tiers(frame: dict) -> dict[int, tuple[int, int]]:
    """A frame's mid tier 1 and 2 towers.

    Each team's towers on the mid diagonal (|x - y| < 1500) are ranked by distance from the middle of the map; the
    nearest is tier 1 (as dotaparse.lane.mid_towers), the next tier 2.

    Args:
        frame: a lane file frame line (uses "tw").

    Returns:
        {entity: (team, tier)}.
    """
    out = {}
    for team in (2, 3):
        ts = sorted((math.hypot(x - MID_CENTRE[0], y - MID_CENTRE[1]), ent) for ent, tm, x, y, hp, tgt in frame["tw"] if tm == team and abs(x - y) < 1500)
        for tier, (_, ent) in enumerate(ts[:2], 1):
            out[ent] = (team, tier)
    return out


def hero_key(cls: str) -> str:
    """A hero's entity class to its KV name (dotabc's vocab/heroes.json).

    dotabc.consts.hero_key (CDOTA_Unit_Hero_KeeperOfTheLight -> keeper_of_the_light), required to be known.

    Raises:
        KeyError: when the hero is not in dotabc's hero list.
    """
    k = _hero_key(cls)
    if not k:
        raise KeyError(f"no KV for {cls}")
    return k


@lru_cache(maxsize=None)
def ground_grid(path: str) -> tuple[int, int, int, list[list[int]]]:
    """The ground height grid (origin, step, cells, rows): rows[gy][gx] is the height at (origin + gx step, origin + gy step).

    Args:
        path: the grid's JSON file (gzip-compressed when its name ends .gz), {"origin": int, "step": int, "cells": int,
            "rows": [[int] * cells] * cells}: maps.ground_file of the game's build (the shipped grid of its map, or
            $DOTAPARSE_GROUND). See docs/inputs.md.
    """
    p = Path(path)
    g = json.loads(gzip.decompress(p.read_bytes()) if p.name.endswith(".gz") else p.read_bytes())
    origin, step, cells, rows = int(g["origin"]), int(g["step"]), int(g["cells"]), [[int(v) for v in r] for r in g["rows"]]
    if len(rows) != cells or any(len(r) != cells for r in rows):
        raise ValueError(f"{p}: rows are not {cells} x {cells}")
    return origin, step, cells, rows


@lru_cache(maxsize=None)
def _ground_np(path: str):
    """ground_grid as a numpy array, plus the 32 ground sample offsets (da along, db across) of ground_rings_np."""
    import numpy as np
    origin, step, cells, rows = ground_grid(path)
    ang = np.repeat(np.arange(16) * math.pi / 8, 2); r = np.tile([200.0, 400.0], 16)
    da = r * np.array([math.cos(a) for a in ang]); db = r * np.array([math.sin(a) for a in ang])  # math's cos/sin, not numpy's, for bit-identical values
    return origin, step, cells, np.asarray(rows, np.int64), da, db


def ground_rings_np(xs, ys, d: tuple[float, float], l: tuple[float, float], ground: str):
    """The ground heights around each point, in the lane frame.

    Sample k * 2 + j lies at radius (200, 400)[j] in direction k * 22.5 degrees from `along` toward `across`, and reads
    the nearest ground grid cell (clipped to the grid).

    Args:
        xs, ys: the points' world coordinates.
        d: the lane frame's `along` unit vector (Frame.dir).
        l: its `across` unit vector (Frame.left).
        ground: the ground grid's file (ground_grid).

    Returns:
        int64 [points, 32], clipped to the int16 range.
    """
    import numpy as np
    origin, step, cells, G, da, db = _ground_np(ground)
    x, y = np.asarray(xs, np.float64)[:, None], np.asarray(ys, np.float64)[:, None]
    wx = x + d[0] * da + l[0] * db
    wy = y + d[1] * da + l[1] * db
    gx = np.clip(np.rint((wx - origin) / step).astype(np.int64), 0, cells - 1)
    gy = np.clip(np.rint((wy - origin) / step).astype(np.int64), 0, cells - 1)
    return np.clip(G[gy, gx], -32768, 32767).astype(np.int64).reshape(-1, len(da))


SHARED = ("vision", "times", "K", "launches", "launch_t", "stat_t", "stat_v", "anim_t", "anim_r")  # Demo's per-replay state, shared by both sides


class Demo:
    """One replay seen from one side, with what the observation needs.

    Holds the lane frame from our side, the server clock's offset (K), the attack projectiles' launches, the units'
    attack stats and attack animations. The per-replay part (SHARED) is computed once and
    stored in `data`, so two Demos built from the same parsed data (one per side) share it.

    Args:
        path: the lane file; read only when `data` is None.
        ours: our hero's entity.
        them: the enemy mid hero's entity.
        towers: add the mid towers' rows (TOWER).
        data: an already parsed lane file (dotaparse.lane.load's dict); it gains cached fields.
        kvs: the game's KV set (vocab.kv_set of its build): the attack point and projectile speed of its tables.
        ground: the ground grid's file of the game's map (maps.ground_file of its build).
    """

    def __init__(self, path: Path, ours: int, them: int, towers: bool = False, data: dict | None = None, *, kvs: str, ground: str):
        self.attack = vocab.unit_attack(kvs)  # the game build's attack points and projectile speeds
        self.tower_stats = tower_stats(kvs)
        self.ground = ground
        data = data if data is not None else load(path)  # (callers pass one parse for both sides)
        self.heroes, self.frames, ev = data["heroes"], data["frames"], data["ev"]
        self.ours, self.them = ours, them
        self.towers = towers  # the mid towers' rows (TOWER)
        self.world_rows = None  # set by episode(): its units' world-frame values [units, WORLD_COLS]
        self.us = self.heroes[ours]["team"]
        towers = mid_towers(next(f for f in self.frames if f["t"] >= 0))
        self.lane = Frame(towers[self.us], towers[5 - self.us])
        self.tower_tiers = mid_tower_tiers(next(f for f in self.frames if f["t"] >= 0))
        shared = data.get("_demo")  # the replay's own state (not a side's): computed once for both sides
        if shared is None:
            self.vision = Vision(ev.get("v", []))
            self.times = [f["t"] for f in self.frames]
            self.K = self.clock()
            self.launches = self.attack_launches(ev)
            self.launch_t = [x[2] for x in self.launches]
            self.stat_t: dict[int, list[float]] = defaultdict(list)
            self.stat_v: dict[int, list[list[float]]] = defaultdict(list)
            for x in sorted(ev.get("s", []), key=lambda x: x["t"]):
                self.stat_t[x["ent"]].append(x["t"]); self.stat_v[x["ent"]].append(x["v"])
            self.anim_t: dict[int, list[float]] = defaultdict(list)
            self.anim_r: dict[int, list[float]] = defaultdict(list)
            for x in sorted(ev.get("a", []), key=lambda x: x["t"]):
                if x["act"] in ATTACK_ACTS:
                    self.anim_t[x["e"]].append(x["t"]); self.anim_r[x["e"]].append(x["rate"])
            data["_demo"] = {k: getattr(self, k) for k in SHARED}
        else:
            for k in SHARED:
                setattr(self, k, shared[k])
        self._shared = data["_demo"]  # (where _flat caches the replay's arrays for episode())

    def who(self, i: int) -> dict[int, tuple[str, int]]:
        """Frame i's units: entity -> (kind, team), kind "h" a hero, "m" "r" "s" a lane creep, "t" a tower.

        Entity indices are reused (a creep's after its death), so a kind holds at that frame only.
        """
        f = self.frames[i]
        out = {h[0]: ("h", self.heroes[h[0]]["team"]) for h in f["h"] if h[0] in self.heroes}
        out.update({c[0]: (c[2], c[1]) for c in f["c"]})
        out.update({tw[0]: ("t", tw[1]) for tw in f["tw"]})
        return out

    def clock(self) -> float:
        """The server clock's offset from frame time t (K: server time = t + K).

        Every change of a unit's last attack time gives (new last attack time - the frame's t); K is their 99th
        percentile, because a change shows up to 3 ticks after the attack.

        Raises:
            ValueError: when no unit's last attack time changes in the lane file.
        """
        last: dict[int, float] = {}
        d = []
        for f in self.frames:
            for u in [(h[0], h[10]) for h in f["h"]] + [(c[0], c[9]) for c in f["c"]]:
                if u[0] in last and u[1] != last[u[0]] and u[1] > 0:
                    d.append(u[1] - f["t"])
                last[u[0]] = u[1]
        if not d:
            raise ValueError("no unit's last attack time changes in the lane file")
        d.sort()
        return d[int(0.99 * (len(d) - 1))]

    def attack_launches(self, ev: dict) -> list[tuple[int, int, float]]:
        """The attack projectiles whose source and target are both units of the launch's frame (who()).

        Returns:
            [(src, tgt, t)] in time order.
        """
        out = []
        for p in ev["p"]:
            if p["atk"]:
                w = self.who(self.frame_index(p["t"]))
                if p["src"] in w and p["tgt"] in w:
                    out.append((p["src"], p["tgt"], p["t"]))
        out.sort(key=lambda x: x[2])
        return out

    def stat_at(self, ent: int, t: float) -> list[float] | None:
        """The unit's last "s" line value at or before t, or None."""
        i = bisect.bisect_right(self.stat_t.get(ent, []), t + 1e-3) - 1
        return self.stat_v[ent][i] if i >= 0 else None

    def stats(self, ent: int, kind: int, t: float) -> tuple[int, ...]:
        """The STAT_COLS of a unit at t.

        A hero's attack speed is 100 + agility, plus whatever its last attack's animation rate showed beyond its agility
        at that time (items); a creep's is 100. Towers take tower_stats.

        Returns:
            (dmg, spa, apt, proj, rng, armor) as ints; all 0 without an "s" line.
        """
        v = self.stat_at(ent, t)
        if kind == TOWER:
            return self.tower_stats[self.tower_tiers[ent][1]]["stats"]
        if v is None:
            return (0,) * len(STAT_COLS)
        dmin, dmax, bonus, rng, bat, armor, agi = v
        if kind <= 1:
            kv = self.attack["hero"][hero_key(self.heroes[ent]["class"])]
            speed = (100 + agi) / 100
            j = bisect.bisect_right(self.anim_t.get(ent, []), t + 1e-3) - 1
            if j >= 0:
                then = self.stat_at(ent, self.anim_t[ent][j])
                speed += max(0.0, self.anim_r[ent][j] - (100 + (then[6] if then else agi)) / 100)
            armor = 0.0
        else:
            kv, speed = self.attack["creep"][KIND_LETTER[kind]], 1.0
        return (int(round((dmin + dmax) / 2 + bonus)), int(round(1000 * bat / speed)), int(round(1000 * kv["point"])),
                int(kv["proj"]), int(rng), int(round(10 * armor)))

    def frame_index(self, t: float) -> int:
        """The index of the first frame at or after t (the last frame if none)."""
        return min(bisect.bisect_left(self.times, t - 1e-3), len(self.frames) - 1)

    def _flat(self):
        """The replay's frames as flat arrays for episode(), built once per replay (both sides' Demos share it).

        Holds each frame's lane creeps (cnt, coff offsets and one array per field), each team's visibility as sorted keys
        frame << 24 | ent, and the vision lines' unit heights (sorted keys line << 24 | ent, the last row of an entity
        in a line).

        Raises:
            ValueError: a frame without "vis" or a creep row without its 10 fields (docs/raw-format.md).
        """
        import numpy as np
        sh = self._shared
        if "_flat" in sh:
            return sh["_flat"]
        frames = self.frames
        if not frames or any("vis" not in f for f in frames):
            raise ValueError("lane file: no frames, or a frame without its vis field")
        cl = [f["c"] for f in frames]
        cnt = np.fromiter(map(len, cl), np.int64, len(cl))
        flat = list(itertools.chain.from_iterable(cl))
        if any(len(c) != 10 for c in flat):
            raise ValueError("lane file: a creep row without its 10 fields")
        fl = {"cnt": cnt, "coff": np.concatenate([[0], np.cumsum(cnt)]).astype(np.int64)}
        cols = list(zip(*flat)) if flat else [()] * 10
        for k, (name, dt) in enumerate((("ent", np.int64), ("team", np.int64), ("kind", None), ("x", np.float64), ("y", np.float64),
                                        ("h", np.float64), ("mh", np.float64), ("act", np.int64), ("yaw", np.float64), ("lat", np.float64))):
            fl[name] = np.array([KIND.get(v, 2) for v in cols[k]], np.int64) if dt is None else np.array(cols[k], dt).reshape(-1)
        for team in (2, 3):
            tk = str(team)
            vs = [f["vis"].get(tk, f["vis"].get(team, ())) for f in frames]
            fidx = np.repeat(np.arange(len(frames), dtype=np.int64), np.fromiter(map(len, vs), np.int64, len(vs)))
            fl[f"vis{team}"] = np.sort((fidx << 24) | np.fromiter(itertools.chain.from_iterable(vs), np.int64, len(fidx)))
        lines = self.vision.lines
        if lines:
            us_ = [v["u"] for v in lines]
            li = np.repeat(np.arange(len(lines), dtype=np.int64), np.fromiter(map(len, us_), np.int64, len(us_)))
            ue = np.fromiter((u[0] for uu in us_ for u in uu), np.int64, len(li))
            uz = np.fromiter((u[4] for uu in us_ for u in uu), np.float64, len(li))
            key = (li << 24) | ue
            o = np.argsort(key, kind="stable")
            ks = key[o]
            last = np.append(ks[1:] != ks[:-1], True) if len(ks) else np.zeros(0, bool)  # (a line's dict: the last unit row)
            fl["zkey"], fl["zval"] = ks[last], uz[o][last]
        else:
            fl["zkey"], fl["zval"] = np.zeros(0, np.int64), np.zeros(0, np.float64)
        sh["_flat"] = fl
        return fl

    def episode(self, ep: int, start: float, seconds: float, rings: bool = True) -> tuple[dict | None, Any, int]:
        """The units' and the ground's rows of a window.

        Each step takes its nearest frame; steps stop early when the replay ends. The rows of a step are our hero, theirs,
        the nearby lane creeps in the frame's order and the mid towers. Heroes' and towers' rows are gathered per step;
        the creeps, launches, heights and remaining columns are computed for the whole window at once (_flat's arrays),
        facing and stats memoised from facing() and stats().

        Args:
            ep: the episode index written into the rows.
            start: the window's start (frame time, s).
            seconds: the window's length.

        Returns:
            (units, grounds, n). units: {column: int64 array} in stepdata.UNIT_COLS + EXTRA_COLS + STAT_COLS order plus
            _ent (the row's entity) and _t (its frame's t, float64), None without rows; also sets world_rows. grounds:
            int64 [steps, stepdata.GROUND_COLS]. n: the window's steps.
        """
        import numpy as np
        fl = self._flat()
        ours, them, us, tiers = self.ours, self.them, self.us, self.tower_tiers
        grounds = []
        n = 0
        times = np.asarray(self.times, np.float64)
        n_max = int(round(seconds / STEP))
        if n_max > 0 and len(times):
            targets = start + np.arange(n_max, dtype=np.float64) * STEP
            FI_all = np.minimum(np.searchsorted(times, targets - 1e-3, side="left"), len(times) - 1)
            bad = np.flatnonzero(times[FI_all] < targets - STEP)
            J = int(bad[0]) if len(bad) else n_max
            FI = FI_all[:J]
            fi = FI.tolist()
            n = J
        else:
            FI = np.zeros(0, np.int64)
            fi = []
            J = 0
            n = 0
        self._last_fi = fi
        mxy, ok = [], np.zeros(J, bool)
        H = []  # heroes' and towers' rows: (j, cat, order, ent, kind, side, x, y, health, max, act, yaw, lat, seen)
        if J and self.vision.times:
            v_times = self._shared.get("_vtimes")
            if v_times is None:
                v_times = self._shared["_vtimes"] = np.asarray(self.vision.times, np.float64)
            VI_arr = np.minimum(np.searchsorted(v_times, times[FI] - 1e-3, side="left"), len(v_times) - 1)
        else:
            VI_arr = np.full(J, -1, np.int64)
        self._last_vi = VI_arr.tolist()
        us_k, them_k = str(us), str(5 - us)
        them_t = 5 - us
        lane_call = self.lane
        frames = self.frames
        towers_on = self.towers
        tower_stats = self.tower_stats
        for j, k in enumerate(fi):
            f = frames[k]
            hs = f.get("_hs")
            if hs is None:
                hs = f["_hs"] = {h[0]: h for h in f["h"]}  # (the last a hero, as episode's)
            me = hs.get(ours)
            mxy.append(lane_call(me[1], me[2]) if me is not None else (0.0, 0.0))
            if me is None:
                continue
            ok[j] = True
            vis = f["vis"]
            vus = vis.get(us_k)
            if vus is None:
                vus = vis.get(us, ())
            vthem = vis.get(them_k)
            if vthem is None:
                vthem = vis.get(them_t, ())
            H.append((j, 0, 0, ours, 0, 0, me[1], me[2], me[3], me[4], me[8], me[9], me[10], ours in vthem))
            if them in hs and hs[them][7] and them in vus:
                h = hs[them]
                H.append((j, 0, 1, them, 1, 1, h[1], h[2], h[3], h[4], h[8], h[9], h[10], True))
            if towers_on:
                for q, tw in enumerate(f["tw"]):
                    if tw[0] in tiers and tw[4] > 0:
                        team, tier = tiers[tw[0]]
                        tv = team == us or tw[0] in vus  # the bot API's GetHealth of their tower out of our sight: -1
                        H.append((j, 2, q, tw[0], TOWER, 0 if team == us else 1, tw[2], tw[3], tw[4] if tv else 0, tower_stats[tier]["hp"],
                                  0, 0.0, 0, tv))
            grounds.append((ep, j, me[1], me[2], i16(me[5])))
        # the ground's rows as an int64 array [steps, stepdata.GROUND_COLS]: ep step, the 32 samples, our mana
        rest = np.array([(g[0], g[1], g[4]) for g in grounds], np.int64).reshape(len(grounds), 3)
        if rings:
            rings_arr = ground_rings_np([g[2] for g in grounds], [g[3] for g in grounds], self.lane.dir, self.lane.left, self.ground)
            grounds = np.concatenate([rest[:, :2], rings_arr, rest[:, 2:]], 1)
        else:
            grounds = rest
        # the lane creeps within VIEW of our hero (episode's operations): the steps' frames' creeps, gathered
        cnt = fl["cnt"][FI] if J else np.zeros(0, np.int64)
        tot = int(cnt.sum())
        jj = np.repeat(np.arange(J, dtype=np.int64), cnt)
        first = np.concatenate([[0], np.cumsum(cnt)[:-1]]).astype(np.int64) if J else np.zeros(0, np.int64)
        idx = np.arange(tot, dtype=np.int64) - np.repeat(first, cnt) + np.repeat(fl["coff"][:-1][FI] if J else first, cnt)
        kept = np.zeros(0, np.int64)
        if tot:
            M = np.repeat(np.array(mxy, dtype=np.float64), cnt, axis=0)
            o, d, l = self.lane.own, self.lane.dir, self.lane.left
            px, py = fl["x"][idx] - o[0], fl["y"][idx] - o[1]
            dA, dB = px * d[0] + py * d[1] - M[:, 0], px * l[0] + py * l[1] - M[:, 1]
            D = np.hypot(dA, dB)
            view_r = float(get_view())
            keep = ~(D > view_r)
            for i in np.flatnonzero(np.abs(D - view_r) < 1e-6).tolist():
                keep[i] = not (math.hypot(float(dA[i]), float(dB[i])) > view_r)
            kept = np.flatnonzero(keep)
        kj, kc = jj[kept], idx[kept]
        ours = fl["team"][kc] == us
        vkey = (FI[kj] << 24) | fl["ent"][kc]
        vs = fl[f"vis{us}"]
        pos = np.searchsorted(vs, vkey)
        seen_c = (pos < len(vs)) & (vs[np.minimum(pos, max(len(vs) - 1, 0))] == vkey) if len(vs) else np.zeros(len(vkey), bool)
        sel = ok[kj] & (ours | seen_c)
        kj, kc, ours = kj[sel], kc[sel], ours[sel]
        nc = len(kc)
        Hc = list(zip(*H)) if H else [()] * 14
        hj = np.array(Hc[0], np.int64)
        j_ = np.concatenate([hj, kj])
        cat = np.concatenate([np.array(Hc[1], np.int64), np.ones(nc, np.int64)])
        order = np.concatenate([np.array(Hc[2], np.int64), kept[sel]])
        perm = np.lexsort((order, cat, j_))
        N = len(perm)
        if N == 0:
            self.world_rows = np.zeros((0, len(WORLD_COLS)), np.int64)
            return None, grounds, n

        def col(k, cname, dt):
            return np.concatenate([np.array(Hc[k], dt).reshape(-1), fl[cname][kc].astype(dt)])[perm]
        J_ = j_[perm]
        E = col(3, "ent", np.int64)
        K_ = col(4, "kind", np.int64)
        SIDE = np.concatenate([np.array(Hc[5], np.int64), np.where(ours, 0, 1)])[perm]
        X, Y = col(6, "x", np.float64), col(7, "y", np.float64)
        Hh, MH = col(8, "h", np.float64), col(9, "mh", np.float64)
        ACT = col(10, "act", np.int64)
        YAW = col(11, "yaw", np.float64)
        LAT = col(12, "lat", np.float64)
        SEEN = np.concatenate([np.array(Hc[13], bool), np.ones(nc, bool)])[perm].astype(np.int64)
        FT = times[FI][J_]
        tower = K_ == TOWER
        # heights: the step's vision line's (the last unit row of an entity), else the ground's
        VI = VI_arr[J_]
        zk, zv = fl["zkey"], fl["zval"]
        zq = (VI << 24) | E
        zp = np.searchsorted(zk, zq)
        zfound = ((zp < len(zk)) & (zk[np.minimum(zp, max(len(zk) - 1, 0))] == zq) if len(zk) else np.zeros(N, bool)) & ~tower
        # the launches at each row's entity in the last INC_WINDOW, its last shot's target in SHOT_WINDOW (the step's rows)
        rk = (J_ << 24) | E
        ro = np.argsort(rk, kind="stable")
        rs = rk[ro]
        rlast = np.append(rs[1:] != rs[:-1], True)
        ukeys, urow = rs[rlast], ro[rlast]  # (step, entity) -> its last row

        def lookup(keys, q):
            p_ = np.searchsorted(keys, q)
            hit = (p_ < len(keys)) & (keys[np.minimum(p_, max(len(keys) - 1, 0))] == q) if len(keys) else np.zeros(len(q), bool)
            return p_, hit
        la = self._shared.get("_launches_np")
        if la is None:
            la = self._shared["_launches_np"] = (
                np.asarray(self.launch_t, np.float64),
                np.array([x[0] for x in self.launches], np.int64),
                np.array([x[1] for x in self.launches], np.int64),
            )
        Lt, Ls, Lg = la
        okj = np.flatnonzero(ok)
        ftj = times[FI[okj]]
        hi = np.searchsorted(Lt, ftj + 1e-3, side="right")

        def pairs(window):
            lo = np.searchsorted(Lt, ftj - window + 1e-3, side="right")
            c = np.maximum(hi - lo, 0)
            pj = np.repeat(okj, c)
            pl = np.arange(int(c.sum()), dtype=np.int64) - np.repeat(np.concatenate([[0], np.cumsum(c)[:-1]]).astype(np.int64), c) + np.repeat(lo, c)
            return pj, pl
        INC = np.zeros(N, np.int64)
        pj, pl = pairs(INC_WINDOW)
        if len(pj):
            pk = (pj << 24) | Lg[pl]
            _, hit = lookup(ukeys, pk)
            ik, ic = np.unique(pk[hit], return_counts=True)
            p_, hit = lookup(ik, rk)
            INC[hit] = np.minimum(255, ic[p_[hit]])
        TG = np.full(N, -1, np.int64)
        pj, pl = pairs(SHOT_WINDOW)
        if len(pj):
            sk = (pj << 24) | Ls[pl]  # (in the launches' time order a step: the last one stays)
            so = np.argsort(sk, kind="stable")
            ss = sk[so]
            sl = np.append(ss[1:] != ss[:-1], True)
            skeys, stgt = ss[sl], Lg[pl][so][sl]
            p_, hit = lookup(skeys, rk)
            tq = (J_[hit] << 24) | stgt[p_[hit]]
            p2, hit2 = lookup(ukeys, tq)
            t_ = np.full(len(tq), -1, np.int64)
            t_[hit2] = urow[p2[hit2]]
            TG[hit] = t_
        el, kl_, ftl = E.tolist(), K_.tolist(), FT.tolist()
        memo = self.__dict__.setdefault("_stats_memo_d", {})
        stat_t, anim_t = self.stat_t, self.anim_t
        stats_fn = self.stats
        bisect_r = bisect.bisect_right
        c_stats = []
        for e, k, t in zip(el, kl_, ftl):
            if k == TOWER:
                c_stats.append(tower_stats[tiers[e][1]]["stats"])
                continue
            st = stat_t.get(e)
            if not st:
                i = -1
            elif len(st) == 1:
                i = 0 if st[0] <= t + 1e-3 else -1
            else:
                i = bisect_r(st, t + 1e-3) - 1
            if k <= 1:
                at_ = anim_t.get(e)
                j = bisect_r(at_, t + 1e-3) - 1 if at_ else -1
            else:
                j = -2
            key = (e, k, i, j)
            v = memo.get(key)
            if v is None:
                v = memo[key] = tuple(stats_fn(e, k, t))
            c_stats.append(v)

        def i16v(v):
            return np.clip(np.rint(v), -32768, 32767).astype(np.int64)
        o, d, l = self.lane.own, self.lane.dir, self.lane.left
        px, py = X - o[0], Y - o[1]  # Frame.__call__
        A, B = px * d[0] + py * d[1], px * l[0] + py * l[1]
        origin, gstep, cells, _ = ground_grid(self.ground)  # the ground height under each unit
        G = _ground_np(self.ground)[3]
        gx = np.clip(np.rint((X - origin) / gstep), 0, cells - 1).astype(np.int64)
        gy = np.clip(np.rint((Y - origin) / gstep), 0, cells - 1).astype(np.int64)
        Z = i16v(np.where(zfound, zv[np.minimum(zp, max(len(zv) - 1, 0))] if len(zv) else 0.0, G[gy, gx].astype(np.float64)))
        hp = np.rint(255 * Hh / np.maximum(1, MH)).astype(np.int64)
        raw = np.where(K_ >= 2, np.minimum(65535, Hh).astype(np.int64), 0)
        lage = np.where(LAT <= 0, LAGE_MAX, np.clip(np.rint((FT + self.K - LAT) * 30), 0, LAGE_MAX)).astype(np.int64)
        has = TG >= 0
        TGi = np.where(has, TG, 0)
        sx = np.where(has, i16v(A[TGi] - A), 0)
        sy = np.where(has, i16v(B[TGi] - B), 0)
        row_ent = np.where(K_ == 0, -1, np.where(K_ == 1, -2, E))
        # the world & lane frame's facing: cos, sin of the yaw x 100
        rad = np.radians(np.where(tower, 0.0, YAW))
        cos_r, sin_r = np.cos(rad), np.sin(rad)
        wfx = np.where(tower, 0, np.clip(np.rint(100 * cos_r), -100, 100)).astype(np.int64)
        wfy = np.where(tower, 0, np.clip(np.rint(100 * sin_r), -100, 100)).astype(np.int64)
        lfx = np.where(tower, 0, np.clip(np.rint(100 * (cos_r * d[0] + sin_r * d[1])), -100, 100)).astype(np.int64)
        lfy = np.where(tower, 0, np.clip(np.rint(100 * (cos_r * l[0] + sin_r * l[1])), -100, 100)).astype(np.int64)
        self.world_rows = np.stack([i16v(X), i16v(Y), wfx, wfy, np.where(has, i16v(X[TGi] - X), 0), np.where(has, i16v(Y[TGi] - Y), 0)], 1)
        ST = np.fromiter(itertools.chain.from_iterable(c_stats), np.int64, len(STAT_COLS) * N).reshape(N, len(STAT_COLS))
        units = {"ep": np.full(N, ep, np.int64), "step": J_, "ent": row_ent, "kind": K_, "side": SIDE, "x": i16v(A), "y": i16v(B),
                 "z": Z, "hp": hp, "health": raw, "seen": SEEN, "fx": lfx, "fy": lfy,
                 "act": ACT, "lage": lage, "inc": INC, "sp": has.astype(np.int64), "sx": sx.astype(np.int64), "sy": sy.astype(np.int64),
                 **{c: ST[:, j] for j, c in enumerate(STAT_COLS)}, "_ent": E, "_t": FT}
        return units, grounds, n

    def _stats_memo(self, ent: int, kind: int, t: float) -> tuple[int, ...]:
        """stats(ent, kind, t), memoised by what it reads: the unit's stat line and (a hero) its last attack's rate line."""
        if kind == TOWER:
            return self.tower_stats[self.tower_tiers[ent][1]]["stats"]
        i = bisect.bisect_right(self.stat_t.get(ent, []), t + 1e-3) - 1
        j = bisect.bisect_right(self.anim_t.get(ent, []), t + 1e-3) - 1 if kind <= 1 else -2
        memo = self.__dict__.setdefault("_stats_memo_d", {})
        key = (ent, kind, i, j)
        v = memo.get(key)
        if v is None:
            v = memo[key] = tuple(self.stats(ent, kind, t))
        return v

    def facing(self, yaw: float) -> tuple[int, int]:
        """A yaw (degrees, world) as a facing in the lane frame: (along, across) x 100, each clipped to [-100, 100]."""
        wx, wy = math.cos(math.radians(yaw)), math.sin(math.radians(yaw))
        fa = wx * self.lane.dir[0] + wy * self.lane.dir[1]
        fb = wx * self.lane.left[0] + wy * self.lane.left[1]
        return max(-100, min(100, int(round(100 * fa)))), max(-100, min(100, int(round(100 * fb))))

    def hero_clicks(self, ev_orders: list[dict]) -> list[tuple[dict, int]]:
        """Every order that commands our hero, in file order, with its within-tick index (orders() must have run on
        the same ev_orders). The index of an order in this list is the "cid" orders() gives it."""
        return list(zip(self._mine, self._mine_seq))

    def orders(self, start: float, seconds: float, ev_orders: list[dict], align: bool = False) -> list[dict[str, Any]]:
        """Our hero's orders in the window, in the label form stepdata.step_rows reads.

        Each order is a dict: dt (from the window's start), order (ORDER's name), t_click, ty, ab, otgt, and when known
        pos (lane frame) and wpos (world), target "h" (an attack on their hero) or target_ent (another target's
        entity), cid (its index in hero_clicks()), seq (its
        index among its player's orders of the same tick) and nu (the other units the order commands).

        Args:
            start: the window's start (frame time, s).
            seconds: the window's length.
            ev_orders: the lane file's "o" lines.
            align: put each order at the last step whose frame is before it, because the bot sees, then orders.
                Rounding to the nearest step instead put 57% of attack onsets on a frame after the click, which already
                shows the swing. Orders before the window's first frame are then dropped.

        Returns:
            The orders in file order.
        """
        out = []
        key = (id(ev_orders), len(ev_orders))
        if getattr(self, "_mine_key", None) != key:  # our hero's orders, computed once, in the file's order, and their times
            self._mine_key = key
            self._mine = [o for o in ev_orders if self.ours in o["units"]]
            self._mine_t = [o["t"] for o in self._mine]
            sh = self._shared
            if sh.get("_seq_key") != key:
                seq, tick = {}, {}  # an order's index among its player's orders of the same tick, in file order
                for o in ev_orders:
                    k = (o.get("pl"), o["t"]); s_ = tick.get(k, 0); seq[id(o)] = s_; tick[k] = s_ + 1
                sh["_seq_key"] = key; sh["_seq"] = seq
            seq = sh["_seq"]
            self._mine_seq = [seq[id(o)] for o in self._mine]
            self._mine_cid = {id(o): i for i, o in enumerate(self._mine)}
            self._mine_sorted = all(a <= b for a, b in zip(self._mine_t, self._mine_t[1:]))
        mine = self._mine
        if self._mine_sorted:  # the window's orders by bisection, not a scan of every order of the match
            mine = mine[bisect.bisect_left(self._mine_t, start - 1e-3):bisect.bisect_left(self._mine_t, start + seconds)]
        for o in mine:
            if not (start - 1e-3 <= o["t"] < start + seconds):
                continue
            dt = round(o["t"] - start, 3)
            if align:
                s = int((o["t"] - start) / STEP) + 1
                while s >= 0 and self.frames[self.frame_index(start + s * STEP)]["t"] >= o["t"] - 1e-3:
                    s -= 1
                if s < 0:
                    continue
                dt = round(s * STEP, 3)
            x = {"dt": dt, "order": ORDER.get(o["type"], str(o["type"])), "t_click": o["t"],
                 "ty": o["type"], "ab": o.get("ab", -1), "otgt": o.get("tgt", 0)}  # for dotaparse.build's casts (step_rows ignores them)
            cid = self._mine_cid[id(o)]  # the click's identity and source fields, carried to the label tables
            x.update(cid=cid, seq=min(255, self._mine_seq[cid]), nu=min(255, len(o["units"]) - 1))
            pos = o["pos"]
            if not pos and o["type"] == 2 and o.get("tgt") is not None:  # move to a unit: its position at the label's frame
                f = self.frames[self.frame_index(start + dt)]
                pos = next(([h[1], h[2]] for h in f["h"] if h[0] == o["tgt"]), None) or next(([c[3], c[4]] for c in f["c"] if c[0] == o["tgt"]), None)
            if pos:
                x["pos"] = [round(v) for v in self.lane(*pos[:2])]
                x["wpos"] = [round(v) for v in pos[:2]]  # (the world frame's labels)
            if o["type"] == 4:
                if o["tgt"] == self.them:
                    x["target"] = "h"
                else:
                    x["target_ent"] = o["tgt"]
            out.append(x)
        return out


def horn_offset(frames: list[dict]) -> float:
    """The shift from stored frame time to true game time: true t = stored t + horn_offset.

    The parser's Lane, Items and Abilities share one game clock, undefined until the horn sets m_flGameStartTime, and
    write from t >= -90, so a whole replay's first frame is at the horn.

    Args:
        frames: the lane file's frames.

    Returns:
        -t of the first frame.

    Raises:
        ValueError: when the first frame cannot be the horn (after 0, or at the -90 cut-off, i.e. clipped); no
            constant shift is made up.
    """
    t0 = frames[0]["t"] if frames else math.nan
    # (with the clock on the server's ticks, t is game time and the first frame is 0 or a snapshot after it, ~0.033 s;
    # shifted by -t0 so the first frame is 0)
    if not -89.9 < t0 <= 0.1:
        raise ValueError(f"no horn in the capture: first frame t {t0}")
    return -t0


def horn_fields(m: str, side: str, start: float, offset: float) -> dict:
    """An episode's id and stored start.

    The episode is placed in true time: every lookup (frames, orders, sidecars) is at the stored start (start - offset),
    the id carries that stored start to 6 decimals (item_obs.episode_rows reads it back), and true_start_s, offset_s and
    clock_basis are recorded.

    Args:
        m: the match id.
        side: the side's name, written into the id.
        start: the episode's start in true game time.
        offset: horn_offset of the replay.

    Returns:
        {"id", "start", "true_start_s", "offset_s", "clock_basis"}.
    """
    raw = start - offset
    return {"id": f"{m}@{raw:.6f}:{side}", "start": raw, "true_start_s": start, "offset_s": offset, "clock_basis": "first_frame"}
