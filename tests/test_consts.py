"""The layout constants this package writes against must equal the ones dotabc reads with."""
import numpy as np
from dotabc import consts as bc

from dotaparse import consts, vocab


def test_layout_matches_dotabc():
    same = ["ATTACK_ACTS", "LAGE_CAP", "LAST", "NGROUND", "ORDER", "RAZE", "NRAZE", "RAZE_CD", "NF_STORED", "MAXU_STORED",
            "NG_STORED", "NF_BASE", "NG_BASE", "U_FOG", "U_ABS", "U_VIT", "U_RUNE", "G_RAD", "G_TIME",
            "G_ALIVE", "NTYPE", "NDIR"]
    for k in same:
        assert getattr(consts, k) == getattr(bc, k), k
    assert np.array_equal(consts.RADII, bc.RADII)


def test_vocab_is_dotabc():
    assert vocab.ABILITIES == bc.ABILITIES
    assert vocab.CAST == bc.CAST
    assert vocab.vocab_hash() == "dac1aae62d05c323d83926cd72e37b3e"


def test_kv_set_and_attack_tables():
    assert [vocab.kv_set(b) for b in (6980, 6987, 6993, 6995, 6997)] == ["A", "A", "A", "B", "B"]
    for b in (6979, 6994, 6998):
        try:
            vocab.kv_set(b)
        except ValueError:
            continue
        raise AssertionError(b)
    for kvs in ("A", "B"):
        ua = vocab.unit_attack(kvs)
        assert set(ua["hero"]) == bc.HEROES and set(ua["creep"]) == {"m", "r", "s"}
        assert ua["creep"] == {"m": {"point": 0.467, "proj": 0.0}, "r": {"point": 0.5, "proj": 900.0}, "s": {"point": 0.7, "proj": 1100.0}}
        assert ua["hero"]["nevermore"] == {"point": 0.5, "proj": 1200.0} and ua["hero"]["axe"]["proj"] == 0.0
