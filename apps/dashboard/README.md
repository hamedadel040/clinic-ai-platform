# Clinic AI Dashboard — استقبال

Clinic dashboard (React 19, plain JavaScript): appointments, inbox, agent
settings, simulator, reports and the platform page for a WhatsApp AI
receptionist. A static Vite SPA — all data comes from our own FastAPI
backend, never from the browser directly.

## Stack

- **Dashboard (this app)**: Vite + React, client-side routing
  (`@tanstack/react-router`), TanStack Query. Static build in `dist/`,
  served by Vercel.
- **Backend**: FastAPI on Railway —
  `https://backend-production-b97c4a17.up.railway.app`. Its API contract is
  `services/backend/API-CONTRACT.md` (the source of truth for every
  endpoint this app calls).
- **Database**: Supabase Postgres, owned by the backend.

## Run locally

```bash
npm ci
cp .env.example .env   # optional: VITE_API_URL defaults to the live Railway backend
npm run dev            # Vite dev server, http://localhost:5173
npm run build          # static output in dist/
npm run lint           # eslint . --quiet
```

`VITE_API_URL` is the backend origin (public config, not a secret). Point
it at `http://localhost:8000` to run against a local backend. No `.env`
file is committed.

## Deploy

Vercel project `clinic-ai-platform`, root directory `apps/dashboard`,
framework preset Vite. It runs `npm ci && npm run build` and serves `dist/`
statically. Set `VITE_API_URL` in the Vercel project env vars if the
dashboard should point at anything other than the default Railway URL.

## How the pieces fit

- **Pages** are files in `src/routes/` (gated pages under
  `src/routes/_authed/`). The route tree is hand-maintained in
  `src/routeTree.js` — update it when a route file is added, renamed or
  moved.
- **Data layer**: `src/lib/api.js` — one export per backend call, plus
  `apiFetch` (Bearer token from `localStorage`, JSON errors → `ApiError`
  with `.status`). Auth lives in `src/lib/auth.jsx` (`useAuth()`), the
  current clinic in `src/components/app/ClinicContext.jsx` (`useClinic()`).
- **Auth**: email + password only (`POST /api/auth/login|register`,
  `GET /api/auth/me`). No MFA, no Google sign-in — the backend has no
  endpoints for them. The WhatsApp token never appears in this app; it
  lives as a Railway env var on the backend.
- **Docs**: `AGENTS.md` (working notes for agents), `BASE44-REMOVAL.md`
  (decoupling inventory + reconciled endpoint map + open gaps),
  `P0-FIXES.md` (2026-12-05 audit fixes and where they live now).
