"""Build behaviour-cloning tables from parsed packs of 1v1 mid games.

Input is one or more extracted pack directories, each holding a manifest and per game the parser's lane file (ID.jsonl),
ability sidecar (ID.abil.jsonl) and Items sidecar (ID.items.jsonl). Every game contributes both mid heroes' sides. The
output directory gets OUT/train and OUT/test, each with the Parquet tables below, episodes.json, a flags file,
skipped_games.json and vocab.json (the vocabularies' hash, checked by the conversion and the trainer).

Episodes. Each (match, side) is one episode covering true game time 0 to UNTIL from the horn (step = true time / 0.1);
a game without a horn is left out. Each episode records true_start_s, offset_s and clock_basis. Matches are split by the
sha1 of their id: a tenth is test (written to OUT/test only), the rest is split into folds 0-3; both sides of a match
share the split.

Tables (each keyed by ep and step; "ent" is the unit column's code: -1 our hero, -2 theirs, else the entity index):

  units.parquet  the unit rows of the obs / stepdata tables, plus:
                 rngb  the attack range bonus that the bot's GetAttackRange includes and the replay's base
                       m_iAttackRange (rng) lacks (hero_mods.Side.range_bonus: Dragon Lance / Hurricane Pike, dragon
                       form, Enchant Totem); 0 on creeps and towers
                 hlvl  a hero's level (m_iCurrentLevel, the bot's GetLevel; theirs only in rows where they are seen);
                       0 for non-heroes
                 bdp   a tier 2+ tower's backdoor protection (backdoor(): no enemy creep within game.json's
                       backdoor.radius (900) for its activation_time (15 s); the bot API does not list it, so it is
                       derived for both sides); 0 for non-towers and tier 1 towers,
                       which have none. The mid T1 / T2 towers have rows (obs.TOWER).
                 wx wy wfx wfy wsx wsy (world position, facing x 100, shot target minus position:
                       obs.WORLD_COLS); fog (their hero's row kept from its last sighting: steps since, 0 on a seen row;
                       cleared on its death; a remembered row has seen 0, no activity, attack or launches, and its
                       level, vitals and modifiers as last seen); vh vmh vm vmm vhr vmr (a hero's health, max health,
                       mana, max mana, health and mana regen x 100, from the lane file's h and the Items r lines);
                       rst rty rsn (a rune spot's row, kind obs.RUNE, ent RUNE_ENT + slot: rune_obs)
  steps.parquet  one row per labelled step (stepdata.step_rows on the raw clicks, each aligned to the last step whose
                 frame is before the click). Dropped before labelling: rune pickups are relabelled (below), cast
                 clicks repeating an ability already in its wind-up, and an attack click on the target of the last
                 kept order, itself an attack, within 0.5 s of that run's latest click (attack_repeats). wpx wpy
                 are the click's world point; the mask rule adds lm.
  ground.parquet the obs ground rows, then w0..w31 (the ground ring in world axes), tod (time of day x 10000) and
                 alive (their hero alive).
  abil.parquet   each step's ability slots (slots 0..5 of m_vecAbilities that hold an ability; no talents):
                 ep step who slot ab lvl ph cd mc ok ch hd ac tg au. who 0 is our hero, with every field. who 1 is
                 theirs, only at steps where our team sees them and only what a human sees in the UI: ab, ph (the
                 cast animation), hd ac tg au; lvl 0, cd -1, mc 0 and ch 0 (these reveal the level), ok 0
                 (IsFullyCastable would reveal readiness). ab is the ability id (vocab.ABILITIES' order + 1, 0
                 unknown); lvl the level; ph 1 in the ability phase; cd the cooldown left in 0.1 s; mc the mana cost;
                 ok castable now (levelled, activated, off cooldown, enough mana); ch charges; hd hidden; ac
                 activated; tg toggled on; au autocast on.
  casts.parquet  each cast click (orders 5 cast_pos, 6 cast_target, 7 tree, 8 no target, 9 toggle, 20 autocast) at the
                 step where step_rows places a click: ep step dt ty slot ab item tgt px py beh iid wpx wpy.
                 slot / ab identify the ability (the order's ab is the ability's entity index, the ability sidecar's
                 ai); item 1 for an item cast (slot -1, ab 0, iid the item id from vocab.load_ids); tgt the unit
                 target in the units' ent code (-9 none); px py the point in the lane frame (0 0 none); beh the
                 ability's behaviour bits (BEH). A cast click while that ability is already in its phase (an earlier
                 click started the wind-up) gives no row and no step label: a repeat during the wind-up changes
                 nothing in game, as measured with the bot API and on replay casts.
  mods.parquet   the modifiers the bot API shows on each unit row at a step (hero_mods; the vocabulary's "own" names
                 on our hero only): ep step ent mod rem st, one row per name of the alive instances
                 (hero_mods.Instances, as mods_inst.parquet). mod is the vocabulary id (from 1), rem the remaining
                 duration in 0.1 s (GetModifierRemainingDuration; -1 permanent), st the stack count.
  items.parquet, item_labels.parquet  our hero's inventory and item uses (item_obs), numbered like episodes.json.
  kills.parquet  each lane creep death in the episode, from the lane file's k lines (the combat log's DEATH matched
                 to the creep's entity; kent the killing hero's entity): ep, step (align_step: the last step before
                 the death, the creep still in that step's rows), ent, own (1 our side's creep), who (1 our hero, 2
                 theirs, 0 not a hero), deny (the killer's team is the creep's), rclick (a right-click, not a spell).
                 Our last hit is who 1 and not deny; our deny is who 1 and deny.
  mods_inst.parquet mods.parquet's unit rows with each modifier instance separately, in creation order:
                 ep step ent mod ix age rem st (hero_mods.Instances: ix the sidecar's instance index, age the time
                 since creation in 0.1 s, rem the bot API's remaining duration in 0.1 s, -10 x (1 + age s) for a
                 permanent one; Invoker's orbs keep the 3 newest).
  labels_all.parquet every hero click of clicks.parquet with the label it resolves to as its step's only click
                 (label_rows: type tgt px py wpx wpy lm rk tc nu seq as in steps, the cast columns as in casts), plus
                 the inserted attacks; chosen 1 marks the steps.parquet labels, cast 1 the casts.parquet rows
                 (docs/built-tables.md).
  vecs.parquet   each kept cast_pos click (ty 5) of one of our VECTOR_TARGETING abilities with its vector order: the
                 lane file's order of type 30 (DOTA_UNIT_ORDER_VECTOR_TARGET_POSITION, same ab) sent at most
                 VEC_PAIR_S before it. The client sends the 30 first, in the same tick or 1-2 ticks earlier; its
                 position is the vector's second point and the 5's position its start (checked on Void Spirit's
                 Aether Remnant: 24 of 24 casts paired, the start -> end direction pointing at the enemy hero, median
                 error 6 deg). Columns: ep step slot ab px py vx vy wpx wpy wvx wvy; step, slot and ab as in
                 the cast's casts row, px py its start, vx vy the second point (lane frame; w*: world). A vector cast
                 with no 30 before it has no row (counted).

A PICKUP_RUNE click on a rune at a power spot becomes an attack label on that spot's row (the attack repeat rule
then applies to it). Every clean_labels rule runs (stophold, rep, amove, implicit, mask), applied after the pickups, wind-up repeats and attack repeats; mask adds steps.lm (1: no type,
cell or target loss). The active rules and their counts are written to flags.

Usage:
    python -m dotaparse.build build OUT DIR... [--heroes Invoker,QueenOfPain,...] [--exclude FILE]
    --heroes keeps only the games with one of the named heroes in the pair, and only those heroes' sides (default all);
    --exclude names a file of game ids to skip (datacheck's failures).
"""
from __future__ import annotations

import argparse
import bisect
import hashlib
import os
import json
from collections import Counter, defaultdict
from pathlib import Path
import numpy as np

try:  # orjson parses the sidecar lines much faster than the stdlib and gives the same values
    from orjson import loads as _loads
except ImportError:  # pragma: no cover
    from json import loads as _loads

from dotatables.vocab import ATTACK_ACTS, BEH, beh_bits, hero_key

NSPOT = 2
RUNE_ENT = -20

from dotaparse import hero_mods, item_obs, maps, obs, rune_obs, stepdata, vocab
from dotaparse.lane import load

UNTIL = float(os.environ.get("DOTAPARSE_UNTIL", "360"))  # the horizon (s; the parse runs to 360)
ABILITIES = vocab.ABILITIES
assert ABILITIES == sorted(set(ABILITIES)) and all(set(ABILITIES) <= set(vocab.cast_points(k)) for k, _, _ in vocab.KVS), \
    "the ability vocabulary: not sorted unique, or a name without a cast points entry"
AB_ID = {n: i + 1 for i, n in enumerate(ABILITIES)}
CAST_TYPES = (5, 6, 7, 8, 9, 20)
NSLOT = 6
ABIL_COLS = ("ep", "step", "who", "slot", "ab", "lvl", "ph", "cd", "mc", "ok", "ch", "hd", "ac", "tg", "au")
MOD_COLS = ("ep", "step", "ent", "mod", "rem", "st")
CAST_COLS = ("ep", "step", "dt", "ty", "slot", "ab", "item", "tgt", "px", "py", "beh", "iid")
# the label sources (steps.parquet rk tc nu seq, casts.parquet tc seq nu temp tpx tpy, clicks.parquet): rk is the raw
# order type (1-40) of the click a label came from, or one of these for a label that is not the click as given
RK = {"amove_attack": 64,    # an attack inserted at the swing an attack-move click led to (clean_labels amove)
      "implicit_attack": 65, # an attack inserted at a swing no click asked for (clean_labels implicit)
      "stop_hold": 66,       # a stop click stored as hold (clean_labels stophold)
      "amove_move": 67,      # an attack-move click stored as a move (clean_labels amove)
      "move_to_point": 68,   # a move to a unit stored as a move to the unit's position
      "pickup_spot": 69,     # a rune pickup at a power spot stored as an attack on the spot's row
      "attack_rune": 70}     # an attack click on a live rune entity (kept as clicked: its target has no unit row)
TREE_TEMP = 2475  # a tree cast target at or above this is a temporary tree: its entity index + TREE_TEMP
PLANT = (0.1, 1.5)  # s before a cast on a temporary tree: the hero's latest cast-at-position click in it planted it


def _tc(t_click: float, start: float, dt: float) -> int:
    """A click's time within its step, ms (uint8): t_click - (start + dt), clipped to 0-255."""
    return max(0, min(255, int(round((t_click - start - dt) * 1000))))


def cast_src(o: dict, clicks: list[tuple[dict, int]]) -> tuple:
    """A cast click's source columns: (tc, seq, nu, temp, tpx, tpy).

    temp is 1 for a cast on a temporary tree; tpx, tpy are then the world point of the hero's latest cast-at-position
    click PLANT seconds before it (the planting click), else NaN (a static tree's position is not stored).
    """
    temp = int(o["ty"] == 7 and o["otgt"] >= TREE_TEMP)
    px = py = float("nan")
    if temp:
        t = o["t_click"]
        hit = [c for c, _ in clicks if c["type"] == 5 and c.get("pos") and t - PLANT[1] <= c["t"] <= t - PLANT[0]]
        if hit:
            px, py = float(hit[-1]["pos"][0]), float(hit[-1]["pos"][1])
    return (o.get("tc", 0), min(255, o.get("seq", 0)), min(255, o.get("nu", 0)), temp, px, py)


def click_rows(ep: int, hero: int, clicks: list[tuple[dict, int]], start: float, end: float, fates: dict, in_window: set) -> list[tuple]:
    """clicks.parquet rows of one episode: every hero click before the episode's end, with what became of it.

    Args:
        ep: the episode index.
        hero: our hero's entity (left out of units).
        clicks: obs.Demo.hero_clicks(): (lane file o line, seq) in file order; the index is the click's cid.
        start, end: the episode's first and end times (frame time, s).
        fates: cid -> stepdata.FATE code, for the clicks that reached the label path.
        in_window: the cids obs.Demo.orders returned (the rest of the window's clicks had no frame before them).

    Returns:
        (ep, step, t, tc, seq, ty, ab, tgt, wpx, wpy, q, nu, fate, units) tuples; step is floor((t - start) / STEP)
        (negative before the start), t the click's time from the start, units the other units the order commands.
    """
    rows = []
    for cid, (c, seq) in enumerate(clicks):
        t = c["t"]
        if t >= end:
            break
        rel = t - start
        step = int(np.floor(rel / obs.STEP + 1e-6))
        if rel < -1e-3:
            fate = stepdata.FATE["pre_window"]
        elif cid not in in_window:
            fate = stepdata.FATE["no_frame"]
        else:
            fate = fates.get(cid, stepdata.FATE["no_type"])
        pos = c.get("pos") or (float("nan"), float("nan"))
        rows.append((ep, max(-32768, step), rel, max(0, min(255, int(round((rel - step * obs.STEP) * 1000)))), min(255, seq),
                     c["type"], c.get("ab", -1), c.get("tgt", 0), float(pos[0]), float(pos[1]), int(bool(c.get("q"))),
                     min(255, len(c["units"]) - 1), fate, [int(u) for u in c["units"] if u != hero]))
    return rows


LABEL_FIELDS = (("ep", "int32"), ("step", "int16"), ("cid", "int32"), ("t", "float32"), ("ty", "uint8"), ("fate", "uint8"),
                ("chosen", "uint8"), ("cast", "uint8"), ("type", "uint8"), ("tgt", "int16"), ("px", "int16"), ("py", "int16"),
                ("wpx", "int16"), ("wpy", "int16"), ("lm", "uint8"), ("rk", "uint8"), ("tc", "uint8"), ("nu", "uint8"),
                ("seq", "uint8"), ("slot", "int16"), ("ab", "int16"), ("item", "uint8"), ("iid", "int16"), ("islot", "int8"),
                ("ctgt", "int16"), ("cpx", "int16"), ("cpy", "int16"), ("cwx", "int16"), ("cwy", "int16"), ("beh", "int16"))
_NO_CAST = (-1, 0, 0, 0, -1, -9, 0, 0, 0, 0, 0)  # labels_all's cast columns of a click that is not a cast


def cast_cols(o: dict, ab: "Abil", ours: int, them: int, item_names: dict, ids: dict) -> tuple:
    """A cast click's casts.parquet columns: (slot, ab id, item, tgt, px, py, beh, iid, wpx, wpy, ability name).

    Args:
        o: the click dict (obs.Demo.orders).
        ab: the game's abilities (ab.kvs: its KV set, for the behaviour bits).
        ours, them: our hero's and their hero's entities.
        item_names: our hero's item entity -> name.
        ids: item name -> id (vocab.load_ids).
    """
    hit = ab.by_ai.get((ours, o["ab"]))
    slot, name = hit if hit else (-1, "")
    tgt = -9
    if o["ty"] == 6:
        tgt = -1 if o["otgt"] == ours else -2 if o["otgt"] == them else o["otgt"]
    if o["ty"] == 7:  # a tree: its id as clicked (TREE_TEMP + the entity index for a temporary tree)
        tgt = o["otgt"]
    px, py = o.get("pos", (0, 0)) if o["ty"] == 5 else (0, 0)
    iid = ids.get(item_names.get(o["ab"], ""), 0) if hit is None else 0  # the clicked item's id (vocab.load_ids; 0 unknown)
    wpx, wpy = o.get("wpos", (0, 0)) if o["ty"] == 5 else (0, 0)
    return (slot, AB_ID.get(name, 0), int(hit is None), obs.i16(tgt), obs.i16(px), obs.i16(py), beh(name, ab.kvs), iid, obs.i16(wpx), obs.i16(wpy), name)


def _clean_rewrite(o: dict, rules) -> dict:
    """clean_labels.clean's per-click rewrites (stophold, amove's move, mask's move_to) with build's rk codes, for a
    click its rep rule dropped: the label it would have given as its step's only click."""
    o = {**o, "lm": 0}
    if "stophold" in rules and o["order"] == "stop":
        o["order"] = "hold"
    if "amove" in rules and o["ty"] == 3:  # (to the click's own point: a dropped repeat has no swing of its own)
        o["order"] = "move"; o["amove"] = True
    if "mask" in rules and o["ty"] == 2 and o["order"] == "move_to":
        o["lm"] = 1
    if o["ty"] == 21 and o["order"] == "hold":
        o["rk"] = RK["stop_hold"]
    elif o.get("amove"):
        o["rk"] = RK["amove_move"]
    return o


def _single(ep: int, o: dict) -> tuple:
    """The step_rows label of o as its step's only click: (type, tgt, px, py, wpx, wpy, lm, rk, tc, nu, seq).

    Past the episode's end too (fate outside); type 0 (tgt -1, points 0) for an order step_rows gives no label.
    """
    r = list(stepdata.step_rows(ep, [o], 1 << 20, True, src=True))
    if not r:
        return (0, -1, 0, 0, 0, 0, int(o.get("lm", 0)), o.get("rk", 0), o.get("tc", 0), o.get("nu", 0), o.get("seq", 0))
    w = list(stepdata.step_rows(ep, [{**o, "pos": o["wpos"]} if "wpos" in o else o], 1 << 20))
    r = r[0]
    return (r[2], r[3], r[4], r[5], w[0][4], w[0][5]) + r[7:]


def label_rows(ep: int, n: int, od: list[dict], base: dict, ck: list[tuple], start: float, cast_of, held: dict, rules) -> list[tuple]:
    """labels_all.parquet rows of one episode: every hero click with the label it resolves to, plus the inserted labels.

    Args:
        ep: the episode index.
        n: the episode's step count.
        od: the label path's final orders (what step_rows reads for steps.parquet), inserted attacks included.
        base: cid -> the click dict after its label source fields and rune relabelling, before any drop (copies).
        ck: the episode's click_rows (index = cid), with their fates.
        start: the episode's stored start (s).
        cast_of: o -> cast_cols(o, ...) of the episode.
        held: our hero's item entity -> [(t0, t1, inventory slot)].
        rules: the active cleaning rules.

    Returns:
        LABEL_FIELDS tuples sorted by (step, t, cid) (inserted labels: cid -1, after the clicks of equal time).
    """
    fw: dict = {}  # the final orders' fates by position: which order is each step's label
    list(stepdata.step_rows(ep, [{**o, "cid": k} for k, o in enumerate(od)], n, fate=fw))
    final = {o["cid"]: (k, o) for k, o in enumerate(od) if "cid" in o and "ins" not in o}
    rows = []

    def row(cid, t, ty, fate, chosen, o, cast):
        step = int(round(o["dt"] / obs.STEP)) if o is not None else -1
        lab = _single(ep, o) if o is not None else (0, -1, 0, 0, 0, 0, 0, 0, 0, 0, 0)
        cc = _NO_CAST
        if o is not None and o["ty"] in CAST_TYPES:
            c = cast_of(o)
            isl = next((s for t0, t1, s in held.get(o["ab"], ()) if t0 <= o["t_click"] < t1), -1) if c[2] else -1
            cc = (c[0], c[1], c[2], c[7], isl, c[3], c[4], c[5], c[8], c[9], c[6])
        rows.append((ep, step, cid, t, ty, fate, chosen, cast, *lab[:6], lab[6], lab[7], lab[8], min(255, lab[9]), min(255, lab[10]), *cc))

    for cid, r in enumerate(ck):
        fate = r[12]
        k, o = final.get(cid, (None, None))
        if o is None:
            o = base.get(cid)
            if o is not None and fate == stepdata.FATE["clean_rep"]:
                o = _clean_rewrite(o, rules)
        chosen = int(k is not None and fw.get(k) == stepdata.FATE["label"])
        cast = int(k is not None and o["ty"] in CAST_TYPES and int(round(o["dt"] / obs.STEP)) < n)
        row(cid, r[2], r[5], fate, chosen, o, cast)
    for k, o in enumerate(od):
        if "ins" in o:
            row(-1, o["t_click"] - start, o["ty"], stepdata.FATE["inserted"], int(fw.get(k) == stepdata.FATE["label"]), o, 0)
    rows.sort(key=lambda r: (r[1], r[3], r[2] if r[2] >= 0 else 1 << 30))
    return rows


def rune_alive(runes, ent: int, t: float) -> bool:
    """Whether ent is a rune entity alive at t (any kind; entity ids are reused, so by span, not by id)."""
    return any(r[0] == ent and r[5] <= t < r[6] for r in runes.spans)
VEC_COLS = ("ep", "step", "slot", "ab", "px", "py", "vx", "vy", "wpx", "wpy", "wvx", "wvy")  # vecs.parquet
VEC_ORDER, VEC_PAIR_S = 30, 0.25  # DOTA_UNIT_ORDER_VECTOR_TARGET_POSITION; its pairing window before the cast_pos click (s)


# the whole-game unit columns after bdp (world frame, fog memory, vitals, rune spot records) and ground columns
WHOLE_UCOLS = obs.WORLD_COLS + ("fog", "vh", "vmh", "vm", "vmm", "vhr", "vmr", "rst", "rty", "rsn")
WHOLE_GCOLS = tuple(f"w{i}" for i in range(32)) + ("tod", "alive")
LANE_SKIP = frozenset({b"lh", b"wv"})  # lane line kinds neither build nor attacks reads, so lane.load skips them


def ranged_of(cls: str, kvs: str) -> bool | None:
    """Whether a hero class attacks at range, from dotabc's hero table of the game's KV set.

    Args:
        cls: the networked class name (CDOTA_Unit_Hero_*).
        kvs: the game's KV set (vocab.kv_set of its build).

    Returns:
        True ranged, False melee, None when the hero is not in the table.
    """
    r = vocab.hero_rows(kvs).get(hero_key(cls))
    return None if r is None else bool(r[0])


def align_step(demo, start: float, t: float) -> int | None:
    """The step an event at parse time t is aligned to, by obs.Demo.orders' rule.

    Args:
        demo: the episode's obs.Demo.
        start: the episode's stored start (s).
        t: the event's parse time (s).

    Returns:
        The last step whose frame is before t, or None when t is before the first step's frame.
    """
    s = int((t - start) / obs.STEP) + 1
    while s >= 0 and demo.frames[demo.frame_index(start + s * obs.STEP)]["t"] >= t - 1e-3:
        s -= 1
    return s if s >= 0 else None


OUTGOING_DAMAGE = 18
SWING_MAX = 1.0  # s: longest time from a swing's start to its release


def hero_swings(ev: dict, hero: int, ranged: bool | None, demo, start: float, n: int) -> list[tuple]:
    """Lossless per-swing attack records for one hero: (t, step, tgt, how).

    tgt uses unit-row ent coding (-2 enemy hero, -1 unresolved, else entity id). how: 0 unresolved, 1 ranged, 2 melee.
    """
    pls = Counter(o["pl"] for o in ev.get("o", ()) if hero in o["units"])
    ctrl = pls.most_common(1)[0][0] if pls else None
    starts = sorted(a["t"] for a in ev.get("a", ()) if a["e"] == hero and a["act"] in ATTACK_ACTS)
    shots = sorted((p["t"], p["tgt"]) for p in ev.get("p", ()) if p["src"] == hero and p["atk"])
    shot_t = [s[0] for s in shots]
    hs, seen = [], set()
    for o in sorted(((x["t"], x["tgt"]) for x in ev.get("ov", ()) if x["ty"] == OUTGOING_DAMAGE and ctrl is not None and x["src"] == ctrl)):
        k = (round(o[0] * 30), o[1])
        if k not in seen:
            seen.add(k); hs.append(o)
    hit_t = [h[0] for h in hs]
    out = []
    for i, s in enumerate(starts):
        end = min(starts[i + 1] if i + 1 < len(starts) else float("inf"), s + SWING_MAX)
        X, how = None, 0
        j = bisect.bisect_right(shot_t, s)
        if j < len(shots) and shots[j][0] <= end:
            X, how = shots[j][1], 1
        elif not ranged:
            j = bisect.bisect_left(hit_t, s)
            if j < len(hs) and hs[j][0] <= end:
                X, how = hs[j][1], 2
        st = align_step(demo, start, s)
        step = st if (st is not None and st < n) else -1
        tgt = -1 if X is None else (-2 if X == demo.them else int(X))
        out.append((float(s), step, tgt, how))
    return out


def backdoor(frames: list, kvs: str, only: set | None = None, fl: dict | None = None) -> dict[int, list[tuple[float, float]]]:
    """Each tower's backdoor protection intervals.

    Protection is on from the pregame, off while an enemy creep is within the KV set's backdoor radius of the tower, and
    on again its activation_time s after the last such frame (game.json "backdoor"). The bot API does not list modifier_backdoor_protection_active, so it is
    derived. Checked on replays: every tower was protected from the pregame, and 3 of 4 mid-game activations fell within
    0.2 s of the modifier's creation time (the replay stream sends a tower's modifiers too rarely for a larger check).

    Args:
        frames: the lane file's frames (each with "t", "tw" tower rows and "c" creep rows).
        kvs: the game's KV set (vocab.kv_set of its build).
        only: the tower entities to compute (None: all); each tower is independent.
        fl: obs.Demo._flat()'s flat creep arrays, for a vectorised nearness test; None tests frame by frame.

    Returns:
        {tower entity: [(on, off)]} in parse time, off 1e9 for an interval still open at the end.
    """
    bd = vocab.game(kvs)["backdoor"]; BACKDOOR_R, BACKDOOR_T = bd["radius"], bd["activation_time"]
    out: dict[int, list] = {}
    last: dict[int, float] = {}; start: dict[int, float] = {}
    nears = None
    if fl is not None:  # every kept tower row's "enemy creep near" in one vectorised pass over obs.Demo._flat's creeps
        rows = [(k, tw[0], tw[1], tw[2], tw[3]) for k, f in enumerate(frames) for tw in f["tw"] if only is None or tw[0] in only]
        R = np.array([r[0] for r in rows], np.int64)
        c = fl["cnt"][R]
        own = np.repeat(np.arange(len(rows), dtype=np.int64), c)
        ci = np.arange(int(c.sum()), dtype=np.int64) - np.repeat(np.concatenate([[0], np.cumsum(c)[:-1]]).astype(np.int64), c) + np.repeat(fl["coff"][:-1][R], c)
        tt = np.array([r[2] for r in rows], np.int64)[own]
        tx, ty = np.array([r[3] for r in rows], np.float64)[own], np.array([r[4] for r in rows], np.float64)[own]
        hit = (fl["team"][ci] != tt) & ((fl["x"][ci] - tx) ** 2 + (fl["y"][ci] - ty) ** 2 <= BACKDOOR_R ** 2)
        nears = iter((np.bincount(own[hit], minlength=len(rows)) > 0).tolist())
    for f in frames:
        t = f["t"]
        for tw in f["tw"]:
            e, team, x, y = tw[0], tw[1], tw[2], tw[3]
            if only is not None and e not in only:  # towers are independent, so skipping others leaves these unchanged
                continue
            if e not in start and e not in last:
                start[e] = -1e9
            near = next(nears) if nears is not None else any(c[1] != team and (c[3] - x) ** 2 + (c[4] - y) ** 2 <= BACKDOOR_R ** 2 for c in f["c"])
            if near:
                if e in start:
                    out.setdefault(e, []).append((start.pop(e), t))
                last[e] = t
            elif e not in start and t - last[e] >= BACKDOOR_T:
                start[e] = last[e] + BACKDOOR_T
    for e, t0 in start.items():
        out.setdefault(e, []).append((t0, 1e9))
    return out


def on_at(iv: list, t: float) -> bool:
    """Whether t lies in one of the [a, b) intervals."""
    return any(a <= t < b for a, b in iv)


def beh(name: str, kvs: str) -> int:
    """An ability's behaviour bits (dotabc.consts.BEH) from the KV set's cast-point table; 0 for an unknown name."""
    return beh_bits(vocab.cast_points(kvs).get(name, {}).get("behavior", ""))


def vector_pairs(od: list[dict]) -> dict[int, dict]:
    """Pair each cast_pos click with its vector order.

    A cast_pos click (ty 5) pairs with the latest VEC_ORDER on the same ability (ab) at most VEC_PAIR_S before it
    (t_click) that no earlier cast has taken. The pair is also stored on the click as "_vec", because clean_labels.clean
    copies the dicts (so id(o) no longer matches afterwards) while the copies keep the key.

    Args:
        od: demo.orders' click dicts, before any filtering; modified in place.

    Returns:
        {id(click): its vector order dict}.
    """
    last: dict[int, dict] = {}
    out: dict[int, dict] = {}
    for o in sorted(od, key=lambda o: (o["t_click"], o["ty"] != VEC_ORDER)):  # a 30 and its 5 in one tick: the 30 first
        if o["ty"] == VEC_ORDER and o.get("pos"):
            last[o["ab"]] = o
        elif o["ty"] == 5:
            v = last.pop(o["ab"], None)
            if v is not None and o["t_click"] - v["t_click"] <= VEC_PAIR_S + 1e-3:
                out[id(o)] = v; o["_vec"] = v
    return out


def split_of(match) -> tuple[str, int]:
    """A match's split from the sha1 of its id: ("test", -1) for a tenth, else ("train", fold 0-3)."""
    h = int(hashlib.sha1(str(match).encode()).hexdigest(), 16)
    return ("test", -1) if h % 10 == 0 else ("train", (h // 10) % 4)


class Abil:
    """One game's ability sidecar (ID.abil.jsonl) indexed per hero and slot.

    Attributes:
        lines: (hero, slot) -> the slot's 'ab' lines in time order, with {"gone": True, "t": t} for an emptied slot.
        t: (hero, slot) -> those lines' times.
        by_ai: (hero, ability entity index) -> (slot, name), the last seen.
        pre: (hero, slot) -> per line the values rows_at needs: None for a line that gives no row (emptied, a talent,
            generic_hidden), else (ab id, l, ph, cd, t, mc, ch, hd, ac, tg, au).

    Args:
        path: the ability sidecar.
    """

    def __init__(self, path: Path, parsed: list[dict] | None = None):
        self.lines: dict[tuple[int, int], list[dict]] = defaultdict(list)
        self.t: dict[tuple[int, int], list[float]] = defaultdict(list)
        self.by_ai: dict[tuple[int, int], tuple[int, str]] = {}
        if parsed is None:
            raw_lines = [l for l in path.read_text(encoding="utf-8").splitlines() if l]
            parsed = json.loads("[" + ",".join(raw_lines) + "]") if raw_lines else []
        for r in parsed:
            k = r["k"]
            if k == "ab":
                key = (r["e"], r["s"])
                self.lines[key].append(r); self.t[key].append(r["t"])
                self.by_ai[(r["e"], r["ai"])] = (r["s"], r["n"])
            elif k == "gone":
                key = (r["e"], r["s"])
                self.lines[key].append({"gone": True, "t": r["t"]}); self.t[key].append(r["t"])
        # rows_at's values per line, computed once instead of reading the dicts at every step and slot
        self.pre: dict[tuple[int, int], list] = {
            key: [None if r.get("gone") or r["n"].startswith("special_bonus") or r["n"] == "generic_hidden" else
                  (AB_ID.get(r["n"], 0), r["l"], r["ph"], r["cd"], r["t"], r["mc"], r["ch"], r["hd"], r["ac"], r["tg"], r["au"])
                  for r in ls] for key, ls in self.lines.items()}
        by_hero: dict[int, list[tuple[int, list[float], list]]] = defaultdict(list)
        for (hero, s), ts in self.t.items():
            if 0 <= s < NSLOT and ts:
                by_hero[hero].append((s, ts, self.pre[(hero, s)]))
        for v in by_hero.values():
            v.sort(key=lambda x: x[0])
        self.by_hero: dict[int, list[tuple[int, list[float], list]]] = dict(by_hero)


def rows_at(ab: Abil, ep: int, step: int, hero: int, who: int, t: float, mana: float, out: list | None = None) -> list[tuple]:
    """A hero's abil.parquet rows at one step.

    Args:
        ab: the game's abilities.
        ep: the episode index.
        step: the step.
        hero: the hero's entity index.
        who: 0 our hero (every field), 1 theirs (only what the UI shows: see the module docstring).
        t: the step frame's parse time (s).
        mana: the hero's current mana (for ok).
        out: optional list to append into in place (avoids per-step list allocation).

    Returns:
        One ABIL_COLS tuple per ability slot that holds an ability.
    """
    slots = ab.by_hero.get(hero)
    if out is None:
        out = []
    if not slots:
        return out
    append = out.append
    tq = t + 1e-3
    bisect_r = bisect.bisect_right
    if who:
        for s, ts, pl in slots:
            i = bisect_r(ts, tq) - 1
            if i < 0:
                continue
            p = pl[i]
            if p is None:
                continue
            append((ep, step, 1, s, p[0], 0, p[2], -1, 0, 0, 0, p[7], p[8], p[9], p[10]))
    else:
        for s, ts, pl in slots:
            i = bisect_r(ts, tq) - 1
            if i < 0:
                continue
            p = pl[i]
            if p is None:
                continue
            abid, l, ph, rcd, rt, mc, ch, hd, ac, tg, au = p
            cd = rcd - (t - rt)
            if cd < 0.0:
                cd = 0.0
            ok = 1 if (l > 0 and ac == 1 and cd <= 0.0 and mana >= mc) else 0
            cd10 = int(round(cd * 10))
            if cd10 > 32767:
                cd10 = 32767
            append((ep, step, 0, s, abid, l, ph, cd10, mc, ok, ch, hd, ac, tg, au))
    return out


def windup_repeat(ab: Abil, hero: int, o: dict) -> bool:
    """Whether a cast click hits an ability of ours already in its phase (an earlier click started the wind-up).

    Args:
        ab: the game's abilities.
        hero: our hero's entity index.
        o: the click dict (ty, ab the ability's entity index, t_click).

    Returns:
        True when the click repeats a cast in its wind-up and gives no label.
    """
    if o["ty"] not in CAST_TYPES:
        return False
    hit = ab.by_ai.get((hero, o["ab"]))
    if hit is None:
        return False
    key = (hero, hit[0])
    ts, ls = ab.t.get(key, []), ab.lines.get(key, [])
    i = bisect.bisect_right(ts, o["t_click"] + 1e-3) - 1
    if i < 0 or ls[i].get("gone") or ls[i]["n"] != hit[1] or ls[i]["ph"] != 1:
        return False
    while i > 0 and not ls[i - 1].get("gone") and ls[i - 1]["n"] == hit[1] and ls[i - 1]["ph"] == 1:
        i -= 1  # back to the phase's first line (later lines of one phase: a cooldown / mana change during it)
    # The phase line is written in the click's own tick, so the line in force at t_click is usually the click's own
    # phase (measured on replays: 86% of the clicks a plain "in phase" test drops are such first clicks). A click is a
    # repeat only when the phase began at an earlier tick.
    return ls[i]["t"] < o["t_click"] - 0.5 / 30


def attack_repeats(od: list[dict], pause: float = 0.5) -> list[bool]:
    """Which of a window's clicks repeat an attack.

    An attack on the same target (target, target_ent) as the last kept order, itself an attack, within `pause` s of that
    run's latest click belongs to that run and gives no label.

    Args:
        od: the clicks, sorted by dt.
        pause: the longest gap (s) within a run.

    Returns:
        One flag per click, True for a repeat.
    """
    out, last, t_last = [], None, None
    for o in od:
        rep = (last is not None and o["order"] == "attack" and last["order"] == "attack" and o["dt"] - t_last <= pause
               and (o.get("target"), o.get("target_ent")) == (last.get("target"), last.get("target_ent")))
        out.append(rep)
        if rep:
            t_last = o["dt"]
        else:
            last, t_last = o, o["dt"]
    return out


class Vitals:
    """One game's Items 'r' lines: each hero's max mana and health / mana regen over time.

    Args:
        path: the game's Items sidecar.
        src: a hero_mods.ItemsFile of path already read, else path is read.
    """

    def __init__(self, path: Path, src: hero_mods.ItemsFile | None = None):
        self.t: dict[int, list[float]] = defaultdict(list); self.v: dict[int, list[tuple]] = defaultdict(list)
        for d in (src or hero_mods.ItemsFile(path)).exact(b"r"):
            self.t[d["e"]].append(d["t"]); self.v[d["e"]].append((d["mm"], d["hr"], d["mr"]))

    def at(self, hero: int, t: float) -> tuple:
        """(max mana, health regen, mana regen) from the last line at or before t; zeros before the first."""
        i = bisect.bisect_right(self.t.get(hero, []), t + 1e-3) - 1
        return self.v[hero][i] if i >= 0 else (0.0, 0.0, 0.0)


def frame_heroes(f: dict) -> dict:
    """A frame's {ent: hero row} (the last row per hero), using the index obs.Demo cached on the frame (_hs, _c) if any."""
    hs = f.get("_hs")
    if hs is None:
        fc = f.get("_c")
        hs = fc[2] if fc is not None else {h[0]: h for h in f["h"]}
    return hs


def fog_rows(step, ent, n: int, alive: list[bool]) -> list[tuple[int, int]]:
    """The steps at which their hero's remembered row is shown.

    A remembered row appears at each step that has unit rows where their hero is not seen but alive, after a sighting;
    a death clears the memory. whole_units writes it as a copy of the last seen row at the new step with seen 0, no
    activity or launches, and fog set.

    Args:
        step: the units' step column.
        ent: the units' ent column.
        n: the episode's step count.
        alive: per step, whether their hero is alive.

    Returns:
        [(index of the last seen row, step)] for each remembered row.
    """
    ix = np.flatnonzero(np.asarray(ent) == -2)
    them = dict(zip(np.asarray(step)[ix].tolist(), ix.tolist()))  # step -> their hero's row (the last of a step)
    have = set(np.asarray(step).tolist())
    out, mem = [], None
    for s in range(n):
        if s in them:
            mem = them[s]
        elif not alive[s]:
            mem = None
        elif mem is not None and s in have:
            out.append((mem, s))
    return out


def clock_ok(frames: list[dict]) -> bool:
    """Whether the frames' clock rises strictly up to UNTIL.

    A pause can run the parser's clock on and then back (17 of 373 games in one sample); the frame bisects need the
    clock sorted.
    """
    t = [f["t"] for f in frames if f["t"] <= UNTIL + 1]
    return all(b > a for a, b in zip(t, t[1:]))


def _lane_from_rows(rows: list[dict], skip: frozenset[bytes] = LANE_SKIP) -> dict:
    """Group pre-parsed lane JSONL rows into lane.load()'s dict (skipping unused kinds)."""
    skip_s = frozenset(k.decode("ascii") for k in skip) if skip else frozenset()
    heroes, frames, ev = {}, [], defaultdict(list)
    for r in rows:
        k = r["k"]
        if k == "f":
            frames.append(r)
        elif k == "hero":
            heroes[r["ent"]] = r
        elif k not in skip_s:
            ev[k].append(r)
    return {"heroes": heroes, "frames": frames, "ev": ev}


def episodes(dirs: list[Path], heroes: set[str] | None, exclude: set[int] = frozenset(), skipped: dict | None = None,
             recs: list[dict] | None = None, precheck=None):
    """Yield the episodes of the packs' games.

    Args:
        dirs: pack directories (manifest, ID.jsonl, ID.abil.jsonl, ID.items.jsonl).
        heroes: keep only games with one of these heroes in the pair, and only their sides; None for all.
        exclude: game ids to skip (datacheck's failures).
        skipped: counts of skipped games by reason ("excluded", "clock", "horn_origin"), updated in place.
        recs: optional game records list; when given, reads those games from dirs[0] without a manifest file.
        precheck: optional callable(d, g) -> (ok: bool, parsed: dict | None) to validate and reuse parsed JSONL in one pass.

    Yields:
        (x, demo, orders, ab) per episode: x the episode's fields (id, start, match, pov, hero, them, fold, split, horn
        fields), demo its obs.Demo, orders the lane file's orders, ab the game's Abil with the game's other readers
        attached (side, isc, lane_bits, runes, vit, kills, att_lane, att_pairs, att_stats; lane_ev, classes, hev).

    Raises:
        ValueError: a manifest pair whose heroes are not in the lane file.
    """
    from dotaparse import attacks as attacks_mod
    skipped = {} if skipped is None else skipped
    sources = [(dirs[0], recs)] if recs is not None else [(d, json.loads((d / "manifest").read_text())["games"]) for d in dirs]
    for d, games_list in sources:
        for g in games_list:
            pair = {int(k): v for k, v in g["pair"].items()}
            if heroes and not (set(pair.values()) & heroes):
                continue
            if int(g["id"]) in exclude:
                skipped["excluded"] = skipped.get("excluded", 0) + 1
                continue
            lane_p, abil_p = d / f"{g['id']}.jsonl", d / f"{g['id']}.abil.jsonl"
            parsed = None
            if precheck is not None:
                ok_chk, parsed = precheck(d, g)
                if not ok_chk:
                    skipped["excluded"] = skipped.get("excluded", 0) + 1
                    continue
            data = _lane_from_rows(parsed["lane"], LANE_SKIP) if parsed is not None else load(lane_p, LANE_SKIP)
            if not clock_ok(data["frames"]):
                skipped["clock"] = skipped.get("clock", 0) + 1
                continue
            try:
                offset = obs.horn_offset(data["frames"])
            except ValueError:
                skipped["horn_origin"] = skipped.get("horn_origin", 0) + 1
                continue
            ents = {}
            for e, h in data["heroes"].items():
                c = h["class"].removeprefix("CDOTA_Unit_Hero_")
                if pair.get(h["team"]) == c:
                    ents[h["team"]] = e
            if set(ents) != {2, 3}:
                raise ValueError(f"{g['id']}: the pair {pair} not among the heroes")
            ab = Abil(abil_p, parsed=parsed["abil"] if parsed is not None else None)
            items_p = d / f"{g['id']}.items.jsonl"
            isrc = hero_mods.ItemsFile(items_p, parsed=parsed["items"] if parsed is not None else None)  # read once, each line parsed once, shared by its four readers
            if g.get("build") is None:
                raise ValueError(f"{g['id']}: no build in {d / 'manifest'} (its KV set and map pick the game values)")
            kvs, ground, spots = vocab.kv_set(g["build"]), maps.ground_file(g["build"]), maps.rune_spots(g["build"])
            side = hero_mods.Side(items_p, kvs, isrc)  # side.inst: the alive instances of mods.parquet and mods_inst.parquet
            # the game's other readers ride on ab, keeping the yielded tuple's shape: modifiers / range, inventory,
            # orders
            ab.side, ab.isc = side, item_obs.Sidecar(items_p, isrc)
            # the frame times and cast orders item_obs.episode_rows needs, from the lane file already loaded
            ab.lane_bits = ([f["t"] for f in data["frames"]],
                            [o for o in data["ev"].get("o", []) if o["type"] in item_obs.CAST_ORDERS and o.get("ab", -1) > 0])
            ab.spots, ab.kvs = spots[0], kvs  # the power spots' (x, y, z), for their rows; the KV set
            ab.runes, ab.vit = rune_obs.Runes(items_p, spots, isrc), Vitals(items_p, isrc)
            ab.kills = data["ev"].get("k", [])  # for kills.parquet
            # attack targets computed once per game from the already-parsed lane data (shared by both POVs)
            ab.att_lane = attacks_mod.from_lane_data(data)
            ab.att_pairs, ab.att_stats = attacks_mod.attacks(ab.att_lane, vocab.game(kvs)["melee"])
            # what clean_labels needs for each hero's swings and releases (built lazily per hero)
            ab.lane_ev, ab.classes, ab.hev = data["ev"], {e: h["class"] for e, h in data["heroes"].items()}, {}
            split, fold = split_of(g["id"])
            orders = data["ev"].get("o", [])
            for team in (2, 3):
                if heroes and pair[team] not in heroes:
                    continue
                demo = obs.Demo(lane_p, ents[team], ents[5 - team], towers=True, data=data, kvs=kvs, ground=ground)
                yield ({**obs.horn_fields(str(g["id"]), pair[team], 0.0, offset), "match": str(g["id"]),
                        "build": int(g["build"]),
                        "frame": [float(demo.lane.own[0]), float(demo.lane.own[1]), float(demo.lane.dir[0]), float(demo.lane.dir[1])],
                        "pov": "rad" if team == 2 else "dire", "hero": pair[team], "them": pair[5 - team], "fold": fold,
                        "split": split}, demo, orders, ab)


def whole_units(a: dict, ucols: tuple, schema, rune_row: list):
    """Assemble the units table from column arrays.

    Args:
        a: a split's accumulator: "U" the episodes' unit columns, "XW" their WHOLE_UCOLS arrays [rows, len(WHOLE_UCOLS)]
            int64, "FOG" the remembered rows [k, 3] int64 (source row, step, fog), "RUNE" per episode (ep, steps int64
            [s], records int64 [s, NSPOT, 3] of (rst, rty, rsn), the spots' lane x y, the spots' map (x, y, z)).
        ucols: all unit column names.
        schema: the units' Arrow schema.
        rune_row: the default values of a rune spot's row, per column.

    Returns:
        A pyarrow Table, stably sorted by (ep, step): a step's units, then their hero's remembered row, then the spots.
    """
    import pyarrow as pa
    n0 = len(ucols) - len(WHOLE_UCOLS)
    XW = np.concatenate(a["XW"]) if a["XW"] else np.zeros((0, len(WHOLE_UCOLS)), np.int64)
    T = pa.table({**{c: pa.array(v, schema.field(c).type) for c, v in ucat(a["U"], ucols[:n0]).items()}, **{c: pa.array(XW[:, j], schema.field(c).type) for j, c in enumerate(WHOLE_UCOLS)}}, schema=schema)
    F = np.concatenate(a["FOG"]) if a["FOG"] else np.zeros((0, 3), np.int64)
    Tf = T.take(F[:, 0])
    for c, v in (("step", F[:, 1]), ("seen", 0), ("fog", F[:, 2]), ("act", 0), ("lage", obs.LAGE_MAX), ("inc", 0), ("sp", 0), ("sx", 0),
                 ("sy", 0), ("wsx", 0), ("wsy", 0)):
        Tf = Tf.set_column(ucols.index(c), c, pa.array(np.broadcast_to(np.asarray(v, np.int64), len(F)), schema.field(c).type))
    ix = {c: i for i, c in enumerate(ucols)}; K = NSPOT; RS = a["RUNE"]
    n = sum(len(r[1]) for r in RS) * K
    R = [np.full(n, v, np.int64) for v in rune_row]
    if RS:
        R[ix["ep"]] = np.concatenate([np.full(len(st) * K, ep) for ep, st, _, _, _ in RS])
        R[ix["step"]] = np.concatenate([np.repeat(st, K) for _, st, _, _, _ in RS])
        R[ix["ent"]] = np.tile(RUNE_ENT + np.arange(K), n // K)
        for c, j in (("rst", 0), ("rty", 1), ("rsn", 2)):
            R[ix[c]] = np.concatenate([rr[:, :, j].ravel() for _, _, rr, _, _ in RS])
        R[ix["x"]] = np.concatenate([np.tile(lxy[0::2], len(st)) for _, st, _, lxy, _ in RS])
        R[ix["y"]] = np.concatenate([np.tile(lxy[1::2], len(st)) for _, st, _, lxy, _ in RS])
        for c, j in (("wx", 0), ("wy", 1), ("z", 2)):  # the map's spawner place (z: its ground, the u lines' z)
            R[ix[c]] = np.concatenate([np.tile([int(round(s[j])) for s in sp], len(st)) for _, st, _, _, sp in RS])
    T = pa.concat_tables([T, Tf, pa.table({c: pa.array(r, f.type) for c, r, f in zip(ucols, R, schema)}, schema=schema)])
    T = T.take(np.lexsort((T["step"].to_numpy(), T["ep"].to_numpy())))
    return T.drop_columns(["x", "y", "fx", "fy", "sx", "sy"])


def ucat(parts: list[dict], names: tuple) -> dict:
    """Concatenate the episodes' unit columns ({column: int64 array} each), in episode order."""
    return {c: np.concatenate([p[c] for p in parts]) if parts else np.zeros(0, np.int64) for c in names}


def cols(rows: list[tuple], n: int) -> list:
    """Transpose row tuples into n column lists in one pass.

    Raises:
        ValueError: a row shorter than n.
    """
    if not rows:
        return [[] for _ in range(n)]
    out = [list(c) for c in zip(*rows)]
    if len(out) < n:  # zip stops at the shortest row, so a short row would otherwise drop columns silently
        raise ValueError(f"a row of {len(out)} values for {n} columns")
    return out


def build(out: Path, dirs: list[Path], heroes: set[str] | None, exclude: set[int] = frozenset(),
          recs: list[dict] | None = None, quiet: bool = False, precheck=None,
          fmt: str = "parquet", rel_prefix: str = "") -> dict:
    """Build the tables of the module docstring (including attacks.parquet).

    Args:
        out: the output directory.
        dirs: pack directories.
        heroes: keep only games with one of these heroes, and only their sides; None for all.
        exclude: game ids to skip.
        recs: optional game records list (reads from dirs[0] without a manifest file).
        quiet: suppress stdout summary prints (still returned in result["out"]).
        precheck: optional callable(d, g) -> (ok, parsed) for single-pass datacheck + build.
        fmt: "parquet" (writes out/train and out/test Parquets) or "track" (writes Track Store directly to out).
        rel_prefix: relative prefix recorded in Track Store dirs.txt (e.g. "r742/0042/c0").
    """
    import gc
    import pyarrow as pa
    import pyarrow.parquet as pq
    from dotaparse import attacks as attacks_mod, stepdata
    from dotaparse.vocab import load_ids
    was_gc = gc.isenabled()
    gc.disable()  # a pack's ~1M parsed JSON objects make the cyclic GC rescan the growing heap; the build creates no cycles
    try:
        return _build_impl(out, dirs, heroes, exclude, recs, quiet, pa, pq, attacks_mod, stepdata, load_ids,
                           precheck=precheck, fmt=fmt, rel_prefix=rel_prefix)
    finally:
        if was_gc:
            gc.enable()
        gc.collect()
        pa.default_memory_pool().release_unused()


def _build_impl(out, dirs, heroes, exclude, recs, quiet, pa, pq, attacks_mod, stepdata, load_ids,
                precheck=None, fmt: str = "parquet", rel_prefix: str = "") -> dict:
    us_, ss, gs = stepdata.schemas()
    us_ = pa.schema(list(us_) + [pa.field("act", pa.int16()), pa.field("lage", pa.uint8()), pa.field("inc", pa.uint8()),
                                 pa.field("sp", pa.uint8()), pa.field("sx", pa.int16()), pa.field("sy", pa.int16())]
                    + [pa.field(c, pa.int16()) for c in obs.STAT_COLS])
    ucols = stepdata.UNIT_COLS + obs.EXTRA_COLS + obs.STAT_COLS
    gcols = stepdata.GROUND_COLS
    asch = pa.schema([pa.field(c, pa.int32() if c == "ep" else pa.int16()) for c in ABIL_COLS])
    csch = pa.schema([pa.field(c, pa.float32() if c == "dt" else pa.int32() if c == "ep" else pa.int16()) for c in CAST_COLS])
    us_ = pa.schema(list(us_) + [pa.field("rngb", pa.int16()), pa.field("hlvl", pa.uint8()), pa.field("bdp", pa.uint8())])
    msch = pa.schema([pa.field("ep", pa.int32())] + [pa.field(c, pa.int16()) for c in MOD_COLS[1:]])
    ids = load_ids(); mod_ids, own_only = hero_mods.vocab()
    UCOLS0 = tuple(ucols)  # the unit columns Demo.episode returns
    ucols = ucols + ("rngb", "hlvl", "bdp")  # range bonus, a hero's level, a tower's backdoor protection
    gsch, ssch = gs, ss
    i16t, u8t = pa.int16(), pa.uint8()
    us_ = pa.schema(list(us_) + [pa.field(c, pa.uint16() if c in ("fog", "rsn") else pa.int8() if c in ("rst", "rty") else i16t) for c in WHOLE_UCOLS])
    ucols = ucols + WHOLE_UCOLS
    gsch = pa.schema(list(gsch) + [pa.field(c, u8t if c == "alive" else i16t) for c in WHOLE_GCOLS]); gcols = gcols + WHOLE_GCOLS
    ssch = pa.schema(list(ss) + [pa.field("wpx", i16t), pa.field("wpy", i16t)])
    csch = pa.schema(list(csch) + [pa.field("wpx", i16t), pa.field("wpy", i16t)])
    ix = {c: ucols.index(c) for c in ucols}
    rune_row = [0] * len(ucols)
    for c, v in (("lage", obs.LAGE_MAX), ("kind", obs.RUNE), ("rty", -1)):
        rune_row[ix[c]] = v
    sec = UNTIL
    scols = stepdata.STEP_COLS + ("wpx", "wpy", "lm")
    ssch = pa.schema(list(ssch) + [pa.field("lm", pa.uint8())])
    ccols = CAST_COLS + ("wpx", "wpy")
    # the label sources
    scols = scols + ("rk", "tc", "nu", "seq")
    ssch = pa.schema(list(ssch) + [pa.field(c, u8t) for c in ("rk", "tc", "nu", "seq")])
    ccols = ccols + ("tc", "seq", "nu", "temp", "tpx", "tpy")
    csch = pa.schema(list(csch) + [pa.field(c, u8t) for c in ("tc", "seq", "nu", "temp")] + [pa.field("tpx", pa.float32()), pa.field("tpy", pa.float32())])
    ksch_ = pa.schema([pa.field("ep", pa.int32()), pa.field("step", pa.int16()), pa.field("t", pa.float32()), pa.field("tc", u8t),
                       pa.field("seq", u8t), pa.field("ty", u8t), pa.field("ab", pa.int32()), pa.field("tgt", pa.int32()),
                       pa.field("wpx", pa.float32()), pa.field("wpy", pa.float32()), pa.field("q", u8t), pa.field("nu", u8t),
                       pa.field("fate", u8t), pa.field("units", pa.list_(pa.int32()))])
    vcols = VEC_COLS
    vsch = pa.schema([pa.field(c, pa.int32() if c == "ep" else pa.int16()) for c in vcols])
    ORDER_FIELDS = (
        ("ep", "int32"), ("cid", "int32"), ("step", "int16"), ("dt", "float32"), ("t_click", "float32"),
        ("ty", "uint8"), ("order", "string"), ("tgt", "int32"), ("otgt", "int32"),
        ("wpx", "int16"), ("wpy", "int16"), ("has_pos", "uint8"),
        ("rk", "uint8"), ("tc", "uint8"), ("nu", "uint8"), ("seq", "uint8"), ("windup", "uint8"),
        ("slot", "int16"), ("ab", "int16"), ("item", "int16"), ("ctgt", "int16"),
        ("beh", "int16"), ("iid", "int16"), ("temp", "uint8"), ("tpx", "float32"), ("tpy", "float32"),
    )
    osch = pa.schema([(c, getattr(pa, t)()) for c, t in ORDER_FIELDS])
    swsch = pa.schema([("ep", pa.int32()), ("t", pa.float32()), ("step", pa.int16()), ("tgt", pa.int32()), ("how", pa.uint8())])
    gsch_dyn = pa.schema([("ep", pa.int32()), ("step", pa.int16()), ("mana", pa.int16()), ("tod", pa.int16()), ("alive", pa.uint8())])
    acc = {s: {"U": [], "G": [], "A": [], "E": [], "IR": [], "IL": [], "RUNE": [], "XW": [], "FOG": [], "K": [], "VC": [], "CK": [], "MI": [], "OD": [], "SW": [], "ATT": [], "skipped": 0, "nU": 0} for s in ("train", "test")}
    ist: dict = defaultdict(int)
    skipped: dict = {}
    bd_game: list = [None, None]
    att_seen: set = set()
    att_stats: Counter = Counter()
    for x, demo, orders, ab in episodes(dirs, heroes, exclude, skipped, recs=recs, precheck=precheck):
        a = acc[x["split"]]
        ep = len(a["E"])
        U, grounds, n = demo.episode(ep, x["start"], sec, rings=False)
        if U is None:
            U = {c: np.zeros(0, np.float64 if c == "_t" else np.int64) for c in UCOLS0 + ("_ent", "_t")}
        NU = len(U["ep"])
        u_step, u_ent, u_kind, u_seen, u_ent_ = U["step"], U["ent"], U["kind"], U["seen"], U["_ent"]
        if n == 0:
            a["skipped"] += 1
            continue
        side = ab.side
        them_inst, vit = defaultdict(list), []
        bdp = getattr(demo, "_bdp", None)
        if bdp is None and demo.towers:  # once a game (both sides' demos share its frames), for the tier 2+ mid towers
            # only: the only rows read below
            if bd_game[0] != x["match"]:
                bd_game[:] = [x["match"], backdoor(demo.frames, ab.kvs, {e for e, (_, tier) in demo.tower_tiers.items() if tier >= 2}, demo._flat())]
            bdp = demo._bdp = bd_game[1]
        fs = [demo.frames[k] for k in demo._last_fi]  # each step's frame (reused from demo.episode)
        RB, LVL, BD = np.zeros(NU, np.int64), np.zeros(NU, np.int64), np.zeros(NU, np.int64)
        # range bonus and level (heroes), backdoor (towers), vitals and modifiers, for the unit rows that can have
        # any: a hero, a tower, or a seen (or our own) unit with modifier segments; the rest get no modifier row anyway
        side_seg = side.seg
        segs = np.fromiter(side_seg.keys(), np.int64, len(side_seg)) if side_seg else np.zeros(0, np.int64)
        cand = np.flatnonzero((u_kind <= 1) | (u_kind == obs.TOWER) | (((u_seen != 0) | (u_ent == -1)) & np.isin(u_ent_, segs)))
        u_t, u_proj = U["_t"], U["proj"]
        inst_at = side.inst.at
        range_mods = side.range_mods
        range_items = side.items
        makes_ranged = hero_mods.MAKES_RANGED
        vit_at = ab.vit.at
        tower_tiers = demo.tower_tiers
        demo_ours = demo.ours
        mi_out = a["MI"]
        mi_append = mi_out.append
        for i, step, kind, ent, rent, seen_, t, proj in zip(cand.tolist(), u_step[cand].tolist(), u_kind[cand].tolist(), u_ent_[cand].tolist(),
                                                            u_ent[cand].tolist(), u_seen[cand].tolist(), u_t[cand].tolist(), u_proj[cand].tolist()):
            insts = inst_at(ent, t) if (ent in side_seg and (kind <= 1 or seen_ or rent == -1)) else ()
            if kind <= 1:
                hs = frame_heroes(fs[step])
                on = {x[0] for x in insts if x[0] in range_mods}
                rb_v = sum(range_mods[nm] for nm in on) if on else 0
                if proj > 0 or (on and (on & makes_ranged)):
                    its = range_items.get(ent)
                    if its:
                        rb_v += max((v for t0, t1, v in its if t0 <= t + 1e-4 < t1), default=0)
                RB[i] = rb_v
                h_ = hs.get(ent)
                LVL[i] = h_[6] if h_ is not None else 0
                if h_ is not None:  # a hero's vitals (written into XW below)
                    mm, hr, mr = vit_at(ent, t)
                    vit.append((i, h_[3], h_[4], h_[5], mm, 100 * hr, 100 * mr))  # converted to int16 below, all at once
            elif kind == obs.TOWER and bdp and tower_tiers.get(ent, (0, 1))[1] >= 2:
                BD[i] = int(on_at(bdp.get(ent, ()), t))
                # a tier 1 tower has none: replays add modifier_backdoor_protection_active to the tier 2+ towers only
            if not seen_ and rent != -1:  # an unseen unit shows no modifiers, as in the bot API (its tower rows included)
                continue
            # mods_inst.parquet: every alive modifier instance on the unit row (downstream derives mods if needed)
            for n_, ix_, age, rem, st in insts:
                mid = mod_ids.get(n_)
                if mid and (n_ not in own_only or ent == demo_ours):
                    age10 = int(round(age * 10))
                    if age10 > 32767: age10 = 32767
                    rem10 = int(round(rem * 10))
                    if rem10 < -32768: rem10 = -32768
                    elif rem10 > 32767: rem10 = 32767
                    st_ = st if st <= 32767 else 32767
                    row_mi = (ep, step, rent, mid, ix_, age10, rem10, st_)
                    mi_append(row_mi)
                    if rent == -2:
                        them_inst[step].append(row_mi[3:])
        U["rngb"], U["hlvl"], U["bdp"] = RB, LVL, BD
        # their hero's memory, the rune spots and the ground's world columns
        demo_them = demo.them
        alive = [bool((h_ := frame_heroes(f_).get(demo_them)) is not None and h_[7]) for f_ in fs]
        # WHOLE_UCOLS for the ordinary rows: world frame columns, fog 0, a hero's vitals, no rune (merged in whole_units)
        XW = np.zeros((NU, len(WHOLE_UCOLS)), np.int64); XW[:, :6] = demo.world_rows; XW[:, WHOLE_UCOLS.index("rty")] = -1
        if vit:  # obs.i16's conversion: round half to even, then clip (np.rint rounds the same way)
            V_ = np.array(vit, np.float64); XW[V_[:, 0].astype(np.int64), 7:13] = np.clip(np.rint(V_[:, 1:]), -32768, 32767).astype(np.int64)
        fog = fog_rows(u_step, u_ent, n, alive)
        F = np.array([(a["nU"] + i, s_, s_ - int(u_step[i])) for i, s_ in fog], np.int64).reshape(-1, 3)
        for i, s_ in fog:
            a["MI"] += [(ep, s_, -2, *m) for m in them_inst.get(int(u_step[i]), ())]
        a["XW"].append(XW); a["FOG"].append(F)
        rec, rs_ = {}, np.unique(u_step).tolist()
        # the spots' records as an array [steps, NSPOT, 3], merged in whole_units; sight from our team's q lines, rec
        # starting fresh at the episode's first step
        rr = np.array([rune_obs.spots(fs[s_]["t"], ab.runes, demo.us, rec) for s_ in rs_], np.int64).reshape(len(rs_), NSPOT, 3)
        a["RUNE"].append((ep, np.asarray(rs_, np.int64), rr, [obs.i16(v) for k in range(NSPOT) for v in demo.lane(*ab.spots[k][:2])],
                          ab.spots))
        a["fog_rows"] = a.get("fog_rows", 0) + len(fog)
        gst = grounds[:, 1].tolist()
        vlines = demo.vision.lines
        vidx = demo._last_vi
        ta = np.array([(obs.i16(10000 * (vlines[vidx[s_]]["tod"] if vlines else 0)), int(alive[s_]))
                       for s_ in gst], np.int64).reshape(len(gst), 2)
        # dynamic globals only (ep, step, mana, tod, alive); static ground-height rings are derived downstream from dotatables.maps
        grounds = np.concatenate([grounds[:, :2], grounds[:, -1:], ta], 1)
        ts_, iorders = ab.lane_bits
        r_, l_ = item_obs.episode_rows(ep, {"lane": x["id"], "steps": n}, demo.ours, ab.isc, ts_, iorders, ids, ist)
        a["IR"] += r_; a["IL"] += l_
        a["U"].append({c: U[c] for c in UCOLS0 + ("rngb", "hlvl", "bdp")}); a["nU"] += NU; a["G"].append(grounds)
        od = demo.orders(x["start"], sec, orders, True)
        vector_pairs(od)  # for vecs.parquet, before the filters drop, copy or relabel clicks (the 30s are no label anyway)
        fates: dict = {}  # cid -> stepdata.FATE code
        for o in od:  # each click's source fields; a rune pickup becomes an attack on its spot's row
            o["rk"], o["tc"] = o["ty"], _tc(o["t_click"], x["start"], o["dt"])
            if o["ty"] == 4 and rune_alive(ab.runes, o["otgt"], o["t_click"]):
                o["rk"] = RK["attack_rune"]
            k = rune_obs.pickup_slot(ab.runes, o["otgt"]) if o["ty"] == rune_obs.PICKUP else -1
            if k >= 0:
                o["order"], o["target_ent"] = "attack", RUNE_ENT + k
                o["rk"] = RK["pickup_spot"]
                a["pickups"] = a.get("pickups", 0) + 1
            elif o["ty"] == 2 and o["order"] == "move_to":
                o["rk"] = RK["move_to_point"]
        in_od = {o["cid"] for o in od}
        clicks_all = demo.hero_clicks(orders)
        ck_ = click_rows(ep, demo.ours, clicks_all, x["start"], x["start"] + sec, {}, in_od)
        a["CK"] += ck_
        seen_them = set(u_step[(u_kind == 1) & (u_seen != 0)].tolist())  # steps they are seen (not remembered-row steps)
        a_out = a["A"]
        for step in grounds[:, 1].tolist():
            f = fs[step]
            hs = frame_heroes(f)
            rows_at(ab, ep, step, demo.ours, 0, f["t"], hs[demo.ours][5], a_out)
            if step in seen_them and demo.them in hs:
                rows_at(ab, ep, step, demo.them, 1, f["t"], hs[demo.them][5], a_out)
        item_names = {ev[2]: ev[1] for slots in ab.isc.slots.get(demo.ours, {}).values() for ev in slots if ev[1] and ev[2] >= 0}
        # orders.parquet: every raw hero order in 0..UNTIL (world coords only; cleaning & lane rotation run downstream)
        for o in od:
            step = int(round(o["dt"] / obs.STEP))
            wup = int(windup_repeat(ab, demo.ours, o))
            tgt = -2 if o.get("target") == "h" else int(o.get("target_ent", -1))
            has_pos = int("pos" in o)
            wpx, wpy = (obs.i16(o["wpos"][0]), obs.i16(o["wpos"][1])) if "wpos" in o else (0, 0)
            slot, abid, is_it, ctgt, beh_v, iid = -1, 0, 0, -9, 0, 0
            temp, tpx, tpy = 0, float("nan"), float("nan")
            if o["ty"] in CAST_TYPES:
                c_ = cast_cols(o, ab, demo.ours, demo.them, item_names, ids)
                slot, abid, is_it, ctgt = c_[0], c_[1], c_[2], c_[3]
                beh_v, iid = c_[6], c_[7]
                wpx, wpy = c_[8:10]
                _, _, _, temp, tpx, tpy = cast_src(o, clicks_all)
                if not wup and step < n and o["ty"] == 5 and not is_it and beh(c_[10], ab.kvs) & BEH["VECTOR_TARGETING"]:
                    v = o.get("_vec")
                    a["vec_casts"] = a.get("vec_casts", 0) + 1
                    if v is None or "pos" not in o:
                        a["vec_unpaired"] = a.get("vec_unpaired", 0) + 1
                    else:
                        a["VC"].append((ep, step, slot, AB_ID.get(c_[10], 0), *(obs.i16(c) for c in (*o["pos"], *v["pos"])))
                                       + tuple(obs.i16(c) for c in (*o["wpos"], *v["wpos"])))
            a["OD"].append((
                ep, int(o["cid"]), step, float(o["dt"]), float(o["t_click"]),
                int(o["ty"]), str(o["order"]), tgt, int(o.get("otgt", 0)),
                wpx, wpy, has_pos,
                int(o["rk"]), int(o["tc"]), int(o.get("nu", 0)), int(o.get("seq", 0)), wup,
                slot, abid, is_it, ctgt, beh_v, iid, temp, float(tpx), float(tpy),
            ))
        # swings.parquet: lossless attack swings of our hero (downstream uses for amove / implicit attack labels)
        for sw_t, sw_step, sw_tgt, sw_how in hero_swings(ab.lane_ev, demo.ours, ranged_of(ab.classes[demo.ours], ab.kvs), demo, x["start"], n):
            a["SW"].append((ep, sw_t, sw_step, sw_tgt, sw_how))
        # kills.parquet: the episode's lane creep deaths (ent -1, no creep matched to the DEATH, is left out)
        for k_ in ab.kills:
            st_ = align_step(demo, x["start"], k_["t"]) if k_["ent"] >= 0 else None
            if st_ is not None and st_ < n:
                a["K"].append((ep, st_, k_["ent"], int(k_["team"] == demo.us), 1 if k_["kent"] == demo.ours else 2 if k_["kent"] == demo.them else 0,
                               int(k_["kteam"] == k_["team"]), int(k_["inf"] == "dota_unknown")))
        _our_m = u_ent == -1
        if _our_m.any():
            _ox, _oy = U["x"][_our_m], U["y"][_our_m]
            _mid_frac = round(float(((_ox >= -1000) & (_ox <= 4000) & (np.abs(_oy) <= 900)).mean()), 4)
            _max_perp = int(np.abs(_oy).max())
        else:
            _mid_frac, _max_perp = 0.0, 0
        ep_rec = {"ep": ep, "lane": x["id"], "match": x["match"], "steps": n,
                  "mid_frac": _mid_frac, "max_perp": _max_perp,
                  **{k: x[k] for k in ("build", "frame", "pov", "hero", "them", "fold", "split", "true_start_s", "offset_s", "clock_basis") if k in x}}
        a["E"].append(ep_rec)
        a["ATT"] += attacks_mod.game_rows(ep, ep_rec, ab.att_lane, ab.att_pairs)
        if x["match"] not in att_seen:
            att_seen.add(x["match"])
            for k_, v_ in ab.att_stats.items():
                att_stats[k_] += v_
    out_lines: list[str] = []
    total_eps = 0
    total_att = 0
    atts_sch = pa.schema([("ep", pa.int32()), ("s0", pa.int16()), ("s1", pa.int16()), ("att", pa.int32()), ("tgt", pa.int32()), ("how", pa.int8())])
    isch = pa.schema([("ep", pa.int32()), ("kind", pa.int8()), ("a", pa.int16()), ("s0", pa.int16()), ("s1", pa.int16()), ("item", pa.int16()), ("charges", pa.uint16()), ("cd10", pa.int16())])
    lsch = pa.schema([("ep", pa.int32()), ("step", pa.int16()), ("slot", pa.int8()), ("item", pa.int16())])
    ksch = pa.schema([("ep", pa.int32()), ("step", pa.int16()), ("ent", pa.int32())] + [(c, pa.int8()) for c in ("own", "who", "deny", "rclick")])
    isch_ = pa.schema([("ep", pa.int32()), ("step", pa.int16()), ("ent", pa.int16()), ("mod", pa.int16()), ("ix", pa.int32()),
                       ("age", pa.int16()), ("rem", pa.int16()), ("st", pa.int16())])
    track_sides: list[tuple[str, dict, dict]] = []
    for s in sorted(acc.keys()):
        a = acc[s]
        u_tbl = whole_units(a, ucols, us_, rune_row)
        G = np.concatenate(a["G"]) if a["G"] else np.zeros((0, len(gsch_dyn)), np.int64)
        g_tbl = pa.table({f.name: pa.array(G[:, j], f.type) for j, f in enumerate(gsch_dyn)}, schema=gsch_dyn)
        a_tbl = pa.table({c: col for c, col in zip(ABIL_COLS, cols(a["A"], len(ABIL_COLS)))}, schema=asch)
        items_t = pa.table({f.name: col for f, col in zip(isch, cols(a["IR"], len(isch)))}, schema=isch)
        item_labels_t = pa.table({f.name: col for f, col in zip(lsch, cols(a["IL"], len(lsch)))}, schema=lsch)
        kills_t = pa.table({f.name: col for f, col in zip(ksch, cols(a["K"], len(ksch)))}, schema=ksch)
        vecs_t = pa.table({c: col for c, col in zip(vcols, cols(a["VC"], len(vcols)))}, schema=vsch)
        att_t = pa.table({f.name: pa.array(col, f.type) for f, col in zip(atts_sch, cols(a["ATT"], len(atts_sch)))}, schema=atts_sch)
        if att_t.num_rows:
            att_t = att_t.take(np.lexsort((att_t["s0"].to_numpy(), att_t["ep"].to_numpy())))
        clicks_t = pa.table({f.name: col for f, col in zip(ksch_, cols(a["CK"], len(ksch_)))}, schema=ksch_)
        orders_t = pa.table({f.name: col for f, col in zip(osch, cols(a["OD"], len(osch)))}, schema=osch)
        swings_t = pa.table({f.name: col for f, col in zip(swsch, cols(a["SW"], len(swsch)))}, schema=swsch)
        mods_inst_t = pa.table({f.name: col for f, col in zip(isch_, cols(a["MI"], len(isch_)))}, schema=isch_)
        total_eps += len(a["E"])
        total_att += att_t.num_rows
        if fmt == "track":
            from dotaparse import track as track_mod
            mi_np = {c: mods_inst_t.column(c).to_numpy() for c in mods_inst_t.column_names}
            obs_d = {
                "episodes": a["E"],
                "units": {c: u_tbl.column(c).to_numpy() for c in u_tbl.column_names},
                "ground": {c: g_tbl.column(c).to_numpy() for c in g_tbl.column_names},
                "abil": {c: a_tbl.column(c).to_numpy() for c in a_tbl.column_names},
                "mods": track_mod.mods_from_inst(mi_np),
            }
            ev_pqs = {
                "items": items_t, "item_labels": item_labels_t, "kills": kills_t, "vecs": vecs_t,
                "attacks": att_t, "clicks": clicks_t, "orders": orders_t, "swings": swings_t,
                "mods_inst": mods_inst_t,
            }
            rel_d = f"{rel_prefix}/{s}" if rel_prefix else s
            track_sides.append((rel_d, obs_d, ev_pqs))
        else:
            o = out / s
            o.mkdir(parents=True, exist_ok=True)
            pq.write_table(u_tbl, o / "units.parquet", compression="zstd")
            pq.write_table(g_tbl, o / "ground.parquet", compression="zstd")
            pq.write_table(a_tbl, o / "abil.parquet", compression="zstd")
            pq.write_table(items_t, o / "items.parquet", compression="zstd")
            pq.write_table(item_labels_t, o / "item_labels.parquet", compression="zstd")
            pq.write_table(kills_t, o / "kills.parquet", compression="zstd")
            pq.write_table(vecs_t, o / "vecs.parquet", compression="zstd")
            pq.write_table(att_t, o / "attacks.parquet", compression="zstd")
            pq.write_table(clicks_t, o / "clicks.parquet", compression="zstd")
            pq.write_table(orders_t, o / "orders.parquet", compression="zstd")
            pq.write_table(swings_t, o / "swings.parquet", compression="zstd")
            pq.write_table(mods_inst_t, o / "mods_inst.parquet", compression="zstd")
            (o / "episodes.json").write_text(json.dumps(a["E"]))
            (o / "flags").write_text(f"dotaparse.build: lossless whole games true 0-{UNTIL:.0f} s from the horn, both mid sides, orders + swings + mods_inst + attacks\n")
            (o / "skipped_games.json").write_text(json.dumps(skipped) + "\n")
            vocab.write(o)
        line = (f"{s}: {len(a['E'])} episodes ({a['skipped']} empty episodes skipped), {sum(e['steps'] for e in a['E'])} steps, "
                f"{a['nU'] + sum(len(f) for f in a['FOG']) + sum(r[2].size // 3 for r in a['RUNE'])} unit rows, {len(a['OD'])} raw orders, "
                f"{len(a['SW'])} swings, {len(a['A'])} ability rows, {len(a['MI'])} modifier instances, {len(a['IR'])} item spans, "
                f"{len(a['IL'])} item uses; games skipped {skipped}; vector casts {a.get('vec_casts', 0)} "
                f"({a.get('vec_unpaired', 0)} without a vector order: no vecs row); {a.get('fog_rows', 0)} fog rows, "
                f"{a.get('pickups', 0)} rune pickup clicks as attacks")
        out_lines.append(line)
        if not quiet:
            print(line)
    if fmt == "track":
        from dotaparse import track as track_mod
        track_mod.write_store(out, track_sides)
    return {"out": out_lines, "G": total_eps, "attacks_rows": total_att, "attacks_stats": dict(att_stats)}


def main(argv: list[str] | None = None) -> None:
    """The command line (see the module docstring)."""
    ap = argparse.ArgumentParser(prog="dotaparse.build", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build"); b.add_argument("out", type=Path); b.add_argument("dirs", type=Path, nargs="+")
    b.add_argument("--heroes", default="")
    b.add_argument("--exclude", type=Path, help="a file of game ids to skip, one a line (datacheck's failures)")
    a = ap.parse_args(argv)
    ex = {int(v) for v in a.exclude.read_text().split()} if a.exclude else set()
    build(a.out, a.dirs, set(a.heroes.split(",")) if a.heroes else None, ex)


if __name__ == "__main__":
    main()
