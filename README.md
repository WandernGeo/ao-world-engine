# AO World Engine

A persistent simulated world on [Arweave](https://arweave.org) and [AO](https://ao.arweave.dev). NPC state is deterministic from an id and a tick, data is chunked for the permaweb, and a local API can render that state without a chain connection.

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![CI](https://github.com/WandernGeo/ao-world-engine/actions/workflows/ci.yml/badge.svg)](https://github.com/WandernGeo/ao-world-engine/actions/workflows/ci.yml)
[![Built on AO](https://img.shields.io/badge/Built%20on-AO-purple)](https://ao.arweave.dev)
[![Powered by Arweave](https://img.shields.io/badge/Powered%20by-Arweave-black)](https://arweave.org)

<p align="center">
  <img src="assets/hero.png" width="800" alt="AO World Engine">
</p>

## What it is

AO World Engine is an open-source simulation framework for worlds that keep running after you close the laptop. Schedules, economy, and events are pure functions of a world seed and a tick, so any process can agree on where an NPC is without a message round-trip. World data is split into chunks sized for Arweave. AO cron advances the tick. A Flask API and a small viewer read that state on demand.

The reference world bundled with this repo is a cyberpunk city (Signal Noir / RE:ECHO). Your lore, art, and characters stay yours. The engine is the part this repository licenses under MIT.

| 3D city (studio screenshot) | World monitor | NPC registry |
|:---:|:---:|:---:|
| ![Explorer](docs/screenshots/studio_explore.png) | ![Monitor](docs/screenshots/studio_monitor.png) | ![NPCs](docs/screenshots/studio_npcs.png) |

The screenshots are from a separate studio frontend. This repository ships the engine, the simulation API, the demo server, and a minimal viewer.

## Architecture

```
Arweave                         permanent chunks (codecs, NPCs, events)
   │
   ▼
AO processes                    Lua handlers, cron tick, canon checks
   │  dry-run / signed messages
   ▼
API  (api/, demo/)              local simulation, optional Vertex chat
   │
   ▼
Viewer  (viewer/, demo/static)  reads state when someone is looking
```

A tick is one step of simulation time. The API treats the AO process as the source of the current tick and, if that compute unit does not answer, keeps a local clock so the demo still moves. Same tick in, same NPC locations out.

Worlds can describe parallel layers. Registering a deployment with a layer registry is a voluntary convention for people who want to appear in one shared multiverse. It is not a condition of the MIT license. Forks do not have to connect to anyone.

## Quickstart

Requires Python 3.11+. No Arweave wallet and no GCP project are required for the local simulation.

```bash
git clone https://github.com/WandernGeo/ao-world-engine.git
cd ao-world-engine
python3 -m venv .venv
source .venv/bin/activate
pip install -r demo/requirements.txt
python demo/server.py
```

The demo listens on port 8080.

```bash
curl -s http://localhost:8080/health
curl -s 'http://localhost:8080/api/npcs?limit=2'
curl -s 'http://localhost:8080/api/simulation/time?tick=100'
```

Then open <http://localhost:8080/> for the landing page, `/explore` for the map, and `/chat` for the chat UI. The chat UI on localhost talks to this same server.

NPC dialogue with a live model is a second process and needs `GCP_PROJECT` (see `.env.example`). Without it, the chat API stays in mock mode:

```bash
PORT=8081 python api/npc_chat.py
```

### Optional: AO shell

The Lua processes load in [AOS](https://cookbook.ao.arweave.dev/). That step needs the `aos` CLI and a wallet; the local API above does not.

```bash
npm install -g aos
aos
.load ao-processes/district.lua
```

Signed messages and uploads read `WALLET_PATH`. Copy `.env.example` to `.env` and point it at a JWK that stays out of git.

## Project structure

```
ao-world-engine/
├── ao-processes/       Lua processes (district, world, economy, canon, plugins)
├── api/                Simulation and NPC chat HTTP API
├── demo/               Combined local server (pages + simulation API)
├── viewer/             Minimal AO state viewer
├── data/               Codecs, NPC chunks, and reference world content
├── schemas/            JSON schemas for actions, factions, NPC profiles
├── scripts/            Deploy, upload, and generation tools
├── deploy/             Example Cloud Build config ($PROJECT_ID, no hardcoded project)
├── docs/               Architecture and system notes
├── archetypes/         Archetype template
└── tests/              Unit tests for retries, validation, and API guards
```

## Configuration

| Variable | Used for |
|---|---|
| `WALLET_PATH` | Arweave JWK for uploads and signed AO messages |
| `AO_PROCESS_ID` | Process to query or message. Public id, not a key |
| `AO_CU_URL` | AO compute unit. Defaults to the public testnet CU |
| `GCP_PROJECT` | Vertex AI. Unset means mock NPC replies |
| `CHAT_SERVICE_URL` | Where the simulation API proxies live chat. Unset disables the proxy |
| `ARWEAVE_UPLOADER_URL` | Uploader used by the bulk upload scripts |
| `PORT` | HTTP port (default 8080) |

`config.json` selects the active world plugin directory. Paths in that file are relative to the repo. See `.env.example` for the full list.

## Roadmap

Work already started in this tree, not a commitment calendar:

- Keep the AO cron tick authoritative, with a local clock only as a fallback.
- Archive NPC conversation memory to Arweave. The batch writer exists; automatic upload does not.
- Load codec chunks into the AO process from Arweave transaction ids instead of only from local files.
- More world plugins beyond the reference city. `scripts/world_loader.py` is the seam.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Please read the [code of conduct](CODE_OF_CONDUCT.md) before participating. Security reports go through [SECURITY.md](SECURITY.md), not public issues.

## Documentation

| Doc | What it covers |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Layers, seed, and tick |
| [docs/ARWEAVE_FIRST_ARCHITECTURE.md](docs/ARWEAVE_FIRST_ARCHITECTURE.md) | Chunking and permanent storage |
| [docs/SIMULATION_SYSTEM.md](docs/SIMULATION_SYSTEM.md) | Schedules, moods, hobbies |
| [docs/AI_NPC_SYSTEM.md](docs/AI_NPC_SYSTEM.md) | LLM NPC chat |
| [docs/WORLD_CODEC.md](docs/WORLD_CODEC.md) | Codec format |
| [docs/CREATING_YOUR_WORLD.md](docs/CREATING_YOUR_WORLD.md) | Plug in another setting |
| [docs/CANON_GOVERNANCE.md](docs/CANON_GOVERNANCE.md) | Content rules |
| [docs/TIME_SYSTEM.md](docs/TIME_SYSTEM.md) | Tick clock |
| [CHANGELOG.md](CHANGELOG.md) | Notable changes |

## License

[MIT](LICENSE). Copyright 2026 Wandern Inc.

The Python packages this repo installs are MIT, Apache-2.0, or BSD-style. The npm package `arweave` is MIT. `@permaweb/aoconnect` is published from the [AO repository](https://github.com/permaweb/ao), which is Business Source License 1.1 and converts to MPL 2.0. That is not an OSI license, and it does not require this engine to be GPL or AGPL. Read it before you use `aoconnect` in production. Do not add a dependency that would force this repository onto GPL or AGPL without a maintainer decision.
