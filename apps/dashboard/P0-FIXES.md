# P0 Fixes — applied to this copy (dashboard audit 2026-12-05)

Copy of `~/workspace/dashboard-review/dashboard` at `~/workspace/dashboard-review/assembly/apps/dashboard`.
Original untouched. P0 only — no P1/P2 items were changed. No deploy, no clinic contacted.

## Verification

- `npm ci` → exit 0 (638 packages)
- `npm run build` → exit 0, ✓ built in 4.17s. Only warning is the pre-existing
  `vite:css-post [SOURCEMAP_BROKEN]` warning, identical to the audit baseline.
- `npm run lint` → exit 0 (script is `eslint . --quiet`).

## P0-1 — `setAppointmentStatus` cross-tenant IDOR (fixed)

- `src/lib/server/agent.js` (`setAppointmentStatus`): loads the appointment with
  `Appointment.get`, throws if missing, throws if `appointment.clinic_id !== clinic.id`,
  validates `status` against the enum `requested | confirmed | cancelled | completed | no_show`,
  and requires manager role (`isAdmin` or `staffRoleOf(...) === "manager"`) before any write.
  Audit log and `appointment.completed/cancelled` + `slot.freed` events now use the validated status.

## P0-2 — Webhook dropped batched messages; statuses never persisted (fixed)

- `src/routes/api/whatsapp/webhook.js`: POST now iterates **all** `entry → changes → messages`
  and `statuses`. Per-message results are counted and returned
  (`{ ok, processed, duplicate, statuses, ignored, errors, handoff, paused }`).
- `handleStatuses` maps Meta `sent/delivered/read/failed` onto the matching outbound
  `Message` (matched by `wa_message_id`, outbound only) and updates its `status`.
- Supporting changes: `src/lib/core/channel.server.js` now captures the Meta message id
  from the Graph API response and stores it as `wa_message_id` on the outbound `Message`
  (without this, status updates could never be matched); `base44/entities/Message.jsonc`
  status enum gained `delivered` and `read`.

## P0-3 — No job runner (fixed)

- New `src/lib/server/jobs.server.js`: `runDueJobsForClinic({ base44, clinic })` — the shared
  per-clinic runner, extracted from the old `runDueJobs` body. A failed job is **retried**,
  not failed forever: it stays `pending` with `run_at` pushed out by backoff (5 min, then
  30 min, then 2 h) and is only marked `failed` after 3 attempts. Return shape adds `retried`
  (existing `total/done/failed/skipped` unchanged, so the dashboard button/toast still work).
- `src/lib/server/agent.js` (`runDueJobs`): now delegates to `runDueJobsForClinic` — the
  manual dashboard button keeps working.
- New `src/routes/api/jobs/run.js`: `POST /api/jobs/run`, signed with a shared secret —
  header `x-jobs-secret` must equal Base44 secret `JOBS_RUN_SECRET` (constant-time compare;
  503 if the secret is unset, 401 if wrong). Runs due jobs for all clinics (limit 100 per
  call), or one clinic if the JSON body has `clinic_id`. File header documents scheduling.

## P0-4 — Bot message cap counted all-time (fixed)

- `src/lib/core/orchestrator.server.js`: the `Message.count` for the
  `max_bot_msgs_per_conversation_per_day` guard now filters
  `created_date: { $gte: dateStr() }` — same `dateStr()` as the daily LLM-budget guard —
  so the cap resets every day instead of permanently handing off after 40 total messages.

## P0-5 — Thread returned the first 100 messages (fixed)

- `src/lib/server/inbox.js` (`getThread`): fetches `sort: "-created_date", limit: 100`,
  then `.reverse()` so the UI still receives the **last** 100 messages in chronological order.

## P0-6 — WhatsApp token leaked to the browser (fixed)

- `src/lib/server/clinic.js` (`getSessionContext`): clinics are now projected through an
  explicit allowlist (`PUBLIC_CLINIC_FIELDS`); `whatsapp_token` is never returned. The same
  file's `updateClinic` allowlist no longer contains `whatsapp_token`, so it can no longer
  be written to the Clinic entity.
- `src/lib/core/channel.server.js`: the sender reads the token from Base44 secrets —
  `secrets.get("WHATSAPP_ACCESS_TOKEN")` — instead of `clinic.whatsapp_token`.
- `src/routes/_authed/settings/whatsapp.jsx`: the token input is gone. In its place a
  "set token" flow: a local-only password field (never sent to the server) that generates
  and copies the command `base44 secrets set WHATSAPP_ACCESS_TOKEN <token>` to run in the
  terminal, or the secret can be set from Base44 Dashboard → Settings → Secrets. The
  secrets note now lists all three required secrets.
- `base44/entities/Clinic.jsonc`: `whatsapp_token` is marked deprecated in its description;
  the field is kept only so old records don't break.

## P0-7 — Interactive/media misclassified as voice handoff (fixed)

- `src/routes/api/whatsapp/webhook.js`: `extractText()` parses
  `interactive.button_reply.title` / `list_reply.title` into text, and uses image/video/
  document captions when present. `mediaLabel()` labels `image/video/document/sticker/
  location/contacts/reaction` correctly instead of "[رسالة صوتية]". Only `type === "audio"`
  (voice note) triggers the `voice_or_media` handoff. Other non-text messages are stored
  with their correct label, update `last_preview`, and do not run the bot turn or force a
  handoff (staff see them in the inbox and reply themselves).

## Behavior changes / follow-ups still needed

1. **P0-6 is app-level, not per-clinic:** Base44 secrets are global to the app, so
   `WHATSAPP_ACCESS_TOKEN` is one token for all clinics. Clinics that previously each had
   their own `whatsapp_token` will now share one number/token until a per-clinic secret
   store exists. **Before going live, set the secret** (`base44 secrets set
   WHATSAPP_ACCESS_TOKEN …`) and clear any old `whatsapp_token` values stored on Clinic
   records — the field is deprecated but old values still sit in the database.
2. **P0-3 needs an external scheduler:** `POST /api/jobs/run` is only an endpoint. Set
   `JOBS_RUN_SECRET` and point an external cron at it every 5–10 minutes (see the file
   header); no Base44 cron API was invented or verified. The dashboard's manual
   "تشغيل المهام" button still works as a fallback.
3. **P0-2 status updates only match messages sent after this fix:** outbound messages sent
   before the fix have no `wa_message_id` stored, so their delivery/read receipts cannot
   be matched and are skipped.
4. **P0-7 media is stored, not ingested:** photos/documents/locations are saved as labeled
   text rows; there is still no media download, voice transcription, or attachment UI
   (that is P1 scope in the audit).
5. **P0-1 role check:** reception staff can no longer change appointment status at all —
   only managers (and platform admins). If reception needs this, the role rule must be
   revisited deliberately.
