# Attack labels

`attacks.parquet` says who attacks whom over time: one row per attack, with the attacker, the target and the steps the
attack spans. The game knows every unit's attack target, but a replay networks only a tower's. For heroes and creeps,
`dotaparse.attacks` reconstructs the pairs from the events a replay does network: attack animations, projectiles, blood
impacts and the combat log. The table is a label table for analysis and for losses. It is never a model input: the
unit rows' `tgt` column is always -1, and the model has to infer attack targets from history.

Contents

1. [The table](#1-the-table)
2. [The four rules](#2-the-four-rules)
3. [Spans](#3-spans)
4. [Limits](#4-limits)
5. [Attack clicks are a different thing](#5-attack-clicks-are-a-different-thing)

---

## 1. The table

| column | dtype | meaning |
|---|---|---|
| `ep` | int32 | Game (the conversion's `episodes.json` index) |
| `s0`, `s1` | int16 | The attacker is attacking the target on steps `s0 .. s1 - 1` |
| `att` | int32 | The attacker's entity index (raw: heroes are not remapped to -1 / -2) |
| `tgt` | int32 | The target's entity index (raw) |
| `how` | int8 | The rule that found the pair: 0 melee, 1 projectile, 2 tower, 3 front |

The inputs are each game's raw lane file and the conversion's `episodes.json` (each game's start and steps). The lane
file supplies its frames and hero lines, the `a` lines with an attack activity (1503-1505), the `b` lines, the `p`
lines with `atk` set, and the `d` lines that are hero right-click damage (`DAMAGE` with inflictor `dota_unknown` from a
hero). The commands are in [pipeline.md](pipeline.md#7-attacks).

## 2. The four rules

An attack's **start** is its attack animation (`a` line). Its **landing** is `start + cp / rate`, the animation's cast
point over its playback rate.

### 1: projectile

A `p` line (an attack projectile) gives `src -> tgt` exactly. The attack starts at the source's attack animation whose
landing is within 2 ticks of the launch, else at the launch.

### 0: melee

The combat log has no creep-on-creep hits, so melee pairs come from blood impacts. Each `b` line (the unit hit, its
tick, the direction the hit came from) on a unit of the frames is explained by an attack landing at offset -2..+2 ticks
from the impact. The attack must come from an enemy melee creep or a hero:

- within the melee radius of the unit hit (350 on 7.42);
- in the hit's direction: the cosine between the attacker's offset and the hit direction below -0.8;
- for a hero, only if the combat log has a hero's right-click hit within 2 ticks.

The match is one-to-one, because an attack lands once. It is greedy by cost:

```
cost = offset class (0 ticks: 0, +2 ticks: 1, otherwise 3) + distance / 1000 (+1 beyond the melee reach, 150 on 7.42)
```

Both distances come from the game's KV set (dota-tables `game.json` `melee`): the reach is the melee creep's attack range
plus 50 (hull slack), the radius the largest melee attack range of the heroes and the melee creep plus 50.

Impacts with no melee candidate are ranged hits: their projectile gives the pair.

### 2: tower

The frames' tower rows carry the networked attack target (`tw[5]`). Each held target gives one span, from the frame
where it appears to the frame where it changes or the tower is gone. Spans still open at the end close after the last
frame.

### 3: front

A melee creep's swing that no impact matched is assigned to the nearest enemy unit in front of it: within 40 degrees of
its yaw and within 300 units. Swings go unmatched because impacts are one per target and tick, and some hits have none.

## 3. Spans

- **Length.** An attack (rules 0, 1, 3) spans from its start, the wind-up, until the attacker's next attack starts or
  1.5 s after the start, whichever comes first.
- **Steps.** `s0` is the first step whose frame is at or after the start, and `s1` likewise for the end. The span is
  cut to `[0, steps)`.
- **Dropped rows.** Rows with `s1 <= s0` are dropped, and so are rows with a negative attacker or target.
- **Order.** `attacks merge` writes the rows sorted by `(ep, s0)`.
- **Parse check.** The labels must come from the same parse as the build. `game_rows` raises an error when the lane
  file's first frame is not at `-offset_s` of the episode.

## 4. Limits

The numbers below are the ones written in the code's docstrings and comments.

- **Untracked units.** The frames track heroes, lane creeps near the mid lane and towers. Attacks by or on any other
  unit (summons, neutrals, units outside that area) cannot be matched to a frame unit. On a 4-game sample, 97-99% of
  the melee-type impacts matched with no close ties; the rest were heroes and summons the frames do not track.
- **Unmatched impacts.** An impact with candidates can stay unmatched when its candidates are taken by better-matching
  impacts. Such an impact usually lands on a target that another swing already labels (two attackers, one impact per
  target and tick). Only the impacts whose target has no span over that time lose a label. The per-shard counts are
  reported (below).
- **Missing impacts.** Some melee hits have no blood impact: about 45% of melee creep swings have none. The front rule
  fills these. On the matched swings it names their target 93-97% of the time, so a `how` 3 row is a guess with that
  accuracy, not an observation.
- **Melee heroes.** A melee hero's swing pairs only through an impact and a combat-log right-click hit within 2 ticks.
- **Cancelled swings.** An animation that never releases (a cancelled swing) gives no projectile and usually no impact,
  so it gives no row unless the front rule fills it (melee creeps only).

### The match counts

`attacks games` prints, and `build_pack` stores in `NAME.json` (`chunks[].attacks_stats`), these counts:

| count | meaning |
|---|---|
| `projectile, start from its animation` / `projectile, start at the launch` | Projectile pairs, by how the start was found |
| `impacts on frame units` | Blood impacts on a unit of the frames |
| `impacts matched to a melee attack` | Rule 0 pairs |
| `impacts with no melee candidate (ranged hits)` | Impacts explained by a projectile |
| `impacts with candidates, unmatched` | Impacts left without an attack |
| `impacts with candidates, unmatched, target unlabelled` | Of those, the impacts whose target has no span at that time: the labels actually lost |
| `melee swings filled by the front rule` | Rule 3 rows |
| `tower spans` | Rule 2 rows |

## 5. Attack clicks are a different thing

`attacks.parquet` records what units did. The step labels, which dota-bc-bot makes from `orders.parquet`, record what
the human clicked, and two rules keep repeated clicks from becoming separate labels:

- **Attack repeats.** An attack click on the same target as the last kept order, itself an attack, within 0.5 s of
  that run's latest click belongs to that run and gives no label. In game a repeated attack click on the same target
  is a no-op.
- **The `rep` rule.** It collapses a run of attack clicks on the same target to its first click when no other order
  lies between them (dota-bc-bot's `dotabc.labels.clean`).

The `amove` and `implicit` cleaning rules insert attack labels at the hero's own swings. They read the swing's target
from its release (a projectile for a ranged hero, the outgoing-damage alert for a melee hero), not from
`attacks.parquet`.
