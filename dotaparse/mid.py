"""Who laned mid: each team's mid hero, any hero, from a replay's lane file.

    python -m dotaparse.mid LANE.jsonl ...      one JSON line per file: the mid pair and every hero's share

A hero laned mid when it was in its own team's mid lane in at least SHARE of the frames from FROM to TO seconds. The
test is made in the lane frame from its team's mid tier 1 toward the other team's (dotaparse.lane.Frame):
-400 < along < 3300 and |across| < 1000. Frames where the hero is dead or away count as out of the lane. The game is a
1v1 mid when exactly one hero of each team laned mid.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

try:  # orjson: with the stdlib json, parsing was most of mid_pair's time
    from orjson import loads as _loads
except ImportError:  # pragma: no cover
    from json import loads as _loads

from dotaparse.lane import Frame, mid_towers

FROM, TO, SHARE = 30.0, 300.0, 0.6


def mid_pair(path: Path) -> dict:
    """The mid pair of a lane file.

    Only the hero and frame lines are parsed (frames from t = 0 on).

    Args:
        path: the lane file.

    Returns:
        pair_of's result.
    """
    heroes, frames = {}, []
    for line in path.read_bytes().splitlines():
        if line.startswith(b'{"k":"hero"'):
            r = _loads(line)
            heroes[r["ent"]] = r
        elif line.startswith(b'{"k":"f"'):
            r = _loads(line)
            if r["t"] >= 0:
                frames.append(r)
    return pair_of(heroes, frames)


def pair_of(heroes: dict, frames: list[dict]) -> dict:
    """The mid pair from already parsed lines.

    Args:
        heroes: the lane file's hero lines, ent -> line.
        frames: its frame lines from t = 0 on, in time order.

    Returns:
        {"pair": {team: hero class without the CDOTA_Unit_Hero_ prefix} for a 1v1 mid, else None,
        "heroes": [[class, team, share]] sorted by share (highest first),
        "why": the reason, present only when there is no pair}.
    """
    if not frames:
        return {"pair": None, "heroes": [], "why": "no frames after the horn"}
    towers = mid_towers(frames[0])
    if set(towers) != {2, 3}:
        return {"pair": None, "heroes": [], "why": f"mid towers of teams {sorted(towers)}"}
    lanes = {team: Frame(towers[team], towers[5 - team]) for team in (2, 3)}
    early = [f for f in frames if FROM <= f["t"] <= TO]
    inside = {e: 0 for e in heroes}
    for f in early:
        for h in f["h"]:
            e = h[0]
            if e in heroes and heroes[e]["team"] in lanes and h[7]:
                a, c = lanes[heroes[e]["team"]](h[1], h[2])
                inside[e] += -400 < a < 3300 and abs(c) < 1000
    n = max(1, len(early))
    rows = sorted(([heroes[e]["class"].removeprefix("CDOTA_Unit_Hero_"), heroes[e]["team"], round(inside[e] / n, 3)] for e in heroes),
                  key=lambda r: -r[2])
    mids = {team: [r[0] for r in rows if r[1] == team and r[2] >= SHARE] for team in (2, 3)}
    if early[-1]["t"] < TO - 1:
        return {"pair": None, "heroes": rows, "why": f"frames end at {early[-1]['t']:.0f} s"}
    if all(len(mids[t]) == 1 for t in (2, 3)):
        return {"pair": {2: mids[2][0], 3: mids[3][0]}, "heroes": rows}
    return {"pair": None, "heroes": rows, "why": f"mid heroes radiant {mids[2]} dire {mids[3]}"}


if __name__ == "__main__":
    for p in sys.argv[1:]:
        print(json.dumps({"file": p, **mid_pair(Path(p))}))
