"""Pack the map files into the one file the parser reads (-Ddotaparse.fow=FILE).

    python scripts/fow_pack.py TABLES_DIR OUT.bin

TABLES_DIR holds the map files scripts/map_extract.py writes (docs/inputs.md, docs/map-extract.md):
    blocker_grid.bin           uint8 [296 * 296], x-major: bit 0x80 tree, 0x40 / 0x20 blocker kinds, 0x1f height level
    tree_bit_to_cell.json      [{"bit", "gx", "gy"}]: the cell of each bit of the replay's tree-state words
    runes.json                 {"power": [top, bot], "bounty": [top, bot]}: the rune spawners' origins [x, y, z]

The per-offset shadow-casting tables are computed analytically inside RuneFog.java at startup.
Layout (little endian): magic b"FOW3", int32 N (296), NTREE; uint8 blocker [N * N]; int32 [NTREE, 3] (bit, gx, gy);
int32 NSPOT (4); float64 [NSPOT, 3] (x, y, z): the power spots top and bottom, then the bounty spots top and bottom.
"""
import json
import sys
from pathlib import Path

import numpy as np


def main(src: Path, out: Path) -> None:
    blk = np.fromfile(src / "blocker_grid.bin", np.uint8)
    n = int(round(len(blk) ** 0.5))
    assert n * n == len(blk) == 296 * 296
    trees = np.array([(t["bit"], t["gx"], t["gy"]) for t in json.loads((src / "tree_bit_to_cell.json").read_text())], "<i4")
    if len(trees) == 0:
        trees = np.zeros((0, 3), "<i4")
    r = json.loads((src / "runes.json").read_text())
    spots = np.array(r["power"] + r["bounty"], "<f8")
    assert spots.shape == (4, 3), spots.shape
    with open(out, "wb") as o:
        o.write(b"FOW3")
        o.write(np.array([n, len(trees)], "<i4").tobytes())
        o.write(blk.tobytes())
        o.write(trees.tobytes())
        o.write(np.array([len(spots)], "<i4").tobytes())
        o.write(spots.tobytes())
    print(out, out.stat().st_size, "bytes;", len(trees), "trees;", len(spots), "rune spots")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
