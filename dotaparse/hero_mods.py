"""Modifiers and attack range as the bot scripting API reports them, reconstructed from a replay's Items sidecar.

The parser's Items class writes one sidecar per game (ID.items.jsonl). Its 'm' lines are modifier adds and removals per
entity (e, ix the modifier's slot, n the name, d the duration, ct the creation time in server game time, st the stack
count) and its 'i' lines are inventory slot changes. Instances turns the 'm' lines into modifier instances and decides
which are alive at a time (the one rule of both mods.parquet and mods_inst.parquet); Side adds the per-hero range-item
spans and answers two queries for a unit at parse time t: mods() (the alive instances, one entry per name) and
range_bonus(). ItemsFile is the shared
reader that every sidecar consumer in the build (Side, item_obs.Sidecar, rune_obs.Runes, build.Vitals) uses so the file
is read and each line parsed only once.

The inputs are what a replay and the bot API both show. The modifier vocabulary (dotaparse.vocab.modifiers(), from the
dotabc vocabularies) holds the modifiers that the bot API was observed to list when they were put on a hero, among those
appearing in at least 0.1% of the source games. Its "enemy" names are listed by GetModifierList on a seen enemy as well
as on our hero; its "own" names only on our own hero. Hidden modifiers (item passives, intrinsics, counters) are not
inputs. A modifier's state at t is its remaining duration (GetModifierRemainingDuration: duration - (game time -
creation time), -1 for permanent) and its stack count (GetModifierStackCount). The sidecar's t is the parse clock and ct
the server's game time; their offset is estimated per game as the median of (ct - t) over the adds.

Attack range: the replay's m_iAttackRange is the base range (the lane file's rng stat), while the bot's GetAttackRange
returns the total. Measured with the bot API on Shadow Fiend (525): 655 with Dragon Lance, 875 / 1005 with the dragon
form modifier without / with the lance, 625 / 755 with the Enchant Totem modifier; GetAttackRange also includes dragon
form on a seen enemy Dragon Knight. The bonuses that can occur in the first minutes of a mid game, from the game's
tables: Dragon Lance and Hurricane Pike base_attack_range 130 (only for a ranged attacker: a ranged hero, or Dragon
Knight in dragon form), modifier_dragon_knight_dragon_form 350 (its +150 talent comes too late for a 360 s horizon) and
modifier_earthshaker_enchant_totem 100. None of the heroes in the data has an attack-range talent before level 15.
"""
from __future__ import annotations

import math
import statistics
from collections import defaultdict
from pathlib import Path

from dotaparse import vocab as vocab_

try:  # orjson parses the sidecar lines much faster than the stdlib and gives the same values
    from orjson import loads as _oloads
except ImportError:  # pragma: no cover
    import json as _json
    _oloads = None

# the range bonuses (items in the main slots; modifiers) are the game KV set's: dotabc game.json "range_bonus"
MAKES_RANGED = {"modifier_dragon_knight_dragon_form"}
BUCKETS = (-120, 600)  # s: the range of Side.mods' one-second lookup buckets; outside it every segment is scanned
MAIN = 6  # only inventory slots 0-5 count; backpack items give no bonus
_VOCAB = None


def vocab() -> tuple[dict[str, int], set[str]]:
    """The modifier vocabulary, loaded once.

    Returns:
        (ids, own): {name: id from 1} and the set of names shown only on our own hero.
    """
    global _VOCAB
    if _VOCAB is None:
        names, own = vocab_.modifiers()
        _VOCAB = ({n: i + 1 for i, n in enumerate(names)}, set(own))
    return _VOCAB


class ItemsFile:
    """One ID.items.jsonl, read once, each line parsed at most once and shared by all its readers.

    Lines are grouped by their kind (the "k" field) on reading and parsed lazily per kind. The parsed dicts are shared
    between readers, so readers must not modify them.

    Args:
        path: the sidecar; a ".zst" file is decompressed with the zstd command.
    """

    def __init__(self, path: Path, parsed: list[dict] | None = None):
        if parsed is not None:
            self._raw: dict[bytes, list[tuple[int, bytes]]] = defaultdict(list)
            self._parsed: dict[bytes, list[tuple[int, dict]]] = defaultdict(list)
            for i, d in enumerate(parsed):
                kb = d["k"].encode("ascii")
                self._parsed[kb].append((i, d))
            return
        path = Path(path)
        if path.suffix == ".zst":
            import subprocess
            raw = subprocess.run(["zstd", "-dcq", str(path)], stdout=subprocess.PIPE, check=True).stdout
        else:
            raw = path.read_bytes()
        self._raw = defaultdict(list)
        for i, line in enumerate(raw.splitlines()):
            self._raw[line[6:line.find(b'"', 6)] if line[:6] == b'{"k":"' else b""].append((i, line))
        self._parsed = {}

    def _kind(self, k: bytes) -> list[tuple[int, dict]]:
        p = self._parsed.get(k)
        if p is None:
            raw = self._raw[k]
            if not raw:
                p = self._parsed[k] = []
            elif _oloads is not None:
                p = self._parsed[k] = [(i, _oloads(line)) for i, line in raw]
            else:
                parsed = _json.loads("[" + ",".join(line.decode("utf-8") for _, line in raw) + "]")
                p = self._parsed[k] = [(i, d) for (i, _), d in zip(raw, parsed)]
        return p

    def exact(self, kind: bytes) -> list[dict]:
        """The parsed lines of exactly one kind (b"u" does not include b"uc"), in file order."""
        if kind in self._parsed:
            return [d for _, d in self._parsed[kind]]
        return [d for _, d in self._kind(kind)] if kind in self._raw else []


class Side:
    """One game's modifiers and range items.

    Attributes:
        inst: the game's Instances (the vocabulary's names): the modifier instances alive at a time, shared by mods()
            (mods.parquet, one entry per name) and the build's mods_inst.parquet (each instance).
        seg: inst.seg, entity -> modifier segments [(t0, t1, name, ix, d, ct, st)].
        items: hero entity -> range-item spans [(t0, t1, bonus)] in inventory slots 0-5.
        offset: the game's ct - t offset (s), inst.offset.

    Args:
        path: the game's Items sidecar.
        kvs: the game's KV set (vocab.kv_set of its build): its range bonuses.
        src: an ItemsFile of path already read, else path is read.
    """

    def __init__(self, path: Path, kvs: str, src: ItemsFile | None = None):
        from dotaparse import vocab as kv
        rb = kv.game(kvs)["range_bonus"]
        self.range_items = {n: int(v) for n, v in rb["items"].items()}
        self.range_mods = {n: int(v) for n, v in rb["modifiers"].items()}
        src = src or ItemsFile(path)
        # the modifier segments: Instances' alive instances (one implementation for mods.parquet and mods_inst.parquet)
        self.inst = Instances(src, names=set(vocab()[0]) | set(self.range_mods))
        self.seg, self.offset = self.inst.seg, self.inst.offset
        slots: dict[tuple, tuple] = {}
        self.items: dict[int, list] = defaultdict(list)
        for d in src.exact(b"i"):
            if d["s"] >= MAIN:
                continue
            t, key = d["t"], (d["e"], d["s"])
            prev = slots.pop(key, None)
            if prev:
                self.items[d["e"]].append((prev[0], t, prev[1]))
            b = self.range_items.get(d.get("n") or "", 0)
            if b:
                slots[key] = (t, b)
        for (e, _), v in slots.items():
            self.items[e].append((v[0], 1e9, v[1]))

    def mods(self, ent: int, t: float) -> list[tuple[str, float, int]]:
        """The modifiers on an entity at parse time t: its alive instances (Instances.alive), one entry per name.

        Args:
            ent: the entity index.
            t: parse time (s).

        Returns:
            [(name, remaining s or -1 for permanent, stacks)], one entry per name, in the order of the name's first alive
            segment (by t0); a name with several alive instances takes the values of its last segment (the latest
            update). An aura's effect (at most 1 s) past its duration reports 0; the model ignores an aura's rem (the
            vocab's mod_kind).
        """
        out = {}
        for (t0, t1, n, ix, d, ct, st), el in self.inst.alive(ent, t):
            out[n] = (n, max(d - el, 0.0) if d > 0 else -1.0, st)
        return list(out.values())

    def range_bonus(self, ent: int, t: float, ranged: bool, mods: list | None = None) -> int:
        """The bot's GetAttackRange minus the replay's m_iAttackRange at t.

        Args:
            ent: the hero's entity index.
            t: parse time (s).
            ranged: the hero's attack is ranged (its projectile speed is positive).
            mods: mods(ent, t) when the caller already has it.

        Returns:
            The range bonus in game units.
        """
        on = {n for n, _, _ in (self.mods(ent, t) if mods is None else mods) if n in self.range_mods}
        b = sum(self.range_mods[n] for n in on)
        if ranged or on & MAKES_RANGED:
            b += max((v for t0, t1, v in self.items.get(ent, ()) if t0 <= t + 1e-4 < t1), default=0)
        return b


ORBS = frozenset({"modifier_invoker_quas_instance", "modifier_invoker_wex_instance", "modifier_invoker_exort_instance"})
NORB = 3  # Invoker keeps his 3 newest orbs


class Instances:
    """One game's modifier instances, each kept separately, and which of them are alive at a time.

    The one rule for both modifier tables: mods.parquet (Side.mods, one entry per name) and mods_inst.parquet (at(),
    each instance) are views of the same alive instances.

    An instance is a (unit, ix) of the sidecar's 'm' adds with one creation time ct. It is alive from its add until the
    first of:

    - its removal line (a=0, matched by (e, ix), never by name: a removal carries its addition's name, or "?");
    - an add at the same (e, ix) with another name or creation time (a new instance in the slot); an add with the same
      name and ct is the same instance updated (a new segment, e.g. another stack count);
    - for an Invoker orb (ORBS), the add of the NORB-th newer orb on the unit: the game keeps the NORB newest, oldest
      first, and some orb removals are missing from the sidecar;
    - for a timed instance of at most 1 s (an aura's effect, refreshed without a line), the add of a new instance of the
      same name from the same caster (ca) on the unit; such an instance is otherwise ended by its removal only;
    - for a timed instance over 1 s, its duration (some removals are missing; alive() applies it).

    Attributes:
        seg: entity -> [(t0, t1, name, ix, d, ct, st)] sorted, one per state of an instance; t1 is 1e9 for one still
            open at the end of the parse.
        stats: counts of the instance ends by rule ("removal", "slot", "orb_fifo", "aura_caster", "open").
        offset: the game's ct - t offset (s): the median of (ct - t) over the adds that open a slot (0 when no add
            carries ct), unless given.

    Args:
        src: the game's ItemsFile.
        offset: the ct - t offset, else estimated from the adds.
        names: the modifier names kept (default the vocabulary's); adds of other names are skipped.
        log: a list to which each instance end is appended as (e, ix, name, t0 of the instance, t, rule); None: no log.
    """

    def __init__(self, src: ItemsFile, offset: float | None = None, names=None, log: list | None = None):
        from collections import Counter
        names = set(vocab()[0]) if names is None else set(names)
        self.seg: dict[int, list] = defaultdict(list); self._bk: dict[int, dict] = {}
        self.stats: Counter = Counter()
        open_: dict[tuple, list] = {}  # (e, ix) -> [t0, name, d, ct, st, ca, first t0]
        orbs: dict[int, list] = defaultdict(list)  # e -> its open orbs' keys
        byname: dict[tuple, set] = defaultdict(set)  # (e, name) -> its open keys
        held, offs = set(), []  # the (e, ix) slots whose last kept line is an add, for the offset

        def close(key, t, why):
            v = open_.pop(key)
            byname[(key[0], v[1])].discard(key)
            self.seg[key[0]].append((v[0], t, v[1], key[1], v[2], v[3], v[4]))
            if v[1] in ORBS:
                orbs[key[0]].remove(key)
            if why:
                self.stats[why] += 1
                if log is not None:
                    log.append((key[0], key[1], v[1], v[6], t, why))

        for d in src.exact(b"m"):
            t, key = d["t"], (d["e"], d["ix"])
            prev = open_.get(key)
            if d["a"] != 1:
                held.discard(key)
                if prev is not None:
                    close(key, t, "removal")
                continue
            n = d["n"]
            if n not in names:
                continue
            ct, dur, ca = d.get("ct", 0.0), d.get("d", -1.0), d.get("ca")
            if key not in held and ct > 0:
                offs.append(ct - t)
            held.add(key)
            same = prev is not None and prev[1] == n and prev[3] == ct
            if prev is not None:
                close(key, t, None if same else "slot")
            if not same and 0 < dur <= 1.0:
                for k in [k for k in byname[(key[0], n)] if open_[k][5] == ca and 0 < open_[k][2] <= 1.0]:
                    close(k, t, "aura_caster")
            open_[key] = [t, n, dur, ct, d.get("st", 0), ca, prev[6] if same else t]; byname[(key[0], n)].add(key)
            if n in ORBS:
                orbs[key[0]].append(key)
                if not same:
                    for k in sorted(orbs[key[0]], key=lambda k: (open_[k][3], k[1]))[:-NORB]:
                        close(k, t, "orb_fifo")
        for key in list(open_):
            close(key, 1e9, "open")
        self.offset = (statistics.median(offs) if offs else 0.0) if offset is None else offset
        for e in self.seg:  # by (t0, t1, name, d, ct, st), then ix: mods' order
            self.seg[e].sort(key=lambda g: (g[0], g[1], g[2], g[4], g[5], g[6], g[3]))

    def _bucket(self, ent: int, t: float):
        """The segments of ent that can be active at t (those meeting [floor(t), floor(t) + 1)), in their order.

        Built per entity on first use so that alive() need not scan every segment from the game's start.

        Returns:
            The segment list, or None when t is outside BUCKETS (the caller then scans all segments).
        """
        q = int(math.floor(t))
        b0, b1 = BUCKETS
        if not b0 <= q < b1:
            return None
        bk = self._bk.get(ent)
        if bk is None:
            nb = b1 - b0
            bk = self._bk[ent] = [[] for _ in range(nb)]
            for seg in self.seg.get(ent, ()):  # a segment is active at t when t0 - 1e-4 <= t < t1 - 1e-4
                lo = max(int(math.floor(seg[0] - 1e-4)), b0) - b0
                hi = min(int(math.floor(min(seg[1] - 1e-4, b1))), b1 - 1) - b0
                for b in range(lo, hi + 1):
                    bk[b].append(seg)
        return bk[q - b0]

    def alive(self, ent: int, t: float):
        """The segments of the instances alive on an entity at parse time t, in seg's order.

        A segment is current when t0 - 1e-4 <= t < t1 - 1e-4; a timed instance over 1 s is gone once its duration has
        passed (d - age <= 0).

        Args:
            ent: the entity index.
            t: parse time (s).

        Yields:
            (segment, age s): the segment (t0, t1, name, ix, d, ct, st) and t + offset - ct (may be negative).
        """
        if ent not in self.seg:  # most creeps have no segment at all
            return
        segs = self._bucket(ent, t)
        if segs is None:
            segs = self.seg[ent]
        t_hi = t + 1e-4
        t_lo = t - 1e-4
        t_off = t + self.offset
        for g in segs:
            if g[0] > t_hi:
                break
            if t < g[1] - 1e-4:
                el = t_off - g[5]
                if g[4] > 1.0 and g[4] - el <= 0:
                    continue
                yield g, el

    def at(self, ent: int, t: float) -> list[tuple[str, int, float, float, int]]:
        """The instances on an entity at parse time t, as the bot API lists them (GetModifierList: each separately).

        Args:
            ent: the entity index.
            t: parse time (s).

        Returns:
            [(name, ix, age s, remaining s, stacks)] in creation order (ct, then ix). age is the time since the
            creation (at least 0); remaining is duration - age (at least 0) for a timed instance and -(1 + age) for a
            permanent one (GetModifierRemainingDuration's values).
        """
        if ent not in self.seg:
            return []
        segs = self._bucket(ent, t)
        if segs is None:
            segs = self.seg[ent]
        if not segs:
            return []
        t_hi = t + 1e-4
        t_off = t + self.offset
        out = []
        for g in segs:
            if g[0] > t_hi:
                break
            if t < g[1] - 1e-4:
                el = t_off - g[5]
                d = g[4]
                if d > 1.0 and d - el <= 0:
                    continue
                age = el if el > 0.0 else 0.0
                rem = (d - el if d > el else 0.0) if d > 0 else -(1.0 + age)
                out.append((g[5], g[3], g[2], age, rem, g[6]))
        if not out:
            return []
        if len(out) > 1:
            out.sort()
        return [(n, ix, age, rem, st) for _, ix, n, age, rem, st in out]
