# Extracting the map data from `dota.vpk`

`scripts/map_extract.py` builds the two map-derived inputs ([inputs.md](inputs.md)) from the game's map archive,
`game/dota/maps/dota.vpk`: the fog-of-war map files (packed by `scripts/fow_pack.py` into the parser's fog file) and the
ground-height grid. Every value comes from a file in the archive by the rules below, except the level offset
(section 4), a constant the archive does not store. `maps/<id>/` ships the result for the supported builds.

Contents

1. [Running it](#1-running-it)
2. [The files it reads](#2-the-files-it-reads)
3. [The grid, the collision surface and the height cache](#3-the-grid-the-collision-surface-and-the-height-cache)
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
| `maps/dota/world_physics.vmdl_c` | The world's collision meshes, exported by VRF to glTF (`.glb`) with each mesh's interaction layers: the height levels |
| `maps/dota.vhcg` | The height cache: the ground-height grid (section 3) |
| `maps/dota.gnv` | The GridNav: only its cell size, checked to be 64 |
| `maps/dota.trm` | The compiled tree list: a cross-check of the tree order (section 5) |

## 3. The grid, the collision surface and the height cache

- **Grid.** `worldspawn`'s `_dotatilegrid_fogbounds_min` and `_max` give the bounds, -9472 to 9472 on both axes. The
  cells are the GridNav's 64 units, so the grid is 296 x 296. Cell `(gx, gy)` spans `[-9472 + 64 gx, -9472 + 64 (gx +
  1))` on x, and the same on y; its centre is 32 further.
- **Collision surface** (the height levels, section 4). The surface `z` at a point is that of the highest
  upward-facing triangle the vertical line through the point meets, among the collision meshes of the plain world (no
  interaction layer) and of the npcclip / playerclip layers. The water and window meshes are left out. The clip mesh
  decides a few interior cells (a clip volume above the terrain). A point no mesh covers gets `z = 0`: on the 7.42 map
  3316 of the 87616 cell centres, all within 23 cells (1472 units) of the grid's edge.
- **Height cache** (the ground-height grid). `maps/dota.vhcg` is a grid of ground heights over the map; `ground.json`
  samples it (below).

### The height cache file

Little endian:

| part | content |
|---|---|
| header (128 bytes) | `char[4]` `"vhcg"`; `uint32` version (1), header size (128), `nx`, `ny` (coarse cells per axis), `sub` (subgrid side, 5); `float32` cell size (128), `min_x`, `min_y` (the world position of coarse cell 0's corner); zero to the header's end |
| coarse records | `nx * ny` records of 9 bytes, y-major (record `cy * nx + cx`): `float32` z, `float32` water z (-16384 without water), `uint8` subgrid flag |
| subgrids | one `float32 [sub, sub]` block, y-major (`[sy][sx]`), per flagged record, in record order: the heights at the `sub x sub` points that divide the cell evenly, its corners included |

The file's size is exactly `128 + 9 nx ny + 4 sub^2 f` bytes, `f` the flagged records. Both maps at hand have `nx`
165, `ny` 938, cell 128, `min_x` -10752, `min_y` -109440.

The ground height at a world point `(x, y)`:

- the coarse cell `cx = floor((x - min_x) / cell)`, `cy = floor((y - min_y) / cell)`, clamped into the grid;
- without a subgrid, its z;
- with one, the bilinear interpolation of the subgrid at `((x - min_x) / cell - cx) * (sub - 1)` and the same on y.

`ground.json` rounds that to the nearest integer. The cache holds -16384 where there is no ground: on the 7.42 map
5542 of the grid's 87616 points, all within 27 cells of its edge.

- **The two sources.** At the grid points both cover, the height cache and the collision surface (rounded) are equal at
  88 % of the points and within 1 unit at 93 % (`meta.json` `ground_vs_surface`). Their height levels are the same on
  every cell at least 40 cells (2560 units) from the grid's edge, on both maps at hand; they differ only within 28 cells
  of the edge, where the map has no ground. The levels use the collision surface; `scripts/map_extract.py` keeps the
  surface only for them and as this cross-check.

## 4. The blocker grid

`blocker_grid.bin` holds one byte per cell, x-major (index `gx * 296 + gy`):

| bits | rule |
|---|---|
| `0x1f` height level | The collision surface's `z` at the cell centre (section 3), as the count of thresholds `96 + 128 i` (`i` 0..30) at or below `z + 0.01`. The step 128 is `worldspawn`'s `_dotatilegrid_stepheight`. |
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
| `runes.json` | `{"power": [top, bottom], "bounty": [top, bottom]}`: the origins `[x, y, z]` of the parent lump's `dota_item_rune_spawner_powerup` and `dota_item_rune_spawner_bounty` entities, each kind ordered by its `runeposition` key (`top`, then `bot`); one of each is required |
| `ground.json` | `{"origin": -9472, "step": 64, "cells": 296, "rows": ...}`: `rows[gy][gx]` is the height cache's ground height, rounded to an integer, at the cell corner `(-9472 + 64 gx, -9472 + 64 gy)` (section 3; [inputs.md](inputs.md#2-the-ground-height-grid)) |
| `meta.json` | The archive's sha256, the VRF version, the grid, the constants (level offset 96, tolerance 0.01, the step height and where it comes from), the rules as text, and counts: trees per lump, `.trm` agreement, blocker nodes and cells, the meshes and which are used, cells without collision surface, the height cache vs the surface at the ground grid's points, the flag histogram, the rune spawners |

`python scripts/fow_pack.py OUT FOW.bin` packs `blocker_grid.bin`, `tree_bit_to_cell.json` and `runes.json` into the parser's fog file ([inputs.md](inputs.md)).

## 7. The shipped map data

`maps/<id>/`, `<id>` the first 16 hex digits of the archive's sha256, holds:

| file | made from |
|---|---|
| `fow.bin.gz` | `fow_pack.py` of `blocker_grid.bin`, `tree_bit_to_cell.json` and `runes.json`, then `gzip -n -9` |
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
