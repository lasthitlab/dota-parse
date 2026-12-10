"""The shipped map data (maps/) and its choice by game build (dotaparse.maps)."""
import gzip
import json

import numpy as np
import pytest

from dotaparse import maps, obs


def test_map_by_build(monkeypatch):
    monkeypatch.delenv("DOTAPARSE_FOW", raising=False); monkeypatch.delenv("DOTAPARSE_GROUND", raising=False)
    assert {maps.map_id(b) for b in (6980, 6984, 6986, 6987, 6992, 6993, 6995, 6997, 6999, 7001, 7005)} == {"7fc24ff13fcbe684"}
    assert {maps.map_id(b) for b in (7006, 7008, 7010, 7011)} == {"bb596a9cfe0ccd13"}
    for b in (6957, 6979, 6994, 7000, 7012):
        with pytest.raises(ValueError):
            maps.map_id(b)
    assert maps.fow_file(6992).endswith("maps/7fc24ff13fcbe684/fow.bin.gz")
    assert maps.ground_file(6997).endswith("maps/7fc24ff13fcbe684/ground.json.gz")
    assert maps.fow_file(7010).endswith("maps/bb596a9cfe0ccd13/fow.bin.gz")
    assert maps.ground_file(7006).endswith("maps/bb596a9cfe0ccd13/ground.json.gz")
    with pytest.raises(RuntimeError):
        maps.ground_file(None)
    monkeypatch.setenv("DOTAPARSE_FOW", "/x/fow.bin"); monkeypatch.setenv("DOTAPARSE_GROUND", "/x/g.json")
    assert (maps.fow_file(6957), maps.ground_file(None)) == ("/x/fow.bin", "/x/g.json")  # the overrides, for any build


@pytest.mark.parametrize("mid", sorted({k for k, _, _ in maps.MAPS}))
def test_shipped_files(mid):
    d = maps.DIR / mid
    meta = json.loads((d / "meta.json").read_text())
    assert meta["vpk_sha256"].startswith(mid)
    b = gzip.decompress((d / maps.FOW).read_bytes())
    assert b[:4] == b"FOW3"
    n, nt = np.frombuffer(b[4:12], "<i4")
    assert (n, nt) == (296, meta["trees"]) and len(b) == 12 + n * n + 12 * nt + 4 + 4 * 24
    power, bounty = maps._spots(str(d / maps.FOW))
    assert [list(s) for s in power + bounty] == meta["runes"]["power"] + meta["runes"]["bounty"]
    origin, step, cells, rows = obs.ground_grid(str(d / maps.GROUND))
    assert (origin, step, cells) == (-9472, 64, 296)
    G = np.asarray(rows)
    i = np.arange(296); edge = np.minimum.outer(np.minimum(i, 295 - i), np.minimum(i, 295 - i))
    inner = G[edge >= 40]  # the play area: heights in world units (near the edge the cache holds -16384 where no ground)
    assert G.shape == (296, 296) and inner.min() >= -1024 and 128 < inner.max() < 2048
