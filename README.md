<div align="center">

# dota-parse

**Dota 2 1v1 mid-lane replay parser: `.dem` replays to bot-observable Parquet tables**

<a href="LICENSE"><img alt="Code License" src="https://img.shields.io/badge/Code_License-MIT-f5de53"/></a>
<img alt="Java" src="https://img.shields.io/badge/Java-21%2B-c23c2a"/>
<img alt="Python" src="https://img.shields.io/badge/Python-3.12%2B-c23c2a"/>

</div>

---

## 1. Introduction

`dota-parse` converts Dota 2 replays (`.dem`) into 1v1 mid-lane  per-step Parquet tables pairing each team's fog-of-war-filtered game state with the human player's orders. A Java parser (built on [clarity](https://github.com/skadistats/clarity)) extracts raw per-game JSON-lines event streams in one pass, and a Python builder validates, aligns and writes the final Parquet tables ready for downstream analysis or training.

The [MidDuel](https://huggingface.co/datasets/lasthitlab/MidDuel) dataset, used by
[dota-bc-bot](https://github.com/lasthitlab/dota-bc-bot), was built with this parser.

## 2. The pipeline

```
replay .dem
  -> Java parser (ParseServe)         one pass per replay -> raw JSONL (lane, items, abilities)
  -> Python builder (build_pack)      datacheck -> lossless per-step Parquet tables (units, ground,
                                      abil, mods_inst, orders, swings, clicks, items, kills, vecs, attacks)
```

1. **Parse (`.dem` → JSONL)** — `scripts/parse.py` drives the Java parser (`parser/`) to read each replay once up to
   `UNTIL` seconds (default `360` s from the horn), computing team fog-of-war rune sight and writing three compact
   `.jsonl` files per game (`ID.jsonl`, `ID.items.jsonl`, `ID.abil.jsonl`).
2. **Build (JSONL → Parquet)** — `scripts/build_pack.py` validates the raw files (`dotaparse.datacheck`), builds both
   mid heroes' perspectives into `train/` and `test/` Parquet tables (`dotaparse.build`), and resolves per-unit attack
   targets (`dotaparse.attacks`).

### Typical size & CPU time (per game, first 360 s, both mid POVs)

| Stage | Size / game | Compression vs `.dem` | CPU time / game (Ryzen 7 8745HS / Colab vCPU) |
|---|---|---|---|
| Input replay (`.dem`, 360 s head / full match) | ~15 MB / ~50 MB | 1× | — |
| Java parse (`*.jsonl.zst`) | ~1.7 MB | ~9× vs 360 s head (~30× vs full) | ~0.8 s / ~2.5–4 s |
| Built Parquet tables (zstd, all tables) | ~1.0 MB | ~15× vs 360 s head (~50× vs full) | ~2.0 s / ~4–5 s |
| **Total (end-to-end)** | **~1.0 MB** | **~15× (head) / ~50× (full)** | **~3 s / ~7–9 s** |

Both stages scale across CPU cores (`--threads` in `scripts/parse.py`, `--workers` in `scripts/build_pack.py`).

See [docs/pipeline.md](docs/pipeline.md) and [docs/built-tables.md](docs/built-tables.md) for table schemas and details.

## 3. Installation

### Requirements

- Python 3.12+ and [uv](https://docs.astral.sh/uv/) (or pip)
- Java 21+ and Maven
- `zstd` and `tar` on `PATH` (`bzip2` for `.dem.bz2` replays)

### Python package

```bash
git clone https://github.com/lasthitlab/dota-parse.git
cd dota-parse
uv sync                  # installs dotaparse and the pinned dota-tables data package
uv sync --extra test     # with pytest
```

### Java parser

```bash
mvn -q -f parser/pom.xml package dependency:copy-dependencies -DoutputDirectory=target/deps
```

### Tests

```bash
uv run pytest tests
```

## 4. Game & map data

Vocabularies, per-build KeyValues tables, and map data (fog-of-war grid, rune spawners, ground heights) live in
[dota-tables](https://github.com/lasthitlab/dota-tables) (installed automatically via `pyproject.toml`) and are
selected automatically from each replay's server build number:

| Patch | Server builds | KV set | Map (`dota.vpk` sha256) |
|---|---|---|---|
| 7.42 | 6980–6993 | A (`6987`) | `7fc24ff13fcbe684` |
| 7.42a | 6995–6999 | B (`6997`) | `7fc24ff13fcbe684` |
| 7.42a (Dark Carnival) | 7001–7005 | C (`7010`) | `7fc24ff13fcbe684` |
| 7.42a (Dark Carnival) | 7006–7011 | C (`7010`) | `bb596a9cfe0ccd13` |

Builds 6980–6999 and 7001–7005 share the 2394-tree map (`7fc24ff13fcbe684`), while 7006–7011 use `bb596a9cfe0ccd13` (2396 trees). Custom map overrides (`$DOTAPARSE_FOW`, `$DOTAPARSE_GROUND`)
are documented in [docs/inputs.md](docs/inputs.md). For adding support for a new Dota 2 patch or server build, see
[docs/updating-builds.md](docs/updating-builds.md).

## 5. Quick Start

```bash
# 1. Parse replays -> ID.jsonl, ID.items.jsonl, ID.abil.jsonl
uv run python scripts/parse.py --until 360 --threads 2 replays/*.dem

# 2. Pack raw files + manifest
cd replays && zstd -q 1234.jsonl 1234.items.jsonl 1234.abil.jsonl && tar -cf ../mypack.parse.tar 1234.*.zst && cd ..
cat > mypack.json <<'EOF'
{"games": [{"id": 1234, "build": 6987, "pair": {"2": "Nevermore", "3": "Lina"}}]}
EOF

# 3. Validate and build Parquet tables -> out/mypack.built.tar, out/mypack.json
uv run python scripts/build_pack.py mypack.parse.tar mypack.json out
```

## 6. Documentation

- [docs/pipeline.md](docs/pipeline.md): step-by-step pipeline and commands.
- [docs/raw-format.md](docs/raw-format.md): raw JSONL schema and parser protocol.
- [docs/built-tables.md](docs/built-tables.md): output Parquet table schemas.
- [docs/inputs.md](docs/inputs.md): map inputs and custom overrides.
- [docs/updating-builds.md](docs/updating-builds.md): guideline for updating to a new Dota 2 patch / server build.
- [docs/rune-sight.md](docs/rune-sight.md): power-rune spot fog-of-war model.
- [docs/attacks.md](docs/attacks.md) & [docs/vector-casts.md](docs/vector-casts.md): attack and vector-cast labels.

## 7. Acknowledgements

Built on [clarity](https://github.com/skadistats/clarity) by [Martin Schrodt](https://github.com/spheenik), which makes
parsing Dota 2 Source 2 replays fast and reliable.

## 8. License

MIT License ([LICENSE](LICENSE)). Third-party notices are in [THIRD_PARTY.md](THIRD_PARTY.md).

Dota 2 is a trademark of Valve Corporation. This project is not affiliated with or endorsed by Valve.

## 9. Citation

dota-parse builds the [MidDuel](https://huggingface.co/datasets/lasthitlab/MidDuel) dataset. If you use it, please cite:

```bibtex
@misc{lasthitlab2026midduel,
      title={MidDuel: A Dataset of Dota 2 Mid-Lane Play for Behaviour Cloning},
      author={lasthitlab},
      year={2026},
      publisher={Hugging Face},
      howpublished={\url{https://huggingface.co/datasets/lasthitlab/MidDuel}},
}
```

## 10. Contact

Questions and bug reports: open an issue, or email [lasthitlab@proton.me](mailto:lasthitlab@proton.me).
