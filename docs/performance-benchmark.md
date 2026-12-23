# TravelFree — Performance Benchmark

**Last updated:** 23 December 2026
**Feature:** Backend trip planning
**Benchmark route:** Mumbai → Panaji, Goa
**Benchmark type:** Sequential live API requests using the same trip inputs

## 1. Executive summary

TravelFree's trip-planning backend was initially measured at approximately 32.76 seconds. Replacing repeated individual OSRM route requests with one OSRM Table API request reduced the number of OSRM requests from 20 to 2 and produced a subsequent live measurement of 13.98 seconds.

After adding detailed geometry instrumentation, three further live requests were made with the same route and dataset sizes. Their total times were 12.066, 8.742 and 6.763 seconds. The median total time across those three runs was **8.742 seconds**.

The measurements identified place-coordinate projection as the main local geometry cost. That optimisation has now been implemented: place projection is batched with Shapely 2.2 and a reusable PyProj Transformer, and corridor membership uses vectorized `intersects()`. The reported median projection time fell from 2.800 seconds to 0.0178 seconds; the reported median total time fell from 8.742 seconds to 6.3645 seconds. The full backend test suite passed with **444 tests**.

> These are observed live measurements, not controlled laboratory benchmarks. Sequential-run variability is substantial, so the figures should be treated as indicative rather than guaranteed performance.

## 2. Initial implementation: individual OSRM requests

The original implementation used individual OSRM Route API requests to evaluate fuel stations and adjacent station pairs.

For 10 selected fuel stations, the backend made:

| Operation | OSRM requests |
|---|---:|
| Original route | 1 |
| Origin → each station → destination evaluation | 10 |
| Adjacent station-pair measurements | 9 |
| **Total** | **20** |

### Initial live benchmark

| Processing stage | Duration |
|---|---:|
| Original route retrieval | 1.60 s |
| Overpass discovery | 4.00 s |
| Geometry conversion and corridor filtering | 4.75 s |
| Fuel-station OSRM evaluations | 12.27 s |
| Station-to-station OSRM measurements | 9.89 s |
| Fuel planner execution | 0.0004 s |
| **Total** | **32.76 s** |

The largest cost was sequential network I/O to OSRM.

## 3. Optimisation: OSRM Table API

The backend was changed to use the OSRM Table API to retrieve multiple distance and duration measurements in a single matrix request. The original route request remains, and the Table request replaces the 10 individual station evaluations and 9 station-pair requests.

For 10 selected fuel stations, the Table coordinates are ordered as follows:

- Index 0: original snapped origin.
- Indices 1–10: selected fuel stations in route-progress order.
- Index 11: original snapped destination.

The Table request uses source indices `0;1;...;10` and destination indices `1;2;...;11`.

### Matrix indexing

Here `i` and `j` are station indices in the coordinate list, where stations are numbered 1 through 10. The matrix column index is the position in the destinations list.

| Measurement | Matrix cell |
|---|---|
| Origin → station i | `matrix[0][i-1]` |
| Station i → destination | `matrix[i][10]` |
| Station i → station j | `matrix[i][j-1]` |

The Table response is validated for expected dimensions and valid numeric values. Null cells represent unavailable route measurements and must remain unavailable; they must not be converted to zero or replaced with fabricated estimates.

The individual route-via-stop helper remains available but is not used in the normal trip-planning workflow.

### Live benchmark after Table API integration

| Processing stage | Duration |
|---|---:|
| Original route retrieval | 1.69 s |
| Overpass discovery | 5.09 s |
| Geometry conversion and corridor filtering | 5.90 s |
| Fuel-station Table API request | 0.92 s |
| Fuel planner and matrix processing | Negligible |
| **Total** | **13.98 s** |

### Before/after comparison

| Metric | Original implementation | Table API implementation |
|---|---:|---:|
| Total measured time | 32.76 s | 13.98 s |
| OSRM requests | 20 | 2 |
| OSRM request reduction | — | 90% |
| Measured execution-time reduction | — | Approximately 57.3% |

This comparison is based on individual live measurements and is not a controlled repeated benchmark.

## 4. Geometry instrumentation

The combined geometry timer was split into the following stages:

1. GeoJSON to Shapely LineString conversion.
2. Route projection.
3. Corridor creation.
4. Place projection.
5. Spatial filtering.
6. Route-progress calculation, measured separately because it occurs after corridor filtering.

The instrumentation records stage duration and relevant input/output counts. The instrumentation-only change retained scalar geometry operations and did not introduce caching, vectorization, STRtree or Overpass changes.

The full backend test suite passed after instrumentation: **440 passed**.

## 5. Three-run live benchmark after instrumentation

All three runs used the same Mumbai → Panaji request. Each reported:

- 8,042 route coordinates.
- 6,188 discovered places.
- 6,188 projected place points.
- 1,279 places retained by the route corridor.
- 156 corridor-eligible fuel candidates processed for route progress.
- 10 selected fuel-station candidates for the Table request.
- 2 OSRM requests: original route and Table API.

### Stage timings

All values are seconds. Small differences may occur due to rounding.

| Stage | Run 1 | Run 2 | Run 3 | Median |
|---|---:|---:|---:|---:|
| Original route retrieval | 1.998663 | 1.289093 | 1.493381 | **1.493381** |
| Overpass discovery | 3.823479 | 3.227403 | 2.526937 | **3.227403** |
| GeoJSON conversion | 0.012161 | 0.013415 | 0.007237 | **0.012161** |
| Route projection | 0.010657 | 0.006946 | 0.002376 | **0.006946** |
| Corridor creation | 0.335585 | 0.487313 | 0.155769 | **0.335585** |
| Place projection | 4.940229 | 2.800472 | 1.698159 | **2.800472** |
| Spatial filtering | 0.078332 | 0.083281 | 0.079153 | **0.079153** |
| Route-progress calculation | 0.081970 | 0.095337 | 0.088511 | **0.088511** |
| OSRM Table request | 0.775760 | 0.728649 | 0.705268 | **0.728649** |
| **Total trip planning** | **12.066084** | **8.741639** | **6.762642** | **8.741639** |

### Observations

- Total request time varied from 12.066 seconds to 6.763 seconds across sequential runs, despite identical logged dataset counts.
- Place projection varied from 4.940 seconds to 1.698 seconds. Its median was 2.800 seconds.
- Place projection was substantially more expensive than the spatial predicate pass, whose median was approximately 0.079 seconds.
- Overpass discovery also varied, from 3.823 seconds to 2.527 seconds; its median was 3.227 seconds.
- Route retrieval and OSRM Table timings also varied, consistent with external service and network variability.
- The total-time median is the middle observed run (8.742 seconds). It is not a p95 measurement and three samples are insufficient for a robust statistical performance claim.

### Current bottleneck assessment

The clearest local geometry optimisation target is place projection. The scalar implementation projects all 6,188 places individually, and inspection found that a PyProj Transformer was constructed repeatedly during point projection. Route-progress calculation also projects fuel-station points and was measured separately.

The spatial filtering predicate itself is comparatively inexpensive. Therefore, the first optimisation should focus on eliminating repeated Transformer construction and batching coordinate projection. Vectorizing `intersects()` can be included while preserving its exact semantics, but it is not currently the dominant measured cost.

## 6. Planned geometry optimisation — historical plan (implemented; see Section 10 below)

The original proposed change was:

1. Reuse a PyProj Transformer rather than constructing one for each place.
2. Batch-project place coordinates using Shapely 2.2 vectorized geometry operations with the same Transformer.
3. Apply vectorized `intersects()` against the existing corridor.
4. Preserve input order by applying the resulting boolean mask to the original `OSMPlace` sequence.
5. Return the original `OSMPlace` objects, not replacement objects.

### Constraints

- Preserve EPSG:4326 → EPSG:32643.
- Preserve longitude as x and latitude as y (`always_xy=True` where applicable).
- Preserve the existing 5 km corridor buffer.
- Preserve `intersects()` semantics, including points on the corridor boundary. Do not substitute `contains()`.
- Preserve input ordering and object identity.
- Do not change fuel-planning rules, Overpass queries, caching or route calculations as part of this optimisation.
- Do not introduce STRtree unless later representative benchmarks demonstrate a benefit.

### Correctness tests required

Compare the optimised implementation against the existing scalar implementation for:

- Points inside the corridor.
- Points outside the corridor.
- Points exactly on the corridor boundary.
- Empty inputs.
- Mixed place categories.
- Input ordering and original object identity.
- Projected coordinates against scalar PyProj results.
- Route-progress results.

Run the full backend test suite. This plan was subsequently implemented and benchmarked; see the implemented optimisation section below.

## 7. Reliability and correctness principles

Performance changes must not weaken correctness:

- Preserve null OSRM matrix cells and warn when measurements are unavailable.
- Validate matrix dimensions and numeric values.
- Keep distances and durations finite and non-negative where required.
- Preserve original route geometry and snapped endpoint coordinates.
- Never fabricate missing station measurements or places.
- Preserve fuel reserve, detour and station-selection rules.
- Keep OSM attribution and respect public provider usage policies.

## 8. Interview explanation

**Problem:** The initial backend made 20 sequential OSRM requests to evaluate fuel stations and station-to-station distances.

**Solution:** I integrated the OSRM Table API to retrieve multiple distance and duration measurements in one matrix request.

**Result:** OSRM requests dropped from 20 to 2. A live measurement fell from 32.76 seconds to 13.98 seconds, approximately a 57.3% reduction. Later repeated measurements showed variable total times, with a three-run median of 8.74 seconds.

**Next investigation:** I added stage-level geometry instrumentation and found that projecting 6,188 OSM places was substantially more expensive than the spatial filtering predicate. The next planned optimisation is reusable Transformer construction and batched Shapely projection, with scalar-equivalence tests.

**Engineering lesson:** Measure before optimising. Reduce unnecessary network round trips, instrument local stages, isolate the actual bottleneck, preserve correctness, and validate improvements with repeated measurements.

## 13. Benchmark limitations and future protocol

The current measurements are sequential live observations, not a statistically controlled benchmark. Results can be affected by public API load, network conditions, operating-system scheduling, Python runtime state and warm-up effects.

For future before/after comparisons:

- Keep route, request body and dataset counts consistent.
- Record at least several repeated runs for each version.
- Report median and, with a sufficiently large sample, p95.
- Record external API call counts and failures/timeouts.
- Record discovered, projected and retained place counts.
- Compare correctness and output equivalence as well as speed.
- Avoid strict timing assertions in unit tests.


## 10. Implemented geometry optimisation: batched projection and vectorized filtering

The geometry optimisation was implemented in `backend/app/geo.py`, with correctness coverage added in `backend/tests/test_geo.py`.

### Implementation

- Place coordinates are converted into a Shapely point array.
- A single PyProj Transformer for EPSG:4326 → EPSG:32643 is used per call.
- Place coordinates are projected in one batch.
- Corridor membership is evaluated with vectorized Shapely `intersects()`.
- The resulting mask is applied in input order, preserving the original `OSMPlace` objects.
- No caching, STRtree, prepared geometry or Overpass query changes were introduced.

### Correctness verification

The previous scalar behaviour was retained as a test-local reference implementation. Comparison tests reported no differences for:

- Points inside and outside the corridor.
- Points exactly on the corridor boundary.
- Empty inputs.
- Mixed place categories.
- Input ordering and original object identity.
- Projected coordinates compared with scalar PyProj results.
- Route-progress results.

The full backend test suite passed: **444 passed**.

### Three sequential live runs after optimisation

Each run discovered 6,188 places and retained 1,279 places in the corridor.

| Stage | Before median | After median | Change |
|---|---:|---:|---:|
| Place projection | 2.800472 s | 0.0178 s | Approximately 99.36% lower |
| Spatial filtering | 0.079153 s | 0.1847 s | Approximately 133.5% higher |
| Total trip planning | 8.741639 s | 6.3645 s | Approximately 27.2% lower |

Place projection is approximately 157 times faster based on the reported medians. Spatial filtering became slower, but the combined trip-planning median still decreased by approximately 27.2%.

The post-optimisation corridor-creation median was approximately 0.292 seconds. The vectorized predicate still evaluates the corridor geometry against each point, and the final ordered result is assembled in Python. No prepared geometry or additional follow-up optimisation was added.

### Interpretation and limitations

These are descriptive medians across sequential live runs, not controlled performance guarantees. The before and after totals can be influenced by external API latency and runtime variability. The projection improvement is large and consistent with the implementation change, while the end-to-end improvement is more modest because Overpass discovery and other network-dependent stages remain significant. The slower spatial-filtering measurement is a trade-off that should remain visible in the benchmark rather than being omitted.

The correctness comparisons provide evidence that the geometry behaviour was preserved for the tested cases. They do not prove equivalence for every possible geometry or input. Continue to use the full test suite and representative live requests when making further changes.

## 11. Current performance assessment and next steps

The main identified local bottleneck—per-place coordinate projection—has been addressed through batched projection and Transformer reuse. Do not assume that further geometry optimisation is automatically worthwhile. The next step should be to inspect the current end-to-end breakdown and decide whether the remaining time is best spent on Overpass latency, route retrieval, or another measured stage.

Potential future investigations, only if justified by new measurements:

- Examine Overpass response and parsing costs separately, while respecting public service usage policies.
- Investigate whether prepared geometry materially improves the vectorized spatial predicate for the actual corridor and place count.
- Consider STRtree only if representative measurements show that its construction and query costs are worthwhile.
- Collect more repeated runs before making stronger performance claims or reporting p95.

Do not change fuel-planning rules, route semantics, provider usage behaviour or place membership merely to improve a timing number.

## 12. Updated interview explanation

**Problem:** The initial backend made 20 sequential OSRM requests to evaluate fuel stations and station-to-station distances.

**First optimisation:** I integrated the OSRM Table API to retrieve multiple distance and duration measurements in one matrix request. OSRM requests dropped from 20 to 2. A live measurement fell from 32.76 seconds to 13.98 seconds, approximately a 57.3% reduction.

**Second optimisation:** I instrumented geometry processing and identified repeated per-place coordinate projection as a major local cost. I reused a PyProj Transformer and batch-projected place coordinates with Shapely 2.2, then applied vectorized `intersects()` while preserving input order and original place objects.

**Result:** The reported median place-projection time fell from 2.80 seconds to 0.0178 seconds (approximately 99.36% lower). The reported median end-to-end time fell from 8.74 seconds to 6.36 seconds (approximately 27.2% lower). Spatial filtering became slower, so the benchmark records that trade-off as well. The full backend suite passed with 444 tests.

**Engineering lesson:** Measure before optimising, isolate expensive work, change one implementation area at a time, verify behavioural equivalence, and report both local-stage and end-to-end results—including trade-offs and measurement limitations.

## 13. Benchmark limitations and future protocol

The current measurements are sequential live observations, not a statistically controlled benchmark. Results can be affected by public API load, network conditions, operating-system scheduling, Python runtime state and warm-up effects.

For future before/after comparisons:

- Keep route, request body and dataset counts consistent.
- Record several repeated runs for each version.
- Report median and, with a sufficiently large sample, p95.
- Record external API call counts and failures/timeouts.
- Record discovered, projected and retained place counts.
- Compare correctness and output equivalence as well as speed.
- Avoid strict timing assertions in unit tests.
