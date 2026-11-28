"""Our hero's inventory and item uses, as two tables beside the unit / step / ground tables of an episode.

Input is the game's Items sidecar (written by the parser's Items class: 'i' inventory slot lines, 'm' modifier lines,
'r' vitals lines) and the lane file's orders; dotaparse.build calls episode_rows() once per episode and writes:

  items.parquet        ep, kind, a, s0, s1, item, charges, cd10: spans of steps [s0, s1) in the episode.
                       kind 0: inventory slot a holds `item` (an id from vocab.load_ids) with `charges`; cd10 is the
                         cooldown left at s0 in 0.1 s, which counts down one per step.
                       kind 1: the effect modifier of item a (EFFECTS, e.g. a tango's heal) is on our hero: from an
                         instance's add to its end (Sidecar.effects), overlapping instances merged.
                       kind 2: our hero's max mana, in `charges`.
  item_labels.parquet  ep, step, slot, item: our hero used this item. The label sits at the click's step (the last step
                       whose frame is before the click, as for every other click) and is kept only when the item's own
                       state confirms the use within CONFIRM s: a charge fewer, a cooldown starting, or the item gone
                       from its slot. Several clicks before one change: the last one is the label.

A step sees the replay frame nearest at or after its time, so spans are cut at the first step whose frame shows the
change.
"""
from __future__ import annotations

import bisect
import re
from collections import defaultdict
from pathlib import Path

STEP, CONFIRM, MAIN = 0.1, 3.0, 6
SLOTS = 9  # 0-5 inventory, 6-8 backpack (the policy's inputs); the stash, TP and neutral slots are left out
CAST_ORDERS = (5, 6, 7, 8)
EFFECTS = {"item_tango": "modifier_tango_heal", "item_tango_single": "modifier_tango_heal", "item_flask": "modifier_flask_healing",
           "item_clarity": "modifier_clarity_potion", "item_bottle": "modifier_bottle_regeneration"}
T_RE = re.compile(rb'"t":(-?[0-9.]+)')


class Sidecar:
    """Every hero's item timelines in one game.

    Attributes:
        slots: hero -> slot -> [(t, name, item entity or -1, charges, cooldown s)] in file order, slots 0..SLOTS-1.
        effects: hero -> effect modifier name -> [(t0, t1)]: each instance of the modifier, from its add to its end by
            hero_mods.Instances' rule (its removal line matched by (e, ix), never by name, so old parses' placeholder
            removal names work; a new instance in its slot; its duration once passed), sorted; t1 is 1e9 for one still
            on at the end of the parse.
        mm: hero -> [(t, max mana)].
    """

    def __init__(self, path: Path, src=None):
        """Read the sidecar.

        Args:
            path: the game's Items sidecar.
            src: a hero_mods.ItemsFile of path already read (shared by the build's readers), else path is read.
        """
        from dotaparse.hero_mods import Instances, ItemsFile
        self.slots: dict[int, dict[int, list]] = defaultdict(lambda: defaultdict(list))
        self.effects: dict[int, dict[str, list]] = defaultdict(lambda: defaultdict(list))
        self.mm: dict[int, list] = defaultdict(list)
        want = set(EFFECTS.values())
        src = src or ItemsFile(path)
        for d in src.lines(b"i"):  # each kind feeds its own state, so kinds are read one at a time, each in file order
            if d["s"] < SLOTS:
                self.slots[d["e"]][d["s"]].append((d["t"], d.get("n"), d.get("id", -1), d.get("c", 0), d.get("cd", 0.0)))
        inst = Instances(src, names=want)
        for e, segs in inst.seg.items():
            ends: dict[tuple, list] = {}  # (ix, name, ct) -> [t0, t1, d] of one instance, over its segments
            for t0, t1, n, ix, d, ct, _st in segs:
                v = ends.setdefault((ix, n, ct), [t0, t1, d])
                v[0], v[1] = min(v[0], t0), max(v[1], t1)
            for (ix, n, ct), (t0, t1, d) in ends.items():
                if d > 1.0:  # a timed instance is gone once its duration has passed (Instances.alive)
                    t1 = min(t1, ct - inst.offset + d)
                if t1 > t0:
                    self.effects[e][n].append((t0, t1))
        for e in self.effects:
            for v in self.effects[e].values():
                v.sort()
        for d in src.lines(b"r"):
            self.mm[d["e"]].append((d["t"], d["mm"]))


def nearest(ts: list[float], t: float) -> int:
    """The index of the first frame at or after t (obs.Demo.frame_index's rule), the last frame if none.

    Args:
        ts: frame times, sorted.
        t: the time (s).

    Returns:
        A frame index.
    """
    return min(bisect.bisect_left(ts, t - 1e-3), len(ts) - 1)


def changes(events: list) -> dict[int, list[float]]:
    """The times an item's use shows in one slot's events.

    A use shows as a charge fewer, a cooldown starting, or the item leaving the slot (the slot's next event names
    another item, or none) while it had at most one charge. Leaving the slot can also be a move to another slot; the
    caller filters those out by the item reappearing elsewhere at the same time.

    Args:
        events: one slot's [(t, name, item entity, charges, cooldown)] in time order.

    Returns:
        {item entity: [t, ...]}.
    """
    out: dict[int, list[float]] = defaultdict(list)
    for (t0, n0, i0, c0, cd0), (t1, n1, i1, c1, cd1) in zip(events, events[1:]):
        if i0 < 0 or not n0:
            continue
        if i1 == i0:
            if c1 < c0 or cd1 > cd0:
                out[i0].append(t1)
        elif c0 <= 1:  # the last charge used, or an item without charges (a planted branch): gone, or moved (the caller drops those)
            out[i0].append(t1)
    return out


def episode_rows(ep: int, e: dict, hero: int, side: Sidecar, ts: list[float], orders: list[dict], ids: dict[str, int], stats: dict) -> tuple[list, list]:
    """One episode's items.parquet and item_labels.parquet rows.

    Args:
        ep: the episode index.
        e: {"lane": the episode id "<match>@<stored start s>:<hero>" (obs.horn_fields), "steps": the step count}.
        hero: our hero's entity index.
        side: the game's Sidecar.
        ts: the lane file's frame times.
        orders: the lane file's cast orders (types CAST_ORDERS with an ability entity).
        ids: item name -> id (vocab.load_ids).
        stats: counters, updated in place ("unknown_item", "label_off_slot", "labels").

    Returns:
        (rows, labels): rows as (ep, kind, a, s0, s1, item, charges, cd10) tuples; labels as sorted unique
        (ep, step, slot, item) tuples.
    """
    start = float(e["lane"].split("@")[1].split(":")[0]); n = int(e["steps"])
    ft = [ts[nearest(ts, start + s * STEP)] for s in range(n + 1)]  # the frame time each step sees
    first = lambda t: bisect.bisect_left(ft[:n], t)  # the first step whose frame is at or after t
    rows, held = [], {}
    uses: dict[int, list[float]] = defaultdict(list); moved: dict[int, set] = defaultdict(set)
    for slot, events in side.slots.get(hero, {}).items():
        for a, b in zip(events, events[1:] + [None]):
            t, name, ent, c, cd = a
            s0, s1 = first(t), n if b is None else first(b[0])
            if name and ent >= 0:
                held.setdefault(ent, []).append((t, b[0] if b else 1e9, slot, name))
            if s0 >= s1 or not name:
                continue
            item = ids.get(name, 0)
            stats["unknown_item"] += item == 0
            cd_s0 = max(0.0, cd - (ft[s0] - t))
            rows.append((ep, 0, slot, s0, s1, item, min(c, 255), int(round(cd_s0 * 10))))
        for ent_, xs in changes(events).items():
            uses[ent_] += xs
        for x0, x1 in zip(events, events[1:]):
            if x0[2] >= 0 and x1[2] != x0[2] and x0[3] <= 1:
                moved[x0[2]].add(x1[0])
    for name, mod in EFFECTS.items():
        spans: list[list[int]] = []  # the instances' step spans, overlapping or touching ones merged
        for t0, t1 in side.effects.get(hero, {}).get(mod, []):
            s0, s1 = first(t0), first(t1)
            if s0 >= s1:
                continue
            if spans and s0 <= spans[-1][1]:
                spans[-1][1] = max(spans[-1][1], s1)
            else:
                spans.append([s0, s1])
        rows += [(ep, 1, ids.get(name, 0), s0, s1, 0, 0, 0) for s0, s1 in spans]
    mm = side.mm.get(hero, [])
    for a, b in zip(mm, mm[1:] + [None]):
        s0, s1 = first(a[0]), n if b is None else first(b[0])
        if s0 < s1:
            rows.append((ep, 2, 0, s0, s1, 0, min(int(round(a[1])), 65535), 0))
    labels = []
    mine = [o for o in orders if hero in o["units"] and start - 1e-3 <= o["t"] < start + n * STEP]
    for ent, times in uses.items():
        spans = held.get(ent, [])
        for t_use in times:
            if any(abs(a - t_use) < 0.2 and a > 0 for a, b, _, _ in spans) and not any(a <= t_use - 0.2 < b and a <= t_use < b for a, b, _, _ in spans) and t_use in moved.get(ent, ()):
                continue  # the slot emptied because the item moved to another slot
            clicks = [o for o in mine if o["ab"] == ent and t_use - CONFIRM <= o["t"] <= t_use + 0.11]
            if not clicks:
                continue
            o = clicks[-1]
            sp = next(((slot, name) for a, b, slot, name in spans if a <= o["t"] < b), None)
            if sp is None or sp[0] >= MAIN:
                stats["label_off_slot"] += 1
                continue
            s = int((o["t"] - start) / STEP) + 1  # obs.Demo.orders' alignment: the last step whose frame is before the click
            while s >= 0 and ts[nearest(ts, start + s * STEP)] >= o["t"] - 1e-3:
                s -= 1
            if s < 0 or s >= n:
                continue
            labels.append((ep, s, sp[0], ids.get(sp[1], 0)))
    stats["labels"] += len(labels)
    return rows, sorted(set(labels))
