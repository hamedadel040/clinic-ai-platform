"""Desktop offline sync tests — delta pull, deletes/tombstones, and
idempotent replay of every mutating call the desktop outbox makes.

Runs against the local dev SQLite database (``var/clinic.db``), like
test_dashboard_api.py: seeds one tenant + owner, exercises the API
over HTTP, then deletes everything it created.
"""

import asyncio
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from sqlalchemy import delete, select

import app.main
from app.core.db import SessionLocal
from app.core.security import hash_password
from app.modules.ai.agents.clinic.models import (
    Appointment,
    Clinic,
    ClinicAgentJob,
    ClinicService,
    Doctor,
    Patient,
    SyncDeletion,
    WaitlistEntry,
)
from app.modules.conversations.models import Conversation, Message
from app.modules.customers.models import Customer
from app.modules.identity.models import StaffInvitation, Tenant, TenantUser, User


def _run(coro):
    return asyncio.run(coro)


class TestSyncDelta(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = app.main.app
        cls.client = TestClient(cls.app)
        from app.core.db import init_db
        _run(init_db())
        cls.tenant = uuid.uuid4()
        cls.owner_id = uuid.uuid4()
        cls.clinic_id = None
        cls._n = 0

        async def _seed():
            async with SessionLocal() as session:
                session.add(Tenant(id=cls.tenant, name="sync-t", lifecycle_state="active"))
                session.add(User(id=cls.owner_id, email="sync-owner@example.com",
                                 full_name="Sync Owner", password_hash=hash_password("password-sync"),
                                 is_active=True, auth_version=0))
                session.add(TenantUser(tenant_id=cls.tenant, user_id=cls.owner_id, role_code="owner"))
                clinic = Clinic(tenant_id=cls.tenant, name="Sync Clinic", specialty="dental",
                                timezone="Asia/Riyadh", currency="SAR",
                                # All-week hours so a future slot always
                                # validates, whatever weekday the test runs on.
                                working_hours=[
                                    {"weekday": d, "open": "09:00", "close": "17:00"}
                                    for d in range(0, 7)
                                ])
                session.add(clinic)
                await session.flush()
                cls.clinic_id = clinic.id
                await session.commit()

        _run(_seed())

    @classmethod
    def tearDownClass(cls):
        async def _cleanup():
            async with SessionLocal() as session:
                t = cls.tenant
                await session.execute(delete(SyncDeletion).where(SyncDeletion.tenant_id == t))
                await session.execute(delete(ClinicAgentJob).where(ClinicAgentJob.tenant_id == t))
                await session.execute(delete(Appointment).where(Appointment.tenant_id == t))
                await session.execute(delete(WaitlistEntry).where(WaitlistEntry.tenant_id == t))
                await session.execute(delete(Patient).where(Patient.tenant_id == t))
                await session.execute(delete(ClinicService).where(ClinicService.tenant_id == t))
                await session.execute(delete(Doctor).where(Doctor.tenant_id == t))
                await session.execute(delete(StaffInvitation).where(StaffInvitation.tenant_id == t))
                await session.execute(delete(Message).where(Message.tenant_id == t))
                await session.execute(delete(Conversation).where(Conversation.tenant_id == t))
                await session.execute(delete(Customer).where(Customer.tenant_id == t))
                await session.execute(delete(Clinic).where(Clinic.tenant_id == t))
                await session.execute(delete(TenantUser).where(TenantUser.tenant_id == t))
                await session.execute(delete(User).where(User.id == cls.owner_id))
                # Users registered by the staff tests (extra tenant too).
                extra = (await session.execute(
                    select(User).where(User.email.like("sync-staff-%@example.com"))
                )).scalars().all()
                for u in extra:
                    await session.execute(delete(TenantUser).where(TenantUser.user_id == u.id))
                    await session.execute(delete(User).where(User.id == u.id))
                await session.execute(delete(Tenant).where(Tenant.id == cls.tenant))
                await session.commit()

        _run(_cleanup())

    # ------------------------------------------------------------ helpers
    @classmethod
    def _uniq(cls, prefix):
        cls._n += 1
        return f"{prefix}-{cls._n}-{uuid.uuid4().hex[:8]}"

    @classmethod
    def _next(cls):
        """Shared monotonic counter (unittest makes a new instance per
        test, so an instance attribute would repeat across tests)."""
        cls._n += 1
        return cls._n

    def _login(self, email, password):
        resp = self.client.post("/api/auth/login", json={"email": email, "password": password})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["access_token"]

    @property
    def _owner(self):
        return {"Authorization": f"Bearer {self._login('sync-owner@example.com', 'password-sync')}"}

    def _delta(self, since=None, limit=None):
        params = {}
        if since is not None:
            params["since"] = since
        if limit is not None:
            params["limit"] = limit
        resp = self.client.get("/api/sync/delta", headers=self._owner, params=params)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def _future_slot(self):
        """A distinct future clinic-local slot, inside working hours.

        Each call moves to the next slot (30 min steps from 10:00, a
        new day every 6 calls) — two doctor-less confirmed bookings at
        the same slot would 409 on overlap, so tests must not reuse one.
        """
        n = type(self)._next()
        tz = ZoneInfo("Asia/Riyadh")
        day = (datetime.now(tz) + timedelta(days=1 + (n - 1) // 6)).date()
        hour = 10 + (n - 1) % 6
        start = datetime(day.year, day.month, day.day, hour, 0, tzinfo=tz)
        return start.isoformat()

    def _make_patient(self, phone=None):
        if phone is None:
            phone = f"+9665000{type(self)._next():04d}"
        resp = self.client.post("/api/patients", headers=self._owner,
                                json={"phone": phone, "name": "Delta Patient"})
        self.assertEqual(resp.status_code, 201, resp.text)
        return resp.json()

    def _make_service(self, name=None):
        resp = self.client.post(f"/api/clinics/{self.clinic_id}/services",
                                headers=self._owner,
                                json={"name": name or self._uniq("Service"), "price": 100})
        self.assertEqual(resp.status_code, 201, resp.text)
        return resp.json()

    def _make_doctor(self, name=None):
        resp = self.client.post(f"/api/clinics/{self.clinic_id}/doctors",
                                headers=self._owner,
                                json={"name": name or self._uniq("Dr")})
        self.assertEqual(resp.status_code, 201, resp.text)
        return resp.json()

    def _make_appointment(self, phone="+966500000100", key=None):
        body = {"patient_phone": phone, "patient_name": "Delta Patient",
                "starts_at": self._future_slot(), "status": "confirmed"}
        if key:
            body["idempotency_key"] = key
        resp = self.client.post("/api/appointments", headers=self._owner, json=body)
        self.assertEqual(resp.status_code, 201, resp.text)
        return resp.json()

    def _seed_conversation(self, phone="+966500000200"):
        conv_id = uuid.uuid4()
        cust_id = uuid.uuid4()

        async def _seed():
            async with SessionLocal() as session:
                session.add(Customer(id=cust_id, tenant_id=self.tenant,
                                     name="Delta Chat", phone=phone))
                session.add(Conversation(
                    id=conv_id, tenant_id=self.tenant, customer_id=cust_id,
                    channel="whatsapp", status="open",
                    last_message_at=datetime.now(UTC),
                    last_customer_message_at=datetime.now(UTC)))
                session.add(Message(
                    tenant_id=self.tenant, conversation_id=conv_id,
                    channel="whatsapp", direction="inbound", sender_type="customer",
                    body="hello from delta", status="received"))
                await session.commit()

        _run(_seed())
        return conv_id

    # ------------------------------------------------------------ delta
    def test_delta_full_pull(self):
        patient = self._make_patient()
        service = self._make_service()
        doctor = self._make_doctor()
        appt = self._make_appointment()
        conv_id = self._seed_conversation()
        wait = self.client.post("/api/waitlist", headers=self._owner,
                                json={"patient_phone": "+966500000201"})
        self.assertEqual(wait.status_code, 201, wait.text)
        inv = self.client.post("/api/invitations", headers=self._owner,
                               json={"email": self._uniq("invite") + "@example.com",
                                     "staff_role": "reception"})
        self.assertEqual(inv.status_code, 201, inv.text)

        body = self._delta()
        self.assertIsNotNone(body["clinic"])
        self.assertIsNotNone(body["agent_config"])
        self.assertIn("server_time", body)
        self.assertEqual(body["clinic_id"], str(self.clinic_id))
        self.assertTrue(any(p["id"] == patient["id"] for p in body["patients"]))
        self.assertTrue(any(s["id"] == service["id"] for s in body["services"]))
        self.assertTrue(any(d["id"] == doctor["id"] for d in body["doctors"]))
        self.assertTrue(any(a["id"] == appt["id"] for a in body["appointments"]))
        # A confirmed appointment enqueues its confirmation + reminder jobs.
        self.assertTrue(any(j["appointment_id"] == appt["id"] for j in body["jobs"]))
        self.assertTrue(any(w["id"] == wait.json()["id"] for w in body["waitlist"]))
        self.assertTrue(any(i["id"] == inv.json()["id"] for i in body["invitations"]))
        self.assertTrue(any(c["id"] == str(conv_id) for c in body["conversations"]))
        self.assertTrue(any(m["conversation_id"] == str(conv_id) for m in body["messages"]))
        self.assertEqual(body["deleted"].keys(),
                         {"services", "doctors", "staff", "invitations",
                          "jobs", "conversations", "messages"})
        self.assertFalse(any(body["truncated"].values()))

    def test_delta_since_only_changed(self):
        before = self._delta()
        watermark = before["server_time"]
        patient = self._make_patient()
        appt = self._make_appointment(phone="+966500000110")
        cancelled = self.client.patch(f"/api/appointments/{appt['id']}",
                                      headers=self._owner, json={"status": "cancelled"})
        self.assertEqual(cancelled.status_code, 200, cancelled.text)

        body = self._delta(since=watermark)
        self.assertIsNone(body["clinic"])
        self.assertIsNone(body["agent_config"])
        self.assertEqual([p["id"] for p in body["patients"]], [patient["id"]])
        self.assertEqual([a["id"] for a in body["appointments"]], [appt["id"]])
        self.assertEqual(body["appointments"][0]["status"], "cancelled")
        self.assertEqual(body["services"], [])
        self.assertEqual(body["doctors"], [])
        # The appointment's own jobs (created after the watermark);
        # cancel flips every pending job to "cancelled" (review-2 P1-3)
        # instead of hard-deleting the two reminders, so they surface
        # in the jobs section with their new status and no tombstones
        # are needed — the rows are still there, visible via updated_at.
        self.assertEqual({j["appointment_id"] for j in body["jobs"]}, {appt["id"]})
        self.assertTrue(body["jobs"])
        # Every pre-existing job was flipped to "cancelled"; a
        # waitlist_offer created by the cancel itself (if an earlier
        # test left a waiting entry for this clinic) is pending by
        # design — the offer is armed AFTER the pending jobs are
        # cancelled, so it survives the cancel.
        self.assertTrue(all(
            j["status"] == "cancelled"
            for j in body["jobs"] if j["kind"] != "waitlist_offer"
        ))
        self.assertTrue(all(
            j["status"] == "pending"
            for j in body["jobs"] if j["kind"] == "waitlist_offer"
        ))
        self.assertEqual(body["deleted"]["jobs"], [])
        # The next watermark moves forward.
        self.assertGreater(body["server_time"], watermark)

    def test_delta_job_status_change(self):
        appt = self._make_appointment(phone="+966500000120")
        before = self._delta()
        watermark = before["server_time"]

        async def _flip():
            async with SessionLocal() as session:
                job = (await session.execute(
                    select(ClinicAgentJob).where(
                        ClinicAgentJob.tenant_id == self.tenant,
                        ClinicAgentJob.appointment_id == uuid.UUID(appt["id"]),
                        ClinicAgentJob.kind == "booking_confirmation",
                    )
                )).scalar_one()
                job.status = "done"
                await session.commit()
                return job.id

        job_id = _run(_flip())
        body = self._delta(since=watermark)
        changed = [j for j in body["jobs"] if j["id"] == str(job_id)]
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["status"], "done")

    def test_delta_message_status_change_via_receipt(self):
        """A Core-UPDATE receipt (apply_status_updates) must move the
        message's updated_at, or the delta feed would never see
        sent → delivered → read."""
        conv_id = self._seed_conversation(phone="+966500000210")
        msg_id = uuid.uuid4()
        provider_id = "wamid." + uuid.uuid4().hex

        async def _seed_outbound():
            async with SessionLocal() as session:
                session.add(Message(
                    id=msg_id, tenant_id=self.tenant, conversation_id=conv_id,
                    channel="whatsapp", direction="outbound", sender_type="agent",
                    body="receipt me", status="sent",
                    channel_message_id=provider_id))
                await session.commit()

        _run(_seed_outbound())
        before = self._delta()
        watermark = before["server_time"]

        from app.modules.conversations.gateway.ingest import IngestService

        async def _receipt():
            async with SessionLocal() as session:
                await IngestService.apply_status_updates(
                    session, self.tenant,
                    [SimpleNamespace(channel_message_id=provider_id,
                                     status="delivered", error=None)])
                await session.commit()

        _run(_receipt())
        body = self._delta(since=watermark)
        changed = [m for m in body["messages"] if m["id"] == str(msg_id)]
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["status"], "delivered")

    def test_delta_message_status_change_via_worker_settle(self):
        """The worker's Core-UPDATE settle path stamps updated_at too."""
        conv_id = self._seed_conversation(phone="+966500000211")
        msg_id = uuid.uuid4()

        async def _seed_queued():
            async with SessionLocal() as session:
                session.add(Message(
                    id=msg_id, tenant_id=self.tenant, conversation_id=conv_id,
                    channel="whatsapp", direction="outbound", sender_type="agent",
                    body="settle me", status="queued"))
                await session.commit()

        _run(_seed_queued())
        before = self._delta()
        watermark = before["server_time"]

        from app.modules.conversations.worker import _settle

        async def _do_settle():
            async with SessionLocal() as session:
                await _settle(session, msg_id, status="failed",
                              send_attempts=1, next_attempt_at=None,
                              error="no credentials")
                await session.commit()

        _run(_do_settle())
        body = self._delta(since=watermark)
        changed = [m for m in body["messages"] if m["id"] == str(msg_id)]
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["status"], "failed")

    def test_delta_agent_config_change(self):
        before = self._delta()
        watermark = before["server_time"]
        resp = self.client.patch("/api/agent/config", headers=self._owner,
                                 json={"greeting": "delta greeting"})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = self._delta(since=watermark)
        self.assertIsNotNone(body["clinic"])
        self.assertIsNotNone(body["agent_config"])
        self.assertEqual(body["agent_config"]["greeting"], "delta greeting")

    def test_delta_faq_only_change_surfaces_agent_config(self):
        """A faq-only agent-config save moves no clinic column — the
        delta must still report the settings change (faq rows carry it)."""
        before = self._delta()
        watermark = before["server_time"]
        resp = self.client.patch("/api/agent/config", headers=self._owner,
                                 json={"faq": [{"q": "delta q?", "a": "delta a"}]})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = self._delta(since=watermark)
        self.assertIsNotNone(body["agent_config"])
        self.assertIn({"q": "delta q?", "a": "delta a"}, body["agent_config"]["faq"])

    def test_delta_invalid_since(self):
        resp = self.client.get("/api/sync/delta", headers=self._owner,
                               params={"since": "not-a-date"})
        self.assertEqual(resp.status_code, 422)

    def test_delta_requires_auth_and_is_tenant_scoped(self):
        anon = self.client.get("/api/sync/delta")
        self.assertEqual(anon.status_code, 401)
        # Another tenant's delta never contains this tenant's rows.
        other = self.client.post("/api/auth/register", json={
            "email": self._uniq("other") + "@example.com", "password": "password-other",
            "full_name": "Other", "clinic_name": "Other Clinic"})
        self.assertEqual(other.status_code, 201, other.text)
        headers = {"Authorization": f"Bearer {other.json()['access_token']}"}
        body = self.client.get("/api/sync/delta", headers=headers).json()
        self.assertEqual(body["patients"], [])
        self.assertEqual(body["appointments"], [])
        # Clean up the extra tenant the register created.
        async def _drop():
            async with SessionLocal() as session:
                tid = uuid.UUID(other.json()["tenant_id"])
                other_clinic = (await session.execute(
                    select(Clinic).where(Clinic.tenant_id == tid))).scalar_one_or_none()
                if other_clinic is not None:
                    await session.execute(delete(ClinicService).where(
                        ClinicService.clinic_id == other_clinic.id))
                    await session.execute(delete(Doctor).where(
                        Doctor.clinic_id == other_clinic.id))
                await session.execute(delete(Clinic).where(Clinic.tenant_id == tid))
                await session.execute(delete(TenantUser).where(TenantUser.tenant_id == tid))
                await session.execute(delete(Tenant).where(Tenant.id == tid))
                await session.execute(delete(User).where(
                    User.email == other.json()["user"]["email"]))
                await session.commit()
        _run(_drop())

    def test_delta_truncated_flag(self):
        self._make_patient()
        self._make_patient()
        body = self._delta(limit=1)
        self.assertTrue(body["truncated"]["patients"])
        self.assertEqual(len(body["patients"]), 1)

    # ------------------------------------------------------------ deletes
    def test_delta_deletes_services_and_doctors(self):
        before = self._delta()
        watermark = before["server_time"]
        service = self._make_service()
        doctor = self._make_doctor()
        gone_s = self.client.delete(f"/api/services/{service['id']}", headers=self._owner)
        self.assertEqual(gone_s.status_code, 200, gone_s.text)
        gone_d = self.client.delete(f"/api/doctors/{doctor['id']}", headers=self._owner)
        self.assertEqual(gone_d.status_code, 200, gone_d.text)
        body = self._delta(since=watermark)
        self.assertIn(service["id"], body["deleted"]["services"])
        self.assertIn(doctor["id"], body["deleted"]["doctors"])
        self.assertFalse(any(s["id"] == service["id"] for s in body["services"]))
        self.assertFalse(any(d["id"] == doctor["id"] for d in body["doctors"]))
        # A second delete is a 404 (row already gone) — the outbox
        # treats that as "already applied".
        again = self.client.delete(f"/api/services/{service['id']}", headers=self._owner)
        self.assertEqual(again.status_code, 404)

    def test_delta_clinic_patch_replace_tombstones(self):
        old = self._make_service(name="Replace Me")
        before = self._delta()
        watermark = before["server_time"]
        resp = self.client.patch(f"/api/clinics/{self.clinic_id}", headers=self._owner,
                                 json={"patch": {"services": [
                                     {"name": "Replacement Service", "price": 50}]}})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = self._delta(since=watermark)
        self.assertIn(old["id"], body["deleted"]["services"])
        self.assertTrue(any(s["name"] == "Replacement Service" for s in body["services"]))

    def test_delta_deletes_staff_and_invitation(self):
        # Staff: a user row + membership, then remove the membership.
        email = self._uniq("sync-staff") + "@example.com"
        user_id = uuid.uuid4()

        async def _seed_user():
            async with SessionLocal() as session:
                session.add(User(id=user_id, email=email, full_name="Sync Staff",
                                 password_hash=hash_password("password-staff"),
                                 is_active=True, auth_version=0))
                await session.commit()

        _run(_seed_user())
        assigned = self.client.post("/api/staff", headers=self._owner,
                                    json={"email": email, "clinic_id": str(self.clinic_id),
                                          "staff_role": "reception"})
        self.assertEqual(assigned.status_code, 200, assigned.text)
        before = self._delta()
        watermark = before["server_time"]
        membership_id = [s for s in before["staff"] if s["user_id"] == str(user_id)][0]["id"]
        removed = self.client.delete(f"/api/staff/{user_id}?clinic_id={self.clinic_id}",
                                     headers=self._owner)
        self.assertEqual(removed.status_code, 200, removed.text)
        inv = self.client.post("/api/invitations", headers=self._owner,
                               json={"email": self._uniq("inv") + "@example.com",
                                     "staff_role": "reception"})
        self.assertEqual(inv.status_code, 201, inv.text)
        revoked = self.client.delete(f"/api/invitations/{inv.json()['id']}",
                                     headers=self._owner)
        self.assertEqual(revoked.status_code, 200, revoked.text)
        body = self._delta(since=watermark)
        self.assertIn(membership_id, body["deleted"]["staff"])
        self.assertIn(inv.json()["id"], body["deleted"]["invitations"])
        self.assertFalse(any(s["id"] == membership_id for s in body["staff"]))

    def test_delta_soft_deleted_conversation(self):
        conv_id = self._seed_conversation(phone="+966500000220")
        before = self._delta()
        watermark = before["server_time"]

        async def _soft_delete():
            async with SessionLocal() as session:
                conv = (await session.execute(
                    select(Conversation).where(Conversation.id == conv_id))).scalar_one()
                conv.deleted_at = datetime.now(UTC)
                await session.commit()

        _run(_soft_delete())
        body = self._delta(since=watermark)
        self.assertIn(str(conv_id), body["deleted"]["conversations"])
        self.assertFalse(any(c["id"] == str(conv_id) for c in body["conversations"]))

    # ------------------------------------------------------------ idempotent replay
    def test_appointment_create_idempotent_replay(self):
        key = self._uniq("appt-key")
        first = self._make_appointment(phone="+966500000130", key=key)
        second = self.client.post("/api/appointments", headers=self._owner, json={
            "patient_phone": "+966500000130", "patient_name": "Delta Patient",
            "starts_at": self._future_slot(), "status": "confirmed",
            "idempotency_key": key})
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["id"], first["id"])

        async def _count():
            async with SessionLocal() as session:
                rows = (await session.execute(
                    select(Appointment).where(
                        Appointment.tenant_id == self.tenant,
                        Appointment.idempotency_key == key))).scalars().all()
                return len(rows)

        self.assertEqual(_run(_count()), 1)

    def test_patient_create_idempotent_replay(self):
        key = self._uniq("patient-key")
        phone = "+966500000131"
        first = self.client.post("/api/patients", headers=self._owner,
                                 json={"phone": phone, "name": "Replay",
                                       "idempotency_key": key})
        self.assertEqual(first.status_code, 201, first.text)
        second = self.client.post("/api/patients", headers=self._owner,
                                  json={"phone": phone, "name": "Replay",
                                        "idempotency_key": key})
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["id"], first.json()["id"])
        # No key, same phone: still the old 409.
        dup = self.client.post("/api/patients", headers=self._owner,
                               json={"phone": phone, "name": "Someone Else"})
        self.assertEqual(dup.status_code, 409)
        self.assertIn("X-Existing-Id", dup.headers)

    def test_service_and_doctor_create_idempotent_replay(self):
        skey = self._uniq("svc-key")
        first = self.client.post(f"/api/clinics/{self.clinic_id}/services",
                                 headers=self._owner,
                                 json={"name": "Replay Service", "idempotency_key": skey})
        self.assertEqual(first.status_code, 201, first.text)
        second = self.client.post(f"/api/clinics/{self.clinic_id}/services",
                                  headers=self._owner,
                                  json={"name": "Replay Service", "idempotency_key": skey})
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["id"], first.json()["id"])

        dkey = self._uniq("doc-key")
        dfirst = self.client.post(f"/api/clinics/{self.clinic_id}/doctors",
                                  headers=self._owner,
                                  json={"name": "Replay Doctor", "idempotency_key": dkey})
        self.assertEqual(dfirst.status_code, 201, dfirst.text)
        dsecond = self.client.post(f"/api/clinics/{self.clinic_id}/doctors",
                                   headers=self._owner,
                                   json={"name": "Replay Doctor", "idempotency_key": dkey})
        self.assertEqual(dsecond.status_code, 200, dsecond.text)
        self.assertEqual(dsecond.json()["id"], dfirst.json()["id"])

    def test_waitlist_create_idempotent_replay(self):
        key = self._uniq("wait-key")
        first = self.client.post("/api/waitlist", headers=self._owner,
                                 json={"patient_phone": "+966500000132",
                                       "idempotency_key": key})
        self.assertEqual(first.status_code, 201, first.text)
        second = self.client.post("/api/waitlist", headers=self._owner,
                                  json={"patient_phone": "+966500000132",
                                        "idempotency_key": key})
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["id"], first.json()["id"])

    def test_staff_reply_idempotent_replay(self):
        conv_id = self._seed_conversation(phone="+966500000230")
        key = self._uniq("reply-key")
        first = self.client.post(f"/api/conversations/{conv_id}/messages",
                                 headers=self._owner,
                                 json={"body": "reply once", "idempotency_key": key})
        self.assertEqual(first.status_code, 201, first.text)
        second = self.client.post(f"/api/conversations/{conv_id}/messages",
                                  headers=self._owner,
                                  json={"body": "reply once", "idempotency_key": key})
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["message"]["id"], first.json()["message"]["id"])

        async def _count():
            async with SessionLocal() as session:
                rows = (await session.execute(
                    select(Message).where(
                        Message.tenant_id == self.tenant,
                        Message.idempotency_key == key))).scalars().all()
                return len(rows)

        self.assertEqual(_run(_count()), 1)

    def test_appointment_patch_idempotent_replay_no_double_offer(self):
        # A waiting entry, so a cancel offers the freed slot.
        self.client.post("/api/waitlist", headers=self._owner,
                         json={"patient_phone": "+966500000140"})
        appt = self._make_appointment(phone="+966500000141")
        key = self._uniq("patch-key")
        first = self.client.patch(f"/api/appointments/{appt['id']}", headers=self._owner,
                                  json={"status": "cancelled", "idempotency_key": key})
        self.assertEqual(first.status_code, 200, first.text)
        second = self.client.patch(f"/api/appointments/{appt['id']}", headers=self._owner,
                                   json={"status": "cancelled", "idempotency_key": key})
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["status"], "cancelled")

        async def _offers():
            async with SessionLocal() as session:
                rows = (await session.execute(
                    select(ClinicAgentJob).where(
                        ClinicAgentJob.tenant_id == self.tenant,
                        ClinicAgentJob.appointment_id == uuid.UUID(appt["id"]),
                        ClinicAgentJob.kind == "waitlist_offer"))).scalars().all()
                return len(rows)

        self.assertEqual(_run(_offers()), 1)

        # Same cancel twice WITHOUT a key: the transition guard still
        # offers the freed slot exactly once.
        appt2 = self._make_appointment(phone="+966500000142")
        self.client.patch(f"/api/appointments/{appt2['id']}", headers=self._owner,
                          json={"status": "cancelled"})
        self.client.patch(f"/api/appointments/{appt2['id']}", headers=self._owner,
                          json={"status": "cancelled"})

        async def _offers2():
            async with SessionLocal() as session:
                rows = (await session.execute(
                    select(ClinicAgentJob).where(
                        ClinicAgentJob.tenant_id == self.tenant,
                        ClinicAgentJob.appointment_id == uuid.UUID(appt2["id"]),
                        ClinicAgentJob.kind == "waitlist_offer"))).scalars().all()
                return len(rows)

        self.assertEqual(_run(_offers2()), 1)

    # ------------------------------------------------------------ list ?since= + unchanged shapes
    def test_list_since_filters(self):
        before = self._delta()
        watermark = before["server_time"]
        patient = self._make_patient()
        service = self._make_service()
        doctor = self._make_doctor()
        appt = self._make_appointment(phone="+966500000150")
        conv_id = self._seed_conversation(phone="+966500000240")

        def _get(path):
            resp = self.client.get(path, headers=self._owner,
                                   params={"since": watermark})
            self.assertEqual(resp.status_code, 200, resp.text)
            return resp.json()

        self.assertEqual([p["id"] for p in _get("/api/patients")["patients"]],
                         [patient["id"]])
        self.assertEqual([a["id"] for a in _get("/api/appointments")["appointments"]],
                         [appt["id"]])
        self.assertEqual([s["id"] for s in
                          _get(f"/api/clinics/{self.clinic_id}/services")["services"]],
                         [service["id"]])
        self.assertEqual([d["id"] for d in
                          _get(f"/api/clinics/{self.clinic_id}/doctors")["doctors"]],
                         [doctor["id"]])
        self.assertEqual([c["id"] for c in _get("/api/conversations")["conversations"]],
                         [str(conv_id)])
        # The appointment's own jobs (confirmation + reminders — the
        # 24h one is skipped when it would already be in the past, so
        # assert the set, not the count).
        job_appts = [j["appointment_id"] for j in _get("/api/jobs")["jobs"]]
        self.assertTrue(job_appts)
        self.assertEqual(set(job_appts), {appt["id"]})
        self.assertEqual(_get("/api/waitlist")["entries"], [])
        self.assertEqual(_get("/api/invitations")["invitations"], [])
        self.assertEqual(_get("/api/staff"), [])

    def test_thread_since_returns_only_newer_messages(self):
        conv_id = self._seed_conversation(phone="+966500000250")
        thread = self.client.get(f"/api/conversations/{conv_id}/messages",
                                 headers=self._owner)
        first_created = thread.json()["messages"][0]["created_at"]
        reply = self.client.post(f"/api/conversations/{conv_id}/messages",
                                 headers=self._owner, json={"body": "newer reply"})
        self.assertEqual(reply.status_code, 201, reply.text)
        after = self.client.get(f"/api/conversations/{conv_id}/messages",
                                headers=self._owner, params={"since": first_created})
        self.assertEqual(after.status_code, 200, after.text)
        self.assertEqual([m["body"] for m in after.json()["messages"]], ["newer reply"])

    def test_existing_endpoint_shapes_unchanged(self):
        patient = self._make_patient()
        listed = self.client.get("/api/patients", headers=self._owner)
        self.assertEqual(listed.status_code, 200)
        mine = [p for p in listed.json()["patients"] if p["id"] == patient["id"]][0]
        self.assertEqual(set(mine.keys()),
                         {"id", "clinic_id", "phone", "name", "visits",
                          "last_visit", "notes", "created_at"})
        got = self.client.get(f"/api/patients/{patient['id']}", headers=self._owner)
        self.assertEqual(set(got.json().keys()),
                         {"id", "clinic_id", "phone", "name", "visits",
                          "last_visit", "notes", "created_at"})
        # Appointment shape keeps its keys (incl. the pre-existing updated_at).
        appt = self._make_appointment(phone="+966500000160")
        one = self.client.get(f"/api/appointments/{appt['id']}", headers=self._owner)
        self.assertEqual(set(one.json().keys()),
                         {"id", "clinic_id", "patient_phone", "patient_name",
                          "doctor_id", "doctor_name", "service_id", "service_name",
                          "price", "starts_at", "ends_at", "status", "source",
                          "notes", "conversation_id", "preferred_time",
                          "created_at", "updated_at"})
        # Staff list rows keep their shape.
        staff = self.client.get("/api/staff", headers=self._owner)
        self.assertEqual(staff.status_code, 200)
        self.assertEqual(set(staff.json()[0].keys()),
                         {"id", "user_id", "email", "name", "clinic_id",
                          "staff_role", "active", "created_at"})
