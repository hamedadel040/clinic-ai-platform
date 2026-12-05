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
  except `POST /api/auth/register|login|forgot-password|reset-password`
  and `POST /api/jobs/run` (shared secret, see §Jobs). Tokens are
  HMAC-signed (stdlib only, `app/core/security.py`), 12 h, and carry
  `sub` (user id), `tenant_id`, `role`, `auth_version`.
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
  credentials / env secrets only.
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
| `listConversations` / `getThread` | `GET /api/conversations`, `GET /api/conversations/{id}/messages` |
| `sendStaffReply` | `POST /api/conversations/{id}/messages` |
| `setBotPaused` | `POST /api/conversations/{id}/bot-paused` |
| `simulateMessage` | `POST /api/agent/simulate` |
| agent settings pages (incl. model choice) | `GET`/`PATCH /api/agent/config` (model: verified ids only, null = platform default) |
| `getReports` | `GET /api/reports` |
| `getPlatformStats` | `GET /api/reports/platform` (admin) |
| `listAuditLogs` | `GET /api/audit-logs` |
| `listJobs` / `runDueJobs` | `GET /api/jobs`, `POST /api/jobs/run-now` |
| cron `POST /api/jobs/run` (Base44) | `POST /api/jobs/run` (secret, §Jobs) |
| `seedDemoConversation` | **not ported** — demo seeding has no place in the production API |
| `Patient` reads (registry `recall_sweep`) | `GET /api/patients`, `GET /api/patients/{id}`, `POST /api/patients` |
| `WaitlistEntry` (registry `waitlist`) | `GET`/`POST /api/waitlist`, `PATCH /api/waitlist/{id}` |
| `LlmUsage` (orchestrator budget) | `GET /api/llm-usage`, recorded by `/api/agent/simulate` + WhatsApp fan-out |
| `WebhookEvent` (platform page) | `GET /api/webhook-events` |
| services/doctors (embedded on Clinic) | `GET`/`POST /api/clinics/{id}/services|doctors`, `PATCH`/`DELETE /api/services/{id}`, `/api/doctors/{id}` |

## Auth

### `POST /api/auth/register` — 201
Request: `{email, password (≥8), full_name?, clinic_name?}`.
Creates user + tenant + clinic (one clinic per tenant, v1) with the
caller as `owner`, and signs in. Duplicate email → **409**.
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
expiry 1 h. The mailer module exists (`app/core/mailer.py`, plain SMTP
via `SMTP_HOST` + `DASHBOARD_URL`) and the invitation flow sends
through it, but `forgot-password` is not wired to it yet (branch
`sale-ready-mailer`): in production the token cannot reach the user
yet — in `DEV_MODE` only, the response also carries `reset_token` (for
local dev / tests). See §Gaps 1.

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
`{id, name, specialty: dental|derma, timezone, currency, dialect,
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
  is_active?}` ·
  `PATCH /api/services/{id}` (any of those fields) ·
  `DELETE /api/services/{id}` → `{ok: true}`
- Same four routes for doctors under `/api/clinics/{id}/doctors` and
  `/api/doctors/{id}` with `{name, title?, specialty?,
  working_hours?, days_off?, is_active?}`.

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
filtered list (`{appointments: […]}`).

### `POST /api/appointments` — 201 · Bearer (any staff)
Request: `{patient_phone, patient_name?, doctor_id?, doctor_name?,
service_id?, service_name?, price?, starts_at?, ends_at?, status?,
source?=staff, notes?, conversation_id?, preferred_time?}`.
`service_id`/`doctor_id` must belong to the clinic (**422**).
No `starts_at` forces `status=requested`. When `ends_at` is omitted
it is derived from the service's `duration_minutes` (30 by default) —
the dashboard's manual booking form on the calendar page uses this
endpoint (same endpoint as the agent's booking path; no second booking
endpoint exists). A confirmed slot overlapping
another confirmed appointment for the same doctor → **409**. A
confirmed appointment enqueues its confirmation job (now) + 24 h / 2 h
reminder jobs (future ones only). Response: `<Appointment>`.

### `GET /api/appointments/{id}` — Bearer (tenant-checked, 404 across tenants)

### `PATCH /api/appointments/{id}` — Bearer, manager+
Request: any of `{status, starts_at, ends_at, doctor_id, service_id,
notes, patient_name, service_name, doctor_name, price,
preferred_time}`. Status rules (P0-1): `no_show` goes through
`mark_no_show` (enqueues the ~2 h follow-up); `cancelled` offers the
freed slot to the first waiting waitlist entry (creates a
`waitlist_offer` job) and cancels the appointment's pending reminder
jobs; every change writes an audit row (`appointment.<status>`).

### `POST /api/appointments/{id}/cancel` — Bearer, manager+
Shorthand for `PATCH … {status: "cancelled"}`.

### `POST /api/appointments/{id}/reschedule` — Bearer, manager+
Request: `{starts_at (ISO datetime, required), ends_at?,
doctor_id?, service_id?, idempotency_key?, notes?}`. A naive
`starts_at` is read as clinic-local; an aware one is converted.
Validates the new slot exactly like the booking path: a past slot is
**422**; a time outside the doctor's working hours or overlapping
another confirmed appointment for the same doctor is **409** (`slot
already booked`); a cancelled / completed / no_show appointment cannot
be rescheduled (**409**). Unknown `doctor_id` / `service_id` for the
clinic is **422**. On success the appointment moves to the new time
(`status` becomes `confirmed`), its old pending reminder /
confirmation jobs are cancelled and fresh ones are armed for the new
time, and an audit row (`appointment.rescheduled`) is written.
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

- `GET /api/patients?q=&limit=50&clinic_id=` — Bearer, `{patients: […]}` (`q` matches phone or name).
- `GET /api/patients/{id}` — Bearer (404 across tenants).
- `POST /api/patients` — 201 · Bearer, `{phone, name?, notes?}`. Duplicate phone in the tenant → **409**.

## Staff

Staff membership is `tenant_users` (no separate Staff table).
`<Staff>`: `{id (membership id), user_id, email, name, clinic_id,
staff_role: manager|reception, active, created_at}`.

- `GET /api/staff?clinic_id=` — Bearer. Admin: all memberships (or one
  clinic's); anyone else: their own clinic's team.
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
  and other owners are **403** for an owner caller).

## Staff invitations

`<Invitation>`: `{id, email, staff_role: manager|reception, clinic_id,
clinic_name, status: pending|accepted|expired, expires_at,
accepted_at, created_at}`. One pending invitation per (tenant, email);
re-inviting refreshes the token instead of duplicating. Only the
token's SHA-256 hash is stored (`staff_invitations`, migration 008);
a pending invitation expires after 7 days.

- `GET /api/invitations?clinic_id=` — Bearer, **clinic owner or
  platform admin**. Newest first. `{invitations: […]}`.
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
  invitee's account, if any, is untouched). `{ok: true}`.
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
content_type, media_url, wa_message_id, created_at}`.

- `GET /api/conversations?channel=&status=&limit=60&clinic_id=` — Bearer, `{conversations: […]}` newest first.
- `GET /api/conversations/{id}` — Bearer.
- `GET /api/conversations/{id}/messages?limit=100` — Bearer. Last 100, oldest first (dashboard P0-5).
- `POST /api/conversations/{id}/messages` — 201 · Bearer. `{body}`.
  Staff reply: pauses the bot (`waiting_human`) and assigns the thread
  to the replier. The message goes through the policy-checked
  `add_message` path, so outside the 24 h customer-service window a
  plain-text reply is refused (**403**, template required) instead of
  silently never arriving. Response `{message: <Message>}`.
- `POST /api/conversations/{id}/bot-paused` — Bearer. `{paused: bool}`.
  Pause → `waiting_human` + handover row (`manual_pause`); resume →
  `open`. Response `{id, bot_paused, status}`.

## Agent

### `GET /api/agent/config?clinic_id=` — Bearer
`{clinic_id, agent_persona, persona_prompt, greeting, dialect,
response_language, show_prices, handoff_enabled, model,
model_source: "clinic" | "platform",
model_options: [{id, label, provider}…], limits:
{max_bot_msgs_per_conversation_per_day, llm_daily_budget_usd},
spend_today_usd, faq: [{q, a}]}`. `model` is the clinic's effective
model (§Models — Claude): its own choice when set, else the platform
``LLM_MODEL``. `model_options` is the curated list the dashboard
picker may offer (every id verified on the gateway).

### `PATCH /api/agent/config?clinic_id=` — Bearer, manager+
`{agent_persona?|persona_prompt?, greeting?, dialect?,
response_language?, show_prices?, handoff_enabled?, model?, limits?,
faq?: [{q, a}]}` (`faq` replaces the FAQ knowledge items).
`model` must be one of the verified `model_options` ids; null/empty
clears back to the platform default; an unknown id is **422**.
Response: the updated config (same shape as `GET`).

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

**Env vars** (also in `.env.example`): `ANTHROPIC_API_KEY` (empty =
no direct Anthropic client), `ANTHROPIC_BASE_URL`
(default `https://api.anthropic.com`), `LLM_MAX_TOKENS` (default
4096, required by Anthropic on every call). No key material is ever
logged or returned; failures carry the HTTP status only.
`POST /api/agent/simulate` records the effective model in
`llm_usage.model` (was the literal `"automatic"`), so
`GET /api/llm-usage` shows which model actually answered.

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
`llm_usage` (estimated cost, §Reports).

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
payload, attempts, last_error, created_at}`. Kinds:
`booking_confirmation, reminder_24h, reminder_2h, no_show_followup,
post_visit, review_request, treatment_followup, waitlist_offer,
recall_sweep`.

- `GET /api/jobs?status=&limit=25&clinic_id=` — Bearer, `{jobs: […]}`.
- `POST /api/jobs/run-now?clinic_id=` — Bearer. Manual run for the
  caller's clinic. Response `{total, done, failed, skipped, retried}`.

### `POST /api/jobs/run` — shared secret, no Bearer (audit P0-3)
Header `x-jobs-secret: <JOBS_RUN_SECRET>` (env var; unset → **503**,
wrong → **401**, constant-time compare). Body (optional):
`{clinic_id? | tenant_id?}` — without it, all clinics (max 100).
Response `{ok: true, clinics, results: [{clinic_id, total, done,
failed, skipped, retried} | {clinic_id, error}]}`. One clinic failing
never stops the rest. External scheduler example (every 5 min):
`curl -X POST https://<host>/api/jobs/run -H "x-jobs-secret: $SECRET" -d '{}'`.

**Runner semantics** (mirrors dashboard `jobs.server.js`): due =
`pending` and `run_at <= now`, 25 per clinic per call. Known kinds
queue their outbound message through the policy-checked
`add_message` path (template names: `appointment_reminder`,
`waitlist_offer`, `review_request`, `treatment_followup`; the rest
send as text inside the window) — the provider send itself is the
outbox worker's job, exactly as for a staff reply. `waitlist_offer`
also flips the entry to `offered`. `recall_sweep` only counts patients
with no visit in 90 days and marks itself done with
`{stale_patients, sent: 0}` — it sends nothing (recall is marketing;
automated sending needs consent + an approved template). Unknown kinds
are `cancelled` (`module_disabled`). A failed job is retried with
backoff 5 m → 30 m → 2 h and only marked `failed` after 3 attempts.

## Waitlist

- `GET /api/waitlist?status=&limit=50&clinic_id=` — Bearer, `{entries: […]}`.
- `POST /api/waitlist` — 201 · Bearer, `{patient_phone, patient_name?,
  service_id?, doctor_id?, preferred_date?: YYYY-MM-DD}` → `{id,
  patient_phone, status: "waiting"}`.
- `PATCH /api/waitlist/{id}` — Bearer, `{status:
  waiting|offered|booked|cancelled}`.

## Reused endpoints (not re-implemented)

These already exist and the dashboard should keep using them; the
`/api` surface above only wraps them where real session auth or a
dashboard shape was needed.

| Route | Notes |
|---|---|
| `GET /health` | Liveness. |
| `GET /agent/clinic/tools`, `POST /agent/clinic/chat` | Agent turn (no message persistence). Chat takes `tenant_id` or `X-Tenant-Id`; dashboard simulator should prefer `POST /api/agent/simulate`. |
| `POST /auth/dev-token` | **Dev only** (404 unless `DEV_MODE=true`). |
| `GET /conversations`, `GET /inbox`, `GET /conversations/{id}/messages`, `POST /conversations/{id}/messages`, `…/assign`, `…/close`, `…/read`, `…/list-state`, `POST /conversations/{id}/media`, `…/reaction`, `POST /conversations/messages/reconcile`, `GET /conversations/stream` (SSE) | Full inbox feature set — but authenticated by **dev headers** (`X-Tenant-Id` / `X-User-Id` / `X-Role`, see `app/modules/identity/deps.py`), not Bearer tokens. The `/api/conversations…` wrappers are the Bearer-authenticated subset (list / thread / staff reply / bot-paused). The dashboard needs the dev-header inbox routes migrated to Bearer auth before it can use assign/close/read/SSE — see §Gaps. |
| `POST /webhooks/{channel}`, `GET /webhooks/{channel}`, `POST /webhooks/meta/page` | Channel webhooks (below). |
| `GET /webchat/{public_key}/messages`, `POST …` | Public webchat. |
| `GET /message-templates…` | Template governance. |
| `GET /facebook/…`, `/social/…`, `/messenger/…`, `/whatsapp/flows…` | Pages / social / profile / flows. |
| `GET /files/{key}` | Local media serving (dev). |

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

**Remaining webhook gap**: `process_webhook_event` is only reached by
the WebhookWorker, which does not exist in this assembly — inbound
deliveries are durably queued as `webhook.ingest` outbox events and
nothing drains them yet (same pre-existing gap as the outbox worker
for outbound sends). Until a worker exists, live WhatsApp messages are
stored but the agent does not reply. See §Gaps.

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

`migrations/008_staff_invitations.sql` (apply to Supabase; the app
also creates the table at startup via `Base.metadata.create_all`,
so a deploy without the migration still boots, but run the migration
as the source of truth):

- New table `staff_invitations` (`tenant_id`, `clinic_id`, `email`,
  `role_code`, `token_hash` = SHA-256 only, `expires_at`,
  `accepted_at`, `invited_by_user_id`, `created_at`, `updated_at`;
  unique on `(tenant_id, email)`; index on `token_hash`).

Config: `JOBS_RUN_SECRET` added to `app/core/config.py` and
`.env.example` (empty = `/api/jobs/run` answers 503). `ANTHROPIC_API_KEY`,
`ANTHROPIC_BASE_URL`, `LLM_MAX_TOKENS` also in `app/core/config.py`
and `.env.example` (see §Models — Claude). `SMTP_HOST`, `SMTP_PORT`,
`SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_USE_TLS`, `SMTP_FROM`,
`DASHBOARD_URL` also in `app/core/config.py` and `.env.example` (see
§Staff invitations — empty host or URL = mailer disabled; invitations
still work, the email just does not go out).


## Tests

`tests/test_dashboard_api.py` — 12 tests (auth incl. logout-revokes
and forgot/reset, tenancy 403s, `whatsapp_token` 422, agent config,
simulate-without-LLM 503, patients, appointments incl. manager-only
status change + waitlist offer on cancel, staff assign/roles,
conversations thread + staff reply + pause/resume, reports + platform
stats, jobs runner incl. secret-protected cron, webhook voice
handoff).

`tests/test_llm_key_and_reschedule.py` — 9 tests (LLM key set +
masked status + clear, reception 403 / anonymous 401, key absent from
every response body and log record, ciphertext in the DB decrypts back
to the key, tamper / wrong-tenant decrypt fails, env-key fallback
source, stored-key-wins client resolution, reschedule happy path +
range/per-day calendar queries, slot-taken 409 + past-slot 422 +
outside-hours 409, idempotent retry, wrong-clinic 404, cancelled
rejection, doctor change + unknown doctor 422).

`tests/test_sale_ready_dash_gaps.py` — 12 tests (sale-readiness
Section 2: `last_preview` incl. truncation + empty thread, service
`duration_minutes` + doctor `working_hours`/`days_off` round-trip
through the clinic patch incl. 422s on malformed rows, manual booking
deriving `ends_at` from the service duration + double-book 409, owner
staff management incl. the 403 guards, invitations end to end
without a mailer + with a fake SMTP server + accept with an existing
account + expired token).

Full suite (2026-12-05, isolated SQLite DB): **229 tests, 197 pass,
1 failure + 31 errors — none of them in this branch's code.** The
failure is the pre-existing `test_evals` case `clin-emergency-43`
(also failing on main HEAD); the 31 errors are all in test files
that belong to other in-flight work (`test_whatsapp_worker`,
`test_db_ssl`, `test_file_storage`) or `setUpClass` blocks that
reference settings that do not exist on main
(`agent_service_token`, …). The 12 tests in this file plus the
updated `test_dashboard_api` staff test pass. Do not quote the old
"185 tests pass" claim — the suite was not green on main HEAD
either (180 tests, 1 failure + 18 errors there).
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

1. **No email sender for password reset.** `forgot-password` stores
   the token but cannot deliver it (DEV_MODE returns it in the
    response for local use only). The mailer itself now exists
    (`app/core/mailer.py`, plain SMTP via `SMTP_HOST` + `DASHBOARD_URL`)
    and the staff-invitation flow already sends through it — only the
    `forgot-password` wiring is still open, on branch
    `sale-ready-mailer`. Needs the SMTP env vars set on Railway plus
    that branch's one call site.
2. **No outbox / webhook worker.** Outbound messages (staff replies,
   job reminders) are durably queued as outbox events and inbound
   WhatsApp is queued as `webhook.ingest`, but no worker drains
   either queue — so nothing is actually delivered to, or answered
   from, WhatsApp until a worker exists (the same gap the assembly
   already documented; the job runner and the agent fan-out are wired
   to the exact points a worker would call).
3. **Inbox extras still on dev-header auth.** Assign / close / mark
   read / reactions / media upload / SSE stream exist only on the
   reused inbox router, which authenticates by `X-*` headers, not
   Bearer tokens. Migrating `app/modules/identity/deps.py` to accept
   Bearer session tokens would unify this; the `/api` wrappers cover
   only list / thread / reply / pause.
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
