# The pipeline

This document walks through the steps from a replay to a merged conversion directory. Each step is a Python module
run as `python -m dotaparse.<module>`. `dotaparse.pipeline.build_pack` chains the per-pack steps, and
`scripts/build_pack.py` wraps it for one pack tar. The code is the reference: where this text and the code disagree,
the code wins.

Contents

1. [Overview](#1-overview)
2. [Parse](#2-parse)
3. [Packs and manifests](#3-packs-and-manifests)
4. [Datacheck](#4-datacheck)
5. [Build](#5-build)
6. [Convert shard](#6-convert-shard)
7. [Attacks](#7-attacks)
8. [build_pack: one pack end to end](#8-build_pack-one-pack-end-to-end)
9. [Merge](#9-merge)
10. [The recipe and its environment variables](#10-the-recipe-and-its-environment-variables)

---

## 1. Overview

| step | command | input | output |
|---|---|---|---|
| parse | `scripts/parse.py`, `dotaparse.parse.Parser` | `ID.dem` | `ID.jsonl`, `ID.items.jsonl`, `ID.abil.jsonl` ([raw-format.md](raw-format.md)) |
| datacheck | `python -m dotaparse.datacheck pack` | a manifest and the raw files | one JSON line per game, then one pack line |
| build | `python -m dotaparse.build build` | raw-file directories with manifests | a built directory: `train/`, `test/` ([built-tables.md](built-tables.md)) |
| convert shard | `python -m dotaparse.convert shard` | tars of built directories, manifests | a conversion shard |
| attacks | `python -m dotaparse.attacks games` / `merge` | a shard's `episodes.json`, the raw lane files | the shard's `attacks.parquet` ([attacks.md](attacks.md)) |
| merge | `python -m dotaparse.convert merge` | shards, in order | one conversion directory |

The conversion directory is the format specified in dotabc's
[docs/spec.md](https://github.com/lasthitlab/dota-bc-bot/blob/main/docs/spec.md).

## 2. Parse

The parser is one long-running JVM (`dotaparse.replay.ParseServe`). It reads replay paths on stdin, parses `THREADS` of
them at a time to `UNTIL` seconds of game time, and for `REPLAY.dem` writes `REPLAY.jsonl`, `REPLAY.items.jsonl` and
`REPLAY.abil.jsonl` beside it. The three files come from one pass over the replay: the lane parser, the items parser
and the abilities parser run together, so every replay is read and decoded once. The protocol and the system
properties are in [raw-format.md](raw-format.md#6-the-parser-process).

```bash
python scripts/parse.py [--until 360] [--threads N] [--fow FILE] [--xmx 4g] REPLAY.dem ...
```

- Compressed replays (`.dem.bz2`, `.dem.zst`) are decompressed next to themselves first. A cut replay is fine: the
  decompressor stops at its end, and the parse only needs the replay up to `UNTIL`.
- The fog tables are required (`--fow` or `$DOTAPARSE_FOW`, [inputs.md](inputs.md)).
- Defaults: `--until 360`, `--threads 2`, `--xmx 4g`.
- Per replay the script prints one JSON line: `replay`, `build` (`dotaparse.parse.dem_build`: the server build number
  from the replay header), `parse` (`OK` / `FAIL`), `why` (for `OK`, the parse seconds and the byte position where the
  pass ended), and for a parsed replay:
  - `clock_ok`: the frame clock only rises,
  - `heroes_ok`: exactly 10 hero lines,
  - `pair`: the mid pair (`dotaparse.mid.mid_pair`), or `null`.

From Python, `dotaparse.parse.Parser(until, threads, fow, xmx)` starts the JVM. `run(path)` is thread-safe and returns
`("OK", "seconds bytes")` or `("FAIL", why)`. `close()` ends the JVM.

### The mid pair

A hero laned mid when, in at least 60% of the frames from 30 s to 300 s, it stood in its own team's mid lane:
`-400 < along < 3300` and `|across| < 1000` in the lane frame from its team's mid tier 1 toward the other team's.
Frames where the hero is dead count as out of the lane. A game is a 1v1 mid when exactly one hero of each team laned mid.
The pair is `{team: hero class without CDOTA_Unit_Hero_}`.

## 3. Packs and manifests

The per-pack steps work on a **pack**: a directory (or, for `scripts/build_pack.py`, a tar) of raw files plus a
**manifest**.

- The raw files of a game are `ID.jsonl`, `ID.items.jsonl` and `ID.abil.jsonl`, where `ID` is a numeric game id.
- `scripts/build_pack.py` reads a tar whose members are `ID.jsonl.zst`, `ID.items.jsonl.zst` and `ID.abil.jsonl.zst`
  at the tar's root (a `./` prefix is allowed). It unpacks only the games in the manifest, and every one of them must
  have all three files.
- The manifest is JSON: `{"games": [{"id", "build", "pair", ...}], "pack": name}`.

| field | read by | meaning |
|---|---|---|
| `id` | all steps | The game id, the stem of its raw files |
| `pair` | datacheck, build | The mid pair, `{"2": radiant hero, "3": dire hero}`, class names without `CDOTA_Unit_Hero_` |
| `build` | convert shard | The game's server build. It selects the static KV set recorded in `meta.json` `ep_meta` (`dotaparse.convert.KVS`). A build outside every set fails the shard. |
| `start_time`, `rank` | datacheck | Optional; copied into its game lines |

## 4. Datacheck

```bash
python -m dotaparse.datacheck pack MANIFEST DIR [ABIL_DIR] [--until 360]
```

It prints one JSON line per game, `{"id", "fail": [check names], "m": {measurements}, "pair", "pack", ...}`, then a
pack line. A game fails when any exact check fails:

| check | rule |
|---|---|
| `json` | Every line of the three files parses. NaN and Infinity are refused. A missing file fails here. |
| `heroes` | 10 hero lines in each file, distinct entities, the same class and team in all three |
| `clock` | Lane frames strictly increasing, the first at or before 0, the last at or past `UNTIL - 1`, no gap over 1 s in `0..UNTIL` |
| `span` | The items file's gold lines (once a second) reach `UNTIL - 1`. The abilities file starts at or before 0 and stays within `UNTIL + 0.1`. |
| `pair` | `mid_pair` on the lane file equals the manifest's pair |
| `names` | Every ability line of the mid heroes names its ability (not `?`) |
| `learnt` | Each mid hero has an ability above level 0 by 60 s |

The measurements (`m`) are for corpus summaries and fail nothing: the mid heroes' orders and longest gap between
orders, frame gaps over 0.2 s, cast-log lines matched to ability-phase edges, completed phases' duration less the KV
cast point, cancelled phases, cast-name joins, talents and hidden slots, and per-ability cast counts.

The pack line counts duplicate ids and games missing from a file kind or extra files of a kind. `build_pack` treats a
non-empty pack-level `fail` as an error, not as a bad game.

## 5. Build

```bash
python -m dotaparse.build build OUT DIR... [--heroes Nevermore,Lina,...] [--exclude FILE]
```

- `DIR` is a pack directory: a `manifest` file plus each game's three raw files.
- `--heroes` keeps only the games with one of the named heroes in the pair, and only those heroes' sides (default all).
- `--exclude` names a file of game ids to skip, one per line (datacheck's failures).
- `$DOTAPARSE_GROUND` must name the ground-height grid ([inputs.md](inputs.md)).

Every game gives two episodes, one per mid hero's side. With the default recipe (`DOTAPARSE_V6=1`) an episode covers
true game time 0 to `UNTIL` from the horn, at one step per 0.1 s. A game is left out, and counted in
`skipped_games.json`, when it is in the exclude list (`excluded`), its frame clock does not rise strictly
(`clock`), or its first frame cannot be the horn (`horn_origin`).

Matches are split by the sha1 of their id. A tenth go to `test` (fold -1) and the rest to `train` with folds 0-3.
Both sides of a match share the split. The build writes `OUT/train` and `OUT/test`, each with the tables in
[built-tables.md](built-tables.md), and prints a summary line per split (`train: ...`, `test: ...`).

What happens to the clicks before they become step labels, in order:

1. Each click goes to the last step whose frame is before the click (the bot sees, then orders).
2. Vector casts are paired with their vector order ([vector-casts.md](vector-casts.md)).
3. A rune pickup on a power-spot rune becomes an attack label on that spot's row ([rune-sight.md](rune-sight.md)).
4. A cast click on an ability already in its wind-up is dropped (the repeat changes nothing in game).
5. An attack click on the same target as the last kept order, itself an attack, within 0.5 s of that run's latest
   click is dropped.
6. The cleaning rules of `dotaparse.clean_labels` run (section 10).
7. Of several orders in one step, the latest is the label (`stepdata.step_rows`).

## 6. Convert shard

```bash
python -m dotaparse.convert shard --out SHARD [--tmp DIR] [--manifest M ...] PREFIX=TAR ...
python -m dotaparse.convert convert DIR... --out OUT [--workers N]
```

`shard` extracts each tar of built directories under a temporary directory (`--tmp`), at `PREFIX`, and converts the
directories with a non-empty `episodes.json` (sorted within a tar, the tars in the order given). It writes:

- the track streams, label arrays, `episodes.json`, `meta.json` and the sidecar tables
  ([built-tables.md](built-tables.md#8-the-conversion-shard));
- `dirs.txt`: the source directories relative to the extraction root (`PREFIX/...`), the same list as `meta.json`
  `dirs`;
- with `--manifest`: `meta.json` `ep_meta`, one row `[match, build, kvs]` per game.

A set of tars with no non-empty directory gives an empty shard: an empty `dirs.txt` and an `empty` marker, which the
merge skips. `convert` does the same for directories already on disk, without `dirs.txt` or `ep_meta`.

The conversion stores every modifier name and no static KV values. dotabc applies the modifier subset and the
per-build KV values at load time, so `meta.json` `input.mod_keep` and `input.kv_md5` are null.

## 7. Attacks

```bash
python -m dotaparse.attacks games EPISODES.json LANE_DIR PART.parquet        one part's games -> PART.parquet
python -m dotaparse.attacks merge EPISODES.json OUT.parquet PART.parquet ...  the parts -> attacks.parquet
python -m dotaparse.attacks stats LANE_FILE                                   one game's match counts
```

`games` reads the raw lane file (`ID.jsonl` or `ID.jsonl.zst`) of every game of the shard's `episodes.json` found in
`LANE_DIR`. It writes the part's rows, plus `PART.done.npy` (the episodes done), and prints
`attacks games: ...; {stats}`. `merge` refuses a game in two parts or a game in none, and writes the rows sorted by
`(ep, s0)`. The method is in [attacks.md](attacks.md).

## 8. build_pack: one pack end to end

```bash
python scripts/build_pack.py PARSE_TAR MANIFEST OUT [--games IDS_FILE] [--name NAME] [--prefix P]
```

- `NAME` defaults to the tar's name up to its first dot.
- `--games` keeps only the listed game ids.
- `--prefix` sets the shards' directory prefix (default `NAME`).

The script unpacks the games' raw files into `OUT/wNAME/raw/` (decompressed; `OUT/wNAME` must not exist yet) and calls
`dotaparse.pipeline.build_pack`, which runs each step in its own Python process so that a build's peak memory returns
to the system when the step ends:

1. It writes `raw/manifest` and runs datacheck on every game. The failing games are listed in the result's `fail`
   (and in `OUT/wNAME/excl`) and left out.
2. It cuts the kept games into `k = ceil(games / chunk)` chunks, `chunk` = 10 by default. Game `i` of the kept list
   goes to chunk `i % k`. Each chunk gets an input directory `in/cK` (its manifest and symlinks to the raw files).
3. For each chunk:
   - build `out/cK` (`train/` and `test/`);
   - tar it and convert it into the shard `out7/cK` (`convert shard` with the chunk's manifest, so `ep_meta` is
     written);
   - unless the shard is empty, run `attacks games` on the chunk's raw lane files and `attacks merge` into
     `out7/cK/attacks.parquet`. A non-empty shard with no attacks rows is an error.
4. It removes `in/`.

The script then writes three files:

| file | content |
|---|---|
| `OUT/NAME.built7.tar` | `out/`: every chunk's built directory (`cK/train`, `cK/test`) |
| `OUT/NAME.shard7.tar` | `out7/`: every chunk's shard (`cK/`) |
| `OUT/NAME.json` | `{"fail": {game id: [checks]}, "towers", "until", "out": the build's summary lines, "shard7": per chunk {"c", "G", "rows": row counts of kills / vecs / attacks / items, "attacks_stats", "s"} or {"c", "empty": true}}` |

`OUT/wNAME` (`raw/`, `out/`, `out7/`) is kept for inspection.

## 9. Merge

```bash
python -m dotaparse.convert merge --out OUT SHARD ...
```

The merge writes what one `convert` of all the shards' directories would write, apart from the npz files' zip
timestamps:

- Empty shards are skipped. Every other shard must be finished (`done`) and converted with the same settings and code:
  the same `meta.json` `input` apart from `episodes_md5`, the same `T`, and the same stream files with the same dtypes
  and row shapes.
- `OUT` must be absent or empty.
- The streams are concatenated in shard order. The block counts, `blocks.npy`, `fi.npy` and `episodes.json` are
  renumbered, and the `small_*.npz` arrays are padded to the longest game.
- The sidecars (`items`, `item_labels`, `kills`, `vecs`, `attacks`) are concatenated with `ep` renumbered. A label
  table (`kills`, `vecs`, `attacks`) present in some shards only is an error.
- `ep_meta` must be in every shard or in none.
- `dirs.txt` and `meta.json` `dirs` are the shards' `dirs.txt` lines, in order.

Shard order fixes the game order of the merged conversion.

## 10. The recipe and its environment variables

`dotaparse.pipeline.Recipe` holds the builder settings, passed to the step processes as environment variables (on top
of the caller's environment). The defaults are the settings the published data uses.

| Recipe field | variable | default | meaning |
|---|---|---|---|
| `until` | `DOTAPARSE_UNTIL` | `360` | Seconds of game time read by datacheck and the build |
| `towers` | `DOTAPARSE_TOWERS` | `1` | The mid tier 1 and 2 towers as unit rows |
| `horn` | `DOTAPARSE_HORN` | `1` | Episodes start at the horn (the game clock's zero) |
| `v6` | `DOTAPARSE_V6` | `1` | The whole-game build: one episode per (match, side), the world-frame columns, fog memory, vitals, rune spots and kills. The conversion reads this build. With `0` the build writes 30 s windows instead. |
| `min_share` | `DOTAPARSE_MIN_SHARE` | `0` | Windows only (`V6=0`): the share of steps a window needs. Unused by the whole-game build. |
| `clean` | `DOTAPARSE_CLEAN` | `all` | The label-cleaning rules (below), comma-separated, or `all` |
| `chunk` | (none) | `10` | Games per built chunk and shard |

Two more variables name the required inputs ([inputs.md](inputs.md)):

| variable | read by | meaning |
|---|---|---|
| `DOTAPARSE_FOW` | `dotaparse.parse.Parser`, `scripts/parse.py` | The packed fog tables, passed to the JVM as `-Ddotaparse.fow` |
| `DOTAPARSE_GROUND` | the build (`dotaparse.obs.ground_grid`) | The ground-height grid JSON |

### The cleaning rules (DOTAPARSE_CLEAN)

The rules rewrite a hero's clicks before they become step labels. They run in this order, after the rune pickups,
wind-up repeats and attack repeats:

| rule | what it does |
|---|---|
| `stophold` | Stop becomes hold. The two behave the same in game. |
| `rep` | A repeated click collapses to the first click of its run when no other order of the hero lies between them: an attack on the same target, a move or attack-move to exactly the same point, or a run of stop / hold. |
| `amove` | An attack-move click becomes a move label at its step, aimed at the unit the hero then attacked, plus an attack label on that unit at the start of the hero's first swing after the click, if no other order lies between. With no such swing, or the unit unresolved, only the move is kept, to the click's own point. |
| `implicit` | A self-acquired swing (the last order was a move, stop or hold, at least 0.15 s before, nothing between) becomes an attack label at the swing's start. Only the first such swing is labelled, then each later one on a new target. |
| `mask` | Sets the steps' `lm` column (1: no type, cell or target loss) on move-to clicks and on inserted attacks whose target is unresolved or not among the step's unit rows. Without `mask` such attacks are not inserted. |

A swing's target is read from its release: a ranged hero's attack projectile (`p` line), or for a melee hero the
outgoing-damage overhead alert (`ov`, type 18) from its controlling player. The active rules and their counts are
written to the built directory's `flags`.
