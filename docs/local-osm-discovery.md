# Local OSM discovery

Set the database path before starting FastAPI. From the project root in PowerShell

```powershell
$env:TRAVELFREE_OSM_DATABASE = "C:\data\travelfree.sqlite"
$env:TRAVELFREE_OVERPASS_FALLBACK = "false"
Set-Location backend
..\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

Replace the example path with the verified database location. The file is opened
read-only for each query. Build and verify it with the scripts in `backend/scripts`.
Keep generated databases outside Git.

The local provider queries the route corridor's geographic bounding box using
the RTree, then checks candidates against the existing projected 5 km corridor.
Successful empty queries remain empty. The database's coverage and freshness
depend on the extract used. A zero result does not establish real-world absence.

Build schema version 2 with the same WGS84 GeoJSON boundary used for ingestion

```powershell
..\.venv\Scripts\python.exe -m scripts.build_osm_database `
  --places "C:\data\places.jsonl" `
  --output "C:\data\travelfree-v2.sqlite" `
  --source-extract "Western Zone snapshot" `
  --extract-boundary "C:\data\western-zone-boundary.geojson"
```

Run this from `backend`. The builder stores the boundary's west, south, east
and north bounds. Without `--extract-boundary`, coverage remains unknown.
Version 1 databases can still be inspected and queried directly, but the
discovery provider requires a rebuild with bounds before using them.

The provider checks the entire conservative 5 km corridor envelope against
those bounds before querying. This checks the rectangle only. An irregular
boundary, holes or incomplete OSM mapping can leave gaps inside that rectangle.
It does not establish complete station coverage.

Set `TRAVELFREE_OVERPASS_FALLBACK` to `true` to allow a live Overpass request
when the local database is unconfigured, missing or fails. It defaults to
`false`. If discovery is unavailable, trip planning retains its existing
partial-result warning. Overpass malformed responses retain their existing
error handling. Fallback can be slow and is subject to public service policies.
