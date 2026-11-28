"""mods.parquet's modifiers (hero_mods.Side.mods) are the alive instances of mods_inst.parquet (hero_mods.Instances)."""
import json

import pytest

from dotaparse import hero_mods

Q, W, E = "modifier_invoker_quas_instance", "modifier_invoker_wex_instance", "modifier_invoker_exort_instance"
AURA, TIMED = "modifier_tower_aura_bonus", "modifier_flask_healing"


def m(t, ix, n, a=1, d=-1.0, ct=None, ca=1, st=0, e=5):
    return json.dumps({"k": "m", "t": t, "e": e, "a": a, "n": n, "ix": ix, "d": d, "ct": t + 100 if ct is None else ct,
                       "st": st, "ca": ca}, separators=(",", ":"))


@pytest.fixture
def side(tmp_path):
    lines = [m(0.0, 1, Q), m(1.0, 2, E), m(2.0, 3, E), m(3.0, 4, W),       # four orbs, no removal: the Quas goes at 3.0
             m(3.0, 9, AURA, d=0.5, ca=7), m(4.0, 10, AURA, d=0.5, ca=7),  # re-added by its caster: ix 9 ends at 4.0
             m(4.5, 11, AURA, d=0.5, ca=8),                                 # another caster's: both stay
             m(0.0, 20, TIMED, d=2.0), m(1.0, 20, TIMED, d=2.0, ct=100.0, st=3),  # one instance updated (same ct)
             m(0.5, 30, "modifier_fountain_aura_buff"),
             m(1.5, 30, "modifier_dark_carnival_balloon_thinker", a=0)]  # a removal under a placeholder name, by (e, ix)
    p = tmp_path / "g.items.jsonl"; p.write_text("\n".join(lines) + "\n")
    return hero_mods.Side(p)


def names(side, t):
    return [n for n, _, _ in side.mods(5, t)]


def test_offset_from_adds(side):
    assert side.offset == 100.0 and side.inst.offset == side.offset


def test_mods_are_the_alive_instances(side):
    for t in [0.0, 0.5, 1.0, 1.6, 2.5, 3.0, 3.5, 4.0, 4.6, 5.0]:
        assert set(names(side, t)) == {n for n, *_ in side.inst.at(5, t)}, t


def test_orbs_keep_the_three_newest(side):
    assert Q in names(side, 2.5) and Q not in names(side, 3.5)
    assert [n for n, *_ in side.inst.at(5, 3.5) if n in hero_mods.ORBS] == [E, E, W]


def test_aura_ended_by_its_casters_re_add(side):
    assert [ix for n, ix, *_ in side.inst.at(5, 3.5) if n == AURA] == [9]
    assert [ix for n, ix, *_ in side.inst.at(5, 4.6) if n == AURA] == [10, 11]
    assert names(side, 4.6).count(AURA) == 1  # one row per name


def test_values_per_name(side):
    got = {n: (rem, st) for n, rem, st in side.mods(5, 1.5)}
    assert got[TIMED] == (pytest.approx(0.5), 3)          # the updated segment: its stacks, the duration from ct
    assert TIMED not in names(side, 2.5)                  # a timed instance over 1 s ends with its duration
    assert got[Q] == (-1.0, 0)                            # permanent
    assert "modifier_fountain_aura_buff" in names(side, 1.0) and "modifier_fountain_aura_buff" not in names(side, 1.6)
    assert {n: rem for n, rem, _ in side.mods(5, 4.6)}[AURA] == pytest.approx(0.4)  # the instance added last (ix 11)
    assert {n: rem for n, rem, _ in side.mods(5, 4.55)}[AURA] == pytest.approx(0.45)
    assert {n: rem for n, rem, _ in side.mods(5, 3.6)}[AURA] == 0.0  # an aura past its 0.5 s reports 0 (ix 9)


def test_instance_log(tmp_path):
    p = tmp_path / "g.items.jsonl"; p.write_text("\n".join([m(0.0, 1, Q), m(1.0, 2, Q), m(2.0, 3, Q), m(3.0, 4, Q),
                                                           m(5.0, 4, "x", a=0)]) + "\n")
    log = []
    inst = hero_mods.Instances(hero_mods.ItemsFile(p), names=hero_mods.ORBS, log=log)
    assert [(ix, why) for _, ix, _, _, _, why in log] == [(1, "orb_fifo"), (4, "removal"), (2, "open"), (3, "open")]
    assert inst.stats == {"orb_fifo": 1, "removal": 1, "open": 2}


@pytest.mark.parametrize("rm_name", ["modifier_dark_carnival_balloon_thinker", AURA, "?"])
def test_removal_name_ignored(tmp_path, rm_name):
    """Older parses name every removal with a placeholder, newer ones with the addition's name: the same result."""
    from dotaparse import item_obs
    p = tmp_path / "g.items.jsonl"
    p.write_text("\n".join([m(0.0, 3, AURA, d=0.5), m(0.0, 4, "modifier_tango_heal", d=16.0), m(2.0, 3, rm_name, a=0),
                            m(3.0, 4, rm_name if rm_name != AURA else "modifier_tango_heal", a=0)]) + "\n")
    side = hero_mods.Side(p)
    assert AURA in names(side, 1.9) and AURA not in names(side, 2.1)
    assert "modifier_tango_heal" in names(side, 2.9) and "modifier_tango_heal" not in names(side, 3.1)
    assert dict(item_obs.Sidecar(p).effects[5]) == {"modifier_tango_heal": [(0.0, 3.0)]}  # ends at its removal


def test_item_effect_spans(tmp_path):
    """items.parquet kind 1: each effect instance from its add to its removal (by (e, ix)) or, without one, its
    duration; overlapping instances merged; a span still on runs to the episode's end."""
    from dotaparse import item_obs
    tango, flask, clarity = "modifier_tango_heal", "modifier_flask_healing", "modifier_clarity_potion"
    p = tmp_path / "g.items.jsonl"
    p.write_text("\n".join([
        m(1.0, 4, tango, d=16.0, ct=101.0), m(5.0, 4, "?", a=0),                           # 1.0-5.0, removed
        m(4.0, 6, tango, d=16.0, ct=104.0), m(9.0, 6, "x", a=0),                           # 4.0-9.0: merged, 1.0-9.0
        m(20.0, 7, flask, d=10.0, ct=120.0),                                                # no removal: 20.0-30.0
        m(40.0, 8, clarity, d=25.0, ct=140.0)]) + "\n")                                    # still on at the end
    ids = {"item_tango": 1, "item_tango_single": 2, "item_flask": 3, "item_clarity": 4}
    ts = [round(0.1 * i, 3) for i in range(500)]
    rows, _ = item_obs.episode_rows(0, {"lane": "1@0.0:x", "steps": 450}, 5, item_obs.Sidecar(p), ts, [], ids,
                                    {"unknown_item": 0, "label_off_slot": 0, "labels": 0})
    spans = sorted((a, s0, s1) for ep, kind, a, s0, s1, *_ in rows if kind == 1)
    assert spans == [(1, 10, 90), (2, 10, 90), (3, 200, 300), (4, 400, 450)]
