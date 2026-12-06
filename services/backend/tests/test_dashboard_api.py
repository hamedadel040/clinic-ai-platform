"""Dashboard API tests — auth, tenancy (P0-1), clinics, appointments,
patients, staff, conversations, reports, jobs, agent config/simulator.

Runs against the local dev SQLite database (``var/clinic.db``), like
test_smoke.py: seeds two tenants + an admin, exercises the API over
HTTP, then deletes everything it created.
"""

import asyncio
import unittest
import uuid
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import delete, select

import app.main
from app.core.db import SessionLocal
from app.core.security import hash_password, hash_reset_token
from app.modules.ai.agents.clinic.models import (
    Appointment,
    Clinic,
    ClinicAgentJob,
    ClinicService,
    Doctor,
    Patient,
    WaitlistEntry,
)
from app.modules.ai.agents.clinic.tools import services as services_tool
from app.modules.ai.agents.clinic.tools._shared import ToolContext
from app.modules.conversations.models import Conversation, Message
from app.modules.customers.models import Customer
from app.modules.identity.models import Tenant, TenantUser, User


def _run(coro):
    return asyncio.run(coro)


class TestDashboardApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = app.main.app
        cls.client = TestClient(cls.app)
        # Startup (init_db + the 002 column backfill) only runs on the
        # first request through TestClient; seed only after it.
        from app.core.db import init_db
        _run(init_db())
        cls.tenant_a = uuid.uuid4()
        cls.tenant_b = uuid.uuid4()
        cls.owner_a_id = uuid.uuid4()
        cls.reception_a_id = uuid.uuid4()
        cls.owner_b_id = uuid.uuid4()
        cls.admin_id = uuid.uuid4()
        cls.clinic_a_id = None
        cls.clinic_b_id = None

        async def _seed():
            async with SessionLocal() as session:
                for tenant_id in (cls.tenant_a, cls.tenant_b):
                    session.add(Tenant(id=tenant_id, name="t", lifecycle_state="active"))
                session.add(User(id=cls.owner_a_id, email="owner-a@example.com",
                                 full_name="Owner A", password_hash=hash_password("password-one"),
                                 is_active=True, auth_version=0))
                session.add(User(id=cls.reception_a_id, email="reception-a@example.com",
                                 full_name="Reception A", password_hash=hash_password("password-two"),
                                 is_active=True, auth_version=0))
                session.add(User(id=cls.owner_b_id, email="owner-b@example.com",
                                 full_name="Owner B", password_hash=hash_password("password-three"),
                                 is_active=True, auth_version=0))
                session.add(User(id=cls.admin_id, email="admin@example.com",
                                 full_name="Admin", password_hash=hash_password("password-admin"),
                                 is_active=True, auth_version=0, is_admin=True))
                session.add(TenantUser(tenant_id=cls.tenant_a, user_id=cls.owner_a_id, role_code="owner"))
                session.add(TenantUser(tenant_id=cls.tenant_a, user_id=cls.reception_a_id, role_code="reception"))
                session.add(TenantUser(tenant_id=cls.tenant_b, user_id=cls.owner_b_id, role_code="owner"))
                clinic_a = Clinic(tenant_id=cls.tenant_a, name="Clinic A", specialty="dental",
                                  timezone="Asia/Riyadh", currency="SAR",
                                  # Booking validation (audit §3e) is the
                                  # agent's rulebook: a confirmed slot must
                                  # sit inside working hours, so the seed
                                  # clinic has Mon–Sat 09:00–17:00 like
                                  # Clinic C in the reschedule tests.
                                  working_hours=[
                                      {"weekday": d, "open": "09:00", "close": "17:00"}
                                      for d in range(0, 6)
                                  ])
                clinic_b = Clinic(tenant_id=cls.tenant_b, name="Clinic B", specialty="derma",
                                  timezone="Asia/Riyadh", currency="SAR")
                session.add_all([clinic_a, clinic_b])
                await session.flush()
                cls.clinic_a_id = clinic_a.id
                cls.clinic_b_id = clinic_b.id
                await session.commit()

        _run(_seed())

    @classmethod
    def tearDownClass(cls):
        async def _cleanup():
            async with SessionLocal() as session:
                tenants = [cls.tenant_a, cls.tenant_b]
                await session.execute(delete(ClinicAgentJob).where(ClinicAgentJob.tenant_id.in_(tenants)))
                await session.execute(delete(Appointment).where(Appointment.tenant_id.in_(tenants)))
                await session.execute(delete(WaitlistEntry).where(WaitlistEntry.tenant_id.in_(tenants)))
                await session.execute(delete(Patient).where(Patient.tenant_id.in_(tenants)))
                await session.execute(delete(Message).where(Message.tenant_id.in_(tenants)))
                await session.execute(delete(Conversation).where(Conversation.tenant_id.in_(tenants)))
                await session.execute(delete(Customer).where(Customer.tenant_id.in_(tenants)))
                await session.execute(delete(Clinic).where(Clinic.tenant_id.in_(tenants)))
                await session.execute(delete(TenantUser).where(TenantUser.tenant_id.in_(tenants)))
                await session.execute(delete(User).where(User.id.in_(
                    [cls.owner_a_id, cls.reception_a_id, cls.owner_b_id, cls.admin_id])))
                # Registered-via-API user + tenant (test_register).
                reg = (await session.execute(
                    select(User).where(User.email == "new-owner@example.com"))).scalar_one_or_none()
                if reg is not None:
                    await session.execute(delete(TenantUser).where(TenantUser.user_id == reg.id))
                    await session.execute(delete(Clinic).where(
                        Clinic.tenant_id.in_(select(TenantUser.tenant_id).where(TenantUser.user_id == reg.id))))
                    await session.execute(delete(User).where(User.id == reg.id))
                    # The registered tenant has no membership left; drop it + its clinic rows.
                    tenants2 = (await session.execute(
                        select(Tenant.id).where(Tenant.name == "New Clinic"))).scalars().all()
                    for tid in tenants2:
                        await session.execute(delete(Clinic).where(Clinic.tenant_id == tid))
                        await session.execute(delete(Tenant).where(Tenant.id == tid))
                await session.execute(delete(Tenant).where(Tenant.id.in_(tenants)))
                await session.commit()

        _run(_cleanup())

    # ------------------------------------------------------------ helpers
    def _login(self, email, password):
        resp = self.client.post("/api/auth/login", json={"email": email, "password": password})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["access_token"]

    @property
    def _owner_a(self):
        return {"Authorization": f"Bearer {self._login('owner-a@example.com', 'password-one')}"}

    @property
    def _reception_a(self):
        return {"Authorization": f"Bearer {self._login('reception-a@example.com', 'password-two')}"}

    @property
    def _owner_b(self):
        return {"Authorization": f"Bearer {self._login('owner-b@example.com', 'password-three')}"}

    @property
    def _admin(self):
        return {"Authorization": f"Bearer {self._login('admin@example.com', 'password-admin')}"}

    # ------------------------------------------------------------ auth
    def test_register_login_me_logout(self):
        resp = self.client.post("/api/auth/register", json={
            "email": "new-owner@example.com", "password": "password-new",
            "full_name": "New Owner", "clinic_name": "New Clinic",
        })
        self.assertEqual(resp.status_code, 201, resp.text)
        body = resp.json()
        self.assertIn("access_token", body)
        self.assertEqual(body["clinic"]["name"], "New Clinic")
        self.assertNotIn("whatsapp_token", str(body))

        dup = self.client.post("/api/auth/register", json={
            "email": "new-owner@example.com", "password": "password-new"})
        self.assertEqual(dup.status_code, 409)

        bad = self.client.post("/api/auth/login", json={
            "email": "owner-a@example.com", "password": "wrong-password"})
        self.assertEqual(bad.status_code, 401)

        token = self._login("owner-a@example.com", "password-one")
        me = self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["clinic"]["id"], str(self.clinic_a_id))
        self.assertEqual(me.json()["role"], "owner")

        anon = self.client.get("/api/session")
        self.assertEqual(anon.status_code, 401)

        out = self.client.post("/api/auth/logout", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(out.status_code, 200)
        gone = self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(gone.status_code, 401)
        # Re-login for later tests that need owner-a.
        self._login("owner-a@example.com", "password-one")

    def test_register_seeds_default_services_catalog(self):
        """Register → new clinic seeded with the dental default catalog.

        Same catalog POST /api/clinics seeds for a dental clinic; the
        agent can quote a seeded service's price; a duplicate register
        (409) leaves exactly one copy of each service — no re-seeding.
        """
        from decimal import Decimal

        email = f"seed-owner-{uuid.uuid4().hex[:8]}@example.com"
        resp = self.client.post("/api/auth/register", json={
            "email": email, "password": "password-seed",
            "full_name": "Seed Owner", "clinic_name": "Seed Clinic",
        })
        self.assertEqual(resp.status_code, 201, resp.text)
        body = resp.json()
        clinic = body["clinic"]
        tenant_id = body["tenant_id"]
        self.assertEqual(clinic["specialty"], "dental")
        expected = [
            ("تنظيف وتلميع", Decimal("250"), 30),
            ("حشو تجميلي", Decimal("350"), 30),
            ("استشارة زراعة", Decimal("150"), 30),
        ]
        got = sorted(
            (s["name"], Decimal(str(s["price"])), s["duration_minutes"])
            for s in clinic["services"]
        )
        self.assertEqual(got, sorted(expected))
        # The default doctor is seeded with the catalog, so the agent can
        # offer booking slots for the seeded services, not just quote them.
        self.assertEqual(
            [d["name"] for d in clinic["doctors"]], ["د. شيرين العتيبي"])

        # The agent's price question finds a seeded service.
        async def _ask_price():
            async with SessionLocal() as session:
                row = (await session.execute(
                    select(Clinic).where(Clinic.id == uuid.UUID(clinic["id"]))
                )).scalar_one()
                ctx = ToolContext(
                    session=session, tenant_id=uuid.UUID(tenant_id), clinic=row,
                    conversation_id=uuid.uuid4(), patient_phone="+966500000001",
                    patient_name="مريض الاختبار",
                )
                return await services_tool._search_services(
                    ctx, query="بكام تنظيف وتلميع؟", limit=5)
        found = _run(_ask_price())
        self.assertGreaterEqual(found["total_matches"], 1)
        self.assertEqual(found["services"][0]["name"], "تنظيف وتلميع")
        self.assertEqual(
            Decimal(str(found["services"][0]["price"])), Decimal("250"))

        # Duplicate register → 409 and the catalog is NOT seeded twice.
        dup = self.client.post("/api/auth/register", json={
            "email": email, "password": "password-seed"})
        self.assertEqual(dup.status_code, 409)
        again = self.client.get(
            f"/api/clinics/{clinic['id']}",
            headers={"Authorization": f"Bearer {body['access_token']}"})
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(
            sorted(s["name"] for s in again.json()["services"]),
            sorted(name for name, _, _ in expected))
        self.assertEqual(
            [d["name"] for d in again.json()["doctors"]],
            ["د. شيرين العتيبي"])

        # Best-effort cleanup of this test's tenant (keeps reruns green).
        async def _cleanup():
            async with SessionLocal() as session:
                tid = uuid.UUID(tenant_id)
                await session.execute(
                    delete(ClinicService).where(ClinicService.tenant_id == tid))
                await session.execute(
                    delete(Doctor).where(Doctor.tenant_id == tid))
                await session.execute(
                    delete(Clinic).where(Clinic.tenant_id == tid))
                await session.execute(
                    delete(TenantUser).where(TenantUser.tenant_id == tid))
                await session.execute(delete(User).where(User.email == email))
                await session.execute(delete(Tenant).where(Tenant.id == tid))
                await session.commit()
        _run(_cleanup())

    def test_forgot_and_reset_password(self):
        resp = self.client.post("/api/auth/forgot-password",
                                json={"email": "owner-a@example.com"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"ok": True})
        unknown = self.client.post("/api/auth/forgot-password",
                                   json={"email": "nobody@example.com"})
        self.assertEqual(unknown.status_code, 200)  # no enumeration

        token = "reset-token-for-test"
        async def _set_token():
            async with SessionLocal() as session:
                user = (await session.execute(
                    select(User).where(User.email == "owner-a@example.com"))).scalar_one()
                user.reset_token_hash = hash_reset_token(token)
                user.reset_expires_at = datetime.now(UTC) + timedelta(hours=1)
                await session.commit()
        _run(_set_token())
        bad = self.client.post("/api/auth/reset-password",
                               json={"token": "nope", "new_password": "password-new1"})
        self.assertEqual(bad.status_code, 400)
        ok = self.client.post("/api/auth/reset-password",
                              json={"token": token, "new_password": "password-new1"})
        self.assertEqual(ok.status_code, 200, ok.text)
        self._login("owner-a@example.com", "password-new1")
        # Restore the original password for the other tests.
        async def _restore():
            async with SessionLocal() as session:
                user = (await session.execute(
                    select(User).where(User.email == "owner-a@example.com"))).scalar_one()
                user.password_hash = hash_password("password-one")
                await session.commit()
        _run(_restore())

    # ------------------------------------------------------------ clinics
    def test_clinic_tenancy_and_whatsapp_token_rejected(self):
        other = self.client.get(f"/api/clinics/{self.clinic_b_id}", headers=self._owner_a)
        self.assertEqual(other.status_code, 403)
        own = self.client.get(f"/api/clinics/{self.clinic_a_id}", headers=self._owner_a)
        self.assertEqual(own.status_code, 200)
        self.assertNotIn("whatsapp_token", own.text)
        admin = self.client.get(f"/api/clinics/{self.clinic_b_id}", headers=self._admin)
        self.assertEqual(admin.status_code, 200)

        bad = self.client.patch(f"/api/clinics/{self.clinic_a_id}",
                                headers=self._owner_a,
                                json={"patch": {"whatsapp_token": "secret"}})
        self.assertEqual(bad.status_code, 422)

        ok = self.client.patch(f"/api/clinics/{self.clinic_a_id}",
                               headers=self._owner_a,
                               json={"patch": {
                                   "name": "Clinic A Renamed",
                                   "services": [{"name": "تنظيف", "price": 200}],
                                   "doctors": [{"name": "د. سارة", "title": "أسنان"}],
                                   "whatsapp_phone_number_id": "12345",
                                   "whatsapp_display": "Clinic A WA",
                               }})
        self.assertEqual(ok.status_code, 200, ok.text)
        body = ok.json()
        self.assertEqual(body["name"], "Clinic A Renamed")
        self.assertEqual(len(body["services"]), 1)
        self.assertEqual(body["services"][0]["name"], "تنظيف")
        self.assertEqual(body["whatsapp_phone_number_id"], "12345")
        self.assertNotIn("whatsapp_token", ok.text)

    def test_session_context(self):
        resp = self.client.get("/api/session", headers=self._owner_a)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["canManage"])
        self.assertEqual(len(resp.json()["clinics"]), 1)
        rec = self.client.get("/api/session", headers=self._reception_a)
        self.assertFalse(rec.json()["canManage"])

    def test_agent_config(self):
        resp = self.client.get("/api/agent/config", headers=self._owner_a)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("limits", resp.json())
        upd = self.client.patch("/api/agent/config", headers=self._owner_a,
                                json={"agent_persona": "ودود ومختصر",
                                      "faq": [{"q": "هل يوجد مواقف؟", "a": "نعم"}],
                                      "limits": {"llm_daily_budget_usd": 5}})
        self.assertEqual(upd.status_code, 200, upd.text)
        self.assertEqual(upd.json()["agent_persona"], "ودود ومختصر")
        self.assertEqual(upd.json()["faq"][0]["q"], "هل يوجد مواقف؟")
        self.assertEqual(upd.json()["limits"]["llm_daily_budget_usd"], 5)
        denied = self.client.patch("/api/agent/config", headers=self._reception_a,
                                   json={"agent_persona": "x"})
        self.assertEqual(denied.status_code, 403)

    def test_agent_config_model(self):
        got = self.client.get("/api/agent/config", headers=self._owner_a)
        self.assertEqual(got.status_code, 200)
        self.assertIn("model_options", got.json())
        self.assertIn("anthropic/claude-sonnet-5.5",
                      [o["id"] for o in got.json()["model_options"]])
        self.assertEqual(got.json()["model_source"], "platform")
        try:
            bad = self.client.patch("/api/agent/config", headers=self._owner_a,
                                    json={"model": "claude-sonnet-9.9"})
            self.assertEqual(bad.status_code, 422)
            ok = self.client.patch("/api/agent/config", headers=self._owner_a,
                                   json={"model": "anthropic/claude-sonnet-5.5"})
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(ok.json()["model"], "anthropic/claude-sonnet-5.5")
            self.assertEqual(ok.json()["model_source"], "clinic")
            denied = self.client.patch("/api/agent/config", headers=self._reception_a,
                                       json={"model": "anthropic/claude-sonnet-5.5"})
            self.assertEqual(denied.status_code, 403)
        finally:
            cleared = self.client.patch("/api/agent/config", headers=self._owner_a,
                                        json={"model": None})
            self.assertEqual(cleared.status_code, 200, cleared.text)
            self.assertEqual(cleared.json()["model_source"], "platform")

    def test_simulate_without_llm_is_503(self):
        resp = self.client.post("/api/agent/simulate", headers=self._owner_a,
                                json={"phone": "+966500000001", "text": "بكام التنظيف؟"})
        self.assertEqual(resp.status_code, 503)
        self.assertIn("LLM", resp.json()["detail"])

    # ------------------------------------------------------------ patients
    def test_patients(self):
        created = self.client.post("/patients".replace("/patients", "/api/patients"),
                                   headers=self._owner_a,
                                   json={"phone": "+966500000010", "name": "نورة"})
        self.assertEqual(created.status_code, 201, created.text)
        pid = created.json()["id"]
        dup = self.client.post("/api/patients", headers=self._owner_a,
                               json={"phone": "+966500000010", "name": "نورة"})
        self.assertEqual(dup.status_code, 409)
        got = self.client.get(f"/api/patients/{pid}", headers=self._owner_a)
        self.assertEqual(got.status_code, 200)
        other = self.client.get(f"/api/patients/{pid}", headers=self._owner_b)
        self.assertEqual(other.status_code, 404)
        listed = self.client.get("/api/patients?q=966500000010", headers=self._owner_a)
        self.assertEqual(len(listed.json()["patients"]), 1)

    def test_patch_patient(self):
        # Desktop outbox replay: an offline note edit pushes as
        # PATCH /api/patients/{id} with just {"notes": ...}.
        created = self.client.post("/api/patients", headers=self._owner_a,
                                   json={"phone": "+966500000011", "name": "نورة"})
        self.assertEqual(created.status_code, 201, created.text)
        pid = created.json()["id"]
        patched = self.client.patch(f"/api/patients/{pid}", headers=self._owner_a,
                                    json={"notes": "تفضل المواعيد الصباحية"})
        self.assertEqual(patched.status_code, 200, patched.text)
        self.assertEqual(patched.json()["notes"], "تفضل المواعيد الصباحية")
        self.assertEqual(patched.json()["name"], "نورة")
        self.assertIn("updated_at", patched.json())
        # Name + phone change; an explicit null clears the notes.
        patched = self.client.patch(f"/api/patients/{pid}", headers=self._reception_a,
                                    json={"name": "نورة أحمد", "phone": "+966500000012",
                                          "notes": None})
        self.assertEqual(patched.status_code, 200, patched.text)
        self.assertEqual(patched.json()["name"], "نورة أحمد")
        self.assertEqual(patched.json()["phone"], "+966500000012")
        self.assertIsNone(patched.json()["notes"])
        # Phone colliding with another patient in the same tenant → 409.
        other = self.client.post("/api/patients", headers=self._owner_a,
                                 json={"phone": "+966500000013", "name": "سارة"})
        self.assertEqual(other.status_code, 201, other.text)
        clash = self.client.patch(f"/api/patients/{pid}", headers=self._owner_a,
                                  json={"phone": "+966500000013"})
        self.assertEqual(clash.status_code, 409)
        self.assertEqual(clash.headers.get("X-Existing-Id"), other.json()["id"])
        # Same phone on the same row is a no-op, not a clash.
        same = self.client.patch(f"/api/patients/{pid}", headers=self._owner_a,
                                 json={"phone": "+966500000012"})
        self.assertEqual(same.status_code, 200, same.text)
        # Tenant isolation and unknown ids → 404; no token → 401.
        self.assertEqual(self.client.patch(f"/api/patients/{pid}",
                                           headers=self._owner_b,
                                           json={"notes": "x"}).status_code, 404)
        self.assertEqual(self.client.patch(f"/api/patients/{uuid.uuid4()}",
                                           headers=self._owner_a,
                                           json={"notes": "x"}).status_code, 404)
        self.assertEqual(self.client.patch(f"/api/patients/{pid}",
                                           json={"notes": "x"}).status_code, 401)
        # Phone too short → 422.
        self.assertEqual(self.client.patch(f"/api/patients/{pid}", headers=self._owner_a,
                                           json={"phone": "12"}).status_code, 422)

    # ------------------------------------------------------------ appointments
    def test_appointments_and_status_role(self):
        starts = (datetime.now(UTC) + timedelta(days=2)).replace(
            hour=10, minute=0, second=0, microsecond=0)
        created = self.client.post("/api/appointments", headers=self._owner_a, json={
            "patient_phone": "+966500000020", "patient_name": "سارة",
            "service_name": "تنظيف", "starts_at": starts.isoformat(),
            "status": "confirmed", "source": "staff",
        })
        self.assertEqual(created.status_code, 201, created.text)
        appt = created.json()
        self.assertEqual(appt["status"], "confirmed")
        # Confirmed booking enqueued confirmation + 2 reminders.
        jobs = self.client.get("/api/jobs", headers=self._owner_a).json()["jobs"]
        kinds = {j["type"] for j in jobs if j.get("appointment_id") == appt["id"]}
        self.assertIn("booking_confirmation", kinds)
        self.assertIn("reminder_24h", kinds)

        day = starts.date().isoformat()
        listed = self.client.get(f"/api/appointments?date={day}", headers=self._owner_a)
        self.assertEqual(listed.status_code, 200)
        self.assertTrue(any(a["id"] == appt["id"] for a in listed.json()["appointments"]))
        self.assertIn("requests", listed.json())

        # Reception may not change status (dashboard P0-1 rule).
        denied = self.client.patch(f"/api/appointments/{appt['id']}",
                                   headers=self._reception_a,
                                   json={"status": "completed"})
        self.assertEqual(denied.status_code, 403)
        ok = self.client.patch(f"/api/appointments/{appt['id']}",
                               headers=self._owner_a, json={"status": "completed"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["status"], "completed")

        # Cancel offers the freed slot to the waitlist.
        self.client.post("/api/waitlist", headers=self._owner_a, json={
            "patient_phone": "+966500000021", "patient_name": "ليلى"})
        starts2 = (datetime.now(UTC) + timedelta(days=3)).replace(
            hour=11, minute=0, second=0, microsecond=0)
        appt2 = self.client.post("/api/appointments", headers=self._owner_a, json={
            "patient_phone": "+966500000022", "starts_at": starts2.isoformat(),
            "status": "confirmed"}).json()
        cancelled = self.client.post(f"/api/appointments/{appt2['id']}/cancel",
                                     headers=self._owner_a)
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.json()["status"], "cancelled")
        jobs2 = self.client.get("/api/jobs", headers=self._owner_a).json()["jobs"]
        self.assertTrue(any(j["type"] == "waitlist_offer" for j in jobs2))

    # ------------------------------------------------------------ cancel + jobs (P1-3)
    def test_cancel_cancels_all_pending_job_kinds(self):
        # The old dashboard cancel hard-deleted only the two reminders
        # and left confirmation / post-visit / review / treatment /
        # no-show jobs pending. Every pending job for the appointment
        # must be cancelled — except the fresh waitlist_offer, which the
        # cancel itself creates for the freed slot.
        starts = (datetime.now(UTC) + timedelta(days=2)).replace(
            hour=10, minute=0, second=0, microsecond=0)
        appt = self.client.post("/api/appointments", headers=self._owner_a, json={
            "patient_phone": "+966500000050", "patient_name": "اختبار الإلغاء",
            "service_name": "تنظيف", "starts_at": starts.isoformat(),
            "status": "confirmed", "source": "staff",
        }).json()

        async def _seed_extra():
            async with SessionLocal() as session:
                for kind in ("post_visit", "review_request",
                             "treatment_followup", "no_show_followup"):
                    session.add(ClinicAgentJob(
                        tenant_id=self.tenant_a, clinic_id=self.clinic_a_id,
                        kind=kind, appointment_id=uuid.UUID(appt["id"]),
                        patient_phone="+966500000050",
                        run_at=datetime.now(UTC) + timedelta(days=1),
                        status="pending", payload={}))
                await session.commit()
        _run(_seed_extra())
        self.client.post("/api/waitlist", headers=self._owner_a, json={
            "patient_phone": "+966500000051", "patient_name": "ليلى"})
        cancelled = self.client.post(f"/api/appointments/{appt['id']}/cancel",
                                     headers=self._owner_a)
        self.assertEqual(cancelled.status_code, 200, cancelled.text)
        self.assertEqual(cancelled.json()["status"], "cancelled")
        jobs = [j for j in self.client.get("/api/jobs?limit=100",
                                           headers=self._owner_a).json()["jobs"]
                if j.get("appointment_id") == appt["id"]]
        offers = [j for j in jobs if j["type"] == "waitlist_offer"]
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0]["status"], "pending")
        others = [j for j in jobs if j["type"] != "waitlist_offer"]
        self.assertTrue(others)
        self.assertTrue(all(j["status"] == "cancelled" for j in others),
                        [(j["type"], j["status"]) for j in others])

    def test_runner_skips_jobs_for_cancelled_appointments(self):
        # Belt and braces for any job a cancel path missed: the runner
        # must never send a message for a cancelled appointment. The
        # appointment is cancelled behind the API's back here, so its
        # due reminder is still pending when the runner sees it.
        starts = (datetime.now(UTC) + timedelta(days=2)).replace(
            hour=10, minute=0, second=0, microsecond=0)
        appt = self.client.post("/api/appointments", headers=self._owner_a, json={
            "patient_phone": "+966500000060", "patient_name": "اختبار التشغيل",
            "service_name": "تنظيف", "starts_at": starts.isoformat(),
            "status": "confirmed", "source": "staff",
        }).json()

        async def _seed_due_and_cancel():
            async with SessionLocal() as session:
                session.add(ClinicAgentJob(
                    tenant_id=self.tenant_a, clinic_id=self.clinic_a_id,
                    kind="reminder_24h", appointment_id=uuid.UUID(appt["id"]),
                    patient_phone="+966500000060",
                    run_at=datetime.now(UTC) - timedelta(minutes=1),
                    status="pending", payload={}))
                row = (await session.execute(
                    select(Appointment).where(
                        Appointment.id == uuid.UUID(appt["id"])))).scalar_one()
                row.status = "cancelled"
                await session.commit()
        _run(_seed_due_and_cancel())
        run = self.client.post("/api/jobs/run-now", headers=self._owner_a)
        self.assertEqual(run.status_code, 200, run.text)
        self.assertGreaterEqual(run.json()["skipped"], 1)
        jobs = [j for j in self.client.get("/api/jobs?limit=100",
                                           headers=self._owner_a).json()["jobs"]
                if j.get("appointment_id") == appt["id"]
                and j["type"] == "reminder_24h"]
        skipped = [j for j in jobs if j["status"] == "cancelled"
                   and j.get("last_error") == "appointment_cancelled"]
        self.assertTrue(skipped, jobs)

        # Nothing was ever queued for that patient: no WhatsApp customer
        # row was created for the cancelled appointment's phone.
        async def _no_customer():
            async with SessionLocal() as session:
                return (await session.execute(select(Customer).where(
                    Customer.tenant_id == self.tenant_a,
                    Customer.phone == "+966500000060"))).scalar_one_or_none()
        self.assertIsNone(_run(_no_customer()))

    # ------------------------------------------------------------ staff
    def test_staff_assign_and_roles(self):
        listed = self.client.get("/api/staff", headers=self._owner_a)
        self.assertEqual(listed.status_code, 200)
        self.assertTrue(any(s["email"] == "owner-a@example.com" for s in listed.json()))

        # Staff management is owner-or-admin now (sale-ready §2 item 6):
        # reception may not assign, but the clinic owner may assign their
        # own staff. An owner still may not touch an existing owner
        # membership of their own clinic (see test_sale_ready_dash_gaps).
        denied = self.client.post("/api/staff", headers=self._reception_a, json={
            "email": "owner-b@example.com", "clinic_id": str(self.clinic_a_id),
            "staff_role": "manager"})
        self.assertEqual(denied.status_code, 403)

        unknown = self.client.post("/api/staff", headers=self._admin, json={
            "email": "ghost@example.com", "clinic_id": str(self.clinic_a_id),
            "staff_role": "manager"})
        self.assertEqual(unknown.status_code, 404)

        ok = self.client.post("/api/staff", headers=self._admin, json={
            "email": "owner-b@example.com", "clinic_id": str(self.clinic_a_id),
            "staff_role": "manager"})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json(), {"ok": True})
        upd = self.client.patch(f"/api/staff/{self.owner_b_id}", headers=self._admin,
                                params={"clinic_id": str(self.clinic_a_id)},
                                json={"staff_role": "reception"})
        self.assertEqual(upd.status_code, 200, upd.text)

    # ------------------------------------------------------------ conversations
    def _seed_conversation(self):
        conv_id = uuid.uuid4()
        cust_id = uuid.uuid4()

        async def _seed():
            async with SessionLocal() as session:
                session.add(Customer(id=cust_id, tenant_id=self.tenant_a,
                                     name="مريض الواتساب", phone="+966500000030"))
                session.add(Conversation(
                    id=conv_id, tenant_id=self.tenant_a, customer_id=cust_id,
                    channel="whatsapp", status="open",
                    last_message_at=datetime.now(UTC),
                    last_customer_message_at=datetime.now(UTC)))
                session.add(Message(
                    tenant_id=self.tenant_a, conversation_id=conv_id,
                    channel="whatsapp", direction="inbound", sender_type="customer",
                    body="أبغى موعد", status="received"))
                await session.commit()
        _run(_seed())
        return conv_id

    def test_conversations_thread_and_staff_reply(self):
        conv_id = self._seed_conversation()
        listed = self.client.get("/api/conversations", headers=self._owner_a)
        self.assertEqual(listed.status_code, 200)
        mine = [c for c in listed.json()["conversations"] if c["id"] == str(conv_id)]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["patient_phone"], "+966500000030")

        other = self.client.get("/api/conversations", headers=self._owner_b)
        self.assertFalse(any(c["id"] == str(conv_id) for c in other.json()["conversations"]))

        thread = self.client.get(f"/api/conversations/{conv_id}/messages", headers=self._owner_a)
        self.assertEqual(thread.status_code, 200)
        self.assertEqual(thread.json()["messages"][0]["body"], "أبغى موعد")

        reply = self.client.post(f"/api/conversations/{conv_id}/messages",
                                 headers=self._owner_a, json={"body": "أهلاً، تفضل المواعيد المتاحة"})
        self.assertEqual(reply.status_code, 201, reply.text)
        self.assertEqual(reply.json()["message"]["sender"], "staff")

        paused = self.client.get(f"/api/conversations/{conv_id}", headers=self._owner_a)
        self.assertTrue(paused.json()["bot_paused"])
        resumed = self.client.post(f"/api/conversations/{conv_id}/bot-paused",
                                   headers=self._owner_a, json={"paused": False})
        self.assertEqual(resumed.status_code, 200)
        self.assertFalse(resumed.json()["bot_paused"])

    # ------------------------------------------------------------ reports/jobs
    def test_reports_and_jobs_runner(self):
        resp = self.client.get("/api/reports", headers=self._owner_a)
        self.assertEqual(resp.status_code, 200)
        totals = resp.json()["totals"]
        self.assertIn("noShowRate", totals)
        self.assertIn("spendToday", totals)
        self.assertIn("bookingsByDay", resp.json())
        denied = self.client.get("/api/reports/platform", headers=self._owner_a)
        self.assertEqual(denied.status_code, 403)
        platform = self.client.get("/api/reports/platform", headers=self._admin)
        self.assertEqual(platform.status_code, 200)
        self.assertGreaterEqual(platform.json()["totals"]["clinics"], 2)

        audit = self.client.get("/api/audit-logs", headers=self._owner_a)
        self.assertEqual(audit.status_code, 200)

        # Unknown job kind is cancelled, not run (module_disabled parity).
        async def _seed_job():
            async with SessionLocal() as session:
                session.add(ClinicAgentJob(
                    tenant_id=self.tenant_a, clinic_id=self.clinic_a_id,
                    kind="mystery_module_job", patient_phone="+966500000040",
                    run_at=datetime.now(UTC) - timedelta(minutes=1),
                    status="pending", payload={}))
                await session.commit()
        _run(_seed_job())
        run = self.client.post("/api/jobs/run-now", headers=self._owner_a)
        self.assertEqual(run.status_code, 200, run.text)
        self.assertGreaterEqual(run.json()["skipped"], 1)

        # Secret-protected cron endpoint: 401 on a wrong secret.
        from app.core.config import get_settings
        settings = get_settings()
        old = settings.jobs_run_secret
        try:
            settings.jobs_run_secret = "test-jobs-secret"
            wrong = self.client.post("/api/jobs/run", headers={"x-jobs-secret": "nope"})
            self.assertEqual(wrong.status_code, 401)
            right = self.client.post("/api/jobs/run",
                                     headers={"x-jobs-secret": "test-jobs-secret"},
                                     json={})
            self.assertEqual(right.status_code, 200, right.text)
            self.assertTrue(right.json()["ok"])
        finally:
            settings.jobs_run_secret = old


class TestWebhookReply(unittest.TestCase):
    """Dashboard webhook behaviour on the backend ingest path."""

    def test_voice_hands_over_text_without_llm_skips(self):
        from tests.helpers import make_session, seed_clinic
        from app.modules.ai.agents.clinic.webhook_reply import maybe_run_clinic_agent
        from app.modules.conversations.gateway.base import InboundMessage
        from app.modules.conversations.service import ConversationService
        from app.modules.customers.service import CustomerService

        async def _scenario():
            session = await make_session()
            ids = await seed_clinic(session)
            tenant_id = ids["clinic"].tenant_id
            customer = await CustomerService.get_or_create_by_identity(
                session, tenant_id, channel="whatsapp",
                external_id="+966500000050", name="صوتي")
            conv = await ConversationService.get_or_create(
                session, tenant_id, customer_id=customer.id, channel="whatsapp")
            voice = InboundMessage(
                channel="whatsapp", channel_message_id="wamid-voice-1",
                customer_ref="+966500000050", customer_name="صوتي",
                body=None, content_type="voice")
            tag_voice = await maybe_run_clinic_agent(
                session, tenant_id=tenant_id, channel="whatsapp",
                message=voice, conversation_id=conv.id)
            status_after_voice = (await ConversationService.get(session, tenant_id, conv.id)).status
            # Paused thread: a later text message is not answered.
            text = InboundMessage(
                channel="whatsapp", channel_message_id="wamid-text-1",
                customer_ref="+966500000050", customer_name="صوتي",
                body="أبغى موعد", content_type="text")
            tag_paused = await maybe_run_clinic_agent(
                session, tenant_id=tenant_id, channel="whatsapp",
                message=text, conversation_id=conv.id)
            await session.close()
            return tag_voice, status_after_voice, tag_paused

        tag_voice, status_after_voice, tag_paused = _run(_scenario())
        self.assertEqual(tag_voice, "handoff_voice")
        self.assertEqual(status_after_voice, "waiting_human")
        self.assertEqual(tag_paused, "paused")


if __name__ == "__main__":
    unittest.main()
