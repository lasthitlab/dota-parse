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
from dotabc.consts import BUILDS, STATIC_BUILD, VOCAB

FILE = "vocab.json"
ABILITIES: list[str] = json.loads((VOCAB / "abilities.json").read_text())["names"]
# behaviour flags and cast points by ability name, of the build the inputs describe (dotabc's STATIC_BUILD)
CAST: dict = json.loads((BUILDS / STATIC_BUILD / "cast_points.json").read_text())["abilities"]
_UNITS: dict = {}
_MODS: list = []


def load_ids() -> dict[str, int]:
    """Item name -> id (from 1, by sorted name; 0 is an unknown item)."""
    return _dv.item_ids()


def modifiers() -> tuple[list[str], list[str]]:
    """(modifier names in id order, from id 1; the names only our own hero's modifiers carry)."""
    if not _MODS:
        v = json.loads((VOCAB / "modifiers.json").read_text())
        _MODS.extend([v["names"], v.get("own", [])])
    return _MODS[0], _MODS[1]


def hero_rows() -> dict[str, list]:
    """Hero KV key (npc_dota_hero_ less) -> its heroes-table row; column 0 is the ranged attack flag."""
    if not _UNITS:
        t = json.loads((BUILDS / STATIC_BUILD / "units.json").read_text())["tables"]["heroes"]
        assert t["columns"][0] == "ranged", t["columns"]
        _UNITS.update(t["rows"])
    return _UNITS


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
