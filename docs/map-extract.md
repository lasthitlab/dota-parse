# Extracting map inputs from `dota.vpk`

The two map-derived inputs described in [inputs.md](inputs.md) — the fog-of-war map tables (`$DOTAPARSE_FOW`) and the
ground-height grid (`$DOTAPARSE_GROUND`) — are **not** available in `SteamDatabase/GameTracking-Dota2` (which only
tracks text/KV/schema diffs, not binary map VPKs). They must be extracted from the `game/dota/maps/dota.vpk` matching
the server build of the replays you parse.

## Prerequisites

- **Map archive**: `<Dota2>/game/dota/maps/dota.vpk`
- **Source 2 extractor**: [`Source2Viewer-CLI`](https://github.com/ValveResourceFormat/ValveResourceFormat) (to
  decompile `.vents_c` / `.vwrld_c` / `.vphys_c`, dump `.gnv`, and export glTF 2.0)
- **Python packages**: `numpy` (plus `trimesh` for glTF raycasting, `vpk` for raw binary extraction)

Relevant files inside `dota.vpk`:

| Internal path | Contents |
|---|---|
| `maps/dota/world.vwrld_c`, `maps/dota/world_physics.vphys_c` | Compiled world geometry and physics collision meshes |
| `maps/dota.vhcg` | Valve Height Cache Grid (ground height trace acceleration structure) |
| `maps/dota.gnv` | 64-unit GridNav (walkability, blockers, height layers) |
| `maps/dota/entities/default_ents.vents_c` | Compiled map entity lump (`ent_dota_tree`, `ent_fow_blocker_node`, etc.) |
| `maps/dota.trm` | Static map terrain/tree auxiliary binary |

---

## 1. Ground-height grid (`$DOTAPARSE_GROUND`)

Target format ([inputs.md](inputs.md#2-the-ground-height-grid)):

```json
{"origin": -9472, "step": 64, "cells": 296, "rows": [[h, ...], ...]}
```

`rows[gy][gx]` is the integer ground `Z` height at world `(origin + gx * step, origin + gy * step)`.

### Extraction from `dota.vpk`

1. **Export terrain geometry to glTF and raycast downwards (recommended offline method)**:
   ```bash
   Source2Viewer-CLI -i /path/to/game/dota/maps/dota.vpk \
     --vpk_filepath "maps/dota/world.vwrld_c" \
     -o out/world.gltf --gltf_export_format gltf
   ```
   (Or export `maps/dota/world_physics.vphys_c` for collision geometry.)
   Load the terrain mesh in Python (e.g. `trimesh`), filter out non-ground geometry (foliage/props/triggers), and cast
   vertical rays from `(origin + gx * step, origin + gy * step, +4096)` along `(0, 0, -1)` for every `(gx, gy)` in
   `[0, cells)`, rounding each hit's `Z` to `int`.

2. **Alternative — parse `maps/dota.vhcg` directly**:
   Extract `maps/dota.vhcg` from `dota.vpk`, decode its Source 2 compiled resource / KV3 height grid block, and
   resample onto `(origin, step, cells)`.

3. **Validation**: Compare sampled heights at known landmarks (river, mid high ground, tier-1 towers) against the
   in-game Bot API `GetGroundHeight(Vector(x, y, 0))`.

---

## 2. Fog-of-war map tables (`$DOTAPARSE_FOW`)

`scripts/fow_pack.py` packs only **two** map-derived files into a `FOW2` binary (`~117 KB`). The per-offset
shadow-casting tables are map-independent and computed analytically inside `RuneFog.java` at startup.

### 2.1 `tree_bit_to_cell.json`

Format: `[{"bit": int, "gx": int, "gy": int}, ...]`.

1. Decompile the default entity lump from `dota.vpk`:
   ```bash
   Source2Viewer-CLI -i /path/to/game/dota/maps/dota.vpk \
     --vpk_filepath "maps/dota/entities/default_ents.vents_c" \
     -d -o out/default_ents.ents
   ```
2. Extract all `classname == "ent_dota_tree"` entities, recording their tree index (`bit` in
   `CDOTA_DataRadiant.m_bWorldTreeState`) and world `(x, y)` origin.
3. Convert world coordinates to the 296 x 296 grid (`origin = -9472`, `step = 64`, matching `RuneFog.cell`):
   ```python
   gx = math.floor((x + 9472.0) / 64.0)
   gy = math.floor((y + 9472.0) / 64.0)
   ```
4. **Validation**: Verify against a replay with a cut tree (Tango / Quelling Blade) that the flipped bit in
   `m_bWorldTreeState` maps to the cut tree's `(gx, gy)`.

### 2.2 `blocker_grid.bin`

Format: `uint8[296 * 296]`, x-major (`index = gx * 296 + gy`), 64-unit cells over `[-9472, 9472]`:

- `0x1f` (low 5 bits): discrete height level (`0..31`, 128-unit terrain steps)
- `0x80`: static tree cell (cleared dynamically when its `m_bWorldTreeState` bit is `0`)
- `0x40`: blocker active when `ch <= vh` (same/lower elevation blockers, e.g. cliff walls / FoW blocker nodes)
- `0x20`: blocker active when `ch > vh` (higher elevation terrain blocking vision from low ground)

Construction from `dota.vpk`:
1. Quantize the ground height at each 64-unit cell `(gx, gy)` into 5-bit elevation levels (`0x1f`).
2. Set `0x80` on every `(gx, gy)` listed in `tree_bit_to_cell.json`.
3. Parse `maps/dota.gnv` (via `Source2Viewer-CLI`) and `default_ents.vents_c` (`ent_fow_blocker_node` and cliff /
   high-ground transitions) to populate `0x40` and `0x20`.

### 2.3 Packing

Put `blocker_grid.bin` and `tree_bit_to_cell.json` in `TABLES_DIR` and pack them:

```bash
python scripts/fow_pack.py TABLES_DIR inputs/fow.bin
export DOTAPARSE_FOW=inputs/fow.bin
```

If rune sight (`q` lines) is not needed, pass `-Ddotaparse.runefog=0` to the JVM parser to skip fog tables completely
([inputs.md](inputs.md#without-the-tables)).
