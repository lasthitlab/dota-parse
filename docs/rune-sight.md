# Rune sight

The bot scripting API gives each team a record of each rune spot: `GetRuneStatus`, `GetRuneType` and
`GetRuneTimeSinceSeen` on `RUNE_POWERUP_1` and `RUNE_POWERUP_2`. A replay records none of these. It records the runes
themselves (their spawns, types, positions and ends) and everything that gives vision. dota-parse rebuilds each team's
records in two stages:

1. **Sight (Java, `RuneFog`).** A fog-of-war model computes, at every fog frame, whether each team sees each power
   spot's area and each rune's point. The parser writes the result as the items sidecar's `q` lines.
2. **Records (Python, `dotaparse.rune_obs`).** A set of rules turns the rune events and the `q` lines into the
   API's per-team record of each spot. The whole-game build writes it as two unit rows per step.

Only the two river power spots are modelled. The bounty spots have no rows and no pickup labels.

Contents

1. [What the build writes](#1-what-the-build-writes)
2. [The spot records](#2-the-spot-records)
3. [The fog model](#3-the-fog-model)
4. [Validation](#4-validation)

---

## 1. What the build writes

Every step that has unit rows gets one row per power spot in `units.parquet`. A spot row has
kind 6 and ent `-20 + slot`: spot 0 at world (-1640, 1112), spot 1 at (1180, -1216). It carries our team's record in
three columns:

| column | meaning |
|---|---|
| `rst` | The status: 0 unknown, 1 available, 2 missing (`RUNE_STATUS_*`) |
| `rty` | `GetRuneType`: the first entry of the record's type list, as an index into `doubledamage haste illusion invisibility regeneration bounty arcane water wisdom shield` (equal to `RUNE_*` for 0-7). -1 for none. |
| `rsn` | `GetRuneTimeSinceSeen` in steps: the step's time minus the record's stamp, at tick precision, rounded half up, capped at 6000 (600 s) |

A `PICKUP_RUNE` click (order type 15) on a power spot's rune becomes an attack label on that spot's row. A click on a
bounty rune gets none.

## 2. The spot records

### Inputs

The rules read these lines of the items sidecar:

| line | content |
|---|---|
| `u` | A rune's spawn and end, with its type and position |
| `uc` | `m_flGameStartTime` |
| `q` | Each team's sight of the power spots (section 3) |
| `bs` | A bottle's stored rune (read, kept for analysis only) |

The lane file's `o` lines supply the pickup clicks.

### Spots and runes

A rune belongs to the nearest of the four spawners (two power, two bounty) within 400 units. Only the two power
spawners' records are kept.

### The rules

The records follow these rules, which reproduce the API's readings observed in bot games:

1. **The first spawn notifies nothing.** These are the runes created within 60 s of the clock's first line. Records
   start missing, with no stamp and no type. The runes on the power spots at 0:00 are bounty-typed; seeing one makes
   the record available with no type.
2. **A water rune spawns.** Both power records become available with type list `[water]`, stamped.
3. **A later power rune spawns.** Both power records become unknown. The type list keeps only a bounty entry, and the
   stamp is unchanged.
4. **A rune disappears while its point is in our sight** (a pickup we saw). Its record becomes missing and the type
   list is emptied. The stamp is unchanged.
5. **At every fog frame, for each spawner whose area is in our sight:**
   - If a rune of it has its point in sight, the record becomes available and stamped, and a power type is learnt
     (bounty and water never are). A seen power rune (not water) also marks the other power record missing, keeping
     its stamp and list.
   - If no rune point is in sight, the record becomes missing and the list is emptied. The stamp is unchanged.

### Timing

- **View lag.** A view (a `q` line) takes effect one tick after its fog frame.
- **Between `q` lines.** A team's view stands. Rule 5 runs at every fog frame, so a view with a rune in sight keeps
  refreshing the stamp.
- **Before any stamp.** A record that was never stamped reads as stamped at parse time `-3 x gst`, which matches the
  readings observed in bot games. In a human game, whose `gst` is around 250 s, this puts `rsn` past the cap. Without
  a `uc` line it reads the cap.
- **Order.** `rune_obs.spots(t, runes, team, rec)` applies every rune event and view change up to `t` in time order,
  then the standing view at `t`. An event in the step's own tick is included.

## 3. The fog model

`RuneFog` (in the parser) answers two questions per team, once per fog frame (`m_iFoWFrameNumber`, every 2 ticks),
from `t = -10` on:

- is a spot's **area** visible: any visible cell of the +-100 box around the spot;
- is a rune's **point** visible: the rune's own cell.

It writes a `q` line for a team whenever that team's answers change ([raw-format.md](raw-format.md#q-power-rune-spot-sight)).

### The grid

- **Cells.** The map is a grid of 64-unit cells (296 x 296 by default, `-Ddotaparse.fowhalf` sets its half-width).
- **The cell byte.** One byte per cell from the fog map file ([inputs.md](inputs.md)). The low 5 bits (`0x1f`) are the
  height level, and the top three bits are blocker flags: `0x80` a tree, `0x40` and `0x20` two other blocker kinds.
- **Trees.** A tree's cell has its `0x80` bit cleared while the tree is down. Tree state comes from the replay
  (`m_bWorldTreeState`), mapped to cells by the tables' bit-to-cell list.
- **The outer ring.** Units can stand in the grid's outer ring of cells, but it never counts as visible. Viewers are
  clamped into cells `[1, W - 2]`.

### Viewers

A team's viewers are of two kinds:

- **Units.** Every entity of the team with a vision range and a body (heroes, creeps, buildings, wards, summons, neutrals) that
  is alive (`m_lifeState` 0 and health above 0). Its day or night range is chosen by the time of day
  (`m_iNetTimeOfDay`; day from 0.25 to 0.75). A unit views from its cell and that cell's height level.
- **Temp viewers.** The team's fog-of-war temp viewers (`CDOTAFogOfWarTempViewers` `m_TempViewerInfo`: grid cell,
  radius, obstructed). An obstructed one views from its own cell's height level. An unobstructed one sees over
  everything.

Only the viewers whose range can reach a spot's neighbourhood are evaluated.

### Shadow casting

For one viewer at height level `vh` with radius `r`, the model collects **occluder intervals**. Each is an angular
interval with a base distance, cast by the blocking cells within `r`. `RuneFog` precomputes a per-offset table at
startup for offsets `(dx, dy)` within +-80 cells: each offset holds the cell's polar angle and its occluder interval in
each of two cases (non-tree blocker: circle of radius `sqrt(0.5)` at `(dx, dy)`, `base = dx^2 + dy^2`; tree blocker:
circle of radius `90/64` at `(dx - 0.5, dy - 0.5)`, `baseb = (dx - 0.5)^2 + (dy - 0.5)^2`). An interval spans the
circle's polar angle plus and minus its tangent half-angle, `asin(radius / distance)`. When the viewer stands inside the
circle there is no tangent. That happens only in the tree case, for the offsets `(0..1, 0..1)`: the viewer is inside the
tree's 90-unit circle. The half-angle there is 1.0 radian, a round value. On two public replays the rune-sight lines are
identical to those of the earlier constant 1.03248. A blocking cell at height level `ch` casts:

| cell | casts |
|---|---|
| tree (`0x80`), `ch + 1 >= vh` | the tree-case interval (`b0 b1`, `baseb`) |
| tree, lower than that, with `0x40` | the other interval (`a0 a1`, `base`) |
| no tree, `ch <= vh`, with `0x40` | the other interval |
| no tree, `ch > vh`, with `0x20` | the other interval |
| anything else | nothing |

A target cell is visible to the viewer when one of these holds:

- it is within about two cells of the viewer (squared cell distance at most 5);
- it is within the radius and the table gives it no angle;
- it is within the radius and closer than the base distance of every occluder interval that covers its angle.

A team sees a cell when any of its viewers does.

### Caching

A viewer's occluder intervals are built at its first query and kept while its cell, radius and height level stay the
same. They are dropped when a tree within its reach changes.

## 4. Validation

- **The fog model.** It was validated against the game client's displayed fog on recorded games.
- **The record rules.** They were checked against the bot API's readings in bot games. The view lag and the end-of-view
  stamp offset were chosen by scanning both, in ticks: a lag of one tick and no end offset matched every status and
  event and 99.9-100% of stamps. Lags of 2 and 3 ticks (with offsets 1 and 2) matched the same stamps but missed a few
  status steps.

Without `q` lines (parser run with `-Ddotaparse.runefog=0`) the records follow only rules 1-3; see
[inputs.md](inputs.md#without-the-fog-file).
