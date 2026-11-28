# Raw parse files

The parser writes three JSON-lines files per replay. `REPLAY.dem` gives `REPLAY.jsonl` (the **lane file**),
`REPLAY.items.jsonl` (the **items sidecar**) and `REPLAY.abil.jsonl` (the **abilities sidecar**). This document lists
every line kind and field. The class javadocs in `parser/src/main/java/dotaparse/replay/` (`Lane`, `Items`,
`Abilities`, `RuneFog`, `ParseServe`) are the reference: where this text and the code disagree, the code wins.

Contents

1. [Common rules](#1-common-rules)
2. [Coordinates and entities](#2-coordinates-and-entities)
3. [The lane file (REPLAY.jsonl)](#3-the-lane-file-replayjsonl)
4. [The items sidecar (REPLAY.items.jsonl)](#4-the-items-sidecar-replayitemsjsonl)
5. [The abilities sidecar (REPLAY.abil.jsonl)](#5-the-abilities-sidecar-replayabiljsonl)
6. [The parser process](#6-the-parser-process)

---

## 1. Common rules

- **One object per line.** Every line is a JSON object whose first key is its kind, `{"k": KIND, ...}`. Most kinds
  carry `t`, the game time in seconds written with 3 decimals (the `hero` lines have none).
- **The clock.** All three files share one game clock (`GameClock`): seconds from the horn (creeps leave at
  `t = 0`), with pauses taken out. While the game is paused, `t` stands still. It resumes within a tick of the unpause
  and never goes back. A tick is 1/30 s.
- **The horizon.** Lines are written for `-90 <= t <= UNTIL`. The first tick past `UNTIL` ends the pass, so a replay
  cut after that point still parses completely.
- **Order.** The lines of each kind are in time order. How lines of different kinds interleave within one tick follows
  the replay library's listener order and is not part of the format: readers must not rely on it. The readers in
  `dotaparse` group lines by kind.
- **Server clock.** Some fields (last attack times, purchase times, cast start times, modifier creation times) are on
  the server's game clock, not on `t`. The items sidecar's `uc` line gives `m_flGameStartTime`, so `t + gst` is the
  server's game time.

## 2. Coordinates and entities

- Positions are world coordinates: `cell * 128 + offset - 16384` from the entity's body component
  (`CBodyComponent.m_cellX` / `m_vecX`, and so on).
- `ent`, `e`, `src`, `tgt` and similar fields are entity indices. They are reused after an entity is deleted.
- Teams are 2 (radiant) and 3 (dire).
- A hero is a `CDOTA_Unit_Hero_*` entity with `m_iUnitType` 1 that is not an illusion. Illusions and summons of a
  hero class (for example Beastmaster's boar) are not heroes.

## 3. The lane file (REPLAY.jsonl)

The laning phase: unit states every 0.1 s plus the events that a replay networks. The bot scripting API asks the game
directly for things a replay shows only indirectly; the notes below say what stands in for such a query.

### hero

One per hero, written with the first frame that has heroes.

| field | meaning |
|---|---|
| `ent` | Entity index |
| `class` | Entity class (`CDOTA_Unit_Hero_*`) |
| `team` | 2 or 3 |
| `player` | Player id |

### f: a frame

Every 3 ticks (0.1 s), none while the game is paused.
`{"k":"f","t","h":[HERO,..],"c":[CREEP,..],"tw":[TOWER,..],"vis":{"2":[ENT,..],"3":[ENT,..]}}`

`h`: one array per hero (every hero):

| index | field |
|---|---|
| 0 | ent |
| 1, 2 | x, y |
| 3 | health |
| 4 | max health |
| 5 | mana |
| 6 | level |
| 7 | alive (1/0) |
| 8 | activity (`m_NetworkActivity`) |
| 9 | yaw (degrees) |
| 10 | last attack time (`m_flLastAttackTime`, server clock) |

`c`: one array per living lane creep near the mid lane (`|x - y| < 1800` and `-9000 < x + y < 9000`):

| index | field |
|---|---|
| 0 | ent |
| 1 | team |
| 2 | kind: `"m"`, `"r"` or `"s"` (melee, ranged, siege), from the class and the attack capability, because the creep's unit name is not networked |
| 3, 4 | x, y |
| 5 | health |
| 6 | max health |
| 7 | activity |
| 8 | yaw |
| 9 | last attack time (server clock) |

`tw`: one array per living tower:

| index | field |
|---|---|
| 0 | ent |
| 1 | team |
| 2, 3 | x, y |
| 4 | health |
| 5 | attack target ent (-1 none) |

- The last attack time is on the server's clock: `t` plus a constant for the replay. That constant is not
  `m_flGameStartTime`. It can be measured from the units' attack times minus `t` at the moments they change.
- No unit's attack target is networked except a tower's. For heroes and creeps it is inferred from the `p`, `a`, `b`
  and `d` lines ([attacks.md](attacks.md)).
- `vis`: each team's visibility of the frame's units as the game has it (`CDOTA_DataRadiant` / `CDOTA_DataDire`
  `m_bNPCVisibleState`: one bit per entity index). The entities a team sees are listed. On a recorded game where both
  were available it agreed with the bot scripting API's visibility about 98% of the time.

### v: vision sources

With each frame. A replay is recorded from the spectator's view, so no unit's visibility to a team is networked; these
are the things that give vision near mid.
`{"k":"v","t","tod","u":[[ent, team, x, y, z, day range, night range, kind],..],"tv":[[x, y, radius, type, obstructed],..]}`

| field | meaning |
|---|---|
| `tod` | Time of day in [0, 1) (`m_iNetTimeOfDay / 65536`, 4 decimals). Day is 0.25 to 0.75. |
| `u` | Every living unit of team 2 or 3 with a vision range and a body within `|x - y| < 4000` and `|x + y| < 7000`: heroes, creeps, towers, wards, couriers, summons. `z` is the ground height, to tell high ground from low. `kind` is 1 for an observer ward, 2 for a sentry ward, else 0. |
| `tv` | The valid fog-of-war temp viewers in the same box (`CDOTAFogOfWarTempViewers` `m_TempViewerInfo`, which carries no team), placed at `grid * 64 - 9412` (fitted to the units they appear at, to within a cell). `obstructed` is 1/0. |

### wv: ward visibility

After a `v` line that lists wards: each team's visibility of those wards (whether an enemy ward is seen), from the
same `m_bNPCVisibleState` bits. `{"k":"wv","t","2":[ENT,..],"3":[ENT,..]}`

### s: attack stats

A hero's or lane creep's attack stats when they change, written before the frame they appear in.
`{"k":"s","t","ent","v":[...]}`

| index of `v` | field |
|---|---|
| 0, 1 | damage min, damage max (`m_iDamageMin/Max`: base plus primary attribute) |
| 2 | damage bonus (`m_iDamageBonus`: from items) |
| 3 | attack range (`m_iAttackRange`, the base range) |
| 4 | base attack time |
| 5 | base armor (`m_flPhysicalArmorValue`) |
| 6 | agility (the hero's total; 0 for a creep) |

Not networked: attack speed (an attack's playback rate in its `a` line stands in), total armor, attack point and
projectile speed. The build takes the last two from dotabc's tables of the game's build (`dotaparse.vocab.unit_attack`,
[inputs.md](inputs.md) section 3).

### p: a projectile launched

`TE_Projectile`. For a ranged unit this gives its attack target at the moment it releases.

| field | meaning |
|---|---|
| `src` | Source ent |
| `tgt` | Target ent |
| `atk` | Whether it is an attack |
| `ab` | Ability ent |

### a: an animation started

`TE_UnitAnimation`. Gives the start of an attack (activities 1503-1505 are the attack activities).

| field | meaning |
|---|---|
| `e` | Ent |
| `act` | Activity |
| `rate` | Playback rate (3 decimals) |
| `cp` | Cast point (3 decimals) |

### b: a blood impact

`TE_DotaBloodImpact`. Gives a melee hit's target and side.

| field | meaning |
|---|---|
| `e` | The ent hit |
| `nx`, `ny` | The direction the hit came from (2 decimals) |

### ov: an overhead alert

`OverheadEvent`. For `OUTGOING_DAMAGE` (type 18), `src` is the attacker's controlling player and `tgt` the victim.

| field | meaning |
|---|---|
| `ty` | Message type |
| `v` | Value |
| `src` | Source player ent |
| `tgt` | Target ent |
| `tpl` | Target player ent |

### o: a player's order

`SpectatorPlayerUnitOrders`. This is what the human asked for, not what the unit did.

| field | meaning |
|---|---|
| `pl` | Player ent |
| `type` | Order type (`DOTA_UNIT_ORDER_*`: 1 move, 2 move to a unit, 3 attack-move, 4 attack, 5 cast at a point, 6 cast on a unit, 8 cast with no target, 10 hold, 15 rune pickup, 21 stop, 30 vector target position, ...) |
| `units` | The ordered units' ents |
| `tgt` | Target ent |
| `pos` | Position `[x, y]`, or `null` |
| `ab` | Ability (the ability's entity index, as in the abilities sidecar's `ai`) |
| `q` | Queued |

### d: a combat log entry

Entries of type `DAMAGE`, `DEATH`, `ABILITY`, `ITEM`, `HEAL`, `MODIFIER_ADD`, `GOLD` or `XP`. A hit is matched to its
target ent by name and health after.

| field | meaning |
|---|---|
| `type` | The entry type (the names above) |
| `att`, `tgt`, `inf` | Attacker, target and inflictor names (not ents). `inf` is `dota_unknown` for a right-click. |
| `v` | Value |
| `hp` | Target health after |
| `at`, `tt` | Attacker team, target team |

### k: a lane creep's death

The combat log's `DEATH` of a lane creep, with the creep's ent.

| field | meaning |
|---|---|
| `tick` | The log's tick |
| `ent` | The victim ent (-1 if none was found) |
| `cls` | The victim's name (the log's) |
| `team` | The victim's team |
| `killer`, `kteam` | The killer (attacker) name and team |
| `kent` | The ent of the `src` hero (-1 if `src` is not a hero) |
| `inf` | Inflictor (`dota_unknown` for a right-click) |
| `src` | The damage source name: for a summon, the hero it belongs to (an eidolon's Enigma, for example) |
| `x`, `y` | The victim's position (`NaN` if no ent was found) |
| `dt` | The tick difference to the chosen creep's death (-1 if none) |
| `tie` | The number of candidates that were equally near |

The ent is chosen among the lane creeps of that team and kind (`m`, `r`, `s`) whose `m_lifeState` left 0 no more than
2 ticks before the log's tick, or after it, and that no earlier `DEATH` claimed: the nearest in tick. On a tie (about
1% of deaths) the creep nearest the `kent` hero wins, else the lowest ent. If no creep is found within 1 s, `ent` is
-1, `x` and `y` NaN, `dt` -1.

### lh: last hits and denies

A hero's last hits and denies as the game counts them, when they change (`m_vecDataTeam.SLOT.m_iLastHitCount` and
`m_iDenyCount`, SLOT being the player resource's `m_iTeamSlot`). The last line in a span gives the span's count.
Neutrals, wards and summons killed are included, so the `k` lines can be checked against `lh` but do not add up to it.

| field | meaning |
|---|---|
| `tick` | Tick |
| `ent` | Hero ent |
| `name` | Hero name |
| `team` | Team |
| `slot` | Team slot |
| `lh`, `dn` | Last hits, denies |

## 4. The items sidecar (REPLAY.items.jsonl)

What the lane file leaves out: every hero's inventory, the modifiers on units near mid, resources, gold, trees, runes
and power-rune sight. One line per change, on the lane file's clock.

### hero

A hero first seen: `{"k":"hero","ent","class","team","pid"}` (`pid`: the player id).

### i: an inventory slot changed

Polled every 3 ticks. `{"k":"i","t","e","s","n","id","c","cd","cl","pt"}`

| field | meaning |
|---|---|
| `e` | Hero ent |
| `s` | Slot: 0-5 inventory, 6-8 backpack, 9-14 stash, 15 TP, 16 neutral |
| `n` | Item name, or `null` for an empty slot (then no further fields) |
| `id` | Item ent |
| `c` | Charges |
| `cd` | Cooldown seconds left (0 none) |
| `cl` | The cooldown's length |
| `pt` | Purchase time (server clock) |

The cooldown counts down by itself, so a line is written only when a cooldown starts or ends. The seconds left at time
`t` are `cd - (t - the line's t)`.

### i2: a slot's secondary state changed

`{"k":"i2","t","e","s","id","c2","tg"}`: `c2` secondary charges (for example the ward dispenser's sentries), `tg` the
toggle state (1/0). It is a kind of its own, so the `i` lines are unchanged by it.

### bs: a bottle's stored rune changed

`{"k":"bs","t","e","s","id","sr"}`: `sr` is `m_iStoredRuneType` (-1 none). Bottling a rune refills the charges, which
gives an `i` line as well. Its name deliberately does not start with `i`: the readers take every kind starting with
`i` as a slot line.

### m: a modifier added, updated or removed

On a hero, a lane creep near mid (the frame's creep box) or a tower.
`{"k":"m","t","e","u","a","n","ix","d","ct","st","ca","ab","lv"}`

| field | meaning |
|---|---|
| `e` | The unit's ent |
| `u` | Unit kind: `h` hero, `c` creep, `t` tower |
| `a` | 1 added (or updated: stacks, refresh), 0 removed |
| `n` | Modifier name; on a removal, the name of the last addition at the same (`e`, `ix`), `?` when the replay showed none (a removal entry carries no modifier class: parses before this rule wrote the string table's first name, `modifier_dark_carnival_balloon_thinker`, on every removal) |
| `ix` | Its index on the unit (a removal names the modifier by it) |
| `d` | Duration (additions only) |
| `ct` | Creation time, server clock (additions only) |
| `st` | Stacks (additions only) |
| `ca` | Caster ent (additions only) |
| `ab` | Ability ent (additions only) |
| `lv` | Ability level (additions only) |

Every modifier these units carry is written.

### r: a hero's resources

Once a second, on change: `{"k":"r","t","e","mm","hr","mr"}`: max mana, health regen, mana regen
(`m_flHealthThinkRegen` / `m_flManaThinkRegen`: the totals).

### g: gold

The gold of a team's player slot, once a second, on change: `{"k":"g","t","team","s","rel","unrel","earned","nw"}`:
team, slot 0-4, reliable gold, unreliable gold, total earned gold and net worth (`m_iReliableGold`,
`m_iUnreliableGold`, `m_iTotalEarnedGold`, `m_iNetWorth`).

### w: tree state

A 64-bit word of a team's tree bitset (`m_bWorldTreeState`), once a second, on change; the first time, all words:
`{"k":"w","t","team","i","v"}` (word index, value). `v` is the signed 64-bit word (bit b of word i is tree bit 64 i + b). Parses made before
this was fixed hold only the low 32 bits of each word (sign-extended) and miss the changes that touch only the high
32 bits; nothing in this package reads `w` lines, rune sight reads the tree state directly.

### u: a rune appeared or went

`{"k":"u","t","ent","a",...}`. With `a` 1 the rune appeared, with `ty` its `m_iRuneType` and its `x`, `y`, `z`. With
`a` 0 it went (picked up, bottled or expired). Runes need lines of their own because the frames' visibility bits never
cover a rune. Runes created before the clock is valid (the 0:00 runes can be created at tick 0) get their `a` 1 line at
the first tick with a valid clock: every live rune not yet written, once per entity, never twice while it lives.

### uc: the clock's origin

Once, at that first valid tick: `{"k":"uc","t","gst"}`. `gst` is `m_flGameStartTime`, so `t + gst` is the server's
game time (the bot scripting API's `GameTime()`, the clock of `GetRuneTimeSinceSeen`).

### q: power-rune spot sight

Each team's sight of the two power-rune spots, written per team when that team's view changes, from `t >= -10`. Off
with `-Ddotaparse.runefog=0`. [rune-sight.md](rune-sight.md) describes the model.
`{"k":"q","t","tm":TEAM,"a":[A0,A1],"r":[[ENT,P],..]}`

| field | meaning |
|---|---|
| `tm` | Team (2, 3) |
| `a` | `Ak` is 1 if spot k's area is visible: any visible cell of the +-100 box around the spot |
| `r` | The live runes within 400 of a power spot, each with `P` 1 if the rune's point (its cell) is visible |

Spot 0 is at world (-1640, 1112), spot 1 at (1180, -1216).

## 5. The abilities sidecar (REPLAY.abil.jsonl)

Every hero's abilities, one line per change, on the lane file's clock. The slots are read every tick, because an
ability phase can be cancelled within a few ticks. The fields cover what the bot scripting API shows of a visible
enemy's ability (`IsInAbilityPhase`, level, mana cost, `IsFullyCastable` from cooldown and mana) and more.

### hero

A hero first seen: `{"k":"hero","ent","class","team","pid"}`.

### ab: a slot changed

A slot of a hero's `m_vecAbilities` changed.
`{"k":"ab","t","e","s","ai","n","l","ph","mc","cl","cd","tg","au","hd","ac","ch","cr","cs"}`

| field | meaning |
|---|---|
| `e` | Hero ent |
| `s` | Slot |
| `ai` | The ability's entity index (what the lane file's `o` lines name as `ab`) |
| `n` | Ability name |
| `l` | Level |
| `ph` | In ability phase (1/0) |
| `mc` | Mana cost |
| `cl` | Cooldown length |
| `cd` | Cooldown left (seconds) |
| `tg` | Toggle state |
| `au` | Autocast state |
| `hd` | Hidden |
| `ac` | Activated |
| `ch` | Charges |
| `cr` | Charge restore time left |
| `cs` | Cast start time (server clock) |

- `cd` counts down by itself. A line is written only when another field changes, or when `cd` leaves its predicted
  countdown by more than 0.15 s (a new cooldown, a refresh, a reduction). A reader takes `cd - (t - t_line)`, floored
  at 0.
- `cr` and `cs` are not watched: their values are those at the line's tick. `cs` changes together with `ph`, and `cr`
  counts down between lines.
- A phase that a click starts is usually written in the click's own tick, so its `ab` line and the `o` line share a
  timestamp.

### gone: a slot emptied

`{"k":"gone","t","e","s"}`

## 6. The parser process

### ParseServe

`ParseServe` runs the lane, items and abilities parsers together in one pass over each replay.

```bash
java --enable-native-access=ALL-UNNAMED -Xmx4g -Ddotaparse.until=UNTIL_S -Ddotaparse.fow=FOW_FILE \
     -cp 'parser/target/classes:parser/target/deps/*' dotaparse.replay.ParseServe THREADS UNTIL_S < paths
```

- **Input.** Replay paths on stdin, one per line, parsed `THREADS` at a time. Each path must end in `.dem`; its stem
  names the outputs.
- **Output files.** Each of the three files is written to a `.tmp` file and renamed into place only when the parse
  succeeds. On a failure the `.tmp` files are deleted.
- **Protocol on stdout.** One line per replay, flushed:

  | line | meaning |
  |---|---|
  | `PARSE OK path seconds bytes` | `seconds`: the parse time. `bytes`: the replay's byte position where the pass ended, just past the packet holding the first tick past `UNTIL` (-1 if unknown). That prefix is all a later parse to the same `UNTIL` needs, so a caller may truncate the replay there. |
  | `PARSE FAIL path why` | The reason, on one line |

- **End of a pass.** The first tick past `UNTIL` ends the pass for all three parsers. A replay that ends before
  `UNTIL` is a failure unless `-Ddotaparse.partial=1`.

`dotaparse.parse.Parser` starts this JVM and matches the answers to the requests.

### System properties

| property | default | meaning |
|---|---|---|
| `-Ddotaparse.until=S` | 600 | The horizon of the items and abilities parsers. Under `ParseServe` it must equal the `UNTIL_S` argument (the lane parser takes its horizon from the argument), or `ParseServe` refuses to start. |
| `-Ddotaparse.partial=1` | off | A replay that ends before `UNTIL` is not a failure (`1` or `true`) |
| `-Ddotaparse.fow=FILE` | none | The packed fog map file, gzip-compressed when its name ends `.gz` ([inputs.md](inputs.md)). Required unless rune sight is off. |
| `-Ddotaparse.fowhalf=H` | 9472 | Half-width of the fog grid in world units (the stock map's 296 x 296 grid of 64-unit cells). It can be set smaller. |
| `-Ddotaparse.runefog=0` | on | Turns rune sight off: no `q` lines, and no fog file is read |
| `-Ddotaparse.fogstat=true` | off | Prints counters of the rune-sight model to stderr after each replay (read with `Boolean.getBoolean`, so it takes `true`, not `1`) |

### Standalone parsers

Each parser also runs on its own:

- `java ... dotaparse.replay.Lane REPLAY.dem OUT.jsonl [UNTIL_S]` (default 600).
- `java ... dotaparse.replay.Items [THREADS] < paths` prints `ITEMS OK path seconds` or `ITEMS FAIL path why` per replay.
- `java ... dotaparse.replay.Abilities [THREADS] < paths` prints `ABIL OK path seconds` or `ABIL FAIL path why`.

The items and abilities parsers write `DEMO.items.jsonl` and `DEMO.abil.jsonl` through a `.tmp` file.
