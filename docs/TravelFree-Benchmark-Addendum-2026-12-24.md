## 24 December 2026 — Local SQLite, response selection and route-progress benchmark notes

This section records measurements from the 24 December development work. These are sequential live or offline benchmark observations, not controlled production benchmarks. Do not combine results from separate runs into one timing profile.

### Local SQLite API run — 10 sequential requests

| Metric | Result |
|---|---:|
| HTTP successes | 10 / 10 |
| Median HTTP latency | 2,692.891 ms |
| Minimum HTTP latency | 2,520.656 ms |
| Maximum HTTP latency | 2,982.511 ms |
| Places returned | 100 per request |
| Snapshot comparison | Matched local DB snapshot |
| Provider provenance | Not conclusively proven |

The benchmark source label was `snapshot_matched_server_source_not_proven`. A matching snapshot is not definitive proof of provider selection.

### Instrumented local SQLite API run — separate 10-request run

| Stage | Median |
|---|---:|
| HTTP latency | 3,087.074 ms |
| Original route retrieval | 1,126.253 ms |
| SQLite bounding-box query | 63.183 ms |
| Corridor filtering | 108.750 ms |
| OSRM Table request | 701.671 ms |
| Fuel candidate preparation | 83.602 ms |
| Fuel planner execution | 0.282 ms |
| Response construction | 726.723 ms |

The client HTTP timing includes response-body download. Internal stage timings are diagnostic and do not sum to total HTTP latency.

### Batched route-progress offline benchmark

For 1,279 synthetic places and 8,042 route coordinates:

| Metric | Scalar | Batched |
|---|---:|---:|
| Median runtime | 898.969 ms | 292.696 ms |

- Reported speed-up: 3.07×.
- Maximum route-progress difference: 0 km.
- Selected IDs: identical.
- Batch implementation uses vectorized Shapely point projection and `line_locate_point`, with one PyProj Transformer per batch.

This is an offline synthetic benchmark, not live API latency.

### Subsequent live run after batched route-progress work

A separate 10-request run reported:
- Median HTTP latency: 2,692.891 ms.
- Response construction median: 268.197 ms.
- Response place selection median: 267.695 ms.
- Route-progress stage median: 243.194 ms.
- SQLite bounding-box query median: 62.800 ms.
- Corridor filtering median: 120.226 ms.
- OSRM Table median: 716.562 ms.
- 10/10 HTTP 200 responses, 100 places per response.
- Snapshot matched, provider provenance not conclusively proven.

Do not combine this stage profile with the earlier 3,087.074 ms run; they are separate runs.

### Interpretation and limitations

- SQLite bounding-box lookup was approximately 63 ms at the median in these runs.
- OSRM route and Table calls remained significant network-dependent stages.
- Fuel planner execution was negligible compared with network and response-construction stages.
- The route-progress batch benchmark preserved selected IDs and produced no observed progress differences in the tested fixture.
- Live samples were sequential and small; no p95, concurrency or production-capacity claims are supported.
- Snapshot equality does not prove provider provenance.
- The new OSM attraction categories and v3 database rebuild are functional/data-integrity work, not a speed benchmark. Their record counts belong in the development report, not in performance timing comparisons.
