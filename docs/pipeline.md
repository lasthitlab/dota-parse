# The pipeline

This document walks through the steps from a replay to a merged Track Store, the format dota-bc-bot trains on. Each step is a Python module
run as `python -m dotaparse.<module>`. `dotaparse.pipeline.build_pack` chains the per-pack steps, and
`scripts/build_pack.py` wraps it for one pack tar. The code is the reference: where this text and the code disagree,
the code wins.

Contents

1. [Overview](#1-overview)
2. [Parse](#2-parse)
3. [Packs and manifests](#3-packs-and-manifests)
4. [Datacheck](#4-datacheck)
5. [Build](#5-build)
6. [The Track Store](#6-the-track-store)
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
| build | `python -m dotaparse.build build`, `dotaparse.pipeline.build_pack` | raw-file directories with manifests | a built directory (`train/`, `test/`) or a Track Store shard ([built-tables.md](built-tables.md)) |
| attacks | inside the build; standalone `python -m dotaparse.attacks games` / `merge` | episodes, the raw lane files | `attacks.parquet` ([attacks.md](attacks.md)) |
| merge | `python -m dotaparse.track merge` | Track Store shards, in order | one Track Store, optionally packed |

The Track Store's stream format is specified in dota-bc-bot's
[docs/spec.md](https://github.com/lasthitlab/dota-bc-bot/blob/main/docs/spec.md). Step labels are not made here: the
build writes every order and swing losslessly and dota-bc-bot's `dotabc.labels` cleans them into labels.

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
- The fog map file is `--fow` or `$DOTAPARSE_FOW` when given, else the shipped one of each replay's map, by the build
  in its header ([inputs.md](inputs.md)). One parser JVM runs per fog file.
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
| `build` | datacheck, build | The game's server build. It selects the static KV set and the map (`dotatables`), recorded in the Track Store's `meta.json` `ep_meta`. A build outside every set fails. |
| `start_time`, `rank` | datacheck | Optional; copied into its game lines |

## 4. Datacheck

```bash
python -m dotaparse.datacheck pack MANIFEST DIR [--until 360]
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
python -m dotaparse.build build OUT DIR... [--heroes Invoker,QueenOfPain,...] [--exclude FILE]
```

- `DIR` is a pack directory: a `manifest` file plus each game's three raw files.
- `--heroes` keeps only the games with one of the named heroes in the pair, and only those heroes' sides (default all).
- `--exclude` names a file of game ids to skip, one per line (datacheck's failures).
- The ground-height grid is the shipped one of each game's map, picked by the manifest record's `build`
  (`dotaparse.maps`), or `$DOTAPARSE_GROUND` ([inputs.md](inputs.md)).

Every game gives two episodes, one per mid hero's side. An episode covers the whole game: true game time 0 to
`UNTIL` from the horn, at one step per 0.1 s. A game is left out, and counted in `skipped_games.json`, when it is in
the exclude list (`excluded`), its frame clock does not rise strictly (`clock`), or its first frame cannot be the horn
(`horn_origin`).

Matches are split by the sha1 of their id. A tenth go to `test` (fold -1) and the rest to `train` with folds 0-3.
Both sides of a match share the split. The build writes `OUT/train` and `OUT/test`, each with the tables in
[built-tables.md](built-tables.md), and prints a summary line per split (`train: ...`, `test: ...`).

What the build does with our hero's clicks (orders.parquet, [built-tables.md](built-tables.md#3-ordersparquet-swingsparquet)):

1. Each click goes to the last step whose frame is before the click (the bot sees, then orders).
2. Vector casts are paired with their vector order ([vector-casts.md](vector-casts.md)).
3. A rune pickup on a power-spot rune is stored as an attack on that spot's row ([rune-sight.md](rune-sight.md)).
4. A cast click on an ability already in its wind-up is flagged (`windup` 1), not dropped.

Nothing is dropped or merged. The rest of the label path (attack repeats, the cleaning rules, one label per step) is
dota-bc-bot's `dotabc.labels.clean`.

## 6. The Track Store

With `fmt="track"` the build writes its tables into a Track Store shard instead of a built directory: the dense
tables (units, modifiers, abilities, globals) as track streams in blocks of 300 steps, the event tables beside them as
Parquet ([built-tables.md](built-tables.md#8-the-track-store)). The ground-height rings are derived from the map's
ground grid at this point. The store keeps every modifier name and no static KV values: dotabc applies the modifier
subset and the per-build KV values at load time.

## 7. Attacks

```bash
python -m dotaparse.attacks games EPISODES.json LANE_DIR PART.parquet        one part's games -> PART.parquet
python -m dotaparse.attacks merge EPISODES.json OUT.parquet PART.parquet ...  the parts -> attacks.parquet
```

The build computes `attacks.parquet` for its own episodes while it reads each lane file. The two commands do the
same for an existing `episodes.json`: `games` reads the raw lane file (`ID.jsonl`) of every game found in `LANE_DIR`, with
the melee distances of the game's KV set (its build in `LANE_DIR/manifest`). It writes the part's rows, plus `PART.done.npy` (the episodes done), and prints
`attacks games: ...; {stats}`. `merge` refuses a game in two parts or a game in none, and writes the rows sorted by
`(ep, s0)`. The method is in [attacks.md](attacks.md).

## 8. build_pack: one pack end to end

```bash
python scripts/build_pack.py PARSE_TAR MANIFEST OUT [--games IDS_FILE] [--name NAME] [--prefix P] [--workers N] [--view R] [--fmt parquet|track]
```

- `NAME` defaults to the tar's name up to its first dot.
- `--games` keeps only the listed game ids.
- `--prefix` sets the chunks' directory prefix (default `NAME`).
- `--workers` sets the worker processes (default the CPU count, or `$DOTAPARSE_WORKERS`); `--view` the creep
  observation radius (default 3200); `--fmt` the output (default `parquet`).

The script unpacks the games' raw files into `OUT/wNAME/raw/` (decompressed; `OUT/wNAME` must not exist yet) and calls
`dotaparse.pipeline.build_pack`:

1. It writes `raw/manifest` and checks the pack's membership (datacheck's pack-level check).
2. It cuts the games into `k = ceil(games / chunk)` chunks, `chunk` = 10 by default; game `i` goes to chunk `i % k`.
3. Each chunk runs in a worker process: datacheck on each game, then the build of the games that pass, each lane file
   read once (datacheck, the build and the attacks share the parse). It writes `out/cK` (parquet) or `shards/cK`
   (track). A non-empty chunk with no attacks rows is an error.
4. The failing games are listed in the result's `fail` and in `OUT/wNAME/excl`. When a game failed in a pack of several
   chunks, the chunks are rebuilt from the kept games, so the chunking is the same as with those games left out.

The script then writes two files:

| file | content |
|---|---|
| `OUT/NAME.built.tar` | `out/` or `shards/`: every chunk (`cK/`) |
| `OUT/NAME.json` | `{"fail": {game id: [checks]}, "until", "out": the build's summary lines, "chunks": per chunk {"c", "G", "attacks_rows", "attacks_stats", "s"} or {"c", "empty": true}}` |

`OUT/wNAME` (`raw/` and the chunks) is kept for inspection.

## 9. Merge

```bash
python -m dotaparse.track merge --out OUT [--out-pack NNNN.tar] SHARD ...
```

The shards are concatenated in the order given: the streams, block counts, `blocks.npy`, `fi.npy`, `episodes.json`,
the event Parquets and `ep_meta`, with `ep` renumbered. Every shard must have the same vocabulary hash and layout
version. `--out-pack` also writes the store as one pack (`dotaparse.pack`; the format is dota-bc-bot's
[docs/pack.md](https://github.com/lasthitlab/dota-bc-bot/blob/main/docs/pack.md)). Shard order fixes the game order.

## 10. The recipe and its environment variables

`dotaparse.pipeline.Recipe` holds the builder settings, passed to the step processes as environment variables (on top
of the caller's environment). The defaults are the settings the published data uses.

| Recipe field | variable | default | meaning |
|---|---|---|---|
| `until` | `DOTAPARSE_UNTIL` | `360` | Seconds of game time read by datacheck and the build |
| `chunk` | (none) | `10` | Games per built chunk |
| `view` | `DOTAPARSE_VIEW` | `3200` | The creep observation radius around our hero |

Two more variables override the shipped map data ([inputs.md](inputs.md)) for every build:

| variable | read by | meaning |
|---|---|---|
| `DOTAPARSE_FOW` | `dotaparse.parse.Parser`, `scripts/parse.py` (`dotaparse.maps.fow_file`) | The packed fog map file, passed to the JVM as `-Ddotaparse.fow` |
| `DOTAPARSE_GROUND` | the build (`dotaparse.maps.ground_file`) | The ground-height grid JSON |

### The cleaning rules

The label cleaning rules (`stophold`, `rep`, `amove`, `implicit`, `mask`) moved to dota-bc-bot with the rest of the
label path; they are described in `dotabc.labels.clean`. The build writes what they read: orders.parquet (every click
with its source fields) and swings.parquet (each swing's start and target).
