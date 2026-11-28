# Extracting the map data from `dota.vpk`

`scripts/map_extract.py` builds the two map-derived inputs ([inputs.md](inputs.md)) from the game's map archive,
`game/dota/maps/dota.vpk`: the fog-of-war map files (packed by `scripts/fow_pack.py` into the parser's fog file) and the
ground-height grid. Every value comes from a file in the archive by the rules below, except the level offset
(section 4), a constant the archive does not store. `maps/<id>/` ships the result for the supported builds.

Contents

1. [Running it](#1-running-it)
2. [The files it reads](#2-the-files-it-reads)
3. [The grid and the ground surface](#3-the-grid-and-the-ground-surface)
4. [The blocker grid](#4-the-blocker-grid)
5. [The tree bits](#5-the-tree-bits)
6. [The outputs](#6-the-outputs)
7. [The shipped map data](#7-the-shipped-map-data)

---

## 1. Running it

```bash
python scripts/map_extract.py --vpk GAME/game/dota/maps/dota.vpk --vrf Source2Viewer-CLI --out OUT [--work DIR]
```

- `--vrf` is the [Source2Viewer-CLI](https://github.com/ValveResourceFormat/ValveResourceFormat) executable
  (ValveResourceFormat, VRF, MIT licence), an external tool you install. The maps of builds 6987 and later need VRF 20.1
  or newer: older versions fail on their entity lumps and physics model. The shipped data was extracted with VRF 20.1
  (20.1.7467+9e2e6c7f).
- `--work` keeps the unpacked and decompiled files (about 50 MB); by default they go to a temporary directory.
- Python needs only numpy.

## 2. The files it reads

VRF unpacks these from the archive and decompiles the compiled ones:

| file | what is read |
|---|---|
| `maps/dota/entities/default_ents.vents_c` | The entity lump: `worldspawn` (the fog grid bounds and the height step), `ent_dota_tree`, `ent_fow_blocker_node`; its `DATA` block's `m_childLumps` list |
| `maps/dota/entities/world_layer_*.vents_c` | The child entity lumps; the `*_base` layers hold more `ent_dota_tree` entities |
| `maps/dota/world_physics.vmdl_c` | The world's collision meshes, exported by VRF to glTF (`.glb`) with each mesh's interaction layers |
| `maps/dota.gnv` | The GridNav: only its cell size, checked to be 64 |
| `maps/dota.trm` | The compiled tree list: a cross-check of the tree order (section 5) |

## 3. The grid and the ground surface

- **Grid.** `worldspawn`'s `_dotatilegrid_fogbounds_min` and `_max` give the bounds, -9472 to 9472 on both axes. The
  cells are the GridNav's 64 units, so the grid is 296 x 296. Cell `(gx, gy)` spans `[-9472 + 64 gx, -9472 + 64 (gx +
  1))` on x, and the same on y; its centre is 32 further.
- **Ground surface.** The ground height `z` at a point is that of the highest upward-facing triangle the vertical line
  through the point meets, among the collision meshes of the plain world (no interaction layer) and of the npcclip /
  playerclip layers. The water and window meshes are left out. The clip mesh decides a few interior cells (a clip
  volume above the terrain). A point no mesh covers gets `z = 0`: on the 7.42 map 3316 of the 87616 cell centres, all
  within 23 cells (1472 units) of the grid's edge.

## 4. The blocker grid

`blocker_grid.bin` holds one byte per cell, x-major (index `gx * 296 + gy`):

| bits | rule |
|---|---|
| `0x1f` height level | The ground `z` at the cell centre, as the count of thresholds `96 + 128 i` (`i` 0..30) at or below `z + 0.01`. The step 128 is `worldspawn`'s `_dotatilegrid_stepheight`. |
| `0x20` cliff edge | A cell not on the grid's outer ring with a 4-neighbour (not diagonal) of strictly lower level |
| `0x40` fog blocker | Every cell holding an `ent_fow_blocker_node` origin, the cell index clamped into the grid (a few nodes lie just outside it) |
| `0x80` tree | Every cell holding an `ent_dota_tree` origin |

- **Level offset 96.** The first threshold sits 3/4 of a step above 0, so a surface modelled at 96 is level 1. The
  archive does not store this value.
- **Tolerance 0.01.** The mesh vertices are float32, so a flat surface modelled exactly on a threshold can come out a
  little below it (95.9996 for 96). Adding 0.01 to `z` puts such a surface on its threshold.

## 5. The tree bits

A replay networks the trees' state as bits (`m_bWorldTreeState`). Bit `k` is the `k`-th `ent_dota_tree` entity in this
order: first the child lumps, in the order of the parent lump's `m_childLumps` list, each lump in file order, then the
parent lump (`default_ents`) in file order. `tree_bit_to_cell.json` gives each bit's cell. `maps/dota.trm` lists the
trees in the same order. `meta.json` records how many of its records match: all 2394 trees of the 7.42 map, with 9
more records at the file's end that are no tree entity.

## 6. The outputs

| file | content |
|---|---|
| `blocker_grid.bin` | uint8 `[296 * 296]` (section 4) |
| `tree_bit_to_cell.json` | `[{"bit", "gx", "gy"}]` (section 5) |
| `ground.json` | `{"origin": -9472, "step": 64, "cells": 296, "rows": ...}`: `rows[gy][gx]` is the ground `z`, rounded to an integer, at the cell corner `(-9472 + 64 gx, -9472 + 64 gy)`, 0 where no mesh covers it ([inputs.md](inputs.md#2-the-ground-height-grid)) |
| `meta.json` | The archive's sha256, the VRF version, the grid, the constants (level offset 96, tolerance 0.01, the step height and where it comes from), the rules as text, and counts: trees per lump, `.trm` agreement, blocker nodes and cells, the meshes and which are used, cells without ground, the flag histogram |

`python scripts/fow_pack.py OUT FOW.bin` packs the first two into the parser's fog file ([inputs.md](inputs.md)).

## 7. The shipped map data

`maps/<id>/`, `<id>` the first 16 hex digits of the archive's sha256, holds:

| file | made from |
|---|---|
| `fow.bin.gz` | `fow_pack.py` of `blocker_grid.bin` and `tree_bit_to_cell.json`, then `gzip -n -9` |
| `ground.json.gz` | `ground.json`, `gzip -n -9` |
| `meta.json` | `meta.json` |

`dotaparse.maps.MAPS` maps the game builds to `<id>`:

| builds | archive sha256 | directory |
|---|---|---|
| 6980-6993, 6995-6997 | `7fc24ff13fcbe6840e5b9d76beb23f681368ecd2aa8b32a1e31e3cda959bd304` | `maps/7fc24ff13fcbe684/` |

The archive was read from builds 6987 and 6997 (the same sha256). Builds 6980-6986 were not available as archives; their
replays show the same map. Checked on one replay of build 6984 and three of 6986 against three of 6992:

| check | 6984 / 6986 replays | 6992 replays |
|---|---|---|
| standing tree bits at the first tree-state line, of bits 0-2393 (this map has 2394 trees; the older map 2475) | 2393 / 2355-2392 (no bit 2394-2474 set) | 2393-2394 |
| cut trees within 400 units of a hero at the cut, at this map's tree cells / at the older map's | 82 % / 5 %; 38-55 % / 4-8 % | 28-95 % / 0-3 % |
| unit heights (vision lines' z) within 8 units of this map's ground grid / of the older map's (mid box) | 97 % / 74 %; 93-97 % / 72-78 % | 91-97 % / 70-74 % |

To add a map, extract it, pack and compress its files into `maps/<id>/`, and add its builds to `MAPS`.
