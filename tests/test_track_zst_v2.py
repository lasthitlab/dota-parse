"""Tests for dota-parse v2: VIEW=3200, native .tar.zst packing, raw/debug split, and manifest."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from dotaparse import stepdata, track


def test_view_default_and_env_override(monkeypatch) -> None:
    monkeypatch.delenv("DOTAPARSE_VIEW", raising=False)
    assert stepdata.get_view() == 3200
    monkeypatch.setenv("DOTAPARSE_VIEW", "1600")
    assert stepdata.get_view() == 1600


def test_pack_store_to_zst_and_finalize(tmp_path: Path) -> None:
    src = tmp_path / "store_0000"
    src.mkdir()
    arr = np.arange(256, dtype=np.int32)
    arr.tofile(src / "u.ev.bin")
    np.save(src / "blocks.npy", np.array([[0, 0]], dtype=np.int64))
    np.save(src / "u.cnt.npy", np.array([[1, 1, 1, 1, 0]], dtype=np.int64))
    (src / "episodes.json").write_text(json.dumps([{"ep": 0, "steps": 100, "mid_frac": 0.95, "max_perp": 420}]))
    (src / "meta.json").write_text(json.dumps({"input": {"view": 3200, "vocab": "abc"}, "G": 1, "E": 1}))
    pq.write_table(pa.table({"ep": [0, 0, 0]}), src / "kills.parquet", compression="zstd")
    pq.write_table(pa.table({"ep": [0, 0]}), src / "mods_inst.parquet", compression="zstd")
    pq.write_table(pa.table({"ep": [0]}), src / "orders.parquet", compression="zstd")

    zst_dir = tmp_path / "hf_raw"
    dbg_dir = tmp_path / "hf_debug"
    res = track.pack_store_to_zst(
        src,
        zst_dir / "0000.tar.zst",
        level=3,
        exclude_debug=True,
        debug_dst_zst=dbg_dir / "0000.debug.tar.zst",
    )
    assert (zst_dir / "0000.tar.zst").is_file()
    assert (dbg_dir / "0000.debug.tar.zst").is_file()
    assert "u.ev.bin" in res["members"]
    assert "kills.parquet" in res["members"]
    assert "orders.parquet" in res["members"]
    assert "mods_inst.parquet" not in res["members"]
    assert res["parquet_rows"] == {"kills.parquet": 3}

    mf = track.finalize_zst_dir(zst_dir, pack_metas=[res], level=3)
    assert mf["schema_version"] == 2
    assert mf["view"] == 3200
    assert mf["n_packs"] == 1
    assert (zst_dir / "_tar_index.json").is_file()
    assert (zst_dir / "_meta.tar.zst").is_file()
    assert (zst_dir / "dataset_manifest.json").is_file()
