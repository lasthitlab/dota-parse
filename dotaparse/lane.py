"""Reading a replay's lane file, and the lane frame every table is written in.

A lane file is the JSON-lines output of the Java parser's Lane (dotaparse's parser/), one record per line, its kind in
"k": "hero" (one per hero: ent, class, team), "f" (a frame: the heroes "h", lane creeps "c", towers "tw" and, from
parsers that write it, each team's visible entities "vis"), and event lines ("o" orders, "d" combat log entries, "p"
projectiles, "v" vision sources, "s" attack stats, "a" animation starts, ...). load() splits a file into those three
groups.

The lane frame is a 2-D coordinate system anchored on one team's mid tier 1 tower: `along` points from that tower toward
the other team's mid tier 1, `across` is `along` turned 90 degrees to the left. mid_towers() finds the two towers in a
frame and Frame maps world positions into the frame. ORDER names the order types of the "o" lines, and _hero_name maps a
hero's entity class to the name the combat log uses for it.
"""
from __future__ import annotations

import bisect
import json
import math
from collections import defaultdict
from pathlib import Path

ATTACK_ACTS = {1503, 1504, 1505}
ORDER = {1: "move", 2: "move_to", 3: "attack_move", 4: "attack", 5: "cast_pos", 6: "cast_target", 8: "cast",
         10: "hold", 11: "learn", 15: "rune", 16: "buy", 21: "stop"}
SOLO_RANGE, PROJ_WINDOW, MELEE_WINDOW = 1600, 1.2, 0.7
HEIGHT_STEP = 64  # a unit sees ground up to this far above its own (height levels are 128 apart); trees are not modelled


class Vision:
    """A replay's vision sources (the lane file's "v" lines), indexed by time.

    Replays network no visibility, so where a frame has no "vis" field, visibility is modelled from these sources: a
    unit is seen when a unit of that team is within its day or night vision range and stands no lower than it
    (up to HEIGHT_STEP).

    Args:
        lines: the "v" lines in time order, each with its time "t" and its units "u".
    """

    def __init__(self, lines: list[dict]):
        self.times = [v["t"] for v in lines]
        self.lines = lines
        self.cache: dict[tuple[int, int, int], bool | None] = {}

    def at(self, t: float) -> int:
        """The index of the first vision line at or after t (the last line if none)."""
        return min(bisect.bisect_left(self.times, t - 1e-3), len(self.times) - 1)

    def seen(self, i: int, team: int, ent: int) -> bool | None:
        """Whether `team` sees unit `ent` at vision line i (None when the unit is not in that line)."""
        key = (i, team, ent)
        if key not in self.cache:
            v = self.lines[i]
            tgt = next((u for u in v["u"] if u[0] == ent), None)
            day = 0.25 <= v["tod"] < 0.75
            self.cache[key] = None if tgt is None else any(
                tm == team and math.dist((x, y), tgt[2:4]) <= (dr if day else nr) and tgt[4] <= z + HEIGHT_STEP
                for _, tm, x, y, z, dr, nr, *_ in v["u"])
        return self.cache[key]


try:  # orjson parses lane files several times faster than json, with the same values
    from orjson import loads as _loads
except ImportError:
    _loads = json.loads


def load(path: Path, skip: frozenset[bytes] = frozenset()) -> dict:
    """Read a lane file into its hero, frame and event lines.

    Args:
        path: the lane file (JSON lines).
        skip: event kinds (b"wv", ...) that are neither parsed nor kept; dotaparse.build skips the kinds it never reads.

    Returns:
        {"heroes": {ent: hero line}, "frames": [frame lines in file order], "ev": {kind: [event lines]}}.
    """
    heroes, frames, ev = {}, [], defaultdict(list)
    for line in path.read_bytes().splitlines():
        if skip and line[6:line.find(b'"', 6)] in skip and line[:6] == b'{"k":"':
            continue
        r = _loads(line)
        if r["k"] == "hero":
            heroes[r["ent"]] = r
        elif r["k"] == "f":
            frames.append(r)
        else:
            ev[r["k"]].append(r)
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
        d = math.hypot(x + 500, y + 380)
        if team not in best or d < best[team][0]:
            best[team] = (d, (x, y))
    return {team: xy for team, (_, xy) in best.items()}


def _hero_name(h: dict) -> str:
    """The combat log's name of a hero (npc_dota_hero_x) from its entity class (CDOTA_Unit_Hero_X).

    The names that do not follow from the class are listed; the rest are the class in snake case.

    Args:
        h: a hero line (uses "class").

    Returns:
        The npc_dota_hero_* name.
    """
    names = {"Nevermore": "nevermore", "FacelessVoid": "faceless_void", "EarthSpirit": "earth_spirit", "CrystalMaiden": "crystal_maiden",
             "PrimalBeast": "primal_beast", "QueenOfPain": "queenofpain", "StormSpirit": "storm_spirit", "EmberSpirit": "ember_spirit",
             "VoidSpirit": "void_spirit", "Invoker": "invoker", "Puck": "puck", "Lina": "lina", "Leshrac": "leshrac", "Zeus": "zuus",
             "Windrunner": "windrunner", "Magnataur": "magnataur", "Furion": "furion", "Necrolyte": "necrolyte", "Rattletrap": "rattletrap",
             "Obsidian_Destroyer": "obsidian_destroyer", "SkeletonKing": "skeleton_king", "Shredder": "shredder", "Wisp": "wisp",
             "DoomBringer": "doom_bringer", "Life_Stealer": "life_stealer", "MonkeyKing": "monkey_king", "TemplarAssassin": "templar_assassin",
             "DragonKnight": "dragon_knight", "Pangolier": "pangolier", "ArcWarden": "arc_warden", "Tinker": "tinker", "Kunkka": "kunkka",
             "AntiMage": "antimage", "VengefulSpirit": "vengefulspirit"}
    k = h["class"].replace("CDOTA_Unit_Hero_", "")
    if k in names:
        return "npc_dota_hero_" + names[k]
    return "npc_dota_hero_" + (k.lower() if "_" in k else "".join("_" + ch.lower() if ch.isupper() and i else ch.lower() for i, ch in enumerate(k)))  # a class with underscores already spells them out (Skywrath_Mage would otherwise become skywrath__mage)
