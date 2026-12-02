"""Build one pack of parsed games into Parquet tables: a parse tar + manifest -> OUT/NAME.built.tar, OUT/NAME.json.

    python scripts/build_pack.py PARSE_TAR MANIFEST OUT [--games IDS_FILE] [--name NAME] [--prefix P]

PARSE_TAR holds the games' raw parse files zstd-compressed (ID.jsonl.zst, ID.items.jsonl.zst, ID.abil.jsonl.zst);
MANIFEST is JSON with "games": [{"id", "build", ...}]. --games keeps only the listed game ids. The work directory
OUT/wNAME (raw/, out/cK built chunks) is kept for inspection; it must not exist yet.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import tarfile
from pathlib import Path

from dotaparse.pipeline import SIDE, Recipe, build_pack


def unpack(src: Path, raw: Path, ids: set[str]) -> int:
    """src's members of the games in ids -> raw/ID.* (decompressed); every game must have its three files."""
    raw.mkdir(parents=True, exist_ok=True); got = set()
    with tarfile.open(src, mode="r|") as t:
        for m in t:
            nm = m.name[2:] if m.name.startswith("./") else m.name
            if not m.isfile() or not nm.endswith(".zst"):
                continue
            gid, base = nm.split(".", 1)[0], nm[:-4]
            if gid not in ids:
                continue
            if base[len(gid):] not in SIDE or "/" in nm:
                raise RuntimeError(f"{src.name}: unexpected member {m.name}")
            with open(raw / base, "wb") as o:
                subprocess.run(["zstd", "-dcq"], input=t.extractfile(m).read(), stdout=o, check=True)
            got.add(base)
    miss = [f"{g}{s}" for g in sorted(ids) for s in SIDE if f"{g}{s}" not in got]
    if miss:
        raise RuntimeError(f"{src.name}: {len(miss)} raw files missing (first {miss[:3]})")
    return len(got)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("parse_tar", type=Path); ap.add_argument("manifest", type=Path); ap.add_argument("out", type=Path)
    ap.add_argument("--games", type=Path); ap.add_argument("--name")
    ap.add_argument("--prefix", help="the pack name prefix (default NAME)")
    ap.add_argument("--workers", type=int, help="parallel worker processes (default: CPU count or $DOTAPARSE_WORKERS)")
    ap.add_argument("--view", type=int, default=3200, help="creep observation radius (default: 3200)")
    ap.add_argument("--fmt", choices=("parquet", "track"), default="parquet", help="output shard format")
    a = ap.parse_args()
    name = a.name or a.parse_tar.name.split(".")[0]
    man = json.loads(a.manifest.read_text())
    ids = set(a.games.read_text().split()) if a.games else None
    recs = [g for g in man["games"] if ids is None or str(g["id"]) in ids]
    if ids is not None and len(recs) != len(ids):
        raise SystemExit(f"{len(ids) - len(recs)} of the --games ids are not in the manifest")
    w = a.out / f"w{name}"
    w.mkdir(parents=True)
    nf = unpack(a.parse_tar, w / "raw", {str(g["id"]) for g in recs})
    built = build_pack(w, a.prefix or name, recs, recipe=Recipe(view=a.view), workers=a.workers, fmt=a.fmt)
    sub = "shards" if a.fmt == "track" else "out"
    subprocess.run(["tar", "-C", str(w / sub), "-cf", str(a.out / f"{name}.built.tar"), "."], check=True)
    (a.out / f"{name}.json").write_text(json.dumps(built))
    print(f"{name}: {len(recs)} games ({nf} raw files), {len(built['fail'])} failed checks -> {a.out}", flush=True)


if __name__ == "__main__":
    main()
