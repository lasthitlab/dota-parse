# Third-party software

Nothing third-party is vendored in this repository. The dependencies below are fetched by the build tools (Maven for
the parser, pip/uv for the Python package) under their own licences.

## Java parser (parser/pom.xml)

| Dependency | Version | Licence | How |
|---|---|---|---|
| [clarity](https://github.com/skadistats/clarity) (com.skadistats:clarity) | 5.0.1 | BSD 3-Clause, Copyright (c) 2015 Martin Schrodt | Maven dependency (also the annotation processor) |
| clarity-protobuf (com.skadistats:clarity-protobuf) | 7.1 | BSD-style ([LICENSE](https://github.com/skadistats/clarity-protobuf/blob/master/LICENSE)) | transitive, via clarity |
| snappy-java (org.xerial.snappy) | 1.1.10.7 | Apache-2.0 | transitive, via clarity |
| fastutil-core (it.unimi.dsi) | 8.5.12 | Apache-2.0 | transitive, via clarity |
| slf4j-api / slf4j-nop (org.slf4j) | 2.0.17 | MIT | slf4j-nop direct (silences clarity's logging), slf4j-api transitive |

## Python package (pyproject.toml)

| Dependency | Licence |
|---|---|
| [dotabc](https://github.com/lasthitlab/dota-bc-bot), pinned by commit | MIT |
| numpy | BSD-3-Clause |
| pyarrow | Apache-2.0 |
| orjson | Apache-2.0 or MIT |

## Game data

This repository contains no files extracted from the game or its replays. The parser reads replays you provide. The
fog-of-war tables and the ground-height grid are required inputs that you supply (docs/inputs.md). The vocabularies
and per-build tables, including the per-hero and creep attack values the build reads (attack point, projectile speed),
come from dotabc, which generates them from [GameTracking-Dota2](https://github.com/SteamDatabase/GameTracking-Dota2)
at one pinned commit per game build (dotabc's `tables/SOURCES.md`): build 6987 for the games of builds 6980-6993, build
6997 for builds 6995-6997.
Dota 2 is a trademark of Valve Corporation. This project is not affiliated with Valve.
