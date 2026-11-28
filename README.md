<div align="center">

# dota-parse

**Dota 2 replays to behaviour-cloning tables and the streams dotabc loads**

<a href="LICENSE"><img alt="Code License" src="https://img.shields.io/badge/Code_License-MIT-f5de53"/></a>
<img alt="Java" src="https://img.shields.io/badge/Java-21%2B-c23c2a"/>
<img alt="Python" src="https://img.shields.io/badge/Python-3.12%2B-c23c2a"/>

</div>

---

## Table of Contents

1. [Introduction](#1-introduction)
2. [The pipeline](#2-the-pipeline)
3. [Installation](#3-installation)
4. [Map data](#4-map-data)
5. [Quick Start](#5-quick-start)
6. [Documentation](#6-documentation)
7. [License](#7-license)

## 1. Introduction

dota-parse turns Dota 2 replays of 1v1 mid-lane games into the behaviour-cloning data that the sibling package
[dotabc](https://github.com/lasthitlab/dota-bc-bot) trains on. A Java parser (`parser/`, built on
[clarity](https://github.com/skadistats/clarity)) reads each replay once and writes three JSON-lines files per game.
The Python package `dotaparse` checks those files, builds them into per-step Parquet tables seen from each mid
hero's side, and converts the tables into the track-stream format that dotabc reads. Every step pairs what a bot could
observe at that moment (the replay's state, limited to what the game's bot scripting API also exposes, under the
team's own fog of war) with the order the human player gave. The stream format itself is specified in dotabc's
[docs/spec.md](https://github.com/lasthitlab/dota-bc-bot/blob/main/docs/spec.md); this repository documents how it is
produced.

## 2. The pipeline

```
replay .dem
  -> Java parser (dotaparse.replay.ParseServe)          one pass per replay, to UNTIL seconds of game time
  -> raw files per game                                 ID.jsonl (lane), ID.items.jsonl, ID.abil.jsonl
  -> datacheck (dotaparse.datacheck)                     exact checks; failing games are left out
  -> build (dotaparse.build)                             built directories: train/ and test/ Parquet tables
  -> convert shard (dotaparse.convert shard)             track streams, labels, sidecars, meta.json
  -> attacks (dotaparse.attacks games + merge)           attacks.parquet in the shard
  -> merge (dotaparse.convert merge)                     all shards -> one conversion directory
  -> dotabc                                              loads the merged conversion
```

`scripts/parse.py` runs the first two steps on local replays. `scripts/build_pack.py` runs datacheck, build, convert
shard and attacks on one pack of parsed games. The merge runs once over the shards of all packs.
[docs/pipeline.md](docs/pipeline.md) describes each step.

## 3. Installation

### Requirements

- Python 3.12+ and [uv](https://docs.astral.sh/uv/) (or pip)
- Java 21+ and Maven, for the parser
- `zstd` and `tar` on the `PATH` (packs are zstd-compressed tars); `bzip2` for `.dem.bz2` replays

### Python package

```bash
git clone https://github.com/lasthitlab/dota-parse.git
cd dota-parse
uv sync                  # installs dotaparse and dotabc at the commit pinned in pyproject.toml
uv sync --extra test     # with pytest
```

With pip, install dotabc at the pinned commit first. The commit is the `rev` of `dotabc` under `[tool.uv.sources]` in
`pyproject.toml`:

```bash
pip install "dotabc @ git+https://github.com/lasthitlab/dota-bc-bot@REV"   # REV from pyproject.toml
pip install -e .
```

The pin matters: dotabc owns the id vocabularies and the per-build game tables, and every built directory records the
vocabularies' hash, which the conversion and the trainer check.

### Parser

```bash
mvn -q -f parser/pom.xml package dependency:copy-dependencies -DoutputDirectory=target/deps
```

This writes `parser/target/classes` and `parser/target/deps/`, the class path that `dotaparse.parse` uses.

### Tests

```bash
uv run pytest tests
```

The tests check the layout constants and vocabularies against dotabc, and the parser driver's helpers and the
fog-map packer on synthetic files, and that the shipped map data loads.

## 4. Map data

Two inputs are derived from the game's map: the fog-of-war map file and the ground-height grid.
[docs/inputs.md](docs/inputs.md) gives their formats. They are shipped in `maps/`, one directory per map archive
(`game/dota/maps/dota.vpk`), extracted by `scripts/map_extract.py` ([docs/map-extract.md](docs/map-extract.md)). The
parser and the build pick them by the game build (`dotaparse.maps`), as the KV sets are picked:

| builds | map data |
|---|---|
| 6980-6993, 6995-6997 (the 7.42 map, `dota.vpk` sha256 `7fc24ff1...`) | `maps/7fc24ff13fcbe684/` |

| input | used by | override |
|---|---|---|
| Fog-of-war map file (`fow.bin.gz`) | the parser's rune-sight model | `--fow FILE` / `$DOTAPARSE_FOW` (the JVM's `-Ddotaparse.fow`) |
| Ground-height grid (`ground.json.gz`) | the build's ground-ring inputs | `$DOTAPARSE_GROUND` |

For a build no shipped map covers, extract the map of its `dota.vpk` and set both variables. The data must describe
the map of the game version the replays were recorded on. The vocabularies and per-build tables, the per-hero and
creep attack values among them, come from dotabc.

## 5. Quick Start

```bash
# 1. parse: REPLAY.dem -> REPLAY.jsonl, REPLAY.items.jsonl, REPLAY.abil.jsonl beside it
uv run python scripts/parse.py --until 360 --threads 2 replays/*.dem
```

`scripts/parse.py` prints one JSON line per replay: `replay`, `build` (the server build from the replay header),
`parse` (`OK` or `FAIL`), `why`, and for a parsed replay `clock_ok`, `heroes_ok` and `pair`, the mid pair
(`{"2": radiant hero, "3": dire hero}`, class names without `CDOTA_Unit_Hero_`; `null` when the game is not a 1v1 mid).
Name each replay by a numeric game id (`1234.dem`); the id is the file stem in every later step.

```bash
# 2. a pack: the raw files zstd-compressed at the root of one tar, plus a manifest
cd replays && zstd -q 1234.jsonl 1234.items.jsonl 1234.abil.jsonl && tar -cf ../mypack.parse.tar 1234.*.zst && cd ..
cat > mypack.json <<'EOF'
{"games": [{"id": 1234, "build": 6987, "pair": {"2": "Nevermore", "3": "Lina"}}]}
EOF

# 3. datacheck, build, convert shard and attacks: out/mypack.built.tar, out/mypack.shards.tar, out/mypack.json
uv run python scripts/build_pack.py mypack.parse.tar mypack.json out

# 4. merge the shards of every pack into one conversion
mkdir -p shards/mypack && tar -C shards/mypack -xf out/mypack.shards.tar
uv run python -m dotaparse.convert merge --out conv shards/mypack/c*
```

Each manifest record needs `id`, `build` and `pair`. `build` must fall in one of the KV sets that
`dotaparse.convert.KVS` lists, or the shard fails. `conv/` is a conversion directory that dotabc's `WholeStream` reads.

## 6. Documentation

- [docs/pipeline.md](docs/pipeline.md): every step, its command, its inputs and outputs, the default recipe and its
  environment variables, chunking and the merge.
- [docs/raw-format.md](docs/raw-format.md): the three raw files of a game, every line kind and field, the parser's
  stdin/stdout protocol and its system properties.
- [docs/built-tables.md](docs/built-tables.md): the built directory's Parquet tables and files, and the conversion
  shard.
- [docs/inputs.md](docs/inputs.md): the fog-of-war tables, the ground-height grid, and what comes from dotabc.
- [docs/map-extract.md](docs/map-extract.md): how the shipped map data is extracted from `dota.vpk`.
- [docs/rune-sight.md](docs/rune-sight.md): the power-rune spot records and the fog-of-war model behind them.
- [docs/attacks.md](docs/attacks.md): the attack labels (who attacks whom) and their limits.
- [docs/vector-casts.md](docs/vector-casts.md): the vector-cast labels.
- [dotabc docs/spec.md](https://github.com/lasthitlab/dota-bc-bot/blob/main/docs/spec.md): the conversion (stream)
  format that dotabc loads.

### File structure

```
.
├── parser
│   ├── pom.xml                     # Maven build (clarity, Java 21)
│   └── src/main/java/dotaparse/replay
│       ├── ParseServe.java         # One JVM, one pass per replay: Lane + Items + Abilities
│       ├── Lane.java               # The lane file (ID.jsonl)
│       ├── Items.java              # The items sidecar (ID.items.jsonl)
│       ├── Abilities.java          # The abilities sidecar (ID.abil.jsonl)
│       ├── RuneFog.java            # Power-rune spot sight per team (q lines)
│       ├── GameClock.java          # Game time from the horn, pauses taken out
│       └── Fmt.java                # Fast fixed-point number formatting
├── dotaparse
│   ├── parse.py                    # Driving the parser
│   ├── pipeline.py                 # One pack: datacheck, build, shard, attacks
│   ├── datacheck.py                # Checks on raw files
│   ├── build.py                    # Raw files -> built tables
│   ├── lane.py, mid.py             # Lane file reading, the lane frame, the mid pair
│   ├── obs.py, stepdata.py         # Unit, step and ground rows
│   ├── clean_labels.py             # Click-label cleaning rules
│   ├── item_obs.py, hero_mods.py   # Inventory, item uses, modifiers, attack range
│   ├── rune_obs.py                 # Power-rune spot records
│   ├── attacks.py                  # Who attacks whom
│   ├── convert.py, traj.py,
│   │   whole.py, expand.py,
│   │   tokens.py                   # Built tables -> conversion (track streams)
│   ├── maps.py                     # The shipped map data of a game build
│   └── consts.py, vocab.py         # Layout constants, vocabularies and attack values (from dotabc)
├── scripts
│   ├── parse.py                    # Parse local replays
│   ├── build_pack.py               # Build and convert one pack
│   ├── map_extract.py              # Extract the map data from dota.vpk
│   └── fow_pack.py                 # Pack the fog-of-war map file
├── maps/<id>                       # Map data per dota.vpk: fow.bin.gz, ground.json.gz, meta.json
├── tests
├── LICENSE
├── THIRD_PARTY.md
└── pyproject.toml
```

## 7. License

This repository is licensed under the [MIT License](LICENSE). Third-party notices are in
[THIRD_PARTY.md](THIRD_PARTY.md). Nothing third-party is vendored; the parser's dependencies (clarity and its
transitive dependencies) are fetched by Maven under their own licences. `scripts/map_extract.py` runs
[Source2Viewer-CLI](https://github.com/ValveResourceFormat/ValveResourceFormat) (ValveResourceFormat, MIT), an
external tool you install yourself; the shipped map data was extracted with version 20.1.

Dota 2 is a trademark of Valve Corporation. This project is not affiliated with or endorsed by Valve. The repository
contains no replay files or game assets. `maps/` holds data derived from the game's map archive (`dota.vpk`): a
blocker grid, the tree cells and a ground-height grid (THIRD_PARTY.md).
