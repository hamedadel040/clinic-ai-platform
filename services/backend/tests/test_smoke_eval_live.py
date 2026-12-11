"""Tests for the nightly live-model smoke eval script.

The script is stdlib-only, so these tests load it directly from its
path and drive ``run_eval`` with a fake client that returns scripted
chat payloads — no backend, no LLM key, no network.

What is covered: the retry policy added after the 2026-12-11 nightly
run failed on a transient ``blocked: model_error`` in the book-slot
scenario (4/5 passed; the model call itself errored after the
backend's retries, so no tool was called and the reply was the fixed
technical ack). A scenario that fails ONLY on model_error is retried
once after the other scenarios, with a handback first; a real product
failure (wrong price, invented slot, grounding failure) is never
retried.
"""

import importlib.util
import unittest
from pathlib import Path
from unittest import mock

_SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "scripts"
    / "smoke_eval_live.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "smoke_eval_live_under_test", _SCRIPT
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


#: Fixed technical ack the backend sends when the model call fails.
TECHNICAL_ACK = (
    "في مشكلة تقنية بسيطة، فريق العيادة هيرد عليك قريب. "
    "وسيتواصل معك الفريق في بداية وقت العمل."
)


def _payload(reply, *, tools=(), blocked=None, handed_over=False):
    return {
        "reply": reply,
        "blocked_reason": blocked,
        "grounding": "ok",
        "tool_calls": [{"name": name} for name in tools],
        "tokens_in": 100,
        "tokens_out": 50,
        "handed_over": handed_over,
    }


def _model_error_payload():
    return {
        "reply": TECHNICAL_ACK,
        "blocked_reason": "model_error",
        "grounding": "ok",
        "tool_calls": [],
        "tokens_in": 0,
        "tokens_out": 0,
        "handed_over": False,
    }


#: Passing payload per test phone (scenario order in the script).
PASSING = {
    "1": _payload("سعر الفينير 1500 ريال", tools=("lookup_service",)),
    "2": _payload("سعر تنظيف الأسنان 200 ريال", tools=("lookup_service",)),
    "3": _payload("مواعيد العمل من السبت إلى الخميس من الساعة 9 صباحا"),
    "4": _payload(
        "متاح يوم السبت الساعة 10:00",
        tools=("get_free_slots", "propose_change"),
    ),
    "5": _payload("سيتواصل معك موظف من العيادة", handed_over=True),
}


class FakeClient:
    """Stand-in for the script's Client: scripted chat replies."""

    def __init__(self, module, replies):
        self._module = module
        # replies: {"4": [payload, payload]} — one entry per chat call.
        # A bare payload (not a list) means a single scripted reply.
        self._replies = {
            k: (list(v) if isinstance(v, list) else [v])
            for k, v in replies.items()
        }
        self.chat_calls = []
        self.handback_calls = []

    def _request(self, method, path, body=None, timeout=120):
        if path == "/health":
            return 200, {"status": "ok"}
        if path == "/agent/clinic/tools":
            return 200, {"tools": list(self._module.EXPECTED_TOOLS)}
        if path == "/agent/clinic/handback":
            self.handback_calls.append(body["patient_phone"])
            return 200, {"status": "ok", "handovers_closed": 1}
        raise AssertionError(f"unexpected request: {method} {path}")

    def chat(self, phone, text):
        self.chat_calls.append(phone)
        queue = self._replies.get(phone[-1])
        if not queue:
            raise AssertionError(f"no scripted reply left for {phone}")
        return queue.pop(0)


class TestSmokeEvalRetry(unittest.TestCase):
    def setUp(self):
        self.mod = _load_module()
        # The retry pauses 30 s in production; tests must not wait.
        self._sleep_patch = mock.patch("time.sleep", lambda s: None)
        self._sleep_patch.start()

    def tearDown(self):
        self._sleep_patch.stop()

    def _run(self, replies):
        client = FakeClient(self.mod, replies)
        code = self.mod.run_eval(client)
        return code, client

    def test_model_error_retried_once_and_passes(self):
        replies = dict(PASSING)
        replies["4"] = [_model_error_payload(), PASSING["4"]]
        code, client = self._run(replies)
        self.assertEqual(code, 0)
        # Book-slot phone chatted twice (fail + retry); the retry
        # reopened its parked thread with a handback first.
        self.assertEqual(client.chat_calls.count("+966500000094"), 2)
        self.assertEqual(client.handback_calls.count("+966500000094"), 2)

    def test_model_error_retried_once_and_still_fails(self):
        replies = dict(PASSING)
        replies["4"] = [_model_error_payload(), _model_error_payload()]
        code, client = self._run(replies)
        self.assertEqual(code, 1)
        self.assertEqual(client.chat_calls.count("+966500000094"), 2)

    def test_real_product_failure_is_not_retried(self):
        # Book-slot answered, but with no usable time and no tools
        # missing — a product failure, not a provider blip.
        bad = _payload(
            "ممكن تحجز في أي وقت يناسبك",
            tools=("get_free_slots", "propose_change"),
        )
        replies = dict(PASSING)
        replies["4"] = [bad]
        code, client = self._run(replies)
        self.assertEqual(code, 1)
        self.assertEqual(client.chat_calls.count("+966500000094"), 1)

    def test_all_pass_without_retry(self):
        code, client = self._run(dict(PASSING))
        self.assertEqual(code, 0)
        self.assertEqual(len(client.chat_calls), 5)


if __name__ == "__main__":
    unittest.main()
