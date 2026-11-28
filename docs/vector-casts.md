# Vector-cast labels

A vector-targeted ability (behaviour `DOTA_ABILITY_BEHAVIOR_VECTOR_TARGETING`) is cast with two points: where the
effect starts, and a second point that sets its direction. Among the five heroes of the published data the only such
ability is Void Spirit's Aether Remnant. The cast click (order type 5, cast at a point) carries only the start. The
second point travels in a separate order. `vecs.parquet` pairs the two, so the direction can be labelled.

Contents

1. [How the client sends a vector cast](#1-how-the-client-sends-a-vector-cast)
2. [The pairing](#2-the-pairing)
3. [vecs.parquet](#3-vecsparquet)
4. [Unpaired casts](#4-unpaired-casts)
5. [How dotabc reads them](#5-how-dotabc-reads-them)

---

## 1. How the client sends a vector cast

The client sends a `DOTA_UNIT_ORDER_VECTOR_TARGET_POSITION` order (type 30) first, in the same tick as the cast click
or 1-2 ticks before it, on the same ability. The type-30 order's position is the vector's second point; the type-5
click's position is its start. This was checked on Aether Remnant: 24 of 24 casts paired, with the start -> end
direction pointing at the enemy hero, median error 6 degrees.

Both orders are the lane file's `o` lines, with `ab` the ability's entity index ([raw-format.md](raw-format.md#o-a-players-order)).

## 2. The pairing

`dotaparse.build.vector_pairs` runs over the episode's clicks before any filter drops, copies or relabels them:

1. The clicks are sorted by click time, a type-30 order before a type-5 click in the same tick.
2. A type-30 order with a position becomes the latest vector order of its ability (`ab`).
3. A type-5 click takes the latest vector order of the same ability, if that order was sent at most 0.25 s before it.
   Each vector order is taken at most once.

The pair is stored on the click itself, so it survives the cleaning rules, which copy the click dicts. The type-30
orders give no step label.

## 3. vecs.parquet

A row is written for each kept cast click that meets all of these:

- it is a cast at a point (type 5);
- its ability is one of our hero's, identified through the abilities sidecar;
- the ability has the vector-targeting behaviour bit (256 in `casts.parquet` `beh`);
- it has a paired vector order.

"Kept" means the click survived the wind-up repeat filter: a repeat click during the ability's wind-up gives neither a
`casts` row nor a `vecs` row.

| column | dtype | meaning |
|---|---|---|
| `ep` | int32 | Episode |
| `step` | int16 | The cast's step, as in its `casts.parquet` row |
| `slot` | int16 | Our ability slot |
| `ab` | int16 | Ability id (dotabc's ability vocabulary + 1) |
| `px py` | int16 | The start point (the cast click's position), lane frame |
| `vx vy` | int16 | The second point (the type-30 order's position), lane frame |
| `wpx wpy wvx wvy` | int16 | The same two points, world axes (whole-game build) |

The conversion copies `vecs.parquet` into the conversion directory with `ep` renumbered (`traj.finish`, and the
merge).

## 4. Unpaired casts

A vector cast with no type-30 order within 0.25 s before it gets no `vecs` row. The cast itself is unaffected: it
keeps its `casts.parquet` row and its step label. The build counts these casts and prints them in its summary line:
`vector casts N (M without a vector order: no vecs row)`.

## 5. How dotabc reads them

dotabc turns the rows into direction labels (`WholeStream.vec_labels`). The angle from the start point to the second
point goes into K centred bins, bin 0 along `+x` and counter-clockwise, like the move-cell directions. A row counts
only at a step whose cast label (`Ys`) is its slot. The exact rules, and the state of the direction head in dotabc's
model, are in dotabc's
[docs/spec.md, section 7.3](https://github.com/lasthitlab/dota-bc-bot/blob/main/docs/spec.md#73-vecsparquet).
