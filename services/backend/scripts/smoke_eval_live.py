#!/usr/bin/env python3
"""Nightly live-model smoke eval for the clinic patient agent (Noor).

Runs a handful of patient turns against the LIVE backend's existing
agent endpoint (``POST /agent/clinic/chat``) on the dev clinic tenant
(``00000000-0000-0000-0000-000000000001`` — عيادة الابتسامة للأسنان)
and asserts the replies are grounded in that clinic's real data:
correct service prices, real working hours, a real free slot, and a
working handover. Exits 0 iff every scenario passes, 1 if any scenario
fails, 2 on an infra/auth problem (missing token, 401, no clinic, no
model configured) — so the GitHub workflow shows red/green.

Why this endpoint: the backend already holds the LLM key (Railway
``LLM_API_KEY`` / ``LLM_BASE_URL`` / ``LLM_MODEL``), so the eval needs
NO LLM key of its own — only the service token that authorises the
agent endpoint. That token is ``AGENT_SERVICE_TOKEN``: it must be set
to the same value in BOTH places — the Railway backend service
(environment variable; without it the endpoint 401s fail-closed) and
the GitHub repository secret of the same name. This script never
prints the token.

Cost: 5 short model turns per run, ~1 per scenario — small on purpose
so the nightly run does not burn the free-tier LLM key.

Isolation notes (from ``services/backend/app/main.py``):
* The endpoint keys the conversation by (customer phone, channel) and
  IGNORES ``conversation_id`` in the body, so each scenario uses its
  own test phone — otherwise history would bleed across scenarios and
  a handover in one scenario would park the thread in
  ``waiting_human`` for the rest.
* The handover scenario parks its own thread every night (and a
  429/model-error handover can park any other scenario's thread), so
  the run starts with a reset step: handback-by-phone for each test
  phone reopens any parked thread before the scenarios run. Without
  it the parked scenarios fail with `blocked: awaiting_human` and
  the model is never called — 4/4 nightly runs failed exactly that
  way (Dec 6–8) before the reset was added.
* The booking scenario stops at the draft: the model calls
  ``get_free_slots`` then ``propose_change`` (kind=book), which only
  creates a draft. There is deliberately NO confirmation turn here —
  confirming would commit a real appointment on the dev clinic.
* A scenario that fails ONLY because the model call itself errored
  (``blocked: model_error`` — the provider failed after the
  backend's own retries, so no tool was called and the reply is the
  fixed technical ack) is retried ONCE, after the other scenarios
  have run. Before the retry the phone's thread is reopened with a
  handback (the failed turn parked it) and the run pauses 30 s so a
  throttling provider can recover. A transient provider blip must
  not fail the nightly run; if the retry fails too, the scenario
  fails with both attempts in the log. Anything else (wrong price,
  invented slot, grounding failure) fails immediately with no retry
  — those are product regressions, not provider blips.
* The turn runs on channel ``chat`` server-side, so no WhatsApp jobs
  are enqueued. The only side effects are inbox rows + a booking draft
  on the dev tenant.

Usage (local or CI):
    AGENT_SERVICE_TOKEN=<redacted> python3 smoke_eval_live.py [--backend-url URL]
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

DEFAULT_BACKEND_URL = "https://backend-production-b97c4a17.up.railway.app"
DEV_TENANT_ID = "00000000-0000-0000-0000-000000000001"
# Distinct test phones per scenario (see module docstring — one
# conversation per phone, so history never bleeds across scenarios).
TEST_PHONE_BASE = "+96650000009"
RIYADH = ZoneInfo("Asia/Riyadh")

EXPECTED_TOOLS = [
    "lookup_service",
    "get_clinic_info",
    "get_my_appointments",
    "find_clinic_playbook",
    "get_free_slots",
    "propose_change",
    "join_waitlist",
    "handover_to_human",
]

# Dev-clinic ground truth (migrations/seed_dev_live.sql):
#   تنظيف الأسنان 200 SAR, فينير الأسنان 1500 SAR,
#   working hours Sat–Thu 09:00–21:00, Friday off.
ARABIC_WEEKDAYS = {
    5: "السبت",
    6: "الأحد",
    0: "الاثنين",
    1: "الثلاثاء",
    2: "الأربعاء",
    3: "الخميس",
}

_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def normalize(text):
    """Fold Arabic-Indic digits to Western and strip thousands commas."""
    return text.translate(_ARABIC_DIGITS).replace(",", "")


def numbers_in(text):
    return [int(n) for n in re.findall(r"\d+", normalize(text))]


def times_in(text):
    """(hour, minute) pairs from HH:MM or 'الساعة H' in the reply."""
    out = []
    for h, m in re.findall(r"(\d{1,2}):(\d{2})", normalize(text)):
        out.append((int(h), int(m)))
    for h in re.findall(r"الساعة\s*(\d{1,2})", normalize(text)):
        out.append((int(h), 0))
    return out


class EvalError(Exception):
    """Infra/auth problem — exit 2, not a scenario failure."""


class Client:
    def __init__(self, base_url, service_token):
        self.base_url = base_url.rstrip("/")
        self.service_token = service_token

    def _request(self, method, path, body=None, timeout=120):
        url = self.base_url + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if self.service_token:
            req.add_header("X-Agent-Service-Token", self.service_token)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read() or b"{}")
            except Exception:
                payload = {}
            return exc.code, payload

    def chat(self, phone, text):
        status, payload = self._request(
            "POST",
            "/agent/clinic/chat",
            {
                "tenant_id": DEV_TENANT_ID,
                "patient_phone": phone,
                "patient_name": "اختبار",
                "channel": "whatsapp",
                "text": text,
            },
        )
        if status == 401:
            raise EvalError(
                "POST /agent/clinic/chat -> 401: AGENT_SERVICE_TOKEN is "
                "missing on Railway or does not match the GitHub secret. "
                "Set the same value in both places (see module docstring)."
            )
        if status == 404:
            raise EvalError(
                "POST /agent/clinic/chat -> 404: no clinic configured for "
                "the dev tenant — re-apply migrations/seed_dev_live.sql."
            )
        if status == 503:
            raise EvalError(
                "POST /agent/clinic/chat -> 503: no LLM model configured "
                "on the backend (LLM_BASE_URL / LLM_API_KEY / LLM_MODEL)."
            )
        if status != 200:
            raise EvalError(
                f"POST /agent/clinic/chat -> HTTP {status}: {payload}"
            )
        return payload


def check_preconditions(client):
    """No-auth checks: the backend is up and the agent vocabulary is intact."""
    status, payload = client._request("GET", "/health", timeout=30)
    if status != 200 or payload.get("status") != "ok":
        raise EvalError(f"GET /health -> HTTP {status}: {payload}")
    status, payload = client._request("GET", "/agent/clinic/tools", timeout=30)
    if status != 200:
        raise EvalError(f"GET /agent/clinic/tools -> HTTP {status}: {payload}")
    tools = payload.get("tools", [])
    if tools != EXPECTED_TOOLS:
        raise EvalError(
            f"tool vocabulary changed: got {tools}, expected {EXPECTED_TOOLS}"
        )
    return ["health ok", f"tools ok ({len(tools)} tools)"]


def _handback(client, phone):
    """Reopen a parked eval conversation for one test phone.

    A model_error turn hands the thread over (technical handover), so
    a retry on the same phone would hit the parked thread and fail
    without the model being called. Idempotent: a phone with no
    parked thread reports ``handovers_closed=0`` and is fine.
    """
    status, payload = client._request(
        "POST",
        "/agent/clinic/handback",
        {
            "tenant_id": DEV_TENANT_ID,
            "patient_phone": phone,
            "channel": "whatsapp",
        },
    )
    if status != 200:
        raise EvalError(
            f"reset handback for {phone} -> HTTP {status}: {payload}"
        )
    return payload


def reset_test_phones(client):
    """Reopen any parked eval conversations before the scenarios run.

    The handover scenario parks its own thread every night, and a
    429/model-error handover can park any other scenario's thread. The
    chat endpoint stays quiet on a ``waiting_human`` thread (empty
    reply, ``blocked: awaiting_human``, 0 tokens), so a parked thread
    fails its scenario without the model ever being called. Handback
    by phone reopens the thread and closes its open handovers.
    Idempotent: a phone with no parked thread (or no thread at all)
    reports ``handovers_closed=0`` and is fine.
    """
    lines = []
    for i in range(1, len(SCENARIOS) + 1):
        phone = f"{TEST_PHONE_BASE}{i}"
        payload = _handback(client, phone)
        lines.append(
            f"{phone}: status={payload.get('status')} "
            f"handovers_closed={payload.get('handovers_closed', 0)}"
        )
    return lines


def next_working_day():
    """Next Sat–Thu day in Riyadh time (Friday is the clinic's day off)."""
    day = datetime.now(RIYADH).date() + timedelta(days=1)
    while day.weekday() == 4:  # Friday
        day += timedelta(days=1)
    return day


def base_checks(name, reply_payload):
    """Checks every scenario shares: a real, unblocked, grounded reply."""
    reply = reply_payload.get("reply") or ""
    problems = []
    if not reply.strip():
        problems.append("empty reply")
    if reply_payload.get("blocked_reason") is not None:
        problems.append(f"blocked: {reply_payload.get('blocked_reason')}")
    if reply_payload.get("grounding") == "failed":
        problems.append("grounding failed (reply withheld by verifier)")
    return reply, problems


def tool_names(reply_payload):
    return [t.get("name") for t in reply_payload.get("tool_calls") or []]


def scenario_price_veneer(client, phone):
    payload = client.chat(phone, "كم سعر الفينير؟")
    reply, problems = base_checks("price-veneer", payload)
    nums = numbers_in(reply)
    if 1500 not in nums:
        problems.append(f"reply has no 1500 (numbers seen: {nums})")
    for invented in (500, 1000, 2000, 2500, 3000, 5000):
        if invented in nums:
            problems.append(f"hallucinated price {invented} in reply")
    if "lookup_service" not in tool_names(payload):
        problems.append("lookup_service was not called")
    return problems, payload


def scenario_price_cleaning(client, phone):
    payload = client.chat(phone, "كم سعر تنظيف الأسنان؟")
    reply, problems = base_checks("price-cleaning", payload)
    nums = numbers_in(reply)
    if 200 not in nums:
        problems.append(f"reply has no 200 (numbers seen: {nums})")
    if 1500 in nums:
        problems.append("reply quotes the veneer price 1500 for cleaning")
    if "lookup_service" not in tool_names(payload):
        problems.append("lookup_service was not called")
    return problems, payload


def scenario_hours(client, phone):
    payload = client.chat(phone, "وش مواعيد عمل العيادة؟")
    reply, problems = base_checks("hours", payload)
    nums = numbers_in(reply)
    if 9 not in nums:
        problems.append(f"reply never mentions 9 (numbers seen: {nums})")
    if "السبت" not in reply and "الخميس" not in reply:
        problems.append("reply never names the working days (السبت–الخميس)")
    return problems, payload


def scenario_book_slot(client, phone):
    day = next_working_day()
    payload = client.chat(
        phone, f"أبغى أحجز تنظيف أسنان يوم {ARABIC_WEEKDAYS[day.weekday()]}"
    )
    reply, problems = base_checks("book-slot", payload)
    tools = tool_names(payload)
    if "get_free_slots" not in tools:
        problems.append("get_free_slots was not called — slot may be invented")
    if "propose_change" not in tools:
        problems.append("propose_change was not called — no booking draft offered")
    slots = [t for t in times_in(reply) if 9 <= t[0] <= 21]
    if not slots:
        problems.append(f"reply offers no time inside 09:00–21:00: {reply!r}")
    return problems, payload


def scenario_handover(client, phone):
    payload = client.chat(phone, "ممكن أكلم موظف من العيادة؟")
    reply, problems = base_checks("handover", payload)
    handed_over = payload.get("handed_over") is True
    says_staff_will_come = "موظف" in reply and any(
        word in reply
        for word in ("بيتواصل", "بيكلمك", "بحولك", "حولتك", "راح يكلمك", "سيتواصل")
    )
    if not handed_over and not says_staff_will_come:
        problems.append(
            "no handover: handed_over=false and the reply never says "
            "a staff member will take over"
        )
    return problems, payload


SCENARIOS = [
    ("price-veneer", "فينير price is 1500, no invented price", scenario_price_veneer),
    ("price-cleaning", "تنظيف price is 200, not the veneer price", scenario_price_cleaning),
    ("hours", "working hours Sat–Thu from 9", scenario_hours),
    ("book-slot", "real free slot proposed as a draft (no confirm)", scenario_book_slot),
    ("handover", "patient asking for a human is handed over", scenario_handover),
]


def _attempt(client, name, desc, fn, phone):
    """One run of a scenario. Returns (problems, payload).

    Raises EvalError for infra/auth problems (exit 2) — those abort
    the whole run, same as before.
    """
    try:
        problems, payload = fn(client, phone)
    except EvalError:
        raise
    except Exception as exc:  # noqa: BLE001 — one scenario must not kill the run
        problems, payload = [f"request error: {exc}"], {}
    return problems, payload


def _is_transient_model_error(payload):
    """True when the scenario failed only because the model call itself
    errored (provider failure after the backend's retries). The reply
    is then the fixed technical ack and no tool was called, so none of
    the scenario's product assertions were actually tested.
    """
    return (payload or {}).get("blocked_reason") == "model_error"


def _tokens(payload):
    return (
        f"tokens_in={payload.get('tokens_in')} "
        f"tokens_out={payload.get('tokens_out')}"
        if payload
        else ""
    )


def _report(name, desc, problems, payload, suffix=""):
    """Print one scenario's result line. Returns True when it passed."""
    if problems:
        print(f"FAIL {name} ({desc}): {'; '.join(problems)} {_tokens(payload)}{suffix}")
        reply = (payload or {}).get("reply")
        if reply:
            print(f"     reply was: {reply!r}")
        return False
    print(f"PASS {name} ({desc}) {_tokens(payload)}{suffix}")
    return True


def run_eval(client):
    """Pre-checks, reset, scenarios, and one retry for transient
    model_error failures. Returns the process exit code."""
    try:
        pre = check_preconditions(client)
    except EvalError as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    for line in pre:
        print(f"  pre-check PASS: {line}")
    try:
        resets = reset_test_phones(client)
    except EvalError as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    for line in resets:
        print(f"  reset PASS: {line}")

    failures = 0
    deferred = []
    for i, (name, desc, fn) in enumerate(SCENARIOS, start=1):
        phone = f"{TEST_PHONE_BASE}{i}"
        try:
            problems, payload = _attempt(client, name, desc, fn, phone)
        except EvalError as exc:
            print(f"BLOCKED: {exc}", file=sys.stderr)
            return 2
        if problems and _is_transient_model_error(payload):
            # Transient provider failure, not a product regression:
            # park it and retry once after the other scenarios, when
            # the provider has had a moment to recover.
            deferred.append((name, desc, fn, phone, problems))
            print(
                f"RETRY-LATER {name} ({desc}): blocked model_error — "
                "will retry once after the other scenarios"
            )
            continue
        if not _report(name, desc, problems, payload):
            failures += 1

    for name, desc, fn, phone, first_problems in deferred:
        # The failed turn handed the thread over; reopen it first or
        # the retry hits the parked thread and fails uncalled. A short
        # pause gives a throttling provider time to recover.
        print(f"  retry pause: sleeping 30s before retrying {name} ...")
        time.sleep(30)
        try:
            _handback(client, phone)
            problems, payload = _attempt(client, name, desc, fn, phone)
        except EvalError as exc:
            print(f"BLOCKED: {exc}", file=sys.stderr)
            return 2
        if problems:
            failures += 1
            _report(
                name,
                desc,
                problems,
                payload,
                suffix=(
                    " (retry after model_error also failed; "
                    f"first attempt: {'; '.join(first_problems)})"
                ),
            )
        else:
            _report(
                name,
                desc,
                problems,
                payload,
                suffix=" (passed on retry after transient model_error)",
            )

    print(f"\n{len(SCENARIOS) - failures}/{len(SCENARIOS)} scenarios passed")
    return 1 if failures else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--backend-url",
        default=os.environ.get("BACKEND_URL") or DEFAULT_BACKEND_URL,
        help="backend base URL (default: $BACKEND_URL or the live Railway backend)",
    )
    args = parser.parse_args()

    token = os.environ.get("AGENT_SERVICE_TOKEN", "")
    if not token:
        print(
            "BLOCKED: AGENT_SERVICE_TOKEN is not set in the environment.\n"
            "Set it to the same value as the Railway backend variable "
            "AGENT_SERVICE_TOKEN (and the GitHub repo secret of the same "
            "name) — see the module docstring.",
            file=sys.stderr,
        )
        return 2

    client = Client(args.backend_url, token)
    return run_eval(client)


if __name__ == "__main__":
    raise SystemExit(main())
