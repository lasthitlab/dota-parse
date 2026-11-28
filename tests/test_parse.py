"""The parser driver's header and lane-file checks, and the fog-table packer, on synthetic files."""
import importlib.util
import json
from pathlib import Path

import numpy as np

from dotaparse.parse import dem_build, lane_ok

ROOT = Path(__file__).resolve().parents[1]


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


def test_fow_pack(tmp_path):
    spec = importlib.util.spec_from_file_location("fow_pack", ROOT / "scripts/fow_pack.py")
    fp = importlib.util.module_from_spec(spec); spec.loader.exec_module(fp)
    rng = np.random.default_rng(0)
    rng.integers(0, 256, 296 * 296, dtype=np.uint8).tofile(tmp_path / "blocker_grid.bin")
    (tmp_path / "tree_bit_to_cell.json").write_text(json.dumps([{"bit": 0, "gx": 3, "gy": 4}, {"bit": 1, "gx": 5, "gy": 6}]))
    rec = np.zeros(fp.SIDE * fp.SIDE, fp.REC)
    for f in ("ang", "a0", "a1", "b0", "b1"):
        rec[f] = rng.integers(-1, 50, len(rec))
    rec["base"] = rng.random(len(rec)); rec["baseb"] = rng.random(len(rec))
    rec.tofile(tmp_path / "fow_precomputed_cells.bin")
    ang = rng.random(50); ang.tofile(tmp_path / "fow_angle_lut.bin")
    out = tmp_path / "fow.bin"
    fp.main(tmp_path, out)
    b = out.read_bytes()
    assert b[:4] == b"FOW1"
    n, crop, nt, na = np.frombuffer(b[4:20], "<i4")
    assert (n, crop, nt) == (296, fp.CROP, 2)
    o = 20 + n * n + nt * 12
    angles = np.frombuffer(b[o:o + na * 8], "<f8")
    recs = np.frombuffer(b[o + na * 8:], "<i4").reshape(-1, 7)
    assert len(recs) == (2 * crop + 1) ** 2
    # the centre record's angle index points at the same angle as before the renumbering
    c = rec.reshape(fp.SIDE, fp.SIDE)[fp.CENTER, fp.CENTER]
    r = recs[crop * (2 * crop + 1) + crop]
    assert (r[0] < 0 and c["ang"] < 0) or angles[r[0]] == ang[c["ang"]]
    assert recs[:, 5].view("<f4")[crop * (2 * crop + 1) + crop] == c["base"]


def test_step_rows_sources_and_fates():
    from dotaparse.stepdata import FATE, step_rows
    od = [{"dt": 0.1, "order": "move", "pos": [1, 2], "cid": 0, "rk": 1, "tc": 40, "nu": 0, "seq": 0},
          {"dt": 0.1, "order": "attack", "target_ent": 7, "cid": 1, "rk": 4, "tc": 90, "nu": 2, "seq": 1},
          {"dt": 0.2, "order": "move", "cid": 2},                      # no destination
          {"dt": 0.3, "order": "pickup_rune", "cid": 3},               # no label type
          {"dt": 9.0, "order": "hold", "cid": 4},                      # past the end
          {"dt": 0.4, "order": "attack", "target_ent": 5, "ins": "amove", "rk": 64}]  # inserted: no cid
    base = list(step_rows(0, {"frames": [{"creeps": []}]}, od, 10))
    fate = {}
    full = list(step_rows(0, {"frames": [{"creeps": []}]}, od, 10, src=True, fate=fate))
    assert [r[:7] for r in full] == base  # the source columns only append
    assert full[0][7:] == (4, 90, 2, 1) and full[1][7] == 64
    assert fate == {0: FATE["overwritten"], 1: FATE["label"], 2: FATE["no_pos"], 3: FATE["no_type"], 4: FATE["outside"]}


def test_label_rows_every_label():
    from dotaparse import build
    from dotaparse.stepdata import FATE
    o = lambda cid, dt, order, ty, t, **k: {"cid": cid, "dt": dt, "order": order, "ty": ty, "t_click": t, "ab": -1, "otgt": 0,
                                         "rk": ty, "tc": 50, "nu": 0, "seq": 0, **k}
    mv = o(0, 0.1, "move", 1, 0.15, pos=[10, 20], wpos=[1, 2])
    at = o(1, 0.1, "attack", 4, 0.18, target_ent=7)
    stop = o(2, 0.3, "stop", 21, 0.35)  # dropped by the rep rule
    ins = {"dt": 0.5, "order": "attack", "ty": 4, "t_click": 0.52, "ab": -1, "otgt": 9, "target_ent": 9, "ins": "implicit",
           "rk": 65, "tc": 20, "nu": 0, "seq": 0, "lm": 0}
    od = [mv, at, ins]
    base = {c["cid"]: dict(c) for c in (mv, at, stop)}
    ck = [(0, 1, 0.15, 50, 0, 1, -1, 0, 1.0, 2.0, 0, 0, FATE["overwritten"]), (0, 1, 0.18, 80, 0, 4, -1, 7, 0, 0, 0, 0, FATE["label"]),
          (0, 3, 0.35, 50, 0, 21, -1, 0, 0, 0, 0, 0, FATE["clean_rep"])]
    rows = build.label_rows(0, 10, od, base, ck, 0.0, None, {}, frozenset({"stophold", "rep"}))
    F = [c for c, _ in build.LABEL_FIELDS]
    r = [dict(zip(F, x)) for x in rows]
    assert [(x["step"], x["cid"], x["type"], x["chosen"], x["fate"]) for x in r] == [
        (1, 0, 1, 0, FATE["overwritten"]), (1, 1, 2, 1, FATE["label"]), (3, 2, 3, 0, FATE["clean_rep"]), (5, -1, 2, 1, FATE["inserted"])]
    assert (r[0]["px"], r[0]["py"], r[0]["wpx"], r[0]["wpy"]) == (10, 20, 1, 2) and r[1]["tgt"] == 7
    assert r[2]["rk"] == build.RK["stop_hold"] and r[3]["rk"] == 65 and r[3]["tgt"] == 9
    assert all(x["slot"] == -1 and x["ctgt"] == -9 and x["cast"] == 0 for x in r)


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
