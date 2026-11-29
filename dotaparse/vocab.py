"""The id vocabularies and the game tables the builder reads, all from dotabc.

dotabc (the BC package) owns the data contract: the frozen name lists whose indices are the stored ids, their hash, and
the per-build tables generated from pinned GameTracking-Dota2 commits. The builder reads them from there so that the ids
it writes and the ids the loader expects have one source.

Built tables store integer ids of three vocabularies: abilities (ABILITIES: id = index + 1, 0 unknown), items
(load_ids(): sorted names from 1) and modifiers (modifiers(): names from 1 and the own-only subset). Every built
directory carries the vocabularies' hash in vocab.json; the conversion refuses a directory with another hash (or none)
and records the hash in its meta.json, which dotabc's loader checks again.
"""
from __future__ import annotations

import json
from pathlib import Path

from dotabc import vocab as _dv
from dotabc.consts import BUILDS, VOCAB

FILE = "vocab.json"
ABILITIES: list[str] = json.loads((VOCAB / "abilities.json").read_text())["names"]
_MODS: list = []
_ATTACK: dict = {}
_TABLES: dict = {}

# the static KV set of a game build: the builds whose static values (ability, hero and unit KV) differ. Builds 6980-6993
# use set A, 6995-6997 set B (dotabc.inputs' KV sets). KV_BUILD names the dotabc tables of each set
# (dotabc/tables/builds/<build>, from the GameTracking-Dota2 commit dotabc/tables/SOURCES.md pins for that build)
KVS = (("A", 6980, 6993), ("B", 6995, 6997))
KV_BUILD = {"A": "6987", "B": "6997"}
CREEP_ROW = {"m": "melee", "r": "ranged", "s": "siege"}  # obs.KIND_LETTER's creep letters -> dotabc's units-table rows


def table(kvs: str, name: str) -> dict:
    """A KV set's dotabc table file (builds/<KV_BUILD>/<name>), read once.

    Args:
        kvs: a KV set name (KVS).
        name: the file: units.json, cast_points.json, game.json, ...
    """
    if (kvs, name) not in _TABLES:
        _TABLES[kvs, name] = json.loads((BUILDS / KV_BUILD[kvs] / name).read_text())
    return _TABLES[kvs, name]


def cast_points(kvs: str) -> dict:
    """The KV set's behaviour flags and cast points by ability name ({name: {cp, behavior}})."""
    return table(kvs, "cast_points.json")["abilities"]


def game(kvs: str) -> dict:
    """The KV set's game values (dotabc's game.json: towers, tower_t2_min_dmg, melee, range_bonus, backdoor)."""
    return table(kvs, "game.json")


def kv_set(build: int) -> str:
    """The KV set name of a game build.

    Raises:
        ValueError: the build is in no set of KVS.
    """
    for k, lo, hi in KVS:
        if lo <= int(build) <= hi:
            return k
    raise ValueError(f"build {build}: in no KV set {KVS}")


def unit_attack(kvs: str) -> dict:
    """The attack values a replay does not network, from the KV set's dotabc tables (units.json).

    Args:
        kvs: a KV set name (KVS).

    Returns:
        {"hero": {KV hero key: {"point", "proj"}}, "creep": {"m" | "r" | "s": {"point", "proj"}}}: the attack point (s,
        the KV value) and the projectile speed (0 for a melee unit, whose KV projectile speed is unused).
    """
    if kvs not in _ATTACK:
        t = table(kvs, "units.json")["tables"]

        def rows(tab, names):
            c = tab["columns"]; i_r, i_pt, i_pr = c.index("ranged"), c.index("attack_point"), c.index("projectile_speed")
            return {k: {"point": tab["rows"][n][i_pt], "proj": tab["rows"][n][i_pr] if tab["rows"][n][i_r] else 0.0} for k, n in names}

        _ATTACK[kvs] = {"hero": rows(t["heroes"], [(h, h) for h in t["heroes"]["rows"]]),
                        "creep": rows(t["units"], list(CREEP_ROW.items()))}
    return _ATTACK[kvs]


def load_ids() -> dict[str, int]:
    """Item name -> id (from 1, by sorted name; 0 is an unknown item)."""
    return _dv.item_ids()


def modifiers() -> tuple[list[str], list[str]]:
    """(modifier names in id order, from id 1; the names only our own hero's modifiers carry)."""
    if not _MODS:
        v = json.loads((VOCAB / "modifiers.json").read_text())
        _MODS.extend([v["names"], v.get("own", [])])
    return _MODS[0], _MODS[1]


def hero_rows(kvs: str) -> dict[str, list]:
    """The KV set's hero KV key (npc_dota_hero_ less) -> its heroes-table row; column 0 is the ranged attack flag."""
    t = table(kvs, "units.json")["tables"]["heroes"]
    assert t["columns"][0] == "ranged", t["columns"]
    return t["rows"]


def vocab_hash() -> str:
    """md5 of the name lists (dotabc.vocab.vocab_hash)."""
    return _dv.vocab_hash()


def write(out) -> None:
    """out/vocab.json: the hash and the list sizes."""
    c = _dv.content()
    (Path(out) / FILE).write_text(json.dumps({"hash": vocab_hash(), "ab": len(c["ab"]), "items": len(c["items"]), "mods": len(c["mods"]),
                                              "files": ["dotabc/tables/vocab/abilities.json", "dotabc/tables/vocab/items.json",
                                                        "dotabc/tables/vocab/modifiers.json"]}) + "\n")


def read(d) -> str | None:
    """A built directory's recorded hash, None when it has no vocab.json."""
    p = Path(d) / FILE
    return json.loads(p.read_text())["hash"] if p.exists() else None


def check(got: str | None, what: str) -> str:
    """Raise a ValueError unless got (a directory's or a conversion's hash; None: none recorded) is this code's."""
    if got != vocab_hash():
        why = ("none recorded: built before the vocabularies carried a hash" if got is None
               else f"vocab {got}, this code's {vocab_hash()}: built with other ability / item / modifier vocabularies")
        raise ValueError(f"{what}: {why}. Ids would point at the wrong names: rebuild and reconvert with this code, "
                         f"or run the code it was made with")
    return got


def check_dir(d, what: str = "data directory") -> str:
    """check() of a built directory's vocab.json."""
    return check(read(d), f"{what} {d}")
