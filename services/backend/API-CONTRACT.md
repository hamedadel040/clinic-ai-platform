# Dashboard API Contract — `services/backend` (`/api`)

The REST API the decoupled dashboard uses instead of Base44 entities.
Implemented in `app/routers/dashboard.py`, registered in `app/main.py`
under `/api`. Base URL (production): `https://backend-production-b97c4a17.up.railway.app`.

> Status: implemented locally 2026-12-05, **not yet deployed** (Railway
> auto-deploys on push; pushing is a later step). Before deploying,
> apply `migrations/002_dashboard_api.sql` to Supabase — the app also
> backfills the new columns idempotently at startup
> (`app/core/db.py: _ensure_dashboard_columns`), so a deploy without the
> migration still boots, but run the migration as the source of truth.

## Conventions

- **Auth**: `Authorization: Bearer <access_token>` on every endpoint
  except `POST /api/auth/register|login|forgot-password|reset-password`,
  `POST /api/jobs/run` (shared secret, see §Jobs) and the direct agent
  endpoints `POST /agent/clinic/chat|handback` (staff Bearer token OR
  the shared service token, see §Agent endpoints). Tokens are
  HMAC-signed (stdlib only, `app/core/security.py`), 12 h, and carry
  `sub` (user id), `tenant_id`, `role`, `auth_version`. The legacy
  inbox / pages / social routes (`/conversations…`, `/facebook/…`,
  `/social/…`, `/messenger/…`, `/whatsapp/flows…`,
  `/message-templates…`) take the same Bearer staff token
  (`app/modules/identity/deps.py`, audit §3c fix 2026-12-05); the
  `X-Tenant-Id` / `X-User-Id` / `X-Role` / `X-Permissions` headers
  they used to trust are now ignored.
- **Tenant**: the token's `tenant_id` is authoritative. `X-Tenant-Id`
  headers are ignored. Every row is filtered by `tenant_id` (and
  `clinic_id` where present). A non-admin asking for another clinic's
  id gets **403**; a missing row is **404** (never 403, so existence is
  not leaked across tenants). Admins (`users.is_admin`) may pass an
  explicit `clinic_id` (query/body) to act on another clinic.
- **Roles**: `admin` (platform) · `owner` · `manager` · `reception`.
  `canManage` = admin, owner or manager. Appointment **status changes**,
  clinic/agent settings, and service/doctor edits require `canManage`
  (dashboard audit rule P0-1). Staff assignment/role changes and
  invitations require **owner or admin** (an owner manages only their
  own clinic's team; a manager may not promote anyone).
- **Errors**: `{detail, code?, details?}`. `401` unauthenticated ·
  `403` forbidden (incl. wrong tenant, manager-only, template-required
  staff reply) · `404` not found · `409` conflict (duplicate email /
  phone, double-booked slot) · `422` validation · `503` not configured
  (no LLM, no `JOBS_RUN_SECRET`).
- **IDs**: UUID strings. **Dates**: ISO-8601; `date` params are
  `YYYY-MM-DD` in the **clinic's timezone**. Money is a JSON number
  (Numeric(14,2) on the server); `price` may be `null`.
- **WhatsApp token (P0-6)**: no endpoint accepts or returns one.
  `whatsapp_phone_number_id` / `whatsapp_display` are routing data and
  are returned; `PATCH /api/clinics/{id}` with `whatsapp_token` in the
  patch is **422**. The token lives in the channel `Integration`
  credentials / env secrets only. The number saved on the clinic IS
  the worker's send number (review-2 item 6 — one unified source, see
  §WhatsApp worker): `GET /api/clinics/{id}/whatsapp/status` reports
  the same connected / not-connected answer the worker uses, so the
  settings screen can never show "connected" while the worker skips.
- **Pagination**: `limit` (default per endpoint, max 100–500). Lists
  are newest-first unless noted.

## Dashboard operation → endpoint map

| Dashboard (Base44) | This API |
|---|---|
| `getSessionContext` | `GET /api/session` |
| `updateClinic` | `PATCH /api/clinics/{id}` (+ `GET /api/clinics/{id}`) |
| `saveModules` | `POST /api/clinics/{id}/modules` |
| `createClinic` | `POST /api/clinics` (admin) |
| `assignStaff` / `listStaff` | `POST /api/staff`, `GET /api/staff`, `PATCH /api/staff/{user_id}`, `DELETE /api/staff/{user_id}` (owner or admin) |
| (new) staff invitations | `POST` / `GET /api/invitations`, `POST /api/invitations/{id}/resend`, `DELETE /api/invitations/{id}`, `GET /api/invitations/lookup?token=`, `POST /api/invitations/accept` |
| `listAppointments` | `GET /api/appointments?date=` (day items + `requests`) |
| `setAppointmentStatus` | `PATCH /api/appointments/{id}` `{status}` / `POST /api/appointments/{id}/cancel` |
| (new) staff booking | `POST /api/appointments` |
| (new) calendar reschedule | `POST /api/appointments/{id}/reschedule` (slot-checked, idempotent) |
| settings → AI key page | `PUT` / `GET …/status` / `DELETE /api/settings/llm-key` (encrypted per-clinic key) |
| settings → WhatsApp page | `GET /api/clinics/{id}/whatsapp/status` (same connected/not-connected answer the worker uses) |
| `listConversations` / `getThread` | `GET /api/conversations`, `GET /api/conversations/{id}/messages` |
| `sendStaffReply` | `POST /api/conversations/{id}/messages` |
| `setBotPaused` | `POST /api/conversations/{id}/bot-paused` |
| `simulateMessage` | `POST /api/agent/simulate` |
| (new) Clinic Assistant chat | `POST /api/assistant/chat` (read-only, stateless; §Agent) |
| agent settings pages (incl. model choice) | `GET`/`PATCH /api/agent/config` (model: verified ids only, null = platform default) |
| `getReports` | `GET /api/reports` |
| `getPlatformStats` | `GET /api/reports/platform` (admin) |
| `listAuditLogs` | `GET /api/audit-logs` |
| `listJobs` / `runDueJobs` | `GET /api/jobs`, `POST /api/jobs/run-now` |
| cron `POST /api/jobs/run` (Base44) | `POST /api/jobs/run` (secret, §Jobs) |
| `seedDemoConversation` | **not ported** — demo seeding has no place in the production API |
| `Patient` reads (registry `recall_sweep`) | `GET /api/patients`, `GET /api/patients/{id}`, `POST /api/patients` |
| `WaitlistEntry` (registry `waitlist`) | `GET`/`POST /api/waitlist`, `PATCH /api/waitlist/{id}` |
| `LlmUsage` (orchestrator budget) | `GET /api/llm-usage`, recorded by `/api/agent/simulate` + `/api/assistant/chat` (`purpose="assistant"`) + WhatsApp fan-out |
| `WebhookEvent` (platform page) | `GET /api/webhook-events` |
| services/doctors (embedded on Clinic) | `GET`/`POST /api/clinics/{id}/services|doctors`, `PATCH`/`DELETE /api/services/{id}`, `/api/doctors/{id}` |
| desktop delta sync | `GET /api/sync/delta?since=` (+ `?since=` on the lists above) — see §Desktop sync |

## Auth

### `POST /api/auth/register` — 201
Request: `{email, password (≥8), full_name?, clinic_name?}`.
Creates user + tenant + clinic (one clinic per tenant, v1) with the
caller as `owner`, and signs in. Duplicate email → **409**. The new
clinic (always `dental` in v1) is seeded with the default services
catalog — تنظيف وتلميع 250, حشو تجميلي 350, استشارة زراعة 150 (SAR,
30 min each) plus the default doctor — the same catalog `POST
/api/clinics` seeds for a dental clinic (see §Clinics); the owner can
edit/delete the seeded rows in settings. Seeding happens once, at
creation: it never runs on login and never overwrites an existing
catalog. Response shape is unchanged; `clinic.services` is now
populated instead of empty.
Response: `{access_token, token_type: "bearer", user: {id, email,
full_name, role: "owner", is_admin: false}, tenant_id, clinic: <Clinic>}`.

### `POST /api/auth/login` — 200
Request: `{email, password}`. Unknown email and wrong password both
answer **401** `invalid email or password` (no enumeration). An account
with no clinic membership (and not admin) → **403**.
Response: `{access_token, token_type, user, tenant_id}`.

### `POST /api/auth/logout` — 200 · Bearer
Bumps `users.auth_version`, invalidating **all** of the user's tokens.
Response: `{ok: true}`.

### `GET /api/auth/me` — 200 · Bearer
Response: `{user, tenant_id, role, is_admin, can_manage, clinic: <Clinic|null>}`.

### `POST /api/auth/forgot-password` — 200 (always `{ok: true}`)
Request: `{email}`. Stores only the SHA-256 of a random reset token,
expiry 1 h, and — when the mailer is configured (`SMTP_HOST`,
`SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_USE_TLS`,
`SMTP_FROM`, `DASHBOARD_URL` — see `.env.example`) — emails the user a link to the
dashboard's `/reset-password?token=<token>` page. The response is
identical for unknown emails, inactive accounts and mail failures, so
nothing leaks whether an account exists. In `DEV_MODE` only, the
response also carries `reset_token` (for local dev / tests).

### `POST /api/auth/reset-password` — 200
Request: `{token, new_password (≥8)}`. Invalid/expired token → **400**.
Sets the password, clears the token, bumps `auth_version` (all sessions
revoked). Response: `{ok: true}`.

**Passwords**: PBKDF2-HMAC-SHA256, 200 000 iterations, random 16-byte
salt, stored as `pbkdf2_sha256$200000$<salt_b64>$<hash_b64>` in
`users.password_hash` (`app/core/security.py`, stdlib only — no new
dependency). Passwords are never logged or returned.

## Session

### `GET /api/session` — Bearer
`{user: {id, email, full_name, role, clinic_id, staff_role},
isAdmin, canManage, clinics: [<Clinic>…]}` — admin sees up to 50
clinics, anyone else sees only their own.

## Clinics

`<Clinic>` shape (public — never a token):
`{id, name, specialty: dental|derma, timezone, currency,
country: sa|ae|qa|kw|us|gb|de|fr, dialect: saudi|emirati|gulf,
response_language, greeting, agent_persona (= persona_prompt),
show_prices, handoff_enabled, deposit_policy, working_hours: [{weekday
0–6 Mon=0, open, close}], branches, insurance, payment_methods,
policies, status: active|paused|draft, whatsapp_phone_number_id,
whatsapp_display, booking_link_url, review_link, retention_days,
group_name, size: solo|center|group, plan: starter|standard|premium,
slug, modules: [registry ids], module_settings, limits:
{max_bot_msgs_per_conversation_per_day, llm_daily_budget_usd},
sheet_id, storage_adapter: embedded|google_sheets,
services: [<Service>], doctors: [<Doctor>], faq: [{q, a}],
created_at, updated_at}`.
`<Service>`: `{id, name, description, price, duration_minutes,
prep_instructions, aftercare, doctor_ids, is_active}`.
`<Doctor>`: `{id, name, title, specialty, working_hours, days_off,
is_active}`.

### `GET /api/clinics` — Bearer
Admin: all clinics (50). Others: `[own clinic]`. Response `{clinics: […]}`.

### `POST /api/clinics` — 201 · Bearer, admin
Request: `{name, specialty?, timezone?, currency?}`. Creates a fresh
tenant + clinic seeded with the dashboard's seed services/doctor for
the specialty. Response: `<Clinic>`.

### `GET /api/clinics/{clinic_id}` — Bearer
Tenant-checked (403 for another tenant's id).

### `GET /api/clinics/{clinic_id}/whatsapp/status` — Bearer
The WhatsApp connection status for the settings screen — the SAME
unified answer the delivery worker uses
(`worker.whatsapp_connection_status`, review-2 item 6), so the screen
and the worker can never disagree. Response: `{clinic_id, connected,
reason, phone_number_id, saved_phone_number_id,
credential_phone_number_id, token_source: integration|env|null,
number_source: clinic|integration|env|null, display_name}`.
`reason` is `connected` / `no_number` / `no_token` /
`number_mismatch`. `connected` is true only when a send number AND an
access token are both present and agree. `phone_number_id` is the
number the worker will send from: the number saved on the clinic when
one is saved, else the number the connected credentials carry.
`number_mismatch` means the saved number differs from the connected
credentials' number — the worker then sends nothing until they agree.
No token value is ever returned, only which source holds it.

### `PATCH /api/clinics/{clinic_id}` — Bearer, manager+
Request: `{patch: {<allow-listed scalars…>, services?: […],
doctors?: […], faq?: [{q, a}]}}`. `services`/`doctors`/`faq` lists
**replace** the clinic's rows. `whatsapp_token` in the patch → **422**.
`specialty` must be `dental|derma`; `status` must be
`active|paused|draft`. A service row needs a name; its
`duration_minutes` is stored (the agent computes the appointment end
from it) and defaults to 30. A doctor row needs a name; its
`working_hours` (`[{weekday 0–6 Mon=0, open, close}]`) and `days_off`
(`["YYYY-MM-DD"]`) are stored with the doctor — the replace used to
drop them. Malformed hours (weekday outside 0–6, `open`/`close` not
`HH:MM`) or days off (not `YYYY-MM-DD`) are **422**. Clinic-level
`working_hours` in the patch goes through the same validation. Writes
an audit row (`clinic.updated`). Response: `<Clinic>`.

### `POST /api/clinics/{clinic_id}/modules` — Bearer, admin
Request: `{modules: [known ids…], storage_adapter?, plan?}`. Known
modules: `booking_link, live_booking, self_service, reminders,
waitlist, recall, multi_doctor, treatment_plans, reviews, reports,
full_dashboard, instagram_channel`. Unknown id or adapter →
`{ok: false, refused: [{module, missing}]}` (200, dashboard parity).
Success: `{ok: true, clinic: <Clinic>}` (status forced `active`).

### Services & doctors — Bearer, manager+ for writes
- `GET /api/clinics/{id}/services` → `{services: […]}` ·
  `POST /api/clinics/{id}/services` (201) `{name, description?, price?,
  duration_minutes=30, prep_instructions?, aftercare?, doctor_ids?,
  is_active?, idempotency_key?}` ·
  `PATCH /api/services/{id}` (any of those fields) ·
  `DELETE /api/services/{id}` → `{ok: true}`
- Same four routes for doctors under `/api/clinics/{id}/doctors` and
  `/api/doctors/{id}` with `{name, title?, specialty?,
  working_hours?, days_off?, is_active?, idempotency_key?}`.
A retried create carrying the same `idempotency_key` returns the
already-created row (**200**). Deletes write a `sync_deletions`
tombstone (see §Desktop sync). `GET` lists accept `since=` (desktop
delta watermark).

## Appointments

`<Appointment>`: `{id, clinic_id, patient_phone, patient_name,
doctor_id, doctor_name, service_id, service_name, price, starts_at,
ends_at, status: requested|confirmed|cancelled|completed|no_show,
source, notes, conversation_id, preferred_time, created_at,
updated_at}`. `starts_at: null` + `status: requested` = booking request
with no confirmed slot.

### `GET /api/appointments?date=&status=&from_date=&to_date=&limit=100&clinic_id=` — Bearer
With `date`: `{date, appointments: [that clinic day, by starts_at],
requests: [status=requested, newest first, 20]}`. Without `date`: the
filtered list (`{appointments: […]}`). `since=` (ISO-8601) narrows
to rows with `updated_at` at or after it (desktop delta watermark).

### `POST /api/appointments` — 201 · Bearer (any staff)
Request: `{patient_phone, patient_name?, doctor_id?, doctor_name?,
service_id?, service_name?, price?, starts_at?, ends_at?, status?,
source?=staff, notes?, conversation_id?, preferred_time?,
idempotency_key?}`.
`service_id`/`doctor_id` must belong to the clinic (**422**).
No `starts_at` forces `status=requested`. When `ends_at` is omitted
it is derived from the service's `duration_minutes` (30 by default) —
the dashboard's manual booking form on the calendar page uses this
endpoint (same endpoint as the agent's booking path; no second booking
endpoint exists). Validation is the ONE shared rulebook with the agent
path
(`app.modules.ai.agents.clinic.booking_validation`, audit §3e): a past
slot is **422**; a slot outside the doctor's working hours — or, for a
doctor-less booking, the clinic's hours — or overlapping any confirmed
or requested appointment for the same doctor (any overlapping
interval, not just an identical start) is **409** (`slot already
booked`); a clinic/doctor with no working hours configured for that
weekday rejects the slot (**409**). The check+insert is serialized per
doctor+day with a PostgreSQL advisory lock, and the partial unique
index on (clinic, doctor, starts_at) is the backstop for a race that
slips through (also **409**, not 500). A confirmed appointment
enqueues its confirmation job (now) + 24 h / 2 h reminder jobs (future
ones only). Response: `<Appointment>`.
**Idempotency**: a retried call carrying the same `idempotency_key`
(one key per booking, client-generated) returns the already-created
row (**200**, no second booking); the key is stored on the appointment
(`idempotency_key`, partial unique index on (clinic,
idempotency_key)).

### `GET /api/appointments/{id}` — Bearer (tenant-checked, 404 across tenants)

### `PATCH /api/appointments/{id}` — Bearer, manager+
Request: any of `{status, notes, patient_name, service_name,
doctor_name, price, preferred_time, idempotency_key?}`. Status rules (P0-1): `no_show`
goes through `mark_no_show` (enqueues the ~2 h follow-up);
`cancelled` offers the freed slot to the first waiting waitlist entry
(creates a `waitlist_offer` job) and cancels the appointment's
pending reminder jobs; every change writes an audit row
(`appointment.<status>`).
Slot fields are FORBIDDEN here (review-2 P1-4, stricter than the
validate-on-PATCH rule the finish-sale-ready merge added): any
`starts_at` / `ends_at` / `doctor_id` / `service_id` key in the body —
even a value equal to the current one, even a move that would pass
validation — is **422** with a detail pointing at the reschedule
endpoint, and nothing in the body is applied. Slot moves (time,
doctor and service — including a doctor/service-only change, which
re-supplies the current `starts_at`) go through `POST
/api/appointments/{id}/reschedule` only, so there is exactly one
slot-moving path with the shared rulebook.

**Idempotency** (desktop outbox replay): a retried PATCH carrying the
same `idempotency_key` as the last PATCH applied to this row returns
the current row without re-applying anything. Even without a key a
replay is safe — the cancel side effects fire only on an actual
transition INTO `cancelled`, so a double-cancel offers the freed
slot exactly once; `no_show` was already guarded inside
`mark_no_show`. Cancelling also tombstones the deleted pending
reminder jobs for the delta feed (see §Desktop sync).

### `POST /api/appointments/{id}/cancel` — Bearer, manager+
Shorthand for `PATCH … {status: "cancelled"}`.

### `POST /api/appointments/{id}/reschedule` — Bearer, manager+
Request: `{starts_at (ISO datetime, required), ends_at?,
doctor_id?, service_id?, idempotency_key?, notes?}`. A naive
`starts_at` is read as clinic-local; an aware one is converted.
Validates the new slot with the ONE shared rulebook
(`app.modules.ai.agents.clinic.booking_validation`, audit §3e) — the
same rules as the agent's `_reschedule_appointment` and the manual
booking path: a past slot is **422**; a time outside the doctor's (or,
for a doctor-less move, the clinic's) working hours or overlapping
another confirmed or requested appointment for the same doctor is
**409** (`slot already booked`); a cancelled / completed / no_show
appointment cannot be rescheduled (**409**). Unknown `doctor_id` /
`service_id` for the clinic is **422**. On success the appointment
moves to the new time (`status` becomes `confirmed`), its old pending
reminder / confirmation jobs are cancelled and fresh ones are armed
for the new time, and an audit row (`appointment.rescheduled`) is
written.
**Idempotency**: a retried call carrying the same `idempotency_key`
returns the already-moved row (200, no second move); the key is stored
on the appointment (`reschedule_idempotency_key`, migration 005). A
retry without a key that finds the appointment already at exactly the
requested time is a no-op 200. Response: `<Appointment>`.

Storage note: `POST /api/appointments` now normalizes `starts_at` /
`ends_at` to UTC before storing (the agent's booking path already did)
— storing the raw wall time made every later instant comparison wrong
by the clinic's offset on SQLite, where the offset is dropped on
write. Datetimes are also serialized as UTC-aware (`+00:00`) everywhere
in this API, so a row reads the same freshly written or re-read.

## Patients

`<Patient>`: `{id, clinic_id, phone, name, visits, last_visit, notes,
created_at}`.

- `GET /api/patients?q=&limit=50&clinic_id=` — Bearer, `{patients: […]}` (`q` matches phone or name). `since=` narrows to rows with `updated_at` at or after it (desktop delta watermark).
- `GET /api/patients/{id}` — Bearer (404 across tenants).
- `POST /api/patients` — 201 · Bearer, `{phone, name?, notes?, idempotency_key?}`. Duplicate phone in the tenant → **409**. A retried call carrying the same `idempotency_key` returns the already-created row (**200**).
- `PATCH /api/patients/{id}` — Bearer, `{phone?, name?, notes?}` (only the fields sent are changed; an explicit `null` clears `name`/`notes`). Phone change colliding with another patient in the tenant → **409** with `X-Existing-Id`. 404 across tenants or for an unknown id. Response is the `<Patient>` row plus `updated_at`, so the desktop outbox replay can adopt it and clear the pending flag.

## Staff

Staff membership is `tenant_users` (no separate Staff table).
`<Staff>`: `{id (membership id), user_id, email, name, clinic_id,
staff_role: manager|reception, active, created_at}`.

- `GET /api/staff?clinic_id=` — Bearer. Admin: all memberships (or one
  clinic's); anyone else: their own clinic's team. `since=` narrows to
  memberships with `updated_at` at or after it (role changes move it;
  removals surface as tombstones in the delta feed).
- `POST /api/staff` — Bearer, **clinic owner or platform admin**.
  `{email, clinic_id, staff_role}`. The user must already be registered
  → unknown email is **404** (`no registered account with this email —
  invite them first`). Existing membership is updated, not duplicated.
  Response `{ok: true}`. An owner may only link to their own clinic
  and only to `manager` / `reception` — `owner` is **422**, another
  clinic's id is **403**. `is_admin` is a DB flag no endpoint here
  touches, so no one can escalate to platform admin through this API.
- `PATCH /api/staff/{user_id}?clinic_id=` — Bearer, **clinic owner or
  platform admin**. `{staff_role}`. Response `{ok: true, user_id,
  staff_role}`. An owner may only change their own clinic's staff:
  changing another owner's role or their own membership is **403**
  (only a platform admin may do that); another clinic's member is
  **404**.
- `DELETE /api/staff/{user_id}?clinic_id=` — Bearer, **clinic owner or
  platform admin**. Removes the membership (the user account stays).
  `{ok: true}`. Same owner guards as the role change (own membership
  and other owners are **403** for an owner caller). Writes a
  `sync_deletions` tombstone (see §Desktop sync); a replayed delete
  answers **404**.

## Staff invitations

`<Invitation>`: `{id, email, staff_role: manager|reception, clinic_id,
clinic_name, status: pending|accepted|expired, expires_at,
accepted_at, created_at}`. One pending invitation per (tenant, email);
re-inviting refreshes the token instead of duplicating. Only the
token's SHA-256 hash is stored (`staff_invitations`, migration 008);
a pending invitation expires after 7 days.

- `GET /api/invitations?clinic_id=` — Bearer, **clinic owner or
  platform admin**. Newest first. `{invitations: […]}`. `since=`
  narrows to invitations with `updated_at` at or after it.
- `POST /api/invitations` — 201 · Bearer, **clinic owner or platform
  admin**. `{email, staff_role, clinic_id?}`. Creates (or refreshes)
  the invitation and emails the invitee a link to
  `{DASHBOARD_URL}/register?invite=<token>` — when the mailer is
  configured (`SMTP_HOST` + `DASHBOARD_URL`, see `app/core/mailer.py`).
  Response: the invitation + `{email_sent, mailer_configured}`. When
  the mailer is NOT configured no email goes out and the response
  carries `invite_url` instead, so the owner can share the link by
  hand. Already a member → **409**; `owner` role → **422**.
- `POST /api/invitations/{id}/resend` — Bearer, **clinic owner or
  platform admin**. Refreshes the token + expiry and re-sends the
  email (the old link stops working). Same response shape as create.
  An accepted invitation is **409**.
- `DELETE /api/invitations/{id}` — Bearer, **clinic owner or platform
  admin**. Revokes the invitation (the link stops working; the
  invitee's account, if any, is untouched). `{ok: true}`. Writes a
  `sync_deletions` tombstone (see §Desktop sync).
- `GET /api/invitations/lookup?token=` — public (no auth; the token
  is the secret). `{email, clinic_name, staff_role, expires_at}` —
  what the register page shows before the invitee sets a password.
  Unknown token → **404**; expired or already accepted → **400**.
- `POST /api/invitations/accept` — public (no auth). `{token,
  password (≥8), full_name?}`. The invitation's email is fixed. If
  that email already has an account, the password must match it
  (wrong password → **401**; the account is linked, not recreated);
  otherwise the account is created. Either way the caller leaves
  signed in (`{access_token, token_type, user, tenant_id}`) as a
  member of the clinic with the invited role — never owner, never
  platform admin. Invalid / expired / already-accepted token → **400**;
  already a member → **409**.

## Conversations & messages

These are the dashboard's inbox surface with real session auth. The
inbox tables have no `patient_phone`/`bot_paused` columns, so the API
derives them: `patient_phone`/`patient_name` from the joined
`customers` row; `bot_paused` = `status == "waiting_human"`;
`state` = `handoff` when paused, `closed` when closed, else `active`.

`<Conversation>`: `{id, clinic_id, patient_phone, patient_name,
channel, status: open|waiting_customer|waiting_human|waiting_ai|
paused|closed, state, bot_paused, unread_count, last_message_at,
last_preview, assignee_user_id, created_at, updated_at}`.
`last_preview` is the latest message body (truncated to 120
characters), `null` when the conversation has no messages — the inbox
list shows it as the conversation preview.
`<Message>`: `{id, conversation_id, direction: in|out, sender:
patient|staff|bot|system, sender_type, body, channel, status,
content_type, media_url, wa_message_id, created_at, updated_at,
deleted}`.

- `GET /api/conversations?channel=&status=&limit=60&clinic_id=` — Bearer, `{conversations: […]}` newest first. `since=` narrows to conversations with `updated_at` at or after it (a new message moves it).
- `GET /api/conversations/{id}` — Bearer.
- `GET /api/conversations/{id}/messages?limit=100&since=` — Bearer. Last 100, oldest first (dashboard P0-5). `since=` narrows to messages created after it (creation-time watermark; status changes come through the delta feed).
- `POST /api/conversations/{id}/messages` — 201 · Bearer. `{body, idempotency_key?}`.
  Staff reply: pauses the bot (`waiting_human`) and assigns the thread
  to the replier. The message goes through the policy-checked
  `add_message` path, so outside the 24 h customer-service window a
  plain-text reply is refused (**403**, template required) instead of
  silently never arriving. A retried call carrying the same
  `idempotency_key` returns the already-created message (**200**) —
  the lookup runs before the window check, so a replay is not refused
  for a window that has since closed. Response `{message: <Message>}`.
- `POST /api/conversations/{id}/bot-paused` — Bearer. `{paused: bool}`.
  Pause → `waiting_human` + handover row (`manual_pause`); resume →
  `open`. Response `{id, bot_paused, status}`.

## Agent

### `GET /api/agent/config?clinic_id=` — Bearer
`{clinic_id, agent_persona, persona_prompt, greeting, dialect,
country, country_options: [{code, dialect, timezone, currency,
response_language}…], response_language, show_prices, handoff_enabled, model,
model_source: "clinic" | "platform",
model_options: [{id, label, provider}…], limits:
{max_bot_msgs_per_conversation_per_day, llm_daily_budget_usd},
spend_today_usd, faq: [{q, a}]}`. `model` is the clinic's effective
model (§Models — Claude): its own choice when set, else the platform
``LLM_MODEL``. `model_options` is the curated list the dashboard
picker may offer (every id verified on the gateway).

### `PATCH /api/agent/config?clinic_id=` — Bearer, manager+
`{agent_persona?|persona_prompt?, greeting?,
response_language?, show_prices?, handoff_enabled?, model?, limits?,
faq?: [{q, a}]}` (`faq` replaces the FAQ knowledge items).
`model` must be one of the verified `model_options` ids; null/empty
clears back to the platform default; an unknown id is **422**.
Response: the updated config (same shape as `GET`).

### Country → dialect (the dialect follows the country)
(General settings, `PATCH /api/clinics/{id}` with `{"patch":
{"country": "<code>"}}`) and the agent's dialect follows automatically
(`app/modules/ai/agents/clinic/countries.py`):

| country | dialect | reply language | timezone | currency |
|---|---|---|---|---|
| `sa` Saudi Arabia | `saudi` | `ar` | Asia/Riyadh | SAR |
| `ae` UAE | `emirati` | `ar` | Asia/Dubai | AED |
| `qa` Qatar | `gulf` | `ar` | Asia/Qatar | QAR |
| `kw` Kuwait | `gulf` | `ar` | Asia/Kuwait | KWD |
| `us` United States | `gulf` | `en` | America/New_York | USD |
| `gb` United Kingdom | `gulf` | `en` | Europe/London | GBP |
| `de` Germany | `gulf` | `en` | Europe/Berlin | EUR |
| `fr` France | `gulf` | `en` | Europe/Paris | EUR |

Unknown country → **422**. A direct `dialect` key in `PATCH
/api/clinics/{id}` or `PATCH /api/agent/config` is ignored — the
dialect can only change via the country. Default country for a new
clinic is `sa` / Saudi dialect. The prompt carries real per-dialect
guidance (Saudi / Emirati vocabulary, greetings, politeness forms) in
`prompts.py: DIALECT_GUIDANCE`. There is NO Egypt option anywhere
(no `eg` country, no Egyptian dialect offered); the legacy
`"egyptian"` dialect value still renders in prompts for old rows but
no code path sets it.

### No canned patient replies (standing rule)

Every reply the patient sees is computed live by the model — no canned
lines, no pre-written fallback replies. The deleted hardcoded acks
(`MEDICAL_QUESTION_ACK`, `EMERGENCY_ACK`,
`OUTSIDE_HOURS_HANDOVER_ACK`, `SENSITIVE_IMAGE_ACK`,
`CLINICAL_PHOTO_ACK`, the "temporary connection problem" model-error
reply) are gone; `tests/test_no_canned_replies.py` scans the backend
source for them.

How each case works now (`app/modules/ai/agents/clinic/handover_reply.py`):

- **Medical / emergency / sensitive-image / clinical-photo handover:**
  the gate still decides the handover in code, but the reply is written
  live by the model, in the clinic's dialect, under strict per-kind
  rules in the prompt. `verify.handover_reply_ok(kind, reply)` checks
  the draft carries the required safety content (emergency → must tell
  the patient to call emergency services; medical → must say the team
  will follow up; image → must acknowledge receipt + team follow-up)
  and no medical advice; the full `verify_reply` gate runs too. A draft
  that misses the content is retried once, then the turn hands over
  with `reply: null` and `blocked_reason: handover_reply_unverified` —
  never a canned line. Outside working hours the model is told the team
  is off-hours and must promise a callback at the start of working
  hours, without inventing a time.
- **Model failure** (`DomainError` after the client's own retries): one
  retry inside the turn deadline, then handover (`handover_reason:
  "policy"`, `handover_note: "model_error"`, packet recorded) with
  `reply: null` and `blocked_reason: "model_error"`. No human is woken
  for a single transient failure that clears on retry; a persistent
  failure is a handover.
- **Empty model reply:** `reply: null`, `blocked_reason: "empty_reply"`.
- **No LLM configured:** `POST /agent/clinic/chat` and `POST
  /api/agent/simulate` answer 503 — never a fake reply.
- **Paused thread** (`waiting_human`): `POST /api/agent/simulate`
  answers `{paused: true, reply: null}`; the dashboard shows the paused
  state from the flag.

Explicit boundary (still fixed, by design): the booking confirmation
and slot-taken replies (`booking_flow.confirmation_text` /
`slot_taken_text`) are still rendered in code from the committed DB row
— the verified read-back. The model never phrases a booking
confirmation, so it cannot hallucinate a time; the verifier checks any
confirmation claim against a real booking. Likewise the scheduled
job messages (`jobs.py`: booking confirmation, reminder, no-show
follow-up) are still fixed renderings of appointment facts, not
conversational replies. If the clinic wants those model-phrased too,
that is a separate change (the verifier already checks confirmation
claims against bookings).
### `POST /agent/clinic/chat` — agent turn (no auth in dev)
`{tenant_id?, patient_phone, patient_name?, channel?, text?,
content_type?, attachments?, transcript?, image_urls?}`. Runs one
clinic-agent turn and persists the exchange. Response
`{reply, media, grounding, blocked_reason, handed_over,
handover_reason, handover_packet, state_version, tool_calls:
[{name, status}], tokens_in, tokens_out, timings}`.

`timings` is a per-stage breakdown (seconds, wall clock):
`total_s` plus `client_resolve_s`, `clinic_load_s`, `state_load_s`,
`medical_gate_s`, `draft_s`, `context_load_s`, `runner_s`,
`grounding_s`, `verifier_s`, `state_patch_s`, `handover_packet_s`,
`endpoint_s` (persistence around the turn), `model` (the model id
that served this turn), and a nested `runner` object — one entry per
model call (`round`, `kind`: `tool_loop` / `final_after_rounds` /
`reask_empty` / `grounding_regen`, `seconds`, `attempts`,
`retry_wait_s`, `retry_statuses`, `tokens_in`, `tokens_out`) and one
per tool dispatch (`name`, `seconds`, `cached`, `prefetched`).
`prefetch_s` is the deterministic pre-fetch (below) inside `runner`.

Latency shape (2026-12-05): before its first model call the runner
pre-fetches the lookups the turn would need anyway — a service search
for a service the patient named (or the booking being collected), plus
free slots for a booking day — with the real tools, injected into the
transcript as genuine tool calls. A price question is therefore
usually 1 model call, a booking proposal 2. The reply itself is
always composed live by the model; the pre-fetch never writes
patient-facing text. Model-call retries are bounded by the turn's
remaining budget (a 429's `Retry-After` is honored only up to what
the turn has left), and a model call's partial timings survive a
failure in `timings.runner`, so a `model_error` turn still reports
what it spent. A failed model call is recorded in
`timings.runner.model_calls` with `failed: true` and its seconds
(probe commit `c568d39c`).

In one tool round, read-only calls (`search_services`,
`get_service_details`, `get_service_photos`, `get_clinic_info`,
`get_my_appointments`, `find_clinic_playbook`) run in parallel, each
on its own fresh session, and are marked `"parallel": true` in the
tool timings; the transcript keeps the model's original call order.
`get_free_slots` stays sequential on the turn's session (it records
the pending booking there), as do all medium-risk writes
(`propose_*`, `submit_booking_request`, `join_waitlist`,
`handover_to_human`). Without a session factory the batch falls back
to sequential dispatch.

Tool schemas sent to the model carry no pydantic `title` keys
(~1,130 chars / ~320 tokens saved per call, prompt ~4,467 ->
~4,144 tokens). The grounding-regen instruction is in Arabic and
tells the model to reply in the patient's language (a regen reply
once came back in English). The verifier's other-patient-name check
excludes the clinic's own doctor/staff names (a patient named سارة
+ a doctor named د. سارة أحمد used to block every reply mentioning
the doctor).

`blocked_reason: "empty_reply"` (the model returned nothing even
after its one re-ask) hands the thread to a human
(`handover_reason: "policy"`, `handed_over: true`) with no reply —
no canned line is ever sent in place of a model reply. The same
applies to `blocked_reason: "model_error"`: after the retry budget
is spent the turn fails fast, `reply` is `null`, and the thread
hands over to a human (`handover_reason: "policy"`,
`handover_note: "model_error"`, `handover_packet` included) — never
a pre-written "temporary problem" line.

## Models — Claude (per-clinic model choice)

The agent runs on the platform default model (``LLM_MODEL`` env,
currently `alibaba/qwen3.8-omni-flash` through the Vercel AI Gateway)
unless a clinic picks its own via `PATCH /api/agent/config`
(`clinics.llm_model`, migration 006; NULL = platform default). The
only ids the API accepts are the verified ones in
`app/modules/ai/agents/clinic/llm.py: MODEL_OPTIONS` — every id there
was checked against the gateway's `/v1/models` list (2026-12-05,
531 models): `alibaba/qwen3.8-omni-flash` (default),
`anthropic/claude-sonnet-5.5`, `anthropic/claude-haiku-5.5`,
`anthropic/claude-opus-5.5`. A clinic picks Claude Sonnet 5.5 the
same way it picks anything else — no key of its own is needed,
because the gateway serves it under its `anthropic/` id with the
platform gateway key.

**Provider selection** (`llm.py: model_client_for`,
`llm_keys.py: model_client_for_tenant`): the effective model decides
the provider. A Claude model id **with** `ANTHROPIC_API_KEY` set
goes direct to the Anthropic Messages API
(`ANTHROPIC_BASE_URL`/v1/messages, default api.anthropic.com) via
`AnthropicModelClient`, which translates the runner's OpenAI-shaped
messages/tools into Anthropic shapes (system param, `tool_use` /
`tool_result` blocks, `input_schema`, required `max_tokens`) and the
response back into the shared `ModelResponse` — so the turn
coordinator, booking state machine, grounding, verifier and medical
boundary behave identically on either path. **Without** a direct key,
a Claude model goes through the gateway's OpenAI-compatible endpoint
like any other model. The per-clinic stored key (`PUT
/api/settings/llm-key`) is always a *gateway* key and is never sent
to api.anthropic.com; the direct path uses only `ANTHROPIC_API_KEY`.

Fixed 2026-12-05 (branch `sale-ready-latency`): a clinic's
`llm_model` used to be silently ignored when it had no stored key —
the fallback returned the platform default, so a clinic that picked
Claude Sonnet 5.5 in the dashboard still ran on Qwen. The fallback
now applies the clinic's resolved model with the platform gateway
key. Behaviour change on deploy: the dev clinic (configured for
Claude Sonnet 5.5) will actually start running on Claude.

**Env vars** (also in `.env.example`): `ANTHROPIC_API_KEY` (empty =
no direct Anthropic client), `ANTHROPIC_BASE_URL`
(default `https://api.anthropic.com`), `LLM_MAX_TOKENS` (default
4096, required by Anthropic on every call). No key material is ever
logged or returned; failures carry the HTTP status only.
`POST /api/agent/simulate` records the effective model in
`llm_usage.model` (was the literal `"automatic"`), so
`GET /api/llm-usage` shows which model actually answered.

**Rate limits are the latency bottleneck (2026-12-05, 47 live
turns).** The free-tier Vercel AI Gateway key returns HTTP 429 on
~55% of model calls; retry waits were 52% of all measured turn time
(~872s of ~1,673s), and 5/47 turns (11%) died `model_error` after
the patient waited 47–101s. The code can only bound the damage
(retry deadline cap, fewer rounds, parallel reads) — it cannot
remove 429s. Removing them needs one of these, provided by the
account owner:
* a **paid Vercel AI Gateway key** (higher quota) — set as the
  platform `LLM_API_KEY` env var, or per clinic via
  `PUT /api/settings/llm-key` (stored encrypted, gateway key only);
* a **direct Anthropic API key** — set `ANTHROPIC_API_KEY` on the
  backend service (Railway variable); with the clinic's model set to
  a Claude id (`PATCH /api/agent/config`, `llm_model`), that clinic
  then bypasses the gateway entirely. A clinic's `llm_model` alone
  does NOT change the provider: without `ANTHROPIC_API_KEY`, a
  Claude model still runs through the gateway under the platform
  key.

## Settings — LLM key

One encrypted LLM API key per clinic (the settings → AI key page's
paste-and-save field). The agent uses the clinic's stored key for its
turns when present, falling back to the platform `LLM_API_KEY` env var
(`app/modules/ai/agents/clinic/llm_keys.py: model_client_for_tenant`).

- `PUT /api/settings/llm-key` — Bearer, manager+. Request
  `{api_key, clinic_id?}`. Stores the key encrypted at rest (v1
  envelope: nonce + HMAC tag + ciphertext, key derived server-side
  from `AUTH_SECRET` with PBKDF2-HMAC-SHA256 per tenant — rotating
  `AUTH_SECRET` invalidates stored keys, the admin must re-paste).
  Response `{clinic_id, configured: true, source: "clinic",
  hint: "••••" + last 4 chars, updated_at}` — the full key is never
  returned, never logged, never in an error message.
- `GET /api/settings/llm-key/status` — Bearer (any staff of the
  tenant). `{clinic_id, configured, source: "clinic" | "environment" |
  "none", hint, updated_at}`. `configured` is true when a stored key
  exists OR the env `LLM_API_KEY` is set; `hint` is the masked last 4
  of the STORED key only (`null` when the effective key comes from the
  environment — env secrets are never exposed, masked or otherwise).
- `DELETE /api/settings/llm-key` — Bearer, manager+. Clears the stored
  key; the agent falls back to the env key afterwards. Response
  `{ok: true, configured: false}`.
- Set / clear write audit rows (`llm_key.set`, `llm_key.cleared`) with
  no key material in the details.

### `POST /api/agent/simulate` — Bearer
`{phone?, name?, text, clinic_id?}`. Creates/gets the `simulator`
-channel conversation, persists the inbound message, runs one
clinic-agent turn (`POST /agent/clinic/chat` logic, same 503 when no
LLM is configured — never a fake reply). A paused thread answers
`{paused: true, conversationId, reply: "…"}` without running the
agent. Success: `{paused: false, conversationId, reply, handoff,
handoff_reason, grounding, toolCalls: [{name, status}], tokens_in,
tokens_out, messages: [<Message>…]}`. Token usage is recorded in
`llm_usage` (estimated cost, §Reports). Every turn — simulated or
WhatsApp — also stores an agent trace (§Agent traces).

### Agent traces (thinking viewer) — Bearer, staff-only

One stored row per patient-agent turn (`agent_traces`, migration
`014_agent_traces.sql`; written by `run_clinic_turn` for every turn,
including gated/withheld ones). A trace holds the exact messages sent
to the model (system prompt first, image URLs redacted to `[image]`),
every tool call with arguments + result, the decisions (medical gate,
image gate, grounding, verifier verdict, guardrail, handover,
blocked reason, draft commit), per-stage timings, tokens, the model
id, and the reply (or null when withheld).

PII: traces contain patient messages and phone numbers — staff-only,
tenant-scoped, never public. The list masks the phone (last 4
digits); the full phone is returned only on the single-trace read.
A foreign trace id answers **404**, never 403. Traces are
append-only (no update/delete endpoint); retention is the clinic's
`retention_days` (default 30) via `trace.purge_old_traces`.

### `GET /api/agent/traces?clinic_id=&limit=&offset=&conversation_id=&outcome=` — Bearer
`{traces: [{id, conversation_id, patient_phone (masked),
patient_name, channel, model, tokens_in, tokens_out, outcome:
replied|withheld|handed_over|empty|no_model, grounding, verifier,
handover, blocked_reason, tool_call_count, duration_s,
created_at}…], total, limit, offset}`. `limit` clamped to 1–50.
Newest first. The list carries no transcript.

### `GET /api/agent/traces/{trace_id}?clinic_id=` — Bearer
`{trace: {…list fields, patient_phone (full), transcript:
[{role, content, tool_calls?}…], tool_calls: [{name, arguments,
status, result?, error?, prefetched?, cached?}…], decisions: {medical_gate, image_gate,
grounding, verifier, guardrail?, handover?, blocked_reason?,
draft_commit?}, timings, reply}}`. 404 for an unknown id, a
non-UUID id, or a trace from another tenant. `prefetched` marks a
call the runner ran before the first model call (deterministic
pre-fetch); `cached` marks a model call served from an earlier
identical result — the viewer shows both badges so one real lookup
never reads as two.

### `POST /api/assistant/chat` — Bearer (Clinic Assistant)
`{text (1..4000), history? [{role: "user"|"assistant", content}] (≤8), clinic_id?}`.
The staff-facing Clinic Assistant (مساعد العيادة): answers the
clinic's own staff from the clinic's own records. It is SEPARATE
from the patient agent (Noor) and shares none of its prompts, tools,
or behavior — it only imports the patient agent's proven machinery
(`model_client_for_tenant`, grounding, `classify_medical`, the shared
date/time formatters and Arabic folding). **V1 is read-only**: it
answers questions; it does not book, cancel, reschedule, send
messages, or change settings. Any staff role (admin/owner/manager/
reception) may use it — v1 data is operational-only (schedules,
contact + booking history, services/prices, inbox, booking/no-show
counts; no clinical notes, no revenue). Role enforcement is at
retrieval: each tool declares `allowed_roles` and dispatch refuses a
disallowed tool before any data is read, so v2 can restrict future
tools (finance → owner/manager only; clinical notes → doctor/owner
only).

Response: `{reply: str | null, blocked_reason: null | "model_error" |
"grounding_failed" | "medical_refusal" | "no_llm", toolCalls:
[{name, status}], tokens_in, tokens_out}`. History is client-held;
the backend is stateless per turn and persists **no** assistant chat
rows (assistant chats must not pollute the inbox `conversations`
list). Token usage is recorded in `llm_usage` with
`purpose="assistant"` (same pattern as the simulator's
`purpose="simulator"`).

- **Four tools only** (few broad tools, not many narrow ones):
  `get_clinic_data` (section: profile/services/service_details/
  doctors), `query_appointments` (today by default, or search by
  patient/doctor/service/date/status), `get_patient` (lookup by
  name/phone + appointment history), `get_clinic_overview` (section:
  inbox/reports/both). A model inventing a write tool (e.g.
  `book_appointment`) gets an error, never a booking. Results are
  capped at 10 rows inline.
- **Grounding**: at most 6 tool rounds; after the draft,
  `check_grounding` (or `check_unsourced_numerals` when the run has
  no tool facts) runs against the tool results of this turn; one
  regen with `CORRECTION_INSTRUCTION`, then `reply: null` +
  `blocked_reason: "grounding_failed"`. An empty model reply is
  re-asked once, then `model_error`. 45 s turn deadline.
- **Medical gate**: `classify_medical()` on the staff question —
  `emergency` / `medical` → `reply: null` + `blocked_reason:
  "medical_refusal"` with no model call; `possibly_clinical`
  proceeds (service information is legitimate clinic data). Staff
  questions go through `assistant/medical.py`'s
  `classify_staff_medical()`, which neutralizes the inbox word
  "محادثة" before delegating: the patient gate matches the emergency
  stem "حادث" (accident) as a substring, and it sits inside
  "محادثة" (conversation), so the raw gate would refuse every inbox
  question as an emergency. A real accident report ("المريض عمل
  حادث", "حصل حادث في المحادثة") still gates.
- **No LLM configured → 503** (never a fake reply). Model failure
  after retries → `reply: null` + `blocked_reason: "model_error"`.
  The system prompt is Modern Standard Arabic (الفصحى): answer /
  clarify / abstain per turn, numbers only from tool results, sources
  named in words, no Noor persona.

## Reports

### `GET /api/reports?date=&clinic_id=` — Bearer
`{clinic: {name, modules}, date, totals: {appointments, confirmed,
requested, cancelled, completed, noShow, fromBot, noShowRate,
botShare, conversations, messages, handoffs, spendToday, budget},
byStatus: [{status, value}…], bySource: [{source: bot|staff|form,
value}…], bookingsByDay: [{date, value}…] (last 14 days, clinic
timezone), jobs: [<Job>… 25], modules: […]}`.
`fromBot` counts `source` in (`bot`, `agent`) — the backend's agent
bookings are stamped `agent`. `spendToday` is `SUM(llm_usage.cost_usd)`
for the clinic day; `budget` is `limits.llm_daily_budget_usd`
(default 3). `date` selects the spend day (default: clinic today).

### `GET /api/reports/platform` — Bearer, admin
`{clinics: [{id, name, plan, modules (count), conversations,
appointments, adapter, status, size, specialty}… 12], totals:
{clinics, spendToday, pendingJobs, conversations, appointments},
auditLogs: [<AuditLog>… 25], webhookEvents: [<WebhookEvent>… 20]}`.

### `GET /api/audit-logs?limit=40&clinic_id=` — Bearer
`{logs: [{id, clinic_id, actor_user_id, action, resource_type,
resource_id, target (= resource_id), details, created_at}…]}`.
Audit rows are written for clinic updates, module saves, clinic
creation, staff assignment, appointment create/status, staff replies
and bot pause/resume, and agent-config updates.

### `GET /api/webhook-events?limit=20&clinic_id=` — Bearer
`{events: [{id, provider, event_type, status (processing_status),
attempts, preview, created_at}…]}` — the backend `webhook_events`
table (provider ingress rows), not the dashboard's per-message shape.

### `GET /api/llm-usage?date=&clinic_id=` — Bearer
`{date, usage: [{id, purpose, model, tokens_in, tokens_out,
cost_usd, created_at}…]}`. `cost_usd` is an **estimate**
(tokens × 6e-7, the dashboard orchestrator's factor) — a budget
signal, not a provider invoice.

## Jobs

`<Job>`: `{id, clinic_id, type (= kind), kind, appointment_id,
patient_phone, run_at, status: pending|done|failed|cancelled,
payload, attempts, last_error, created_at, updated_at}`. Kinds:
`booking_confirmation, reminder_24h, reminder_2h, no_show_followup,
post_visit, review_request, treatment_followup, waitlist_offer,
recall_sweep`.

- `GET /api/jobs?status=&limit=25&clinic_id=` — Bearer, `{jobs: […]}`. `since=` narrows to jobs with `updated_at` at or after it (status changes move it).
- `POST /api/jobs/run-now?clinic_id=` — Bearer. Manual run for the
  caller's clinic. Response `{total, done, failed, skipped, retried,
  webhook, whatsapp}` — `webhook` / `whatsapp` are the WhatsApp
  worker cycle summaries for the clinic (see §WhatsApp worker).

### `POST /api/jobs/run` — shared secret, no Bearer (audit P0-3)
Header `x-jobs-secret: <JOBS_RUN_SECRET>` (env var; unset → **503**,
wrong → **401**, constant-time compare). Body (optional):
`{clinic_id? | tenant_id?}` — without it, all clinics (max 100).
Response `{ok: true, clinics, results: [{clinic_id, total, done,
failed, skipped, retried, webhook, whatsapp} |
{clinic_id, error}]}`. One clinic failing
never stops the rest. External scheduler example (every 5 min):
`curl -X POST https://<host>/api/jobs/run -H "x-jobs-secret: $SECRET" -d '{}'`.

**Runner semantics** (mirrors dashboard `jobs.server.js`): due =
`pending` and `run_at <= now`, 25 per clinic per call. Known kinds
queue their outbound message through the policy-checked
`add_message` path (template names: `appointment_reminder`,
`waitlist_offer`, `review_request`, `treatment_followup`; the rest
send as text inside the window). Each cron call then runs one
WhatsApp worker cycle per clinic (webhook drain first, outbound
drain second — see §WhatsApp worker), so the queued message is
delivered by the same call that created it. Free-text kinds only
deliver inside the 24h window; outside it the message fails with a
window reason and the job retries → `failed` — a no-show follow-up
for a patient whose last message is >24h old needs a Meta-approved
Utility template named `no_show_followup` before it can go out.
`waitlist_offer`
also flips the entry to `offered`. `recall_sweep` only counts patients
with no visit in 90 days and marks itself done with
`{stale_patients, sent: 0}` — it sends nothing (recall is marketing;
automated sending needs consent + an approved template). Unknown kinds
are `cancelled` (`module_disabled`). A failed job is retried with
backoff 5 m → 30 m → 2 h and only marked `failed` after 3 attempts.

### `GET /api/jobs/health` — shared secret, no Bearer

Same `x-jobs-secret: <JOBS_RUN_SECRET>` gate as `/api/jobs/run`
(503 when unset, 401 on a wrong secret). Point an uptime monitor at
it — it reports the drain's queue depth across all tenants:
`{status: healthy|degraded, checked_at, oldest_pending_age_seconds,
pending: {webhook_events, due_jobs, queued_messages}, failed:
{webhook_events, jobs, messages}, dead: {webhook_events},
last_successful_run, last_successful_run_age_seconds, thresholds:
{max_pending_age_seconds: 300, max_last_run_age_seconds: 3600}}`.
`oldest_pending_age_seconds` is the age of the oldest still-pending
work (pending webhook event, due job, or queued outbound message) —
the inbound-wait latency a patient is experiencing right now.
`last_successful_run` is the latest time a drain demonstrably
completed work (a webhook event marked `processed`, or its
`webhook.ingest` outbox event marked done); `null` until the first
successful drain. `status` is `degraded` when the oldest pending
work is older than 300 s (one Railway jobs-cron interval), when any
webhook event is `dead` or any job `failed` (both need a human), or
when no drain completed in 3600 s — a silent scheduler looks healthy
on empty queues, so the last-run age is the tripwire for it. A
`failed` webhook event alone does not degrade: it is still drained
(retried) by the next cycle, and only becomes `dead` past its
attempt budget.

## WhatsApp worker

`app/modules/conversations/worker.py` — the delivery worker. One
cron call (`POST /api/jobs/run`, or the manual `/jobs/run-now`)
carries a message through the whole path: due jobs queue → webhook
drain (agent fan-out) → outbound drain (Graph API send), in that
order, per clinic. The webhook drain runs first so a reply queued by
this very pass is delivered by the outbound drain that follows it.

- **Claim**: one atomic Core UPDATE (`queued`/`sending` +
  `next_attempt_at IS NULL OR <= now` → `sending`, 10-min claim
  deadline). Stale `sending` rows past the deadline are reclaimable;
  a crash between Meta-accept and commit can resend once.
- **Window**: re-checked at send time — free-form inside the 24h
  window, approved Utility template only outside (template language
  from `template_vars.language_code`, default `ar`); outside the
  window without an approved template the row fails with a reason
  and is never sent into Meta 131047.
- **Retries**: transient (5xx / 429 / timeout) → re-queue with
  backoff 60 s → 5 m → 15 m → 1 h → 4 h, max 5 attempts, then
  `failed`. Meta 4xx fails at once. 2xx with no message id → status
  `unknown` (reconciled by provider status events, never retried).
  Retries cover message sends only — never booking / appointment /
  job writes.
- **Credentials** (review-2 item 6 — one unified source): the number
  the settings screen saved on the clinic
  (`clinic.whatsapp_phone_number_id`) IS the send number; the token
  comes from the per-tenant `Integration` row
  (`provider='whatsapp'`, `kind='channel'`) first, then the
  `WHATSAPP_ACCESS_TOKEN` / `WHATSAPP_PHONE_NUMBER_ID` env vars. When
  the clinic has no number saved, the Integration / env number is the
  fallback (legacy setups keep working). If the saved number
  disagrees with the number the credentials carry, the channel is a
  `number_mismatch` and nothing is sent until they agree — never
  silently from a number the dashboard does not show. No credentials
  → rows stay `queued`, the cycle reports `skipped_no_credentials`
  with the `connection_reason` (`no_number` / `no_token` /
  `number_mismatch`), retries are never burned. The settings screen
  reads the same answer from `GET
  /api/clinics/{id}/whatsapp/status` (`worker.whatsapp_connection_status`).
- **Status**: `sent → delivered → read` from webhook status
  callbacks (`apply_status_updates`, monotonic — a late `sent` never
  regresses `read`).
- **Activation**: set the env vars (see §Migrations — Config) and
  schedule `POST /api/jobs/run` every 5–10 min — LIVE since 2026-12-05
  as the Railway Cron service `jobs-cron` (every 5 min, `*/5 * * * *`,
  curls the endpoint with `JOBS_RUN_SECRET`). `jobs-cron` is the live
  scheduler: keep it, do not replace it. Standby, if it is ever
  removed: GitHub Actions (`.github/workflows/jobs-run.yml`, live in
  the repo since 2026-12-05, same endpoint every 10 min; repo secrets
  `BACKEND_URL` + `JOBS_RUN_SECRET` must exist — see
  `docs/whatsapp-cron.yml`), cron-job.org
  (`scripts/whatsapp-cron.sh`), or a Railway Cron service
  (`scripts/run_worker.py`).
- **Loop mode (low latency)**: inbound webhooks only queue
  (`processing_status='pending'`); the agent fan-out and outbound
  delivery happen only in the drain cycle, so with the 5-minute
  cron an inbound message can wait up to 5 min for its reply.
  `python scripts/run_worker.py --loop` runs the same cycle as a
  long-running service, one cycle every 20 s (15–30 s band,
  `--interval`; `--max-cycles N` bounds a run for tests/dry runs),
  stopping cleanly on SIGINT/SIGTERM. Safe alongside the cron: the
  claim is atomic, so a second consumer finds nothing to do.
- **Health**: `GET /api/jobs/health` (same secret as `/jobs/run`) —
  oldest pending age, failed/dead counts, last successful run, and a
  `healthy`/`degraded` status past the thresholds (see §Jobs health).
  No credentials are needed to test:
  `tests/test_whatsapp_worker.py` runs 16 tests against a local
  fake Graph server; `tests/test_worker_loop_health.py` covers the
  loop mode and the health endpoint.

## Waitlist

- `GET /api/waitlist?status=&limit=50&clinic_id=` — Bearer, `{entries: […]}`. `since=` narrows to entries with `updated_at` at or after it.
- `POST /api/waitlist` — 201 · Bearer, `{patient_phone, patient_name?,
  service_id?, doctor_id?, preferred_date?: YYYY-MM-DD, idempotency_key?}` → `{id,
  patient_phone, status: "waiting"}`. A retried call carrying the same
  `idempotency_key` returns the already-created entry (**200**).
- `PATCH /api/waitlist/{id}` — Bearer, `{status:
  waiting|offered|booked|cancelled}`.

## Desktop sync — delta pull + outbox replay

The desktop offline app syncs with one batched pull and replays its
offline writes through the same mutating endpoints below. No auth
change: the delta endpoint takes the same Bearer staff token, and
the token's `tenant_id` is authoritative (admins may pass
`clinic_id`).

### `GET /api/sync/delta?since=&clinic_id=&limit=500` — Bearer
`since` is an ISO-8601 watermark (omit it for a full pull) and is
INCLUSIVE: rows with `updated_at >= since` are returned, so a
truncated page can resume without skipping a row — the client
upserts by id, and re-delivered boundary rows are harmless. The
response carries `server_time` (the server clock read BEFORE the
queries ran); the client stores it as the next `since`. A row
committed while a pull is in flight has `updated_at > server_time`
and is picked up next time instead of skipped. `limit` (default 500,
max 1000) applies per section; `truncated: {<section>: bool}` says
whether a section hit it — on truncation the client repeats the call
with `since` set to that section's last returned `updated_at`.
Response:
`{since, server_time, clinic_id, clinic: <Clinic scalars|null>,
agent_config: <agent-config|null>, appointments: [<Appointment>…],
patients: […], services: […], doctors: […], staff: […],
invitations: […], conversations: […], messages: […], jobs: […],
waitlist: […], deleted: {services: [id…], doctors: […], staff: […],
invitations: […], jobs: […], conversations: […], messages: […]},
truncated: {…}}`.
`clinic` / `agent_config` are present only when the clinic's
settings actually changed since the watermark (a faq-only save
moves no clinic column, so the faq rows' `updated_at` is part of
that check, as is the LLM-key row) — otherwise `null` and the client
keeps its copy. `clinic` is the scalar settings shape (no nested
services/doctors/faq — those have their own sections).
`conversations` carry `last_preview`; `messages` carry `updated_at`
and `deleted`. A deleted row appears ONLY under `deleted`, never in
its section.

Watermarks per resource: `updated_at` everywhere. Three tables used
to change in place with no `updated_at` — jobs (status
pending → done/failed/cancelled), messages (delivery status
sent → delivered → read, via Core UPDATEs that never fire the ORM
`onupdate` — the worker's `_settle` / `_claim` and the receipt path
`apply_status_updates` stamp `updated_at` explicitly), and staff
memberships (role changes) — all three gained the column
(migration 011). Appointments, patients and waitlist entries are
never hard-deleted (they change status instead). Services, doctors,
staff memberships, invitations and jobs ARE hard-deleted: every
delete path writes a `sync_deletions` tombstone in the same
transaction (the clinic-settings replace, which hard-deletes all
services/doctors at once, tombstones each old id first), and the
delta returns those ids. Conversations/messages are soft-deleted
(`deleted_at` / `deleted` flag) and surface under `deleted` the
same way. `sync_deletions` rows are never pruned by the API.

Per-resource `?since=` also works on the dashboard lists:
`GET /api/appointments`, `/api/patients`,
`/api/clinics/{id}/services|doctors`, `/api/staff`,
`/api/conversations`, `/api/jobs`, `/api/waitlist`,
`/api/invitations` — same inclusive `updated_at` watermark. The
thread `GET /api/conversations/{id}/messages?since=` is different:
it filters by message CREATED time (strictly after), the view's
natural watermark; delivery-status changes on older messages come
through the delta feed. An unparseable `since` is **422** anywhere
(a silent full pull would lie about being caught up).

### Outbox replay — idempotency keys
Every create the desktop outbox replays accepts a client-generated
`idempotency_key` and returns the existing row on replay (200, no
second row): `POST /api/appointments` (pre-existing),
`POST /api/appointments/{id}/reschedule` (pre-existing),
`POST /api/patients`, `POST /api/clinics/{id}/services`,
`/api/clinics/{id}/doctors`, `POST /api/waitlist`,
`POST /api/conversations/{id}/messages` (staff reply). The key is
stored on the row with a partial unique index on
`(tenant_id, idempotency_key)` as the race backstop (same pattern as
the booking key). A staff-reply replay is looked up BEFORE the 24h
window policy check, so a replay is not refused just because the
window has since closed. `PATCH /api/appointments/{id}` accepts
`idempotency_key` too (the key of the last PATCH applied is stored
on the row; a replay with the same key is a no-op returning the
current row). Even without a key a PATCH replay is safe: the cancel
side effects (waitlist offer + deleting pending reminder jobs) fire
only on an actual transition INTO `cancelled`, and `no_show` was
already guarded inside `mark_no_show`. The remaining PATCH/PUT
writes set desired state and are replay-safe by construction
(`PATCH /api/clinics/{id}`, `PATCH /api/agent/config`,
service/doctor PATCH, staff role PATCH, bot-paused, LLM key,
modules) — with one caveat: a clinic PATCH carrying a
`services`/`doctors` list REPLACES the catalog (delete-all +
insert), so a replay converges to the same list but with NEW ids;
the delta feed reports the old ids as deleted and the new ones as
changed. DELETEs have no row to return: a replayed delete answers
**404** (row already gone), which the outbox treats as "already
applied". There is no patient-update endpoint (patients are
create-only through this API).

## Reused endpoints (not re-implemented)

These already exist and the dashboard should keep using them; the
`/api` surface above only wraps them where real session auth or a
dashboard shape was needed.

| Route | Notes |
|---|---|
| `GET /health` | Liveness. |
| `GET /agent/clinic/tools` | Tool vocabulary, names only, public. |
| `POST /agent/clinic/chat`, `POST /agent/clinic/handback` | Agent turn — **auth required** (audit §3c, 2026-12-05): a staff Bearer token (token tenant authoritative; a body/header `tenant_id` that disagrees → **403**) **or** the shared service token `AGENT_SERVICE_TOKEN` (`X-Agent-Service-Token` header, constant-time compare; unset = service-token auth disabled). The webhook worker and the dashboard simulator run turns in-process and never call these over HTTP; prefer `POST /api/agent/simulate` from the dashboard. |
| `POST /auth/dev-token` | **Dev only** (404 unless `DEV_MODE=true`). |
| `GET /conversations`, `GET /inbox`, `GET /conversations/{id}/messages`, `POST /conversations/{id}/messages`, `…/assign`, `…/close`, `…/read`, `…/list-state`, `POST /conversations/{id}/media`, `…/reaction`, `POST /conversations/messages/reconcile`, `GET /conversations/stream` (SSE) | Full inbox feature set — **Bearer staff token** (audit §3c, 2026-12-05): the token is verified against the DB (active user, `auth_version`, tenant membership) and permissions come from the membership role (owner/manager: `conversations:read/write`, `pii:read`, `settings:write`; reception: same minus `settings:write`). `X-Tenant-Id` / `X-User-Id` / `X-Role` / `X-Permissions` headers are ignored. The `/api/conversations…` wrappers are the Bearer-authenticated subset (list / thread / staff reply / bot-paused). |
| `POST /webhooks/{channel}`, `GET /webhooks/{channel}`, `POST /webhooks/meta/page` | Channel webhooks (below). |
| `GET /webchat/{public_key}/messages`, `POST …` | Public webchat. |
| `GET /message-templates…` | Template governance. |
| `GET /facebook/…`, `/social/…`, `/messenger/…`, `/whatsapp/flows…` | Pages / social / profile / flows. |
| `GET /files/{key}` | Stored media, authenticated + tenant-scoped: Bearer <redacted> token whose tenant matches the key's owner, or a `?exp=&sig=` signed URL from `storage.signed_url()` (401 no credentials, 403 wrong tenant/expired, 404 unknown or legacy unscoped key). With Supabase Storage configured it 302-redirects to a fresh short-lived signed URL; otherwise it streams the local dev file. See "Object storage" below. |

## Object storage — patient files

Uploads go to a **private Supabase Storage bucket** under tenant-scoped
keys (`<tenant-id>/media/…`, `…/avatars/…`, `social-outbox/<tenant-id>/…`,
`outbound-media/<tenant-id>/…`); downloads are short-lived signed URLs
(`storage.signed_url(key)`, default TTL `STORAGE_SIGNED_URL_TTL_SECONDS`
= 3600s). `GET /files/{key}` checks Bearer <redacted> tenant or a valid
`?exp=&sig=` signature before serving (401/403/404 as in the table above)
and 302-redirects to a fresh Supabase signed URL when storage is
configured. Env vars: `STORAGE_SUPABASE_URL` (project URL),
`STORAGE_SUPABASE_SERVICE_ROLE_KEY` (service_role key — bypasses RLS,
server-side only), `STORAGE_SUPABASE_BUCKET` (private bucket, e.g.
`clinic-files`). Any of the three empty = the local dev fallback
(`var/media`, `STORAGE_LOCAL_ROOT`) stays active and logs a warning —
storage is NOT active without them. The image gate is unchanged: clinical
photos hand over to a human, never diagnosed.

## WhatsApp webhook — verification (§4)

The backend webhook (`POST /webhooks/whatsapp`, `app/modules/
conversations/routers/webhooks.py` + `gateway/whatsapp.py` +
`gateway/ingest.py`) already did everything the dashboard webhook did,
and more — no port was needed for the transport:

- **Batched entries**: iterates every `entry → changes → messages /
  statuses`; `split_by_account` splits one delivery naming several
  phone numbers into one envelope per account, each resolved to its own
  tenant (the dashboard resolved only the first number's clinic).
- **Statuses**: `parse_status_updates` maps Meta `sent / delivered /
  read / failed` onto outbound messages by provider id
  (`apply_status_updates`), outbound-only, with error code + text kept.
- **Dedupe**: whole-delivery digest in `webhook_events`
  (`uq_webhook_events_provider_external`, replay → ACK without
  reprocessing) plus per-message idempotency keys and the
  `inbound_message_dedupe` table.
- **Content**: `extract_content` covers text, interactive button/list
  replies, image/video/document captions, voice (`audio` → `voice`),
  location, contacts, reactions, orders and flows — the dashboard's
  `extractText`/`mediaLabel` equivalents, with canonical §155
  `content_type` instead of a `[label]` body.
- **Signature**: HMAC-SHA256 over the raw body (`x-hub-signature-256`,
  constant-time, fail-closed when the app secret is unset); verify
  endpoint (`GET /webhooks/whatsapp`) checks `hub.mode=subscribe` +
  verify token.
- **Unknown tenant**: ACKed without detail (no existence leak, no
  retry storm).

**What was missing — and is now ported** (`app/modules/ai/agents/
clinic/webhook_reply.py`, called from `IngestService.
process_webhook_event`, the worker-side block — never on the webhook
request path, per §22):

- inbound **text** → one clinic-agent turn; the reply is persisted as
  an outbound `ai` message; handover moves the thread to
  `waiting_human`; no LLM configured → no reply, no crash.
- **voice note** → handover only (`voice_or_media`), agent never
  answers audio in v1 (dashboard P0-7).
- **media / location / contact / reaction without text** → stored
  only, no agent run, no handover (staff answer from the inbox).
- **paused thread** (`waiting_human`) → agent not run.
- Agent failure never fails ingest (swallowed + logged).

**Webhook gap — closed**: `process_webhook_event` is now reached by
the WhatsApp worker (`app/modules/conversations/worker.py:
drain_webhook_events`), which runs on every `POST /api/jobs/run`
before the outbound drain. Inbound deliveries are durably queued as
`webhook.ingest` outbox events and drained by that cycle; the agent
reply queued by the fan-out is delivered by the outbound drain in
the same call. The remaining outbox gap is only for non-webhook
event types (see §Gaps).

## Migrations

`migrations/002_dashboard_api.sql` (apply to Supabase before/after
deploy; startup backfill covers a missed run):

- `users`: `full_name`, `password_hash`, `is_admin`,
  `reset_token_hash`, `reset_expires_at`.
- `clinics`: `whatsapp_phone_number_id`, `whatsapp_display`,
  `booking_link_url`, `review_link`, `retention_days`, `group_name`,
  `size`, `plan`, `slug`, `modules`, `module_settings`, `limits`,
  `sheet_id`, `storage_adapter`.
- `clinic_agent_jobs`: `attempts`, `last_error`.
- `audit_logs`: `details`.
- New table `llm_usage` (+ index on `(tenant_id, clinic_id, date)`).

`migrations/005_llm_key_and_reschedule.sql` (apply to Supabase; the app
also creates the table and backfills the column idempotently at startup
(`app/core/db.py: _ensure_dashboard_columns`), so a deploy without the
migration still boots, but run the migration as the source of truth):

- New table `clinic_llm_keys` (`tenant_id` unique, `clinic_id`,
  `encrypted_key`, `key_hint` = last 4 chars only) — the per-clinic LLM
  key, encrypted at rest (see §Settings — LLM key).
- `appointments`: `reschedule_idempotency_key` — the idempotency key of
  the last dashboard reschedule.

`migrations/006_claude_model.sql` (apply to Supabase; the app also
backfills the column idempotently at startup, same as 005):

- `clinics`: `llm_model VARCHAR(128)` — the clinic's own model choice
  (NULL = platform default); see §Models — Claude.

`migrations/007_country_dialect.sql` (apply to Supabase; the app also
backfills the column idempotently at startup, same as 005/006):

- `clinics`: `country VARCHAR(7) DEFAULT 'sa'` — the clinic's country;
  the agent's dialect follows it (see §Agent — Country → dialect).
  Existing rows default to `sa`; rows that still had the generic
  `gulf` dialect move to the new `saudi` default; legacy `egyptian`
  rows are left untouched.
`migrations/010_whatsapp_worker.sql` (apply to Supabase; the app
also backfills the columns idempotently at startup, same as 005/006):

- `messages`: `send_attempts INTEGER NOT NULL DEFAULT 0`,
  `next_attempt_at TIMESTAMPTZ` — the worker's retry bookkeeping
  (also the claim stamp while a row is `sending`); index
  `ix_messages_outbound_drain (tenant_id, channel, status,
  created_at)` for the drain query.
- `webhook_events`: `last_error TEXT` — the §24 quarantine text
  `mark_webhook_event_failed` writes (the column was missing, so a
  failed webhook event crashed its own quarantine path).
`migrations/011_sync_delta.sql` (apply to Supabase; the app also
backfills the columns idempotently at startup and creates the new
table via `create_all`, same as 005/006):

- `clinic_agent_jobs` / `messages` / `tenant_users`: `updated_at
  TIMESTAMPTZ` — the delta-sync watermarks for rows that change in
  place (job status, message delivery status, staff role).
- `patients` / `clinic_services` / `doctors` / `waitlist_entries` /
  `messages`: `idempotency_key VARCHAR(128)` + partial unique index
  on `(tenant_id, idempotency_key)` — the desktop outbox replay keys.
- `appointments`: `patch_idempotency_key VARCHAR(128)` — the key of
  the last `PATCH /api/appointments/{id}` call.
- New table `sync_deletions` (`tenant_id`, `resource`, `resource_id`,
  `deleted_at`, unique on `(tenant_id, resource, resource_id)`,
  index on `(tenant_id, deleted_at)`) — tombstones for hard deletes.
`migrations/008_staff_invitations.sql` (apply to Supabase; the app
also creates the table at startup via `Base.metadata.create_all`,
so a deploy without the migration still boots, but run the migration
as the source of truth):

- New table `staff_invitations` (`tenant_id`, `clinic_id`, `email`,
  `role_code`, `token_hash` = SHA-256 only, `expires_at`,
  `accepted_at`, `invited_by_user_id`, `created_at`, `updated_at`;
  unique on `(tenant_id, email)`; index on `token_hash`).
`migrations/009_resolve_channel_tenant.sql` (apply to Supabase):

- `resolve_channel_tenant(provider, key)` and
  `resolve_whatsapp_waba_tenant(waba)` — `SECURITY DEFINER` functions
  the webhook path uses to resolve the tenant before any tenant GUC
  is bound (the `integrations` table is FORCE-RLS). They return ONLY
  the tenant id — provider credentials never leave the table — and
  return NULL instead of guessing when more than one distinct tenant
  matches a key. Without them a correctly signed webhook raised
  `UndefinedFunction` and answered 500.

Config: `JOBS_RUN_SECRET` added to `app/core/config.py` and
`.env.example` (empty = `/api/jobs/run` answers 503).
`WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`,
`WHATSAPP_GRAPH_BASE_URL`, `WORKER_DRAIN_LIMIT` also in
`app/core/config.py` and `.env.example` (see §WhatsApp worker —
Activation). `ANTHROPIC_API_KEY`,
`ANTHROPIC_BASE_URL`, `LLM_MAX_TOKENS` also in `app/core/config.py`
and `.env.example` (see §Models — Claude). `SMTP_HOST`, `SMTP_PORT`,
`SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_USE_TLS`, `SMTP_FROM`,
`DASHBOARD_URL` also in `app/core/config.py` and `.env.example` (see
§Staff invitations — empty host or URL = mailer disabled; invitations
still work, the email just does not go out).


Postgres TLS is always verified (`CERT_REQUIRED` + hostname check); for Supabase hosts the bundled roots in `app/core/certs/supabase-ca.pem` are trusted in addition to the system CA store. `DATABASE_SSL_CA_FILE` in `app/core/config.py` and `.env.example` overrides that bundle (e.g. after a Supabase root rotation); a missing/unreadable file fails startup instead of connecting unverified.

## Tests

`tests/test_dashboard_api.py` — 12 tests (auth incl. logout-revokes
and forgot/reset, tenancy 403s, `whatsapp_token` 422, agent config,
simulate-without-LLM 503, patients, appointments incl. manager-only
status change + waitlist offer on cancel, staff assign/roles,
conversations thread + staff reply + pause/resume, reports + platform
stats, jobs runner incl. secret-protected cron, webhook voice
handoff).

`tests/test_llm_key_and_reschedule.py` — 14 tests (LLM key set +
masked status + clear, reception 403 / anonymous 401, key absent from
every response body and log record, ciphertext in the DB decrypts back
to the key, tamper / wrong-tenant decrypt fails, env-key fallback
source, stored-key-wins client resolution, reschedule happy path +
range/per-day calendar queries, slot-taken 409 + past-slot 422 +
outside-hours 409, idempotent retry, wrong-clinic 404, cancelled
rejection, doctor change + unknown doctor 422, PATCH slot fields
forbidden with a 422 reschedule pointer while status transitions and
notes-only PATCH still work, WhatsApp status endpoint: the unified
connected / no_number / no_token / number_mismatch answer with no
token value).

`tests/test_whatsapp_worker.py` — 21 tests against a local fake
Graph server (send success, template outside window, window block
without an HTTP call, transient retry then success, permanent failure
no retry, 2xx-without-id `unknown`, duplicate provider id, error
classification, monotonic status progression, idempotent double
drain, stale-claim recovery, no-credentials skip, env-fallback
credentials, webhook drain, jobs end-to-end, cron wiring, plus the
review-2 item-6 unification: the clinic's saved number drives the
send with an env-only token, a matching Integration number sends,
a saved-vs-credential number mismatch skips with
`number_mismatch` and burns no retries, a saved number without a
token skips with `no_token`, and the connection-status reasons).
`tests/test_clinic_medical.py` gains the emergency-path tests: a
possible emergency runs the model (prompt-ruled "call الإسعاف"
reply, forced handover reason `emergency`, urgent packet) and a
model failure on an emergency hands over silently as an emergency;
`tests/evals/dataset.py` case `clin-emergency-43` now scripts that
model reply instead of expecting a canned ack.

`tests/test_sale_ready_dash_gaps.py` — 12 tests (sale-readiness
Section 2: `last_preview` incl. truncation + empty thread, service
`duration_minutes` + doctor `working_hours`/`days_off` round-trip
through the clinic patch incl. 422s on malformed rows, manual booking
deriving `ends_at` from the service duration + double-book 409, owner
staff management incl. the 403 guards, invitations end to end
without a mailer + with a fake SMTP server + accept with an existing
account + expired token).

`tests/test_assistant.py` + `tests/evals/assistant_dataset.py` +
`tests/test_assistant_evals.py` — 35 tests (Clinic Assistant,
2026-12-05): four read-only tools (clinic data incl. service
details found/missing, today's schedule + patient/doctor/status
filters + day-total fallback, patient lookup by name/phone, reports
incl. no-show counts, tenant isolation), role refusal at dispatch
(a test-only owner/manager tool refuses reception before any read;
all four v1 tools allow all staff roles), unknown-tool refusal
(`book_appointment` is an error, never a booking), runner grounding
(fabricated price → `grounding_failed` after the one regen,
regen recovery, unsourced numeral with no tool facts, honest abstain
with no fabricated values, empty-reply re-ask, model failure →
`model_error`, history passthrough, read-only row counts), the staff
medical-gate wrapper (the inbox word "محادثة" is not an accident;
a real "حادث" still gates), endpoint auth/tenancy/503/medical
refusal/stubbed turns over HTTP, and a 20-case golden set
(schedule 4, price 4, patient 4, inbox 3, reports 3, ambiguity 1,
medical 1) run against the real runner with a scripted model.

`tests/test_sync_delta.py` — 23 tests (desktop offline sync,
2026-12-05): delta full pull + `since` filtering (only changed rows,
incl. job status flips, receipt-driven and worker-driven message
status changes, agent-config and faq-only changes), deletes via
tombstones (service/doctor delete, staff removal, invitation revoke,
clinic-settings replace, cancelled-appointment reminder jobs,
soft-deleted conversation), idempotent replay of every outbox
create (appointment, patient, service, doctor, waitlist, staff
reply) and of PATCH appointment incl. the no-double-waitlist-offer
guard, per-resource `?since=` lists, thread `?since=`, tenant
isolation, invalid `since` 422, and the pre-existing endpoint shapes
(patients, appointment, staff) byte-identical.

Full suite (merged `sale-ready`, 2026-12-05, isolated SQLite DB): **343 tests, all pass**
(204 on main HEAD at `7e467932` + 139 new across the nine branches, incl. the
`clin-emergency-43` eval, which passes on the merged tree with main's scripted
model reply).
`python -m unittest discover -s tests`.

`tests/test_claude_provider.py` — 21 tests (Anthropic message/tool
translation incl. same-role merging and image blocks, response
parsing incl. usage mapping, the Anthropic HTTP client incl. retries
and no key material in failures, provider selection gateway vs
direct, per-clinic model fallback chain, stored gateway key never
leaving the gateway path). `test_dashboard_api.py` gains
`test_agent_config_model` (options listed, unknown id 422, set +
clear, reception 403).

One fix the staff-reply test exposed (pre-existing, SQLite-only):
`app/modules/conversations/policy.py: evaluate()` compared an
aware `now` with a naive `last_customer_message_at` from SQLite and
raised `TypeError` on every outbound send with an anchor — now
normalised to UTC (Postgres behaviour unchanged).

## Gaps — what the dashboard still cannot do through the API

1. **Email sender — wired, needs SMTP credentials.**
   `forgot-password` stores the token and calls
   `app/core/mailer.py` (`send_password_reset_email`, plain SMTP
   via `SMTP_HOST` + `DASHBOARD_URL`); the staff-invitation flow
   sends through the same mailer. In production the link only
   reaches the user once the SMTP env vars are set on Railway
   (empty host or URL = mailer disabled; `DEV_MODE` returns the
   token in the response for local use only).
2. **No outbox consumer for the remaining event types.** The
   WhatsApp worker now drains `webhook.ingest` events and the
   outbound WhatsApp queue on every `POST /api/jobs/run` (see
   §WhatsApp worker), so messages are delivered and inbound WhatsApp
   is answered. `outbox_events` rows of other types (AI hook, SLA
   worker, notifications) still accumulate — no consumer reads them.
3. **Inbox extras still on dev-header auth — RESOLVED 2026-12-05
   (audit §3c).** The reused inbox router now takes the same Bearer
   staff token as `/api` (see §Conventions); assign / close / mark
   read / reactions / media upload are usable by the dashboard with a
   session token. The SSE stream already took a Bearer token.
4. **No MFA.** The dashboard has `mfa.jsx` / `authMfa*` (Base44);
   this API has password-only sessions. TOTP would be a new
   `users.totp_secret` + challenge step on login.
5. **Base44-only concepts are stored, not executed.** `modules`,
   `storage_adapter: google_sheets`, `sheet_id`, `calendar_adapter`,
   `channels`, `languages` are persisted (modules validated against
   the known registry ids) but the backend has no Google Sheets
   adapter, no calendar adapter, and no per-module runtime beyond the
   job kinds in §Jobs — the dashboard must not assume enabling a
   module here wires up its behaviour.
6. **Reports spend is an estimate.** `llm_usage.cost_usd` is
   tokens × 6e-7, not provider billing; the dashboard's daily-budget
   guardrail (`llm_daily_budget_usd`) is advisory and is **not**
   enforced by `/api/agent/simulate` or the webhook fan-out (the
   dashboard orchestrator enforced it; the backend turn does not).
7. **Recall is counted, not sent.** `recall_sweep` jobs mark done
   with a stale-patient count; no recall message is sent (marketing
   consent + approved template required).
8. **No per-conversation bot message cap in the API.** The dashboard
   orchestrator's `max_bot_msgs_per_conversation_per_day` limit is
   stored in `limits` but not enforced by the simulator or the
   webhook fan-out.
9. **Patient `visits` / `last_visit` are not maintained** by
   appointment completion (the dashboard registry only read them for
   recall); `POST /api/appointments` does not upsert a `Patient` row.
10. **Admin has no way to create an admin.** `is_admin` is a DB flag
    only (set it directly in Supabase / a seed script); registration
    never grants it.
