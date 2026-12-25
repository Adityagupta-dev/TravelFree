# TravelFree â€” Development Report

**Date:** 24 December 2026
**Focus:** Frontend foundation and API integration; local OSM dataset expansion and SQLite v3 validation; response-selection improvements; performance measurement
**Demo route:** Mumbai â†’ Panaji, Goa

## 1. Executive summary

24 December was a substantial integration day for TravelFree. Work covered both the user-facing frontend and the local OSM data pipeline.

On the frontend, the React/Vite/TypeScript/Tailwind application foundation was established, the trip-planning form was connected to the FastAPI endpoint, and the Leaflet route map and place/fuel markers were developed and validated.

On the data side, the OSM category model was expanded beyond fuel, restaurants, cafes and viewpoints to include historical, natural and general tourist attractions. The Western Zone PBF was re-ingested into a new SQLite schema v3 database, and an integration test exercised the real API endpoint against the v3 database while mocking external OSRM calls. Category-aware response selection was also implemented to prevent restaurants from consuming almost the entire response limit.

The day included a local SQLite API benchmark. A 10-request sequential run returned HTTP 200 for all requests, with median HTTP latency of 2,692.891 ms. The benchmark matched a local database snapshot, but did not conclusively prove provider provenance.

## 2. Frontend work

### 2.1 Frontend foundation

A frontend application was created using:

- React 19
- Vite 8
- TypeScript 5.9
- Tailwind CSS 4
- Leaflet 1.9
- React-Leaflet 5

The scaffold included the application entry point, home page, header, trip-planning form, API service/types and map component.

Verification recorded during implementation:
- Vite production build passed.
- TypeScript checks passed.
- ESLint passed.
- Dependency audit reported zero vulnerabilities at that point in the session.

### 2.2 Trip-planning form and API integration

The form was connected to `POST /api/trip/plan`. The UI included trip inputs and loading, error and success states. The frontend used `VITE_API_BASE_URL`, with an example value pointing to the local FastAPI server.

The form's initial demo defaults included Mumbai â†’ Panaji, petrol, 15 km/L mileage, 45 L tank capacity and 20 L current fuel.

CORS and browser connectivity were checked. The browser could reach FastAPI, but the live trip response was not yet reliably verified during the early integration attempt because Overpass returned HTTP 502 and then timed out.

### 2.3 Map and place display

The frontend map work included:
- Leaflet map and OpenStreetMap tile layer.
- Rendering the returned GeoJSON LineString as a route.
- Converting GeoJSON coordinate order `[longitude, latitude]` into Leaflet `[latitude, longitude]`.
- Start and destination markers derived from route geometry.
- Fuel station markers based on returned fuel recommendations.
- Place markers for supported categories.
- Popups and category filters.
- A Places Explorer panel alongside the map.

The UI work was designed to consume actual API response fields rather than fabricate coordinates or places.

## 3. OSM category expansion

### 3.1 New categories

The existing place classifier and ingestion pipeline were expanded with:

- `historical_attraction`
- `natural_attraction`
- `tourist_attraction`

The category precedence was kept explicit so that more specific categories retain priority. For example:
- `amenity=fuel` remains fuel even if attraction-related tags are also present.
- `tourism=viewpoint` remains viewpoint even when historic or natural tags are present.
- `tourism=attraction` combined with allowlisted historic features can become `historical_attraction`.
- `tourism=attraction` combined with allowlisted natural features can become `natural_attraction`.
- Generic `tourism=attraction` becomes `tourist_attraction`.

A standalone `waterway=waterfall` is not automatically classified as a natural attraction; the implemented rule requires the visitor-interest evidence specified in the classifier.

Original OSM tags are retained. Historic or natural features without visitor-interest evidence are not indiscriminately included.

### 3.2 Overpass query changes

The Overpass query was expanded to include:
- `tourism=attraction`
- `tourism=museum` with a `historic` tag

The query was not broadened to every historic or natural feature. Standalone waterfalls were not added as a general category query.

### 3.3 SQLite schema v3

The SQLite schema was extended to accept the three new categories. Readers retained compatibility with earlier database schema versions:
- v1 remains readable, with extract coverage unknown.
- v2 remains readable, with extract-bound metadata.
- v3 supports the expanded category set and coverage metadata.

The old v2 database was not overwritten. A new v3 database was built separately.

## 4. Western Zone PBF v3 rebuild and audit

The new database was built from the Western Zone PBF extract. The generated SQLite database was kept outside the repository.

Recorded build metadata:
- Schema version: 3
- Total records: 11,762
- Build timestamp: `2026-12-24T14:43:36.362607+00:00`
- Extract: Geofabrik Western Zone (`western-zone-261223.osm.pbf`)

### Category counts in the rebuilt database

| Category | Records |
|---|---:|
| Fuel | 2,416 |
| Restaurants | 6,313 |
| Cafes | 2,084 |
| Viewpoints | 344 |
| Historical attractions | 93 |
| Natural attractions | 25 |
| Tourist attractions | 487 |
| **Total** | **11,762** |

The three new categories contributed 605 records.

The v3 database was checked for SQLite/RTree integrity. The recorded verification found zero missing RTree entries, zero orphan entries and zero entries failing to cover their place coordinates.

### Route-corridor integration test

A new integration test exercised the real `/api/trip/plan` endpoint and real SQLite discovery against the v3 database. External OSRM route and Table calls were mocked, and Overpass fallback was disabled and guarded against calls.

The test verified:
- The exact v3 database path was passed to the database-opening layer.
- The pre-selection route-corridor dataset contained 1,319 records.
- The expected seven category counts were represented.
- The capped response contained 10 historical and 18 tourist attractions, with zero natural attractions.
- Fuel analysis matched the v2 comparison under the same mocked route and Table inputs.
- Both v2 and v3 databases remained unchanged and were opened read-only.

The focused integration test passed. This is a test-level integration proof; it is distinct from proving which database a separately running server process is using.

## 5. Category-aware response selection

### Problem

The local corridor contained more places than the API response limit. The previous global sampling strategy allowed restaurants to dominate the response and left too few slots for other categories. This was visible in the earlier response where only two viewpoints were returned despite more being present in the corridor dataset.

### Change

The response selector was changed to allocate places progressively across available categories, sample each category across route progress, and release unused slots when a category has fewer candidates than its allocation.

The policy preserves all fuel records when they fit while still leaving representation for other available categories. Stable route-progress and ID ordering are retained.

A fixture with 17 fuel, 63 restaurants, 18 cafes and 24 viewpoints produced 17 fuel, 41 restaurants, 18 cafes and 24 viewpoints under the 100-place cap.

This fixture result demonstrates selector behaviour; it is not a claim that every live response has those exact counts.

## 6. Testing and verification

The work on this date included:
- Frontend production build.
- TypeScript checks.
- ESLint checks.
- Frontend/API connectivity and CORS checks.
- OSM classifier and ingestion tests.
- SQLite schema compatibility tests.
- Database build and verification checks.
- Category-aware selection tests.
- v3 endpoint/database integration test.
- Backend test runs reported at different milestones, including 746 passing tests after the category-expansion work.

Test counts are milestone-specific. They should not be added together as if they were separate test cases.

## 7. Performance benchmark observations

A 10-request sequential local-database API benchmark recorded:
- 10 of 10 HTTP requests succeeded.
- Median HTTP latency: 2,692.891 ms.
- Minimum: 2,520.656 ms.
- Maximum: 2,982.511 ms.
- 100 places returned per request.
- Snapshot comparison matched the local database contents.
- Benchmark source status: `snapshot_matched_server_source_not_proven`.

A separate instrumented 10-request run recorded:
- Median HTTP latency: 3,087.074 ms.
- Original route retrieval median: 1,126.253 ms.
- SQLite bounding-box query median: 63.183 ms.
- Corridor filtering median: 108.750 ms.
- OSRM Table request median: 701.671 ms.
- Fuel candidate preparation median: 83.602 ms.
- Fuel planner median: 0.282 ms.
- Response construction median: 726.723 ms.

The later batched route-progress run recorded a 2,692.891 ms median HTTP latency and 268.197 ms median response construction. These are separate runs and should not be mixed into a single timing profile.

The route-progress implementation was batch-projected using Shapely vectorized operations and PyProj. An offline benchmark with 1,279 synthetic places and 8,042 route coordinates reported:
- Scalar median: 898.969 ms.
- Batch median: 292.696 ms.
- Speed-up: 3.07Ã—.
- Maximum progress difference: 0 km.
- Selected IDs identical.

These figures are descriptive observations, not controlled production guarantees. The live benchmark's source provenance was not conclusively established by snapshot matching alone.

## 8. Difficulties and limitations

1. **External Overpass reliability:** Earlier live Overpass requests had repeatedly returned 502/504 responses or timed out. The local PBF/SQLite path reduces dependence on live Overpass during trip planning.
2. **Category coverage:** Adding categories to the classifier does not mean every route has examples in every category. The v3 integration response had zero natural attractions.
3. **Response-cap bias:** Global sampling overrepresented restaurants. Category-aware allocation was introduced to address this.
4. **Snapshot versus provider provenance:** A benchmark matching the local snapshot does not conclusively prove the server selected that provider.
5. **OSM completeness and freshness:** The dataset represents mapped OSM records at extract time. It is not a complete inventory of operating places.
6. **Frontend live integration:** Early frontend/API checks were affected by Overpass failures. Later local-database integration work is recorded separately in the 25 December report.
7. **Benchmark variability:** Sequential live requests are affected by network and external service latency. Small samples do not justify p95 or production-capacity claims.

## 9. What worked

- React/Vite/TypeScript/Tailwind frontend foundation.
- Trip-planning form and API service integration.
- Leaflet route map and map-based place/fuel display.
- Expanded OSM category classification and ingestion.
- SQLite schema v3 with backwards-compatible readers.
- Actual v3 database rebuild and integrity verification.
- v3 endpoint/database integration test.
- Category-aware place selection.
- Batched route-progress calculation with identical selected IDs in the offline comparison.
- Local SQLite API benchmark with 10 successful requests.

## 10. What remained unfinished

- A deterministic itinerary builder; the API itinerary was still empty.
- Fuel-stop quality review, especially the required station selected at route progress 0 km with approximately 8.6 km detour.
- Permanent backend environment configuration and startup documentation.
- Definitive provider-provenance instrumentation.
- Broader live validation of attraction coverage along the entire route.
- LangGraph/LLM explanation layer.

## 11. Next steps

1. Ensure local database configuration is reliable and documented.
2. Inspect the fuel-stop candidate measurements and selection logic.
3. Implement deterministic itinerary generation using verified OSM candidates and route/detour constraints.
4. Add itinerary tests before adding LLM narration.
5. Continue frontend refinement using actual API response data.
6. Add explicit provider provenance to benchmark output.
7. Keep PBF, generated SQLite databases and machine-specific secrets/paths out of Git.

## 12. Conclusion

24 December advanced TravelFree on two fronts: the user-facing trip-planning experience and the underlying local place-data pipeline. The frontend foundation and API integration were established, the OSM taxonomy was expanded, a new v3 SQLite dataset was built and validated, and response selection was made more balanced. The next major product gap is converting discovered candidates into a useful itinerary while validating fuel-stop quality and keeping all recommendations grounded in deterministic calculations.
