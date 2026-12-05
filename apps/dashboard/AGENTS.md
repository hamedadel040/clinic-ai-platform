# AGENTS.md — clinic-ai-dashboard

Plain Vite + React 19 static SPA (JavaScript, no TypeScript) that talks to
our own FastAPI backend. Decoupled from the old platform in Phase 1
(2026-12-05); data layer reconciled against the real backend contract in
Phase 2. **Single-clinic since 2026-12-05 (branch `dashboard-single-clinic`,
see `SINGLE-CLINIC.md`): one clinic per dashboard, no clinic switcher, no
modules/packages marketplace, no platform console.** Full removal inventory:
`BASE44-REMOVAL.md`. The backend API contract is the source of truth for
every endpoint: `../../services/backend/API-CONTRACT.md`.

## Stack

- **This app**: Vite + `@vitejs/plugin-react`, client-side routing only
  (`@tanstack/react-router`), TanStack Query for server state. `vite build`
  emits static `dist/` — no SSR, no Worker, no server code in this repo.
- **Backend**: FastAPI on Railway, `https://backend-production-b97c4a17.up.railway.app`
  (override with `VITE_API_URL`). All data goes through it; this app never
  touches Supabase or an LLM directly.
- **Database**: Supabase Postgres, owned by the backend.

## Run locally

```bash
npm ci
cp .env.example .env   # optional; VITE_API_URL defaults to the live Railway backend
npm run dev            # Vite dev server, http://localhost:5173
npm run build          # static output in dist/
npm run lint           # eslint . --quiet — run before finishing code changes
```

`VITE_API_URL` is public config (the backend origin), not a secret — it is
compiled into the bundle. Never put a secret under `VITE_*`. No `.env` file
is committed (`.gitignore` covers `.env*`).

## Deploy

Vercel project `clinic-ai-platform`, root directory `apps/dashboard`,
framework preset Vite. It runs `npm ci && npm run build` and serves `dist/`
statically. Set `VITE_API_URL` in the Vercel project if the dashboard should
point at anything other than the default Railway URL. Nothing in this app
needs a serverless function.

## Key files

- `index.html` — the document (Arabic, RTL, fonts). `src/main.jsx` mounts
  the router; `src/router.jsx` builds it from the hand-maintained
  `src/routeTree.js` (no generated route tree — update it by hand when a
  route file is added, renamed or moved).
- `src/routes/*.jsx` — one page per file. Gated pages live under
  `src/routes/_authed/`; the gate is `src/components/auth/AuthGate.jsx`
  (redirects anonymous visitors to `/login?returnTo=…`).
- `src/lib/api.js` — the whole data layer: `apiFetch` (Bearer token from
  `localStorage`, JSON error bodies → `ApiError` with `.status`) plus one
  export per endpoint the pages use, same `({ data })` call shape. Every
  endpoint is reconciled against the backend contract; the file header
  notes the contract shapes (snake_case on the wire, camelCase `data`
  fields from the pages). Do not invent endpoints here — if a dashboard
  feature has no backend endpoint, note it in `SINGLE-CLINIC.md` instead.
- `src/lib/auth.jsx` — `AuthProvider` / `useAuth()` (`user`,
  `isAuthenticated`, `isLoadingAuth`, `authError`, `refresh`, `logout`,
  `navigateToLogin`). Session resolves via `GET /api/auth/me` once per page
  load, cached in the QueryClient. Token storage key: `clinic_auth_token`.
  Logout also calls `POST /api/auth/logout` (best-effort) to revoke
  server-side.
- `src/components/app/ClinicContext.jsx` — `useClinic()` (`clinic`,
  `isAdmin`, `canManage`, `refetch`), backed by `GET /api/session`.
  Single clinic: `clinic` is always the session's first (only) clinic —
  there is no switcher and no `clinics` list.
- `src/routes/_authed/settings.jsx` — settings is a FULL-SCREEN overlay
  (`fixed inset-0`) with its OWN sidebar on the physical LEFT side of the
  screen (`dir="ltr"` shell, RTL content inside) and a back button to
  `/dashboard`. Sections: general, booking, agent, WhatsApp, team. Do not
  put settings back inside the AppShell card layout.
- `src/components/app/settings/fields.jsx` — shared settings primitives
  (`Field`, `SectionCard`, `SettingsHead`, `SaveButton`, `inputClass`).
  Keep the look consistent by editing these, not per-page classes.
- `src/lib/catalog.js` — display labels only (appointment statuses and
  sources). The old module/package/adapter catalog was deleted with the
  single-clinic rework; do not re-add it.
- `src/lib/core/time.js` — pure date helpers. `DAY_NAMES` is JS-indexed
  (Sunday = 0); the backend agent's working hours use Python `weekday`
  (Monday = 0) — `src/routes/_authed/settings/booking.jsx` converts at the
  boundary, keep that conversion if the hours editor moves.

## Auth & roles (backend-enforced)

- Sign-in: `POST /api/auth/login {email, password}` →
  `{access_token, token_type, user, tenant_id}`. Register:
  `POST /api/auth/register` → same shape, signed in immediately. There is
  no MFA, no Google/social sign-in, no email OTP — the backend has no
  endpoints for them, so don't re-add the UI.
- Password reset: `POST /api/auth/forgot-password {email}` always answers
  `{ok: true}`; `POST /api/auth/reset-password {token, new_password}`.
  **No mailer is wired on the backend yet** — in production the reset token
  cannot reach the user (contract §Gaps 1). The reset page reads `?token=`.
- Roles: `admin` · `owner` · `manager` · `reception`. Appointment
  status changes, clinic/agent settings and service/doctor edits require
  `canManage` (admin/owner/manager); staff assignment is admin-only. The
  backend enforces all of this — the UI's role checks are display-only.
- The WhatsApp token never appears in this app: no token field, no token
  value fetched or displayed. It lives as a Railway env var on the backend.
  `PATCH /api/clinics/{id}` with `whatsapp_token` in the patch is 422.
  The WhatsApp webhook URL shown in settings is
  `${VITE_API_URL}/webhooks/whatsapp`.

## Data shapes worth knowing

- `GET /api/session` → `{user, isAdmin, canManage, clinics}`.
- `GET /api/reports?clinic_id=` → `{totals, byStatus, bySource,
  bookingsByDay, jobs, modules}`; `totals` carries `spendToday` (an
  **estimate**, tokens × 6e-7) and `budget` — the budget is advisory, the
  backend does not enforce it.
- `GET /api/appointments?date=&clinic_id=` → `{date, appointments,
  requests}`; `requests` are `status=requested` rows with no confirmed slot.
- `GET /api/conversations?clinic_id=` → `{conversations}`; the contract has
  **no `last_preview`** — the inbox list shows "—" for the preview until the
  backend adds one.
- `GET /api/conversations/{id}/messages` → `{messages}` (last 100, oldest
  first). `POST …/messages {body}` is the staff reply: it pauses the bot on
  the thread, and outside the 24 h customer-service window a plain-text
  reply is refused with 403 (template required).
- `POST /api/agent/simulate {phone, name, text, clinic_id}` →
  `{paused, conversationId, reply, handoff, handoff_reason, grounding,
  toolCalls: [{name, status}], tokens_in, tokens_out, messages}`. No LLM
  configured → 503, never a fake reply.
- Agent traces (thinking viewer): `GET /api/agent/traces?clinic_id=&limit=&offset=&outcome=` →
  `{traces: [{id, patient_phone (masked), outcome, grounding, verifier, handover, tool_call_count, duration_s, created_at}…], total}` (no
  transcript in the list); `GET /api/agent/traces/{id}?clinic_id=` → `{trace}` with the full transcript, tool calls (with
  arguments), decisions, timings and reply. Staff-only, tenant-scoped — a foreign trace id is 404.
- `POST /api/jobs/run-now?clinic_id=` → `{total, done, failed, skipped,
  retried}` — the manual "run jobs" button. The cron endpoint
  `POST /api/jobs/run` takes a shared secret (`x-jobs-secret`), not a
  Bearer token, so the dashboard never calls it.
- `POST /api/clinics/{id}/modules` and `POST /api/clinics` (platform
  endpoints) are NOT called by this dashboard anymore — the modules page
  and platform console were removed with the single-clinic rework.
- `PATCH /api/clinics/{id}` takes `{patch: {...}}` — the patch must be
  wrapped. `services`/`doctors`/`faq` lists in the patch **replace** the
  clinic's rows; a service/doctor row without a name 422s the whole save
  (the booking settings page drops blank rows first).

## Conventions

- JavaScript/JSX only — no `.ts`/`.tsx` files and no type annotations.
- Data flows through the router + TanStack Query: `useQuery` for reads,
  `useMutation` + `queryClient.invalidateQueries` for writes. Read
  `window`/`document`/browser storage only in effects and handlers, never
  in render or a `useState` initializer.
- Pages are Arabic-first (RTL); the auth pages and simulator copy are
  bilingual where noted. Keep user-facing strings in the page/i18n files,
  not in `src/lib/api.js`.
- Secret scan before finishing: `grep -rniE "token|secret|api[_-]?key|password"
  src` should show only auth form fields and the `clinic_auth_token` key
  name — no values.
