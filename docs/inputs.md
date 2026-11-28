# Required inputs

Two inputs describe the game's map: the fog-of-war tables and the ground-height grid. This repository does not ship
them and includes no tool to produce them. You supply them, and they must match the map of the game version your
replays were recorded on. A table from another map version gives wrong rune sight or wrong ground inputs without any
error.

Everything else the builder reads comes from dotabc (section 3).

Contents

1. [The fog-of-war tables](#1-the-fog-of-war-tables)
2. [The ground-height grid](#2-the-ground-height-grid)
3. [Tables from dotabc](#3-tables-from-dotabc)

---

## 1. The fog-of-war tables

The parser's rune-sight model ([rune-sight.md](rune-sight.md)) needs the map's vision grid. It comes as four files,
which `scripts/fow_pack.py` packs into one file:

```bash
python scripts/fow_pack.py TABLES_DIR OUT.bin
```

The parser reads `OUT.bin` through `-Ddotaparse.fow=OUT.bin`. `dotaparse.parse.Parser` and `scripts/parse.py` pass it
from `--fow` or `$DOTAPARSE_FOW`.

### The four source files (TABLES_DIR)

| file | format |
|---|---|
| `blocker_grid.bin` | uint8 `[296 * 296]`, x-major: one byte per 64-unit cell. Bit `0x80` a tree, `0x40` and `0x20` two blocker kinds, `0x1f` (the low 5 bits) the height level. `fow_pack.py` asserts the 296 x 296 size. |
| `tree_bit_to_cell.json` | `[{"bit", "gx", "gy"}]`: the grid cell of each bit of the replay's tree-state words |
| `fow_precomputed_cells.bin` | `[701 * 701]` records, one per cell offset `(dx, dy)` from a viewer at the centre `(350, 350)`. Each record is int32 `ang`, `a0`, `a1`; float32 `base`; int32 `b0`, `b1`; float32 `baseb` (little endian). |
| `fow_angle_lut.bin` | float64 angles that the records' angle indices point into |

In a record:

- `ang` is the angle index of the offset cell seen from the viewer. -1 means no angle, and such a cell is visible
  when in range.
- `(a0, a1)` and `(b0, b1)` are the ends of the occluder interval the cell casts in each of two cases, as angle
  indices.
- `base` and `baseb` are the intervals' base distances.

[rune-sight.md](rune-sight.md#3-the-fog-model) says which case applies.

### The packed file

`fow_pack.py` crops the records to +-80 cells around the viewer, which covers vision radii up to 64 x 80 = 5120 units.
It also renumbers the angle indices into the angles actually used. Together these shrink the file about tenfold.

The layout is little endian:

| part | content |
|---|---|
| magic | `b"FOW1"` |
| header | int32 `N` (296), `CROP` (80), `NTREE`, `NANG` |
| blocker grid | uint8 `[N * N]` |
| trees | int32 `[NTREE, 3]`: (bit, gx, gy) |
| angles | float64 `[NANG]` |
| records | `(2 CROP + 1)^2` records, in `(dx + CROP) * (2 CROP + 1) + dy + CROP` order. Each record is int32 `ang`, `a0`, `a1`, `b0`, `b1` (indices into the angles, -1 none), then float32 `base`, `baseb`. |

The grid's cells are 64 world units. With the default `-Ddotaparse.fowhalf=9472` the grid spans world -9472 to 9472
on both axes (296 x 64 = 18944).

### Without the tables

Running the parser with `-Ddotaparse.runefog=0` turns rune sight off. No fog tables are read and the items sidecars
have no `q` lines. `dotaparse.parse.Parser` (and so `scripts/parse.py`) always requires the tables, so to parse without
them run the JVM directly ([raw-format.md](raw-format.md#6-the-parser-process)).

The rest of the pipeline still runs on such files. The build checks nothing about `q` lines and raises no error, but
without them no team ever has sight of a spot, so the rune-spot rows' `rst rty rsn` change only through rune spawns
(the rules in [rune-sight.md](rune-sight.md#2-the-spot-records)):

- every record starts missing;
- a water rune's spawn makes both records available with type water;
- a later power rune's spawn makes both unknown.

A record never becomes available through sight, and a pickup never marks it missing. Rune-pickup labels still work,
because they use the runes' `u` lines. Data built this way does not reproduce what a bot reads from the game, and it
differs from data built with sight.

## 2. The ground-height grid

The build samples the terrain height around our hero at 32 points (16 directions x radii 200 and 400) for the
ground-ring inputs: `ground.parquet` `g0..g31` in the lane frame and, in the whole-game build, `w0..w31` in world axes
([built-tables.md](built-tables.md#4-groundparquet)). The grid is a JSON file named by `$DOTAPARSE_GROUND`:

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
  the grid reads the edge, so the grid must cover everywhere the POV heroes go, which in these games is the mid lane
  and its surroundings. Heights are clipped to the int16 range.
- **Checks.** `dotaparse.obs.ground_grid` reads the file once per process. It raises `RuntimeError` when
  `DOTAPARSE_GROUND` is unset, and `ValueError` when `rows` is not `cells` rows of `cells` values each.

## 3. Tables from dotabc

These come with the dependencies; you do not supply them.

| what | where | used for |
|---|---|---|
| Ability vocabulary | dotabc `tables/vocab/abilities.json` | `abil.parquet` / `casts.parquet` / `vecs.parquet` `ab` (index + 1, 0 unknown) |
| Item ids | dotabc `vocab.item_ids()` (`tables/vocab/items.json`) | `items.parquet`, `item_labels.parquet`, `casts.parquet` `iid` (sorted names from 1, 0 unknown) |
| Modifier vocabulary | dotabc `tables/vocab/modifiers.json` (`names` and the `own` subset) | `mods.parquet` `mod`, and which modifiers are shown on our hero only |
| Vocabulary hash | dotabc `vocab.vocab_hash()` | `vocab.json`, `meta.json` `input.vocab` |
| Cast points and behaviour | dotabc `tables/builds/<STATIC_BUILD>/cast_points.json` | `casts.parquet` `beh`, vector-cast detection, datacheck's cast measurements |
| Hero table | dotabc `tables/builds/<STATIC_BUILD>/units.json` (`heroes`, column 0 `ranged`) | Whether a hero attacks at range, for the cleaning rules' swing targets |
| Attack values | dotabc `tables/builds/<KV_BUILD[set]>/units.json` (`heroes`; `units` rows `melee`, `ranged`, `siege`), columns `attack_point`, `projectile_speed`, `ranged` | `units.parquet` `apt` and `proj` of heroes and lane creeps (`dotaparse.vocab.unit_attack`) |
| Layout constants | dotabc `consts` | `dotaparse.consts` must equal them (checked by `tests/test_consts.py`) |

The dotabc commit is pinned in `pyproject.toml`.

Each game uses the tables of its own build's KV set (`dotaparse.vocab.kv_set`, the same rule as `meta.json`
`ep_meta`): set A, builds 6980-6993, reads `tables/builds/6987`; set B, builds 6995-6997, reads `tables/builds/6997`.
The build reads the game's build from its manifest record (`build`) and raises without one. dotabc's
`tables/SOURCES.md` names the GameTracking-Dota2 commit each of those tables was generated from.

Of the per-build KV values the build writes only the attack values a replay does not network: a hero's or lane creep's
attack point (`apt`, the KV `AttackAnimationPoint` x 1000) and projectile speed (`proj`, 0 for a melee unit). A hero is
looked up by its KV name (`CDOTA_Unit_Hero_KeeperOfTheLight` -> `keeper_of_the_light`). Damage, base attack time,
range and creep armor come from the replay (the lane file's `s` lines). The other KV values are not written by this
package: the conversion records only each game's KV set name (`meta.json` `ep_meta`), and dotabc applies them at load
time.
