# Agent Brain — deep audit (2026-12-05, branch `agent-brain`)

Hamed: "we are building an AGENT, not a chatbot". This audit went inside
`services/backend/app/modules/ai/agents/clinic/` and tested what the
assembly actually does, against `AGENT-CLINIC-PLAN.md` and the store
agent reference. The grounding ledger, state machine, prompt structure
and most tools were ported faithfully. The problems below are real,
in the live code path, and are what this branch fixes.

## Core problems found

### 1. The agent has no memory of the conversation (CRITICAL)
`runner.py:run` builds the model messages fresh every turn: system
prompt + context lines + the current user message. It never loads the
conversation's past messages. The only cross-turn memory is
`shown_services` (a numbered list of service names) — the model cannot
see what the patient said last turn, what it replied, or what was
already agreed. A multi-turn booking ("عايز فينير" → "بكرة الساعة 5")
works only by luck of the shown-list.
Worse: `pending_booking` (the booking being collected, `state.py`,
`models.py:286`) is **dead code** — it is only ever *cleared* on booking
(`tools/appointments.py:408`); nothing ever *sets* it and nothing ever
*reads* it. `last_appointment_id` is set by booking tools but never
surfaced to the model, so a follow-up like "ألغي المعاد" makes the
model guess instead of confirming the appointment in focus.
Fix: `history.py` loads the last turns from the inbox `messages` table;
the runner receives them; the chat endpoint persists inbound + reply
rows (it currently persists nothing — `main.py` docstring says so);
`pending_booking` is set server-side by `get_free_slots` and read back
into a digit-free context line; the appointment in focus is surfaced
the same way.

### 2. No server-side medical backstop (CRITICAL)
The medical boundary lives ONLY in the system prompt + the
`handover_to_human` tool. If the model answers a medical question
anyway (a smaller model will, sometimes), nothing catches it: there is
no inbound detector and no reply scan. The dashboard's `MEDICAL_RE`
(`orchestrator.server.js:41,238,301`) was never ported. Playbooks are
also unchecked (a medical playbook would be served as steps).
Fix: `medical.py` — `is_medical_question()` gates the inbound text
before any model call (immediate handover, reason `medical`, fixed ack,
no diagnosis); `draft_contains_medical_advice()` scans the draft reply
before grounding and withholds it on a hit.

### 3. One LLM failure kills the turn (HIGH)
`llm.py:EnvModelClient.complete` makes exactly one HTTP call. A 429 /
502 / 503 / 504 from the gateway raises `DomainError`, which propagates
out of `run_clinic_turn` uncaught (the chat endpoint turns it into a
400/500; the webhook swallows it as "skipped"). No retry, no backoff,
no `Retry-After`. A transient gateway blip = a patient left hanging.
Fix: retry transient statuses (429/502/503/504 + timeouts/connect
errors) up to 3 attempts with exponential backoff, honoring
`Retry-After`; the turn converts a model failure into
`blocked_reason="model_error"` instead of raising.

### 4. Double-booking race (HIGH)
`_book_appointment` is check-then-insert with no lock and no DB
constraint: two concurrent turns can both pass `_slot_free` for the
same doctor+time and both insert. There is no unique/exclusion
constraint on `appointments` (checked: only `uq_patients_tenant_phone`
and the state unique constraint exist). Same hole in
`_reschedule_appointment`. Also, booking never validates that the
requested time is inside the doctor's working hours / not a day off —
a model that invents a time can book outside hours.
Fix: Postgres advisory lock (`pg_advisory_xact_lock`, Postgres-only,
no-op on SQLite) per doctor+day around the check+insert; a partial
unique index `(clinic_id, doctor_id, starts_at) WHERE status IN
('confirmed','requested') AND starts_at IS NOT NULL` (model-level
`Index` + `migrations/003_agent_brain.sql`); `IntegrityError` on insert
is caught and returned as `slot_taken` with fresh alternatives;
working-hours validation on book and reschedule.

### 5. Agent-booked appointments never get reminders (HIGH)
`_book_appointment` enqueues only the booking confirmation
(`jobs.py:enqueue_booking_confirmation`). `schedule_reminders` (24h +
2h) is called only from the staff booking path
(`app/routers/dashboard.py:432`). Every appointment the agent books
gets no reminder. Rescheduling also leaves the old reminders armed
for the old time.
Fix: book enqueues reminders too; reschedule cancels the appointment's
pending reminder/confirmation jobs (`jobs.cancel_pending_jobs`) and
re-enqueues for the new time.

### 6. Clinic settings never reach the prompt (MEDIUM)
`Clinic.dialect` / `response_language` / `greeting` exist in the model
but neither caller builds a `StyleDirective`: `main.py:clinic_chat`
and `webhook_reply.py` never pass one, so the agent always runs with
no dialect line (and the per-clinic greeting is never used).
Fix: the turn derives the directive from the clinic row when the
caller doesn't supply one; `compose_system_prompt` accepts the
greeting.

### 7. Patient history is invisible to the agent (MEDIUM)
The `Patient` row (visits, last_visit, notes) is never read in the
turn, and booking never upserts it — the agent can't tell a returning
patient from a first-timer, or a repeat no-show from anyone else.
`get_my_appointments` returns no-show history only if the model
happens to call it.
Fix: the turn adds one digit-free context line (returning patient /
missed before — no numerals, so it can never break grounding);
booking upserts the patient row (name).

### 8. Empty model output is silent with no reason (MEDIUM)
If the model returns no content and no tool calls, the runner returns
`draft=None`; the turn returns `reply=None` with no `blocked_reason`
at all. The caller can't tell "empty reply" from "nothing to say".
Fix: the runner re-asks once with a short nudge; a still-empty draft
becomes `blocked_reason="empty_reply"`.

### 9. The turn deadline is per-call, not per-turn (LOW)
`timeout_seconds` is passed to every model call, so 6 tool rounds can
run 6×45s. The 45s ceiling is only *measured* after the run.
Fix: the runner tracks elapsed time and stops starting new model
calls after the deadline.

### 10. A context line injects an ungroundable numeral (LOW)
`turn.py:_context_lines` writes "فيه {n} صورة إضافية" — a numeral the
model can echo but no tool fact grounds, so echoing it fails
grounding. Fix: phrase it without digits.

## Not problems (checked, working)
- Grounding ledger + `check_unsourced_numerals`: faithful port,
  Arabic-Indic folding on both sides, ISO dates excluded, failed tools
  contribute no facts. The regen path is re-checked by the coordinator.
- State machine: closed patch vocabulary, optimistic concurrency,
  append-only + dedupe — correct.
- Booking tools: per-service duration is used (no hard-coded 30),
  per-doctor hours/days-off respected in slot generation,
  cancel/reschedule resolve by phone, slot-taken returns alternatives.
- Jobs runner (`app/routers/dashboard.py:run_due_jobs_for_clinic`)
  drains `ClinicAgentJob` rows with retry/backoff — but NOTE: it is
  NOT in `main` on GitHub (see below).
- `show_prices` / `handoff_enabled` gates are honored by the tools.

## Repo divergence found while branching
`main` on GitHub (@3b9dd7ea) does NOT contain `webhook_reply.py`,
`app/routers/dashboard.py` (jobs runner + `/api/jobs/run`),
`migrations/002_dashboard_api.sql`, `test_dashboard_api.py`,
`API-CONTRACT.md`, or the extra `Clinic` fields in `models.py` — all
of which exist only in the local assembly copy. The live Railway
backend serves `main`, so `/api/jobs/run` returns 404 there and the
WhatsApp fan-out path is not deployed. This branch is based on the
local assembly state (superset), so nothing is lost; `main` still
needs those files merged.
