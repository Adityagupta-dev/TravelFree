# TravelFree frontend

The React application submits trip requests to the FastAPI backend and presents the returned route, fuel recommendations, discovered places and deterministic itinerary. The interactive map uses Leaflet and OpenStreetMap tiles. Place markers can be filtered and clustered, and the Places Explorer and itinerary can be used to browse and select stops.

## Run locally on Windows

Start the backend first. From the repository root:

```powershell
$env:TRAVELFREE_OSM_DATABASE = "C:\data\travelfree-western-zone-v3.sqlite"
$env:TRAVELFREE_OVERPASS_FALLBACK = "false"
Set-Location backend
..\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Replace the example database path with a local, verified SQLite database. The database is not included in this repository. The backend reads these environment variables when handling requests; the application does not load a `.env` file automatically.

In another PowerShell window, from the repository root:

```powershell
Set-Location frontend
npm install
Copy-Item .env.example .env
npm run dev -- --host localhost --port 5173
```

Open the local URL printed by Vite. `VITE_API_BASE_URL` defaults to `http://127.0.0.1:8000`; the frontend `.env.example` contains that local backend URL. Vite embeds `VITE_` values in the browser bundle, so do not put secrets in frontend environment variables.

Local SQLite discovery is preferred. With `TRAVELFREE_OVERPASS_FALLBACK=false`, missing or unavailable local data is reported as unavailable. Set the backend variable to `true` only when you intentionally want the live Overpass fallback and accept its network and public-service limitations.

## Checks and production build

From `frontend`:

```powershell
npx tsc -b --pretty false
npm run lint
npm run build
```

`npm run build` also runs the TypeScript project build before Vite creates the production bundle. To serve the built bundle locally, run `npm run preview`.

## Main areas

- `src/services/` — backend request client.
- `src/types/` — API response types.
- `src/components/TripPlannerForm.tsx` — trip form, request state and result composition.
- `src/components/TripMap.tsx` — route, endpoint, fuel and place markers, filters and map selection.
- `src/components/PlacesExplorer.tsx` — browsable discovered places.

Map tiles and mapped OSM data are © OpenStreetMap contributors. Keep the visible attribution and follow the [OpenStreetMap copyright and licence terms](https://www.openstreetmap.org/copyright).
