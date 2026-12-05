# P0 Fixes — 2026-12-05 audit, and where they live now

Historical record. The seven P0 fixes below were applied to the old
platform-hosted dashboard copy during the 2026-12-05 audit. That code is
gone — the dashboard was decoupled from the platform in Phase 1 and its
data layer reconciled against the real backend API in Phase 2
(2026-12-05). The protections did not go away with the old code: each fix
now lives in the backend (`services/backend`, contract in
`services/backend/API-CONTRACT.md`). This file maps them so the audit
history stays checkable.

Verification at the time (old copy): `npm ci` exit 0, `npm run build`
exit 0, `npm run lint` exit 0.

## P0-1 — Appointment status changes: tenancy + manager-only

- **Then:** `setAppointmentStatus` loaded the appointment, threw if it
  belonged to another clinic, validated the status enum, and required a
  manager role before any write; every change wrote an audit row.
- **Now:** `PATCH /api/appointments/{id}` in
  `services/backend/app/routers/dashboard.py` — tenant-checked (404 across
  tenants), manager+ only, audit row `appointment.<status>` on every change.
  The dashboard page (`src/routes/_authed/appointments.jsx`) sends only
  `{status}`; the backend enforces the rest.

## P0-2 — Webhook dropped batched messages; statuses never persisted

- **Then:** the dashboard webhook iterated all `entry → changes →
  messages` and `statuses`, and mapped Meta `sent/delivered/read/failed`
  onto outbound messages by `wa_message_id`.
- **Now:** the backend webhook (`POST /webhooks/whatsapp`,
  `app/modules/conversations/routers/webhooks.py` + `gateway/`) does all of
  that and more — batched entries, `split_by_account` per phone number,
  whole-delivery digest dedupe, signature verification. See the contract
  §"WhatsApp webhook — verification". The dashboard has no webhook code
  anymore; settings only shows the backend webhook URL.

## P0-3 — No job runner

- **Then:** a shared per-clinic runner with retry backoff (5 min → 30 min
  → 2 h, failed only after 3 attempts), plus a secret-signed
  `POST /api/jobs/run` route for the external scheduler.
- **Now:** `POST /api/jobs/run-now?clinic_id=` (manual, Bearer — the
  dashboard's "تشغيل المهام" button) and `POST /api/jobs/run`
  (`x-jobs-secret`, no Bearer — the external scheduler, every 5 min).
  Same runner semantics, same backoff. Contract §Jobs.

## P0-4 — Bot message cap counted all-time

- **Then:** the daily `max_bot_msgs_per_conversation_per_day` guard
  filtered message counts to the current day.
- **Now:** the limit is stored in the clinic's `limits` and shown on the
  dashboard, but **not enforced** by the backend simulator or webhook
  fan-out (contract §Gaps 8). Re-adding enforcement is a backend job, not
  a dashboard one.

## P0-5 — Thread returned the first 100 messages

- **Then:** the thread fetch took the newest 100 and reversed them so the
  UI got the last 100 in chronological order.
- **Now:** `GET /api/conversations/{id}/messages?limit=100` returns the
  last 100, oldest first. Same UI behavior, no client-side reversal needed.

## P0-6 — WhatsApp token leaked to the browser

- **Then:** clinics were projected through an explicit allow-list that
  never included `whatsapp_token`; the settings page generated a
  `secrets set` command instead of accepting a token.
- **Now:** the rule survives, the store changed — the token is a Railway
  env var on the backend, read server-side only. The backend's clinic
  shape never contains a token, and `PATCH /api/clinics/{id}` with
  `whatsapp_token` in the patch is **422**. The dashboard settings page
  has no token field at all. **Open item from the audit:** the token is
  one global secret for all clinics until a per-clinic secret store
  exists; old `whatsapp_token` values on Clinic records (if any) should
  be cleared — the field is not read anywhere anymore.

## P0-7 — Interactive/media misclassified as voice handoff

- **Then:** the webhook parsed interactive button/list replies and
  media captions into text; only `audio` triggered the `voice_or_media`
  handoff, and other non-text messages were stored with a correct label
  without running the bot turn.
- **Now:** the backend webhook (`gateway/ingest.py` + `webhook_reply.py`)
  does the same — text → one agent turn, voice note → handoff only,
  media/location/contact/reaction without text → stored only, no agent run,
  no handover. Contract §"WhatsApp webhook — verification".

## Follow-ups still open (from the audit)

1. **P0-3 needs an external scheduler:** `POST /api/jobs/run` is only an
   endpoint. Set `JOBS_RUN_SECRET` on the backend and point an external
   cron at it every 5–10 minutes. The dashboard's manual button is the
   fallback, not the scheduler.
2. **P0-2 status updates only match messages sent after the fix:**
   outbound messages sent before the fix have no `wa_message_id` stored,
   so their delivery/read receipts cannot be matched.
3. **P0-7 media is stored, not ingested:** photos/documents/locations are
   saved as labeled rows; there is still no media download, voice
   transcription, or attachment UI.
4. **P0-1 role check:** reception staff cannot change appointment status
   — only managers (and platform admins). If reception needs this, the
   role rule must be revisited deliberately.
