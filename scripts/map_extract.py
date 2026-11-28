"""Extract the map inputs (the fog-of-war map files and the ground-height grid) from a game map archive.

    python scripts/map_extract.py --vpk .../game/dota/maps/dota.vpk --vrf Source2Viewer-CLI --out OUT_DIR [--work DIR]

Writes to OUT_DIR (docs/map-extract.md has the rules, docs/inputs.md the formats):
    blocker_grid.bin       uint8 [N * N], x-major (index gx * N + gy): 0x80 tree, 0x40 fog blocker node, 0x20 cliff edge,
                           0x1f height level
    tree_bit_to_cell.json  [{"bit", "gx", "gy"}]: the cell of each bit of the replay's tree-state words
    runes.json             {"power": [top, bottom], "bounty": [top, bottom]}: the rune spawners' origins [x, y, z]
    ground.json            {"origin", "step", "cells", "rows"}: rows[gy][gx] = the ground height at
                           (origin + gx * step, origin + gy * step), over the whole fog grid, from the height cache
                           maps/dota.vhcg
    meta.json              the archive's sha256, the VRF version, the constants and rules, counts and cross-checks

scripts/fow_pack.py packs the first two and runes.json into the parser's fog file. The archive is read only through Source2Viewer-CLI
(ValveResourceFormat, VRF; an external tool, not part of this repository) and numpy. Maps of builds 6987 and later need
VRF 20.1 or newer.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

LEVEL_OFFSET = 96.0  # world units: the first height-level threshold, 3/4 of the 128-unit step (not in the archive)
Z_TOL = 0.01         # added to z before the level count: float32 noise of surfaces modelled exactly on a threshold
NLEVELS = 31         # thresholds; the level field (0x1f) holds 0..31
CELL = 64            # GridNav and fog cell size; checked against the .gnv header
WORLD_LAYERS = ()    # interaction layers of the plain world mesh
CLIP_LAYERS = ("npcclip", "playerclip")

ENTITIES = "maps/dota/entities/"
PHYSICS = "maps/dota/world_physics.vmdl_c"
HEIGHTS = "maps/dota.vhcg"
VHCG_CELL = np.dtype([("z", "<f4"), ("water", "<f4"), ("sub", "u1")])  # a coarse record of the height cache

RULES = {
    "grid": "origin and size from worldspawn _dotatilegrid_fogbounds_min / _max; cells of the GridNav cell size (64); "
            "cell (gx, gy) spans [origin + 64 gx, origin + 64 (gx + 1)), its centre is + 32",
    "surface z": "(the height levels) at a point: the highest upward-facing triangle of the world collision meshes with no interaction layer "
                "or the npcclip / playerclip layers (water and window meshes left out) that the vertical line through the "
                "point meets; a point no mesh covers gets 0",
    "level": "the count of i in 0..30 with level_offset + stepheight * i <= z + z_tol (stepheight: worldspawn "
             "_dotatilegrid_stepheight), z the surface z at the cell centre",
    "0x80": "every cell holding an ent_dota_tree origin",
    "0x40": "every cell holding an ent_fow_blocker_node origin, the cell index clamped into the grid",
    "0x20": "a cell not on the grid's outer ring with a 4-neighbour (not diagonal) of strictly lower level",
    "tree bits": "ent_dota_tree entities numbered from 0: first the child lumps in the order of the parent lump's "
                 "m_childLumps list, each in file order, then the parent lump (default_ents) in file order",
    "runes.json": "the origins of the dota_item_rune_spawner_powerup and _bounty entities of the parent lump, each kind "
                  "ordered by runeposition (top, then bot)",
    "ground.json": "the height cache maps/dota.vhcg at the fog grid's cell corners origin + 64 k, k in 0..N-1, on both "
                   "axes: a flat coarse cell's height, else its subgrid interpolated bilinearly; rounded to the nearest "
                   "integer",
}


# ---------------------------------------------------------------------------------------------------------------- VRF
def vrf(exe: str, *args: str) -> str:
    p = subprocess.run([exe, *args], capture_output=True, text=True)
    out = p.stdout + p.stderr
    if p.returncode != 0 or "Exception" in out:
        raise RuntimeError(f"Source2Viewer-CLI {' '.join(args)} failed:\n{out[-3000:]}")
    return out


def vrf_version(exe: str) -> str:
    m = re.search(r"Version:\s*(\S+)", vrf(exe, "--version"))
    return m.group(1) if m else "unknown"


def unpack(exe: str, vpk: Path, work: Path) -> None:
    """The needed files from the archive, raw (work/raw) and decompiled (work/dec)."""
    raw, dec = work / "raw", work / "dec"
    raw.mkdir(parents=True, exist_ok=True); dec.mkdir(parents=True, exist_ok=True)
    vrf(exe, "-i", str(vpk), "-f", f"{ENTITIES},{PHYSICS},{HEIGHTS},maps/dota.gnv,maps/dota.trm", "-e", "vents_c,vmdl_c,vhcg,gnv,trm", "-o", str(raw))
    vrf(exe, "-i", str(vpk), "-f", ENTITIES, "-e", "vents_c", "-d", "-o", str(dec))
    vrf(exe, "-i", str(raw / PHYSICS), "-d", "--gltf_export_format", "glb", "--gltf_export_extras", "-o", str(dec / "world_physics.glb"))
    (dec / "default_ents.data.txt").write_text(vrf(exe, "-i", str(raw / ENTITIES / "default_ents.vents_c"), "-b", "DATA"))


# ------------------------------------------------------------------------------------------------------------ entities
def read_lump(path: Path) -> list[dict]:
    """VRF's decompiled entity lump: records separated by ====N====, one `key value` per line."""
    ents = []
    for rec in re.split(r"^====\d+====$", path.read_text(), flags=re.M):
        e = {}
        for line in rec.splitlines():
            m = re.match(r"^(\S+)\s+(.*)$", line)
            if m:
                e.setdefault(m.group(1), m.group(2).strip())
        if "classname" in e:
            e["classname"] = e["classname"].strip('"')
            ents.append(e)
    return ents


def origin(e: dict) -> tuple[float, float, float]:
    v = [float(x) for x in re.findall(r"[-+0-9.eE]+", e["origin"])]
    return v[0], v[1], v[2]


def rune_spawners(ents: list[dict]) -> dict[str, list[list[float]]]:
    """The rune spawners' origins: {"power": [top, bot], "bounty": [top, bot]}, each [x, y, z].

    Raises:
        ValueError: a kind without exactly one spawner at each runeposition (top, bot).
    """
    out = {}
    for kind in ("power", "bounty"):
        cls = "dota_item_rune_spawner_" + ("powerup" if kind == "power" else kind)
        by = {e.get("runeposition", "").strip('"'): list(origin(e)) for e in ents if e["classname"] == cls}
        if sorted(by) != ["bot", "top"] or sum(e["classname"] == cls for e in ents) != 2:
            raise ValueError(f"{cls}: expected one spawner at top and one at bot, got {sorted(by)}")
        out[kind] = [by["top"], by["bot"]]
    return out


def child_lumps(data_txt: str) -> list[str]:
    """The parent lump's m_childLumps, in order (names without directory or extension)."""
    m = re.search(r"m_childLumps\s*=\s*\[(.*?)\]", data_txt, re.S)
    return re.findall(r'entities/([^".]+)\.vents', m.group(1)) if m else []


# -------------------------------------------------------------------------------------------------------------- meshes
def load_glb(path: Path) -> list[tuple[str, list[str], np.ndarray]]:
    """(node name, interaction layers, triangles [T, 3, 3] in map units) per mesh of VRF's glTF physics export."""
    d = path.read_bytes()
    n = struct.unpack_from("<I", d, 12)[0]
    j = json.loads(d[20:20 + n]); base = 20 + n + 8
    types = {5126: np.float32, 5125: np.uint32, 5123: np.uint16}; width = {"SCALAR": 1, "VEC2": 2, "VEC3": 3}

    def acc(i):
        a = j["accessors"][i]; bv = j["bufferViews"][a["bufferView"]]
        o = base + bv.get("byteOffset", 0) + a.get("byteOffset", 0)
        return np.frombuffer(d, types[a["componentType"]], a["count"] * width[a["type"]], o).reshape(a["count"], -1)
    out = []
    for node in j["nodes"]:
        if "mesh" not in node:
            continue
        p = j["meshes"][node["mesh"]]["primitives"][0]
        v = acc(p["attributes"]["POSITION"]).astype(np.float64)   # the positions are in map units; the node matrix only
        t = acc(p["indices"]).reshape(-1, 3).astype(np.int64)     # converts to metres / y-up, so it is not applied
        out.append((node.get("name", ""), list(node.get("extras", {}).get("InteractAs", [])), v[t]))
    return out


def is_ground(layers: list[str]) -> bool:
    return tuple(layers) == WORLD_LAYERS or bool(layers) and set(layers) <= set(CLIP_LAYERS)


def top_surface(tris: np.ndarray, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
    """z [len(xs), len(ys)] of the highest upward-facing triangle over each grid point (-inf where none)."""
    nz = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])[:, 2]
    tris = tris[nz > 0]
    x0, sx, y0, sy = xs[0], xs[1] - xs[0], ys[0], ys[1] - ys[0]
    top = np.full((len(xs), len(ys)), -np.inf)
    eps = 1e-6
    for lo in range(0, len(tris), 200000):
        t = tris[lo:lo + 200000]
        tx, ty = t[:, :, 0], t[:, :, 1]
        i0 = np.maximum(np.ceil((tx.min(1) - x0) / sx - eps), 0).astype(np.int64)
        i1 = np.minimum(np.floor((tx.max(1) - x0) / sx + eps), len(xs) - 1).astype(np.int64)
        j0 = np.maximum(np.ceil((ty.min(1) - y0) / sy - eps), 0).astype(np.int64)
        j1 = np.minimum(np.floor((ty.max(1) - y0) / sy + eps), len(ys) - 1).astype(np.int64)
        ni = np.maximum(i1 - i0 + 1, 0); nj = np.maximum(j1 - j0 + 1, 0); cnt = ni * nj
        ti = np.repeat(np.arange(len(t)), cnt)
        k = np.arange(cnt.sum()) - np.repeat(np.cumsum(cnt) - cnt, cnt)
        gi = i0[ti] + k // nj[ti]; gj = j0[ti] + k % nj[ti]
        px, py = x0 + gi * sx, y0 + gj * sy
        A, B, C = t[ti, 0], t[ti, 1], t[ti, 2]
        det = (B[:, 1] - C[:, 1]) * (A[:, 0] - C[:, 0]) + (C[:, 0] - B[:, 0]) * (A[:, 1] - C[:, 1])
        ok = np.abs(det) > 1e-9
        det = np.where(ok, det, 1.0)
        l1 = ((B[:, 1] - C[:, 1]) * (px - C[:, 0]) + (C[:, 0] - B[:, 0]) * (py - C[:, 1])) / det
        l2 = ((C[:, 1] - A[:, 1]) * (px - C[:, 0]) + (A[:, 0] - C[:, 0]) * (py - C[:, 1])) / det
        l3 = 1.0 - l1 - l2
        hit = ok & (l1 >= -1e-7) & (l2 >= -1e-7) & (l3 >= -1e-7)
        z = l1 * A[:, 2] + l2 * B[:, 2] + l3 * C[:, 2]
        np.maximum.at(top, (gi[hit], gj[hit]), z[hit])
    return top


# -------------------------------------------------------------------------------------------------------- height cache
def read_vhcg(path: Path) -> dict:
    """maps/dota.vhcg, the map's height cache (little endian; docs/map-extract.md section 3).

    Header (128 bytes): char[4] "vhcg", uint32 version, header size, nx, ny (coarse cells), sub (subgrid side); float32
    cell size, min x, min y; the rest zero. Then nx * ny coarse records, y-major (cy * nx + cx), of float32 z, float32
    water z, uint8 sub flag; then one float32 [sub, sub] subgrid (y-major) per flagged record, in record order.
    """
    b = path.read_bytes()
    magic, _ver, hdr, nx, ny, sub = struct.unpack_from("<4s5I", b, 0)
    assert magic == b"vhcg", path
    cell, x0, y0 = struct.unpack_from("<3f", b, 24)
    rec = np.frombuffer(b, VHCG_CELL, nx * ny, hdr)
    flagged = rec["sub"] != 0
    off = hdr + nx * ny * VHCG_CELL.itemsize
    assert len(b) == off + int(flagged.sum()) * sub * sub * 4, f"{path}: size"
    index = np.full(nx * ny, -1, np.int64); index[flagged] = np.arange(int(flagged.sum()))
    return {"nx": nx, "ny": ny, "sub": sub, "cell": cell, "x0": x0, "y0": y0, "z": rec["z"], "index": index,
            "grids": np.frombuffer(b, "<f4", int(flagged.sum()) * sub * sub, off).reshape(-1, sub, sub)}


def vhcg_height(v: dict, x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """The height cache's ground z at world points (x, y): the coarse cell's z, or, when the cell has a subgrid, the
    bilinear interpolation of its sub x sub vertices spanning the cell."""
    fx, fy = (x - v["x0"]) / v["cell"], (y - v["y0"]) / v["cell"]
    cx, cy = np.clip(np.floor(fx).astype(np.int64), 0, v["nx"] - 1), np.clip(np.floor(fy).astype(np.int64), 0, v["ny"] - 1)
    k = v["index"][cy * v["nx"] + cx]
    z = v["z"][cy * v["nx"] + cx].astype(np.float64)
    m, n = k >= 0, v["sub"] - 1
    lx, ly = np.clip((fx[m] - cx[m]) * n, 0, n), np.clip((fy[m] - cy[m]) * n, 0, n)
    i, j = np.minimum(np.floor(lx).astype(np.int64), n - 1), np.minimum(np.floor(ly).astype(np.int64), n - 1)
    tx, ty, g = lx - i, ly - j, v["grids"][k[m]]
    r = np.arange(len(i))
    z[m] = ((g[r, j, i] * (1 - tx) + g[r, j, i + 1] * tx) * (1 - ty)
            + (g[r, j + 1, i] * (1 - tx) + g[r, j + 1, i + 1] * tx) * ty)
    return z


# ------------------------------------------------------------------------------------------------------------- outputs
def height_levels(z: np.ndarray, step: float, offset: float = LEVEL_OFFSET) -> np.ndarray:
    """The number of thresholds offset + step * i (i < NLEVELS) at or below z + Z_TOL (no ground: z 0)."""
    z = np.where(np.isfinite(z), z, 0.0) + Z_TOL
    return np.clip(np.floor((z - offset) / step) + 1, 0, NLEVELS).astype(np.uint8)


def cliff_edges(level: np.ndarray) -> np.ndarray:
    n = level.astype(np.int16)
    lower = np.zeros(n.shape, bool)
    lower[1:-1, 1:-1] = ((n[:-2, 1:-1] < n[1:-1, 1:-1]) | (n[2:, 1:-1] < n[1:-1, 1:-1])
                         | (n[1:-1, :-2] < n[1:-1, 1:-1]) | (n[1:-1, 2:] < n[1:-1, 1:-1]))
    return lower


def read_trm(path: Path) -> np.ndarray:
    """maps/dota.trm, the compiled tree list: 'trmp', version, header size, layer count, tree count; layer names; int32
    (x, y, layer) per tree."""
    d = path.read_bytes()
    magic, _ver, _hdr, _nlayer, n = struct.unpack_from("<4s4I", d, 0)
    assert magic == b"trmp", path
    return np.frombuffer(d[len(d) - 12 * n:], "<i4").reshape(n, 3)


def build(work: Path, out: Path) -> dict:
    raw, dec = work / "raw", work / "dec"
    out.mkdir(parents=True, exist_ok=True)
    gnv = (raw / "maps/dota.gnv").read_bytes()
    assert struct.unpack_from("<I", gnv, 0)[0] == 0xFADEBEAD and struct.unpack_from("<f", gnv, 4)[0] == CELL, "gnv cell size"

    lumps = {p.stem: read_lump(p) for p in (dec / ENTITIES).glob("*.vents")}
    ws = next(e for e in lumps["default_ents"] if e["classname"] == "worldspawn")
    lo = [float(v) for v in ws["_dotatilegrid_fogbounds_min"].strip('"').split()]
    hi = [float(v) for v in ws["_dotatilegrid_fogbounds_max"].strip('"').split()]
    step = float(ws["_dotatilegrid_stepheight"].strip('"'))
    assert lo[0] == lo[1] and hi[0] == hi[1] and hi[0] == -lo[0], "square grid centred on 0"
    o = lo[0]; n = int(round((hi[0] - lo[0]) / CELL))

    def cell(x, y):
        return min(max(math.floor((x - o) / CELL), 0), n - 1), min(max(math.floor((y - o) / CELL), 0), n - 1)

    order = child_lumps((dec / "default_ents.data.txt").read_text()) + ["default_ents"]
    trees = [(name, origin(e)) for name in order for e in lumps.get(name, []) if e["classname"] == "ent_dota_tree"]
    tree_cells = [cell(x, y) for _, (x, y, _) in trees]
    nodes = [origin(e) for e in lumps["default_ents"] if e["classname"] == "ent_fow_blocker_node"]
    runes = rune_spawners(lumps["default_ents"])

    meshes = load_glb(dec / "world_physics_physics.glb")  # VRF writes the collision meshes to this file
    tris = np.concatenate([t for _, layers, t in meshes if is_ground(layers)])
    centres = o + CELL / 2 + CELL * np.arange(n, dtype=np.float64)
    z = top_surface(tris, centres, centres)
    level = height_levels(z, step)
    grid = level.copy()
    grid[cliff_edges(level)] |= 0x20
    for x, y, _ in nodes:
        grid[cell(x, y)] |= 0x40
    for c in tree_cells:
        grid[c] |= 0x80
    grid.astype(np.uint8).tofile(out / "blocker_grid.bin")
    (out / "tree_bit_to_cell.json").write_text(json.dumps([{"bit": i, "gx": c[0], "gy": c[1]} for i, c in enumerate(tree_cells)]))
    (out / "runes.json").write_text(json.dumps(runes) + "\n")

    corners = o + CELL * np.arange(n, dtype=np.float64)
    py, px = np.meshgrid(corners, corners, indexing="ij")
    rows = np.clip(np.rint(vhcg_height(read_vhcg(raw / HEIGHTS), px, py)), -32768, 32767).astype(int)  # rows[gy][gx]
    (out / "ground.json").write_text(json.dumps({"origin": int(o), "step": CELL, "cells": n, "rows": rows.tolist()}, separators=(",", ":")))
    sz = top_surface(tris, corners, corners).T  # cross-check: the collision surface at the same points
    has = np.isfinite(sz); dz = np.abs(rows - np.where(has, np.rint(sz), 0))[has]

    trm = read_trm(raw / "maps/dota.trm")
    return {
        "grid": {"origin": o, "cells": n, "cell": CELL},
        "constants": {"level_offset": LEVEL_OFFSET, "z_tol": Z_TOL, "stepheight": step, "stepheight_from": "worldspawn _dotatilegrid_stepheight",
                      "nlevels": NLEVELS},
        "rules": RULES,
        "child_lumps": order[:-1],
        "trees": len(trees), "trees_per_lump": {k: sum(1 for t in trees if t[0] == k) for k in order},
        "trm_records": int(len(trm)),
        "trm_prefix_equal": int(sum(1 for (_, (x, y, _)), r in zip(trees, trm) if (x, y) == (r[0], r[1]))),
        "runes": runes,
        "fow_blocker_nodes": len(nodes), "fow_blocker_cells": int(((grid & 0x40) != 0).sum()),
        "meshes": [{"name": nm, "layers": ly, "triangles": int(len(t)), "used": is_ground(ly)} for nm, ly, t in meshes],
        "cells_without_surface": int((~np.isfinite(z)).sum()),
        "ground_vs_surface": {"points": int(has.sum()), "equal": int((dz == 0).sum()), "within_1": int((dz <= 1).sum()),
                              "within_16": int((dz <= 16).sum()), "max": int(dz.max())},
        "flags": {hex(k): int(v) for k, v in zip(*np.unique(grid & 0xe0, return_counts=True))},
    }


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--vpk", type=Path, required=True, help="game/dota/maps/dota.vpk")
    ap.add_argument("--vrf", required=True, help="the Source2Viewer-CLI executable (VRF 20.1 or newer)")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--work", type=Path, help="keep the unpacked files here (default: a temporary directory)")
    a = ap.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="map_extract_") as tmp:
        work = a.work or Path(tmp)
        unpack(a.vrf, a.vpk, work)
        meta = {"vpk_sha256": sha256(a.vpk), "vrf_version": vrf_version(a.vrf), **build(work, a.out)}
    (a.out / "meta.json").write_text(json.dumps(meta, indent=1) + "\n")
    json.dump({k: meta[k] for k in ("vpk_sha256", "vrf_version", "grid", "trees", "fow_blocker_cells", "ground_vs_surface")}, sys.stdout)
    print()


if __name__ == "__main__":
    main()
