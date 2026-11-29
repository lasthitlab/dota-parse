"""Reading a replay's lane file, and the lane frame every table is written in.

A lane file is the JSON-lines output of the Java parser's Lane (dotaparse's parser/), one record per line, its kind in
"k": "hero" (one per hero: ent, class, team), "f" (a frame: the heroes "h", lane creeps "c", towers "tw" and, from
parsers that write it, each team's visible entities "vis"), and event lines ("o" orders, "d" combat log entries, "p"
projectiles, "v" vision sources, "s" attack stats, "a" animation starts, ...). load() splits a file into those three
groups.

The lane frame is a 2-D coordinate system anchored on one team's mid tier 1 tower: `along` points from that tower toward
the other team's mid tier 1, `across` is `along` turned 90 degrees to the left. mid_towers() finds the two towers in a
frame and Frame maps world positions into the frame. ORDER names the order types of the "o" lines.
"""
from __future__ import annotations

import bisect
import json
import math
from collections import defaultdict
from pathlib import Path

ORDER = {1: "move", 2: "move_to", 3: "attack_move", 4: "attack", 5: "cast_pos", 6: "cast_target", 8: "cast",
         10: "hold", 11: "learn", 15: "rune", 16: "buy", 21: "stop"}
# a point near the river in the middle of the map: each team's mid towers are its towers nearest to it (mid_towers,
# obs.mid_tower_tiers). Placed by hand on the map (no game file gives it); any point between the two tier 1 towers works.
MID_CENTRE = (-500.0, -380.0)


class Vision:
    """A replay's vision sources (the lane file's "v" lines), indexed by time: the time of day and the units' heights.

    Args:
        lines: the "v" lines in time order, each with its time "t" and its units "u".
    """

    def __init__(self, lines: list[dict]):
        self.times = [v["t"] for v in lines]
        self.lines = lines

    def at(self, t: float) -> int:
        """The index of the first vision line at or after t (the last line if none)."""
        return min(bisect.bisect_left(self.times, t - 1e-3), len(self.times) - 1)


try:  # orjson parses lane files several times faster than json, with the same values
    from orjson import loads as _oloads
except ImportError:
    _oloads = None


def load(path: Path, skip: frozenset[bytes] = frozenset()) -> dict:
    """Read a lane file into its hero, frame and event lines.

    Args:
        path: the lane file (JSON lines).
        skip: event kinds (b"wv", ...) that are neither parsed nor kept; dotaparse.build skips the kinds it never reads.

    Returns:
        {"heroes": {ent: hero line}, "frames": [frame lines in file order], "ev": {kind: [event lines]}}.
    """
    heroes, frames, ev = {}, [], defaultdict(list)
    if _oloads is not None:
        for line in path.read_bytes().splitlines():
            if skip and line[6:line.find(b'"', 6)] in skip and line[:6] == b'{"k":"':
                continue
            r = _oloads(line)
            k = r["k"]
            if k == "f":
                frames.append(r)
            elif k == "hero":
                heroes[r["ent"]] = r
            else:
                ev[k].append(r)
        return {"heroes": heroes, "frames": frames, "ev": ev}
    raw_lines = path.read_text(encoding="utf-8").splitlines()
    if skip:
        skip_s = frozenset(k.decode("ascii") for k in skip)
        kept = [l for l in raw_lines if l and not (l[:6] == '{"k":"' and l[6:l.find('"', 6)] in skip_s)]
    else:
        kept = [l for l in raw_lines if l]
    if not kept:
        return {"heroes": heroes, "frames": frames, "ev": ev}
    for r in json.loads("[" + ",".join(kept) + "]"):
        k = r["k"]
        if k == "f":
            frames.append(r)
        elif k == "hero":
            heroes[r["ent"]] = r
        else:
            ev[k].append(r)
    return {"heroes": heroes, "frames": frames, "ev": ev}


class Frame:
    """The lane frame from one team's mid tier 1 toward the other's.

    Args:
        own: the world (x, y) of our mid tier 1, the frame's origin.
        their: the world (x, y) of their mid tier 1, which sets the `along` direction.

    Calling the frame with a world (x, y) returns (along, across) in world units.
    """

    def __init__(self, own: tuple[float, float], their: tuple[float, float]):
        self.own = own
        dx, dy = their[0] - own[0], their[1] - own[1]
        n = math.hypot(dx, dy)
        self.dir, self.left = (dx / n, dy / n), (-dy / n, dx / n)

    def __call__(self, x: float, y: float) -> tuple[float, float]:
        px, py = x - self.own[0], y - self.own[1]
        return px * self.dir[0] + py * self.dir[1], px * self.left[0] + py * self.left[1]


def mid_towers(frame: dict) -> dict[int, tuple[float, float]]:
    """Each team's mid tier 1 tower: of its towers in the frame, the one nearest the middle of the map's diagonal.

    Args:
        frame: a lane file frame line (uses its "tw" rows: ent, team, x, y, hp, target).

    Returns:
        {team: (x, y)} for each team that has a tower in the frame.
    """
    best = {}
    for ent, team, x, y, hp, tgt in frame["tw"]:
        d = math.hypot(x - MID_CENTRE[0], y - MID_CENTRE[1])
        if team not in best or d < best[team][0]:
            best[team] = (d, (x, y))
    return {team: xy for team, (_, xy) in best.items()}
