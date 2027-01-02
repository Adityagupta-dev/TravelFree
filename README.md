# TravelFree

**Plan a road trip around fuel range and stops worth the detour.**

TravelFree puts a driving route, fuel recommendations and a suggested itinerary on one interactive map. The
current demo supports **Mumbai and Panaji, India**.

A station near the route may still be a long drive from the road. A stop that looks convenient may leave too
little fuel to reach the next one. TravelFree uses route measurements and a fuel reserve to help drivers
evaluate those trade-offs before setting out.

**AI explanations are optional and off by default.** The planner selects stops and calculates fuel
requirements without OpenRouter. After the plan appears, you can request a summary and explanations for individual
stops.

## Screenshots

**Mumbai to Panaji** · The route stays visible while you compare detours for five suggested stops.

![TravelFree desktop workspace showing the Mumbai to Panaji route, fuel warning and suggested itinerary](docs/images/trip-workspace.png)

<details>
<summary>Fuel recommendations and Places Explorer</summary>

**Fuel** · The recommended stop shows estimated fuel on arrival, the detour and the full-refill assumption.

![Required HP fuel stop and reserve warning alongside the route](docs/images/fuel-recommendations.png)

**Places** · Zooming in on North Goa reveals numbered itinerary stops alongside other nearby places.

![Places Explorer with restaurants, numbered stops and marker clusters in North Goa](docs/images/places-explorer.png)

</details>

<details>
<summary>Mobile layout</summary>

<img src="docs/images/mobile-layout.png" width="390" alt="Mobile view with trip inputs, route map and all five itinerary stops stacked vertically" />

</details>

## Explore a trip

Enter the origin, destination, fuel type, mileage, tank capacity and current fuel. Select **Plan my trip** to
see the route and available recommendations.

On desktop, the map stays visible while you scroll through the results. On narrower screens, the map and
results stack vertically.

| View | What you can do |
| --- | --- |
| **Itinerary** | Review up to five non-fuel stops in route order. Compare individual detours and driving-time changes. Select a stop to focus its marker. |
| **Fuel** | Review required and optional refuelling stops, route progress, arrival fuel, detours, refill assumptions and warnings. |
| **Places** | Explore mapped places by category. Select an entry to locate it on the map. |

The map shows the route, endpoints, numbered itinerary stops, fuel markers and clustered places. Filter
categories or select a marker to open the corresponding results view.

When a trip reference is available, **Generate AI explanation** in the Itinerary tab requests a summary. The
route and recommendations stay usable during generation and after failures. The frontend never retries
automatically. Editing the inputs or replanning clears the previous explanation.

## How it works

TravelFree uses two separate API requests. Only the second can invoke OpenRouter.

```mermaid
flowchart TD
    UI["React and Leaflet"]
    UI -->|Plan my trip| Plan["POST /api/trip/plan"]
    UI --> Tiles["OpenStreetMap tiles"]

    subgraph Planning["Deterministic planning"]
        Plan --> Route["OSRM driving route"]
        Route --> Discovery["Route corridor and place discovery"]
        Discovery --> Local[("Read-only OSM SQLite")]
        Discovery -. optional fallback .-> Overpass["Overpass API"]
        Discovery --> Measure["Candidate detours via OSRM Table"]
        Measure --> Fuel["Fuel and reserve checks"]
        Measure --> Stops["Itinerary selection"]
        Fuel --> Check["Replay fuel legs and check itinerary"]
        Stops --> Check
        Check --> Result["At most one repair and recheck, retain verified results"]
    end

    Result --> Combined["Check fuel across ordered stops via OSRM Route when eligible"]
    Combined --> Recovery["On reserve breach, remeasure up to two reduced selections"]
    Recovery --> Save["Attempt to save trusted snapshot"]
    Save --> Store[("Explanation SQLite")]
    Save -->|Plan and nullable reference| UI

    UI -->|Generate AI explanation| Explain["POST /api/trip/explanation"]
    subgraph Optional["On-demand explanation"]
        Explain --> Resolve["Resolve snapshot and check AI setting"]
        Resolve -->|Enabled with valid context| Prepare["Prepare selected stop facts"]
        Prepare --> Enrich[("Enrichment SQLite")]
        Prepare -. eligible cache misses .-> Wikidata["Wikidata"]
        Prepare --> Lookup["Check explanation cache"]
        Lookup -->|Miss| Reserve["Recheck cache and reserve budget and lease"]
        Reserve -->|Reserved| Graph["LangGraph and OpenRouter"]
        Graph --> Validate["Validate output and check lease ownership"]
    end

    Store --> Resolve
    Lookup -->|Cached explanation| UI
    Validate -->|Eligible result| Store
    Validate -->|Validated explanation| UI
    Explain -. unavailable or limited .-> UI
```

### Planning decisions

- **Place discovery.** A SQLite RTree narrows the search to a bounding box. Shapely and PyProj then filter
  candidates against a projected 5 km route corridor. The general places response is capped at 100 records. A
  selected itinerary stop can appear even if it falls outside that list.
- **Fuel reserve.** By default, the planner reserves 15% of tank capacity. Safe range uses the fuel remaining
  above that reserve and the supplied mileage. Refill simulations assume a full tank.
- **Compatibility.** For petrol and diesel, the planner excludes stations explicitly marked incompatible and
  prefers confirmed matches. It can recommend a station with unknown availability and flags the uncertainty.
- **Optional refills.** The station must be reachable within the reserve policy. A simulated refill must
  preserve reserve through arrival and improve the remaining margin at the destination.
- **Detours.** Each stop shows its individual detour relative to the base route. When the combined
  drive is verified, the map follows the selected visits and required refills in order. Otherwise
  it shows the base route. Station arrival figures identify which route they use.
- **Road access.** Before selecting visits, the planner checks the OSRM Table endpoints and both
  road positions for each candidate using the same distance checks as the ordered route below.
  The incoming and outgoing positions must agree. If a visit fails, the planner can select another
  candidate from the existing shortlist without another Table request. Skipped places remain
  eligible for Places Explorer within the usual response limit.
- **Combined fuel check.** After validation, eligible plans with sightseeing stops make one additional
  OSRM Route request, bounded to ten seconds. It visits those stops and required fuel stations in route
  order. Optional refills are excluded. Fuel is checked before each full refill and at the destination.
  Consumption is evaluated cumulatively since departure or the last required refill. At numerical
  boundaries the planner compares the decimal inputs exactly, without relaxing the reserve.
  Each ordered waypoint must be within 150 m of its requested position. Its reported snap distance
  must agree with the WGS84 distance within 2 m or 1%, whichever is greater. This conservative
  rule also applies to large features whose mapped centres may be far from a road. An untrusted
  initial measurement leaves the stops intact and the combined route unassessed. Snapped road
  positions cannot establish site access or fuel availability.
  On a reserve violation, the planner can try two shorter itineraries within ten additional seconds.
  Each trial drops one visit from the failing fuel segment, prioritising the largest individual detour.
  Required refills stay fixed. Only a fresh, fully replayed route with at least one visit can replace
  the original selection. Otherwise the original stops and reserve warning remain visible.

### What an explanation can use

The server saves the validated trip details and original selected OSM identities. The browser sends back only
a temporary reference. The explanation service reconstructs the trip context without routing the journey
again.

For selected stops with an explicit OSM `wikidata` tag, the service checks the referenced entity ID and
available identity evidence. A normalized exact name or alias match can corroborate the ID, as can geographic
proximity together with a compatible category. Conflicting evidence blocks enrichment. A name alone cannot
establish identity.

Only corroborated records can supply Wikidata facts. Each fact retains its source entity, URL, retrieval time
and revision ID when available. Inception dates retain their source meaning. Missing facts are allowed.

The service prepares these inputs before checking the explanation cache because the facts contribute to the
cache key. A cache hit saves a model invocation but may still require a Wikidata lookup.

LangGraph validates structured output, rejects duplicate stop explanations and unknown stop references, and
checks for digits in prose outside recognized stop IDs. These checks cannot guarantee historical accuracy.

## Technology and repository

| Area | Technologies |
| --- | --- |
| Interface | React 19, TypeScript, Vite, Tailwind CSS 4 |
| Map | Leaflet, React-Leaflet, marker clustering, OpenStreetMap tiles |
| API | Python, FastAPI, Pydantic v2, Uvicorn, HTTPX |
| Routing and geometry | OSRM Route and Table APIs, Shapely, PyProj |
| Place data | OpenStreetMap, Python osmium bindings, SQLite RTree, optional Overpass |
| Explanations | Wikidata, LangGraph, OpenRouter (free NVIDIA model via HTTPX) |
| Verification | pytest, pytest-asyncio, TypeScript, ESLint |

```text
backend/app/       API, planning, enrichment and explanation services
backend/scripts/   OSM ingestion, database verification and benchmarks
backend/tests/     Backend tests
frontend/src/      React components, pages, services and API types
docs/              Local data preparation and engineering reports
```

## Run locally on Windows

Start each PowerShell terminal in the repository root. Use Python 3.12 and Node.js 22.x (22.12+) with npm.
These steps disable AI and Overpass. Live routing sends coordinates to public OSRM and the browser loads external tiles.

### 1. Install the backend

```powershell
python --version
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
.\.venv\Scripts\python.exe -m pip check
```

Check that `python --version` reports 3.12 before creating the environment. The requirements include LangGraph.

### 2. Prepare place data

Bring a verified database or follow the [OSM guide](docs/local-osm-discovery.md) to build and check schema v3.
Extracts and databases are excluded from Git. Replace the example path with your absolute database path.

If discovery is unavailable, you can still get a route and a warning, without mapped fuel or itinerary stops.

### 3. Start FastAPI in the first terminal

```powershell
$env:TRAVELFREE_OSM_DATABASE = "C:\data\travelfree-v3.sqlite"
$env:TRAVELFREE_OVERPASS_FALLBACK = "false"
$env:TRAVELFREE_LLM_ENABLED = "false"
$env:TRAVELFREE_AI_DAILY_BUDGET = "0"

Set-Location backend
..\.venv\Scripts\python.exe -m uvicorn app.main:app `
  --reload --host 127.0.0.1 --port 8000
```

Open [API health](http://127.0.0.1:8000/api/health) or [interactive docs](http://127.0.0.1:8000/docs).
The health check covers the application only.

### 4. Start the frontend in a second terminal

```powershell
Set-Location frontend
npm.cmd ci
$env:VITE_API_BASE_URL = "http://127.0.0.1:8000"
npm.cmd run dev -- --host 127.0.0.1 --port 5173 --strictPort
```

Open [TravelFree](http://127.0.0.1:5173) and try **Mumbai → Panaji**. Check the discovery status and warnings.
The backend allows this origin and `http://localhost:5173`. Keep port 5173 for this setup.

## Configuration

The backend loads `.env` from the repository root on package import. Existing process environment variables
take precedence. Restart the backend after changing settings. In particular, the PowerShell settings above
override values you might later add to `.env`.

| Backend variable | Default and purpose |
| --- | --- |
| `TRAVELFREE_OSM_DATABASE` | Unset. Path to the read-only discovery database. |
| `TRAVELFREE_OVERPASS_FALLBACK` | `false`. Permit live Overpass discovery if local discovery is unavailable. A successful empty query stays empty. |
| `TRAVELFREE_ENRICHMENT_CACHE` | `backend/.cache/place_enrichment.sqlite3`. Writable place enrichment cache. |
| `TRAVELFREE_EXPLANATION_CACHE` | `backend/.cache/trip_explanations.sqlite3`. Writable snapshots, explanations, daily counters and leases. |
| `TRAVELFREE_LLM_ENABLED` | `false`. Enable the on-demand explanation workflow. |
| `TRAVELFREE_AI_DAILY_BUDGET` | `0`. Maximum new generation reservations per UTC day. |
| `OPENROUTER_API_KEY` | Unset. Backend-only OpenRouter bearer credential. |
| `OPENROUTER_MODEL` | `nvidia/nemotron-3.5-super-vl:free`. Only explicit NVIDIA model IDs ending in `:free` are accepted. |
| `OPENROUTER_BASE_URL` | `https://openrouter.ai/api/v1`. Only the official base URL is accepted. |
| `TRAVELFREE_WIKIDATA_USER_AGENT` | Unset. Descriptive application identifier and genuine contact URL or email for live Wikidata retrieval. |

Use three distinct database files. Relative cache paths resolve from the repository root. Keep local
databases, extracts and credentials out of Git.

The frontend reads `VITE_API_BASE_URL` and defaults to `http://127.0.0.1:8000`.
See [frontend settings](frontend/.env.example). Never put secrets in browser-visible `VITE_` variables.

### Enabling optional explanations

To allow new generation, set `TRAVELFREE_LLM_ENABLED=true`, configure a positive daily budget and supply your
own OpenRouter key privately. Configure a real, maintained Wikidata contact before enabling live enrichment.

Remove any old `OPENROUTER_MODEL=openrouter/free` setting to use the default [NVIDIA model](https://openrouter.ai/nvidia/nemotron-3.5-super-vl:free).
The adapter makes one chat completions request in JSON mode with zero prompt and completion price ceilings.
Model availability, supported parameters and provider limits can change. There is no paid fallback.

An enabled explanation request can send selected entity IDs to Wikidata and trip context to OpenRouter.
AI-disabled planning requires neither service.

## API overview

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/health` | Check application availability. |
| POST | `/api/trip/plan` | Calculate a deterministic trip and attempt to save a snapshot. |
| POST | `/api/trip/explanation` | Request an explanation for a saved trip. |

### Plan a trip

The following examples use a third PowerShell terminal. The planning request contacts OSRM. The numbers below
are example vehicle inputs.

```powershell
$baseUrl = "http://127.0.0.1:8000"
$body = @'
{
  "origin": "Mumbai",
  "destination": "Panaji",
  "vehicle": {
    "type": "car",
    "fuel_type": "petrol",
    "mileage_kmpl": 15,
    "tank_capacity_l": 45,
    "current_fuel_l": 20
  },
  "preferences": {
    "reserve_fraction": 0.15,
    "max_detour_minutes": 15
  }
}
'@

$trip = Invoke-RestMethod -Method Post -Uri "$baseUrl/api/trip/plan" `
  -ContentType "application/json" -Body $body

$trip.route | Select-Object distance_km, duration_minutes
$trip.combined_route | Select-Object verified_distance_km, verified_duration_minutes
$trip.places_discovery_status
$trip.fuel_analysis
$trip.itinerary
$trip.warnings
```

A successful response contains `route`, `places`, `places_discovery_status`, `fuel_analysis`, `itinerary` and
`warnings`. The compatibility field `ai_explanation` is null. If snapshot storage fails,
`explanation_context_id` is also null and the trip remains usable.

Invalid input or an unsupported location can return HTTP 422. Upstream response and availability errors can
return HTTP 502 or 503. Check warnings even on HTTP 200.

Send finite JSON numbers for fuel, mileage, reserve and detour inputs. Fuel calculations that overflow return HTTP 422. Signed detours are differences
from the base route, so an OSRM comparison can return a negative duration or distance.

| Planning field | Interpretation |
| --- | --- |
| `fuel_plan_status` | `not_required` permits an optional refill. `complete` verifies the measured fuel legs. `partial` verifies a prefix only. `unavailable` establishes no required sequence. `unsupported` disables recommendations. |
| `itinerary_status` | `selected`, `no_candidates`, `no_eligible_stops` or `unavailable`. |
| `validation_status` | `valid` means the returned recommendations passed their checks, even for a partial plan. `repaired` indicates a successful correction. `invalid` signals incomplete recovery. |
| `combined_route_status` | `verified` means measured legs preserve reserve under the stated assumptions. `incomplete` means a measured leg violates reserve. `not_assessed` means the check was skipped or measurements were unavailable. |
| `combined_route` | Null when unassessed. Otherwise includes fuel assumptions, recovery attempts and removed visits. Only verified routes include non-null `verified_distance_km`, `verified_duration_minutes` and `verified_geometry` (GeoJSON LineString). |

Expand the fuel check in the results panel to see starting fuel, tank capacity, mileage, reserve
and refill assumptions. The combined distance sums the final ordered driving legs. The map line
and driving time come from that same OSRM response, including after recovery. Driving time excludes
time spent at stops. The original `route` still contains the base distance, duration and geometry.

Each recommended station reports `fuel_on_arrival_l` before refilling. For required stops on a
verified drive, `arrival_basis` is `combined_route` and uses the final ordered legs, including
any visits retained after recovery. Each required refill starts the next segment with a full tank.
Optional stops and unverified drives use `fuel_only`, excluding sightseeing detours.
Route progress and the overall fuel analysis remain based on the original plan.

### Request an explanation

Use the reference from the preceding response. This is a separate action that can consume generation budget
when AI is enabled.

```powershell
if ($trip.explanation_context_id) {
    $request = @{
        explanation_context_id = $trip.explanation_context_id
    } | ConvertTo-Json

    Invoke-RestMethod -Method Post -Uri "$baseUrl/api/trip/explanation" `
      -ContentType "application/json" -Body $request
}
```

The endpoint rejects extra fields. Do not send an itinerary, vehicle data, enrichment facts or a prompt.
**Treat the reference like a temporary bearer credential.** It expires after 60 minutes and provides no user
authentication or account ownership check. Keep it out of logs, screenshots and shared URLs.

| HTTP | Status | Meaning |
| --- | --- | --- |
| 200 | `generated` or `cached` | A validated explanation is available. |
| 404 | `invalid` | The context is unknown, expired or unusable. |
| 422 | `invalid` | Malformed request or unexpected fields. |
| 429 | `rate_limited` | Daily budget exhausted or provider rate limit reached. |
| 503 | `unavailable` | AI disabled, generation in progress, or a configuration, storage, provider or validation failure. |

On success, `ai_explanation` contains `summary`, `stop_explanations` and `referenced_stop_ids`. Each stop
explanation uses an existing `stop_id`. PowerShell reports non-2xx responses as errors. With a valid reference
and AI disabled, the expected HTTP 503 response has this body.

```json
{
  "status": "unavailable",
  "ai_explanation": null,
  "reason": "disabled",
  "retry_after_seconds": null
}
```

## Verification

[TravelFree CI](.github/workflows/ci.yml) runs two independent Ubuntu jobs on every push and pull
request. Python 3.12 runs the backend suite. Node 22 installs from the npm lockfile, runs the
frontend tests and ESLint, then checks TypeScript and builds the production bundle. CI needs
no provider credentials. The live OpenRouter test and checks requiring local OSM assets are
skipped on hosted runners. The workflow does not deploy the application.

Run each block from the repository root after installing dependencies.

**Backend**

```powershell
Set-Location backend
..\.venv\Scripts\python.exe -B -m pytest -p no:cacheprovider -q -rs
```

Tests cover fuel feasibility, place discovery, itinerary selection, identity validation, cache expiry,
concurrent reservations, cancellation and API contracts. Provider tests use mocks and injected models. Some
checks require local datasets or filesystem capabilities. Review the reported skips.

**Opt-in live explanation check** (from the repository root)

This sends one synthetic snapshot through the in-process explanation endpoint to OpenRouter.
It uses the backend key, a temporary SQLite store and an isolated one-attempt budget. It explicitly enables
generation for this test only. The default NVIDIA model can be changed with `TRAVELFREE_SMOKE_MODEL`.

```powershell
Set-Location backend
$env:TRAVELFREE_OPENROUTER_SMOKE = '1'
try {
    ..\.venv\Scripts\python.exe -B -m pytest -p no:cacheprovider -q -s tests/test_openrouter_live.py
} finally {
    Remove-Item Env:TRAVELFREE_OPENROUTER_SMOKE
}
```

**Frontend**

```powershell
Set-Location frontend
node --test tests/planning-outcomes.test.mjs
npm.cmd run lint
npm.cmd run build
```

The Node tests render the results and fuel panels without Leaflet and check the planning status messages.
The build runs TypeScript compilation before Vite bundling.
For a browser smoke test, select a stop, check its popup, switch tabs and request an explanation with
AI disabled. Verify that the trip remains usable and that replanning clears the message.

## Reliability and limitations

- **Routing.** The demo resolves Mumbai and Panaji and a few aliases. It has no general address search, live
  traffic, booking or payments. OSRM, Overpass and map tiles depend on external services and their policies.
- **Coverage.** Data can be stale, incomplete or uneven. Extract bounds cannot establish complete coverage. A
  mapped place may be closed or inaccessible. Verify road conditions, access and fuel availability before
  travelling.
- **Fuel.** Actual mileage varies. Station prices and live stock are unavailable. The planner uses a bounded
  greedy search and cannot guarantee a globally optimal sequence. Recovery keeps an already verified complete
  sequence. A partial replacement must extend the original verified prefix or establish a complete sequence. **CNG and other unsupported fuel types
  receive no fuel recommendations. Do not rely on their litre-based analysis fields.**
- **Enrichment.** Missing references, unsupported classes or discrepancies between feature centres can leave
  valid places without facts. Wikidata's 12-second per-entity network budget includes attempts and retry
  waits, excluding synchronous decoding and parsing.
- **Generation.** The default NVIDIA model receives `reasoning.effort=none` and a short prose request.
  HTTPX allows 5 seconds each for connecting, writing and pool waits, and 35 seconds of read inactivity.
  A 40-second deadline bounds the entire model invocation within the 60-second generation lease.
  The model timing includes HTTP and JSON decoding. The decode event includes numeric token counts when supplied.
  Storage and enrichment add time outside that deadline. Provider availability and successful generation are
  not guaranteed.
- **Storage.** SQLite coordinates local generation reservations and leases. Explanation cache hits consume no
  generation budget. A committed reservation remains charged even on failure or cancellation. Generation
  fails closed if budget storage is unavailable. Distributed scalability has not been established.

### Further reading

- [Local OSM discovery and schema v3](docs/local-osm-discovery.md)
- [Performance benchmark methodology](docs/performance-benchmark.md)
- [Historical benchmark results and caveats](docs/TravelFree-Benchmark-Addendum-2026-12-24.md)
- [Development report](docs/TravelFree-Development-Report-2026-12-24.md)

The historical reports separate small sequential API samples from synthetic projection benchmarks. The local
API sample did not conclusively establish provider provenance. These measurements do not establish current
latency, real-world coverage or production capacity.

## Data attribution and licensing

The app uses OpenStreetMap data and tiles. Attribute map data as
**© OpenStreetMap contributors** and retain the map's visible attribution.
OpenStreetMap data is available under the
[Open Database License (ODbL)](https://www.openstreetmap.org/copyright).
Review its attribution and share-alike requirements when distributing derived
databases or data. Use of `tile.openstreetmap.org` is governed by the
[OSMF Tile Usage Policy](https://operations.osmfoundation.org/policies/tiles/).

Review [Wikidata licensing](https://www.wikidata.org/wiki/Wikidata:Licensing)
and the [Wikimedia User-Agent policy](https://foundation.wikimedia.org/wiki/Policy:Wikimedia_Foundation_User-Agent_Policy)
before using live enrichment. Check the applicable terms and usage limits for
[OSRM](https://project-osrm.org/), [Overpass](https://wiki.openstreetmap.org/wiki/Overpass_API)
and [OpenRouter](https://openrouter.ai/terms).

The repository does not currently include a software `LICENSE` file. Third-party data and dependency licenses
are separate from licensing the application source code. Maintainers should choose and add a software license
if they intend to license the application for reuse.
