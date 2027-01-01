# TravelFree — Project Context

> Historical project notes. See [README](README.md) for current setup and API behaviour. Planning now validates recommendations before publication. Explanations require a separate request and new generation requires a positive UTC daily budget.

**Last updated:** 26 December 2026
**Repository:** https://github.com/Adityagupta-dev/TravelFree
**Branch:** `main`
**Latest reported commit:** `8ea6916e641a87f6208b4589c18f1e59cc4c9c30` — `Integrate grounded Gemini itinerary explanations`

This document is the working source of truth for TravelFree's product goals, architecture, implementation status, engineering constraints and next milestones. Update it when a meaningful decision or implementation state changes.

---

## 1. Product overview

TravelFree is an India-focused road-trip co-pilot. It combines route planning, deterministic fuel guidance, places along the route, measured detours, an ordered itinerary and AI-generated explanations grounded in the plan.

The initial demo route is **Mumbai → Panaji, Goa**.

The product should help a driver answer:

1. What does my route look like?
2. Where might I need to refuel while preserving a safety reserve?
3. Which useful places can I visit without excessive detours?
4. Why might each suggested stop be worth considering?

### Product direction

The chosen direction is a **balanced travel guide**, with practical road-trip planning as its differentiator. It should combine historical/cultural context, attractions, food and practical visitor information without becoming a generic AI tourist-guide chatbot.

The product must remain useful when enrichment data is sparse or external services are unavailable.

---

## 2. Non-negotiable engineering principles

### Deterministic calculations; LLM explanations

- Python owns fuel calculations, route distances, detour calculations, candidate filtering and stop selection.
- OpenRouter explains the already-computed plan. It must not calculate fuel, invent places, select arbitrary coordinates or overwrite measured values.
- The LLM receives bounded context containing validated request details and selected deterministic results.
- AI failure or invalid AI output must not make an otherwise successful deterministic trip-planning request fail.

### Grounding

- Every itinerary stop originates from discovered place data and retains a stable identifier.
- Explanations may use only facts supplied in context.
- Missing data remains unknown. Do not invent opening hours, amenities, scenery, access, popularity, food quality, historical facts or convenience.
- Pydantic validates structure and references; it does not prove every natural-language claim is true.
- Prompt instructions improve behaviour but are not deterministic semantic validation. Do not claim otherwise.

### Graceful degradation

- Routing, discovery, detour measurement and AI enrichment are separate concerns.
- Failure of optional enrichment or the LLM must not break deterministic trip planning.
- Missing data should produce a neutral explanation or explicit warning, not fabricated information.
- OSM coverage can be incomplete, particularly for fuel stations and businesses on Indian highways.

### Keep the MVP focused

Do not introduce extra agents, databases, providers or infrastructure without a demonstrated need. Prefer small, testable components and explicit data contracts.

---

## 3. Technology stack

### Backend

- Python 3.12.x (the active environment was Python 3.12.3 at the latest recorded check).
- FastAPI and Pydantic v2.
- Pytest.
- OSRM for route and table requests.
- OpenStreetMap data, including local SQLite-backed place discovery and optional Overpass discovery.
- Shapely and PyProj for geospatial filtering and metric calculations.
- LangGraph for the itinerary-explanation workflow.
- HTTPX for OpenRouter chat completions.
- `python-dotenv` for loading the repository-root `.env`.

### Frontend

- React, Vite, TypeScript and Tailwind CSS.
- Leaflet and React-Leaflet.
- OpenStreetMap tiles.

### AI provider

The on-demand provider uses OpenRouter JSON mode and validates the returned draft with Pydantic.

- Default `OPENROUTER_MODEL`: `nvidia/nemotron-3.5-super-vl:free`.
- Base URL: `OPENROUTER_BASE_URL=https://openrouter.ai/api/v1`. Use explicit free NVIDIA models only.
- API key variable: `OPENROUTER_API_KEY`.
- Feature flag: `TRAVELFREE_LLM_ENABLED`.
- Model availability, quotas and free-tier terms can change. Verify current provider documentation before relying on them.

Never commit `.env`, API keys or credentials. Do not paste keys into chat, screenshots, logs or issue reports. If a key is exposed, revoke it and create a replacement.

---

## 4. Repository and local development

The backend uses a flat application package under `backend/app`.

Important known modules:

```text
TravelFree/
├── backend/
│   ├── app/
│   │   ├── __init__.py
│   │   ├── config.py
│   │   ├── fuel.py
│   │   ├── geo.py
│   │   ├── itinerary.py
│   │   ├── itinerary_graph.py
│   │   ├── llm_provider.py
│   │   ├── local_places.py
│   │   ├── main.py
│   │   ├── places.py
│   │   ├── routing.py
│   │   ├── schemas.py
│   │   └── trip_planning.py
│   ├── tests/
│   └── requirements.txt
├── frontend/
├── docs/
├── langgraph-learning/          # Local learning folder; currently untracked
├── .env                         # Local only; never commit
├── .gitignore
├── PROJECT_CONTEXT.md
└── README.md
```

This is a guide to important known paths, not a guarantee that every file is listed. Inspect the repository before making structural assumptions.

The root virtual environment is `TravelFree/.venv`.

Run the backend from the repository root:

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --app-dir backend
```

Or from the `backend` directory:

```powershell
..\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8000
```

Swagger UI: `http://127.0.0.1:8000/docs`

Frontend commands should be run from `frontend`; inspect `package.json` for the current scripts.

---

## 5. Backend request and planning flow

Main routes:

- `GET /api/health`
- `POST /api/trip/plan`

The trip endpoint accepts a validated `TripPlanRequest` and returns a `TripPlanResponse`.

The deterministic flow is broadly:

1. Validate trip and vehicle input using Pydantic.
2. Retrieve and validate the route from OSRM.
3. Discover places using the configured local SQLite source; Overpass can be enabled as a fallback or alternative according to configuration.
4. Project route and place coordinates into a suitable metric coordinate system.
5. Filter candidates against the configured route corridor.
6. Build a bounded itinerary shortlist and remove duplicate or unsuitable candidates.
7. Measure candidate detours using OSRM Table requests.
8. Build the measured itinerary, applying individual detour and stop-count limits.
9. Evaluate fuel stations separately, using measured route progress and detours.
10. Run deterministic fuel planning with reserve and refill assumptions.
11. Assemble the deterministic `TripPlanResponse`.
12. If AI is enabled and configured, optionally generate an explanation. AI failure or invalid output falls back to the deterministic response.

Check `trip_planning.py`, `itinerary.py`, `fuel.py` and `main.py` before changing exact behaviour.

### Module responsibilities

- `routing.py`: OSRM route and table interactions.
- `places.py`: OSM/Overpass parsing and place utilities.
- `local_places.py`: local SQLite-backed discovery and decoding.
- `geo.py`: geospatial projection, corridor and geometry operations.
- `itinerary.py`: itinerary shortlist and measured itinerary construction.
- `fuel.py`: deterministic fuel calculations and fuel-stop planning.
- `trip_planning.py`: orchestration of deterministic route, place, itinerary and fuel planning.
- `schemas.py`: Pydantic request and response contracts.
- `llm_provider.py`: optional OpenRouter model construction and configuration.
- `itinerary_graph.py`: LangGraph explanation workflow and explanation validation.
- `config.py`: repository-root `.env` loading.
- `main.py`: FastAPI routes, response assembly and optional AI explanation integration.

---

## 6. Fuel-planning rules

Fuel planning is deterministic. The LLM must never calculate or alter these values.

Current design includes:

- Fuel range based on current fuel and vehicle mileage.
- A safety reserve, defaulting to 15% of tank capacity.
- Required and optional refuelling stops.
- Route progress and measured detour information.
- A full-tank refill assumption when the planner determines a refill is required to make the remaining journey feasible.
- Optional early-refill logic with configurable margin and detour constraints.

Full-refill behaviour is an explicit MVP assumption, not a claim that every driver will refill to capacity.

Fuel estimates depend on actual mileage and driving conditions. Responses should retain appropriate warnings.

Do not change fuel logic while working on place enrichment unless the task explicitly requires it and includes dedicated tests.

---

## 7. Place discovery and itinerary

### Discovery

OSM records use stable identifiers such as `node/12345`, `way/12345` and `relation/12345`.

`OSMPlace` retains original OSM tags alongside normalized identity, name, category and coordinates.

The local SQLite source restores stored tags and reconstructs normalized OSM records. Inspect `config.py` and `local_places.py` for exact environment variable names and behaviour.

OSM coverage is incomplete. Never invent a fuel station, restaurant, attraction or facility to fill a gap.

### Itinerary selection

- Fuel stations are handled separately from non-fuel itinerary stops.
- Non-fuel candidates are selected from corridor-filtered place data.
- Candidate detours are measured, not guessed.
- The measured itinerary is bounded by configured detour and stop-count limits.
- The itinerary builder retains the selected candidate's source `OSMPlace` until final `ItineraryStop` construction.

### OSM metadata preservation

`ItineraryStop` now has an optional typed `metadata` field with an empty default.

Approved tags:

- `cuisine`
- `historic`
- `tourism`
- `leisure`
- `natural`
- `description`

Values are trimmed; blank values are omitted. The first five values are capped at 100 characters and `description` at 240 characters. Arbitrary OSM tags are excluded.

Metadata is copied from the selected candidate when `build_measured_itinerary()` constructs the final `ItineraryStop`. It flows through the existing itinerary response into `TripExplanationContext`.

Fuel recommendations are separate and currently use `PlaceResult`; they do not receive this itinerary metadata field.

---

## 8. LangGraph and OpenRouter integration

The AI workflow is deliberately small. LangGraph provides explicit orchestration; it is not evidence that the application contains autonomous agents.

Current graph stages:

1. `prepare_context`
2. `generate_explanation`
3. `validate_explanation`

The model receives bounded context built from:

- Validated origin and destination.
- Deterministic route distance and duration.
- Selected itinerary summary and stops.
- Recommended fuel stops.
- Planning and fuel warnings.
- Selected itinerary-stop metadata.

The graph does not receive the entire discovered-place dataset or raw route geometry.

### Structured output and validation

The model returns structured explanation data including:

- Trip summary.
- Per-stop explanations.
- Referenced stop IDs.

Validation checks structured shape, stop references and other configured restrictions. The current implementation also restricts numeric digits in natural-language explanation text to avoid repeating raw measurements. Review the actual schemas and tests before changing this behaviour.

### Provider configuration and fallback

- AI is optional.
- `TRAVELFREE_LLM_ENABLED` must be truthy and `OPENROUTER_API_KEY` must be present for the provider to be created.
- Missing key or disabled flag means deterministic response only.
- Expected provider or explanation-validation failures fall back to the deterministic response.
- Unexpected programming errors should not be hidden by a broad `except Exception`.
- Do not log API keys or sensitive provider request content.

The graph is currently compiled for an enabled request rather than globally cached. This was accepted for the MVP; do not optimise prematurely.

### Current grounding limitation

The prompt distinguishes metadata-supported facts from neutral category descriptions and unsupported claims.

Examples:

- `historic=fort` supports describing a place as a fort; it does not establish detailed historical facts.
- `tourism=viewpoint` does not prove scenic quality or what can be seen.
- A cafe/restaurant category does not establish cuisine, food quality or amenities.
- Access, convenience, popularity, opening hours and facilities must not be asserted without supporting data.
- Detour claims must be supported by measured detour fields.

**These are prompt instructions, not deterministic semantic guarantees.** Tests verify prompt content and structured validation, not that OpenRouter always obeys every factual constraint. Do not describe this as complete hallucination prevention.

---

## 9. Implementation status — 26 December 2026

### Implemented

- FastAPI backend and trip-planning endpoint.
- OSRM route retrieval and route-table detour measurements.
- Deterministic fuel planning and safety reserve logic.
- OSM place discovery and local SQLite-backed discovery.
- Geospatial route corridor filtering.
- Bounded, measured non-fuel itinerary.
- React/Vite/TypeScript frontend with Leaflet-based map and itinerary/place UI.
- LangGraph explanation workflow.
- Optional OpenRouter structured-output integration.
- `.env` loading from repository root with environment-variable precedence.
- Deterministic fallback when AI is disabled, unavailable or returns expected provider/validation errors.
- Selected OSM metadata preservation for itinerary stops.
- Evidence-aware explanation prompt guidance.
- Regression tests for the above behaviour.

### Latest verification

Latest reported full backend suite:

```text
837 passed
```

The latest grounding-prompt task reported 26 focused graph tests passing, 837 tests passing in the full backend suite, and no Gemini API calls during that test run.

A previous full test run after metadata preservation reported 832 passed; the later grounding-prompt change raised the current reported total to 837.

Do not claim the latest frontend lint/build has been rerun after the backend AI changes unless it has actually been run.

### Git state

Latest reported commit:

```text
8ea6916e641a87f6208b4589c18f1e59cc4c9c30
Integrate grounded Gemini itinerary explanations
```

The commit was created and the push command reported success. A subsequent independent `git ls-remote` verification could not resolve GitHub's hostname, so the push command's success is recorded but independent remote verification was inconclusive.

The tracked working tree was reported clean after the commit.

These local untracked items were intentionally excluded:

```text
backend/inspect_db.py
backend/scripts/diagnose_live_categories.py
langgraph-learning/
```

Do not stage them without reviewing their purpose and contents.

---

## 10. Environment configuration

The repository-root `.env` is local-only and ignored by Git.

Relevant AI settings:

```dotenv
OPENROUTER_API_KEY=
TRAVELFREE_AI_DAILY_BUDGET=0
TRAVELFREE_LLM_ENABLED=true
```

Use placeholders in documentation and `.env.example`, never an actual key.

The backend config loader resolves the repository-root `.env` and uses `override=False`, so operating-system environment variables take precedence.

The `.gitignore` should continue to exclude:

```gitignore
.env
.env.*
!.env.example
```

Before every commit, inspect staged files for credentials, local absolute paths, databases, PBF extracts and generated data.

---

## 11. Next milestone: Place Enrichment Layer

The next major feature is a separate place-enrichment layer for a balanced travel guide.

### Objective

Improve selected place recommendations with reliable historical, cultural, descriptive and practical context.

Examples:

- A fort: verified historical context and notable facts.
- A restaurant: cuisine and business information when a reliable source provides it.
- A viewpoint: only verified characteristics, not invented scenery.
- A road-trip stop: practical facilities and hours only when reliable and current.

### Candidate sources

1. **Wikidata** — structured facts, classifications, dates and entity relationships.
2. **Wikipedia/MediaWiki API** — human-readable descriptions and contextual information.
3. **OpenStreetMap** — existing geographic and tagged information.
4. **Business-data provider later** — ratings, reviews, photos and hours if needed and if licensing/costs are suitable.

Start with Wikidata and Wikipedia after reviewing current official API documentation, rate limits, attribution requirements, data licensing and caching rules.

Google Places is deferred. Its terms, costs, storage restrictions and display requirements must be evaluated before integration.

### Proposed architecture

```text
Selected OSM itinerary stops
        |
        v
Place identity resolution
        |
        +---- Wikidata adapter
        |
        +---- Wikipedia adapter
        |
        v
Normalized PlaceEnrichment
        |
        v
Bounded TripExplanationContext
        |
        v
Existing LangGraph + OpenRouter
```

Enrichment is optional and separate from deterministic route/fuel planning.

### Identity resolution

Do not match places by name alone. Use a combination of:

- Exact and alternative names.
- Coordinates and geographic distance.
- Place category/type.
- Language variants where available.
- Provider entity identifiers.

Use conservative acceptance thresholds. If identity is ambiguous, do not attach external information.

OpenRouter must not decide whether two provider records refer to the same physical place.

### Normalized data model

Design a Pydantic model before implementation. Conceptual shape:

```python
class PlaceEnrichment:
    stop_id: str
    description: str | None
    highlights: list[str]
    historical_context: str | None
    practical_information: dict
    sources: list[dict]
    confidence: float | None
    enriched_at: datetime | None
```

This is a sketch, not an approved final schema. Prefer typed nested source and fact models over unrestricted dictionaries.

Preserve provenance for each fact:

- Provider.
- External entity/page ID.
- Source URL.
- Retrieved timestamp.
- Licence/attribution metadata where required.
- Match confidence.
- Fact fields supported by that source.

Do not store or redistribute provider content beyond what its licence and terms permit.

### Caching

Use a separate enrichment persistence boundary rather than coupling provider-specific records to the OSM discovery schema.

A small SQLite table may be sufficient for the MVP. Cache by stable place/provider identity, record retrieval and expiry timestamps, and refresh deliberately. Do not call external enrichment APIs on every trip request.

### Suggested milestones

**Milestone 1 — Foundation**

- Define normalized Pydantic schemas.
- Define a provider interface.
- Implement a Wikidata adapter.
- Implement conservative entity matching.
- Add mocked tests.
- Store provenance and cache results.

**Milestone 2 — Wikipedia**

- Retrieve descriptions for confidently matched places.
- Normalize and bound content.
- Preserve attribution and source URLs.
- Handle missing and ambiguous matches.

**Milestone 3 — LangGraph integration**

- Add bounded enrichment to selected-stop context.
- Keep deterministic trip planning independent.
- Test sparse, enriched and provider-failure cases.
- Review factual claims and source attribution.

**Milestone 4 — Frontend**

- Add place cards with verified highlights and descriptions.
- Display source attribution.
- Distinguish unknown/unavailable practical information from confirmed facts.
- Keep detour and route measurements from the deterministic backend.

Do not add a vector database or RAG pipeline merely to retrieve a small number of place descriptions. Reassess only if volume and retrieval needs justify it.

---

## 12. Frontend and product presentation priorities

The frontend should make the product's value obvious in a short demo.

Priorities:

- Clear origin/destination and trip inputs.
- Interactive route map.
- Distinct markers for fuel stops and itinerary places.
- Readable ordered itinerary.
- Clear required versus optional fuel recommendations.
- Measured detour distance/time.
- AI explanation shown as supplementary context, not as the source of truth.
- Enriched place cards with source attribution when available.
- Honest warnings when place data is missing or stale.

Do not hide warnings to make the demo look better.

---

## 13. Testing and engineering workflow

### Backend tests

Run from `backend` using the root virtual environment:

```powershell
..\.venv\Scripts\python.exe -m pytest
```

Run focused tests while iterating, then the complete backend suite before committing.

Relevant test files include `test_main.py`, `test_itinerary.py`, `test_itinerary_graph.py`, `test_llm_provider.py`, `test_config.py`, `test_schemas.py`, `test_trip_planning.py`, and existing fuel, routing, place and geospatial tests. Check exact filenames in the current repository.

### Frontend checks

Run scripts declared in `frontend/package.json`. Historically, `npm run lint` and `npm run build` passed before the latest AI backend work. Rerun them after frontend changes.

### Codex workflow

Work in small, explicit tasks:

1. Explain the problem and intended data flow.
2. Ask Codex to inspect before changing architecture.
3. Give it a narrow implementation scope.
4. Prohibit unrelated refactors.
5. Ask for focused tests and then the full suite.
6. Review the diff, error boundaries, data contracts and security.
7. Verify claims independently where practical.
8. Commit coherent changes only after review.

Do not blindly accept Codex summaries. A test passing proves only what that test actually exercises.

---

## 14. Explicitly out of scope for the current MVP

Unless deliberately approved later:

- Live traffic.
- Live fuel prices.
- Fuel-station availability guarantees.
- Booking, payments or reservations.
- User accounts and social features.
- Voice assistant.
- Offline maps.
- Autonomous multi-agent browsing.
- Complex vector database/RAG infrastructure.
- Paid business-data integration before licensing and cost review.

---

## 15. Portfolio and interview positioning

TravelFree is intended to be a credible AI engineering portfolio project.

The strongest technical story:

- Deterministic route, fuel and detour calculations.
- Geospatial place discovery and filtering.
- Explicit LangGraph orchestration.
- OpenRouter structured output with bounded context.
- Graceful fallback to deterministic results.
- Data provenance and conservative place matching.
- Tests for calculations, validation and failure behaviour.

Avoid claiming:

- The application is fully autonomous.
- Prompt instructions guarantee hallucination prevention.
- All OSM places or fuel stations are complete/current.
- AI calculates fuel or route measurements.
- Unimplemented enrichment providers are integrated.
- Production-scale reliability without evidence.

A defensible interview explanation:

> TravelFree separates deterministic trip planning from AI-generated explanations. Python owns route-related calculations, fuel feasibility, candidate selection and measured detours. LangGraph orchestrates a bounded OpenRouter explanation workflow, and expected AI failures fall back to the deterministic plan. The next step is adding source-attributed place enrichment without making external knowledge services a dependency of core trip planning.

---

## 16. Update protocol

Whenever this document is updated:

- Change the `Last updated` date.
- Update the latest verified commit and test counts.
- Move features from planned to implemented only after code and tests exist.
- Record provider and model changes.
- Remove obsolete implementation details.
- Keep secrets and personal machine paths out.
- Keep product goals separate from implementation facts.
- Never treat a proposed architecture as an implemented feature.

**Immediate next priority:** begin Place Enrichment Milestone 1, then integrate verified context into the existing LangGraph workflow and frontend.
