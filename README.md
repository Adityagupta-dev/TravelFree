# TravelFree

TravelFree is an Indian road-trip co-pilot. It combines route planning, vehicle-aware fuel recommendations, mapped places and a deterministic itinerary in a React web app.

> **Screenshot:**

<img width="798" height="872" alt="Screenshot 2026-12-25 150158" src="https://github.com/user-attachments/assets/f076e0a2-a0eb-4eaa-b48e-25ba88ac20b5" />
<img width="830" height="702" alt="Screenshot 2026-12-25 150220" src="https://github.com/user-attachments/assets/01dbaf8e-b6f5-4ae8-a331-999ad0a8746e" />

## Current features

- Driving route geometry, distance and duration from OSRM.
- Deterministic fuel planning using vehicle inputs, a reserve, station reachability and measured route detours.
- Local OpenStreetMap place discovery from a read-only SQLite database, with optional Overpass fallback.
- Route corridor, route progress and geospatial filtering with Shapely and PyProj.
- A deterministic itinerary of validated non-fuel places, with individually measured detours where available. Combined multi-stop detour is not evaluated.
- React trip form and an interactive Leaflet map with route, start/destination, fuel and place markers, category filters, marker clustering, popups, a Places Explorer and itinerary display.
- API and input validation with FastAPI and Pydantic.

The itinerary and fuel planner use deterministic backend logic. LangGraph and LLM orchestration are future work; TravelFree is not currently an agentic AI application.

## Architecture

```mermaid
flowchart LR
  Browser[React + TypeScript + Leaflet] -->|POST /api/trip/plan| API[FastAPI]
  API --> Plan[Trip planning]
  Plan --> OSRM[OSRM route and Table APIs]
  Plan --> Discovery[Place discovery]
  Discovery --> SQLite[(Local OSM SQLite)]
  Discovery -. optional fallback .-> Overpass[Overpass API]
  Plan --> Geo[Shapely + PyProj]
  Plan --> Fuel[Deterministic fuel planner]
  Plan --> Itinerary[Deterministic itinerary selection]
  Plan --> Response[Validated trip response]
  Response --> Browser
  Browser --> Tiles[OpenStreetMap tiles]
```

## Technology

| Area | Technology |
| --- | --- |
| Frontend | React 19, TypeScript, Vite, Tailwind CSS 4 |
| Map | Leaflet, React-Leaflet, OpenStreetMap tiles |
| Backend | Python, FastAPI, Pydantic, Uvicorn, HTTPX |
| Routing | OSRM Route and Table APIs |
| Place data | OpenStreetMap, local SQLite, optional Overpass fallback |
| Geospatial | Shapely, PyProj |
| Tests | Pytest, pytest-asyncio |

## Repository layout

```text
backend/app/       API, routing, fuel, discovery, geospatial and itinerary logic
backend/scripts/   OSM ingestion, database build/verification and diagnostics
backend/tests/     Backend tests
frontend/src/      React application, components, services and API types
docs/              Development, local-data and benchmark notes
```

## Local setup on Windows PowerShell

### Backend

From the repository root, create and install the Python environment:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
```

Configure a local OSM SQLite database and start the API:

```powershell
$env:TRAVELFREE_OSM_DATABASE = "C:\data\travelfree-western-zone-v3.sqlite"
$env:TRAVELFREE_OVERPASS_FALLBACK = "false"
Set-Location backend
..\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Use the path to a database that you have built and verified locally. Database files and source extracts are intentionally not included. The backend loads the repository-root `.env` on package import. Existing operating-system environment variables take precedence. The API health check is `GET http://127.0.0.1:8000/api/health`.

The local database is the preferred provider. Fallback is disabled by default. Set `TRAVELFREE_OVERPASS_FALLBACK` to `true` only when a live Overpass request is desired if local discovery is unavailable. Public services can be slow or unavailable, and their usage policies apply.

### Wikidata adapter configuration

Before deploying the standalone Wikidata adapter, set
`TRAVELFREE_WIKIDATA_USER_AGENT` to a descriptive application identifier
including a real contact URL or email maintained by the project. The adapter
requires this setting unless a User-Agent is supplied explicitly. Do not use
an example contact in deployment. The adapter is not yet connected to trip
planning or the enrichment cache.

The default 12-second budget covers network attempts and retry waits.
Synchronous JSON decoding and parsing are outside that deadline. User-Agent
validation checks identifier and contact syntax. The deployer must verify
that the contact is real and maintained by the project.

### Frontend

Open another PowerShell window from the repository root:

```powershell
Set-Location frontend
npm install
Copy-Item .env.example .env
npm run dev -- --host localhost --port 5173
```

Vite prints the local frontend URL. `VITE_API_BASE_URL` is the frontend API setting and defaults in `.env.example` to `http://127.0.0.1:8000`. `VITE_` variables are bundled into client code; do not store secrets there.

## Checks

Backend tests, from the repository root:

```powershell
.\.venv\Scripts\python.exe -m pytest -q backend\tests
```

Frontend checks, from `frontend`:

```powershell
npx tsc -b --pretty false
npm run lint
npm run build
```

The production build also runs the TypeScript project build.

## Recorded performance observations

These are historical development measurements, not a production service-level guarantee:

- A 10-request sequential local-database API sample recorded a median HTTP latency of **2,692.891 ms** (minimum 2,520.656 ms; maximum 2,982.511 ms), with 100 places per response. The result snapshot matched a local database snapshot, but the benchmark did **not conclusively establish provider provenance**.
- An offline synthetic route-progress benchmark with 1,279 places and 8,042 route coordinates measured median runtime of **898.969 ms** for the scalar implementation and **292.696 ms** for batched projection (reported 3.07× speed-up). Selected IDs matched and the maximum observed route-progress difference was 0 km.

The API samples were sequential and small; network/provider and warm-cache conditions were not controlled. They do not support p95, concurrency or production-capacity claims. See [performance benchmark notes](docs/TravelFree-Benchmark-Addendum-2026-12-24.md) for the separate runs and their conditions. Do not combine timings from different runs.

## Limitations and planned work

- OpenStreetMap coverage can be incomplete, stale or uneven. Mapped places are not guaranteed to be open, accessible or suitable for every traveller.
- There is no live traffic information.
- Fuel quantities are estimates; live station fuel availability and fuel prices are not provided.
- There is no booking or payment functionality.
- OSRM, Overpass and tile availability depend on external services and their policies.
- The itinerary measures individual stop detours; it does not evaluate the combined detour for the complete multi-stop sequence.
- LangGraph/LLM orchestration is planned future work and is not implemented.

## OpenStreetMap attribution and licensing

The app uses OpenStreetMap data and tiles. Attribute map data as **© OpenStreetMap contributors** and retain the map's visible attribution. OpenStreetMap data is available under the [Open Database License (ODbL)](https://www.openstreetmap.org/copyright); review its attribution and share-alike requirements when distributing derived databases or data. Use of `tile.openstreetmap.org` is governed by the [OSMF Tile Usage Policy](https://operations.osmfoundation.org/policies/tiles/). The repository does not currently include a software `LICENSE` file, so maintainers should choose and add one if they intend to license the application code for reuse.
