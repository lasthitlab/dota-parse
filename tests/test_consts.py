"""The layout constants this package writes against must equal the ones dotabc reads with."""
import numpy as np
from dotabc import consts as bc

from dotaparse import consts, vocab


def test_layout_matches_dotabc():
    same = ["ATTACK_ACTS", "LAGE_CAP", "LAST", "NGROUND", "ORDER", "RAZE", "NRAZE", "RAZE_CD", "NF_V6", "MAXU_V6",
            "NG_V6", "NTYPE", "NDIR"]
    for k in same:
        assert getattr(consts, k) == getattr(bc, k), k
    assert consts.NF == bc.NF_CONV and consts.NG == bc.NG_CONV
    assert np.array_equal(consts.RADII, bc.RADII)


def test_vocab_is_dotabc():
    assert vocab.ABILITIES == bc.ABILITIES
    assert vocab.CAST == bc.CAST
    assert vocab.vocab_hash() == "dac1aae62d05c323d83926cd72e37b3e"
