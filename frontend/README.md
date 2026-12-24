# TravelFree frontend

React and TypeScript application shell built with Vite and Tailwind CSS. Leaflet and React-Leaflet are installed for future map features.

## Run locally

From the project root:

```powershell
cd frontend
npm install
Copy-Item .env.example .env
npm run dev
```

Open the URL printed by Vite. The `VITE_API_BASE_URL` value is reserved for future backend integration.

## Checks and production build

```powershell
npm run lint
npm run build
npm run preview
```

Application entry points live in `src/main.tsx` and `src/App.tsx`. Shared UI belongs in `src/components`, pages in `src/pages`, backend clients in `src/services`, and shared types in `src/types`.