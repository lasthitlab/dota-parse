"""The two river power-rune spots as the bot scripting API reports them, reconstructed from a replay.

The bot API exposes, per team, a record for each rune spot: GetRuneStatus, GetRuneType and GetRuneTimeSinceSeen on
RUNE_POWERUP_1 and RUNE_POWERUP_2 (the bounty spots are not used: they have no rows and no pickup labels). With
DOTAPARSE_V6=1 dotaparse.build writes each spot at each step as a unit row (kind obs.RUNE, ent RUNE_ENT + slot) carrying
our team's record in three columns:

  rst  the status: UNKNOWN 0, AVAILABLE 1, MISSING 2 (RUNE_STATUS_*)
  rty  GetRuneType: the first entry of the record's short type list (TYPES' index, equal to RUNE_* for 0-7; 8 wisdom,
       9 shield), -1 for none
  rsn  GetRuneTimeSinceSeen in steps: the step's time minus the record's stamp, at tick precision, capped at RSN_CAP

Inputs, all from the game's Items sidecar written by the parser: 'u' lines (a rune entity's spawn and end, with type and
position), 'uc' (m_flGameStartTime), 'q' (each team's sight of the power spots, computed by the parser's RuneFog class
with a grid visibility model of the game's fog of war) and 'bs' (a bottle's stored rune, kept for analysis only). The lane
file's o lines supply the PICKUP_RUNE clicks (order type 15 with the rune's entity as target).

A rune belongs to the nearest of the four spawners within ASSOC_R; only the two power spawners' records are kept. The
records follow these rules, which reproduce the API's readings observed in bot games:

  1. The game's first spawn (runes created within INITIAL_S of the clock's first line) notifies nothing: records start
     MISSING, with no stamp and no type. (The runes on the power spots at 0:00 are bounty-typed entities; seeing one
     makes the record AVAILABLE with no type.)
  2. A water rune spawns: both power records become AVAILABLE with type list [water], stamped.
  3. A later power rune spawns: both power records become UNKNOWN, the type list keeps only a bounty entry, the stamp is
     unchanged.
  4. A rune disappears while its point is in our sight (a pickup we saw): its record becomes MISSING, the type list is
     emptied, the stamp is unchanged.
  5. At every fog frame, for each spawner whose area (any visible cell of its +-100 box) is in our sight: if a rune of
     it has its point (its cell) in sight, the record becomes AVAILABLE and stamped, and a power type is learnt (bounty
     and water never are); a seen power rune (not water) also marks the other power record MISSING, keeping its stamp
     and list. If no rune point is in sight, the record becomes MISSING, the list is emptied, the stamp is unchanged.

A view (a q line) takes effect SIGHT_LAG after its fog frame. Between two q lines a team's view stands; rule 5 runs at
every fog frame, so a view with a rune in sight keeps refreshing the stamp. A PICKUP_RUNE click on a power spot's rune
becomes an attack label on that spot's row (pickup_slot); a click on a bounty rune gets none.
"""
from __future__ import annotations

import math
from collections import defaultdict
from pathlib import Path

TYPES = ("doubledamage", "haste", "illusion", "invisibility", "regeneration", "bounty", "arcane", "water", "wisdom", "shield")
SPOTS = ((-1640.0, 1112.0), (1180.0, -1216.0))  # RUNE_POWERUP_1, _2 (GetRuneSpawnLocation)
SPOT_Z = (41.0, 57.0)                          # their ground (u lines' z)
NSPOT = len(SPOTS)
ALL_SPOTS = SPOTS + ((-997.0, 4431.0), (595.0, -4660.0))  # plus the bounty spawners, for a rune's association
ASSOC_R = 400.0                       # a rune within this of its nearest spawner belongs to it (a water rune lies ~90 off)
INITIAL_S = 60.0                      # the game's first spawn: runes created within this of the clock's first line
RUNE_ENT = -20                        # a spot's unit row: ent RUNE_ENT + slot (units' ent: -1 us, -2 them, >= 0 an entity)
RSN_CAP = 6000                        # steps (600 s): the largest rsn
UNKNOWN, AVAILABLE, MISSING = 0, 1, 2
BOUNTY, WATER = 5, 7                  # TYPES' index
PICKUP = 15                           # DOTA_UNIT_ORDER_PICKUP_RUNE
TICK = 1 / 30
SIGHT_LAG = 1 * TICK                  # a view (q line at fog frame time c) acts on the records from c + SIGHT_LAG
FOG_DT = 0.0                          # an ending view's last stamp is FOG_DT before the next view acts
# Chosen by scanning (SIGHT_LAG, FOG_DT) in ticks against the API's readings in bot games: (1, 0) matched every status
# and event and 99.9-100% of stamps; (2, 1) and (3, 2) matched the same stamps but missed a few status steps.


class Runes:
    """One game's runes and each team's sight of the power spots.

    Attributes:
        spans: each rune entity's (ent, ty, x, y, z, on, off), sorted by spawn time; off is inf for a rune alive at the
            parse's end.
        by_ent: rune entity -> its span.
        spot: rune entity -> its power spot (spot_of), -1 none.
        initial: the entities of the game's first spawn (rule 1).
        events: the record events in time order: (t, 0 a spawn notification / 1 a power-spot rune disappearing, span).
        bottle: hero -> [(t, stored rune type)].
        rv: team (2, 3) -> (q line times, [(area0 in sight, area1 in sight, rune entities whose point is seen)]).
        gst: m_flGameStartTime; has_clock whether a uc line was present; has_sight whether any q line was.
    """

    def __init__(self, path: Path, src=None):
        """Read the sidecar.

        Args:
            path: the game's Items sidecar.
            src: a hero_mods.ItemsFile of path already read (shared by the build's readers), else path is read.
        """
        from dotaparse.hero_mods import ItemsFile
        self.spans: list[tuple] = []
        self.bottle: dict[int, list[tuple[float, int]]] = defaultdict(list)
        self.gst, t0, self.has_clock = 0.0, math.inf, False
        self.rv: dict[int, tuple[list, list]] = {2: ([], []), 3: ([], [])}
        open_: dict[int, dict] = {}
        src = src or ItemsFile(path)
        for d in src.exact(b"q"):  # each kind feeds its own state (t0 is a min), so kinds are read one at a time
            tl, sl = self.rv[d["tm"]]
            tl.append(d["t"]); sl.append((bool(d["a"][0]), bool(d["a"][1]), frozenset(e for e, p in d["r"] if p)))
        for d in src.exact(b"uc"):
            self.gst = d["gst"]; t0 = min(t0, d["t"]); self.has_clock = True
        for d in src.exact(b"u"):
            if d["a"]:
                open_[d["ent"]] = d; t0 = min(t0, d["t"])
            elif d["ent"] in open_:
                s = open_.pop(d["ent"])
                self.spans.append((s["ent"], s["ty"], s.get("x", math.nan), s.get("y", math.nan), s.get("z", 0), s["t"], d["t"]))
        for d in src.exact(b"bs"):
            self.bottle[d["e"]].append((d["t"], d["sr"]))
        for s in open_.values():  # alive at the parse's end
            self.spans.append((s["ent"], s["ty"], s.get("x", math.nan), s.get("y", math.nan), s.get("z", 0), s["t"], math.inf))
        self.spans.sort(key=lambda s: s[5])
        self.by_ent = {s[0]: s for s in self.spans}
        self.initial = {s[0] for s in self.spans if s[5] < t0 + INITIAL_S}
        self.spot = {s[0]: spot_of(s[2], s[3]) for s in self.spans}
        # the record events in time order: (t, 0 a spawn notification / 1 a power-spot rune disappearing, span)
        ev = []
        for s in self.spans:
            if s[0] not in self.initial and (s[1] == WATER or self.spot[s[0]] >= 0 and s[1] != BOUNTY):
                ev.append((s[5], 0, s))
            if self.spot[s[0]] >= 0 and math.isfinite(s[6]):
                ev.append((s[6], 1, s))
        self.events = sorted(ev, key=lambda e: (e[0], e[1]))
        self.has_sight = any(self.rv[tm][0] for tm in (2, 3))


def spot_of(x: float, y: float) -> int:
    """The power spot a rune at (x, y) belongs to.

    Returns:
        The index into SPOTS of the nearest of the four spawners within ASSOC_R, or -1 when none is in range or the
        nearest is a bounty spawner.
    """
    if not (math.isfinite(x) and math.isfinite(y)):
        return -1
    d, k = min((math.hypot(x - sx, y - sy), k) for k, (sx, sy) in enumerate(ALL_SPOTS))
    return k if d <= ASSOC_R and k < NSPOT else -1


def pickup_slot(runes: Runes, ent) -> int:
    """The power spot of the rune a PICKUP_RUNE click targets.

    Args:
        runes: the game's runes.
        ent: the click's target entity.

    Returns:
        The spot index, or -1 for an unknown entity, a bounty rune or a rune elsewhere.
    """
    r = runes.by_ent.get(ent)
    return -1 if r is None else spot_of(r[2], r[3])


_NONE = (False, False, frozenset())


def _see(rec: dict, runes: Runes, view: tuple, stamp: float) -> None:
    """Apply rule 5 for one view (area0, area1, runes seen) at fog frame time `stamp`, updating rec in place."""
    for k in range(NSPOT):
        if not view[k]:
            continue
        vis = [e for e in view[2] if runes.spot.get(e) == k]
        if not vis:
            rec[k] = [MISSING, [], rec[k][2]]
            continue
        tl = rec[k][1]
        for e in vis:
            ty = runes.by_ent[e][1] if e in runes.by_ent else -1
            if ty not in (BOUNTY, WATER, -1):
                tl = [ty] + [x for x in tl if x != ty]
        rec[k] = [AVAILABLE, tl, stamp]
        if any(e in runes.by_ent and runes.by_ent[e][1] not in (BOUNTY, WATER) for e in vis):
            rec[1 - k][0] = MISSING


def spots(t: float, runes: Runes, team: int, rec: dict) -> list[tuple[int, int, int]]:
    """Each power spot's record for a team at parse time t.

    Every record event and view change up to t is applied in time order (a view change at c acts from c + SIGHT_LAG, and
    an ending view first refreshes its stamp to its last fog frame), then the standing view at t.

    Args:
        t: parse time (s); successive calls with one rec must have increasing t.
        runes: the game's runes.
        team: 2 or 3.
        rec: the caller's state, {} at the start of a game or episode; updated in place.

    Returns:
        [(rst, rty, rsn)] for each of the NSPOT spots.
    """
    if not rec:  # a never-stamped record reads as stamped at parse t -3 gst (observed: GetRuneTimeSinceSeen is then
        # parse t + 3 gst; a human game's gst of ~250 s puts it past the cap); without the uc line it reads the cap
        rec.update({k: [MISSING, [], -3 * runes.gst if runes.has_clock else -math.inf] for k in range(NSPOT)}); rec.update(e=0, v=0, view=_NONE, q=-math.inf)
    times, views = runes.rv.get(team, ((), ()))
    ev = runes.events
    while True:
        te = ev[rec["e"]][0] if rec["e"] < len(ev) else math.inf
        tv = times[rec["v"]] + SIGHT_LAG if rec["v"] < len(times) else math.inf
        if min(te, tv) > t + 0.01:  # an event in the step's own tick is included; ticks are 1 / 30 s apart
            break
        if tv <= te:  # a view change: the old view's last frame, then the new view
            _see(rec, runes, rec["view"], max(tv - FOG_DT, rec["q"]))
            rec["view"] = views[rec["v"]]; rec["v"] += 1
            _see(rec, runes, rec["view"], tv)
            continue
        _, gone, s = ev[rec["e"]]; rec["e"] += 1
        _see(rec, runes, rec["view"], max(te, rec["q"]))  # the standing view's frames up to the event
        k = runes.spot[s[0]]
        if gone:
            if s[0] in rec["view"][2]:  # rule 4: a pickup seen
                rec[k] = [MISSING, [], rec[k][2]]
        elif s[1] == WATER:
            for j in range(NSPOT):
                rec[j] = [AVAILABLE, [WATER], te]
        else:
            for j in range(NSPOT):
                rec[j] = [UNKNOWN, [x for x in rec[j][1] if x == BOUNTY], rec[j][2]]
    _see(rec, runes, rec["view"], t); rec["q"] = t
    return [(rec[k][0], rec[k][1][0] if rec[k][1] else -1, _rsn(t, rec[k][2])) for k in range(NSPOT)]


def _rsn(t: float, stamp: float) -> int:
    """Steps from the stamp to t, rounded half up, clipped to [0, RSN_CAP]."""
    d = 10 * (t - stamp)
    return RSN_CAP if d >= RSN_CAP else max(0, math.floor(d + 0.5))
