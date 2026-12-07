"""Agent-thinking trace tests — storage, API tenancy, and one simulated turn.

Nothing here hits the network: the simulated turn runs the real
``SimpleRunner`` over a fake model client (same pattern as
``test_latency_timings.FakeClient``), and the API tests run over HTTP
against the local dev SQLite database (``var/clinic.db``), like
``test_security_auth`` — two tenants, then everything deleted.
"""

import asyncio
import unittest
import uuid
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import delete, select

import app.main
from app.core.db import SessionLocal, init_db
from app.core.security import create_access_token, hash_password
from app.modules.ai.agents.clinic.llm import ModelResponse, ToolCall
from app.modules.ai.agents.clinic.models import AgentTrace, Clinic
from app.modules.ai.agents.clinic.runner import AgentRunResult, SimpleRunner
from app.modules.ai.agents.clinic.trace import (
    mask_phone,
    purge_old_traces,
    sanitize_transcript,
)
from app.modules.ai.agents.clinic.turn import TurnInput, run_clinic_turn
from app.modules.identity.models import Tenant, TenantUser, User
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    seed_clinic,
)


def _input(**overrides):
    kwargs = {
        "tenant_id": TENANT_ID,
        "conversation_id": CONVERSATION_ID,
        "agent_id": AGENT_ID,
        "patient_phone": PATIENT_PHONE,
        "patient_name": "مريض الاختبار",
        "body": "بكام تنظيف الأسنان؟",
        "content_type": "text",
        "channel": "whatsapp",
    }
    kwargs.update(overrides)
    return TurnInput(**kwargs)


class FakeRunner:
    """Stand-in for SimpleRunner: returns a canned result, records calls."""

    client = None
    last_transcript = []

    def __init__(self, result: AgentRunResult):
        self._result = result
        self.calls = 0

    async def run(self, session, tenant_id, **kwargs):
        self.calls += 1
        return self._result


class FakeClient:
    """Model client returning one tool round, then a draft (latency-test pattern)."""

    model = "test/fake-model-1"

    def __init__(self, *, tool_rounds: int = 1):
        self.tool_rounds = tool_rounds
        self.calls = 0

    async def complete(self, messages, tools=None, *, timeout=45.0):
        self.calls += 1
        if self.calls <= self.tool_rounds and tools:
            return ModelResponse(
                content=None,
                tool_calls=[
                    ToolCall(
                        id=f"call-{self.calls}",
                        name="lookup_service",
                        arguments={"query": "تنظيف"},
                    )
                ],
                usage={"prompt_tokens": 100, "completion_tokens": 20},
            )
        return ModelResponse(
            content="تنظيف الأسنان بـ 200 ريال",
            usage={"prompt_tokens": 120, "completion_tokens": 15},
        )


async def _traces(session, tenant_id=TENANT_ID):
    return (await session.execute(
        select(AgentTrace).where(AgentTrace.tenant_id == tenant_id)
    )).scalars().all()


class TestTraceStorage(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)

    async def asyncTearDown(self):
        await self.session.close()

    async def test_turn_stores_full_trace(self):
        runner = FakeRunner(
            AgentRunResult(
                content="تنظيف الأسنان بـ 200 ريال",
                tool_calls_made=[
                    {
                        "name": "lookup_service",
                        "arguments": {"query": "تنظيف"},
                        "status": "ok",
                        "result": {
                            "total_matches": 1,
                            "services": [
                                {"service_id": "x", "name": "تنظيف الأسنان", "price": "200"}
                            ],
                        },
                    }
                ],
                shown_service_ids=["x"],
                tokens_in=100,
                tokens_out=15,
                run_id=uuid.uuid4(),
                transcript=[
                    {"role": "system", "content": "أنت موظف استقبال عيادة «عيادة الاختبار»."},
                    {"role": "user", "content": "بكام تنظيف الأسنان؟"},
                ],
            )
        )
        outcome = await run_clinic_turn(self.session, _input(), runner=runner)
        self.assertEqual(outcome.reply, "تنظيف الأسنان بـ 200 ريال")
        rows = await _traces(self.session)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.outcome, "replied")
        self.assertEqual(row.patient_phone, PATIENT_PHONE)
        self.assertEqual(row.channel, "whatsapp")
        self.assertEqual(row.tokens_in, 100)
        self.assertEqual(row.tokens_out, 15)
        # The exact system prompt the model was sent.
        self.assertEqual(row.transcript[0]["role"], "system")
        self.assertIn("عيادة الاختبار", row.transcript[0]["content"])
        self.assertEqual(row.transcript[1]["content"], "بكام تنظيف الأسنان؟")
        # The tool call WITH its arguments, and its result.
        self.assertEqual(row.tool_calls[0]["name"], "lookup_service")
        self.assertEqual(row.tool_calls[0]["arguments"], {"query": "تنظيف"})
        self.assertEqual(row.tool_calls[0]["status"], "ok")
        # The verdicts: grounding ok, verifier passed, no medical gate.
        self.assertEqual(row.decisions["grounding"], "ok")
        self.assertEqual(row.decisions["verifier"], "passed")
        self.assertEqual(row.decisions["medical_gate"], "none")
        self.assertIn("total_s", row.timings)
        self.assertGreaterEqual(row.timings["total_s"], 0.0)
        self.assertEqual(row.reply, "تنظيف الأسنان بـ 200 ريال")

    async def test_medical_gate_turn_stores_trace_without_model_reply(self):
        # A medical question hands over before any real model turn; the
        # patient gets the fixed handover ack (decision 8.4) — but the
        # trace still records the gate.
        from app.modules.ai.agents.clinic.handover_reply import HANDOVER_ACK_TEXT

        runner = FakeRunner(AgentRunResult(content="ألف سلامة عليك"))
        outcome = await run_clinic_turn(
            self.session,
            _input(body="عندي ألم شديد في الضرس، آخد إيه؟"),
            runner=runner,
        )
        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["medical"]["ar"]),
            outcome.reply,
        )
        self.assertEqual(outcome.handover_reason, "medical")
        rows = await _traces(self.session)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.outcome, "handed_over")
        self.assertIn(row.decisions["medical_gate"], ("medical", "possibly_clinical"))
        self.assertEqual(row.decisions["handover"]["reason"], "medical")

    async def test_simulated_turn_trace_is_complete_and_correct(self):
        """One simulated patient turn through the real runner, inspected.

        This is the verification the viewer exists for: the stored
        trace must contain the prompt, the tool calls with arguments,
        the verifier verdict and the timings — all present and correct.
        """
        runner = SimpleRunner(client=FakeClient(tool_rounds=1))
        # The turn resolves its own client for the model id; hand it the
        # same fake so the trace's model id is the model that ran.
        outcome = await run_clinic_turn(
            self.session, _input(), runner=runner, model_client=runner.client
        )
        self.assertEqual(outcome.reply, "تنظيف الأسنان بـ 200 ريال")
        rows = await _traces(self.session)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        # Model id + tokens, from the runner's own usage.
        self.assertEqual(row.model, "test/fake-model-1")
        self.assertEqual(row.tokens_in, 220)
        self.assertEqual(row.tokens_out, 35)
        # Transcript: system prompt first (clinic name + grounding
        # rules), then context, history, the patient message, the
        # tool-call exchange and the draft rounds.
        roles = [m["role"] for m in row.transcript]
        self.assertEqual(roles[0], "system")
        self.assertIn("عيادة الاختبار", row.transcript[0]["content"])
        self.assertIn("user", roles)
        self.assertTrue(any(
            m["role"] == "user" and "بكام تنظيف الأسنان؟" in str(m["content"])
            for m in row.transcript
        ))
        self.assertTrue(any(m.get("tool_calls") for m in row.transcript))
        self.assertTrue(any(m["role"] == "tool" for m in row.transcript))
        # Tool calls: the prefetched search AND the model's own call
        # (served from cache) — both with arguments and results. The
        # viewer tells them apart: one real lookup, shown as two steps
        # with provenance flags, not two lookups.
        names = [c["name"] for c in row.tool_calls]
        self.assertIn("lookup_service", names)
        for call in row.tool_calls:
            self.assertIn("arguments", call)
            self.assertEqual(call["status"], "ok")
            self.assertIn("result", call)
        self.assertTrue(row.tool_calls[0].get("prefetched"))
        self.assertTrue(any(c.get("cached") for c in row.tool_calls))
        # Verdicts + timings.
        self.assertEqual(row.decisions["verifier"], "passed")
        self.assertEqual(row.decisions["grounding"], "ok")
        self.assertEqual(row.decisions["medical_gate"], "none")
        self.assertIn("total_s", row.timings)
        self.assertIn("runner", row.timings)
        self.assertEqual(len(row.timings["runner"]["model_calls"]), 2)
        self.assertGreaterEqual(row.timings["total_s"], 0.0)

    async def test_purge_old_traces(self):
        old = AgentTrace(
            tenant_id=TENANT_ID, patient_phone=PATIENT_PHONE, outcome="replied",
            created_at=datetime.now(UTC) - timedelta(days=40),
        )
        fresh = AgentTrace(
            tenant_id=TENANT_ID, patient_phone=PATIENT_PHONE, outcome="replied",
        )
        self.session.add_all([old, fresh])
        await self.session.commit()
        deleted = await purge_old_traces(
            self.session, tenant_id=TENANT_ID, retention_days=30
        )
        self.assertEqual(deleted, 1)
        await self.session.commit()
        rows = await _traces(self.session)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].id, fresh.id)

    def test_sanitize_redacts_image_urls_and_masks_phones(self):
        transcript = sanitize_transcript([
            {"role": "user", "content": [
                {"type": "text", "text": "بعت لي صورة."},
                {"type": "image_url", "image_url": {"url": "https://signed.example/x?token=secret"}},
            ]},
        ])
        self.assertEqual(
            transcript[0]["content"][1]["image_url"]["url"], "[image]"
        )
        self.assertEqual(transcript[0]["content"][0]["text"], "بعت لي صورة.")
        self.assertEqual(mask_phone("+966500000001"), "••••••0001")
        self.assertIsNone(mask_phone(None))


def _run(coro):
    return asyncio.run(coro)


class TestTraceApi(unittest.TestCase):
    """Read API: auth required, tenant-scoped, phone masked in lists."""

    @classmethod
    def setUpClass(cls):
        cls.app = app.main.app
        cls.client = TestClient(cls.app)
        _run(init_db())
        cls.tenant_a = uuid.uuid4()
        cls.tenant_b = uuid.uuid4()
        cls.owner_a_id = uuid.uuid4()
        cls.reception_a_id = uuid.uuid4()
        cls.owner_b_id = uuid.uuid4()

        async def _seed():
            async with SessionLocal() as session:
                for tenant_id in (cls.tenant_a, cls.tenant_b):
                    session.add(Tenant(id=tenant_id, name="t-trace", lifecycle_state="active"))
                session.add(User(id=cls.owner_a_id, email="trace-owner-a@example.com",
                                 full_name="Owner A", password_hash=hash_password("password-one"),
                                 is_active=True, auth_version=0))
                session.add(User(id=cls.reception_a_id, email="trace-reception-a@example.com",
                                 full_name="Reception A", password_hash=hash_password("password-two"),
                                 is_active=True, auth_version=0))
                session.add(User(id=cls.owner_b_id, email="trace-owner-b@example.com",
                                 full_name="Owner B", password_hash=hash_password("password-three"),
                                 is_active=True, auth_version=0))
                session.add(TenantUser(tenant_id=cls.tenant_a, user_id=cls.owner_a_id, role_code="owner"))
                session.add(TenantUser(tenant_id=cls.tenant_a, user_id=cls.reception_a_id, role_code="reception"))
                session.add(TenantUser(tenant_id=cls.tenant_b, user_id=cls.owner_b_id, role_code="owner"))
                clinic_a = Clinic(tenant_id=cls.tenant_a, name="Clinic A", specialty="dental",
                                  timezone="Asia/Riyadh", currency="SAR")
                clinic_b = Clinic(tenant_id=cls.tenant_b, name="Clinic B", specialty="derma",
                                  timezone="Asia/Riyadh", currency="SAR")
                session.add_all([clinic_a, clinic_b])
                await session.flush()
                cls.trace_a = AgentTrace(
                    tenant_id=cls.tenant_a, clinic_id=clinic_a.id,
                    conversation_id=uuid.uuid4(), patient_phone="+966500000001",
                    patient_name="مريض أ", channel="whatsapp", model="test/model",
                    tokens_in=10, tokens_out=5, outcome="replied",
                    transcript=[{"role": "system", "content": "prompt-a"},
                                {"role": "user", "content": "بكام؟"}],
                    tool_calls=[{"name": "lookup_service", "arguments": {"query": "تنظيف"},
                                 "status": "ok", "result": {}}],
                    decisions={"medical_gate": "none", "grounding": "ok", "verifier": "passed"},
                    timings={"total_s": 1.5}, reply="بـ 200 ريال",
                )
                cls.trace_b = AgentTrace(
                    tenant_id=cls.tenant_b, clinic_id=clinic_b.id,
                    conversation_id=uuid.uuid4(), patient_phone="+966500000002",
                    patient_name="مريض ب", channel="whatsapp", model="test/model",
                    tokens_in=10, tokens_out=5, outcome="handed_over",
                    transcript=[{"role": "system", "content": "prompt-b"}],
                    tool_calls=[], decisions={"medical_gate": "medical"},
                    timings={"total_s": 0.5}, reply=None,
                )
                session.add_all([cls.trace_a, cls.trace_b])
                await session.flush()
                cls.trace_a_id = str(cls.trace_a.id)
                cls.trace_b_id = str(cls.trace_b.id)
                await session.commit()

        _run(_seed())
        cls._owner_a = {"Authorization": f"Bearer {create_access_token(cls.owner_a_id, cls.tenant_a, role='owner')}"}
        cls._reception_a = {"Authorization": f"Bearer {create_access_token(cls.reception_a_id, cls.tenant_a, role='reception')}"}
        cls._owner_b = {"Authorization": f"Bearer {create_access_token(cls.owner_b_id, cls.tenant_b, role='owner')}"}

    @classmethod
    def tearDownClass(cls):
        async def _cleanup():
            async with SessionLocal() as session:
                tenants = [cls.tenant_a, cls.tenant_b]
                await session.execute(delete(AgentTrace).where(AgentTrace.tenant_id.in_(tenants)))
                await session.execute(delete(Clinic).where(Clinic.tenant_id.in_(tenants)))
                await session.execute(delete(TenantUser).where(TenantUser.tenant_id.in_(tenants)))
                await session.execute(delete(User).where(User.id.in_(
                    [cls.owner_a_id, cls.reception_a_id, cls.owner_b_id])))
                await session.execute(delete(Tenant).where(Tenant.id.in_(tenants)))
                await session.commit()

        _run(_cleanup())

    def test_list_requires_auth(self):
        self.assertEqual(self.client.get("/api/agent/traces").status_code, 401)

    def test_detail_requires_auth(self):
        self.assertEqual(
            self.client.get(f"/api/agent/traces/{self.trace_a_id}").status_code, 401)

    def test_list_is_tenant_scoped_and_masks_phone(self):
        res = self.client.get("/api/agent/traces", headers=self._owner_a)
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["total"], 1)
        self.assertEqual(len(body["traces"]), 1)
        item = body["traces"][0]
        self.assertEqual(item["id"], str(self.trace_a_id))
        self.assertEqual(item["patient_phone"], "••••••0001")
        self.assertNotIn("transcript", item)
        self.assertEqual(item["outcome"], "replied")
        self.assertEqual(item["verifier"], "passed")

    def test_reception_staff_can_read(self):
        res = self.client.get("/api/agent/traces", headers=self._reception_a)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["total"], 1)

    def test_other_tenant_list_sees_only_its_own(self):
        res = self.client.get("/api/agent/traces", headers=self._owner_b)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["total"], 1)
        self.assertEqual(res.json()["traces"][0]["id"], str(self.trace_b_id))

    def test_detail_returns_full_trace(self):
        res = self.client.get(
            f"/api/agent/traces/{self.trace_a_id}", headers=self._owner_a)
        self.assertEqual(res.status_code, 200)
        trace = res.json()["trace"]
        self.assertEqual(trace["patient_phone"], "+966500000001")
        self.assertEqual(trace["transcript"][0]["content"], "prompt-a")
        self.assertEqual(trace["tool_calls"][0]["name"], "lookup_service")
        self.assertEqual(trace["decisions"]["verifier"], "passed")
        self.assertEqual(trace["timings"]["total_s"], 1.5)
        self.assertEqual(trace["reply"], "بـ 200 ريال")

    def test_detail_of_other_tenant_trace_is_404(self):
        res = self.client.get(
            f"/api/agent/traces/{self.trace_b_id}", headers=self._owner_a)
        self.assertEqual(res.status_code, 404)

    def test_detail_of_unknown_id_is_404(self):
        res = self.client.get(
            f"/api/agent/traces/{uuid.uuid4()}", headers=self._owner_a)
        self.assertEqual(res.status_code, 404)

    def test_list_filters_by_outcome(self):
        res = self.client.get(
            "/api/agent/traces?outcome=handed_over", headers=self._owner_a)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["total"], 0)
        res = self.client.get(
            "/api/agent/traces?outcome=replied", headers=self._owner_a)
        self.assertEqual(res.json()["total"], 1)
