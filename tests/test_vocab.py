"""dotaparse.vocab re-exports dotatables' vocabularies and per-build tables."""
from dotatables import vocab as dt

from dotaparse import vocab


def test_vocab_is_dotatables():
    assert vocab.ABILITIES == dt.ABILITIES
    for kvs in ("A", "B", "C"):
        assert set(vocab.ABILITIES) <= set(vocab.cast_points(kvs))
        g = vocab.game(kvs)
        assert g["towers"]["1"]["dmg"] < g["tower_t2_min_dmg"] < g["towers"]["2"]["dmg"]
    assert vocab.vocab_hash() == "dac1aae62d05c323d83926cd72e37b3e"


def test_kv_set_and_attack_tables():
    assert [vocab.kv_set(b) for b in (6980, 6987, 6993, 6995, 6997, 6999, 7001, 7005, 7010)] == [
        "A", "A", "A", "B", "B", "B", "C", "C", "C",
    ]
    for b in (6979, 6994, 7000, 7011):
        try:
            vocab.kv_set(b)
        except ValueError:
            continue
        raise AssertionError(b)
    for kvs in ("A", "B", "C"):
        ua = vocab.unit_attack(kvs)
        assert set(ua["hero"]) == dt.HEROES and set(ua["creep"]) == {"m", "r", "s"}
        assert ua["creep"] == {"m": {"point": 0.467, "proj": 0.0}, "r": {"point": 0.5, "proj": 900.0}, "s": {"point": 0.7, "proj": 1100.0}}
        assert ua["hero"]["nevermore"] == {"point": 0.5, "proj": 1200.0} and ua["hero"]["axe"]["proj"] == 0.0
