# Updating for a new Dota 2 build

When Valve ships a new Dota 2 patch or server build, replays from that build report a new build number in their header
(`dotaparse.parse.dem_build`, read from `game/dota_v<BUILD>/dota`). Both `dotaparse.maps.map_id(build)` (used by
`scripts/parse.py` and `dotaparse.build`) and `dotaparse.vocab.kv_set(build)` (used by `datacheck`, `build`, `attacks`,
and `track`) raise `ValueError` for any build outside the ranges registered in
[dota-tables](https://github.com/lasthitlab/dota-tables).

This guide walks through how to classify a new build and add support for it.

Contents

1. [Classify the update](#1-classify-the-update)
2. [Update `dota-tables`](#2-update-dota-tables)
3. [Update `dota-parse`](#3-update-dota-parse)
4. [Check the Java parser (`clarity`)](#4-check-the-java-parser-clarity)
5. [End-to-end verification](#5-end-to-end-verification)

---

## 1. Classify the update

Given a new server build `B` (find it with `python -c "from pathlib import Path; from dotaparse.parse import dem_build; print(dem_build(Path('REPLAY.dem')))"`):

1. **Check NPC KeyValues changes** in
   [GameTracking-Dota2](https://github.com/SteamTracking/GameTracking-Dota2) under
   `game/dota/pak01_dir/scripts/npc/`:
   - `npc_abilities.txt`
   - `npc_units.txt`
   - `items.txt`
   - `heroes/npc_dota_hero_*.txt` (and `npc_dota_hero_base.txt`)
2. **Check map changes** by hashing `game/dota/maps/dota.vpk` from the updated game install:
   ```bash
   sha256sum game/dota/maps/dota.vpk
   ```
   Compare the first 16 hex digits (`<vpk_id>`) against the existing directories in `dota-tables/dotatables/maps/`.

Use the matrix below to see which steps apply:

| Update type | NPC KV changed? | `dota.vpk` changed? | What to do |
|---|---|---|---|
| **Hotfix / minor build bump** (e.g. 6995 → 6997) | No | No | Extend existing build ranges in `dota-tables` (`KVS`, `MAPS`), bump pin in `dota-parse`. |
| **Balance / letter patch** (e.g. 7.42 → 7.42a) | Yes | No | Add a new KV set in `dota-tables` via `update_tables.py`, extend `MAPS`, bump pin in `dota-parse`. |
| **Map / terrain update** (major patch) | Usually yes | Yes | Extract new map in `dota-tables` (`map_extract.py` + `fow_pack.py`), add new KV set, bump pin in `dota-parse`. |
| **Engine / replay protocol change** | Maybe | Maybe | Also test and, if needed, update the Java parser (`parser/`) and `clarity` version. |

---

## 2. Update `dota-tables`

All per-build tables, vocabularies, and shipped map files live in
[dota-tables](https://github.com/lasthitlab/dota-tables).

### 2.1 Hotfix only (no KV or map change)

1. In `dotatables/vocab.py`, extend the upper bound of the latest tuple in `KVS`:
   ```python
   KVS = (("A", 6980, 6993), ("B", 6995, <NEW_HI>))
   ```
2. In `dotatables/maps.py`, extend the corresponding build range in `MAPS`.
3. Update `dota-tables` tests and `README.md`, then run `python -m unittest discover -s tests`.

### 2.2 NPC KeyValues changed (new KV set)

1. Find the [GameTracking-Dota2](https://github.com/SteamTracking/GameTracking-Dota2) commit SHA whose
   `game/dota/pak01_dir/scripts/npc/` matches the new build `<BUILD>`.
2. In `dota-tables/scripts/update_tables.py`, add `"<BUILD>": "<COMMIT_SHA>"` to `BUILDS`.
3. Regenerate the per-build tables:
   ```bash
   python scripts/update_tables.py --build <BUILD>
   ```
   This writes `dotatables/tables/builds/<BUILD>/` (`abilities.json`, `units.json`, `items.json`, `cast_points.json`,
   `game.json`). Update `tests/fixtures/npc_md5.json` if `update_tables.py` / `tests/test_tables.py` checks it.
4. Register the new KV set (e.g. `"C"`) in `dotatables/vocab.py`:
   - Add `("C", <LO>, <HI>)` to `KVS`.
   - Add `"C": "<BUILD>"` to `KV_BUILD`.
   - Review `EFFECTS` in `dotatables/vocab.py` and `game_values` in `scripts/update_tables.py` (`towers`,
     `range_bonus`, `backdoor`, `melee`) if the patch altered any of those mechanics or names.
5. Update `dotatables/maps.py` (`MAPS`) to cover `<LO>..<HI>` (reusing the existing `<vpk_id>` if `dota.vpk` is
   unchanged).
6. Update `dotatables/tables/SOURCES.md`, `README.md`, and tests, then run `python -m unittest discover -s tests`.

> **Vocabulary freeze warning (`dotatables/tables/vocab/`):**
> `abilities.json`, `items.json`, `modifiers.json`, and `heroes.json` are **frozen** id lists whose canonical md5
> (`vocab_hash()`) is stored in `vocab.json` and Track Store `meta.json`.
> - **Never** remove or reorder entries.
> - Only append new names if a new hero, ability, item, or modifier must be represented.
> - Any change to `vocab/` changes `vocab_hash()`, so shards built under the new hash cannot be merged with older
>   shards built under the previous hash without rebuilding them with matching vocabularies.

### 2.3 Map (`dota.vpk`) changed

1. Compute `<vpk_id>` (the first 16 hex digits of `sha256sum game/dota/maps/dota.vpk`).
2. Follow `dota-tables/docs/map-extract.md` using `scripts/map_extract.py` and `scripts/fow_pack.py` to generate:
   - `dotatables/maps/<vpk_id>/fow.bin.gz`
   - `dotatables/maps/<vpk_id>/ground.json.gz`
   - `dotatables/maps/<vpk_id>/meta.json`
3. Register `("<vpk_id>", <LO>, <HI>)` in `dotatables/maps.py` (`MAPS`).
4. Run `python -m unittest discover -s tests` in `dota-tables`.

> **Temporary local override (before shipping to `dota-tables`):**
> You can test a newly extracted map without committing to `dota-tables` by setting `$DOTAPARSE_FOW` and
> `$DOTAPARSE_GROUND` (see [inputs.md](inputs.md)). Note that `kv_set(build)` still requires `build` to be covered by
> `KVS` during `datacheck`, `build`, `attacks`, and `track`.

Commit and push `dota-tables`, and record the new commit SHA.

---

## 3. Update `dota-parse`

1. Pin the new `dota-tables` commit in `pyproject.toml`:
   ```toml
   [tool.uv.sources]
   dotatables = { git = "https://github.com/lasthitlab/dota-tables", rev = "<NEW_DOTATABLES_COMMIT>" }
   ```
2. Sync the environment:
   ```bash
   uv sync --extra test
   ```
3. Update build coverage tests in `dota-parse`:
   - `tests/test_maps.py`: add the new build(s) and expected `<vpk_id>` to `test_map_by_build`.
   - `tests/test_vocab.py`: add the new build(s) and KV set to `test_vocab_is_dotatables` and
     `test_kv_set_and_attack_tables` (and update `vocab_hash()` assertion only if `vocab/` intentionally changed).
4. Update the supported-builds tables in:
   - `README.md` (Section 4)
   - `docs/inputs.md` (top table and Section 3)

---

## 4. Check the Java parser (`clarity`)

Minor patches rarely break replay decoding, but major patches or engine updates can change protobuf schemas,
SendTable property names (e.g. `m_NetworkActivity`, `m_vecAbilities`, modifier/order fields), or entity class names.

1. Parse a few real `.dem` replays from the new build:
   ```bash
   uv run python scripts/parse.py --until 360 --threads 2 sample_replays/*.dem
   ```
   Confirm every replay reports `"parse": "OK"`, `"clock_ok": true`, `"heroes_ok": true`, and a valid `"pair"`.
2. If parsing fails with a `clarity` decoding or protobuf exception:
   - Check for a newer [clarity](https://github.com/skadistats/clarity) release and bump `com.skadistats:clarity` in
     `parser/pom.xml` (both `<dependencies>` and `<annotationProcessorPaths>`).
   - Rebuild the Java parser:
     ```bash
     mvn -q -f parser/pom.xml package dependency:copy-dependencies -DoutputDirectory=target/deps
     ```
   - Inspect `parser/src/main/java/dotaparse/replay/` if a SendTable field or game event changed name/type.

---

## 5. End-to-end verification

1. Run the unit test suite:
   ```bash
   uv run pytest tests
   ```
2. Run `datacheck` on parsed sample replays from the new build:
   ```bash
   uv run python -m dotaparse.datacheck pack MANIFEST RAW_DIR
   ```
   Check both:
   - `fail` is empty (`json`, `heroes`, `clock`, `span`, `pair`, `names`, `learnt`).
   - Measurements (`m`) look healthy: no spike in unknown ability names (`?`), normal cast-point residuals, normal
     order/frame counts.
3. Run a small pack end to end through `scripts/build_pack.py` and verify the output builds cleanly with no skipped
   games or missing attacks/items/abilities rows.
