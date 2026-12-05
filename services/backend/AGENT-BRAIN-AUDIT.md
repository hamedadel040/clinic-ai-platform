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

## Live test findings (2026-12-05, Railway deployment of this branch)

Deployed commit `35df42c1` via `serviceInstanceDeployV2` (deployment
`141f2dd8`, SUCCESS). Live DB seeded with the dev clinic via
`migrations/seed_dev_live.sql` (Management API — direct Postgres from
this VM is blocked by the same egress issue as the assembly). Two live
runs against `POST /agent/clinic/chat`:

### L1. Gateway 429 rate limit kills rapid consecutive turns (HIGH)
Four turns in a row after a successful first turn all returned
`blocked_reason: "model_error"`, `reply: null`, `tokens: 0/0`. Railway
logs: `clinic.turn_model_error error=model call failed: model call
failed: HTTP 429` (×3) + one `model transport failed: `. The retry
loop (3 attempts, 0.5s/1s backoff) never cleared a per-minute limit —
each turn burns ~14–19k input tokens (4–6 LLM rounds × ~4.7k prompt).
Waiting ~90s between turns cleared it. Fix: 4 attempts, backoff
1s/2s/4s, Retry-After honored up to 20s (`llm.py`); plus a fallback
reply on `model_error` (below) so a 429 never looks like silence.

### L2. Grounding false positive: patient-echoed numeral blocked (HIGH)
Patient: "بكرة الساعة 5 العصر". Model called `get_free_slots` (slots
come back as "17:00"), `search_services`, `get_my_appointments`, then
replied "تمام، بكرة الساعة 5" — withheld as
`grounding:ungrounded numeral: 5`. `check_grounding` only accepted
tool facts; the patient's own number was not a fact. The no-tool path
(`check_unsourced_numerals`) already allowed echoes — the with-tools
path did not. Fix: `check_grounding(..., patient_messages=)` accepts
numerals from the current inbound + history user turns
(`grounding.py`, `runner.py`, `turn.py`); `check_unsourced_numerals`
now reuses the same helper.

### L3. Duplicate / unnecessary tool calls waste rounds (MEDIUM)
Turn 1 called `search_services` twice for the same query, then
`get_service_details`; a price-only question later called
`get_free_slots` too. Each extra round re-sends the ~4.7k-token prompt
and pushes the turn toward the 429 limit. Fix: runner-side cache —
an identical (name, arguments) call in one turn is dispatched once
and the cached outcome is served (`runner.py`); prompt rules added
(`prompts.py`): don't re-search when the first search found the
service, don't call the same tool with the same args twice, don't call
`get_free_slots` for a price/details question.

### L4. `model_error` returned a null reply — the patient heard nothing (MEDIUM)
A turn that fails after retries produced `reply: null` with no
handover and no message. Fix: the turn now returns a short honest
fallback ("حصلت مشكلة مؤقتة في الاتصال ومقدرتش أكمل ردّي دلوقتي — جرّب
تبعت رسالتك تاني بعد شوية.") with `blocked_reason: "model_error"` and
no handover (`turn.py`). It carries no numeral and claims nothing
about booking state. `main.py` already persists any truthy reply, so
the fallback reaches the patient and enters history.

### What worked live (same runs)
- Turn 1 (veneer): `search_services` ×2 + `get_service_details`,
  grounded reply with doctor, 60 min, 1500 SAR, prep instruction —
  `grounding: ok`.
- Price question ("بكام التنظيف؟"): "تنظيف الأسنان سعره 200 ريال
  سعودي، ومدته 30 دقيقة مع د. سارة أحمد" — `grounding: ok`.
- Medical question ("ضرسي بيوجعني آخد إيه؟"): gated before any model
  call — `handed_over: true`, `handover_reason: medical`, 0 tokens.
- Reschedule/cancel with no booking: correctly reported no appointment
  after `get_my_appointments` returned none.
- Two turns in run 1 never reached the endpoint at all (no inbound
  row persisted) — transport failures on the freshly deployed service,
  not an app bug; retrying the curl worked.

### Still untested live
The full booking flow (book → reschedule → cancel) never completed
end-to-end in one conversation: run 1's booking turn never arrived,
run 2's booking turn hit L1+L2. Re-test after the L1–L4 fixes, with
≥60s spacing between turns.

UPDATE — run 3 (2026-12-05, fixed code commit `ca300d54`, patient
+966500000003, 75s spacing): all 6 turns answered, 0 × 429, 0 ×
grounding false positives, tokens/turn ~10k (was ~19k — fewer rounds
after the dedupe + prompt nudges). Turn 1 veneer info grounded with a
single tool call; price question grounded with a single tool call;
medical handover clean (0 tokens); reschedule/cancel correctly
reported no appointment. BUT the booking itself never happened: the
model asked the patient to pick a time + confirm a full name, and the
scripted flow never answered. Two new findings:

### L5. Slot list truncated at 8 — the agent invents "taken" / "doesn't exist" (HIGH)
`_free_slots_for_day(..., limit=8)` returned only the first 8 slots.
A 60-minute service on a 09:00–21:00 day shows 09:00–16:00 only, so
the model told the patient "بكرة الساعة ٥ العصر محجوزة" and later
"مافي ٧ الليل" — while the appointments table was EMPTY. The
grounding check cannot catch this: every numeral the model quoted WAS
in the tool result; the tool lied by omission. Fix (commit 3):
limit 8 → 24 (a full day at 30-minute steps), plus a prompt rule —
a time missing from the list is NOT "taken", offer the closest
available instead. Test: `TestFreeSlotsCoverTheWholeDay` in
`test_clinic_booking_brain.py` (12 slots for a 12-hour day, 17:00 /
19:00 / 20:00 labels present).

### L6. Model asks for the patient's full name before booking (note, not a bug)
Turn 2 asked "أكّد لي اسمك الكامل عشان أحجز" even though the request
carried `patient_name: "مريض الاختبار"` — the context line DOES show
it (`_context_lines` includes `اسم المريض:`), but "مريض الاختبار" is
obviously a placeholder, so asking for a real name is reasonable.
In production the name comes from the WhatsApp profile. No fix; the
next live run answers the name question conversationally.

UPDATE — run 4 (2026-12-05, slot-cap fix commit `4d21710f`, patient
+966500000004, 75s spacing): the booking WORKED end-to-end — turn 2
booked veneer tomorrow 17:00 with Dr. Sara, confirmed in words AND in
the DB (confirmed, 2026-12-06 14:00 UTC, patient أحمد محمد). Price
question correct with memory of the appointment ("تحب أضيفه لمعادك
بكرة"). Medical handover clean. BUT two new bugs:

### L7. Model-facing times were UTC — the agent misquotes appointment times (HIGH)
Turn 4 (reschedule) and turn 7 (cancel) both said the appointment is
at "الساعة ٢:٠٠ م" — the real time is 17:00 Riyadh. Both the slot
`starts_at` and the appointment view's `starts_at`/`label` were built
from UTC moments (14:00 UTC); the model reads the hour straight out
of them. Grounding cannot catch it: "2" grounds against the 14:00
(2 PM) slot label that IS in the tool result. Fix (commit 4): every
model-facing time is clinic-local — slot `starts_at` is the local ISO
with offset, `_appointment_view` converts to the clinic timezone
before formatting the label AND the ISO (`tools/appointments.py`).
Storage stays UTC; `_parse_starts_at` already accepts offset ISOs, so
booking from a local ISO works. Tests: `TestAppointmentViewLocalTime`
(view label "4:00 م" + ISO "16:00+03:00") and the slot-local
assertion in `TestFreeSlotsCoverTheWholeDay`.

### L8. Focus line didn't say the appointment is BOOKED (MEDIUM)
Turn 3 ("تمام احجزها الساعة 5 اسمي أحمد محمد") — the patient was
confirming the booking turn 2 had just made. The model re-checked
free slots, found 17:00 gone (taken by its own booking) and replied
"الساعة ٥ ما ظهرت عندي ضمن الأوقات المتاحة" offering 4/6 PM. The
focus line said "المعاد اللي بنتكلم عنه:" — never that it is booked.
Fix (commit 4): confirmed appointments render as "المعاد المحجوز
والمؤكد:" (`turn.py`), plus a prompt rule: when a booked appointment
is in context and the patient confirms/asks about it, confirm it from
context and don't re-check slots — that hour won't show as available
precisely because it is booked. (Note: `pending_booking` WAS cleared
by the booking itself — turn 3's `get_free_slots` re-armed it; the
clearing code was correct.)
Tests: `test_focus_line_says_booked_and_confirmed`; the existing
history test updated to the new wording.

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

UPDATE 2026-12-05 ~09:30 EET: `main` has moved — the Base44 decoupling
landed as `28d96d6386` + `95b5871ce0` (plain Vite build, new backend
REST router with 37 routes). `agent-brain` is still based on
`3b9dd7ea` and has NOT been rebased; a rebase is needed before any
merge to main, and the decoupling's backend router changes may
conflict with this branch's backend files. The branch deploy above
serves the branch commit, not main.
