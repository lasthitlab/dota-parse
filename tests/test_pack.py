"""dotaparse.pack: a Track Store as a dotapack pack (dota-bc-bot docs/pack.md), restorable with tar + zstd."""
from __future__ import annotations

import io
import json
import shutil
import subprocess
import tarfile
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import zstandard as zstd

from dotaparse import pack, stepdata


def test_view_default_and_env_override(monkeypatch) -> None:
    monkeypatch.delenv("DOTAPARSE_VIEW", raising=False)
    assert stepdata.get_view() == 3200
    monkeypatch.setenv("DOTAPARSE_VIEW", "1600")
    assert stepdata.get_view() == 1600


def _store(d: Path) -> Path:
    """A small store: table u (40 blocks; some empty), an empty table stream, side files."""
    d.mkdir()
    rng = np.random.default_rng(1)
    cnt = rng.integers(0, 30, (40, 5)).astype(np.int64)
    cnt[::7] = 0
    np.save(d / "u.cnt.npy", cnt)
    rows = lambda s: int(cnt[:, pack.CNT.index(pack.CNT_OF[s])].sum())
    for s, dt, tail in (("tk", np.int16, (2,)), ("tn", np.uint8, ()), ("rs", np.uint16, ()), ("ev", np.int32, (3,)),
                        ("d8", np.int8, ())):
        (rng.integers(0, 50, (rows(s), *tail)).astype(dt)).tofile(d / f"u.{s}.bin")
    (d / "u.base.bin").write_bytes(b"")   # a stream with no rows in this store
    np.save(d / "blocks.npy", np.array([[0, 40]], np.int64))
    (d / "episodes.json").write_text(json.dumps([{"ep": 0, "steps": 12000}]))
    (d / "meta.json").write_text(json.dumps({"input": {"view": 3200}, "G": 1, "E": 40}))
    pq.write_table(pa.table({"ep": [0, 0, 0]}), d / "kills.parquet", compression="zstd")
    return d


def _restore(p: Path) -> dict[str, bytes]:
    """Every member of pack p, decompressed (dictionaries applied)."""
    with tarfile.open(p) as tf:
        raw = {m.name: tf.extractfile(m).read() for m in tf}
    man = json.loads(raw.pop(pack.MANIFEST))
    raw.pop(pack.FRAMES)
    out = {}
    for m in man["members"]:
        d = raw.get(f"{m['name']}.dict")
        dc = zstd.ZstdDecompressor(dict_data=zstd.ZstdCompressionDict(d) if d else None)
        with dc.stream_reader(io.BytesIO(raw[f"{m['name']}.zst"]), read_across_frames=True) as r:
            out[m["name"]] = r.read()
    return out


def test_pack_restores_and_frames_are_blocks(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(pack, "DICT_MIN", 1 << 10)        # dictionaries for the bigger streams of the small store
    monkeypatch.setattr(pack, "DICT_SIZE", 4 << 10)
    src = _store(tmp_path / "store")
    r = pack.write_pack(src, tmp_path / "out" / "0000.tar", level=3, threads=2)
    assert r["blocks"] == 40
    p = tmp_path / "out" / "0000.tar"
    got = _restore(p)
    assert sorted(got) == sorted(f.name for f in src.iterdir())
    for n, b in got.items():
        assert b == (src / n).read_bytes(), n

    with tarfile.open(p) as tf:
        names = [m.name for m in tf]
        raw = {m.name: tf.extractfile(m).read() for m in tf}
    assert names[:2] == [pack.MANIFEST, pack.FRAMES]
    man = json.loads(raw[pack.MANIFEST])
    assert (man["format"], man["version"], man["blocks"]) == ("dotapack", 1, 40)
    zstb = [m for m in man["members"] if m["codec"] == "zstb"]
    assert {m["name"] for m in zstb} == {f"u.{s}.bin" for s in ("tk", "tn", "rs", "ev", "d8")}
    assert any(m.get("dict") for m in zstb)
    assert {m["name"]: m["codec"] for m in man["members"]}["u.base.bin"] == "zst"
    table = np.frombuffer(zstd.ZstdDecompressor().decompress(raw[pack.FRAMES]), np.uint32).reshape(2, len(zstb), 40)
    _, parts = pack.block_parts(src)
    for k, m in enumerate(zstb):   # every block is its own frame, at the offsets the table gives
        blob, data = raw[f"{m['name']}.zst"], (src / m["name"]).read_bytes()
        d = raw.get(f"{m['name']}.dict")
        dc = zstd.ZstdDecompressor(dict_data=zstd.ZstdCompressionDict(d) if d else None)
        off, pos = np.r_[0, np.cumsum(table[0, k].astype(np.int64))], np.r_[0, np.cumsum(parts[m["name"]])]
        assert off[-1] == len(blob) and np.array_equal(table[1, k], parts[m["name"]])
        for j in np.flatnonzero(table[1, k]).tolist():
            assert dc.decompress(blob[off[j]:off[j + 1]]) == data[pos[j]:pos[j + 1]]
        assert (table[0, k] == 0).sum() == (table[1, k] == 0).sum()   # an empty block has no frame


def test_pack_restores_with_tar_and_zstd(tmp_path: Path) -> None:
    if not shutil.which("zstd"):
        pytest.skip("no zstd CLI")
    src = _store(tmp_path / "store")
    pack.write_pack(src, tmp_path / "0000.tar", level=3, threads=2)
    out = tmp_path / "x"
    out.mkdir()
    subprocess.run(["tar", "-xf", str(tmp_path / "0000.tar"), "-C", str(out)], check=True)
    for f in out.glob("*.zst"):
        d = f.with_suffix(".dict")
        subprocess.run(["zstd", "-dq", "--rm", *(["-D", str(d)] if d.exists() else []), str(f)], check=True)
    for f in (pack.MANIFEST, "pack.frames", *(x.name for x in out.glob("*.dict"))):
        (out / f).unlink()
    assert sorted(x.name for x in out.iterdir()) == sorted(x.name for x in src.iterdir())
    for x in src.iterdir():
        assert (out / x.name).read_bytes() == x.read_bytes(), x.name


def test_pack_rejects_a_stream_without_counts(tmp_path: Path) -> None:
    src = _store(tmp_path / "store")
    (src / "z.ev.bin").write_bytes(b"\0" * 8)
    with pytest.raises(ValueError, match="z.ev.bin"):
        pack.write_pack(src, tmp_path / "0000.tar", level=3, threads=2)
