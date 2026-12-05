# Base44 removal — inventory & Phase 1 record

Date: 2026-12-05. Phase 1 of decoupling the dashboard from Base44.
Target stack: Vercel (this dashboard, static) + Railway FastAPI backend
(`https://backend-production-b97c4a17.up.railway.app`) + Supabase Postgres.
The backend REST API is being built by a sibling agent; its contract lives in
`services/backend/API-CONTRACT.md` (did not exist when Phase 1 started, so the
dashboard codes against the shapes in `src/lib/api.js` and the task brief).

Rule after this change: `grep -rn "base44" src` returns nothing. The only
remaining mentions of Base44 in the repo are this file (the historical
inventory) and filename references to it in `AGENTS.md` / `README.md`.

## 1. Deleted: Base44 platform files

| Path | What it was |
| --- | --- |
| `base44/config.jsonc` | App config (`"name": "base44-app"`, build/serve commands). |
| `base44/connectors/googlesheets.jsonc` | Google Sheets connector (scopes: spreadsheets + email). See §6. |
| `base44/entities/*.jsonc` (12 files) | Entity schemas: Appointment, AuditLog, Clinic, Conversation, Job, LlmUsage, Message, Patient, Staff, User, WaitlistEntry, WebhookEvent. These are now Supabase tables (migration `001_init.sql` in the backend); the dashboard never reads schemas directly. |
| `wrangler.jsonc` | Cloudflare Worker config (`main: src/server.js`). No Worker anymore. |
| `src/server.js` | Cloudflare Worker entry (TanStack Start handler + Base44 error reporting). |
| `src/start.js` | TanStack Start instance; wired `authMiddleware`, `base44RequestMiddleware`, error-capture middlewares. |
| `src/lib/auth-middleware.js` | `createClientFromRequest` / `getAccessToken` from `@base44/sdk`; `context.getBase44()` (built from platform headers), `requireUser`, `requireUserRoute`. Replaced by the backend's own auth (Bearer token) — the dashboard sends the token, the backend verifies it. |
| `src/api/base44Client.js` | Browser SDK client (`createClient` from `@base44/sdk`, `getAppParams()`). Replaced by `src/lib/api.js` + `src/lib/auth.jsx`. |
| `src/lib/app-params.js` | Read `VITE_BASE44_APP_ID`, `VITE_BASE44_FUNCTIONS_VERSION`, `VITE_BASE44_APP_BASE_URL` and the `base44_access_token` / `token` localStorage keys; `clear_access_token` query-param handling. Deleted — no app id, no platform bootstrap params. Token storage is now `clinic_auth_token` (see `src/lib/api.js`). |
| `src/lib/error-capture.js` | TanStack Start function/request middleware reporting errors to Base44. Deleted; plain error handling is `src/components/DefaultCatchBoundary.jsx` + the router's `defaultErrorComponent`. |
| `src/lib/error-capture.server.js` | Base44-managed file: read `cloudflare:workers` env, `x-b44-feed-context` header, wrote `_b44_error` log records. Deleted (Base44-only). |

## 2. Deleted: server routes (moved to the backend)

| Path | What it was | Replacement |
| --- | --- | --- |
| `src/routes/api/whatsapp/webhook.js` | WhatsApp Cloud API webhook: signature verify (`WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN` via `secrets` from `base44:runtime`), inbound message → `runAgentTurn`. | Backend webhook endpoint (sibling agent). The dashboard's WhatsApp settings page now shows `${VITE_API_URL}/api/whatsapp/webhook` as the webhook URL. |
| `src/routes/api/jobs/run.js` | Scheduled-jobs runner (`JOBS_RUN_SECRET` via `base44:runtime`, `runDueJobsForClinic`). | Backend scheduled-job endpoint + external scheduler (Railway cron / cron job). |

## 3. Deleted: server-side data layer (re-implemented in the backend)

These files were 100% Base44 (`createServerFn`, `context.getBase44()`,
`base44.asServiceRole.entities.*`, `secrets` from `base44:runtime`, the
Base44 AI gateway). No client code may import them; the dashboard now calls
the backend REST API through `src/lib/api.js`.

| Path | Contents (for the backend re-implementation) |
| --- | --- |
| `src/lib/server/agent.js` | `simulateMessage`, `listAppointments`, `setAppointmentStatus`, `runDueJobs`, `listJobs`, `seedDemoConversation`. |
| `src/lib/server/clinic.js` | `getSessionContext`, `updateClinic`, `saveModules`, `createClinic`, `assignStaff`, `listStaff`. Includes `PUBLIC_CLINIC_FIELDS` — the allow-list of clinic fields ever sent to the browser (notably **never** `whatsapp_token`, P0-6). The backend must keep the same rule. |
| `src/lib/server/inbox.js` | `listConversations`, `getThread`, `sendStaffReply`, `setBotPaused`. |
| `src/lib/server/reports.js` | `getReports`, `getPlatformStats`, `listAuditLogs`. |
| `src/lib/server/jobs.server.js` | `runDueJobsForClinic`. |
| `src/lib/server/util.server.js` | `getStaffLink`, `staffRoleOf`, `requireClinic`, `logAudit`, `isAdmin`, `asArray`. |
| `src/lib/core/adapters.server.js` | Storage adapters incl. Google Sheets branch (`makeStorage`, `asArray`). |
| `src/lib/core/channel.server.js` | WhatsApp sender (`makeSender`); read `secrets` from `base44:runtime` (`base44:runtime:2`). |
| `src/lib/core/orchestrator.server.js` | Agent turn loop (`runAgentTurn`, `recordUsage` → `LlmUsage` entity). |
| `src/lib/core/registry.server.js` | Module registry / event emission (booking, waitlist, jobs). |
| `src/lib/core/sheets.server.js` | Google Sheets API client (`sheetsToken` via `base44.asServiceRole.connectors.getConnection("googlesheets")`, `sheets.server.js:24-26`). See §6. |
| `src/lib/ai.server.js` | `gatewayModel` — Base44 AI gateway adapter (`base44.asServiceRole.aiGateway.connection()`, `ai.server.js:8-10`). The backend supplies its own LLM key; the dashboard never calls an LLM. |

Kept from `src/lib/core/`: `time.js` — pure date helpers, no Base44. Kept:
`src/lib/catalog.js` (module/package/adapter catalog, pure data).

## 4. Auth — replaced

| Old | Lines (before removal) | New |
| --- | --- | --- |
| `src/lib/AuthContext.jsx` (used `base44.auth.hasToken/me/logout/redirectToLogin`) | `AuthContext.jsx:3,18,20,53,58` | `src/lib/auth.jsx`: same `useAuth()` shape (`user`, `isAuthenticated`, `isLoadingAuth`, `authError`, `refresh`, `logout`, `navigateToLogin`), backed by `GET /api/auth/me` + token in `localStorage`. |
| `src/lib/authMfa.js` (`/api/apps/<id>/auth/login`, `mfa/handoff`, `base44.auth.setToken`) | `authMfa.js:1,25,45` | Deleted — no MFA on the backend (see §5). |
| `src/lib/authMfaFlow.js` (`/api/apps/<id>/auth/mfa/*`, `loginWithProvider`, PKCE, `base44.auth.setToken`) | `authMfaFlow.js:1,52,92,113` | Deleted — no MFA, no social sign-in on the backend (see §5). |
| `src/components/auth/LoginPage.jsx` | used `loginWithMfa`, `MfaFlow`/`MfaScreen`, `GoogleButton` | Rewritten: `POST /api/auth/login {email, password}` → `{token, user}`; token stored, hard redirect to `returnTo` (default `/dashboard`). |
| `src/components/auth/RegisterPage.jsx` | `RegisterPage.jsx:4,61,81,93,108` (`base44.auth.register/verifyOtp/setToken/resendOtp`, `/api/apps/<id>/access-requests`, OTP step, `pending_approval` access-request flow) | Rewritten: `POST /api/auth/register {email, password}` → `{token, user}`; signed in immediately. OTP step and the Base44 access-request flow are gone. |
| `src/components/auth/ForgotPasswordPage.jsx` | `ForgotPasswordPage.jsx:3,22` (`base44.auth.resetPasswordRequest`) | Rewritten: `POST /api/auth/forgot-password {email}`. Same generic "if an account exists" UI. |
| `src/components/auth/ResetPasswordPage.jsx` | `ResetPasswordPage.jsx:4,28` (`base44.auth.resetPassword`) | Rewritten: `POST /api/auth/reset-password {token, newPassword}`. |
| `src/components/auth/MfaPage.jsx`, `MfaFlow.jsx`, `MfaManage.jsx`, `MfaMethodSetup.jsx`, `MfaParts.jsx` + route `src/routes/mfa.jsx` | — | Deleted — no MFA on the backend (see §5). |
| `src/components/auth/ConsentPage.jsx` | `ConsentPage.jsx:3,8,13,115,137` (`base44.mcp.getConsentInfo/respondToConsent`, `/oauth/consent`) | Deleted — MCP consent belongs to the Base44 platform; there is no MCP server on our stack. No route existed for it. |
| `src/components/auth/UserNotRegistered.jsx` + `NotRegisteredError` in `AuthGate.jsx` | `AuthGate.jsx` (whole gate) | Deleted — "Base44 user but not a user of this app" has no meaning on our stack; registration is via `/register`. `AuthGate.jsx` now only redirects anonymous visitors to `/login?returnTo=…`. |
| `src/components/auth/parts.jsx` `GoogleButton` | used `signInWithProvider` from `authMfaFlow` | Deleted (with `src/components/auth/GoogleIcon.jsx`, used only by it). No Google sign-in on the backend. |
| `src/lib/authReturnTo.js` | references to platform `from_url` / bootstrap params | Kept, trimmed: same-origin `returnTo` validation kept (security-sensitive); platform `from_url` fallback and bootstrap-param stripping (`access_token`, `clear_access_token`, `app_id`, `app_base_url`, `functions_version`) removed. |

## 5. Dropped features (with reason)

- **MFA (TOTP/SMS, `/mfa` route, factor management).** The backend auth
  contract in the task brief has no MFA endpoints (`POST /api/auth/login`,
  `/register`, `/forgot-password`, `/reset-password`, `GET /api/auth/me`
  only). Re-adding MFA needs backend endpoints first; the UI was deleted
  rather than left half-wired. Files listed in §4.
- **Google / social sign-in.** Same reason: no backend OAuth endpoints.
  The Google button was removed from Login/Register.
- **MCP OAuth consent (`/oauth/consent`).** Platform-only feature; no MCP
  server on our stack.
- **Email OTP verification + access-request approval on register.** Base44
  platform flow (`verifyOtp`, `/api/apps/<id>/access-requests`,
  `pending_approval`). Our backend registers directly; if email verification
  is wanted later it must be a backend feature.
- **Google Sheets as a data source (connector).** The connector file
  `base44/connectors/googlesheets.jsonc` is deleted. The feature *was* real:
  `src/lib/core/adapters.server.js:41-44` used a Sheet as the booking
  reference when `storage_adapter === "google_sheets"` and a `sheet_id` was
  set, via `src/lib/core/sheets.server.js` (token from
  `base44.asServiceRole.connectors.getConnection("googlesheets")`). The
  settings UI (`src/routes/_authed/settings/data.jsx:66-80`) still lets a
  clinic pick the `google_sheets` adapter and enter a Sheet ID, and
  `src/lib/catalog.js:191-192` still lists the adapter — but nothing on the
  backend implements it yet. Replacement: a backend endpoint that reads/writes
  the sheet with a service-account key stored as a Railway env var
  (never in the browser), or drop the adapter choice from the UI in Phase 2.
  Until then the adapter setting is stored but inert.

  **Phase 2 decision (2026-12-05): the adapter choice was dropped.** The
  contract confirms the backend has no Sheets endpoint and no Sheets
  runtime (API-CONTRACT.md §Gaps 5: `storage_adapter: google_sheets` and
  `sheet_id` are stored, never executed). `src/lib/catalog.js` no longer
  lists `google_sheets`; the data settings page offers only the embedded
  database, and a clinic whose stored adapter is still `google_sheets`
  (from the old platform) sees a notice asking it to switch to embedded —
  nothing reads or writes its sheet either way. Re-adding Sheets needs a
  backend endpoint first; the dashboard must not offer a choice the
  backend cannot honor.

## 6. Infra / build — replaced

| Old | Lines (before removal) | New |
| --- | --- | --- |
| `vite.config.js`: `base44()` plugin, `cloudflare()` plugin, `tanstackStart()` plugin, SSR `environments.ssr` block, `PREBUNDLE`/`BROWSER_PREBUNDLE` lists | `vite.config.js:2,11,31,37` | Plain Vite + `@vitejs/plugin-react`, `@` → `./src` alias (previously supplied by the Base44 plugin), plain `vite build` emitting static `dist/`. |
| `wrangler.jsonc` (`wrangler.jsonc:3`) + `@cloudflare/vite-plugin` + `wrangler` devDeps | — | Deleted. Vercel serves `dist/` statically. |
| `@tanstack/react-start` (`src/start.js:1`, `src/server.js:4`, all `createServerFn`/`useServerFn` imports) + `@tanstack/react-router-ssr-query` (`src/router.jsx:2,20`) | — | Deleted. Client-side routing only: `createRouter` + `RouterProvider` in `src/main.jsx`; `QueryClientProvider` in `src/main.jsx`. |
| `src/router.jsx` SSR query integration | `router.jsx:2,20` | Rewritten (see above). |
| `src/routeTree.gen.ts` (generated by the Start plugin; imported the deleted `src/routes/api/*` routes and declared `module '@tanstack/react-start'`) | — | Deleted. Replaced by hand-maintained `src/routeTree.js` (same route files, no api routes, no `/mfa`). `.gitignore` updated: the generated-file line removed. |
| `src/routes/__root.jsx`: `HeadContent`/`Scripts` from Start, `Base44Scripts` from `base44:document`, `head()` meta, `shellComponent` | `__root.jsx:7` | Rewritten as a plain root route rendering providers + `<Outlet />`. Meta/fonts moved to `index.html`. |
| `package.json` deps removed: `@base44/sdk`, `@base44/vite-plugin`, `@tanstack/react-start`, `@tanstack/react-router-ssr-query`, `@cloudflare/vite-plugin`, `wrangler`, `@tanstack/ai`, `@tanstack/ai-openai`, `@tanstack/ai-react` (Base44 AI gateway only, used solely by deleted `src/lib/ai.server.js`). Package renamed `base44-tanstack-app` → `clinic-ai-dashboard`. | `package.json:2,14,15` | — |
| No `index.html` existed (document came from `__root.jsx`) | — | Added `index.html` at the app root (Arabic, RTL, title/description/fonts from the old `head()`) + client entry `src/main.jsx` mounting the router. |
| `src/routes/api/*` in the route tree | — | Deleted (see §2). |
| `ssr: false` route options | `src/routes/_authed.jsx`, `login.jsx`, `register.jsx`, `forgot-password.jsx`, `reset-password.jsx`, `mfa.jsx` (deleted) | Removed — everything is client-side now. |

## 7. Secrets / WhatsApp token (audit P0-6)

- `base44/entities/Clinic.jsonc:147` documented the rule: the WhatsApp token
  lives in Base44 secrets as `WHATSAPP_ACCESS_TOKEN`, never on the Clinic
  record, never returned to the browser. The rule survives, the store changes:
  the token is a **Railway env var on the backend**, read server-side only.
- `src/routes/_authed/settings/whatsapp.jsx:35,91` generated a
  `` `base44 secrets set WHATSAPP_ACCESS_TOKEN <token>` `` command from a
  token pasted into the browser. **Removed entirely**: the page no longer has
  a token field, never displays or fetches any token value, and shows the
  backend webhook URL (`${VITE_API_URL}/api/whatsapp/webhook`) instead of the
  dashboard origin. Phone Number ID / display name are still saved via
  `updateClinic` (allowed fields, no token).
- `src/lib/server/clinic.js` `PUBLIC_CLINIC_FIELDS` (allow-list, no token)
  is deleted with the server layer; the backend must enforce the same
  allow-list on its clinic responses.
- No `.env` file is committed (none existed). Only public config is
  `VITE_API_URL` (backend origin, not a secret). Secret scan: `grep -rniE
  "token|secret|api[_-]?key|password" src` after the change shows only the
  auth form fields (`password` inputs) and the `clinic_auth_token`
  localStorage key name — no values.

## 8. Image helpers (Base44 storage references)

- `src/components/ui/image-helpers.js:3` — `"media.base44.com": "/images/public/"`
  host mapping + `VITE_BASE44_MEDIA_HOST` env removed; only
  `static.wixstatic.com` mapping remains.
- `src/components/ui/image.jsx:15` — doc comment mentioning
  `media.base44.com` fixed.
- `src/components/ui/responsive-image.jsx:19-20` — `data-base44-image` /
  `data-base44-image-src` attributes (Base44 builder edit hooks) removed.
- `src/components/ui/use-responsive-image.jsx:19-20` — `base44:image-replace`
  event listener (Base44 visual-edit bridge) removed; the hook is otherwise
  unchanged and the components still work for ordinary/Wix images.

## 9. Data layer — reconciled against the backend contract (Phase 2, 2026-12-05)

Every former server function is now a function in `src/lib/api.js` with the
same name and the same `({ data })` call shape, so page code changed only at
the import/`useServerFn` lines. **Phase 2 reconciled every endpoint against
`services/backend/API-CONTRACT.md`** (implemented in
`services/backend/app/routers/dashboard.py`, 37 paths under `/api`, 65
backend tests passing). The Phase 1 guesses in the table below are struck
through where they were wrong; the "Contract endpoint" column is what the
dashboard actually calls now.

Conventions that tripped Phase 1 up, fixed in Phase 2:

- **Auth answers `access_token`, not `token`.** `login`/`register` return
  `{access_token, token_type, user, tenant_id, clinic?}`. The Phase 1 code
  read `result.token` and never stored the session — fixed.
- **Clinic PATCH takes `{patch: {...}}`, not the patch bare.**
- **Reset password takes `new_password`, not `newPassword`.**
- **The backend speaks snake_case; the pages pass camelCase `data`.**
  `src/lib/api.js` maps every field (`clinicId` → `clinic_id`,
  `staffRole` → `staff_role`, `storageAdapter` → `storage_adapter`).
- **No clinic-scoped paths.** The backend resolves the clinic from the
  token (or an explicit `clinic_id` query/body param for admins) — the
  Phase 1 `/api/clinics/:id/...` sub-paths do not exist.
- **Envelopes:** lists arrive as `{conversations}`, `{messages}`,
  `{jobs}`, `{logs}`, `{events}`, `{appointments, requests}`,
  `{clinics}`, `{services}` — except `GET /api/staff`, which returns a
  **bare array**. Call sites were checked against each one.

| Stub (same name as old server fn) | Phase 1 guess | Contract endpoint (now used) |
| --- | --- | --- |
| `getSessionContext` | `GET /api/session` | `GET /api/session` ✓ (was already right) — `{user, isAdmin, canManage, clinics}` |
| `getReports` | `GET /api/clinics/:id/reports` | `GET /api/reports?clinic_id=` — `{totals, byStatus, bySource, bookingsByDay, jobs, modules}` |
| `getPlatformStats` | `GET /api/platform/stats` | `GET /api/reports/platform` (admin) — `{clinics, totals, auditLogs, webhookEvents}` |
| `listAuditLogs` | `GET /api/clinics/:id/audit-logs` | `GET /api/audit-logs?clinic_id=` — `{logs}` (unused by any page; kept as a correct stub) |
| `listAppointments` | `GET /api/clinics/:id/appointments?date=` | `GET /api/appointments?clinic_id=&date=` — `{date, appointments, requests}` |
| `setAppointmentStatus` | `PATCH /api/clinics/:id/appointments/:id {status}` | `PATCH /api/appointments/{id} {status}` (manager+) |
| `simulateMessage` | `POST /api/clinics/:id/simulate {phone, text, name}` | `POST /api/agent/simulate {phone, name, text, clinic_id}` — `{paused, conversationId, reply, handoff, handoff_reason, grounding, toolCalls: [{name, status}], tokens_in, tokens_out, messages}`; no LLM → 503 |
| `runDueJobs` | `POST /api/clinics/:id/jobs/run` | `POST /api/jobs/run-now?clinic_id=` — `{total, done, failed, skipped, retried}`. (The cron endpoint `POST /api/jobs/run` takes a shared secret, not a Bearer token — the dashboard never calls it.) |
| `listJobs` | `GET /api/clinics/:id/jobs` | `GET /api/jobs?clinic_id=` — `{jobs}` (unused by any page; kept as a correct stub) |
| `seedDemoConversation` | `POST /api/clinics/:id/demo-conversation` | **Not ported — stub deleted.** Demo seeding has no place in the production API. No page called it. |
| `listConversations` | `GET /api/clinics/:id/conversations` | `GET /api/conversations?clinic_id=` — `{conversations}` |
| `getThread` | `GET /api/clinics/:id/conversations/:id/messages` | `GET /api/conversations/{id}/messages` — `{messages}` (last 100, oldest first) |
| `sendStaffReply` | `POST /api/clinics/:id/conversations/:id/reply {body}` | `POST /api/conversations/{id}/messages {body}` — `{message}`. Outside the 24 h window a plain-text reply is refused with 403 (template required). |
| `setBotPaused` | `PATCH /api/clinics/:id/conversations/:id {bot_paused}` | `POST /api/conversations/{id}/bot-paused {paused}` — `{id, bot_paused, status}` |
| `updateClinic` | `PATCH /api/clinics/:id` (body = patch) | `PATCH /api/clinics/{id}` with body `{patch: {...}}` — `whatsapp_token` in the patch → 422 |
| `saveModules` | `PATCH /api/clinics/:id/modules {plan, modules, storageAdapter}` | `POST /api/clinics/{id}/modules {modules, storage_adapter?, plan?}` — `{ok: true, clinic}` or `{ok: false, refused: [{module, missing}]}` |
| `createClinic` | `POST /api/clinics` | `POST /api/clinics` (admin) `{name, specialty?, timezone?, currency?}` — size/plan/group_name are NOT settable here; the platform page applies them afterwards (PATCH for size/group_name, POST /modules for plan + package modules) |
| `assignStaff` | `POST /api/staff/assign {email, clinicId, staffRole}` | `POST /api/staff` (admin) `{email, clinic_id, staff_role}` — `{ok: true}`; unknown email → 404 |
| `listStaff` | `GET /api/staff` | `GET /api/staff?clinic_id=` — bare array of `<Staff>` (no envelope) |
| `createAppointment` | — (new in Phase 2) | `POST /api/appointments` (staff booking) — no dashboard form uses it yet; exported for the pages when one is added |

Auth endpoints (contract-confirmed):
`POST /api/auth/login {email,password}` → `{access_token, user, tenant_id}`,
`POST /api/auth/register {email,password,full_name?,clinic_name?}` → same shape,
`GET /api/auth/me` (Bearer) → `{user, tenant_id, role, is_admin, can_manage, clinic}`,
`POST /api/auth/logout` (Bearer) → `{ok: true}` (revokes all of the user's tokens),
`POST /api/auth/forgot-password {email}` → `{ok: true}` (always),
`POST /api/auth/reset-password {token, new_password}` → `{ok: true}`.

### Call-site shape fixes (Phase 2, beyond the endpoint paths)

- **Auth token**: `src/lib/api.js` stored `result.token`; the contract
  returns `access_token` — login/register never persisted the session
  before this fix. `src/lib/auth.jsx` logout now also calls
  `POST /api/auth/logout` (best-effort) to revoke server-side.
- **Timestamps**: `clinic.updated_date` → `updated_at` in
  `useClinicForm.js` and `modules.jsx` (the contract's `clinic_public`
  returns `created_at`/`updated_at`).
- **Platform page**: audit rows use `created_at` (was `created_date`);
  webhook events are `{provider, event_type, status, attempts, preview,
  created_at}` — the page showed `ev.wa_message_id` (does not exist) and
  now shows `event_type · provider` + `preview`. The create-clinic form's
  size/plan/group_name are applied with follow-up calls (see the table).
- **Reports page**: jobs have no `module` field — the table column now
  shows `patient_phone` (`type`/`kind` are both the job kind).
- **Simulator**: `toolCalls` are `{name, status}` (was rendered from
  `t.error`/`t.result`, which the contract never returns). The contract
  has no `intent`/`notes`/`modules` on the simulate response — the page
  falls back to "—" / the clinic's own modules.
- **Working hours**: the booking editor's day picker is JS-indexed
  (Sunday = 0) but the backend agent reads Python `weekday` (Monday = 0)
  — `booking.jsx` converts at the boundary, and the save maps rows to
  `{weekday, open, close}`. Without this, saved hours were silently
  ignored by the agent (no slots offered). The save also drops
  service/doctor rows with no name (the backend 422s the whole save
  otherwise).
- **WhatsApp settings**: webhook URL was
  `${VITE_API_URL}/api/whatsapp/webhook` — the real route is
  `${VITE_API_URL}/webhooks/whatsapp`.
- **Inbox**: the contract's `<Conversation>` has no `last_preview` — the
  list still renders "—" for the preview (see open gaps).

### Open gaps (Phase 2 — features with no endpoint, or backend gaps)

Dashboard features that genuinely have no endpoint — noted, not invented:

1. **No conversation preview.** `GET /api/conversations` returns no
   `last_preview`; the inbox list shows "—" under each conversation until
   the backend adds a preview field (or the list fetches the last message
   per thread — expensive; backend-side is the right fix).
2. **No staff booking form.** `POST /api/appointments` exists, but no
   dashboard page uses it — appointments can only be confirmed/cancelled
   from the requests list. A "new appointment" form is a UI addition, not
   an endpoint gap.
3. **No inbox extras.** Assign / close / mark-read / reactions / media
   upload / SSE stream exist only on the reused inbox router, which
   authenticates by dev headers (`X-Tenant-Id` etc.), not Bearer tokens —
   the dashboard cannot call them. The `/api` wrappers cover list /
   thread / reply / pause only (contract §Gaps 3).
4. **No MFA.** The dashboard's old MFA UI was deleted in Phase 1; the
   backend has password-only sessions (contract §Gaps 4).
5. **No Google/social sign-in, no email OTP on register.** Same reason —
   no backend endpoints.
6. **Password-reset email delivery.** `forgot-password` stores the token
   but no mailer is wired, so in production the token cannot reach the
   user (contract §Gaps 1). The reset page (`/reset-password?token=`)
   exists and works once a mailer + reset URL exist.
7. **No outbox / webhook worker.** Outbound messages (staff replies, job
   reminders) are durably queued as outbox events and inbound WhatsApp as
   `webhook.ingest`, but no worker drains either queue — nothing is
   actually delivered to, or answered from, WhatsApp until a worker
   exists (contract §Gaps 2). The dashboard's send/reply buttons succeed
   against the API; delivery is the backend's gap.
8. **Module capabilities are stored, not executed.** Enabling a module
   (or `storage_adapter: google_sheets`) persists the choice, but the
   backend has no per-module runtime beyond the job kinds, no Sheets
   adapter and no calendar adapter (contract §Gaps 5). The dashboard
   must not imply otherwise — the Sheets choice was removed from the UI
   in Phase 2 (§5).
9. **Reports spend is an estimate; budget not enforced.** `llm_usage`
   cost is tokens × 6e-7, and `llm_daily_budget_usd` is advisory — the
   simulator and webhook fan-out do not enforce it, nor the per-
   conversation bot message cap (contract §Gaps 6, 8).
10. **Recall is counted, not sent.** `recall_sweep` jobs mark done with a
    stale-patient count; no recall message is sent (contract §Gaps 7).
11. **Patient `visits` / `last_visit` are not maintained** by appointment
    completion, and `POST /api/appointments` does not upsert a `Patient`
    row (contract §Gaps 9).
12. **Admin has no way to create an admin.** `is_admin` is a DB flag only
    (contract §Gaps 10).
13. **No per-clinic WhatsApp token store.** The token is one global
    backend secret; clinics sharing it is the known P0-6 follow-up (see
    `P0-FIXES.md`).

`src/lib/api.js` notes: base URL from `import.meta.env.VITE_API_URL`,
default `https://backend-production-b97c4a17.up.railway.app`; token from
`localStorage` (`clinic_auth_token`); JSON error bodies surfaced as
`Error` with `.status`; no secrets in code.

## 10. Docs

- `AGENTS.md` was rewritten in Phase 2 (2026-12-05) for the new stack
  (Vite static SPA + Railway API + Supabase); the old Base44/TanStack
  Start text is gone.
- `README.md` (dashboard) and the root `README.md` dashboard section were
  rewritten in Phase 2: `npm ci`, `npm run dev` with `VITE_API_URL`,
  `npm run build`, Vercel project `clinic-ai-platform`, root
  `apps/dashboard`.
- `P0-FIXES.md` was rewritten in Phase 2 as a historical record mapping
  each 2026-12-05 audit fix to where it lives now (in the backend).
- `.gitignore`: updated — removed the `src/routeTree.gen.ts` generated-file
  lines, the Base44 publish comment, and the `base44/.app.jsonc` line.
