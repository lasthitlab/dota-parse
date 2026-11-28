"""Data checks on parsed replays, run before any table is built.

A game is its three parser outputs: ID.jsonl (Lane), ID.items.jsonl (Items) and ID.abil.jsonl (Abilities). Exact
checks fail a game ("fail": [names]); measurements go in "m" for a corpus summary, where thresholds are applied to
rates rather than to single games.

    python -m dotaparse.datacheck pack MANIFEST DIR [ABIL_DIR] [--until 360]   one pack's games: a JSON line each, then
                                                                                a {"pack": ...} line with the membership checks

Game checks (fail):
  json        every line of the three files parses (NaN and Infinity are refused); a missing file fails here
  heroes      10 hero lines in each file, distinct entities, the same class and team in all three
  clock       Lane frames strictly increasing, the first at or before 0, the last at or past UNTIL - 1, no gap over 1 s in 0..UNTIL
  span        Items' gold lines (once a second) reach UNTIL - 1; Abilities starts at or before 0 and stays within UNTIL + 0.1
  pair        mid.mid_pair on the Lane file equals the manifest's pair
  names       every ability line of the mid heroes names its ability (not "?")
  learnt      each mid hero has an ability above level 0 by 60 s
Measurements (m): a mid hero's orders in 0..UNTIL and its longest gap between orders (AFK: over 30 s); frame gaps over
0.2 s; casts in the combat log with a cast point >= 0.1 s, and how many of them had a phase edge (ph 1) of that ability
within cast point + 0.35 s before the log line; completed phases' duration less the KV cast point (median); cancelled
phases (1 -> 0 with no cooldown and no log line within 0.3 s); cast-name joins (a logged ability of the hero missing from
its Abilities file); talents and hidden slots seen; the per-ability cast counts.

Pack checks (the {"pack": ...} line): duplicate ids, and games of the manifest missing from a file kind or files of a
kind not in the manifest.
"""
from __future__ import annotations

import argparse
import bisect
import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

from dotaparse import mid as mid_mod
from dotaparse import vocab
from dotaparse.lane import _hero_name

CAST = vocab.CAST


def _const(x):
    """json.loads' parse_constant: refuse NaN and Infinity."""
    raise ValueError(f"non-finite {x}")


try:  # orjson refuses NaN and Infinity itself, and is much faster than json with parse_constant
    from orjson import loads as _oloads
except ImportError:  # pragma: no cover
    _oloads = None


def lines(path: Path) -> list[dict]:
    """Parse a JSON-lines file, skipping blank lines.

    Raises:
        ValueError: on a malformed line or a non-finite number (orjson.JSONDecodeError is a ValueError).
    """
    if _oloads is not None:
        return [_oloads(l) for l in path.read_bytes().splitlines() if l.strip()]
    return [json.loads(l, parse_constant=_const) for l in path.read_bytes().splitlines() if l.strip()]


def game(d: Path, gid: int, pair: dict, abil_dir: Path | None, until: float) -> dict:
    """Run the game checks and measurements on one game.

    Args:
        d: the directory holding ID.jsonl and ID.items.jsonl (and ID.abil.jsonl unless abil_dir is given).
        gid: the game's id.
        pair: the manifest's mid pair, {team: hero class without the CDOTA_Unit_Hero_ prefix} (keys may be strings).
        abil_dir: the directory of the Abilities files, or None for `d`.
        until: the end of the checked span, in seconds of game time.

    Returns:
        {"id": gid, "fail": [failed check names], "m": {measurement: value}}; when a file is missing or does not
        parse, {"id", "fail": ["json"], "why", "m": {}}.
    """
    fail, m = [], {}
    paths = {"lane": d / f"{gid}.jsonl", "items": d / f"{gid}.items.jsonl", "abil": (abil_dir or d) / f"{gid}.abil.jsonl"}
    try:
        L = {k: lines(p) for k, p in paths.items()}
    except Exception as e:  # noqa: BLE001  a missing or bad file
        return {"id": gid, "fail": ["json"], "why": repr(e)[:200], "m": {}}
    hero = {}
    for k, rows in L.items():
        hs = {r["ent"]: (r["class"], r["team"]) for r in rows if r["k"] == "hero"}
        n = sum(r["k"] == "hero" for r in rows)
        hero[k] = hs
        if n != 10 or len(hs) != 10:
            fail.append("heroes"); m[f"heroes_{k}"] = n
    if len({tuple(sorted(h.items())) for h in hero.values()}) != 1 and "heroes" not in fail:
        fail.append("heroes")
    H = hero["lane"]
    ft = [r["t"] for r in L["lane"] if r["k"] == "f"]
    gaps = [b - a for a, b in zip(ft, ft[1:]) if 0 <= a <= until]
    if not ft or any(g <= 0 for g in (b - a for a, b in zip(ft, ft[1:]))) or ft[0] > 0 or ft[-1] < until - 1 or max(gaps, default=9) > 1.0:
        fail.append("clock")
    m["frame_gaps"] = sum(g > 0.2 for g in gaps); m["max_gap"] = round(max(gaps, default=-1), 3)
    gold = [r["t"] for r in L["items"] if r["k"] == "g"]
    ab_t = [r["t"] for r in L["abil"] if r["k"] in ("ab", "gone")]
    if not gold or gold[-1] < until - 1 or not ab_t or ab_t[0] > 0 or ab_t[-1] > until + 0.1:
        fail.append("span")
    try:
        # mid_pair's selection from the rows already parsed (re-reading the Lane file was a large share of the time)
        mp = mid_mod.pair_of({r["ent"]: r for r in L["lane"] if r["k"] == "hero"},
                             [r for r in L["lane"] if r["k"] == "f" and r["t"] >= 0])["pair"]
    except Exception:  # noqa: BLE001
        mp = "error"
    want = {int(k): v for k, v in pair.items()} if pair else None
    if (None if mp is None or mp == "error" else {int(k): v for k, v in mp.items()}) != want:
        fail.append("pair")
    mids = {e: c for e, (c, t) in H.items() if want and c.removeprefix("CDOTA_Unit_Hero_") == want.get(t)}
    m["mids"] = [c.removeprefix("CDOTA_Unit_Hero_") for c in mids.values()]
    # orders, AFK
    orders = defaultdict(list)
    for r in L["lane"]:
        if r["k"] == "o" and 0 <= r["t"] <= until:
            for u in r["units"]:
                if u in mids:
                    orders[u].append(r["t"])
    m["orders"] = {mids[e].removeprefix("CDOTA_Unit_Hero_"): len(orders[e]) for e in mids}
    m["order_gap"] = {mids[e].removeprefix("CDOTA_Unit_Hero_"): round(max((b - a for a, b in zip([0.0] + orders[e], orders[e] + [until])), default=until), 1) for e in mids}
    # abilities of the mid heroes
    ab = defaultdict(list)  # (ent, name) -> lines
    names_ok, learnt, talents, hidden = True, {e: False for e in mids}, Counter(), Counter()
    for r in L["abil"]:
        if r["k"] != "ab" or r["e"] not in mids:
            continue
        if r["n"] in ("?", "", None):
            names_ok = False
            continue
        ab[(r["e"], r["n"])].append(r)
        if r["l"] > 0 and r["t"] <= 60:
            learnt[r["e"]] = True
        if r["n"].startswith("special_bonus"):
            talents[r["n"]] += 1
        elif r["hd"]:
            hidden[r["n"]] += 1
    if not names_ok:
        fail.append("names")
    if mids and not all(learnt.values()):
        fail.append("learnt")
    m["talent_slots"] = len(talents); m["hidden"] = sorted(hidden)
    # casts against phase edges
    logged, with_edge, missing_name, dur_err, cancels = Counter(), Counter(), Counter(), [], 0
    casts = defaultdict(list)  # (ent, name) -> log times
    name_of = {_hero_name({"class": c}): e for e, c in mids.items()}
    for r in L["lane"]:
        if r["k"] == "d" and r["type"] == "ABILITY" and r["att"] in name_of and not r["inf"].startswith("item_") and 0 <= r["t"] <= until:
            casts[(name_of[r["att"]], r["inf"])].append(r["t"])
    for (e, n), ts in casts.items():
        cp = CAST.get(n, {}).get("cp", 0.0)
        if (e, n) not in ab:
            missing_name[n] += len(ts)
            continue
        on = [r["t"] for r in ab[(e, n)] if r["ph"] == 1]
        for t in ts:
            if cp >= 0.1:
                logged[n] += 1
                i = bisect.bisect_right(on, t + 0.05)
                if i and t - on[i - 1] <= cp + 0.35:
                    with_edge[n] += 1
                    dur_err.append(t - on[i - 1] - cp)
    for (e, n), rows in ab.items():
        ts = casts.get((e, n), [])
        for a, b in zip(rows, rows[1:]):
            if a["ph"] == 1 and b["ph"] == 0 and b["cd"] <= a["cd"] + 0.05:
                j = bisect.bisect_left(ts, b["t"] - 0.3)
                if not (j < len(ts) and ts[j] <= b["t"] + 0.3):
                    cancels += 1
    m["casts_cp"] = sum(logged.values()); m["casts_edge"] = sum(with_edge.values())
    m["casts_by"] = {n: [logged[n], with_edge[n]] for n in logged}
    m["cast_counts"] = {n: len(ts) for (e, n), ts in casts.items()}
    m["dur_err_med"] = round(statistics.median(dur_err), 3) if dur_err else None
    m["cancels"] = cancels; m["missing_name"] = dict(missing_name)
    return {"id": gid, "fail": fail, "m": m}


def pack(manifest: Path, d: Path, abil_dir: Path | None, until: float) -> None:
    """Check one pack: print a JSON line per game (game()'s result plus its manifest fields), then the pack's line.

    Args:
        manifest: the pack's manifest JSON ({"games": [{"id", "pair", ...}], "parsed": [...], "pack": name}).
        d: the directory of the Lane and Items files.
        abil_dir: the directory of the Abilities files, or None for `d`.
        until: the end of the checked span, in seconds.
    """
    man = json.loads(manifest.read_text())
    ids = [g["id"] for g in man["games"]]
    have = {p.name.split(".")[0] for p in d.iterdir() if p.name.endswith(".jsonl")}
    lane = {int(x) for x in have if (d / f"{x}.jsonl").exists()}
    items = {int(x) for x in have if (d / f"{x}.items.jsonl").exists()}
    ad = abil_dir or d
    abil = {int(p.name.split(".")[0]) for p in ad.iterdir() if p.name.endswith(".abil.jsonl")}
    parsed = {p["id"]: p for p in man.get("parsed", [])}
    want = set(ids)
    out = {"pack": man.get("pack", manifest.stem), "games": len(ids), "dup_ids": len(ids) - len(want),
           "lane_extra": len(lane - want), "lane_missing": len(want - lane), "items_missing": len(want - items), "items_extra": len(items - want),
           "abil_missing": len(want - abil), "abil_extra": len(abil - want),
           "parsed": [[p["id"], p["pair"]] for p in parsed.values()]}  # the manifest's parse ledger, passed through (a game may have been parsed while its pack was still open)
    for g in man["games"]:
        r = game(d, g["id"], g["pair"], abil_dir, until)
        r["pair"] = g["pair"]; r["pack"] = out["pack"]; r["start_time"] = g.get("start_time"); r["rank"] = g.get("rank")
        print(json.dumps(r), flush=True)
    out["fail"] = [k for k in ("dup_ids", "lane_extra", "lane_missing", "items_missing", "items_extra", "abil_missing", "abil_extra") if out[k]]
    print(json.dumps(out), flush=True)


def main(argv: list[str] | None = None) -> None:
    """The command line (see the module docstring)."""
    ap = argparse.ArgumentParser(prog="dotaparse.datacheck", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pack"); p.add_argument("manifest", type=Path); p.add_argument("dir", type=Path); p.add_argument("abil", type=Path, nargs="?")
    p.add_argument("--until", type=float, default=360.0)
    a = ap.parse_args(argv)
    pack(a.manifest, a.dir, a.abil, a.until)


if __name__ == "__main__":
    main()
