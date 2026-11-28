# Built tables and the conversion shard

`python -m dotaparse.build build OUT DIR...` writes a **built directory**: `OUT/train/` and `OUT/test/`, each with the
Parquet tables and files below. The conversion turns built directories into the track streams that dotabc reads
(section 8). The schemas here are the `pa.schema` definitions in `dotaparse/build.py`, `dotaparse/stepdata.py` and
`dotaparse/obs.py`; the code is the reference.

This document describes the default recipe (`DOTAPARSE_TOWERS=1`, `DOTAPARSE_CLEAN=all`,
[pipeline.md](pipeline.md#10-the-recipe-and-its-environment-variables)). Every episode is a whole game seen from one side;
`lm` exists only with the `mask` cleaning rule.

Contents

1. [Conventions](#1-conventions)
2. [units.parquet](#2-unitsparquet)
3. [steps.parquet](#3-stepsparquet)
4. [ground.parquet](#4-groundparquet)
5. [abil.parquet, casts.parquet, mods.parquet, mods_inst.parquet](#5-abilparquet-castsparquet-modsparquet)
6. [items, item_labels, kills, vecs, clicks, labels_all](#6-items-item_labels-kills-vecs)
7. [episodes.json, flags, skipped_games.json, vocab.json](#7-episodesjson-flags-skipped_gamesjson-vocabjson)
8. [The conversion shard](#8-the-conversion-shard)

---

## 1. Conventions

- **Episodes.** Each (match, side) is one episode, from the horn (true game time 0) to `UNTIL` (360 s by default).
  The side is the **POV hero**, "our hero"; the other mid hero is "their hero". `ep` is the episode's index in its
  split's `episodes.json`.
- **Steps.** One step is 0.1 s; step 0 is the horn. A step sees the first replay frame at or after its time. A click is
  placed on the last step whose frame is before the click, because the bot sees, then orders.
- **The lane frame.** `x y`, `fx fy`, `sx sy`, `px py` and `g0..g31` are in the POV side's lane frame. Its origin is
  our mid tier 1 tower. `+x` (along) points from that tower toward their mid tier 1, and `+y` (across) is `along` turned
  90 degrees to the left. The `w*` columns hold the same quantities in world axes.
- **ent codes.** Unit columns named `ent` or `tgt` use one code: -1 our hero, -2 their hero, `-20 + k` rune spot `k`
  (kind 6), otherwise the entity index.
- **Integers.** Values are rounded and clipped to their column's type (`obs.i16` for int16).
- **Compression.** Every table is written with zstd.

## 2. units.parquet

One row per unit per step. A step's rows are:

- our hero;
- their hero, while it is alive and our team sees it (or as a remembered "fog" row, below);
- the lane creeps within 1600 of our hero: ours, and theirs when our team sees them;
- each team's mid tier 1 and 2 towers while alive (kind 5);
- the two power-rune spots (kind 6), at every step that has unit rows.

| column | dtype | meaning |
|---|---|---|
| `ep` | int32 | Episode |
| `step` | uint16 | Step |
| `ent` | int16 | ent code (section 1) |
| `kind` | uint8 | 0 our hero, 1 their hero, 2 melee, 3 ranged, 4 siege creep, 5 tower, 6 rune spot |
| `side` | uint8 | 0 us, 1 them |
| `x y z` | int16 | Position, lane frame, world units. `z` is the height. |
| `hp` | uint8 | Health fraction x 255 |
| `health` | uint16 | Raw health (creeps and towers only) |
| `tgt` | int16 | The attack target. Always -1 in tables built from replays, which do not network attack targets. |
| `seen` | uint8 | Their hero: visible to our team. Other rows 1. |
| `fx fy` | int8 | Facing in the lane frame x 100 |
| `act` | int16 | Activity (`ACT_DOTA_*`: `m_NetworkActivity` in the replay, `GetAnimActivity` in the bot API) |
| `lage` | uint8 | Time since the unit's last attack in 1/30 s (255: none or longer) |
| `inc` | uint8 | Attack projectiles launched at it in the last 1 s |
| `sp` | uint8 | 1 when its last attack projectile was launched within 2 s at a unit of the step's rows |
| `sx sy` | int16 | That target's position less its own, lane frame |
| `dmg` | int16 | Attack damage: the mean of min and max, plus the bonus |
| `spa` | int16 | Seconds per attack, in ms, at the unit's attack speed |
| `apt` | int16 | Attack point, in ms (the KV value, not scaled by attack speed) |
| `proj` | int16 | Projectile speed (0 melee) |
| `rng` | int16 | Attack range (the replay's base range) |
| `armor` | int16 | Armor x 10 (a creep's or tower's; 0 for a hero, because the bot API gives no hero armor) |
| `rngb` | int16 | The attack range bonus that the bot's `GetAttackRange` includes and `rng` lacks (Dragon Lance / Hurricane Pike, dragon form, Enchant Totem); 0 on creeps and towers |
| `hlvl` | uint8 | A hero's level (theirs only on rows where they are seen); 0 for non-heroes |
| `bdp` | uint8 | A tier 2+ tower's backdoor protection: on unless an enemy creep was within 900 in the last 15 s. 0 for non-towers and tier 1 towers, which have none. |
| `wx wy` | int16 | World position |
| `wfx wfy` | int16 | Facing, world axes, x 100 |
| `wsx wsy` | int16 | Shot target less position, world axes |
| `fog` | uint16 | Their hero's remembered row: steps since the last sighting. 0 on a seen row. |
| `vh vmh vm vmm vhr vmr` | int16 | A hero's health, max health, mana, max mana, health regen x 100, mana regen x 100 (from the lane file's frames and the items sidecar's `r` lines) |
| `rst` | int8 | Rune-spot rows: our team's record status, 0 unknown, 1 available, 2 missing ([rune-sight.md](rune-sight.md)) |
| `rty` | int8 | Rune-spot rows: the record's rune type (-1 none) |
| `rsn` | uint16 | Rune-spot rows: steps since the record's stamp, capped at 6000 |

Where the values come from:

- **Attack stats.** They come from the lane file's `s` lines and dotabc's tables of the game's build (`apt`, `proj`:
  what a replay does not network; set A, builds 6980-6993, reads build 6987's, set B, builds 6995-6997, build 6997's;
  [inputs.md](inputs.md) section 3). They stand in for the bot API's `GetAttackDamage`,
  `GetSecondsPerAttack`, `GetAttackPoint`, `GetAttackProjectileSpeed` and `GetAttackRange`. All stats are 0 from a lane
  file without `s` lines.
- **Towers.** A tower row carries its place, health and attack projectiles. The rest is constant from the game's
  KV: max health and attack stats, no activity, no last attack time, facing 0, height the ground's.
- **Visibility.** `seen` is the game's own visibility from the frame's `vis` field.
- **Remembered rows.** A fog row appears at each step with unit rows where their hero is alive but not seen,
  after a sighting. It is a copy of the last seen row at the new step, with `seen` 0, `fog` set, no activity, attack or
  launches (`act` 0, `lage` 255, `inc sp sx sy wsx wsy` 0), and the level, vitals and modifiers as last seen. Their
  hero's death clears the memory.
- **Rune-spot rows.** `x y` are the spot's lane-frame position, `wx wy` its world position, `z` its ground,
  `tgt` -1 and `lage` 255.

## 3. steps.parquet

One row per labelled step. A step with no row is a no-op.

| column | dtype | meaning |
|---|---|---|
| `ep` | int32 | Episode |
| `step` | uint16 | Step |
| `type` | uint8 | 1 move (move, move-to and attack-move count as move), 2 attack, 3 hold, 4 cast, 5 stop |
| `tgt` | int16 | An attack's target (ent code; a rune pickup is an attack on the spot's code). A cast's raze index 0-2, -1 another ability. |
| `px py` | int16 | A move's destination, lane frame |
| `n` | uint8 | The orders in the step |
| `wpx wpy` | int16 | The click's world point |
| `lm` | uint8 | Label mask (the `mask` rule): 1 means no type, cell or target loss |
| `rk` | uint8 | The label's source: the raw order type (1-40) of the click it came from, or a code below for a label that is not the click as given |
| `tc` | uint8 | The click's time after the step's time, ms (0-255). Steps are aligned to the last frame before the click, so this is about 33-133 |
| `nu` | uint8 | The other units the same order commands (Invoker's forge spirits, illusions, summons) |
| `seq` | uint8 | The order's index among its player's orders of the same tick, in file order (same-tick orders share `t`) |

`rk` codes for rewritten and synthetic labels (`build.RK`):

| rk | label |
|---|---|
| 64 | an attack inserted at the swing an attack-move click led to (`amove`) |
| 65 | an attack inserted at a swing no click asked for (`implicit`) |
| 66 | a stop click stored as hold (`stophold`) |
| 67 | an attack-move click stored as a move (`amove`) |
| 68 | a move to a unit (type 2) stored as a move to the unit's position |
| 69 | a rune pickup (type 15) at a power spot stored as an attack on the spot's row |
| 70 | an attack click (type 4) on a live rune entity, kept as clicked; its target is the rune's entity, which has no unit row |

A pickup at a bounty spot has no label (there is no bounty spot row); it is in `clicks.parquet` (type 15, `fate` 5).

- **Several orders in one step.** The latest one is the label, because it is what stands after the step.
- **Dropped orders.** Orders of another type are dropped, and so are moves without a destination.
- **Cleaning.** The clicks are cleaned before labelling ([pipeline.md](pipeline.md#5-build)).

## 4. ground.parquet

One row per step.

| column | dtype | meaning |
|---|---|---|
| `ep` | int32 | Episode |
| `step` | uint16 | Step |
| `g0..g31` | int16 | The ground height around our hero, lane frame. Sample `2k + j` lies at radius 200 (`j` 0) or 400 (`j` 1), in direction `k x 22.5` degrees from `along` toward `across`. Each reads the nearest cell of the ground grid ([inputs.md](inputs.md)). |
| `mana cd1 cd2 cd3 learned` | int16 | Legacy Shadow Fiend raze columns kept for the layout (our mana, each raze's cooldown left in 0.01 s, razes learnt) |
| `w0..w31` | int16 | The same ground ring in world axes (direction from `+x` toward `+y`) |
| `tod` | int16 | Time of day x 10000 |
| `alive` | uint8 | Their hero alive |

## 5. abil.parquet, casts.parquet, mods.parquet

### abil.parquet

Each step's ability slots: slots 0-5 of `m_vecAbilities` that hold an ability. Talents and `generic_hidden` are left
out. Every column is int16 except `ep` (int32).

| column | meaning |
|---|---|
| `ep step` | Episode, step |
| `who` | 0 our hero, 1 theirs |
| `slot` | Slot 0-5 |
| `ab` | Ability id: the index in dotabc's ability vocabulary + 1, 0 unknown |
| `lvl` | Level |
| `ph` | 1 in the ability phase |
| `cd` | Cooldown left in 0.1 s |
| `mc` | Mana cost |
| `ok` | Castable now: levelled, activated, off cooldown, enough mana |
| `ch` | Charges |
| `hd ac tg au` | Hidden, activated, toggled on, autocast on |

Our hero's rows have every field. Their hero's rows exist only at steps where our team sees them, and hold only what
a human sees in the game's interface: `ab`, `ph` (the cast animation), `hd ac tg au`. The rest is fixed: `lvl` 0,
`cd` -1, `mc` 0, `ch` 0 (mana cost and charges would reveal the level), `ok` 0 (castability would reveal readiness).

### casts.parquet

Each cast click (order types 5 cast at a point, 6 cast on a unit, 7 tree, 8 no target, 9 toggle, 20 autocast), at the
step where the click is placed. A cast click while that ability is already in its phase (an earlier click started the
wind-up) gives no row and no step label.

| column | dtype | meaning |
|---|---|---|
| `ep` | int32 | Episode |
| `step` | int16 | Step |
| `dt` | float32 | The click's aligned time from the episode's start (s) |
| `ty` | int16 | Order type |
| `slot` | int16 | Ability slot (-1 for an item) |
| `ab` | int16 | Ability id (0 for an item or unknown) |
| `item` | int16 | 1 for an item cast |
| `tgt` | int16 | The unit target, ent code (-9 none). a tree cast (type 7) stores the tree as clicked: its id, or 2475 + the entity index of a temporary tree |
| `px py` | int16 | The point, lane frame (0 0 none) |
| `beh` | int16 | The ability's behaviour bits: 1 no target, 2 unit target, 4 point, 8 AoE, 16 channelled, 32 toggle, 64 autocast, 128 passive, 256 vector targeting, 512 immediate, 1024 directional |
| `iid` | int16 | For an item cast, the item id (dotabc's item ids; 0 unknown) |
| `wpx wpy` | int16 | The point, world axes |
| `tc seq nu` | uint8 | As in steps.parquet, for this click (so a cast's order against a move in the same step is known) |
| `temp` | uint8 | 1 for a cast on a temporary tree |
| `tpx tpy` | float32 | For a temporary tree, the world point of the hero's latest cast-at-position click 0.1-1.5 s before (the planting click); else NaN. A static tree's position is not stored |

`slot` and `ab` identify the ability through the order's `ab` (the ability's entity index), joined to the abilities
sidecar's `ai`.

### mods.parquet

The modifiers the bot API shows on each unit row at a step. Every column is int16 except `ep` (int32).

| column | meaning |
|---|---|
| `ep step` | Episode, step |
| `ent` | The unit's ent code |
| `mod` | Modifier id in dotabc's modifier vocabulary (from 1) |
| `rem` | Remaining duration in 0.1 s (`GetModifierRemainingDuration`; -1 permanent) |
| `st` | Stack count |

- **Which modifiers.** The vocabulary's "own" names appear on our hero only, and an unseen unit shows none.
- **Which instances.** The alive instances of mods_inst.parquet (the same rule, `hero_mods.Instances`: see
  [mods_inst.parquet](#mods_instparquet), "Which instances are alive"), one row per name: at a step the names here are
  exactly the names of that unit row's mods_inst.parquet rows. A name with several alive instances (Invoker's orbs, an
  aura from two casters) takes `rem` and `st` from the instance updated last.
- **Remaining duration.** The game's `duration - (game time - creation time)`. The offset between the items sidecar's
  clock and the creation times is estimated per game as the median over the additions.
- **Fog rows.** A remembered row carries their hero's modifiers as last seen.

### mods_inst.parquet

The same unit rows' modifiers with each instance separately, as the bot API's `GetModifierList` lists them: one row per
modifier instance, in creation order (oldest first). mods.parquet merges the instances of a name into one row (an
Invoker with three Exort orbs shows one Exort); this table keeps all of them. For analysis; the conversion copies it
but no stream reads it.

| column | dtype | meaning |
|---|---|---|
| `ep` | int32 | Episode |
| `step` | int16 | Step |
| `ent` | int16 | The unit's ent code |
| `mod` | int16 | Modifier id, as mods.`mod` |
| `ix` | int32 | The instance's index on the unit (the items sidecar's `ix`) |
| `age` | int16 | Time since the instance's creation, 0.1 s (at least 0) |
| `rem` | int16 | Remaining duration in 0.1 s as `GetModifierRemainingDuration` reports it: duration - age (at least 0) for a timed modifier, -(10 + age) for a permanent one (the API's -(1 + age) in seconds) |
| `st` | int16 | Stack count (0 for Invoker's orbs) |

- **Which rows.** The unit rows and names of mods.parquet: the vocabulary's names, the "own" names on our hero only, none
  on an unseen unit, and a remembered row of their hero with its instances as last seen.
- **Order.** By creation time, then `ix`.
- **Which instances are alive** (`hero_mods.Instances`). An instance is the sidecar's add on (`e`, `ix`) with one
  creation time `ct`; an add with the same name and `ct` updates it. It ends at the first of: its removal line (matched
  by `e` and `ix`, never by name: older parses wrote a placeholder name on every removal); a new instance in the same
  (`e`, `ix`); for Invoker's orbs, the creation of the third newer orb on the unit (the game keeps the 3 newest; some orb
  removals are missing); for a timed modifier of at most 1 s (an aura's effect, refreshed without a line), a new
  instance of the same name from the same caster on the unit; for a timed modifier over 1 s, its duration. mods.parquet
  is built from the same instances.
- **Age.** The creation time is in server game time; its offset to the episode's clock is mods.parquet's per-game
  estimate.

## 6. items, item_labels, kills, vecs

### items.parquet

Our hero's inventory as spans of steps `[s0, s1)`.

| column | dtype | meaning |
|---|---|---|
| `ep` | int32 | Episode |
| `kind` | int8 | 0: inventory slot `a` holds `item`. 1: the effect modifier of item `a` (a tango's heal, a salve's, a clarity's, a bottle's regeneration) is on our hero. 2: our max mana, in `charges`. |
| `a` | int16 | kind 0: slot 0-8 (0-5 inventory, 6-8 backpack). kind 1: the item id. |
| `s0 s1` | int16 | Span of steps |
| `item` | int16 | Item id (0 unknown) |
| `charges` | uint16 | kind 0: charges. kind 2: max mana. |
| `cd10` | int16 | kind 0: cooldown left at `s0` in 0.1 s, counting down one per step |

A span starts at the first step whose frame shows the change.

**Effect spans (kind 1).** The items and their modifiers: `item_tango` and `item_tango_single` `modifier_tango_heal`
(both items get the span), `item_flask` `modifier_flask_healing`, `item_clarity` `modifier_clarity_potion`,
`item_bottle` `modifier_bottle_regeneration`. Each instance of the modifier on our hero (the Items sidecar's `m` lines)
lasts from its add to the first of:

- its removal line, matched by `(e, ix)` and never by name (parses before the removal lines were named carry a
  placeholder name on every removal, and build the same);
- an add of another instance at the same `(e, ix)`;
- its duration `d` past its creation time, the rule of mods.parquet (a few removal lines are missing).

Overlapping or touching instances make one span. A span still on at the episode's end runs to it. On a 12-game check
pack (builds 6989 and 6992) the spans' medians are tango 16 s (some 32 s: a 32 s instance, or two in a row), salve 13 s,
clarity 25 s (shorter when damage breaks it), bottle 2.7 s per charge: the durations the replays' `d` fields carry.
Before this rule every kind 1 span ran from the first add to the episode's end.

### item_labels.parquet

One row per item use by our hero.

| column | dtype | meaning |
|---|---|---|
| `ep` | int32 | Episode |
| `step` | int16 | The click's step |
| `slot` | int8 | Inventory slot (0-5) |
| `item` | int16 | Item id |

A use is kept only when the item's own state confirms it within 3 s of the click: a charge fewer, a cooldown starting,
or the item gone from its slot (not moved to another slot). Of several clicks before one change, the last is the
label.

### kills.parquet

Each lane-creep death in the episode, from the lane file's `k` lines. A death whose creep was not found (`ent` -1) is
left out.

| column | dtype | meaning |
|---|---|---|
| `ep` | int32 | Episode |
| `step` | int16 | The last step before the death. The creep is still in that step's rows. |
| `ent` | int32 | The creep's entity index |
| `own` | int8 | 1: our side's creep |
| `who` | int8 | The killer: 1 our hero, 2 theirs, 0 not a hero |
| `deny` | int8 | 1: the killer's team is the creep's |
| `rclick` | int8 | 1: a right-click, not a spell |

Our last hit is `who == 1 and deny == 0`; our deny is `who == 1 and deny == 1`.

### vecs.parquet

Our vector-targeted casts with their second point: see [vector-casts.md](vector-casts.md).

### clicks.parquet

Every click that commands our hero, from the episode's first frame to its end, before any filter, with what became of
it. For analysis; the conversion copies it but no stream reads it.

| column | dtype | meaning |
|---|---|---|
| `ep` | int32 | Episode |
| `step` | int16 | floor((t) / 0.1) (not the label's aligned step) |
| `t` | float32 | The click's time from the episode's start (s) |
| `tc` | uint8 | ms after `step`'s time |
| `seq` | uint8 | Index among its player's orders of the same tick |
| `ty` | uint8 | Raw order type (all types: casts, toggles, autocast 20, trees 7, items, purchases, ...) |
| `ab` | int32 | The order's ability entity (-1 none) |
| `tgt` | int32 | The order's target entity or tree id (0 none) |
| `wpx wpy` | float32 | The order's world point (NaN none) |
| `q` | uint8 | 1 for a queued order (shift) |
| `nu` | uint8 | The other units the order commands |
| `fate` | uint8 | What became of it (below) |
| `units` | list<int32> | Those other units' entities |

| fate | meaning |
|---|---|
| 0 | its step's label |
| 1 | overwritten by a later click in the same step |
| 2 | a repeat of the hero's previous attack on the same target (dropped) |
| 3 | a cast click while the ability was already in its wind-up (dropped) |
| 4 | dropped by the label cleaning's `rep` rule |
| 5 | an order type with no step label (casts still have their casts.parquet row) |
| 6 | a move without a destination |
| 7 | at or past the episode's last step |
| 8 | before the episode's start |
| 9 | in the window but before its first frame (no step to put it on) |

Inserted attacks (`rk` 64, 65) are not clicks and have no row (they are in labels_all.parquet). The episode starts at the parse's first frame, before
the horn, so the hero's pre-horn clicks are in the table (for example Invoker's first orb clicks).

### labels_all.parquet

Every label of every step, fully resolved. steps.parquet keeps one label per step (the latest); this table has one row
per click of `clicks.parquet` with the label that click gives through the same mapping as if it were its step's only
click, plus one row per inserted attack (`rk` 64, 65), so a step's whole label set is in one table. How a learner
dedupes them is up to it. For analysis; the conversion copies it but no stream reads it.

| column | dtype | meaning |
|---|---|---|
| `ep` | int32 | Episode |
| `step` | int16 | The label's step (the last step whose frame is before the click, as in steps.parquet; may be at or past the episode's end for `fate` 7). -1 for a click with no step (`fate` 8, 9) |
| `cid` | int32 | The click's row within its episode's `clicks.parquet` rows (0, 1, ... in that table's order); -1 for an inserted attack |
| `t` | float32 | The click's time from the episode's start (s), as `clicks.t`; an inserted attack's swing start |
| `ty` | uint8 | Raw order type (4 for an inserted attack) |
| `fate` | uint8 | The click's `clicks.fate`; 10 for an inserted attack |
| `chosen` | uint8 | 1 exactly for the rows that are their step's steps.parquet label |
| `cast` | uint8 | 1 exactly for the clicks that have a casts.parquet row |
| `type` | uint8 | The label type, steps.parquet's classes (1 move, 2 attack, 3 hold, 4 cast, 5 stop); 0 for an order with no label type (`fate` 5), a move without a destination (`fate` 6) and the clicks with no step |
| `tgt` | int16 | As steps.`tgt`: an attack's target (ent code, a power-rune spot `-20 + k`), a cast's raze index 0-2, else -1 |
| `px py` | int16 | As steps: a move's destination, lane frame (0 0 otherwise) |
| `wpx wpy` | int16 | As steps: the move's world point |
| `lm` | uint8 | As steps.`lm` (the `mask` rule) |
| `rk` | uint8 | As steps.`rk`: the raw order type, or a `build.RK` code (64-70, section 3) |
| `tc` | uint8 | As steps.`tc`: ms after the label's step's time (0 for a click with no step) |
| `nu seq` | uint8 | As steps |
| `slot` | int16 | A cast's ability slot, as casts.`slot` (-1 an item, or not a cast) |
| `ab` | int16 | A cast's ability id, as casts.`ab` (0 an item, unknown, or not a cast) |
| `item` | uint8 | As casts.`item`: 1 for a cast click on an item |
| `iid` | int16 | As casts.`iid`: the clicked item's id |
| `islot` | int8 | The clicked item's inventory slot at the click (0-8, item_obs's slots; item_labels.`slot` for a confirmed use), -1 none |
| `ctgt` | int16 | As casts.`tgt`: the cast's unit target (ent code) or tree, -9 none |
| `cpx cpy` | int16 | As casts.`px py`: a point cast's point, lane frame |
| `cwx cwy` | int16 | As casts.`wpx wpy`: the same in world axes |
| `beh` | int16 | As casts.`beh` |

The cast columns are filled for the cast types (5, 6, 7, 8, 9, 20) and hold the defaults above otherwise.

Which version of a click is resolved:

- a click still in the label path's final list (`fate` 0, 1, 5, 6, 7): that order, with every rewrite the cleaning made
  (stop as hold, attack-move as a move to its target's place, a pickup as an attack on the spot's row);
- a click the cleaning's `rep` rule dropped (`fate` 4): the click with the cleaning's per-click rewrites (stop as hold,
  `rk` 66; attack-move as a move to its own point, `rk` 67; `lm` for a move to a unit);
- a click dropped as an attack repeat or wind-up repeat (`fate` 2, 3): the click as it entered those filters;
- a click with no step (`fate` 8, 9): no label (`type` 0, `step` -1).

Reproducing the other tables from this one alone:

- steps.parquet: the rows with `chosen` 1, sorted by (`ep`, `step`), give its `ep step type tgt px py wpx wpy lm rk tc nu
  seq`; its `n` is the number of rows of that (`ep`, `step`) with `fate` 0, 1 or 10.
- casts.parquet: the rows with `cast` 1 give its `ep step ty slot ab item tgt px py beh iid wpx wpy tc seq nu` (as
  `ctgt cpx cpy cwx cwy` for the point and target).

Rows are sorted by (`ep`, `step`, `t`, `cid`), an inserted attack after a click of the same time.

## 7. episodes.json, flags, skipped_games.json, vocab.json

### episodes.json

A JSON list, one record per episode, in `ep` order:

| field | meaning |
|---|---|
| `ep` | Episode index |
| `lane` | Episode id, `"<match>@<stored start, 6 decimals>:<hero>"` |
| `match` | Match id (the game id) |
| `steps` | Number of steps |
| `pov` | `"rad"` or `"dire"` |
| `hero`, `them` | Our hero and theirs, class names without `CDOTA_Unit_Hero_` |
| `split`, `fold` | `"train"` with fold 0-3, or `"test"` with fold -1, from the sha1 of the match id |
| `true_start_s`, `offset_s`, `clock_basis` | Step 0 in true game time (0), the shift from the stored frame time to true time, and its basis (`"first_frame"`) |
| `seed`, `order_dt`, `source` | Constant bookkeeping fields: 0, 0.0, `"heroes"` |

### flags

A text file of the build's settings: the base line, a `whole game:` line, and a `clean:` line with the active rules and their
counts.

### skipped_games.json

The games left out, by reason, over both splits: `{"excluded": n, "clock": n, "horn_origin": n}` (only the reasons
that occurred). The same file is written into `train/` and `test/`.

### vocab.json

The hash of the dotabc vocabularies the ids were written with:
`{"hash", "ab", "items", "mods", "files"}`, where `ab`, `items` and `mods` are the list sizes and `files` names the
dotabc vocabulary files. The conversion refuses a directory whose hash is missing or differs from the installed
dotabc's, because the ids would point at other names. dotabc's loader checks the hash again in `meta.json`.

## 8. The conversion shard

`python -m dotaparse.convert shard` (or `convert`, or `merge`) writes a conversion directory. Its format is specified
in dotabc's [docs/spec.md](https://github.com/lasthitlab/dota-bc-bot/blob/main/docs/spec.md); this section only lists
which module writes what.

| file | written by | content |
|---|---|---|
| `{t}.{s}.bin`, `{t}.cnt.npy` | `convert` (encoder), layout in `traj` / `whole` | The track streams of the tables `u m a g h`, and their per-block counts ([spec section 4](https://github.com/lasthitlab/dota-bc-bot/blob/main/docs/spec.md#4-the-track-streams)) |
| `small_lane.npz`, `small_world.npz` | `convert` | Per-game labels, validity and token counts, one file per frame (`whole.SMALL`) |
| `blocks.npy`, `fi.npy` | `convert` | Per game: its block range, and its source directory index |
| `episodes.json` | `convert` | The built directories' records, concatenated, `ep` renumbered |
| `meta.json` | `convert`, `traj.input_meta`, `whole.whole_meta`, `convert.episode_meta` | Settings, stream shapes, counts, `dirs`, `ep_meta` |
| `items.parquet`, `item_labels.parquet`, `kills.parquet`, `vecs.parquet` | `traj.finish` | The built tables, concatenated when every directory has them, `ep` renumbered |
| `attacks.parquet` | `attacks merge` | Who attacks whom ([attacks.md](attacks.md)) |
| `clicks.parquet` | `traj.finish` | The built clicks tables, concatenated |
| `labels_all.parquet` | `traj.finish` | The built labels_all tables, concatenated, `ep` renumbered |
| `mods_inst.parquet` | `traj.finish` | The built mods_inst tables, concatenated, `ep` renumbered |
| `label_src.parquet` | `traj.finish` | steps.parquet's `ep step rk tc nu seq` |
| `cast_src.parquet` | `traj.finish` | casts.parquet's `ep step dt ty tgt tc seq nu temp tpx tpy` |
| `dirs.txt` | `convert shard` | The source directories, relative to the extraction root |
| `done` | `convert` | `ok`: a finished conversion |
| `empty` | `convert shard` | Marks a shard with no games |

What goes into the streams:

- **u: units.** The unit columns from `kind` to `bdp` and the whole-game columns (41), keyed by `ent`. `tgt` is not stored.
- **m: modifiers.** `rem st`, keyed by the unit's track and `mod`.
- **a: abilities.** The 11 state columns, keyed by `who` and `slot`.
- **g: globals.** The ground, raze and whole-game ground columns (71).
- **h: standing order.** In both frames (8 columns): the previous label's type, its move cell from this step's hero,
  the steps since it changed, the attack target. It is stored per step rather than derived by the reader.

The rest of the model's inputs (slots, hero-relative features, deltas, modifier and ability tokens) are derived by
dotabc. The conversion stores every modifier name and no static KV values: dotabc applies the modifier subset and the
per-build KV values at load time.

### meta.json

| field | meaning |
|---|---|
| `input` | What the arrays depend on: `episodes_md5` (one md5 per source `episodes.json`), `vocab` (the vocabulary hash), `history` (`"events"`), `self_mask`, `mod_keep` (null), `mod_kinds`, `mod_kind_md5`, `kv_md5` (null), `kv_device`, `a_cols`, `RNGB`, `HLVL`, `THEM_R`, `STEP_COUNTS`, `src_md5`, `producer`, `layout_version` (1), `whole_md5` |
| `T`, `Tg`, `E`, `G`, `pmax`, `files`, `bytes` | Block length (301), the longest game, blocks, games, the most unit rows in a step (rounded up to 8), stream file shapes, total stream bytes |
| `dirs` | The source directories, indexed by `fi.npy` |
| `ep_meta` | `{"cols": ["match", "build", "kvs"], "rows": [...]}`, one row per game: the server build and its static KV set (`A` or `B`, `dotaparse.convert.KVS`) |

`input.src_md5` (the md5s of `expand.py`, `tokens.py`, `consts.py` and `traj.py`) and `input.whole_md5` (the md5 of
`whole.py`) identify this package's sources. They are informational: dotabc does not check them. The merge does
require every shard to have the same `input` apart from `episodes_md5`, so shards converted by different code do not
merge.

`input.producer` names the code that wrote the conversion (`traj.producer`):
`{"name": "dotaparse", "commit", "version", "dirty"}`. `commit` is `$DOTAPARSE_COMMIT` when set (code shipped without
its `.git`, such as a `git archive` of that commit; `dirty` false), else the commit of the git checkout holding the
package (`dirty` true when `git status --porcelain` lists anything), else `"unknown"` (`dirty` true). `version` is
`pyproject.toml`'s. A merge keeps it and refuses shards with different producers.

dotabc's checks on `input` are in
[spec section 8.3](https://github.com/lasthitlab/dota-bc-bot/blob/main/docs/spec.md#83-input-checks-datacheck_input).
