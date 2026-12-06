# Clinic Platform Backend

FastAPI backend hosting two things:

1. **The unified inbox module** — a verbatim copy of
   `backend/app/modules/conversations/` from repo `7ari9aa-bot/system-sales`
   (`main`, commit `a6771372`), mounted at the root: staff inbox, SSE
   stream, social comments/posts, Facebook pages, Messenger profile,
   WhatsApp flows, channel webhooks, public webchat, message templates.
2. **The clinic agent** (kind `clinic`) — a NEW agent kind ported from
   the store customer agent's *discipline* (two-part prompt, grounding
   ledger, closed tool vocabulary, state machine, handover, turn
   deadline), re-skinned for clinics per
   `~/workspace/dashboard-review/AGENT-CLINIC-PLAN.md`. It is **not** a
   copy of the `customer` kind, and the vision matching pipeline is
   dropped entirely (only the image classifier gate remains).

No secrets are bundled. No real LLM key, no WhatsApp/Meta credentials.
Everything secret comes from the environment (see `.env.example`).

## Quick start (local dev, SQLite)

```bash
cd services/backend
python3 -m venv /tmp/venv-clinic        # or .venv (gitignored)
source /tmp/venv-clinic/bin/activate
pip install -r requirements.txt
cp .env.example .env                    # then fill in LLM_* to enable the agent
python scripts/seed_dev_clinic.py      # dev clinic + services + doctor
uvicorn app.main:app --reload --port 8000
```

Then:

```bash
curl localhost:8000/health
curl localhost:8000/agent/clinic/tools
curl -X POST localhost:8000/agent/clinic/chat \
  -H 'Content-Type: application/json' \
  -d '{"patient_phone": "+966500000001", "text": "بكام تنظيف الأسنان؟"}'
```

Without `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` the chat endpoint
answers **503** ("no LLM model client configured") instead of
pretending to answer. With a model configured it runs one full turn
(intake → state → image gate → tool loop → grounding → patch) and
returns the reply, or `reply: null` + a handover when grounding fails
(silence beats a wrong price or appointment time).

## Layout

```
app/
  main.py                  FastAPI app: inbox mount + /health + /agent/clinic/chat
  core/                    Local shims for the platform's app.core (see below)
  modules/
    conversations/         VERBATIM inbox copy (do not edit; see "Shims")
    identity/              Shim: Tenant/User/TenantUser + dev auth deps
    platform/              Shim: Integration/WebhookEvent/IdempotencyKey/Dedupe
    customers/             Shim: Customer/CustomerIdentity service + Meta scopes
    operations/            Shim: SlaEvent + first-response SLA clock
    ai/
      handover.py          Shim: the one handover writer (idempotent)
      agents/clinic/       THE CLINIC AGENT (new kind)
        definition.py      kind "clinic", closed tool list, capabilities
        prompts.py         base rules + persona + style directive (rules-first)
        grounding.py       numeral grounding (Arabic-Indic folding)
        ledger.py          facts come only from OK tool results
        intake.py          pure inbound-turn normalizer
        state.py           closed patch vocabulary + optimistic concurrency
        image_gate.py      classifier gate only (clinical_photo → medical)
        llm.py             ModelClient: env OpenAI-compatible / null client
        runner.py          tool loop + one grounded regen
        turn.py            intake → state → image gate → runner → grounding → patch
        limits.py          DAILY LIMITS, ENFORCED: LLM budget + bot-message cap
                           (audit review-2 item 7 — see "Agent limits" below)
        jobs.py            booking confirmation / reminders / no-show follow-up
        models.py          Clinic/Service/Doctor/Patient/Appointment/...
        tools/             search_services, get_service_details,
                           get_service_photos, get_clinic_info,
                           get_my_appointments, find_clinic_playbook,
                           get_free_slots, book/cancel/reschedule,
                           submit_booking_request, join_waitlist,
                           handover_to_human
migrations/versions/       Verbatim inbox read-model index migration (reference)
scripts/seed_dev_clinic.py Dev seed (never run against a real tenant)
tests/                     unittest suite (grounding/intake/state/tools/turn/smoke)
```

## Endpoints

| Route | What it does |
|---|---|
| `GET /health` | Liveness probe |
| `GET /agent/clinic/tools` | The clinic agent's closed tool vocabulary |
| `POST /agent/clinic/chat` | Run one clinic-agent turn (see below) |
| `POST /auth/dev-token` | Mint a staff token — **dev only**, 404 unless `DEV_MODE=true` |
| `POST /api/auth/register` / `POST /api/auth/login` | Staff account + login — PBKDF2 password, returns an HMAC access token (Bearer, 12h); logout / password reset revoke tokens via `auth_version` |
| `POST /api/conversations/{id}/consent` | Record marketing consent (opt-in / opt-out, channel, source) for the conversation's customer — the opt-out is honored immediately by the promotional gate |
| `/api/…` | **Dashboard REST API** (auth, clinics, appointments, patients, staff, conversations, agent config + simulator, reports, jobs) — full contract in `API-CONTRACT.md` |
| `POST /api/jobs/run` | External-cron job runner, `x-jobs-secret: $JOBS_RUN_SECRET` (503 when unset) |
| `POST /api/jobs/run-now` | Same runner for a signed-in staff member (Bearer) — manual "run now" from the dashboard |
| `GET /files/{key}` | Stored media — authenticated, tenant-scoped (Bearer <redacted> or signed `?exp=&sig=` URL; Supabase mode 302-redirects to a short-lived signed URL, local mode streams the file) |
| `/conversations…` | Staff inbox (list, messages, send, assign, close, read, …) |
| `/conversations/stream` | SSE inbox stream (JWT auth — see Postgres note) |
| `/webhooks/{channel}`, `/webhooks/meta/page` | Channel webhooks (WhatsApp/Telegram/Messenger/Instagram/Facebook) |
| `/webchat/{public_key}/messages` | Public webchat ingress + history |
| `/message-templates…` | Template governance |
| `/facebook/…`, `/social/…`, `/messenger/…`, `/whatsapp/flows…` | Pages/social/profile/flows |

### `POST /agent/clinic/chat`

Body: `patient_phone` (required — the conversation's identity),
`patient_name?`, `channel?` (default `whatsapp`), `text?`,
`content_type?`, `attachments?` (`[{mime_type, storage_key}]`),
`transcript?`, `image_urls?` (`{storage_key: url}`),
`tenant_id?` / `conversation_id?` (else derived/created).

Response: `reply` (null when withheld), `media`, `grounding`
(`ok` | `failed` | `skipped_no_facts`), `blocked_reason`,
`handed_over` + `handover_reason`, `state_version`, `tool_calls`
(name + status), token counts.

Notes:

* Runs **one turn only**; it does **not** persist messages. Message
  persistence (inbound + reply rows) is the webhook/hook's job.
* A grounding failure returns `reply: null` and records a handover —
  the patient hears nothing from the agent.
* A clinical photo hands over with reason `medical` without any model
  call on the image's content; payment-proof / complaint photos hand
  over with a model-generated reply in the clinic's dialect (never a
  canned line — see "No fixed templates" below).
* Booking tools use the service's `duration_minutes` and the
  doctor's own hours/days off; cancel/reschedule look appointments up
  **by phone** — the patient is never asked for an appointment number.

### Agent limits (enforced, not just recorded)

The clinic's `limits` (`PATCH /api/agent/config`) are enforced at the
single choke point each — they used to be displayed only:

* **Daily LLM budget** (`llm_daily_budget_usd`, default 3): at/over
  budget a turn makes **no model call at all** and hands over with
  `handover_reason=llm_daily_budget_exceeded` and `reply: null`; the
  block is recorded as an `llm.budget_blocked` outbox event.
  `GET /api/agent/config` reports `llm_budget_exceeded` and
  `GET /api/reports` reports `budgetExceeded`.
* **Daily bot-message cap** (`max_bot_msgs_per_conversation_per_day`,
  default 40): once a conversation has sent that many bot messages in
  the clinic-local day, the WhatsApp fan-out sends nothing and hands
  the thread to a human (`bot_message_cap_reached`). The cap state is
  visible in `GET /api/agent/config` (`bot_message_cap`), `GET
  /api/reports` (`conversationsAtBotCap`) and `GET
  /api/conversations/{id}` (`bot_msgs_today`, `bot_cap_reached`).
* **Marketing consent**: promotional sends require an explicit
  opt-in record (`consent_records` table — per customer, channel and
  purpose, append-only, with timestamp and source). No record, or a
  latest opt-out, refuses the send; an opt-out is honored
  immediately. Transactional messages (booking confirmations,
  reminders, replies in an open conversation) are separate and are
  never blocked by a marketing opt-out.

### No fixed templates

Every reply the patient sees is computed live by the model — no
canned lines, no pre-written fallback replies. If the model fails,
the turn hands over with `reply: null`; a handover reply that misses
its required safety content is retried once, then handed over with no
reply. Safety content comes from prompt rules + verifier, not
hardcoded strings.

## Environment variables

See `.env.example` (placeholder names only). The important ones:

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | _(local SQLite `var/clinic.db`)_ | Async SQLAlchemy URL (`sqlite+aiosqlite:///...` or `postgresql+asyncpg://...`) |
| `DATABASE_SSL_CA_FILE` | _(empty)_ | Path to a PEM CA bundle used to verify the Postgres server's TLS certificate (in addition to the system CA store). Empty = the bundled Supabase roots (`app/core/certs/supabase-ca.pem`) for Supabase hosts, system store only otherwise. Set after a Supabase root rotation, before the bundle is re-pinned. A missing/unreadable file fails startup instead of connecting unverified — Postgres TLS is always verified (`CERT_REQUIRED` + hostname check), see `app/core/db.py:build_ssl_context` |
| `AUTH_SECRET` | `dev-only-change-me` | HMAC secret signing dev tokens, file URLs and per-clinic LLM keys — set a long random value outside local dev. Startup refuses to boot when `DEV_MODE` is false and it is empty, still the default, or shorter than 32 chars |
| `DEV_MODE` | `false` | Enables `POST /auth/dev-token` |
| `DEFAULT_TENANT_ID` | `00000000-...-0001` | Tenant when no `X-Tenant-Id` header is sent |
| `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` | _(empty)_ | OpenAI-compatible chat-completions endpoint for the clinic agent |
| `LLM_TIMEOUT_SECONDS` | `45` | Per-call model timeout (turn deadline is 45s) |
| `STORAGE_SUPABASE_URL` / `STORAGE_SUPABASE_SERVICE_ROLE_KEY` / `STORAGE_SUPABASE_BUCKET` | _(empty)_ | **Object storage (Supabase Storage, private bucket)** — all three set = patient files live in the bucket with short-lived signed URLs; any empty = local dev fallback. See "Object storage" below |
| `STORAGE_SIGNED_URL_TTL_SECONDS` | `3600` | Default lifetime of a signed URL (seconds) |
| `STORAGE_LOCAL_ROOT` | `var/media` | Local media directory — **dev-only fallback**, never used when the Supabase vars above are set |
| `SLA_FIRST_RESPONSE_MINUTES` | `60` | Inbox first-response SLA clock |
| `WHATSAPP_/MESSENGER_/INSTAGRAM_…_VERIFY_TOKEN`, `…_APP_SECRET`, `META_APP_ID`, `*_WEBHOOK_SECRET` | _(empty)_ | Channel webhook verification (from Meta / providers) |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` / `SMTP_USE_TLS` / `SMTP_FROM` | _(empty)_ / `587` / _(empty)_ / _(empty)_ / `true` / _(SMTP_USERNAME)_ | Password-reset mailer (plain SMTP, stdlib only — `app/core/mailer.py`); empty `SMTP_HOST` = mailer disabled, reset links are not sent |
| `DASHBOARD_URL` | _(empty)_ | Public base URL of the dashboard (no trailing slash); the reset email links to `{DASHBOARD_URL}/reset-password?token=<token>` — empty = mailer disabled |
| `MEDIA_SCANNER_CONFIGURED` / `MEDIA_SCANNER_HOST` / `MEDIA_SCANNER_PORT` | `false` / `127.0.0.1` / `8080` | External media scanner; off = attachments stay `pending` and the image gate refuses them |

## Object storage (patient files)

Patient photos, documents and voice notes live in a **private Supabase
Storage bucket** (the same Supabase project that hosts Postgres) — never
on local disk in production:

* Uploads (inbound media ingest, avatars, outbound/publish staging) go to
  the bucket under a tenant-scoped key (`<tenant-id>/media/…`, `…/avatars/…`,
  `social-outbox/<tenant-id>/…`, `outbound-media/<tenant-id>/…`), so the
  owner of any key is computable from the key alone.
* Downloads are **short-lived signed URLs**: `storage.signed_url(key)`
  asks Supabase to sign the object (`POST /storage/v1/object/sign/…`,
  default 1h, `STORAGE_SIGNED_URL_TTL_SECONDS`); the local fallback mints
  an HMAC `?exp=&sig=` URL instead. Nothing public, no long-lived links.
* `GET /files/{key}` enforces access before serving a byte: a staff
  **Bearer <redacted>** whose tenant matches the key's owner, or a valid
  signed URL. Unauthenticated → 401, cross-tenant → 403, unknown or legacy
  unscoped key → 404. With Supabase configured it 302-redirects to a fresh
  signed URL instead of streaming bytes through the app server.
* **Activation (Hamed):** in the Supabase dashboard create a **Private**
  bucket (e.g. `clinic-files`), then set `STORAGE_SUPABASE_URL`,
  `STORAGE_SUPABASE_SERVICE_ROLE_KEY` and `STORAGE_SUPABASE_BUCKET` on
  Railway. No Storage RLS policy needs to grant access — the backend is
  the only reader/writer (service-role key) and hands out signed URLs.
  Until those three are set the local dev fallback stays active and logs
  a warning on startup; storage is NOT active without them.

The clinic agent's image gate is unchanged: a clinical photo still hands
over to a human with reason `medical` — never diagnosed, never described
back as a diagnosis (`app/modules/ai/agents/clinic/image_gate.py`).

## Shims — what was faked and what production must replace

The inbox was written against the platform's `app.core` and sibling
modules, which are not part of this assembly. Each shim below provides
the exact names the copied code imports. **The copied inbox code was
not modified** (`diff -r` against the source is empty); only these
shims are local.

| Shim | Status | Production replacement |
|---|---|---|
| `app/core/config.py` (settings) | **Real** (pydantic-settings) | Add the platform's remaining settings as needed |
| `app/core/db.py` (Base/SessionLocal/bind_tenant) | **Real** (async SQLAlchemy; SQLite `@compiles` for Postgres `UUID`/`JSONB`; Postgres via `asyncpg`, in `requirements.txt`) | Postgres URL; remove SQLite compile rules if desired |
| `app/core/errors.py` | **Real** (same names/shapes) | — |
| `app/core/model_kit.py` (mixins) | **Real** | — |
| `app/core/pagination.py` | **Real** (base64 keyset cursors) | — |
| `app/core/storage.py` | **Real** (Supabase Storage private bucket + short-lived signed URLs; local filesystem fallback is dev-only) | — |
| `app/core/security.py` | **Real** (HMAC access tokens, 12h, stdlib; PBKDF2 password hashes; reset/invitation tokens) | Real JWT issuer/verifier (these tokens are only verifiable by this service) |
| `app/modules/identity/deps.py` | **Real** (Bearer access token required; token `tenant_id` is authoritative; `X-Tenant-Id`/`X-User-Id`/`X-Permissions` headers are ignored; permissions come from the `tenant_users` role) | Real JWT auth + permission checks |
| `app/modules/identity/models.py`, `platform/models.py`, `customers/models.py`, `operations/models.py` | **Minimal** (tables the inbox reads/writes) | Platform tables |
| `app/modules/platform/services/channel_access.py` | **Minimal** (reads `Integration` rows; no per-member grants — `allowed/sendable_providers` return `None` = unrestricted) | Real channel grants; credentials from the platform's secret store |
| `app/modules/customers/service.py` | **Minimal** (find/get-or-create by identity) | Platform customer service |
| `app/modules/operations/sla.py` | **Minimal** (first-response clock, fixed deadline from settings) | Per-tenant SLA policies |
| `app/modules/ai/handover.py` | **Real** (idempotent handover writer + outbox event) | Platform handover writer (same contract) |
| `app/core/guardrails.py` | **Stub** (always allows) | Platform guardrail (content/PII/injection checks) |
| `app/core/consent.py` | **Real** (`consent_records` table — append-only opt-in/opt-out per customer, channel, purpose, with timestamp + source; marketing requires an explicit opt-in, opt-outs honored immediately, transactional messages unaffected) | — |
| `app/core/circuit_breaker.py` | **Stub** (always closed) | Real breaker state |
| `app/core/redis.py` | **Stub** (always `None`) | Real Redis client |
| `app/core/ratelimit.py` | **Minimal** (in-process sliding window) | Redis-backed limiter |
| `app/core/media_scanner.py` | **Minimal** (HTTP client; off by default) | Real scanner deployment |
| `app/core/audit.py`, `app/core/events/writer.py` | **Real** (local `audit_logs` / `outbox_events` tables) | Platform audit/outbox |
| `app/core/meta_diagnostics.py`, `app/core/ops_alerts.py` | **Stub** (log only) | Durable diagnostics / paging |
| `app/core/log_redaction.py`, `app/core/field_auth.py` | **Real** (basic) | Platform redaction rules |
| `app/core/instagram_version.py` | **Real** (`v21.0`) | Bump with Meta's API versions |
| `app/modules/customers/meta_scopes.py`, `meta_linking.py` | **Minimal** (`pages_messaging` check; Messenger backfill bounds) | Platform values |

## Known gaps / open items

* **Auth is real Bearer, not dev-only.** `POST /api/auth/login`
  (PBKDF2 password) mints an HMAC access token (12h) sent as
  `Authorization: Bearer <token>`; the token's `tenant_id` is
  authoritative and `X-Tenant-Id`/`X-User-Id` headers are ignored.
  Remaining gap: the tokens are only verifiable by this service (no
  external JWT issuer yet), and `POST /auth/dev-token` still exists
  behind `DEV_MODE=true` — keep `DEV_MODE=false` outside local dev.
* **Postgres-only inbox SQL.** The inbox read model (`inbox.py`:
  `->>` operators, `timestamptz` casts, `LATERAL`) and the SSE stream
  auth (`set_config('app.user_id', …)`) need Postgres. On SQLite the
  app boots, routes mount, and ORM paths work; `GET /conversations`
  (read model) and `/conversations/stream` fail. Use Postgres for any
  real inbox use (`DATABASE_URL=postgresql+asyncpg://…`; note
  `asyncpg==0.30.0` **is** in `requirements.txt`).
* **WhatsApp worker runs on a schedule you enable.** One cycle per
  clinic — due jobs → pending webhook events (agent fan-out) → queued
  WhatsApp delivery — runs on every `POST /api/jobs/run`
  (`x-jobs-secret: $JOBS_RUN_SECRET`) or `python
  scripts/run_worker.py`, and on demand via `POST /api/jobs/run-now`
  (staff Bearer). The GitHub Actions template is
  `docs/whatsapp-cron.yml` — copy it to `.github/workflows/` and set
  the `BACKEND_URL` + `JOBS_RUN_SECRET` repository secrets (or use
  cron-job.org / a Railway Cron service; all three options are in
  that file). **No scheduled workflow lives in this repo yet** — until
  one is enabled, jobs and queued WhatsApp messages only run when
  someone/something hits the endpoint. Without WhatsApp credentials
  (`WHATSAPP_ACCESS_TOKEN` + `WHATSAPP_PHONE_NUMBER_ID`, or a
  connected Integration row) a run reports `skipped_no_credentials`.
* **No outbox consumer for the remaining event types.**
  `outbox_events` rows other than `webhook.ingest` accumulate (AI
  hook, SLA worker, notifications). The webhook drain marks its own
  `webhook.ingest` rows processed.
* **No media scanner / Redis / guardrail** (see shims).
* **No alembic wiring.** `migrations/versions/` holds the verbatim
  inbox index migration for reference; `auto_create_tables` creates
  tables on startup for dev. Use real migrations before Postgres.
* **Model changes MUST ship with a migration.** Any change to a model
  file (`app/**/models.py`, `app/core/audit.py`, `app/core/consent.py`,
  `app/core/events/writer.py`, `app/modules/ai/handover.py`) must come
  with a matching `migrations/NNN_*.sql` file in the same branch — the
  next number after the latest one, applied with
  `psql "$DATABASE_URL" -f migrations/NNN_*.sql`. 2026-12-06 proved why:
  P1+P2 added five model columns with no migration, live Supabase never
  got them, and `POST /api/jobs/run` 500'd for ~12 hours. The
  `schema-drift` CI job (`scripts/check_schema_drift.py`, workflow
  `.github/workflows/schema-drift.yml`) applies every migration to an
  empty Postgres and compares the result with the models — any drift
  fails the job and blocks the merge. Never "fix" a drift failure by
  editing the check; fix the missing migration.
* **Clinic settings live in the DB** (`clinics` table), not in the
  dashboard's `Clinic` entity — the settings-page fields from
  AGENT-CLINIC-PLAN.md §6.2 (dialect, `show_prices`, handoff toggle,
  policies, per-service duration, per-doctor hours) are columns here;
  there is no admin UI for them yet in this backend.
* **Partial unique index** (`uq_conversations_open_tenant_customer_channel`,
  `postgresql_where`) is created without its `WHERE` on SQLite, so the
  "one open conversation" guarantee is weaker there (Postgres keeps it).
* **SQLite datetimes come back naive.** Clinic tools normalize them to
  UTC at the boundary (`tools/_shared.py::as_utc_aware`); the copied
  inbox code does not, so time comparisons in copied paths assume
  Postgres.
* **Ambient proxy env vars break httpx default clients.** This VM's
  `no_proxy` contains bracketed IPv6 entries (`[::1]`,
  `[fd8b:4f84:7d32:99::1]`); httpx 0.29 turns those into the
  unparseable proxy-map pattern `all://*[::1]` and any bare
  `httpx.AsyncClient()` raises `InvalidURL: Invalid port: ':1]'` at
  construction. `EnvModelClient` therefore builds its client with
  `trust_env=False` (the model endpoint is explicitly configured via
  `LLM_BASE_URL` and must never be routed through an ambient egress
  proxy). The verbatim inbox gateway code still uses bare
  `httpx.AsyncClient(...)` in ~15 places (Meta/Telegram/email calls)
  and will hit the same crash in this environment until it is given
  the same treatment or the host's `no_proxy` is fixed.

## Tests

```bash
python -m unittest discover -s tests -v
```

376 tests, stdlib `unittest` style (runnable with `python -m
unittest discover -s tests` or `pytest tests`): grounding (Arabic-Indic
folding, ungrounded/unsourced numerals), intake, state (closed
vocabulary, optimistic concurrency), tools (Arabic service search,
slots vs working hours, booking uses service duration, slot-taken
alternatives, cancel/reschedule by phone, playbook matching,
deposit-null semantics, medical handover), turn (grounded reply
passes, ungrounded reply withheld + handed over, clinical-photo →
medical handover, model-not-configured), dashboard API (auth, tenancy,
clinics, appointments, agent config/simulator, reports, jobs),
security (Bearer auth, login, permissions), WhatsApp worker, and the
enforced daily limits (consent opt-in/opt-out, LLM budget block,
bot-message cap handover) in `tests/test_review2_gaps.py`.

## Live-model smoke eval (nightly)

`scripts/smoke_eval_live.py` runs five short patient turns against the
**live** backend's `POST /agent/clinic/chat` on the dev clinic tenant
(عيادة الابتسامة للأسنان) and asserts grounded replies: veneer 1500
SAR, cleaning 200 SAR, hours Sat–Thu from 9, a real free slot offered
as a booking draft (never confirmed — confirming would commit a real
appointment), and handover when the patient asks for a human. Exit 0
all pass, 1 scenario failure, 2 infra/auth problem. Stdlib only; 5
model turns per run so it stays cheap on the free-tier LLM key. The
workflow `.github/workflows/nightly-smoke-eval.yml` runs it daily at
03:00 UTC (also manually via workflow_dispatch).

It needs one secret, `AGENT_SERVICE_TOKEN`, set to the **same value**
in the Railway backend service variables and the GitHub repo secret —
the endpoint 401s fail-closed without it, and the script says so
plainly instead of faking a pass. No LLM key is needed in GitHub: the
backend already holds it. Run locally with
`AGENT_SERVICE_TOKEN=<redacted> python3 scripts/smoke_eval_live.py`.

## Verification performed

* `python -m compileall` over the whole tree: clean.
* `python -c "import app.main"`: succeeds; OpenAPI lists 70+ paths
  (inbox + webhooks + webchat + templates + agent).
* `python -m pytest tests -q`: 485 passed (2026-12-05, incl. the 35 Clinic Assistant tests).
* End-to-end turn against a stub OpenAI-compatible LLM server:
  grounded reply quoting the tool-returned price (see report).
* Tree scanned for credential-looking strings: none (only placeholder
  names in `.env.example`).
