"""Modifiers and attack range as the bot scripting API reports them, reconstructed from a replay's Items sidecar.

The parser's Items class writes one sidecar per game (ID.items.jsonl). Its 'm' lines are modifier adds and removals per
entity (e, ix the modifier's slot, n the name, d the duration, ct the creation time in server game time, st the stack
count) and its 'i' lines are inventory slot changes. Side turns them into per-entity modifier segments and per-hero
range-item spans, and answers two queries for a unit at parse time t: mods() and range_bonus(). ItemsFile is the shared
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
    from orjson import loads as _loads
except ImportError:  # pragma: no cover
    from json import loads as _loads

RANGE_ITEMS = {"item_dragon_lance": 130, "item_hurricane_pike": 130}
RANGE_MODS = {"modifier_dragon_knight_dragon_form": 350, "modifier_earthshaker_enchant_totem": 100}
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

    def __init__(self, path: Path):
        path = Path(path)
        if path.suffix == ".zst":
            import subprocess
            raw = subprocess.run(["zstd", "-dcq", str(path)], stdout=subprocess.PIPE, check=True).stdout
        else:
            raw = path.read_bytes()
        self._raw: dict[bytes, list[tuple[int, bytes]]] = defaultdict(list)
        for i, line in enumerate(raw.splitlines()):
            self._raw[line[6:line.find(b'"', 6)] if line[:6] == b'{"k":"' else b""].append((i, line))
        self._parsed: dict[bytes, list[tuple[int, dict]]] = {}

    def _kind(self, k: bytes) -> list[tuple[int, dict]]:
        p = self._parsed.get(k)
        if p is None:
            p = self._parsed[k] = [(i, _loads(line)) for i, line in self._raw[k]]
        return p

    def exact(self, kind: bytes) -> list[dict]:
        """The parsed lines of exactly one kind (b"u" does not include b"uc"), in file order."""
        return [d for _, d in self._kind(kind)] if kind in self._raw else []

    def lines(self, *prefixes: bytes) -> list[dict]:
        """The parsed lines whose kind starts with one of the prefixes (b"i" takes i and i2), in file order."""
        ks = sorted(k for k in self._raw if k and any(k.startswith(p) for p in prefixes))
        if len(ks) == 1:
            return [d for _, d in self._kind(ks[0])]
        return [d for _, d in sorted((x for k in ks for x in self._kind(k)), key=lambda x: x[0])]


class Side:
    """One game's modifier segments and range items.

    Attributes:
        seg: entity -> modifier segments [(t0, t1, name, d, ct, st)] sorted by t0; an update of a modifier ends its
            segment and starts a new one; t1 is 1e9 for one still open at the end of the parse.
        items: hero entity -> range-item spans [(t0, t1, bonus)] in inventory slots 0-5.
        offset: the game's ct - t offset (s), 0 when no add carries ct.

    Args:
        path: the game's Items sidecar.
        src: an ItemsFile of path already read, else path is read.
    """

    def __init__(self, path: Path, src: ItemsFile | None = None):
        names, _ = vocab()
        want = set(names) | set(RANGE_MODS)
        open_: dict[tuple, tuple] = {}
        self.seg: dict[int, list] = defaultdict(list)
        offs = []
        slots: dict[tuple, tuple] = {}
        self.items: dict[int, list] = defaultdict(list)
        end = 0.0
        for d in (src or ItemsFile(path)).lines(b"m", b"i"):
            if d["k"][0] == "m":
                if d["a"] == 1 and d["n"] not in want:  # removals carry no real name (class 0), so they are matched by (e, ix)
                    continue
                t, key = d["t"], (d["e"], d["ix"])
                end = max(end, t)
                prev = open_.pop(key, None)
                if prev:
                    self.seg[d["e"]].append((prev[0], t) + prev[1:])
                if d["a"] == 1:
                    if prev is None and d.get("ct", 0) > 0:
                        offs.append(d["ct"] - t)
                    open_[key] = (t, d["n"], d.get("d", -1.0), d.get("ct", 0.0), d.get("st", 0))
            else:
                if d["s"] >= MAIN:
                    continue
                t, key = d["t"], (d["e"], d["s"])
                end = max(end, t)
                prev = slots.pop(key, None)
                if prev:
                    self.items[d["e"]].append((prev[0], t, prev[1]))
                b = RANGE_ITEMS.get(d.get("n") or "", 0)
                if b:
                    slots[key] = (t, b)
        for (e, _), v in open_.items():
            self.seg[e].append((v[0], 1e9) + v[1:])
        for (e, _), v in slots.items():
            self.items[e].append((v[0], 1e9, v[1]))
        self.offset = statistics.median(offs) if offs else 0.0
        for e in self.seg:
            self.seg[e].sort()
        self._bk: dict[int, dict] = {}

    def _bucket(self, ent: int, t: float):
        """The segments of ent that can be active at t (those meeting [floor(t), floor(t) + 1)), in their order.

        Built per entity on first use so that mods() need not scan every segment from the game's start.

        Returns:
            The segment list, or None when t is outside BUCKETS (the caller then scans all segments).
        """
        q = math.floor(t)
        if not BUCKETS[0] <= q < BUCKETS[1]:
            return None
        bk = self._bk.get(ent)
        if bk is None:
            bk = self._bk[ent] = defaultdict(list)
            for seg in self.seg.get(ent, ()):  # a segment is active at t when t0 - 1e-4 <= t < t1 - 1e-4
                lo, hi = math.floor(seg[0] - 1e-4), math.floor(min(seg[1] - 1e-4, BUCKETS[1]))
                for b in range(max(lo, BUCKETS[0]), min(hi, BUCKETS[1] - 1) + 1):
                    bk[b].append(seg)
        return bk.get(q, ())

    def mods(self, ent: int, t: float) -> list[tuple[str, float, int]]:
        """The modifiers on an entity at parse time t.

        Args:
            ent: the entity index.
            t: parse time (s).

        Returns:
            [(name, remaining s or -1 for permanent, stacks)], one entry per name.
        """
        if ent not in self.seg:  # most creeps have no segment at all
            return []
        out = {}  # one per name, the latest (the bot's list names each once; an aura's stale instances lack a removal)
        segs = self._bucket(ent, t)
        for t0, t1, n, d, ct, st in self.seg.get(ent, ()) if segs is None else segs:
            if t0 > t + 1e-4:
                break
            if t < t1 - 1e-4:
                rem = -1.0 if d <= 0 else d - (t + self.offset - ct)
                # A removal ends a segment (matched by e, ix), but some removals are missing (a bottle's, for one), so
                # a timed modifier over 1 s also ends by its duration. An aura's 0.5 s is refreshed without a line, so
                # it ends at its removal only.
                if d <= 1.0 or rem > 0:  # an aura past its duration reports 0; the model ignores an aura's rem (the vocab's mod_kind)
                    out[n] = (n, max(rem, 0.0) if d > 0 else -1.0, st)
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
        on = {n for n, _, _ in (self.mods(ent, t) if mods is None else mods) if n in RANGE_MODS}
        b = sum(RANGE_MODS[n] for n in on)
        if ranged or on & MAKES_RANGED:
            b += max((v for t0, t1, v in self.items.get(ent, ()) if t0 <= t + 1e-4 < t1), default=0)
        return b
