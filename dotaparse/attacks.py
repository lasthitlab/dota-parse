"""Who attacks whom: every unit's attack target over time, for the games of a conversion.

The labels come from the games' raw lane files (ID.jsonl: the f frame, hero, a animation, b blood impact,
p projectile and d combat-log lines) and the conversion's episodes.json (each game's start and steps). The output,
attacks.parquet, has one row per attack (ep, s0, s1, att, tgt, how): attacker ent att is attacking tgt on the episode's
steps s0 .. s1 - 1, from the attack's start (the wind-up) until its next attack starts or ATTACK_HOLD s after the
start, whichever comes first. how says which rule found it (dotabc's docs/spec.md, "attacks.parquet"):

  0 melee       The combat log has no creep-on-creep hits, so each blood impact (b: the unit hit, its tick, the direction
                the hit came from) on a tracked unit is explained by an attack landing (a line: start + cp / rate) at
                offset -2..+2 ticks, by an enemy melee creep or a hero within the melee radius of it, in the hit's direction
                (cos < -0.8); a hero only if the combat log has a hero's right-click hit then. The match is one-to-one
                (an attack lands once), greedy by cost: offset class (0 ticks 0, +2 1, else 3) + distance / 1000 (+1
                beyond the melee reach). Both distances are the game KV set's (dotabc game.json "melee"). On a 4-game sample 97-99% of the melee-type impacts matched with no close ties; the
                rest were heroes and summons the frames do not track. Impacts with no melee candidate are ranged hits
                (their projectile gives the pair).
  1 projectile  A p line (an attack projectile) gives src -> tgt exactly; the attack starts at the src's attack
                animation (a line) whose landing is within 2 ticks of the launch, else at the launch.
  2 tower       The frames' tower rows carry the networked attack target (tw[5]); a span per held target.
  3 front       A melee creep swing left unmatched (impacts are one per target and tick, and some hits have none: ~45%
                of swings): the nearest enemy unit in front of it (within FRONT_DEG of its yaw, FRONT_R). On the matched
                swings this rule names their target 93-97% of the time.

    python -m dotaparse.attacks games EPISODES.json LANE_DIR PART.parquet      one part's games -> PART.parquet
    python -m dotaparse.attacks merge EPISODES.json OUT.parquet PART.parquet ...   the parts -> attacks.parquet

LANE_DIR holds the lane files and the chunk's manifest (each game's build picks its KV set).
"""
from __future__ import annotations

import bisect
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np
from dotatables.vocab import ATTACK_ACTS

from dotaparse import vocab

from dotaparse import build


class _Frames:
    """The part of an obs.Demo that build.align_step reads: frames (t only) and frame_index.

    Args:
        times: the lane file's frame times (s), ascending.
    """

    def __init__(self, times: list[float]):
        self.times = times; self.frames = [{"t": t} for t in times]

    def frame_index(self, t: float) -> int:
        """The first frame at or after t (1 ms tolerance), else the last frame (obs.Demo.frame_index's rule)."""
        return min(bisect.bisect_left(self.times, t - 1e-3), len(self.frames) - 1)


COLS = ("ep", "s0", "s1", "att", "tgt", "how")  # attacks.parquet's columns
TICK = 1 / 30
ATTACK_HOLD = 1.5   # s: an attack's target held at most this long after its start
FRONT_DEG, FRONT_R = 40.0, 300.0     # the front rule (how 3)
HERO_PREFIX = "npc_dota_hero_"


def read_lane(p: Path) -> dict:
    """Read the lines of one game's raw lane file that the rules use.

    Args:
        p: ID.jsonl.

    Returns:
        {"f": frames, "hero": {ent: hero record}, "a": attack-activity animations, "b": blood impacts, "p": attack
        projectiles, "d": hero right-click damage lines}, each a list of the parsed JSON records in file order.
    """
    raw = p.read_bytes()
    L = {"f": [], "hero": {}, "a": [], "b": [], "p": [], "d": []}
    for l in raw.splitlines():
        k = l[6:9]
        if k == b'f",':
            L["f"].append(json.loads(l))
        elif k == b'a",':
            r = json.loads(l)
            if r["act"] in ATTACK_ACTS: L["a"].append(r)
        elif k == b'b",':
            L["b"].append(json.loads(l))
        elif k == b'p",':
            r = json.loads(l)
            if r["atk"]: L["p"].append(r)
        elif k == b'd",':
            r = json.loads(l)
            if r["type"] == "DAMAGE" and r["inf"] == "dota_unknown" and r["att"].startswith(HERO_PREFIX): L["d"].append(r)
        elif l[:11] == b'{"k":"hero"':
            r = json.loads(l); L["hero"][r["ent"]] = r
    return L


def from_lane_data(data: dict) -> dict:
    """Build read_lane()'s dict directly from lane.load()'s already-parsed output (zero re-read)."""
    ev = data["ev"]
    return {
        "f": data["frames"],
        "hero": data["heroes"],
        "a": [r for r in ev.get("a", []) if r["act"] in ATTACK_ACTS],
        "b": ev.get("b", []),
        "p": [r for r in ev.get("p", []) if r["atk"]],
        "d": [r for r in ev.get("d", []) if r["type"] == "DAMAGE" and r["inf"] == "dota_unknown" and r["att"].startswith(HERO_PREFIX)],
    }


def attacks(L: dict, melee: dict) -> tuple[list[tuple], dict]:
    """Apply the four rules to one game.

    Args:
        L: read_lane's dict.
        melee: the game KV set's melee distances (vocab.game(kvs)["melee"]: radius, reach).

    Returns:
        (attacks, stats): attacks a list of (t_start, t_end, att, tgt, how) in game seconds (a tower span is
        (t_from, t_to, att, tgt, 2)); stats {description: count} of the matching.
    """
    MELEE_R, MELEE_REACH = float(melee["radius"]), float(melee["reach"])
    F = L["f"]; ft = [f["t"] for f in F]; hteam = {e: h["team"] for e, h in L["hero"].items()}
    u_cache: dict[int, dict] = {}
    yaw_cache: dict[int, dict] = {}

    def frame_idx_before(t):
        return max(bisect.bisect_right(ft, t + 1e-4) - 1, 0)

    def units_at(fi: int):  # ent -> (kind, team, x, y)
        U = u_cache.get(fi)
        if U is None:
            f = F[fi]
            U = {c[0]: ("creep_" + c[2], c[1], c[3], c[4]) for c in f["c"]}
            for h in f["h"]: U[h[0]] = ("hero", hteam.get(h[0]), h[1], h[2])
            for w in f["tw"]: U[w[0]] = ("tower", w[1], w[2], w[3])
            u_cache[fi] = U
        return U

    def yaws_at(fi: int):
        Y = yaw_cache.get(fi)
        if Y is None:
            Y = {c[0]: c[8] for c in F[fi]["c"]}
            yaw_cache[fi] = Y
        return Y

    A = sorted(L["a"], key=lambda a: a["t"])
    a_start = np.array([a["t"] for a in A]); a_land = np.array([a["t"] + a["cp"] / max(a["rate"], 1e-3) for a in A]); a_ent = np.array([a["e"] for a in A], np.int64)
    a_start_l = a_start.tolist(); a_land_l = a_land.tolist(); a_ent_l = a_ent.tolist()
    by_ent: dict[int, list[int]] = defaultdict(list)
    by_ent_t: dict[int, list[float]] = defaultdict(list)
    for i, a in enumerate(A):
        e = a["e"]
        by_ent[e].append(i)
        by_ent_t[e].append(a_start_l[i])
    lo = np.argsort(a_land); land_s = a_land[lo]
    lo_l = lo.tolist()
    hero_hit_ticks = {round(d["t"] * 30) for d in L["d"]}
    out, st = [], defaultdict(int)

    def end_of(e: int, t0: float) -> float:  # the next attack start of that attacker after t0, capped
        ts = by_ent_t.get(e)
        if not ts:
            return t0 + ATTACK_HOLD
        idx = bisect.bisect_right(ts, t0 + 1e-3)
        return min(t0 + ATTACK_HOLD, ts[idx]) if idx < len(ts) else t0 + ATTACK_HOLD

    # projectiles
    for p in L["p"]:
        pt = p["t"]
        js = [j for j in by_ent.get(p["src"], ()) if abs(a_land_l[j] - pt) <= 2 * TICK + 1e-3]
        t0 = a_start_l[js[-1]] if js else pt; st["projectile, start from its animation" if js else "projectile, start at the launch"] += 1
        out.append((t0, end_of(p["src"], t0), p["src"], p["tgt"], 1))
    # melee: candidates per impact, then the greedy one-to-one assignment
    imp = []
    for b in L["b"]:
        bt = b["t"]; be = b["e"]
        U = units_at(frame_idx_before(bt)); T = U.get(be)
        if T is None: continue
        j0, j1 = int(np.searchsorted(land_s, bt - 2 * TICK - 1e-3)), int(np.searchsorted(land_s, bt + 2 * TICK + 1e-3))
        cs = {}
        bnx, bny = b["nx"], b["ny"]
        bt30 = round(bt * 30)
        hero_hit_ok = None
        for jj in range(j0, j1):
            j = lo_l[jj]; e = a_ent_l[j]; c = U.get(e)
            if c is None or e == be or c[0] not in ("creep_m", "hero") or (c[1] is not None and c[1] == T[1]): continue
            dx, dy = c[2] - T[2], c[3] - T[3]; r = math.hypot(dx, dy) or 1.0
            if r > MELEE_R or (dx * bnx + dy * bny) / r >= -0.8: continue
            if c[0] == "hero":
                if hero_hit_ok is None:
                    hero_hit_ok = any(bt30 + d in hero_hit_ticks for d in range(-2, 3))
                if not hero_hit_ok: continue
            off = round((bt - a_land_l[j]) * 30)
            cs[j] = (0 if off == 0 else 1 if off == 2 else 3) + r / 1000 + (1 if r > MELEE_REACH else 0)
        imp.append((b, cs))
    pairs = sorted((c, i, j) for i, (_, cs) in enumerate(imp) for j, c in cs.items())
    ai, aj = {}, set()
    for c, i, j in pairs:
        if i in ai or j in aj: continue
        ai[i] = j; aj.add(j)
    for i, j in ai.items():
        b = imp[i][0]; t0 = a_start_l[j]; out.append((t0, end_of(a_ent_l[j], t0), a_ent_l[j], b["e"], 0))
    # melee creep swings with no impact matched (no blood impact for every hit: one per target and tick, some none): the
    # nearest enemy unit in front (<= FRONT_DEG, <= FRONT_R)
    mel = set()
    for f in F:
        for c in f["c"]:
            if c[2] == "m": mel.add(c[0])
    got = {(round(a_start_l[j], 4), a_ent_l[j]) for j in ai.values()}; nf = 0
    for j in range(len(A)):
        e = a_ent_l[j]; t0 = a_start_l[j]
        if e not in mel or (round(t0, 4), e) in got: continue
        fi = frame_idx_before(t0)
        U = units_at(fi); me = U.get(e)
        if me is None: continue
        yaw = yaws_at(fi).get(e)
        best = None
        mx, my, mteam = me[2], me[3], me[1]
        for o, u in U.items():
            if o == e or u[1] == mteam: continue
            dx, dy = u[2] - mx, u[3] - my
            if abs(dx) >= FRONT_R or abs(dy) >= FRONT_R: continue
            r = math.hypot(dx, dy)
            if r >= FRONT_R: continue
            da = abs((math.degrees(math.atan2(dy, dx)) - yaw + 180) % 360 - 180)
            if da < FRONT_DEG and (best is None or r < best[0]): best = (r, o)
        if best is not None:
            out.append((t0, end_of(e, t0), e, best[1], 3)); nf += 1
    st["melee swings filled by the front rule"] = nf
    st["impacts on frame units"] = len(imp); st["impacts matched to a melee attack"] = len(ai)
    st["impacts with no melee candidate (ranged hits)"] = sum(1 for _, cs in imp if not cs)
    st["impacts with candidates, unmatched"] = sum(1 for i, (_, cs) in enumerate(imp) if cs and i not in ai)
    # towers: constant networked targets over frames
    cur = {}
    for f in F + [{"t": F[-1]["t"] + 0.1, "tw": []}]:  # (the spans still open at the end: closed after the last frame)
        seen = set()
        for w in f.get("tw", []):
            e, tg = w[0], w[5]; seen.add(e)
            if e in cur and cur[e][1] != tg:
                if cur[e][1] >= 0: out.append((cur[e][0], f["t"], e, cur[e][1], 2))
                cur[e] = (f["t"], tg)
            elif e not in cur:
                cur[e] = (f["t"], tg)
        for e in [e for e in cur if e not in seen]:
            if cur[e][1] >= 0: out.append((cur[e][0], f["t"], e, cur[e][1], 2))
            del cur[e]
    st["tower spans"] = sum(1 for x in out if x[4] == 2)
    # the label-level count: an unmatched impact usually lands on a target another swing already labels (two attackers,
    # one impact per target and tick); only the impacts whose target has no span over that time lose a label
    cov = {}
    for t0, t1, _, tg, _ in out: cov.setdefault(tg, []).append((t0, t1))
    st["impacts with candidates, unmatched, target unlabelled"] = sum(
        1 for i, (b, cs) in enumerate(imp) if cs and i not in ai
        and not any(t0 - 1e-3 <= b["t"] <= t1 + 1e-3 for t0, t1 in cov.get(b["e"], ())))
    return out, dict(st)


def game_rows(ep: int, e: dict, L: dict, att: list[tuple]) -> list[tuple]:
    """One episode's attacks.parquet rows: the game's attacks cut to the episode's steps.

    Args:
        ep: the episode index (episodes.json "ep").
        e: its episodes.json record (uses offset_s, steps, match).
        L: the game's read_lane dict.
        att: attacks(L)'s attacks.

    Returns:
        (ep, s0, s1, att, tgt, how) rows with s1 > s0 inside [0, steps).

    Raises:
        ValueError: the lane file's first frame is not at -offset_s (a different parse from the one the build used).
    """
    times = [f["t"] for f in L["f"]]
    if abs(times[0] + e["offset_s"]) > 1e-6:
        raise ValueError(f"ep {ep} {e['match']}: first frame {times[0]} is not -offset_s {e['offset_s']} (another parse than the build's)")
    fr = _Frames(times); start = -e["offset_s"]; n = e["steps"]; out = []
    first = lambda t: (build.align_step(fr, start, t) if t > start else -1)
    for t0, t1, a, g, how in att:
        s0 = first(t0); s0 = 0 if s0 is None else s0 + 1  # the first step whose frame is at or after the start
        s1 = first(t1); s1 = 0 if s1 is None else s1 + 1
        s0, s1 = max(s0, 0), min(s1, n)
        if s1 > s0 and a >= 0 and g >= 0:
            out.append((ep, s0, s1, a, g, how))
    return out


def _write(path, rows: list[tuple]) -> None:
    """Write rows as attacks.parquet (zstd)."""
    import pyarrow as pa, pyarrow.parquet as pq
    sch = pa.schema([("ep", pa.int32()), ("s0", pa.int16()), ("s1", pa.int16()), ("att", pa.int32()), ("tgt", pa.int32()), ("how", pa.int8())])
    cols = list(zip(*rows)) if rows else [[] for _ in COLS]
    pq.write_table(pa.table({f.name: pa.array(c, f.type) for f, c in zip(sch, cols)}, schema=sch), path, compression="zstd")


def games(episodes: str, lane_dir: str, out: str) -> None:
    """The attacks of every game of episodes.json that has a lane file in lane_dir.

    Writes out (attacks.parquet's rows of those games) and out's .done.npy (the episodes done, int64), and prints a
    summary line "attacks games: ...; {stats}".

    Args:
        episodes: a conversion's episodes.json.
        lane_dir: the directory of the raw lane files (ID.jsonl) and the chunk's manifest (the games' builds).
        out: the part's parquet path.
    """
    E = json.loads(Path(episodes).read_text()); by = {}
    for i, e in enumerate(E):
        by.setdefault(str(e["match"]), []).append(i)
    rows, done, d = [], [], Path(lane_dir); tot = defaultdict(int)
    build = {str(g["id"]): g["build"] for g in json.loads((d / "manifest").read_text())["games"]}
    for m, eps in sorted(by.items()):
        p = d / f"{m}.jsonl"
        if not p.exists():
            continue
        L = read_lane(p); att, st = attacks(L, vocab.game(vocab.kv_set(build[m]))["melee"])
        for k, v in st.items(): tot[k] += v
        for i in eps:
            rows += game_rows(int(E[i]["ep"]), E[i], L, att); done.append(int(E[i]["ep"]))
    _write(out, rows); np.save(Path(out).with_suffix(".done.npy"), np.asarray(sorted(done), np.int64))
    print(f"attacks games: {len(done)} games, {len(rows)} attacks -> {out}; {dict(tot)}", flush=True)


def merge(episodes: str, out: str, parts: list[str]) -> None:
    """Merge games() parts into one attacks.parquet, sorted by (ep, s0).

    Args:
        episodes: the conversion's episodes.json.
        out: the output parquet.
        parts: the part parquets (each with its .done.npy).

    Raises:
        ValueError: a game is in more than one part, or a game of episodes.json is in none.
    """
    import pyarrow as pa, pyarrow.parquet as pq
    E = json.loads(Path(episodes).read_text())
    done = np.concatenate([np.load(Path(p).with_suffix(".done.npy")) for p in parts]) if parts else np.zeros(0, np.int64)
    want = np.asarray(sorted(int(e["ep"]) for e in E), np.int64)
    if len(done) != len(np.unique(done)):
        raise ValueError(f"merge: {len(done) - len(np.unique(done))} games in more than one part")
    if not np.array_equal(np.sort(done), want):
        miss = np.setdiff1d(want, done)
        raise ValueError(f"merge: {len(miss)} of {len(want)} games without attacks (first eps {miss[:5].tolist()})")
    t = pa.concat_tables([pq.read_table(p) for p in parts])
    t = t.take(np.lexsort((t["s0"].to_numpy(), t["ep"].to_numpy())))
    pq.write_table(t, out, compression="zstd")
    print(f"attacks merge: {len(parts)} parts, {len(want)} games, {t.num_rows} attacks -> {out}", flush=True)


def main(argv: list[str]) -> int:
    """The command line (see the module docstring)."""
    if argv[0] == "games":
        games(*argv[1:4])
    elif argv[0] == "merge":
        merge(argv[1], argv[2], argv[3:])
    else:
        raise SystemExit(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
