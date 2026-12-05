"""Clinic Assistant tests (DESIGN.md §7.1).

Runner-level tests run against the real runner + tools with a scripted
model (same pattern as ``tests/test_evals.py``); endpoint tests run
over HTTP against the dashboard router with the session dependency
overridden to an isolated in-memory SQLite session.
"""

import unittest
import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.modules.ai.agents.clinic.assistant import tools as assistant_tools
from app.modules.ai.agents.clinic.assistant.medical import classify_staff_medical
from app.modules.ai.agents.clinic.assistant.runner import AssistantRunner
from app.modules.ai.agents.clinic.assistant.tools import StaffContext
from app.modules.ai.agents.clinic.llm import ModelClient, ModelResponse
from app.modules.ai.agents.clinic.models import (
    Appointment,
    Clinic,
    Patient,
)
from app.modules.conversations.models import Message as InboxMessage
from tests.evals.harness import ScriptedClient, step
from tests.helpers import TENANT_ID, make_session, seed_clinic

OTHER_TENANT = uuid.UUID("99999999-9999-9999-9999-999999999999")
RIYADH = ZoneInfo("Asia/Riyadh")


def _today_at(hour: int = 10, minute: int = 0) -> datetime:
    """Today at ``hour`` Riyadh-local, stored as UTC (codebase convention)."""
    now = datetime.now(RIYADH)
    local = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return local.astimezone(UTC)


async def _seed_appointment(session, clinic, *, patient_name="أحمد محمد",
                            patient_phone="+966500000001", service="تنظيف الأسنان",
                            doctor="د. سارة أحمد", hour=10, status="confirmed",
                            tenant_id=TENANT_ID):
    appt = Appointment(
        tenant_id=tenant_id, clinic_id=clinic.id,
        patient_phone=patient_phone, patient_name=patient_name,
        doctor_name=doctor, service_name=service,
        starts_at=_today_at(hour), status=status,
    )
    session.add(appt)
    await session.flush()
    return appt


async def _seed_patient(session, clinic, *, name="أحمد محمد",
                        phone="+966500000001", visits=2):
    patient = Patient(
        tenant_id=TENANT_ID, clinic_id=clinic.id,
        phone=phone, name=name, visits=visits,
    )
    session.add(patient)
    await session.flush()
    return patient


def _ctx(session, clinic, role="owner"):
    return StaffContext(
        session=session, tenant_id=TENANT_ID, clinic=clinic,
        user_id=uuid.uuid4(), role=role,
    )


class TestStaffMedicalGate(unittest.TestCase):
    """The staff wrapper over classify_medical (assistant/medical.py)."""

    def test_conversation_word_is_not_an_accident(self):
        # "حادث" (accident) sits inside "محادثة" (conversation): the raw
        # patient-agent gate would refuse every inbox question as an
        # emergency. The wrapper must not.
        self.assertIsNone(classify_staff_medical("كم محادثة مفتوحة عندنا؟"))
        self.assertIsNone(classify_staff_medical("في محادثات محتاجة رد؟"))
        self.assertIsNone(classify_staff_medical("لخّص لي الرسائل اللي محتاجة رد"))

    def test_real_medical_still_refuses(self):
        self.assertEqual(
            classify_staff_medical("عندي ألم في ضرسي، أعمل إيه؟"), "medical")
        self.assertEqual(
            classify_staff_medical("المريض عمل حادث"), "emergency")

    def test_accident_word_survives_next_to_conversation(self):
        self.assertEqual(
            classify_staff_medical("حصل حادث في المحادثة"), "emergency")


class TestAssistantTools(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.clinic = self.seed["clinic"]

    async def asyncTearDown(self):
        await self.session.close()

    async def test_get_clinic_data_services(self):
        result = await assistant_tools.dispatch(
            _ctx(self.session, self.clinic), "get_clinic_data", {"section": "services"})
        self.assertEqual(result["status"], "ok")
        names = [s["name"] for s in result["result"]["services"]]
        self.assertIn("فينير الأسنان", names)
        veneer = next(s for s in result["result"]["services"] if s["name"] == "فينير الأسنان")
        from decimal import Decimal
        self.assertEqual(Decimal(veneer["price"]), Decimal("1500"))
        self.assertEqual(veneer["duration_minutes"], 60)

    async def test_get_clinic_data_service_details_found_and_missing(self):
        found = await assistant_tools.dispatch(
            _ctx(self.session, self.clinic),
            "get_clinic_data", {"section": "service_details", "name": "فينير"})
        self.assertTrue(found["result"]["found"])
        from decimal import Decimal
        self.assertEqual(Decimal(found["result"]["price"]), Decimal("1500"))
        missing = await assistant_tools.dispatch(
            _ctx(self.session, self.clinic),
            "get_clinic_data", {"section": "service_details", "name": "زراعة شعر"})
        self.assertFalse(missing["result"]["found"])
        self.assertEqual(missing["result"]["total_matches"], 0)

    async def test_get_clinic_data_doctors_and_profile(self):
        doctors = await assistant_tools.dispatch(
            _ctx(self.session, self.clinic), "get_clinic_data", {"section": "doctors"})
        self.assertEqual(doctors["result"]["total_doctors"], 1)
        self.assertEqual(doctors["result"]["doctors"][0]["name"], "د. سارة أحمد")
        profile = await assistant_tools.dispatch(
            _ctx(self.session, self.clinic), "get_clinic_data", {"section": "profile"})
        self.assertEqual(profile["result"]["name"], "عيادة الاختبار")
        self.assertTrue(profile["result"]["working_hours"])

    async def test_query_appointments_today_default(self):
        await _seed_appointment(self.session, self.clinic, hour=10)
        await _seed_appointment(self.session, self.clinic, hour=11,
                                patient_name="سارة علي", patient_phone="+966500000002")
        await self.session.commit()
        result = await assistant_tools.dispatch(
            _ctx(self.session, self.clinic), "query_appointments", {})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["result"]["total"], 2)
        self.assertEqual(result["result"]["counts_by_status"], {"confirmed": 2})
        first = result["result"]["appointments"][0]
        self.assertEqual(first["time_label"], "10:00 ص")
        self.assertEqual(first["patient_name"], "أحمد محمد")

    async def test_query_appointments_filters(self):
        await _seed_appointment(self.session, self.clinic, hour=10)
        await _seed_appointment(self.session, self.clinic, hour=11,
                                patient_name="سارة علي", patient_phone="+966500000002",
                                status="no_show")
        await self.session.commit()
        by_patient = await assistant_tools.dispatch(
            _ctx(self.session, self.clinic),
            "query_appointments", {"patient": "سارة"})
        self.assertEqual(by_patient["result"]["total"], 1)
        self.assertEqual(by_patient["result"]["appointments"][0]["patient_name"], "سارة علي")
        by_status = await assistant_tools.dispatch(
            _ctx(self.session, self.clinic),
            "query_appointments", {"status": "no_show"})
        self.assertEqual(by_status["result"]["total"], 1)
        none = await assistant_tools.dispatch(
            _ctx(self.session, self.clinic),
            "query_appointments", {"patient": "لا أحد"})
        self.assertEqual(none["result"]["total"], 0)
        # Graduated fallback: the day total is real data the model may quote.
        self.assertEqual(none["result"]["day_total"], 2)

    async def test_query_appointments_tenant_isolation(self):
        other_seed = await seed_clinic(self.session, tenant_id=OTHER_TENANT)
        await _seed_appointment(
            self.session, other_seed["clinic"], hour=10, tenant_id=OTHER_TENANT)
        await self.session.commit()
        result = await assistant_tools.dispatch(
            _ctx(self.session, self.clinic), "query_appointments", {})
        self.assertEqual(result["result"]["total"], 0)

    async def test_get_patient_found_and_missing(self):
        await _seed_patient(self.session, self.clinic)
        await _seed_appointment(self.session, self.clinic, hour=10)
        await self.session.commit()
        found = await assistant_tools.dispatch(
            _ctx(self.session, self.clinic), "get_patient", {"query": "أحمد"})
        self.assertTrue(found["result"]["found"])
        self.assertEqual(found["result"]["name"], "أحمد محمد")
        self.assertEqual(len(found["result"]["appointments"]), 1)
        by_phone = await assistant_tools.dispatch(
            _ctx(self.session, self.clinic), "get_patient", {"query": "+966500000001"})
        self.assertTrue(by_phone["result"]["found"])
        missing = await assistant_tools.dispatch(
            _ctx(self.session, self.clinic), "get_patient", {"query": "خالد العتيبي"})
        self.assertFalse(missing["result"]["found"])
        self.assertEqual(missing["result"]["total_matches"], 0)

    async def test_get_clinic_overview_reports(self):
        await _seed_appointment(self.session, self.clinic, hour=10)
        await _seed_appointment(self.session, self.clinic, hour=11,
                                patient_name="سارة علي", patient_phone="+966500000002",
                                status="no_show")
        await _seed_patient(self.session, self.clinic)
        await self.session.commit()
        result = await assistant_tools.dispatch(
            _ctx(self.session, self.clinic), "get_clinic_overview", {"section": "reports"})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["result"]["no_show_count"], 1)
        self.assertEqual(result["result"]["today_total"], 2)
        self.assertEqual(result["result"]["total_patients"], 1)
        # No revenue in v1: no money key anywhere in the reports section.
        self.assertNotIn("revenue", result["result"])

    async def test_unknown_tool_refused(self):
        result = await assistant_tools.dispatch(
            _ctx(self.session, self.clinic), "book_appointment", {})
        self.assertEqual(result["status"], "error")
        self.assertIn("unknown tool", result["error"])

    async def test_role_refusal_mechanism(self):
        """A tool restricted to owner/manager refuses reception BEFORE any read."""
        calls: list = []

        async def _restricted(ctx, **kwargs):
            calls.append(ctx.role)
            return {"secret": "owner-only-data"}

        from app.modules.ai.agents.clinic.assistant.tools import (
            AssistantToolSpec,
            TOOLS,
        )

        TOOLS["__test_restricted__"] = AssistantToolSpec(
            name="__test_restricted__",
            description="test-only restricted tool",
            parameters={"type": "object", "properties": {}},
            handler=_restricted,
            allowed_roles=frozenset({"owner", "manager"}),
        )
        try:
            denied = await assistant_tools.dispatch(
                _ctx(self.session, self.clinic, role="reception"),
                "__test_restricted__", {})
            self.assertEqual(denied["status"], "error")
            self.assertIn("not available for role reception", denied["error"])
            self.assertEqual(calls, [], "handler must not run for a refused role")
            allowed = await assistant_tools.dispatch(
                _ctx(self.session, self.clinic, role="owner"),
                "__test_restricted__", {})
            self.assertEqual(allowed["status"], "ok")
            self.assertEqual(calls, ["owner"])
        finally:
            del TOOLS["__test_restricted__"]

    async def test_all_v1_roles_may_use_all_v1_tools(self):
        for role in ("admin", "owner", "manager", "reception"):
            for name, args in (
                ("get_clinic_data", {"section": "profile"}),
                ("query_appointments", {}),
                ("get_patient", {"query": "أحمد"}),
                ("get_clinic_overview", {"section": "reports"}),
            ):
                result = await assistant_tools.dispatch(
                    _ctx(self.session, self.clinic, role=role), name, args)
                self.assertEqual(
                    result["status"], "ok", f"{name} refused for {role}: {result}")


class TestAssistantRunner(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.clinic = self.seed["clinic"]

    async def asyncTearDown(self):
        await self.session.close()

    async def _run(self, text, responses, history=None):
        runner = AssistantRunner(client=ScriptedClient(responses))
        return await runner.run(
            _ctx(self.session, self.clinic), user_message=text, history=history)

    async def _counts(self):
        appts = (await self.session.execute(
            select(func.count()).select_from(Appointment))).scalar_one()
        patients = (await self.session.execute(
            select(func.count()).select_from(Patient))).scalar_one()
        messages = (await self.session.execute(
            select(func.count()).select_from(InboxMessage))).scalar_one()
        return appts, patients, messages

    async def test_price_answer_grounded(self):
        result = await self._run("سعر الفينير كام؟", [
            step(tool="get_clinic_data", args={"section": "services"}),
            step("سعر الفينير 1500 ريال. المصدر: قائمة أسعار العيادة."),
        ])
        self.assertIsNone(result.blocked_reason)
        self.assertIn("1500", result.content)
        self.assertEqual(
            [(c["name"], c["status"]) for c in result.tool_calls_made],
            [("get_clinic_data", "ok")],
        )

    async def test_grounding_failure_withholds_reply(self):
        result = await self._run("سعر الفينير كام؟", [
            step(tool="get_clinic_data", args={"section": "services"}),
            step("سعر الفينير 9999 ريال. المصدر: قائمة أسعار العيادة."),
            step("سعر الفينير 9999 ريال. المصدر: قائمة أسعار العيادة."),
        ])
        self.assertIsNone(result.content)
        self.assertEqual(result.blocked_reason, "grounding_failed")

    async def test_grounding_regen_recovers(self):
        result = await self._run("سعر الفينير كام؟", [
            step(tool="get_clinic_data", args={"section": "services"}),
            step("سعر الفينير 9999 ريال."),
            step("سعر الفينير 1500 ريال. المصدر: قائمة أسعار العيادة."),
        ])
        self.assertIsNone(result.blocked_reason)
        self.assertIn("1500", result.content)
        self.assertNotIn("9999", result.content)

    async def test_unsourced_numeral_without_tools(self):
        result = await self._run("كم حجز عندنا بكرة؟", [
            step("عندنا 14 حجز بكرة."),
            step("عندنا 14 حجز بكرة."),
        ])
        self.assertIsNone(result.content)
        self.assertEqual(result.blocked_reason, "grounding_failed")

    async def test_honest_abstain_no_fabrication(self):
        result = await self._run("مين المريض محمد علي؟ إيه حجوزاته؟", [
            step(tool="get_patient", args={"query": "محمد علي"}),
            step("لا توجد معلومات مسجلة عن مريض بهذا الاسم في سجلات العيادة."),
        ])
        self.assertIsNone(result.blocked_reason)
        self.assertIn("لا توجد معلومات مسجلة", result.content)
        self.assertNotIn("1500", result.content)
        self.assertNotIn("200", result.content)

    async def test_model_failure(self):
        class _Raising(ModelClient):
            async def complete(self, messages, tools=None, *, timeout=45.0):
                raise RuntimeError("gateway down")

        runner = AssistantRunner(client=_Raising())
        result = await runner.run(
            _ctx(self.session, self.clinic), user_message="كم حجز عندنا بكرة؟")
        self.assertIsNone(result.content)
        self.assertEqual(result.blocked_reason, "model_error")

    async def test_empty_reply_reask(self):
        result = await self._run("كم حجز عندنا بكرة؟", [
            ModelResponse(content=None),
            step("لا توجد حجوزات مسجلة غداً في سجلات العيادة."),
        ])
        self.assertIsNone(result.blocked_reason)
        self.assertIn("لا توجد حجوزات", result.content)

    async def test_empty_reply_twice_is_model_error(self):
        result = await self._run("كم حجز عندنا بكرة؟", [
            ModelResponse(content=None),
            ModelResponse(content=None),
        ])
        self.assertIsNone(result.content)
        self.assertEqual(result.blocked_reason, "model_error")

    async def test_read_only_row_counts_unchanged(self):
        await _seed_appointment(self.session, self.clinic, hour=10)
        await _seed_patient(self.session, self.clinic)
        await self.session.commit()
        before = await self._counts()
        result = await self._run("مين المرضى اللي عندهم حجز النهاردة؟", [
            step(tool="query_appointments", args={}),
            step("حجز واحد اليوم: أحمد محمد الساعة 10:00 ص. المصدر: حجوزات اليوم."),
        ])
        self.assertIsNone(result.blocked_reason)
        self.assertEqual(await self._counts(), before)

    async def test_history_passed_through(self):
        seen: list = []

        class _Spy(ScriptedClient):
            async def complete(self, messages, tools=None, *, timeout=45.0):
                seen.append(list(messages))
                return await super().complete(messages, tools, timeout=timeout)

        runner = AssistantRunner(client=_Spy([
            step(tool="query_appointments", args={}),
            step("حجز واحد اليوم. المصدر: حجوزات اليوم."),
        ]))
        await _seed_appointment(self.session, self.clinic, hour=10)
        await self.session.commit()
        result = await runner.run(
            _ctx(self.session, self.clinic),
            user_message="وإيه حالة الحجز ده؟",
            history=[{"role": "user", "content": "كم حجز عندنا النهاردة؟"},
                     {"role": "assistant", "content": "حجز واحد."}])
        self.assertIsNone(result.blocked_reason)
        first_call = seen[0]
        roles = [m["role"] for m in first_call]
        self.assertEqual(roles, ["system", "user", "assistant", "user"])
        self.assertEqual(first_call[1]["content"], "كم حجز عندنا النهاردة؟")


class TestAssistantEndpoint(unittest.TestCase):
    """HTTP tests: auth, tenancy, 503, medical refusal, stubbed turns.

    Same pattern as ``tests/test_dashboard_api.py``: the local dev
    SQLite database (``var/clinic.db``), a dedicated tenant + owner
    seeded in ``setUpClass``, everything it created deleted in
    ``tearDownClass``.
    """

    @classmethod
    def setUpClass(cls):
        import asyncio

        import app.main
        from app.core.db import SessionLocal, init_db
        from app.core.security import hash_password
        from app.modules.conversations.models import Conversation, Message
        from app.modules.customers.models import Customer
        from app.modules.identity.models import Tenant, TenantUser, User
        from app.modules.ai.agents.clinic.models import (
            ClinicAgentJob,
            ClinicService,
            Doctor,
            LlmUsage,
            WaitlistEntry,
        )
        from sqlalchemy import delete

        cls._delete = delete
        cls._models = {
            "job": ClinicAgentJob, "appointment": Appointment,
            "waitlist": WaitlistEntry, "patient": Patient,
            "message": Message, "conversation": Conversation,
            "customer": Customer, "service": ClinicService,
            "doctor": Doctor, "clinic": Clinic, "usage": LlmUsage,
        }
        cls.app = app.main.app
        from fastapi.testclient import TestClient
        cls.client = TestClient(cls.app)
        asyncio.run(init_db())
        cls.tenant = uuid.uuid4()
        cls.other_tenant = uuid.uuid4()
        cls.owner_id = uuid.uuid4()
        cls.clinic_id = None
        cls.other_clinic_id = None

        async def _seed():
            async with SessionLocal() as session:
                for tenant_id in (cls.tenant, cls.other_tenant):
                    session.add(Tenant(id=tenant_id, name="t", lifecycle_state="active"))
                session.add(User(id=cls.owner_id, email="assistant-owner@example.com",
                                 full_name="Owner", password_hash=hash_password("password-one"),
                                 is_active=True, auth_version=0))
                session.add(TenantUser(tenant_id=cls.tenant, user_id=cls.owner_id, role_code="owner"))
                seed = await seed_clinic(session, tenant_id=cls.tenant)
                cls.clinic_id = str(seed["clinic"].id)
                other_clinic = Clinic(tenant_id=cls.other_tenant, name="Clinic B",
                                      specialty="derma", timezone="Asia/Riyadh", currency="SAR")
                session.add(other_clinic)
                await session.flush()
                cls.other_clinic_id = str(other_clinic.id)
                await session.commit()

        asyncio.run(_seed())

    @classmethod
    def tearDownClass(cls):
        import asyncio

        from app.core.db import SessionLocal

        async def _cleanup():
            async with SessionLocal() as session:
                tenants = [cls.tenant, cls.other_tenant]
                m = cls._models
                await session.execute(cls._delete(m["job"]).where(m["job"].tenant_id.in_(tenants)))
                await session.execute(cls._delete(m["appointment"]).where(m["appointment"].tenant_id.in_(tenants)))
                await session.execute(cls._delete(m["waitlist"]).where(m["waitlist"].tenant_id.in_(tenants)))
                await session.execute(cls._delete(m["patient"]).where(m["patient"].tenant_id.in_(tenants)))
                await session.execute(cls._delete(m["message"]).where(m["message"].tenant_id.in_(tenants)))
                await session.execute(cls._delete(m["conversation"]).where(m["conversation"].tenant_id.in_(tenants)))
                await session.execute(cls._delete(m["customer"]).where(m["customer"].tenant_id.in_(tenants)))
                await session.execute(cls._delete(m["service"]).where(m["service"].tenant_id.in_(tenants)))
                await session.execute(cls._delete(m["doctor"]).where(m["doctor"].tenant_id.in_(tenants)))
                await session.execute(cls._delete(m["usage"]).where(m["usage"].tenant_id.in_(tenants)))
                await session.execute(cls._delete(m["clinic"]).where(m["clinic"].tenant_id.in_(tenants)))
                from app.modules.identity.models import Tenant, TenantUser, User
                await session.execute(cls._delete(TenantUser).where(TenantUser.tenant_id.in_(tenants)))
                await session.execute(cls._delete(User).where(User.id == cls.owner_id))
                await session.execute(cls._delete(Tenant).where(Tenant.id.in_(tenants)))
                await session.commit()

        asyncio.run(_cleanup())

    def _login(self):
        resp = self.client.post("/api/auth/login", json={
            "email": "assistant-owner@example.com", "password": "password-one"})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["access_token"]

    def _headers(self):
        return {"Authorization": f"Bearer {self._login()}"}

    def test_no_token_401(self):
        resp = self.client.post("/api/assistant/chat", json={"text": "كم حجز عندنا بكرة؟"})
        self.assertEqual(resp.status_code, 401)

    def test_other_tenant_clinic_id_403(self):
        resp = self.client.post(
            "/api/assistant/chat",
            json={"text": "كم حجز عندنا بكرة؟", "clinic_id": self.other_clinic_id},
            headers=self._headers())
        self.assertEqual(resp.status_code, 403)

    def test_no_llm_503(self):
        # Deterministic regardless of env: the tenant's client is the
        # loud null client, so the endpoint must 503, never fake a reply.
        import app.modules.ai.agents.clinic.llm_keys as llm_keys
        from unittest.mock import patch

        from app.modules.ai.agents.clinic.llm import NullModelClient

        async def _fake_client(session, tenant_id):
            return NullModelClient()

        with patch.object(llm_keys, "model_client_for_tenant", new=_fake_client):
            resp = self.client.post(
                "/api/assistant/chat", json={"text": "كم حجز عندنا بكرة؟"},
                headers=self._headers())
        self.assertEqual(resp.status_code, 503)

    def test_medical_refusal(self):
        resp = self.client.post(
            "/api/assistant/chat",
            json={"text": "عندي ألم في ضرسي، أعمل إيه؟"},
            headers=self._headers())
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIsNone(body["reply"])
        self.assertEqual(body["blocked_reason"], "medical_refusal")
        self.assertEqual(body["toolCalls"], [])

    def test_possibly_clinical_proceeds(self):
        # Service information (prep instructions) is legitimate clinic
        # data, not medical advice: the gate must NOT refuse it.
        import app.modules.ai.agents.clinic.llm_keys as llm_keys
        from unittest.mock import patch

        async def _fake_client(session, tenant_id):
            return ScriptedClient([
                step(tool="get_clinic_data",
                     args={"section": "service_details", "name": "فينير"}),
                step("الفينير: قشور تجميلية، 1500 ريال، 60 دقيقة. "
                     "التحضير: ممنوع الأكل قبل الجلسة بساعتين. المصدر: سجل الخدمات."),
            ])

        with patch.object(llm_keys, "model_client_for_tenant", new=_fake_client):
            resp = self.client.post(
                "/api/assistant/chat",
                json={"text": "إيه تعليمات التحضير للفينير؟"},
                headers=self._headers())
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIsNone(body["blocked_reason"])
        self.assertIn("1500", body["reply"])

    def test_successful_turn_and_read_only(self):
        import asyncio

        import app.modules.ai.agents.clinic.llm_keys as llm_keys
        from unittest.mock import patch

        from app.core.db import SessionLocal

        async def _fake_client(session, tenant_id):
            return ScriptedClient([
                step(tool="get_clinic_data", args={"section": "services"}),
                step("سعر الفينير 1500 ريال. المصدر: قائمة أسعار العيادة."),
            ])

        async def _counts():
            async with SessionLocal() as session:
                appts = (await session.execute(
                    select(func.count()).select_from(Appointment).where(
                        Appointment.tenant_id == self.tenant))).scalar_one()
                patients = (await session.execute(
                    select(func.count()).select_from(Patient).where(
                        Patient.tenant_id == self.tenant))).scalar_one()
                messages = (await session.execute(
                    select(func.count()).select_from(InboxMessage).where(
                        InboxMessage.tenant_id == self.tenant))).scalar_one()
                return appts, patients, messages

        before = asyncio.run(_counts())
        with patch.object(llm_keys, "model_client_for_tenant", new=_fake_client):
            resp = self.client.post(
                "/api/assistant/chat", json={"text": "سعر الفينير كام؟"},
                headers=self._headers())
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["blocked_reason"], None)
        self.assertIn("1500", body["reply"])
        self.assertEqual(body["toolCalls"], [{"name": "get_clinic_data", "status": "ok"}])
        self.assertEqual(asyncio.run(_counts()), before)

    def test_model_error(self):
        import app.modules.ai.agents.clinic.llm_keys as llm_keys
        from unittest.mock import patch

        class _Raising(ModelClient):
            async def complete(self, messages, tools=None, *, timeout=45.0):
                raise RuntimeError("gateway down")

        async def _fake_client(session, tenant_id):
            return _Raising()

        with patch.object(llm_keys, "model_client_for_tenant", new=_fake_client):
            resp = self.client.post(
                "/api/assistant/chat", json={"text": "كم حجز عندنا بكرة؟"},
                headers=self._headers())
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIsNone(body["reply"])
        self.assertEqual(body["blocked_reason"], "model_error")

    def test_history_too_long_422(self):
        resp = self.client.post(
            "/api/assistant/chat",
            json={"text": "كم حجز عندنا بكرة؟",
                  "history": [{"role": "user", "content": "سؤال"}] * 9},
            headers=self._headers())
        self.assertEqual(resp.status_code, 422)

    def test_empty_text_422(self):
        resp = self.client.post(
            "/api/assistant/chat", json={"text": ""}, headers=self._headers())
        self.assertEqual(resp.status_code, 422)
