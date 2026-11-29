"""The parser driver's header and lane-file checks, and builder rules, on synthetic files."""
import json

from dotaparse.parse import dem_build, lane_ok


def _varint(n: int) -> bytes:
    out = b""
    while True:
        b, n = n & 0x7f, n >> 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def test_dem_build(tmp_path):
    body = b"\x0a\x04x\x12\x00game/dota_v6997/dota\x00"  # a header message naming the game directory
    p = tmp_path / "a.dem"
    p.write_bytes(b"PBDEMS2\0" + bytes(8) + _varint(1) + _varint(0) + _varint(len(body)) + body)
    assert dem_build(p) == 6997
    p.write_bytes(b"PBDEMS2\0" + bytes(8) + _varint(7) + _varint(0) + _varint(len(body)) + body)
    assert dem_build(p) is None  # not a file header message
    p.write_bytes(b"HL2DEMO\0" + bytes(64))
    assert dem_build(p) is None


def test_lane_ok(tmp_path):
    hero = ''.join(f'{{"k":"hero","ent":{i},"class":"CDOTA_Unit_Hero_Axe","team":2,"player":{i}}}\n' for i in range(10))
    f = lambda t: f'{{"k":"f","t":{t:.3f},"h":[]}}\n'
    p = tmp_path / "g.jsonl"
    p.write_text(hero + f(-1) + f(0) + f(0.033))
    assert lane_ok(p) == (True, True)
    p.write_text(hero[: hero.index("\n") + 1] + f(1) + f(0.5))
    assert lane_ok(p) == (False, False)


def test_step_rows_sources_and_fates():
    from dotaparse.stepdata import FATE, step_rows
    od = [{"dt": 0.1, "order": "move", "pos": [1, 2], "cid": 0, "rk": 1, "tc": 40, "nu": 0, "seq": 0},
          {"dt": 0.1, "order": "attack", "target_ent": 7, "cid": 1, "rk": 4, "tc": 90, "nu": 2, "seq": 1},
          {"dt": 0.2, "order": "move", "cid": 2},                      # no destination
          {"dt": 0.3, "order": "pickup_rune", "cid": 3},               # no label type
          {"dt": 9.0, "order": "hold", "cid": 4},                      # past the end
          {"dt": 0.4, "order": "attack", "target_ent": 5, "ins": "amove", "rk": 64}]  # inserted: no cid
    base = list(step_rows(0, od, 10))
    fate = {}
    full = list(step_rows(0, od, 10, src=True, fate=fate))
    assert [r[:7] for r in full] == base  # the source columns only append
    assert full[0][7:] == (4, 90, 2, 1) and full[1][7] == 64
    assert fate == {0: FATE["overwritten"], 1: FATE["label"], 2: FATE["no_pos"], 3: FATE["no_type"], 4: FATE["outside"]}


def test_mod_instances(tmp_path):
    from dotaparse import hero_mods
    Q, E = "modifier_invoker_quas_instance", "modifier_invoker_exort_instance"
    m = lambda t, ix, n, a=1, d=-1.0, ct=None, ca=1: json.dumps({"k": "m", "t": t, "e": 5, "a": a, "n": n, "ix": ix, "d": d,
                                                                 "ct": t + 100 if ct is None else ct, "st": 0, "ca": ca}, separators=(",", ":"))
    lines = [m(0.0, 1, Q), m(1.0, 2, E), m(2.0, 3, E), m(3.0, 4, Q),  # four orbs, no removal: the oldest goes
             m(3.0, 9, "aura", d=0.5), m(4.0, 10, "aura", d=0.5),       # an aura re-added by its caster: the older ends
             m(0.0, 7, "timed", d=2.0), m(0.5, 8, "gone"), m(1.5, 8, "x", a=0)]
    p = tmp_path / "g.items.jsonl"; p.write_text("\n".join(lines) + "\n")
    inst = hero_mods.Instances(hero_mods.ItemsFile(p), 100.0, names={Q, E, "aura", "timed", "gone"})
    at = inst.at(5, 4.0)
    assert [(n, ix) for n, ix, *_ in at] == [(E, 2), (E, 3), (Q, 4), ("aura", 10)]
    assert at[0][2:] == (3.0, -4.0, 0) and at[3][3] == 0.5
    assert [n for n, *_ in inst.at(5, 1.0)] == [Q, "timed", "gone", E] and inst.at(5, 1.0)[1][3] == 1.0  # same ct: by ix
    assert "gone" not in [n for n, *_ in inst.at(5, 1.6)] and "timed" not in [n for n, *_ in inst.at(5, 2.5)]
    assert inst.stats["orb_fifo"] == 1 and inst.stats["aura_caster"] == 1 and inst.stats["removal"] == 1
