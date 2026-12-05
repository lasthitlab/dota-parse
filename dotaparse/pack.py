"""Write a Track Store directory as a dotapack v1 pack (``NNNN.tar``): the format of dota-bc-bot's docs/pack.md.

A pack is a plain USTAR tar of zstd members, so ``tar x`` then ``zstd -d`` (``-D <name>.dict`` where there is one)
restores the store directory byte for byte. The table streams ``<t>.<s>.bin`` are stored one zstd frame per block
(rows per block: ``<t>.cnt.npy``), so a reader decompresses single blocks from a memory map.

The writer conventions (member order, zstd parameters, the dictionaries' samples, tar headers) follow the spec, so
this and dotabc's writer give the same bytes for the same store.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np

from dotaparse.track import CNT, STREAMS

FORMAT, VERSION = "dotapack", 1
MANIFEST, FRAMES = "pack.json", "pack.frames.zst"
LEVEL = 19
DICT_MIN, DICT_SIZE, DICT_SAMPLES = 4 << 20, 64 << 10, 1000
# a stream's rows per block: its CNT column (tracks for the per-track streams, runs for the run streams, ...)
CNT_OF = {"tk": "tracks", "tn": "tracks", "base": "tracks", "mode": "tracks", "rs": "runs", "rl": "runs",
          "ev": "events", "d8": "d8"}
assert set(CNT_OF) == set(STREAMS) and set(CNT_OF.values()) <= set(CNT)


def block_parts(src: Path) -> tuple[int, dict[str, np.ndarray]]:
    """(blocks, {stream file: its bytes per block}) of store directory src."""
    cnts = {p.name[:-len(".cnt.npy")]: np.load(p) for p in src.glob("*.cnt.npy")}
    if not cnts:
        raise ValueError(f"{src}: no <table>.cnt.npy: not a Track Store")
    nbs = {len(c) for c in cnts.values()}
    if len(nbs) != 1:
        raise ValueError(f"{src}: the tables disagree on the block count {sorted(nbs)}")
    blocks = nbs.pop()
    parts = {}
    for p in sorted(src.glob("*.bin")):
        t, _, s = p.name[:-len(".bin")].partition(".")
        if t not in cnts or s not in CNT_OF:
            raise ValueError(f"{p}: not a table stream <table>.<{'|'.join(STREAMS)}>.bin of a table with counts")
        rows = cnts[t][:, CNT.index(CNT_OF[s])].astype(np.int64)
        n, size = int(rows.sum()), p.stat().st_size
        rb = size // n if n else 0
        if rb * n != size:
            raise ValueError(f"{p}: {size} bytes for {n} rows")
        parts[p.name] = rows * rb
    return blocks, parts


def _tarinfo(name: str, size: int) -> tarfile.TarInfo:
    ti = tarfile.TarInfo(name)
    ti.size, ti.mode, ti.mtime, ti.uid, ti.gid, ti.uname, ti.gname = size, 0o644, 0, 0, 0, "", ""
    return ti


def _train_dict(data: np.ndarray, off: np.ndarray, level: int, threads: int) -> bytes | None:
    """A DICT_SIZE dictionary from up to DICT_SAMPLES of the member's non-empty blocks (rng 0), or None."""
    import zstandard as zstd
    nz = np.flatnonzero(np.diff(off) > 0)
    if len(nz) < 8:
        return None
    pick = np.sort(np.random.default_rng(0).choice(nz, min(DICT_SAMPLES, len(nz)), replace=False))
    try:
        return zstd.train_dictionary(DICT_SIZE, [data[off[j]:off[j + 1]].tobytes() for j in pick.tolist()],
                                     level=level, threads=threads).as_bytes()
    except zstd.ZstdError:
        return None


class _Frames(io.RawIOBase):
    """A readable over a list of byte strings (tarfile copies a member from it)."""

    def __init__(self, parts: list[bytes]) -> None:
        self.parts, self.i, self.o = parts, 0, 0

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        n, mv = 0, memoryview(b)
        while n < len(mv) and self.i < len(self.parts):
            p = self.parts[self.i]
            k = min(len(mv) - n, len(p) - self.o)
            mv[n:n + k] = p[self.o:self.o + k]
            n, self.o = n + k, self.o + k
            if self.o == len(p):
                self.i, self.o = self.i + 1, 0
        return n


def write_pack(src: str | Path, dst: str | Path, *, level: int = LEVEL, threads: int = 8,
               dicts: bool = True) -> dict[str, Any]:
    """Write store directory src as the pack dst (atomically). Returns {name, bytes, raw_bytes, blocks, members}."""
    import zstandard as zstd
    src, dst = Path(src), Path(dst)
    blocks, parts = block_parts(src)
    files = sorted(p for p in src.iterdir() if not p.name.startswith("."))
    if any(not p.is_file() for p in files):
        raise ValueError(f"{src}: a Track Store holds files only")
    members = []
    for p in files:   # an empty stream is one empty frame: a 0-byte file is not a zstd file
        size = p.stat().st_size
        members.append({"name": p.name, "size": size, "codec": "zstb" if p.name in parts and size else "zst"})
    tls = threading.local()
    zdicts: dict[str, Any] = {}

    def cctx(nm: str | None) -> Any:   # one compressor a thread (level 19 holds ~100 MB)
        key = nm if nm in zdicts else None
        c = getattr(tls, "c", None)
        if c is None or c[0] != key:
            c = tls.c = (key, zstd.ZstdCompressor(level=level, write_content_size=True, write_checksum=False,
                                                  dict_data=zdicts.get(key)))
        return c[1]

    def frames(nm: str, data: np.ndarray, off: np.ndarray, a: int, b: int) -> list[bytes]:
        c = cctx(nm)
        return [c.compress(data[off[j]:off[j + 1]]) if off[j + 1] > off[j] else b"" for j in range(a, b)]

    body: dict[str, list[Any]] = {}
    sizes = []
    with ThreadPoolExecutor(max(1, threads)) as ex:
        whole = {m["name"]: ex.submit(lambda n: cctx(None).compress((src / n).read_bytes()), m["name"])
                 for m in members if m["codec"] == "zst"}
        pending = {}
        for m in members:
            if m["codec"] != "zstb":
                continue
            nm = m["name"]
            data = np.fromfile(src / nm, np.uint8)
            off = np.r_[0, np.cumsum(parts[nm])]
            d = _train_dict(data, off, level, threads) if dicts and len(data) >= DICT_MIN else None
            m["dict"] = d is not None
            if d is not None:
                zdicts[nm] = zstd.ZstdCompressionDict(d)
            step = max(1, blocks // (4 * max(1, threads)))
            pending[nm] = (d, [ex.submit(frames, nm, data, off, a, min(blocks, a + step))
                               for a in range(0, blocks, step)])
        for m in members:
            nm = m["name"]
            if m["codec"] == "zstb":
                d, fs = pending.pop(nm)
                fl = [f for fu in fs for f in fu.result()]
                sizes.append((list(map(len, fl)), parts[nm]))
                body[nm] = [*([d] if d is not None else []), fl]
            else:
                body[nm] = [[whole.pop(nm).result()]]
    table = np.zeros((2, len(sizes), blocks), np.uint32)
    for k, (c, r) in enumerate(sizes):
        table[0, k], table[1, k] = c, r
    manifest = {"format": FORMAT, "version": VERSION, "blocks": int(blocks), "members": members}
    mj = json.dumps(manifest, indent=1).encode()
    fr = zstd.ZstdCompressor(level=level).compress(table.tobytes())
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "wb") as f, tarfile.open(fileobj=f, mode="w", format=tarfile.USTAR_FORMAT) as tf:
            tf.addfile(_tarinfo(MANIFEST, len(mj)), io.BytesIO(mj))
            tf.addfile(_tarinfo(FRAMES, len(fr)), io.BytesIO(fr))
            for m in members:
                nm, parts_ = m["name"], body.pop(m["name"])
                if m.get("dict"):
                    tf.addfile(_tarinfo(f"{nm}.dict", len(parts_[0])), io.BytesIO(parts_[0]))
                    parts_ = parts_[1:]
                tf.addfile(_tarinfo(f"{nm}.zst", sum(map(len, parts_[0]))), _Frames(parts_[0]))
        os.replace(tmp, dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return {"name": dst.name, "bytes": dst.stat().st_size, "raw_bytes": sum(m["size"] for m in members),
            "blocks": int(blocks), "members": len(members)}


def default_threads() -> int:
    """CPU count respecting Linux cgroup / Slurm affinity (avoids spawning host-wide level-19 compressors)."""
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        return os.cpu_count() or 8


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m dotaparse.pack", description=__doc__.split("\n\n")[0])
    ap.add_argument("src", type=Path, help="a Track Store directory")
    ap.add_argument("dst", type=Path, help="the pack, NNNN.tar")
    ap.add_argument("--level", type=int, default=LEVEL)
    ap.add_argument("--threads", type=int, default=default_threads())
    a = ap.parse_args(argv)
    t0 = time.time()
    r = write_pack(a.src, a.dst, level=a.level, threads=a.threads)
    print(json.dumps({**r, "seconds": round(time.time() - t0, 1)}))


if __name__ == "__main__":
    main()
