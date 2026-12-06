"""LLM key endpoints + appointment reschedule (005).

Runs against the local dev SQLite database (``var/clinic.db``), like
test_dashboard_api.py: seeds its own tenants, exercises the API over
HTTP, then deletes everything it created. The dummy key used here is
``sk-test-dummy-key-1234`` — a test-only value, never a real secret.
"""

import asyncio
import logging
import unittest
import uuid
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import delete, select

import app.main
from app.core.db import SessionLocal
from app.core.security import hash_password
from app.modules.ai.agents.clinic.models import (
    Appointment,
    Clinic,
    ClinicAgentJob,
    ClinicLlmKey,
)
from app.modules.identity.models import Tenant, TenantUser, User

DUMMY_KEY = "sk-test-dummy-key-1234"
OTHER_KEY = "sk-test-other-key-9876"


def _run(coro):
    return asyncio.run(coro)


def _future_weekday_at(hour: int = 10, minute: int = 0, days_ahead: int = 2) -> datetime:
    """A future datetime on a working day (Mon-Sat) in Asia/Riyadh."""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Asia/Riyadh")
    now = datetime.now(tz)
    day = now + timedelta(days=days_ahead)
    while day.weekday() == 6:  # Friday is closed in the seed data
        day += timedelta(days=1)
    return day.replace(hour=hour, minute=minute, second=0, microsecond=0)


class TestLlmKeyAndReschedule(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = app.main.app
        cls.client = TestClient(cls.app)
        from app.core.db import init_db
        _run(init_db())
        cls.tenant_c = uuid.uuid4()
        cls.tenant_d = uuid.uuid4()
        cls.owner_c_id = uuid.uuid4()
        cls.reception_c_id = uuid.uuid4()
        cls.owner_d_id = uuid.uuid4()
        cls.clinic_c_id = None
        cls.clinic_d_id = None
        cls.doctor_c_id = None
        cls.doctor2_c_id = None

        async def _seed():
            async with SessionLocal() as session:
                from app.modules.ai.agents.clinic.models import Doctor

                for tenant_id in (cls.tenant_c, cls.tenant_d):
                    session.add(Tenant(id=tenant_id, name="t", lifecycle_state="active"))
                session.add(User(id=cls.owner_c_id, email="owner-c@example.com",
                                 full_name="Owner C", password_hash=hash_password("password-c-one"),
                                 is_active=True, auth_version=0))
                session.add(User(id=cls.reception_c_id, email="reception-c@example.com",
                                 full_name="Reception C", password_hash=hash_password("password-c-two"),
                                 is_active=True, auth_version=0))
                session.add(User(id=cls.owner_d_id, email="owner-d@example.com",
                                 full_name="Owner D", password_hash=hash_password("password-d-one"),
                                 is_active=True, auth_version=0))
                session.add(TenantUser(tenant_id=cls.tenant_c, user_id=cls.owner_c_id, role_code="owner"))
                session.add(TenantUser(tenant_id=cls.tenant_c, user_id=cls.reception_c_id, role_code="reception"))
                session.add(TenantUser(tenant_id=cls.tenant_d, user_id=cls.owner_d_id, role_code="owner"))
                clinic_c = Clinic(tenant_id=cls.tenant_c, name="Clinic C", specialty="dental",
                                  timezone="Asia/Riyadh", currency="SAR",
                                  working_hours=[
                                      {"weekday": d, "open": "09:00", "close": "17:00"}
                                      for d in range(0, 6)
                                  ])
                clinic_d = Clinic(tenant_id=cls.tenant_d, name="Clinic D", specialty="dental",
                                  timezone="Asia/Riyadh", currency="SAR")
                session.add_all([clinic_c, clinic_d])
                await session.flush()
                cls.clinic_c_id = clinic_c.id
                cls.clinic_d_id = clinic_d.id
                doc1 = Doctor(tenant_id=cls.tenant_c, clinic_id=clinic_c.id, name="د. سارة")
                doc2 = Doctor(tenant_id=cls.tenant_c, clinic_id=clinic_c.id, name="د. عمر")
                session.add_all([doc1, doc2])
                await session.flush()
                cls.doctor_c_id = doc1.id
                cls.doctor2_c_id = doc2.id
                await session.commit()

        _run(_seed())
        # The status endpoint reports the env key as a fallback source;
        # pin the env key off for deterministic tests (restored in tearDown).
        from app.core.config import get_settings
        cls._settings = get_settings()
        cls._old_env_key = cls._settings.llm_api_key
        cls._settings.llm_api_key = ""

    @classmethod
    def tearDownClass(cls):
        cls._settings.llm_api_key = cls._old_env_key

        async def _cleanup():
            async with SessionLocal() as session:
                from app.modules.platform.models import Integration

                tenants = [cls.tenant_c, cls.tenant_d]
                await session.execute(delete(Integration).where(Integration.tenant_id.in_(tenants)))
                await session.execute(delete(ClinicAgentJob).where(ClinicAgentJob.tenant_id.in_(tenants)))
                await session.execute(delete(Appointment).where(Appointment.tenant_id.in_(tenants)))
                await session.execute(delete(ClinicLlmKey).where(ClinicLlmKey.tenant_id.in_(tenants)))
                await session.execute(delete(Clinic).where(Clinic.tenant_id.in_(tenants)))
                await session.execute(delete(TenantUser).where(TenantUser.tenant_id.in_(tenants)))
                await session.execute(delete(User).where(User.id.in_(
                    [cls.owner_c_id, cls.reception_c_id, cls.owner_d_id])))
                await session.execute(delete(Tenant).where(Tenant.id.in_(tenants)))
                await session.commit()

        _run(_cleanup())

    # ------------------------------------------------------------ helpers
    def _login(self, email, password):
        resp = self.client.post("/api/auth/login", json={"email": email, "password": password})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["access_token"]

    @property
    def _owner_c(self):
        return {"Authorization": f"Bearer {self._login('owner-c@example.com', 'password-c-one')}"}

    @property
    def _reception_c(self):
        return {"Authorization": f"Bearer {self._login('reception-c@example.com', 'password-c-two')}"}

    @property
    def _owner_d(self):
        return {"Authorization": f"Bearer {self._login('owner-d@example.com', 'password-d-one')}"}

    def _make_appointment(self, starts, *, phone="+966500000100", doctor_id=None):
        body = {
            "patient_phone": phone, "patient_name": "مريض",
            "starts_at": starts.isoformat(), "status": "confirmed", "source": "staff",
        }
        if doctor_id:
            body["doctor_id"] = str(doctor_id)
        resp = self.client.post("/api/appointments", headers=self._owner_c, json=body)
        self.assertEqual(resp.status_code, 201, resp.text)
        return resp.json()

    def _clear_key(self):
        self.client.delete("/api/settings/llm-key", headers=self._owner_c)

    # ------------------------------------------------------------ LLM key
    def test_llm_key_set_status_masked_clear(self):
        self._clear_key()
        status0 = self.client.get("/api/settings/llm-key/status", headers=self._owner_c)
        self.assertEqual(status0.status_code, 200)
        self.assertFalse(status0.json()["configured"])
        self.assertEqual(status0.json()["source"], "none")
        self.assertIsNone(status0.json()["hint"])

        # No bearer token at all: denied.
        anon = self.client.get("/api/settings/llm-key/status")
        self.assertEqual(anon.status_code, 401)

        # Reception may read status but may not set the key.
        denied = self.client.put("/api/settings/llm-key", headers=self._reception_c,
                                 json={"api_key": DUMMY_KEY})
        self.assertEqual(denied.status_code, 403)

        # Capture every log record while setting + reading: the key value
        # must never appear in any of them.
        records: list[logging.LogRecord] = []

        class _Capture(logging.Handler):
            def emit(self, record):
                records.append(record)

        handler = _Capture()
        logging.getLogger().addHandler(handler)
        try:
            put = self.client.put("/api/settings/llm-key", headers=self._owner_c,
                                  json={"api_key": DUMMY_KEY})
            status = self.client.get("/api/settings/llm-key/status", headers=self._owner_c)
        finally:
            logging.getLogger().removeHandler(handler)
        self.assertEqual(put.status_code, 200, put.text)
        self.assertNotIn(DUMMY_KEY, put.text)
        self.assertNotIn(DUMMY_KEY, status.text)
        self.assertTrue(put.json()["configured"])
        self.assertEqual(put.json()["source"], "clinic")
        self.assertEqual(put.json()["hint"], "••••1234")
        self.assertEqual(status.json()["configured"], True)
        self.assertEqual(status.json()["source"], "clinic")
        self.assertEqual(status.json()["hint"], "••••1234")
        for record in records:
            self.assertNotIn(DUMMY_KEY, record.getMessage())

        # The stored value is ciphertext, not the key — and it decrypts.
        async def _read_row():
            async with SessionLocal() as session:
                return (await session.execute(
                    select(ClinicLlmKey).where(ClinicLlmKey.tenant_id == self.tenant_c)
                )).scalar_one()
        row = _run(_read_row())
        self.assertNotEqual(row.encrypted_key, DUMMY_KEY)
        self.assertNotIn(DUMMY_KEY, row.encrypted_key)
        from app.modules.ai.agents.clinic.llm_keys import decrypt_llm_key
        self.assertEqual(decrypt_llm_key(row.encrypted_key, self.tenant_c), DUMMY_KEY)

        # Replace: the hint follows the new key, the old key is gone.
        put2 = self.client.put("/api/settings/llm-key", headers=self._owner_c,
                               json={"api_key": OTHER_KEY})
        self.assertEqual(put2.status_code, 200, put2.text)
        self.assertEqual(put2.json()["hint"], "••••9876")
        self.assertNotIn(OTHER_KEY, put2.text)
        self.assertNotIn(DUMMY_KEY, put2.text)

        # Clear: back to unconfigured; DELETE is manager-only too.
        denied_del = self.client.delete("/api/settings/llm-key", headers=self._reception_c)
        self.assertEqual(denied_del.status_code, 403)
        cleared = self.client.delete("/api/settings/llm-key", headers=self._owner_c)
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.json(), {"ok": True, "configured": False})
        status1 = self.client.get("/api/settings/llm-key/status", headers=self._owner_c)
        self.assertFalse(status1.json()["configured"])
        self.assertEqual(status1.json()["source"], "none")

    def test_llm_key_env_fallback_source(self):
        self._clear_key()
        settings = self._settings
        old_base, old_model = settings.llm_base_url, settings.llm_model
        try:
            settings.llm_api_key = "sk-env-fallback-key-0000"
            settings.llm_base_url = "https://example.invalid/v1"
            settings.llm_model = "test-model"
            status = self.client.get("/api/settings/llm-key/status", headers=self._owner_c)
            self.assertTrue(status.json()["configured"])
            self.assertEqual(status.json()["source"], "environment")
            # The env key is never exposed either — not even masked.
            self.assertIsNone(status.json()["hint"])
            self.assertNotIn("sk-env-fallback-key-0000", status.text)
        finally:
            settings.llm_api_key = ""
            settings.llm_base_url = old_base
            settings.llm_model = old_model

    def test_llm_key_crypto_roundtrip_and_tamper(self):
        from app.modules.ai.agents.clinic.llm_keys import (
            decrypt_llm_key,
            encrypt_llm_key,
            mask_hint,
        )

        blob = encrypt_llm_key(DUMMY_KEY, self.tenant_c)
        self.assertEqual(decrypt_llm_key(blob, self.tenant_c), DUMMY_KEY)
        self.assertNotIn(DUMMY_KEY, blob)
        self.assertEqual(mask_hint(DUMMY_KEY), "••••1234")
        # A different tenant derives a different key: wrong-tenant decrypt fails.
        with self.assertRaises(ValueError):
            decrypt_llm_key(blob, self.tenant_d)
        # Same key, same tenant, new nonce: ciphertext differs each store.
        self.assertNotEqual(blob, encrypt_llm_key(DUMMY_KEY, self.tenant_c))
        # Tampered ciphertext fails the tag check.
        tampered = blob[:-2] + ("AA" if blob[-2:] != "AA" else "BB")
        with self.assertRaises(ValueError):
            decrypt_llm_key(tampered, self.tenant_c)

    def test_llm_client_prefers_stored_key_then_env(self):
        from tests.helpers import make_session, seed_clinic
        from app.modules.ai.agents.clinic.llm import EnvModelClient, NullModelClient
        from app.modules.ai.agents.clinic.llm_keys import (
            model_client_for_tenant,
            set_clinic_llm_key,
        )

        settings = self._settings
        old_base, old_model, old_key = settings.llm_base_url, settings.llm_model, settings.llm_api_key
        try:
            settings.llm_base_url = "https://example.invalid/v1"
            settings.llm_model = "test-model"
            settings.llm_api_key = ""

            async def _scenario():
                session = await make_session()
                ids = await seed_clinic(session)
                tenant_id = ids["clinic"].tenant_id
                # Nothing stored, no env key: the loud null client.
                client_none = await model_client_for_tenant(session, tenant_id)
                # Stored key wins and is the one the client carries.
                await set_clinic_llm_key(session, tenant_id, ids["clinic"].id, DUMMY_KEY)
                client_stored = await model_client_for_tenant(session, tenant_id)
                # Env key is the fallback when nothing is stored.
                await session.execute(
                    delete(ClinicLlmKey).where(ClinicLlmKey.tenant_id == tenant_id))
                settings.llm_api_key = "sk-env-key-5555"
                client_env = await model_client_for_tenant(session, tenant_id)
                await session.close()
                return client_none, client_stored, client_env

            client_none, client_stored, client_env = _run(_scenario())
            self.assertIsInstance(client_none, NullModelClient)
            self.assertIsInstance(client_stored, EnvModelClient)
            self.assertEqual(client_stored.api_key, DUMMY_KEY)
            self.assertIsInstance(client_env, EnvModelClient)
            self.assertEqual(client_env.api_key, "sk-env-key-5555")
        finally:
            settings.llm_base_url = old_base
            settings.llm_model = old_model
            settings.llm_api_key = old_key

    # ------------------------------------------------------------ reschedule
    def test_reschedule_happy_path_and_range_query(self):
        starts = _future_weekday_at(10, 0, days_ahead=3)
        appt = self._make_appointment(starts, doctor_id=self.doctor_c_id)
        new_starts = _future_weekday_at(11, 0, days_ahead=4)
        moved = self.client.post(
            f"/api/appointments/{appt['id']}/reschedule", headers=self._owner_c,
            json={"starts_at": new_starts.isoformat(), "idempotency_key": "rs-key-happy-1"})
        self.assertEqual(moved.status_code, 200, moved.text)
        body = moved.json()
        self.assertEqual(body["id"], appt["id"])
        self.assertEqual(body["status"], "confirmed")
        # Stored times are UTC; compare instants, not wall-clock strings.
        got_start = datetime.fromisoformat(body["starts_at"].replace("Z", "+00:00"))
        got_end = datetime.fromisoformat(body["ends_at"].replace("Z", "+00:00"))
        self.assertEqual(got_start, new_starts.astimezone(UTC))
        self.assertEqual(got_end, (new_starts + timedelta(minutes=30)).astimezone(UTC))

        # A fresh confirmation job is armed for the new time.
        jobs = self.client.get("/api/jobs", headers=self._owner_c).json()["jobs"]
        self.assertTrue(any(
            j["type"] == "booking_confirmation" and j.get("appointment_id") == appt["id"]
            and j["status"] == "pending" for j in jobs))

        # The calendar's range query (month view) and per-day query both
        # serve the moved appointment at its new time.
        day = new_starts.date().isoformat()
        ranged = self.client.get(
            f"/api/appointments?from_date={day}&to_date={day}&limit=500",
            headers=self._owner_c)
        self.assertEqual(ranged.status_code, 200)
        self.assertTrue(any(a["id"] == appt["id"] for a in ranged.json()["appointments"]))
        per_day = self.client.get(f"/api/appointments?date={day}", headers=self._owner_c)
        self.assertTrue(any(a["id"] == appt["id"] for a in per_day.json()["appointments"]))
        old_day = starts.date().isoformat()
        gone = self.client.get(f"/api/appointments?date={old_day}", headers=self._owner_c)
        self.assertFalse(any(a["id"] == appt["id"] for a in gone.json()["appointments"]))

    def test_reschedule_slot_taken_and_past_rejected(self):
        starts_a = _future_weekday_at(10, 0, days_ahead=5)
        starts_b = _future_weekday_at(12, 0, days_ahead=5)
        a = self._make_appointment(starts_a, phone="+966500000101", doctor_id=self.doctor_c_id)
        b = self._make_appointment(starts_b, phone="+966500000102", doctor_id=self.doctor_c_id)
        # B onto A's slot: 409, and B did not move.
        clash = self.client.post(
            f"/api/appointments/{b['id']}/reschedule", headers=self._owner_c,
            json={"starts_at": starts_a.isoformat()})
        self.assertEqual(clash.status_code, 409, clash.text)
        still = self.client.get(f"/api/appointments/{b['id']}", headers=self._owner_c)
        got = datetime.fromisoformat(still.json()["starts_at"].replace("Z", "+00:00"))
        self.assertEqual(got, starts_b.astimezone(UTC))
        # Past slot: 422.
        past = self.client.post(
            f"/api/appointments/{a['id']}/reschedule", headers=self._owner_c,
            json={"starts_at": (datetime.now(UTC) - timedelta(days=2)).isoformat()})
        self.assertEqual(past.status_code, 422, past.text)
        # Outside the doctor's (clinic's) working hours: 409.
        late = _future_weekday_at(19, 0, days_ahead=5)
        outside = self.client.post(
            f"/api/appointments/{a['id']}/reschedule", headers=self._owner_c,
            json={"starts_at": late.isoformat()})
        self.assertEqual(outside.status_code, 409, outside.text)

    def test_reschedule_idempotent_retry(self):
        starts = _future_weekday_at(10, 0, days_ahead=4)
        appt = self._make_appointment(starts, phone="+966500000103", doctor_id=self.doctor_c_id)
        new_starts = _future_weekday_at(13, 0, days_ahead=4)
        payload = {"starts_at": new_starts.isoformat(), "idempotency_key": "rs-key-retry-1"}
        first = self.client.post(
            f"/api/appointments/{appt['id']}/reschedule", headers=self._owner_c, json=payload)
        self.assertEqual(first.status_code, 200, first.text)
        second = self.client.post(
            f"/api/appointments/{appt['id']}/reschedule", headers=self._owner_c, json=payload)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json(), first.json())
        # Still exactly one appointment for that phone — no duplicate.
        listed = self.client.get(
            "/api/appointments?from_date=2026-12-01&to_date=2027-01-31&limit=500",
            headers=self._owner_c)
        mine = [x for x in listed.json()["appointments"]
                if x["patient_phone"] == "+966500000103"]
        self.assertEqual(len(mine), 1)

    def test_reschedule_tenancy_and_roles(self):
        starts = _future_weekday_at(10, 0, days_ahead=6)
        appt = self._make_appointment(starts, phone="+966500000104", doctor_id=self.doctor_c_id)
        new_starts = _future_weekday_at(14, 0, days_ahead=6)
        # Another clinic's owner: 404 (existence is not leaked).
        other = self.client.post(
            f"/api/appointments/{appt['id']}/reschedule", headers=self._owner_d,
            json={"starts_at": new_starts.isoformat()})
        self.assertEqual(other.status_code, 404)
        # Same clinic, reception role: 403 (manager+ only).
        denied = self.client.post(
            f"/api/appointments/{appt['id']}/reschedule", headers=self._reception_c,
            json={"starts_at": new_starts.isoformat()})
        self.assertEqual(denied.status_code, 403)
        # No token at all: 401.
        anon = self.client.post(
            f"/api/appointments/{appt['id']}/reschedule",
            json={"starts_at": new_starts.isoformat()})
        self.assertEqual(anon.status_code, 401)
        # Unknown appointment id: 404.
        ghost = self.client.post(
            f"/api/appointments/{uuid.uuid4()}/reschedule", headers=self._owner_c,
            json={"starts_at": new_starts.isoformat()})
        self.assertEqual(ghost.status_code, 404)

    def test_reschedule_cancelled_rejected_and_doctor_change(self):
        starts = _future_weekday_at(10, 0, days_ahead=2)
        appt = self._make_appointment(starts, phone="+966500000105", doctor_id=self.doctor_c_id)
        cancelled = self.client.post(
            f"/api/appointments/{appt['id']}/cancel", headers=self._owner_c)
        self.assertEqual(cancelled.status_code, 200)
        new_starts = _future_weekday_at(15, 0, days_ahead=2)
        rejected = self.client.post(
            f"/api/appointments/{appt['id']}/reschedule", headers=self._owner_c,
            json={"starts_at": new_starts.isoformat()})
        self.assertEqual(rejected.status_code, 409, rejected.text)

        # Moving to a different doctor of the same clinic works, and an
        # unknown doctor is 422.
        appt2 = self._make_appointment(_future_weekday_at(10, 0, days_ahead=2), phone="+966500000106",
                                       doctor_id=self.doctor_c_id)
        moved = self.client.post(
            f"/api/appointments/{appt2['id']}/reschedule", headers=self._owner_c,
            json={"starts_at": _future_weekday_at(11, 0, days_ahead=2).isoformat(),
                  "doctor_id": str(self.doctor2_c_id)})
        self.assertEqual(moved.status_code, 200, moved.text)
        self.assertEqual(moved.json()["doctor_id"], str(self.doctor2_c_id))
        self.assertEqual(moved.json()["doctor_name"], "د. عمر")
        bad_doc = self.client.post(
            f"/api/appointments/{appt2['id']}/reschedule", headers=self._owner_c,
            json={"starts_at": _future_weekday_at(12, 0, days_ahead=2).isoformat(),
                  "doctor_id": str(uuid.uuid4())})
        self.assertEqual(bad_doc.status_code, 422)


    # ------------------------------------------------------------ PATCH slot forbid
    # Review-2 P1-4 (STRICTER than the finish-sale-ready validate-on-
    # PATCH rule): PATCH /api/appointments/{id} must not change a slot
    # at all. Any starts_at / ends_at / doctor_id / service_id key is
    # a 422 pointing at POST .../reschedule — even a valid move, even
    # a value equal to the current one. PATCH owns status transitions
    # and non-slot fields only.
    def test_patch_slot_fields_forbidden(self):
        starts_a = _future_weekday_at(10, 0, days_ahead=7)
        starts_b = _future_weekday_at(12, 0, days_ahead=7)
        a = self._make_appointment(starts_a, phone="+966500000201", doctor_id=self.doctor_c_id)
        b = self._make_appointment(starts_b, phone="+966500000202", doctor_id=self.doctor_c_id)
        # A move that would be perfectly valid via reschedule is still
        # refused here — including onto a free slot, and including a
        # value equal to the appointment's own current time.
        for payload in (
            {"starts_at": _future_weekday_at(13, 0, days_ahead=7).isoformat()},
            {"starts_at": starts_b.isoformat()},
            {"ends_at": (starts_b + timedelta(minutes=45)).isoformat()},
            {"doctor_id": str(self.doctor2_c_id)},
            {"service_id": str(uuid.uuid4())},
            {"starts_at": starts_a.isoformat(), "doctor_id": str(self.doctor_c_id)},
        ):
            resp = self.client.patch(
                f"/api/appointments/{b['id']}", headers=self._owner_c, json=payload)
            self.assertEqual(resp.status_code, 422, f"{payload}: {resp.text}")
            self.assertIn("reschedule", resp.json()["detail"])
        # Nothing moved: B is exactly where it was.
        still = self.client.get(f"/api/appointments/{b['id']}", headers=self._owner_c)
        got = datetime.fromisoformat(still.json()["starts_at"].replace("Z", "+00:00"))
        self.assertEqual(got, starts_b.astimezone(UTC))
        self.assertEqual(still.json()["doctor_id"], str(self.doctor_c_id))
        # The same move via the reschedule endpoint still works.
        moved = self.client.post(
            f"/api/appointments/{b['id']}/reschedule", headers=self._owner_c,
            json={"starts_at": _future_weekday_at(13, 0, days_ahead=7).isoformat()})
        self.assertEqual(moved.status_code, 200, moved.text)

    def test_patch_slot_forbidden_even_when_status_mixed_in(self):
        # A body mixing a status change with a slot change applies
        # neither half: the 422 comes before any mutation.
        # days_ahead=10 (not 8): days_ahead=7 and 8 both resolve to the
        # same Monday when today is a Sunday, so 8 collides with the
        # slot the previous test already holds for this doctor.
        starts = _future_weekday_at(10, 0, days_ahead=10)
        appt = self._make_appointment(starts, phone="+966500000203", doctor_id=self.doctor_c_id)
        resp = self.client.patch(
            f"/api/appointments/{appt['id']}", headers=self._owner_c,
            json={"status": "completed",
                  "starts_at": _future_weekday_at(11, 0, days_ahead=10).isoformat()})
        self.assertEqual(resp.status_code, 422, resp.text)
        self.assertIn("reschedule", resp.json()["detail"])
        still = self.client.get(f"/api/appointments/{appt['id']}", headers=self._owner_c)
        self.assertEqual(still.json()["status"], "confirmed")
        got = datetime.fromisoformat(still.json()["starts_at"].replace("Z", "+00:00"))
        self.assertEqual(got, starts.astimezone(UTC))

    def test_patch_status_transitions_still_work(self):
        # 15:00, not 10:00: a 10:00 booking at days_ahead=9 would
        # collide with the mixed test's days_ahead=10 slot on weekdays
        # where the Sunday skip lands both on the same Monday.
        starts = _future_weekday_at(15, 0, days_ahead=9)
        appt = self._make_appointment(starts, phone="+966500000204", doctor_id=self.doctor_c_id)
        ok = self.client.patch(
            f"/api/appointments/{appt['id']}", headers=self._owner_c,
            json={"status": "completed"})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["status"], "completed")
        # Unknown status is still 422 (not the slot error).
        bad = self.client.patch(
            f"/api/appointments/{appt['id']}", headers=self._owner_c,
            json={"status": "nope"})
        self.assertEqual(bad.status_code, 422, bad.text)
        self.assertNotIn("reschedule", bad.json()["detail"])

    def test_patch_notes_only_still_works(self):
        starts = _future_weekday_at(10, 0, days_ahead=12)
        appt = self._make_appointment(starts, phone="+966500000208", doctor_id=self.doctor_c_id)
        ok = self.client.patch(
            f"/api/appointments/{appt['id']}", headers=self._owner_c,
            json={"notes": "prefers morning"})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["notes"], "prefers morning")
        got = datetime.fromisoformat(ok.json()["starts_at"].replace("Z", "+00:00"))
        self.assertEqual(got, starts.astimezone(UTC))


    # ------------------------------------------------------------ WhatsApp status
    # Review-2 item 6: the settings screen and the worker share ONE
    # connection answer. The endpoint below is the screen's view of
    # exactly what the worker will do — it can never say "connected"
    # while the worker skips for no credentials.
    def test_whatsapp_status_endpoint_unified(self):
        from app.modules.platform.models import Integration

        settings = self._settings
        old_token, old_number = settings.whatsapp_access_token, settings.whatsapp_phone_number_id
        settings.whatsapp_access_token = ""
        settings.whatsapp_phone_number_id = ""
        url = f"/api/clinics/{self.clinic_c_id}/whatsapp/status"
        try:
            # Auth: anon 401, another clinic's owner 403.
            self.assertEqual(self.client.get(url).status_code, 401)
            self.assertEqual(
                self.client.get(url, headers=self._owner_d).status_code, 403)

            async def _set_clinic_number(number):
                async with SessionLocal() as session:
                    clinic = (await session.execute(
                        select(Clinic).where(Clinic.id == self.clinic_c_id)
                    )).scalar_one()
                    clinic.whatsapp_phone_number_id = number
                    await session.commit()

            async def _seed_integration(number):
                async with SessionLocal() as session:
                    await session.execute(delete(Integration).where(
                        Integration.tenant_id == self.tenant_c))
                    if number is not None:
                        session.add(Integration(
                            tenant_id=self.tenant_c, provider="whatsapp",
                            kind="channel", status="active",
                            credentials={"phone_number_id": number,
                                         "access_token": "tok-test-1234"},
                            config={}))
                    await session.commit()

            # Baseline: no number saved anywhere, no token.
            _run(_set_clinic_number(None))
            _run(_seed_integration(None))
            base = self.client.get(url, headers=self._owner_c)
            self.assertEqual(base.status_code, 200, base.text)
            self.assertFalse(base.json()["connected"])
            self.assertEqual(base.json()["reason"], "no_number")
            # Reception may read the status (it is display-only).
            self.assertEqual(
                self.client.get(url, headers=self._reception_c).status_code, 200)

            # Number saved on the clinic, still no token anywhere:
            # not connected — the screen must say so plainly.
            _run(_set_clinic_number("111111111111111"))
            saved = self.client.get(url, headers=self._owner_c)
            self.assertFalse(saved.json()["connected"])
            self.assertEqual(saved.json()["reason"], "no_token")
            self.assertEqual(saved.json()["saved_phone_number_id"], "111111111111111")
            self.assertIsNone(saved.json()["credential_phone_number_id"])

            # Integration token for the SAME number: connected, and the
            # number the worker will send from is the saved one.
            _run(_seed_integration("111111111111111"))
            connected = self.client.get(url, headers=self._owner_c)
            body = connected.json()
            self.assertTrue(body["connected"], body)
            self.assertEqual(body["reason"], "connected")
            self.assertEqual(body["phone_number_id"], "111111111111111")
            self.assertEqual(body["number_source"], "clinic")
            self.assertEqual(body["token_source"], "integration")
            # No token value anywhere in the response, masked or not.
            self.assertNotIn("tok-test-1234", connected.text)

            # Integration carrying a DIFFERENT number: mismatch, not
            # connected — the worker sends nothing until they agree.
            _run(_seed_integration("999999999999999"))
            mismatch = self.client.get(url, headers=self._owner_c)
            self.assertFalse(mismatch.json()["connected"])
            self.assertEqual(mismatch.json()["reason"], "number_mismatch")
            self.assertEqual(mismatch.json()["saved_phone_number_id"], "111111111111111")
            self.assertEqual(
                mismatch.json()["credential_phone_number_id"], "999999999999999")

            # No number saved on the clinic: the Integration number is
            # the fallback (legacy setups keep working).
            _run(_set_clinic_number(None))
            fallback = self.client.get(url, headers=self._owner_c)
            self.assertTrue(fallback.json()["connected"], fallback.text)
            self.assertEqual(fallback.json()["phone_number_id"], "999999999999999")
            self.assertEqual(fallback.json()["number_source"], "integration")
        finally:
            settings.whatsapp_access_token = old_token
            settings.whatsapp_phone_number_id = old_number

            async def _cleanup_wa():
                async with SessionLocal() as session:
                    await session.execute(delete(Integration).where(
                        Integration.tenant_id == self.tenant_c))
                    clinic = (await session.execute(
                        select(Clinic).where(Clinic.id == self.clinic_c_id)
                    )).scalar_one()
                    clinic.whatsapp_phone_number_id = None
                    await session.commit()

            _run(_cleanup_wa())


if __name__ == "__main__":
    unittest.main()
