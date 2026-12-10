# Required inputs

Two inputs describe the game's map: the fog-of-war map file and the ground-height grid. `scripts/map_extract.py` of
[dota-tables](https://github.com/lasthitlab/dota-tables) extracts both from the game's map archive, `game/dota/maps/dota.vpk`
([map-extract.md](https://github.com/lasthitlab/dota-tables/blob/main/docs/map-extract.md)), and dota-tables ships them, under `dotatables/`, for the maps
of the supported builds:

| builds | directory | files |
|---|---|---|
| 6980-6993, 6995-6999, 7001-7005 (the 7.42 2394-tree map: `dota.vpk` sha256 `7fc24ff13fcbe684...`; 6980-6986 and 7001-7005 by replay tree-bit evidence) | `dotatables/maps/7fc24ff13fcbe684/` | `fow.bin.gz` (the packed fog map file, gzip), `ground.json.gz` (the ground grid, gzip), `meta.json` (the extraction's record) |
| 7006-7011 (the 7.42a Dark Carnival 2396-tree map: `dota.vpk` sha256 `bb596a9cfe0ccd13...`, bit 348+ shifted) | `dotatables/maps/bb596a9cfe0ccd13/` | `fow.bin.gz`, `ground.json.gz`, `meta.json` |

`dotaparse.maps` picks the directory by the game build, the way `dotaparse.vocab.kv_set` picks a KV set: the parser
by the build in each replay's header (`scripts/parse.py`; `dotaparse.parse.Parser(build=...)`), the build by each
manifest record's `build`. `$DOTAPARSE_FOW` and `$DOTAPARSE_GROUND`, when set, override the shipped files for every
build. The data must match the map of the game version the replays were recorded on: data of another map version
gives wrong rune sight or wrong ground inputs without any error. A build no shipped map covers raises `ValueError`
unless both variables are set. See [updating-builds.md](updating-builds.md) for how to add a new Dota 2 build.

Everything else the builder reads comes from dota-tables (section 3).

Contents

1. [The fog-of-war map file](#1-the-fog-of-war-map-file)
2. [The ground-height grid](#2-the-ground-height-grid)
3. [Tables from dota-tables](#3-tables-from-dota-tables)

---

## 1. The fog-of-war map file

The parser's rune-sight model ([rune-sight.md](rune-sight.md)) needs the map's vision grid and its rune spawners. They come as three map files
(dota-tables' `scripts/map_extract.py` output), which its `scripts/fow_pack.py` packs into one file:

```bash
python scripts/fow_pack.py TABLES_DIR OUT.bin         # in a dota-tables checkout
gzip -n -9 OUT.bin                                  # optional: the parser reads OUT.bin.gz as well
```

The parser reads the file through `-Ddotaparse.fow=FILE`, gzip-compressed when the name ends `.gz`.
`dotaparse.parse.Parser` and `scripts/parse.py` pass `--fow`, else `$DOTAPARSE_FOW`, else the shipped `fow.bin.gz` of
the replay's map.

### The three source files (TABLES_DIR)

| file | format |
|---|---|
| `blocker_grid.bin` | uint8 `[296 * 296]`, x-major: one byte per 64-unit cell. Bit `0x80` a tree, `0x40` and `0x20` two blocker kinds, `0x1f` (the low 5 bits) the height level. `fow_pack.py` asserts the 296 x 296 size. |
| `tree_bit_to_cell.json` | `[{"bit", "gx", "gy"}]`: the grid cell of each bit of the replay's tree-state words |
| `runes.json` | `{"power": [top, bottom], "bounty": [top, bottom]}`: the origins `[x, y, z]` of the map's `dota_item_rune_spawner_powerup` and `dota_item_rune_spawner_bounty` entities |

The per-offset shadow-casting tables (angles and occluder intervals for offsets within +-80 cells, covering vision radii
up to 64 x 80 = 5120 units) are map-independent and are computed analytically inside `RuneFog.java` at JVM startup.

### The packed file

The layout is little endian:

| part | content |
|---|---|
| magic | `b"FOW3"` |
| header | int32 `N` (296), `NTREE` |
| blocker grid | uint8 `[N * N]` |
| trees | int32 `[NTREE, 3]`: (bit, gx, gy) |
| rune spawners | int32 `NSPOT` (4), then float64 `[NSPOT, 3]` (x, y, z): the power spots top and bottom (`RUNE_POWERUP_1`, `_2`), then the bounty spots top and bottom |

The grid's cells are 64 world units, centred on the origin: the 296 x 296 grid spans world -9472 to 9472 on both axes
(296 x 64 = 18944).

The parser takes the power spots (their areas and the rune association) and the bounty spots (association only) from
this file, and the build reads the same file (`dotaparse.maps.rune_spots`) for the spot rows' place: `wx wy` and `z`
are the spawner's x, y and z rounded (the 7.42 map: (-1640, 1112, 41) and (1180, -1216, 57)).

## 2. The ground-height grid

The build samples the terrain height around our hero at 32 points (16 directions x radii 200 and 400) for the
ground-ring inputs: `ground.parquet` `g0..g31` in the lane frame and, in the whole-game build, `w0..w31` in world axes
([built-tables.md](built-tables.md#4-groundparquet)). The grid is a JSON file (gzip-compressed when its name ends
`.gz`): the shipped `ground.json.gz` of the game's map, or the file `$DOTAPARSE_GROUND` names:

```
{"origin": ORIGIN, "step": STEP, "cells": N, "rows": [[h, h, ...], ...]}     N rows of N integer heights
```

| key | type | meaning |
|---|---|---|
| `origin` | int | The world coordinate of cell 0, on both axes |
| `step` | int | The cell size in world units |
| `cells` | int | The grid's side: `rows` is `cells x cells` |
| `rows` | list of lists of int | `rows[gy][gx]` is the height at world `(origin + gx * step, origin + gy * step)` |

- **Lookup.** A sample reads the nearest cell, `round((world - origin) / step)`, clipped to the grid. A point outside
  the grid reads the edge, so the grid must cover everywhere the POV heroes go. Heights are clipped to the int16 range.
- **The shipped grid** covers the whole map: origin -9472, step 64, 296 x 296 points (the fog grid's cell corners),
  each sampled from the map's height cache `maps/dota.vhcg`
  ([map-extract.md](https://github.com/lasthitlab/dota-tables/blob/main/docs/map-extract.md#3-the-grid-the-collision-surface-and-the-height-cache)). Near the grid's edge,
  where the map has no ground, it holds -16384.
- **Checks.** `dotaparse.obs.ground_grid` reads each file once per process. It raises `ValueError` when `rows` is not
  `cells` rows of `cells` values each.

## 3. Tables from dota-tables

These come with the dependencies; you do not supply them.

| what | where | used for |
|---|---|---|
| Ability vocabulary | dota-tables `dotatables/tables/vocab/abilities.json` | `abil.parquet` / `orders.parquet` / `vecs.parquet` `ab` (index + 1, 0 unknown) |
| Item ids | dota-tables `dotatables/tables/vocab/items.json` (`dotaparse.vocab.load_ids`) | `items.parquet`, `item_labels.parquet`, `orders.parquet` `iid` (sorted names from 1, 0 unknown) |
| Modifier vocabulary | dota-tables `dotatables/tables/vocab/modifiers.json` (`names` and the `own` subset) | `mods_inst.parquet` `mod`, and which modifiers are shown on our hero only |
| Vocabulary hash | `dotatables.vocab.vocab_hash()` | `vocab.json`, `meta.json` `input.vocab` |
| Cast points and behaviour | dota-tables `dotatables/tables/builds/<KV_BUILD[set]>/cast_points.json` | `orders.parquet` `beh`, vector-cast detection, datacheck's cast measurements |
| Hero table | dota-tables `dotatables/tables/builds/<KV_BUILD[set]>/units.json` (`heroes`, column 0 `ranged`) | Whether a hero attacks at range, for swings.parquet's targets (`how`) |
| Game values | dota-tables `dotatables/tables/builds/<KV_BUILD[set]>/game.json` (`towers`, `melee`, `range_bonus`) | `units.parquet` towers' `max` and attack stats, `rngb`; `attacks.parquet`'s melee radius and reach |
| Attack values | dota-tables `dotatables/tables/builds/<KV_BUILD[set]>/units.json` (`heroes`; `units` rows `melee`, `ranged`, `siege`), columns `attack_point`, `projectile_speed`, `ranged` | `units.parquet` `apt` and `proj` of heroes and lane creeps (`dotaparse.vocab.unit_attack`) |
| Shared constants | `dotatables.vocab` | imported as they are (`ATTACK_ACTS`, `BEH`, `hero_key`, ...: `dotaparse.vocab` re-exports them) |

The dota-tables commit is pinned in `pyproject.toml`.

Each game uses the tables of its own build's KV set (`dotaparse.vocab.kv_set`, the same rule as `meta.json`
`ep_meta`): set A, builds 6980-6993, reads `tables/builds/6987`; set B, builds 6995-6999, reads `tables/builds/6997`; set C, builds 7001-7011, reads `tables/builds/7010`.
The build reads the game's build from its manifest record (`build`) and raises without one. dota-tables'
`dotatables/tables/SOURCES.md` names the GameTracking-Dota2 commit each of those tables was generated from.

Of the per-build KV values the build writes only the attack values a replay does not network: a hero's or lane creep's
attack point (`apt`, the KV `AttackAnimationPoint` x 1000) and projectile speed (`proj`, 0 for a melee unit). A hero is
looked up by its KV name (`CDOTA_Unit_Hero_KeeperOfTheLight` -> `keeper_of_the_light`). Damage, base attack time,
range and creep armor come from the replay (the lane file's `s` lines). The other KV values are not written by this
package: the Track Store records only each game's KV set name (`meta.json` `ep_meta`), and dotabc applies them at load
time.
