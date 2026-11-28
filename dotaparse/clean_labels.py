"""Click-label cleaning: rewrites a hero's clicks before stepdata.step_rows turns them into step labels.

dotaparse.build reads a hero's clicks from the replay (obs.Demo.orders, after the rune pickups, wind-up repeats and
attack repeats are handled) and hands them to clean() with the hero's swings (HeroEvents) and an episode context (Ctx).
clean() returns the rewritten click list, each click carrying an `lm` flag (1: the label is masked), plus a Counter of
what each rule did. The rules are chosen by the env var DOTAPARSE_CLEAN, a comma-separated list ("all", the default,
selects every rule), and run in this order:

  stophold  stop becomes hold. The two behave the same tick for tick in game and the bot executes both as stop.
  rep       A repeated click collapses to the first click of its run when no other order of the hero lies between them:
            an attack on the same target, a move or attack_move to exactly the same point, or a run of stop / hold
            (after stophold any mix of the two).
  amove     An attack_move click becomes a move label at its step, aimed at the place, at the time of the click, of the
            unit X the hero then attacked, plus an attack(X) label at the start of the hero's first swing after the
            click (its 'a' attack-activity line), provided no other order lies between. With no such swing, or X
            unresolved, only the move is kept, to the click's own point.
  implicit  A self-acquired swing becomes an attack(X) label at the swing's start step. A swing counts as self-acquired
            when the hero's last order was a move, stop or hold, the swing starts at least IMPLICIT_GAP s after it and
            no order lies between. Only the first such swing is labelled, then each later one whose X differs from the
            last inserted (a new acquisition); continued swings on one target are not decisions.
  mask      Sets the label mask (the steps' `lm` column: the trainer takes no type, cell or target loss on it) on
            move_to clicks, which are not fitted, and on inserted attacks whose X is unresolved or not among the step's
            unit rows. Without mask such attacks are not inserted at all. Masked clicks stay in the history inputs.

A swing's target X (HeroEvents.swing_target) is read from the first release after the swing starts and before the hero's
next swing (at most SWING_MAX s later). For a ranged hero that is its 'p' projectile line (atk, src the hero); for a
melee hero the 'ov' OUTGOING_DAMAGE (18) combat-log line from the hero's controlling player (the o lines' pl). Same-tick
duplicates on one victim count once (DK's Wyrm's Wrath hits twice). A ranged hero's swing with no projectile was
cancelled and stays unresolved. A parse without 'ov' lines leaves melee swings unresolved (counted as melee_no_ov).

"Another order" (INTERRUPT) is any order of the hero that acts on the unit: moves, attacks, casts (toggles and autocast
excluded), hold, stop, item drop / give / pick up, rune pickup, move to direction, patrol and move relative. Learning,
shopping, inventory moves, glyph, pings and the CONTINUE order (33) are not. amove and implicit work on the clicks left
after rep, since a dropped repeat is a no-op in game.
"""
from __future__ import annotations

import bisect
import os
from collections import Counter
from typing import Callable

RULES = ("stophold", "rep", "amove", "implicit", "mask")
INTERRUPT = frozenset({1, 2, 3, 4, 5, 6, 7, 8, 10, 12, 13, 14, 15, 21, 28, 29, 39})
ATTACK_ACTS = (1503, 1504, 1505)
OUTGOING_DAMAGE = 18
IMPLICIT_GAP = 0.15  # s: a swing this soon after a move / stop / hold is not taken as self-acquired
SWING_MAX = 1.0      # s: the longest time from a swing's start to its release
STEP = 0.1


def active(env: str | None = None) -> frozenset[str]:
    """The active cleaning rules.

    Args:
        env: a comma-separated rule list; None reads DOTAPARSE_CLEAN (default "all", every rule).

    Returns:
        The selected names from RULES.

    Raises:
        ValueError: a name that is neither a rule nor "all".
    """
    v = os.environ.get("DOTAPARSE_CLEAN", "all") if env is None else env
    s = {x.strip() for x in v.split(",") if x.strip()}
    if "all" in s:
        s = (s - {"all"}) | set(RULES)
    bad = s - set(RULES)
    if bad:
        raise ValueError(f"DOTAPARSE_CLEAN: unknown rules {sorted(bad)} (known: {', '.join(RULES)}, all)")
    return frozenset(s)


class HeroEvents:
    """One hero's swings and releases in a game.

    Args:
        starts: swing start times (s), from the hero's 'a' attack-activity lines.
        shots: (t, victim entity) of the hero's attack projectiles ('p' lines with atk).
        hits: (t, victim entity) of OUTGOING_DAMAGE combat-log lines from the hero's controller; same-tick duplicates on
            one victim are dropped.
        ranged: the hero's attack capability from the game tables; None when unknown (then a projectile wins, else the
            damage line).
        has_ov: whether the parse has 'ov' lines at all.
    """

    def __init__(self, starts, shots, hits, ranged: bool | None, has_ov: bool):
        self.starts = sorted(starts)
        self.shots = sorted(shots); self.shot_t = [s[0] for s in self.shots]
        hs, seen = [], set()
        for t, v in sorted(hits):
            k = (round(t * 30), v)
            if k not in seen:
                seen.add(k); hs.append((t, v))
        self.hits = hs; self.hit_t = [h[0] for h in hs]
        self.ranged, self.has_ov = ranged, has_ov

    @classmethod
    def of(cls, ev: dict, hero: int, ranged: bool | None = None) -> "HeroEvents":
        """Build from a lane file's events.

        The hero's controller is taken as the most common player (pl) of the order lines that command the hero.

        Args:
            ev: lane.load's "ev" dict (event kind -> lines).
            hero: the hero's entity index.
            ranged: as in the constructor.

        Returns:
            The hero's HeroEvents.
        """
        pls = Counter(o["pl"] for o in ev.get("o", ()) if hero in o["units"] and "pl" in o)
        ctrl = pls.most_common(1)[0][0] if pls else None
        ov = ev.get("ov", ())
        return cls([a["t"] for a in ev.get("a", ()) if a["e"] == hero and a["act"] in ATTACK_ACTS],
                   [(p["t"], p["tgt"]) for p in ev.get("p", ()) if p["src"] == hero and p["atk"]],
                   [(o["t"], o["tgt"]) for o in ov if o["ty"] == OUTGOING_DAMAGE and ctrl is not None and o["src"] == ctrl],
                   ranged, bool(ov))

    def swing_target(self, i: int) -> tuple[int | None, str]:
        """The victim of swing i.

        Args:
            i: index into starts.

        Returns:
            (X, "ranged" | "melee") when resolved, else (None, reason) with reason one of "ranged_no_shot",
            "melee_no_ov", "melee_no_hit".
        """
        s = self.starts[i]
        end = min(self.starts[i + 1] if i + 1 < len(self.starts) else float("inf"), s + SWING_MAX)
        j = bisect.bisect_right(self.shot_t, s)
        if j < len(self.shots) and self.shots[j][0] <= end:
            return self.shots[j][1], "ranged"
        if self.ranged:
            return None, "ranged_no_shot"
        if not self.has_ov:
            return None, "melee_no_ov"
        j = bisect.bisect_left(self.hit_t, s)
        if j < len(self.hits) and self.hits[j][0] <= end:
            return self.hits[j][1], "melee"
        return None, "melee_no_hit"


class Ctx:
    """What clean() needs to know about the episode.

    Args:
        step_of: t -> the label step of an event at parse time t (the same alignment rule as obs.Demo.orders), None
            before the window.
        place: (ent, step) -> (lane position, world position) of the unit at that step's frame, None when unknown.
        present: (ent, step) -> whether the unit has a row at that step.
        them: the enemy hero's entity index (an attack on it is labelled with target "h").
        n: the episode's step count; a swing at a later step gets no label.
    """

    def __init__(self, step_of: Callable, place: Callable, present: Callable, them: int, n: int = 1 << 30):
        self.step_of, self.place, self.present, self.them, self.n = step_of, place, present, them, n


def _key(o: dict, rules) -> tuple | None:
    """The key two clicks must share to be repeats of each other; None for a click that is never a repeat."""
    ty = o["ty"]
    if o["order"] == "attack":
        return ("attack", o.get("target"), o.get("target_ent"))
    if ty in (1, 3):
        p = o.get("wpos", o.get("pos"))
        return (ty, tuple(p)) if p else None
    if ty in (10, 21):
        return ("hold",) if "stophold" in rules else (ty,)
    return None


def _target(X: int, them: int) -> dict:
    return {"target": "h"} if X == them else {"target_ent": X}


def clean(od: list[dict], ev: HeroEvents, ctx: Ctx, rules) -> tuple[list[dict], Counter]:
    """Apply the cleaning rules to one hero's clicks in an episode.

    Args:
        od: obs.Demo.orders' click dicts, after the rune pickups and wind-up repeats are handled. Not modified; kept
            clicks are copied.
        ev: the hero's swings.
        ctx: the episode context.
        rules: the active rule names (see active()).

    Returns:
        (clicks, counts): the cleaned clicks sorted by (dt, t_click), so the later of two in a step is its label, each
        with lm (1 masked); inserted attacks carry "ins" (the rule that made them). counts holds per-rule event counts.
        With no rules the input comes back sorted by t_click, without lm.
    """
    rules = frozenset(rules); st: Counter = Counter()
    od = sorted(od, key=lambda o: o["t_click"])
    if not rules:
        return od, st
    out = []
    for o in od:
        o = dict(o); o["lm"] = 0
        if "stophold" in rules and o["order"] == "stop":
            o["order"] = "hold"; st["stophold"] += 1
        out.append(o)
    if "rep" in rules:  # prev is the last kept acting order; a click repeating it is dropped, so the run keeps its first
        kept, prev = [], None
        for o in out:
            if o["ty"] not in INTERRUPT and o["order"] != "attack":
                kept.append(o); continue
            k = _key(o, rules)
            if prev is not None and k is not None and k == _key(prev, rules):
                st[f"rep_{k[0] if isinstance(k[0], str) else {1: 'move', 3: 'attack_move', 10: 'hold', 21: 'stop'}[k[0]]}"] += 1
                continue
            kept.append(o); prev = o
        out = kept
    acts = [o for o in out if o["ty"] in INTERRUPT or o["order"] == "attack"]  # the acting orders, in time order
    act_t = [o["t_click"] for o in acts]
    S = ev.starts
    ins = []

    def inserted(s_i: int, how: str) -> dict | None:
        step = ctx.step_of(S[s_i])
        if step is None or step >= ctx.n:  # a swing outside the episode's steps: no label, and not counted as resolved or not
            st[f"{how}_outside_window"] += 1; return None
        X, why = ev.swing_target(s_i)
        st[f"x_{why}"] += 1
        lm = 0
        if X is None:
            lm = 1; st[f"{how}_unresolved"] += 1
        elif not ctx.present(X if X != ctx.them else -2, step):
            lm = 1; st[f"{how}_not_in_tokens"] += 1
        if lm and "mask" not in rules:
            st[f"{how}_dropped_unmaskable"] += 1; return None
        a = {"dt": round(step * STEP, 3), "order": "attack", "t_click": S[s_i], "ty": 4, "ab": -1, "otgt": X if X is not None else 0,
             "ins": how, "lm": lm, **(_target(X, ctx.them) if X is not None else {"target_ent": -1})}
        st[f"{how}_attack"] += 1; st[f"{how}_attack_masked"] += lm
        return a

    if "amove" in rules:
        for k, o in enumerate(acts):
            if o["ty"] != 3:
                continue
            st["amove_clicks"] += 1
            t_next = act_t[k + 1] if k + 1 < len(acts) else float("inf")
            i = bisect.bisect_left(S, o["t_click"])  # includes a swing in the click's own tick: a target in range is acquired at once
            o["order"] = "move"; o["amove"] = True
            if i >= len(S) or S[i] >= t_next:
                st["amove_no_swing"] += 1; continue
            X, _ = ev.swing_target(i)
            if X is None:  # keep only the move, to the click's own point
                st["amove_x_unresolved"] += 1; continue
            p = ctx.place(X, int(round(o["dt"] / STEP)))
            if p is None:
                st["amove_no_place"] += 1
            else:
                o["pos"], o["wpos"] = list(p[0]), list(p[1])
            a = inserted(i, "amove")
            if a is not None:
                ins.append(a)
    if "implicit" in rules:
        last_x, last_o, first = None, None, True
        for i, s in enumerate(S):
            k = bisect.bisect_right(act_t, s) - 1  # the last acting order at or before the swing (an attack click and its swing can share a tick)
            if k < 0:
                continue
            o = acts[k]
            if o is not last_o:
                last_o, last_x, first = o, None, True
            if o["ty"] not in (1, 10, 21) or o.get("amove") or s - o["t_click"] < IMPLICIT_GAP:
                continue
            X, _ = ev.swing_target(i)
            if not first and (X is None or X == last_x):
                continue  # the same acquisition swinging on
            first = False
            a = inserted(i, "implicit")
            if a is not None:
                ins.append(a); last_x = X
    if "mask" in rules:
        for o in out:
            if o["ty"] == 2 and o["order"] == "move_to":
                o["lm"] = 1; st["mask_move_to"] += 1
    out = sorted(out + ins, key=lambda o: (o["dt"], o["t_click"]))
    return out, st
