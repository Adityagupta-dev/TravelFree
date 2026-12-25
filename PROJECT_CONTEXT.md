# TravelFree --- Project Context for Codex

*Last updated: 22 December 2026*

## 1. What we are building

**Project name:** TravelFree
**Product description:** An Indian road-trip co-pilot. The current trip, fuel and itinerary decisions are deterministic; LLM orchestration is planned future work and is not implemented.

TravelFree helps a driver plan a road trip using their actual vehicle
and fuel details. The user provides an origin, destination, vehicle
type, mileage, tank capacity, current fuel, departure time, and
preferences. The application returns a route, fuel recommendations,
useful stops near the route, and a grounded itinerary.

The product should solve practical questions that ordinary route
planners do not fully address:

- Can my vehicle reach the next suitable fuel station with the fuel
  currently available?
- Where should I refuel without making an unreasonable detour?
- Which viewpoints or food stops are worth visiting along the route?
- Where could I take a rest break or stay overnight on a longer
  journey?
- Why is each stop being recommended?

**Initial demonstration route:** Mumbai → Goa.

**Product principle:** Build a usable product, not a chatbot with a map
attached.

## 2. Project goals and constraints

Primary goal: build a credible, demo-ready AI engineering portfolio
project while continuing job applications and interview preparation.

- Target: a credible MVP in approximately **5 focused days**.
- Aim to have a demo ready before **6 January 2027**.
- The five-day plan is a target, not a reason to ship broken
  functionality.
- Do not let project work consume all available job-search time.
- Keep the first version small, testable, and deployable.
- Explain and understand every important component; avoid unnecessary
  abstractions.

## 3. Agreed MVP scope

### Core features

1. **Route planning**
   - Origin and destination.
   - Route geometry/polyline.
   - Distance and estimated duration.
2. **Vehicle-aware fuel planning**
   - Vehicle type and fuel type.
   - Mileage in km/l.
   - Tank capacity in litres.
   - Current fuel in litres.
   - Configurable safety reserve.
   - Recommend reachable fuel stations along/near the route.
   - Recalculate range after a simulated refill.
   - Clearly warn if no suitable mapped station is reachable.
3. **Places along the route**
   - Petrol pumps, viewpoints, food stops and (where useful)
     hotels/rest places.
   - Filter using a route corridor and a configurable detour budget.
   - Rank candidates using deterministic criteria.
   - Show detour estimates.
4. **Grounded itinerary**
   - The current itinerary is selected by deterministic backend logic.
     A thin LLM layer is planned future work, not part of the current V1.
   - If added later, it may rank and explain stops using supplied,
     verified data.
   - It must not invent places, distances, fuel quantities, route
     details, or other factual trip data.
   - Include rest-break suggestions (roughly every three hours) and
     overnight-halt suggestions for long journeys only when supported
     by the trip data and available places.

### Explicitly out of scope for MVP

- Live traffic.
- Live fuel prices.
- Booking or payment flows.
- User accounts and saved-trip history.
- Voice interface.
- Offline mode.
- Complex multi-agent autonomy.
- Production-grade fleet or vehicle integrations.

These may be considered after the MVP.

## 4. Agreed technology stack

---

  Layer                   Technology              Notes

---

  Frontend                React + Vite            Keep the UI focused and
                                                  quick to build

  Styling                 Tailwind CSS            Use only as much as
                                                  needed

  Maps                    Leaflet + OpenStreetMap Show route and stop
                          tiles                   markers

  Backend                 Python + FastAPI        Main API and
                                                  orchestration entry
                                                  point

  Routing                 OSRM initially;         Check provider limits
                          OpenRouteService as an  before deployment  alternative

  Geocoding               Nominatim               Respect public usage
                                                  policy

  Places data             Overpass API /          Query a corridor around
                          OpenStreetMap           the route

  Geospatial              Shapely                 Route corridor,
                                                  projection and detour
                                                  calculations

  AI orchestration        LangGraph (planned)     Not part of the current
                                                  implementation

  LLM                     Provider to be selected Future work; no LLM
                                                  provider is configured

  Validation              Pydantic                Validate requests and
                                                  structured model output

  Testing                 Pytest                  Fuel, geospatial,
                                                  grounding and
                                                  integration tests

Version control         Git + GitHub            Public repository after
                                                  secrets are excluded
----------------------------------------------------------------------

Do not assume public OSM services provide production uptime. Cache
responses where permitted, handle timeouts and rate limits, and show
honest warnings when data is missing. Credit OpenStreetMap contributors
in the UI/README and follow each service's current usage policy.

## 5. Architecture principles

### Deterministic code owns facts and calculations

The route provider supplies route geometry, distance and duration.
Python services calculate fuel range, fuel consumption, station
reachability, route progress and detours. If an LLM is added later, it
must not perform authoritative arithmetic.

Proposed future flow (LangGraph/LLM nodes below are not implemented):

```text
React frontend
    |
    | POST /api/trip/plan
    v
FastAPI
    |
    v
Trip planning orchestration
    |
    +--> Routing service (OSRM / ORS)
    |
    +--> Fuel engine (deterministic Python)
    |
    +--> Places service (Overpass)
    |       |
    |       +--> Shapely route corridor and detour calculations
    |
    v
LangGraph workflow
    |
    +--> Planner / context preparation
    +--> Fuel result node (uses deterministic output)
    +--> Places result node (uses API-returned candidates)
    +--> Narrator node (LLM explains and ranks grounded candidates)
    |
    v
Output validation and grounding checks
    |
    v
React map + trip summary + itinerary
```

If implemented, the graph should orchestrate existing services rather than duplicate
their logic. Avoid creating agents for the sake of calling the project
"agentic". A simple, understandable LangGraph flow is enough.

### Important grounding rule

Every named place in the final itinerary must correspond to an item
returned by the places service. The LLM should receive stable IDs for
candidate stops and return those IDs, rather than inventing or freely
rewriting place names. Validate returned IDs and numeric facts against
the deterministic planning result before displaying the itinerary.

Prefer a structured response schema, for example:

- `stop_id`
- `stop_type`
- `reason`
- `suggested_order`
- `notes`

The backend should populate authoritative names, coordinates, distances
and fuel figures from its own records after validating the IDs.

## 6. Fuel calculation and safety rules

Use litres as the primary fuel input. A percentage-based input can be a
UI convenience, but convert it to litres before calling the backend.

Suggested safety rule: retain at least **15% of tank capacity** as
reserve. Make this configurable.

Let:

- `current_fuel_l` = fuel currently in the tank
- `tank_capacity_l` = tank capacity
- `mileage_kmpl` = user-provided mileage
- `reserve_fraction` = safety reserve fraction (default 0.15)

Fuel available for planned driving:

```python
usable_fuel_l = max(
    0,
    current_fuel_l - tank_capacity_l * reserve_fraction
)
safe_range_km = usable_fuel_l * mileage_kmpl
```

Do not confuse this with `current_fuel_l * mileage_kmpl`: the reserve is
based on tank capacity, not simply a percentage of current fuel.

For each candidate station: 1. Obtain its position relative to the
route. 2. Calculate cumulative route progress to the station. 3.
Calculate the station's off-route distance and estimated detour. 4.
Check whether it can be reached while respecting the reserve. 5. Rank
eligible candidates using route progress, detour and data quality. 6.
Simulate a refill (initial MVP may assume refill to tank capacity,
clearly labelled as an assumption). 7. Recalculate the next leg. 8.
Repeat until the destination is reachable.

Do not recommend a station merely because it is geographically close to
the route. Account for the actual detour and route progress.

If there is no reachable mapped station, return an explicit warning such
as: "No mapped fuel station found within the safe range. Refuel earlier
and verify station availability." Never fabricate a station.

Fuel calculations are estimates. Actual mileage depends on road
conditions, traffic, elevation, vehicle condition and driving style.
State this limitation in the UI.

## 7. Geospatial and places logic

- Fetch route geometry from the routing service.
- Build a corridor/buffer around the route using Shapely.
- Query Overpass for relevant OSM features within a bounded geographic
  area.
- Filter candidates by corridor and detour budget (initial example: no
  more than approximately 15 minutes off route, where a defensible
  estimate is available).
- Project candidate points onto the route to estimate route progress.
- Deduplicate candidates and retain their OSM identifiers where
  available.
- Do not treat straight-line distance as driving detour time. If a
  proper detour route cannot be calculated, label the value as an
  approximation or use distance-based filtering without claiming an
  exact time.

OSM coverage for petrol pumps, hotels and attractions on Indian highways
can be patchy. Missing data is a known limitation. Be transparent rather
than inventing coverage.

## 8. API contract

Keep the first version simple: one main endpoint is sufficient.

### `GET /api/health`

Returns backend health and application name.

### `POST /api/trip/plan`

Illustrative request:

```json
{
  "origin": "Mumbai, India",
  "destination": "Panaji, Goa, India",
  "departure_time": "2026-12-23T06:00:00+05:30",
  "vehicle": {
    "type": "car",
    "fuel_type": "petrol",
    "mileage_kmpl": 15,
    "tank_capacity_l": 45,
    "current_fuel_l": 20
  },
  "preferences": {
    "reserve_fraction": 0.15,
    "max_detour_minutes": 15,
    "interests": ["scenic", "food", "budget"]
  }
}
```

Illustrative response shape (values are examples, not live route facts):

```json
{
  "route": {
    "distance_km": 0,
    "duration_minutes": 0,
    "geometry": {}
  },
  "fuel_analysis": {
    "safe_range_km": 0,
    "estimated_fuel_required_l": 0,
    "recommended_stops": [],
    "warnings": []
  },
  "places": [],
  "itinerary": {
    "summary": "",
    "stops": []
  },
  "warnings": []
}
```

Use Pydantic request and response models. Keep provider-specific
response parsing inside provider/service modules, not in React.

## 9. Suggested repository structure

Keep the structure small enough for a five-day sprint. Adjust it if the
actual implementation makes a simpler structure more sensible.

```text
travelfree/
├── frontend/
│   ├── src/
│   │   ├── components/
│   │   ├── pages/
│   │   ├── services/
│   │   ├── App.jsx
│   │   └── main.jsx
│   └── package.json
├── backend/
│   ├── app/
│   │   ├── main.py
│   │   ├── schemas.py
│   │   ├── api.py
│   │   ├── routing.py
│   │   ├── fuel.py
│   │   ├── places.py
│   │   ├── geo.py
│   │   └── itinerary.py
│   ├── tests/
│   │   ├── test_fuel.py
│   │   ├── test_places.py
│   │   └── test_grounding.py
│   └── requirements.txt
├── docs/
│   └── architecture.md
├── .gitignore
└── README.md
```

Do not over-engineer the folder structure. The code should remain easy
to navigate.

## 10. Five-day implementation target

### Day 1 --- Backend foundation, routing and fuel engine

- Create GitHub repository and local project skeleton.
- Get FastAPI running.
- Implement route retrieval.
- Implement validated vehicle inputs and deterministic fuel
  calculations.
- Add unit tests for reserve, range, destination-within-range and
  invalid inputs.
- Demonstrate Mumbai → Goa route data and fuel calculation.

### Day 2 --- Places and geospatial logic

- Query Overpass for fuel stations and relevant stops near the route.
- Implement route corridor and candidate filtering with Shapely.
- Calculate route progress and detour estimates.
- Implement reachable fuel-stop selection and refill simulation.
- Handle missing/patchy OSM data honestly.
- Add tests for station reachability and detour filtering.

### Day 3 --- React interface

- Build trip and vehicle input forms.
- Connect React to FastAPI.
- Display route geometry using Leaflet.
- Add markers for recommended fuel stops and places.
- Display fuel analysis, warnings and trip summary.
- Keep UI functional before spending time on visual polish.

### Day 4 --- LangGraph and grounded LLM itinerary

- Add a small LangGraph workflow around the existing deterministic
  services.
- Pass only verified route, fuel and places data into the narration
  step.
- Have the LLM rank/explain returned candidates and produce a
  structured itinerary.
- Validate schema and candidate IDs.
- Reject or repair outputs that mention unknown place IDs or
  contradict backend facts.
- Test LLM failure, malformed output and empty places results.

### Day 5 --- Testing, deployment and README

- Run end-to-end checks.
- Fix high-impact bugs.
- Deploy frontend and backend using available free/student credits if
  practical.
- Document setup, environment variables, architecture, limitations and
  attribution.
- Record a concise two-minute demo.
- Ensure the public repository contains no secrets.

## 11. Evaluation and acceptance criteria

Evaluation is part of V1, not an afterthought.

### Fuel correctness

- Safe range uses the configured reserve against tank capacity.
- A recommended stop is reachable without consuming the reserve.
- Refill simulation resets fuel correctly.
- If destination is within safe range, no unnecessary stop is
  recommended.
- Invalid mileage, fuel or tank values are rejected.

### Places and route consistency

- Returned stops come from actual provider responses or clearly marked
  test fixtures.
- Candidate detour is within the configured budget, or clearly
  labelled when approximate.
- A stop outside the route corridor is excluded unless the user
  explicitly allows a larger detour.
- No mapped station in range results in a warning, not a fabricated
  recommendation.

### Planned LLM grounding and output (not implemented)

- Every generated stop ID exists in the supplied candidate list.
- Displayed names and numeric values are populated from backend data,
  not trusted from free-form LLM text.
- Output conforms to the expected Pydantic schema.
- Invalid or hallucinated IDs are rejected.
- LLM/provider failure does not break deterministic route and fuel
  results; return a useful fallback itinerary or explanation.

### End-to-end

- Mumbai → Goa can be planned with user-provided vehicle details.
- Route is visible on the map.
- Fuel recommendations and places are visible and explainable.
- Missing provider data and API failures produce clear messages.

## 12. Security, reliability and data handling

- Store API keys in `.env`; never commit secrets.
- Commit `.env.example` with placeholder variable names only.
- Add `.env`, virtual environments, `node_modules`, build outputs and
  local caches to `.gitignore`.
- Restrict CORS to the deployed frontend and local development origin.
- Add HTTP timeouts and handle provider errors.
- Respect Nominatim and Overpass usage policies; cache where
  appropriate.
- Do not expose provider keys in frontend code.
- Avoid collecting unnecessary personal data.
- Clearly label estimates and data limitations.

## 13. README and demo story

The README should include: - Product problem and screenshots. - Feature
list. - Architecture diagram. - Technology stack. - Local setup
instructions. - Environment variables. - API usage example. - Testing
instructions. - OpenStreetMap attribution. - Known limitations: patchy
OSM coverage, no live traffic, no live fuel prices, estimated mileage
and non-guaranteed public API availability.

Proposed future interview story (use only after the LLM workflow is implemented):

> "The LLM never owns fuel arithmetic or factual route data.
> Deterministic services calculate range, reachability and detours. The
> LangGraph workflow uses verified API-returned candidates, and a
> grounding check prevents the narrator from introducing unknown places.
> I chose OSM-based services to keep the MVP accessible and handle
> sparse data with explicit warnings."

Do not claim performance metrics, user numbers or accuracy results
unless they have actually been measured.

## 14. Instructions for Codex

1. **Inspect the existing repository before making changes.** Do not
   assume it is empty.
2. Read this context and propose a concise implementation plan before
   coding if the user has not already approved a specific task.
3. Preserve the agreed product scope and architecture. If you believe a
   change is needed, explain the trade-off first.
4. Build the smallest end-to-end slice that can be run and tested.
5. Do not silently add databases, authentication, paid APIs, complex
   agent frameworks or unnecessary dependencies.
6. Keep fuel, route and geospatial calculations deterministic and
   independently testable.
7. Keep the LLM grounded in backend-provided data. Never trust
   free-form model-generated locations or numbers.
8. Add tests alongside each core feature.
9. Explain commands to run, files changed, assumptions and test
   results.
10. Do not claim a test or feature works unless you actually ran or
    verified it.
11. Never commit credentials, API keys or `.env` files.
12. Prefer readable code and explicit error handling over clever
    abstractions.
13. Ask for approval before making a major architectural change or
    introducing a paid dependency.

### First task for Codex

Read this file and inspect the repository. Then propose the Day 1
implementation plan, including: - the minimal file structure; - the
route provider and request format; - the Pydantic input/output
contracts; - the fuel calculation and reserve rules; - the first unit
tests; - how to run the backend and verify the Mumbai → Goa example.

**Do not start coding until the user approves the plan.**
