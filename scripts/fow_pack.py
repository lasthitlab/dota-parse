"""Pack the four fog-of-war input tables into the one file the parser reads (-Ddotaparse.fow=FILE).

    python scripts/fow_pack.py TABLES_DIR OUT.bin

TABLES_DIR holds the inputs described in docs/inputs.md (this repository does not ship them):
    blocker_grid.bin           uint8 [296 * 296], x-major: bit 0x80 tree, 0x40 / 0x20 blocker kinds, 0x1f height level
    tree_bit_to_cell.json      [{"bit", "gx", "gy"}]: the cell of each bit of the replay's tree-state words
    fow_precomputed_cells.bin  [701 * 701] records (int32 ang, a0, a1; float32 base; int32 b0, b1; float32 baseb), one per
                               cell offset (dx, dy) from a viewer at the centre (350, 350)
    fow_angle_lut.bin          float64 angles that the records' angle indices point into

The records are cropped to +-CROP cells of the viewer (vision radii up to 64 * CROP) and their angle indices renumbered
into the angles actually used, which shrinks the file about tenfold. Layout (little endian): magic b"FOW1", int32 N
(296), CROP, NTREE, NANG; uint8 blocker [N * N]; int32 [NTREE, 3] (bit, gx, gy); float64 angles [NANG]; then
(2 CROP + 1)^2 records of int32 ang, a0, a1, b0, b1 (indices into the angles, -1 none) and float32 base, baseb, in
(dx + CROP) * (2 CROP + 1) + dy + CROP order.
"""
import json
import sys
from pathlib import Path

import numpy as np

SIDE, CENTER, CROP = 701, 350, 80
REC = np.dtype([("ang", "<i4"), ("a0", "<i4"), ("a1", "<i4"), ("base", "<f4"), ("b0", "<i4"), ("b1", "<i4"), ("baseb", "<f4")])


def main(src: Path, out: Path) -> None:
    blk = np.fromfile(src / "blocker_grid.bin", np.uint8)
    n = int(round(len(blk) ** 0.5)); assert n * n == len(blk) == 296 * 296
    trees = np.array([(t["bit"], t["gx"], t["gy"]) for t in json.loads((src / "tree_bit_to_cell.json").read_text())], "<i4")
    tab = np.fromfile(src / "fow_precomputed_cells.bin", REC).reshape(SIDE, SIDE)
    ang = np.fromfile(src / "fow_angle_lut.bin", "<f8")
    c = tab[CENTER - CROP:CENTER + CROP + 1, CENTER - CROP:CENTER + CROP + 1].reshape(-1).copy()
    used = sorted({int(v) for f in ("ang", "a0", "a1", "b0", "b1") for v in c[f] if v >= 0})
    remap = {v: i for i, v in enumerate(used)}
    for f in ("ang", "a0", "a1", "b0", "b1"):
        c[f] = [remap[int(v)] if v >= 0 else -1 for v in c[f]]
    with open(out, "wb") as o:
        o.write(b"FOW1"); o.write(np.array([n, CROP, len(trees), len(used)], "<i4").tobytes())
        o.write(blk.tobytes()); o.write(trees.tobytes()); o.write(ang[used].astype("<f8").tobytes())
        cols = np.zeros((len(c), 7), "<i4")
        for j, f in enumerate(("ang", "a0", "a1", "b0", "b1")):
            cols[:, j] = c[f]
        cols[:, 5] = c["base"].view("<i4"); cols[:, 6] = c["baseb"].view("<i4")
        o.write(cols.tobytes())
    print(out, out.stat().st_size, "bytes;", len(trees), "trees,", len(used), "angles")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
