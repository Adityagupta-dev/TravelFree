# Local OSM discovery

TravelFree queries a local OpenStreetMap extract using SQLite and its RTree
spatial index. The current builder writes **schema version 3**. Keep source
extracts, generated JSONL files and databases outside Git.

## Use an existing database

From the project root in PowerShell, replace the example path with the absolute
path to your verified database. Set it before starting FastAPI.

```powershell
$env:TRAVELFREE_OSM_DATABASE = "C:\data\travelfree-v3.sqlite"
$env:TRAVELFREE_OVERPASS_FALLBACK = "false"
Set-Location backend
..\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

The application opens the discovery database read-only for each query.
Use separate writable files for enrichment and explanation caches.

The local provider queries the route corridor's geographic bounding box using
the RTree, then checks candidates against the existing projected 5 km corridor.
Successful empty queries remain empty. The database's coverage and freshness
depend on the extract used. A zero result does not establish real-world absence.

## Schema compatibility

| Version | Local discovery support |
| --- | --- |
| 1 | Readable for inspection and direct queries. Rebuild with bounds to use it for route discovery. |
| 2 | Usable with valid bounds. Supports `fuel`, `restaurant`, `cafe` and `viewpoint`. |
| 3 | Usable with valid bounds. Adds `historical_attraction`, `natural_attraction` and `tourist_attraction`. |

The `places` table retains OSM object identity, stop ID, name, category,
coordinates and tags. The `places_rtree` index uses the row ID and coordinates.
The `build_metadata` row records the source, UTC build time, record count,
schema version and optional extract bounds.

Opening an older database does not upgrade it. To include newly supported
categories, repeat ingestion from the source extract and build a new file.
Reusing older JSONL cannot recover records excluded during ingestion.

## Build and verify a v3 database

Install the backend requirements first. Run the following commands from
`backend` using the repository's Python environment. Replace the example
paths and source description with your own. Both output files must be new.

### 1. Normalize the extract

Supply a local OSM PBF, a saved route LineString in WGS84 GeoJSON or a JSON
object with that `geometry`, and the matching extract boundary as a WGS84
GeoJSON Polygon or MultiPolygon. The boundary describes the extract, not
the route. Use the same boundary for ingestion and the database build.

```powershell
..\.venv\Scripts\python.exe -m scripts.ingest_osm_places `
  --pbf "C:\data\western-zone.osm.pbf" `
  --route-geometry "C:\data\route.geojson" `
  --extract-boundary "C:\data\western-zone-boundary.geojson" `
  --output "C:\data\places-v3.jsonl"
```

Review the coverage report and category counts. The route is used for coverage
checks and a nearby-place count. The JSONL contains all normalized places
from the extract, including those outside this route's corridor.

### 2. Build the database

```powershell
..\.venv\Scripts\python.exe -m scripts.build_osm_database `
  --places "C:\data\places-v3.jsonl" `
  --output "C:\data\travelfree-v3.sqlite" `
  --source-extract "Western Zone - replace with extract date" `
  --extract-boundary "C:\data\western-zone-boundary.geojson"
```

The builder stores the boundary's west, south, east and north bounds.
Omitting `--extract-boundary` is allowed by the builder but leaves coverage
unknown, so local route discovery cannot use the resulting database.

### 3. Verify the new file before switching

```powershell
..\.venv\Scripts\python.exe -m scripts.verify_osm_database `
  --database "C:\data\travelfree-v3.sqlite"
```

The verifier opens the file read-only, checks SQLite and RTree integrity,
and compares indexed queries with full scans. Check the top-level `passed`
flag and inspect these fields separately for a new build.

- `verification.metadata.schema_version` should be `3`.
- `verification.metadata.extract_bounds_west_south_east_north` should contain
  the four expected bounds. Verification can pass with missing bounds.
- `verification.by_category` shows the records actually present.

After verification, point `TRAVELFREE_OSM_DATABASE` at the new file and
restart FastAPI. Keep the previous database available until you verify
the routes you need.

## Coverage and fallback

The provider checks the entire conservative 5 km corridor envelope against
those bounds before querying. This checks the rectangle only. An irregular
boundary, holes or incomplete OSM mapping can leave gaps inside that rectangle.
It does not establish complete station coverage.

Set `TRAVELFREE_OVERPASS_FALLBACK` to `true` to allow a live Overpass request
when the local database is unconfigured, missing or fails. It defaults to
`false`. If discovery is unavailable, trip planning retains its existing
partial-result warning. Overpass malformed responses retain their existing
error handling. Fallback can be slow and is subject to public service policies.
