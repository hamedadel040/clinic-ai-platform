"""Sale-readiness dashboard gaps (Section 2) — backend tests.

Covers the seven items: open-thread refresh needs no backend change
(the dashboard polls), but the other six do:

* ``last_preview`` on ``GET /api/conversations`` (+ single get).
* Manual booking through ``POST /api/appointments`` honours the
  service's ``duration_minutes`` for ``ends_at``.
* Service ``duration_minutes`` + doctor ``working_hours`` / ``days_off``
  survive the ``PATCH /api/clinics/{id}`` replace (they used to be
  dropped) and validate (422 on malformed rows).
* Owner staff management: the clinic owner (not just the platform
  admin) can link / re-role / remove their own staff — never another
  owner, never themselves, never another clinic, never the
  ``owner``/admin roles.
* Staff invitations: create / list / lookup / accept / resend / revoke,
  with the mailer-configured path proven against a fake SMTP server
  and the unconfigured path reporting ``email_sent: false`` + the
  invite link to share by hand.

Runs against the local dev SQLite database (``var/clinic.db``), like
``test_dashboard_api.py``: seeds two tenants + an admin, exercises
the API over HTTP, then deletes everything it created.
"""

import asyncio
import re
import socketserver
import threading
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from email.parser import BytesParser
from email.policy import default as default_policy
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
from sqlalchemy import delete, select

import app.main
from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.mailer import (
    build_invitation_email,
    build_invitation_link,
    mailer_configured,
    send_staff_invitation_email,
)
from app.core.security import hash_password
from app.modules.ai.agents.clinic.models import (
    Appointment,
    Clinic,
    ClinicAgentJob,
    ClinicService,
    Doctor,
)
from app.modules.conversations.models import Conversation, Message
from app.modules.customers.models import Customer
from app.modules.identity.models import StaffInvitation, Tenant, TenantUser, User


def _run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------- fake SMTP
# Minimal SMTP (same shape as tests/test_password_reset_mailer.py on the
# mailer branch): EHLO/HELO, MAIL, RCPT, DATA, RSET, NOOP, QUIT.


class _SMTPHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.wfile.write(b"220 fake-smtp ready\r\n")
        mail_from = None
        rcpts: list[str] = []
        data = bytearray()
        in_data = False
        while True:
            line = self.rfile.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip("\r\n")
            upper = text.upper()
            if in_data:
                if text == ".":
                    self.server.messages.append(
                        (mail_from, list(rcpts), bytes(data))
                    )
                    in_data = False
                    data = bytearray()
                    self.wfile.write(b"250 OK\r\n")
                else:
                    data += line
                continue
            if upper.startswith("EHLO") or upper.startswith("HELO"):
                self.wfile.write(b"250-fake\r\n250 8BITMIME\r\n")
            elif upper.startswith("MAIL FROM:"):
                mail_from = text[len("MAIL FROM:"):].strip()
                self.wfile.write(b"250 OK\r\n")
            elif upper.startswith("RCPT TO:"):
                rcpts.append(text[len("RCPT TO:"):].strip())
                self.wfile.write(b"250 OK\r\n")
            elif upper == "DATA":
                in_data = True
                self.wfile.write(b"354 End data\r\n")
            elif upper == "RSET":
                mail_from, rcpts, data, in_data = None, [], bytearray(), False
                self.wfile.write(b"250 OK\r\n")
            elif upper == "NOOP":
                self.wfile.write(b"250 OK\r\n")
            elif upper == "QUIT":
                self.wfile.write(b"221 Bye\r\n")
                return
            else:
                self.wfile.write(b"502 Command not implemented\r\n")


class FakeSMTPServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self):
        self.messages: list[tuple] = []
        super().__init__(("127.0.0.1", 0), _SMTPHandler)
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return self.server_address[1]

    def stop(self):
        self.shutdown()
        self.server_close()


TOKEN_RE = re.compile(r"register\?invite=([A-Za-z0-9_\-\.~%]+)")


def _token_from_url(url: str) -> str:
    return parse_qs(urlparse(url).query)["invite"][0]


class TestDashGaps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = app.main.app
        cls.client = TestClient(cls.app)
        from app.core.db import init_db
        _run(init_db())
        cls.tenant_a = uuid.uuid4()
        cls.tenant_b = uuid.uuid4()
        cls.owner_a_id = uuid.uuid4()
        cls.reception_a_id = uuid.uuid4()
        cls.owner_b_id = uuid.uuid4()
        cls.admin_id = uuid.uuid4()
        cls.manager_a_id = uuid.uuid4()
        cls.existing_id = uuid.uuid4()
        cls.clinic_a_id = None
        cls.clinic_b_id = None

        async def _seed():
            async with SessionLocal() as session:
                for tenant_id in (cls.tenant_a, cls.tenant_b):
                    session.add(Tenant(id=tenant_id, name="t", lifecycle_state="active"))
                session.add(User(id=cls.owner_a_id, email="gaps-owner-a@example.com",
                                 full_name="Owner A", password_hash=hash_password("password-one"),
                                 is_active=True, auth_version=0))
                session.add(User(id=cls.reception_a_id, email="gaps-reception-a@example.com",
                                 full_name="Reception A", password_hash=hash_password("password-two"),
                                 is_active=True, auth_version=0))
                session.add(User(id=cls.owner_b_id, email="gaps-owner-b@example.com",
                                 full_name="Owner B", password_hash=hash_password("password-three"),
                                 is_active=True, auth_version=0))
                session.add(User(id=cls.admin_id, email="gaps-admin@example.com",
                                 full_name="Admin", password_hash=hash_password("password-admin"),
                                 is_active=True, auth_version=0, is_admin=True))
                # Registered but not a member anywhere yet (link target).
                session.add(User(id=cls.manager_a_id, email="gaps-manager-a@example.com",
                                 full_name="Manager A", password_hash=hash_password("password-four"),
                                 is_active=True, auth_version=0))
                # Registered, has a password (accept-with-existing-account).
                session.add(User(id=cls.existing_id, email="gaps-existing@example.com",
                                 full_name="Existing", password_hash=hash_password("password-five"),
                                 is_active=True, auth_version=0))
                session.add(TenantUser(tenant_id=cls.tenant_a, user_id=cls.owner_a_id, role_code="owner"))
                session.add(TenantUser(tenant_id=cls.tenant_a, user_id=cls.reception_a_id, role_code="reception"))
                session.add(TenantUser(tenant_id=cls.tenant_b, user_id=cls.owner_b_id, role_code="owner"))
                clinic_a = Clinic(tenant_id=cls.tenant_a, name="Gaps Clinic A", specialty="dental",
                                  timezone="Asia/Riyadh", currency="SAR")
                clinic_b = Clinic(tenant_id=cls.tenant_b, name="Gaps Clinic B", specialty="derma",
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
                await session.execute(delete(ClinicService).where(ClinicService.tenant_id.in_(tenants)))
                await session.execute(delete(Doctor).where(Doctor.tenant_id.in_(tenants)))
                await session.execute(delete(Message).where(Message.tenant_id.in_(tenants)))
                await session.execute(delete(Conversation).where(Conversation.tenant_id.in_(tenants)))
                await session.execute(delete(Customer).where(Customer.tenant_id.in_(tenants)))
                await session.execute(delete(StaffInvitation).where(StaffInvitation.tenant_id.in_(tenants)))
                await session.execute(delete(Clinic).where(Clinic.tenant_id.in_(tenants)))
                await session.execute(delete(TenantUser).where(TenantUser.tenant_id.in_(tenants)))
                await session.execute(delete(User).where(User.id.in_(
                    [cls.owner_a_id, cls.reception_a_id, cls.owner_b_id,
                     cls.admin_id, cls.manager_a_id, cls.existing_id])))
                # Users created by the accept flow.
                for email in ("gaps-invitee@example.com", "gaps-resend@example.com",
                              "gaps-mailer@example.com"):
                    row = (await session.execute(
                        select(User).where(User.email == email))).scalar_one_or_none()
                    if row is not None:
                        await session.execute(delete(TenantUser).where(TenantUser.user_id == row.id))
                        await session.execute(delete(User).where(User.id == row.id))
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
        return {"Authorization": f"Bearer {self._login('gaps-owner-a@example.com', 'password-one')}"}

    @property
    def _reception_a(self):
        return {"Authorization": f"Bearer {self._login('gaps-reception-a@example.com', 'password-two')}"}

    @property
    def _owner_b(self):
        return {"Authorization": f"Bearer {self._login('gaps-owner-b@example.com', 'password-three')}"}

    @property
    def _admin(self):
        return {"Authorization": f"Bearer {self._login('gaps-admin@example.com', 'password-admin')}"}

    def _seed_conversation(self, with_messages=True):
        conv_id = uuid.uuid4()
        cust_id = uuid.uuid4()
        now = datetime.now(UTC)

        async def _seed():
            async with SessionLocal() as session:
                session.add(Customer(id=cust_id, tenant_id=self.tenant_a,
                                     name="مريض الواتساب", phone="+966500000130"))
                session.add(Conversation(
                    id=conv_id, tenant_id=self.tenant_a, customer_id=cust_id,
                    channel="whatsapp", status="open",
                    last_message_at=now, last_customer_message_at=now))
                if with_messages:
                    session.add(Message(
                        tenant_id=self.tenant_a, conversation_id=conv_id,
                        channel="whatsapp", direction="inbound", sender_type="customer",
                        body="أبغى موعد", status="received",
                        created_at=now - timedelta(hours=1)))
                    session.add(Message(
                        tenant_id=self.tenant_a, conversation_id=conv_id,
                        channel="whatsapp", direction="inbound", sender_type="customer",
                        body="هل يوجد موعد غدًا؟", status="received",
                        created_at=now))
                await session.commit()
        _run(_seed())
        return conv_id

    # ------------------------------------------------------- item 5: preview
    def test_last_preview(self):
        conv_id = self._seed_conversation()
        listed = self.client.get("/api/conversations", headers=self._owner_a)
        self.assertEqual(listed.status_code, 200)
        mine = [c for c in listed.json()["conversations"] if c["id"] == str(conv_id)]
        self.assertEqual(len(mine), 1)
        # The preview is the LATEST message, not the first.
        self.assertEqual(mine[0]["last_preview"], "هل يوجد موعد غدًا؟")

        single = self.client.get(f"/api/conversations/{conv_id}", headers=self._owner_a)
        self.assertEqual(single.json()["last_preview"], "هل يوجد موعد غدًا؟")

        # A conversation with no messages has no preview (null, not "—").
        empty_id = self._seed_conversation(with_messages=False)
        listed2 = self.client.get("/api/conversations", headers=self._owner_a)
        empty = [c for c in listed2.json()["conversations"] if c["id"] == str(empty_id)]
        self.assertEqual(len(empty), 1)
        self.assertIsNone(empty[0]["last_preview"])

    def test_last_preview_truncates_long_messages(self):
        conv_id = uuid.uuid4()
        cust_id = uuid.uuid4()

        async def _seed():
            async with SessionLocal() as session:
                session.add(Customer(id=cust_id, tenant_id=self.tenant_a,
                                     name="طويل", phone="+966500000131"))
                session.add(Conversation(
                    id=conv_id, tenant_id=self.tenant_a, customer_id=cust_id,
                    channel="whatsapp", status="open",
                    last_message_at=datetime.now(UTC)))
                session.add(Message(
                    tenant_id=self.tenant_a, conversation_id=conv_id,
                    channel="whatsapp", direction="inbound", sender_type="customer",
                    body="x" * 200, status="received"))
                await session.commit()
        _run(_seed())
        listed = self.client.get("/api/conversations", headers=self._owner_a)
        mine = [c for c in listed.json()["conversations"] if c["id"] == str(conv_id)]
        self.assertEqual(len(mine), 1)
        preview = mine[0]["last_preview"]
        self.assertTrue(preview.endswith("…"))
        self.assertLessEqual(len(preview), 121)

    # --------------------------------------- items 2+3: booking + duration
    def test_service_duration_and_doctor_schedule_roundtrip(self):
        ok = self.client.patch(f"/api/clinics/{self.clinic_a_id}",
                               headers=self._owner_a,
                               json={"patch": {
                                   "services": [{"name": "تنظيف", "price": 200, "duration_minutes": 45}],
                                   "doctors": [{"name": "د. سارة", "title": "أسنان",
                                                "working_hours": [{"weekday": 6, "open": "09:00", "close": "17:00"}],
                                                "days_off": ["2026-12-25"]}],
                               }})
        self.assertEqual(ok.status_code, 200, ok.text)
        body = ok.json()
        self.assertEqual(body["services"][0]["duration_minutes"], 45)
        self.assertEqual(body["doctors"][0]["working_hours"],
                         [{"weekday": 6, "open": "09:00", "close": "17:00"}])
        self.assertEqual(body["doctors"][0]["days_off"], ["2026-12-25"])

        # Malformed rows are 422, not silently dropped.
        bad_hours = self.client.patch(f"/api/clinics/{self.clinic_a_id}",
                                      headers=self._owner_a,
                                      json={"patch": {"doctors": [{"name": "د. سارة",
                                                                   "working_hours": [{"weekday": 7, "open": "09:00", "close": "17:00"}]}]}})
        self.assertEqual(bad_hours.status_code, 422)
        bad_time = self.client.patch(f"/api/clinics/{self.clinic_a_id}",
                                     headers=self._owner_a,
                                     json={"patch": {"doctors": [{"name": "د. سارة",
                                                                  "working_hours": [{"weekday": 6, "open": "25:00", "close": "17:00"}]}]}})
        self.assertEqual(bad_time.status_code, 422)
        bad_off = self.client.patch(f"/api/clinics/{self.clinic_a_id}",
                                    headers=self._owner_a,
                                    json={"patch": {"doctors": [{"name": "د. سارة",
                                                                 "days_off": ["25-12-2026"]}]}})
        self.assertEqual(bad_off.status_code, 422)

    def test_manual_booking_uses_service_duration(self):
        service = self.client.post(f"/api/clinics/{self.clinic_a_id}/services",
                                   headers=self._owner_a,
                                   json={"name": "حشو", "price": 350, "duration_minutes": 45})
        self.assertEqual(service.status_code, 201, service.text)
        service_id = service.json()["id"]
        # Merge note (sale-ready): the unified booking validation now
        # enforces working hours on this endpoint too, so the fixture
        # must declare the clinic's hours — a doctor-less booking with
        # no hours configured for the weekday is a 409. The assertions
        # below (duration-derived ends_at, double-book 409) are unchanged.
        hours = self.client.patch(f"/api/clinics/{self.clinic_a_id}",
                                  headers=self._owner_a,
                                  json={"patch": {"working_hours": [
                                      {"weekday": d, "open": "08:00", "close": "20:00"}
                                      for d in range(7)]}})
        self.assertEqual(hours.status_code, 200, hours.text)
        starts = (datetime.now(UTC) + timedelta(days=2)).replace(
            hour=10, minute=0, second=0, microsecond=0)
        created = self.client.post("/api/appointments", headers=self._owner_a, json={
            "patient_phone": "+966500000140", "patient_name": "سارة",
            "service_id": service_id, "starts_at": starts.isoformat(),
            "status": "confirmed", "source": "staff",
        })
        self.assertEqual(created.status_code, 201, created.text)
        appt = created.json()
        # ends_at = starts_at + the service's 45 minutes (not the old 30).
        self.assertEqual(appt["ends_at"], (starts + timedelta(minutes=45)).isoformat())
        # Double-booking the same doctor+slot is a 409.
        clash = self.client.post("/api/appointments", headers=self._owner_a, json={
            "patient_phone": "+966500000141", "service_id": service_id,
            "starts_at": starts.isoformat(), "status": "confirmed",
        })
        self.assertEqual(clash.status_code, 409)

    # ------------------------------------------------ item 6: owner staff
    def test_owner_manages_own_staff(self):
        # Reception may not manage staff at all.
        denied = self.client.post("/api/staff", headers=self._reception_a, json={
            "email": "gaps-manager-a@example.com", "clinic_id": str(self.clinic_a_id),
            "staff_role": "manager"})
        self.assertEqual(denied.status_code, 403)

        # The owner links a registered user to their OWN clinic.
        ok = self.client.post("/api/staff", headers=self._owner_a, json={
            "email": "gaps-manager-a@example.com", "clinic_id": str(self.clinic_a_id),
            "staff_role": "manager"})
        self.assertEqual(ok.status_code, 200, ok.text)

        # …but not to another clinic, and never to the owner role.
        other = self.client.post("/api/staff", headers=self._owner_a, json={
            "email": "gaps-manager-a@example.com", "clinic_id": str(self.clinic_b_id),
            "staff_role": "manager"})
        self.assertEqual(other.status_code, 403)
        as_owner = self.client.post("/api/staff", headers=self._owner_a, json={
            "email": "gaps-manager-a@example.com", "clinic_id": str(self.clinic_a_id),
            "staff_role": "owner"})
        self.assertEqual(as_owner.status_code, 422)

        # Re-role within the own clinic works…
        upd = self.client.patch(f"/api/staff/{self.manager_a_id}", headers=self._owner_a,
                                params={"clinic_id": str(self.clinic_a_id)},
                                json={"staff_role": "reception"})
        self.assertEqual(upd.status_code, 200, upd.text)
        self.assertEqual(upd.json()["staff_role"], "reception")
        # …but never to owner, never another clinic's member, never self.
        to_owner = self.client.patch(f"/api/staff/{self.manager_a_id}", headers=self._owner_a,
                                     params={"clinic_id": str(self.clinic_a_id)},
                                     json={"staff_role": "owner"})
        self.assertEqual(to_owner.status_code, 422)
        cross = self.client.patch(f"/api/staff/{self.owner_b_id}", headers=self._owner_a,
                                  params={"clinic_id": str(self.clinic_b_id)},
                                  json={"staff_role": "reception"})
        self.assertEqual(cross.status_code, 403)
        self_change = self.client.patch(f"/api/staff/{self.owner_a_id}", headers=self._owner_a,
                                        params={"clinic_id": str(self.clinic_a_id)},
                                        json={"staff_role": "reception"})
        self.assertEqual(self_change.status_code, 403)

        # Remove works for own staff, never for self.
        removed = self.client.delete(f"/api/staff/{self.manager_a_id}", headers=self._owner_a,
                                     params={"clinic_id": str(self.clinic_a_id)})
        self.assertEqual(removed.status_code, 200, removed.text)
        self_remove = self.client.delete(f"/api/staff/{self.owner_a_id}", headers=self._owner_a,
                                         params={"clinic_id": str(self.clinic_a_id)})
        self.assertEqual(self_remove.status_code, 403)

        # The platform admin still manages everything (regression guard).
        relink = self.client.post("/api/staff", headers=self._admin, json={
            "email": "gaps-manager-a@example.com", "clinic_id": str(self.clinic_a_id),
            "staff_role": "manager"})
        self.assertEqual(relink.status_code, 200, relink.text)
        cleanup = self.client.delete(f"/api/staff/{self.manager_a_id}", headers=self._admin,
                                     params={"clinic_id": str(self.clinic_a_id)})
        self.assertEqual(cleanup.status_code, 200)

    def test_owner_cannot_touch_another_owner(self):
        # Owner B is made a second owner of clinic A (admin action in
        # the seed sense); owner A must not be able to demote/remove them.
        async def _add_co_owner():
            async with SessionLocal() as session:
                session.add(TenantUser(tenant_id=self.tenant_a, user_id=self.owner_b_id,
                                       role_code="owner"))
                await session.commit()
        _run(_add_co_owner())
        try:
            demote = self.client.patch(f"/api/staff/{self.owner_b_id}", headers=self._owner_a,
                                       params={"clinic_id": str(self.clinic_a_id)},
                                       json={"staff_role": "reception"})
            self.assertEqual(demote.status_code, 403)
            remove = self.client.delete(f"/api/staff/{self.owner_b_id}", headers=self._owner_a,
                                        params={"clinic_id": str(self.clinic_a_id)})
            self.assertEqual(remove.status_code, 403)
            # The admin can (regression guard).
            admin_ok = self.client.patch(f"/api/staff/{self.owner_b_id}", headers=self._admin,
                                         params={"clinic_id": str(self.clinic_a_id)},
                                         json={"staff_role": "reception"})
            self.assertEqual(admin_ok.status_code, 200)
        finally:
            async def _restore():
                async with SessionLocal() as session:
                    await session.execute(delete(TenantUser).where(
                        TenantUser.tenant_id == self.tenant_a,
                        TenantUser.user_id == self.owner_b_id))
                    await session.commit()
            _run(_restore())

    # ---------------------------------------------- item 7: invitations
    def test_invitation_flow_without_mailer(self):
        # No SMTP configured in the test env: the invitation is created
        # and the response says so plainly, with the link to share.
        created = self.client.post("/api/invitations", headers=self._owner_a, json={
            "email": "gaps-invitee@example.com", "staff_role": "manager"})
        self.assertEqual(created.status_code, 201, created.text)
        body = created.json()
        self.assertFalse(body["email_sent"])
        self.assertFalse(body["mailer_configured"])
        self.assertIn("/register?invite=", body["invite_url"])
        self.assertEqual(body["status"], "pending")
        inv_id = body["id"]
        token = _token_from_url(body["invite_url"])

        # Reception may not invite; an owner may not invite to another clinic.
        denied = self.client.post("/api/invitations", headers=self._reception_a, json={
            "email": "gaps-other@example.com", "staff_role": "reception"})
        self.assertEqual(denied.status_code, 403)
        cross = self.client.post("/api/invitations", headers=self._owner_a, json={
            "email": "gaps-other@example.com", "staff_role": "reception",
            "clinic_id": str(self.clinic_b_id)})
        self.assertEqual(cross.status_code, 403)
        bad_role = self.client.post("/api/invitations", headers=self._owner_a, json={
            "email": "gaps-other@example.com", "staff_role": "owner"})
        self.assertEqual(bad_role.status_code, 422)

        listed = self.client.get("/api/invitations", headers=self._owner_a)
        pending = [i for i in listed.json()["invitations"] if i["status"] == "pending"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["email"], "gaps-invitee@example.com")

        # Lookup shows the invite before the invitee sets a password.
        lookup = self.client.get("/api/invitations/lookup", params={"token": token})
        self.assertEqual(lookup.status_code, 200, lookup.text)
        self.assertEqual(lookup.json()["email"], "gaps-invitee@example.com")
        self.assertEqual(lookup.json()["clinic_name"], "Gaps Clinic A")
        self.assertEqual(self.client.get("/api/invitations/lookup",
                                         params={"token": "nope"}).status_code, 404)

        # Accept: new account + membership, signed in as manager.
        accepted = self.client.post("/api/invitations/accept", json={
            "token": token, "password": "password-six", "full_name": "Invitee"})
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertIn("access_token", accepted.json())
        me = self.client.get("/api/auth/me", headers={
            "Authorization": f"Bearer {accepted.json()['access_token']}"})
        self.assertEqual(me.json()["role"], "manager")
        self.assertEqual(me.json()["clinic"]["id"], str(self.clinic_a_id))
        staff = self.client.get("/api/staff", headers=self._owner_a)
        self.assertTrue(any(s["email"] == "gaps-invitee@example.com"
                            for s in staff.json()))

        # The token works once.
        again = self.client.post("/api/invitations/accept", json={
            "token": token, "password": "password-six"})
        self.assertEqual(again.status_code, 400)
        self.assertEqual(self.client.get("/api/invitations/lookup",
                                         params={"token": token}).status_code, 400)

        # Inviting someone who is already a member is a 409.
        dup = self.client.post("/api/invitations", headers=self._owner_a, json={
            "email": "gaps-invitee@example.com", "staff_role": "reception"})
        self.assertEqual(dup.status_code, 409)

        # Revoke ends the invitation.
        revoked = self.client.delete(f"/api/invitations/{inv_id}", headers=self._owner_a)
        self.assertEqual(revoked.status_code, 200)

    def test_invitation_resend_refreshes_token(self):
        first = self.client.post("/api/invitations", headers=self._owner_a, json={
            "email": "gaps-resend@example.com", "staff_role": "reception"})
        self.assertEqual(first.status_code, 201, first.text)
        old_token = _token_from_url(first.json()["invite_url"])
        inv_id = first.json()["id"]
        resent = self.client.post(f"/api/invitations/{inv_id}/resend", headers=self._owner_a)
        self.assertEqual(resent.status_code, 200, resent.text)
        self.assertFalse(resent.json()["email_sent"])
        new_token = _token_from_url(resent.json()["invite_url"])
        self.assertNotEqual(new_token, old_token)
        # The old link stopped working.
        self.assertEqual(self.client.get("/api/invitations/lookup",
                                         params={"token": old_token}).status_code, 404)
        self.assertEqual(self.client.get("/api/invitations/lookup",
                                         params={"token": new_token}).status_code, 200)
        # Re-inviting the same address refreshes instead of duplicating.
        again = self.client.post("/api/invitations", headers=self._owner_a, json={
            "email": "gaps-resend@example.com", "staff_role": "reception"})
        self.assertEqual(again.status_code, 201)
        self.assertEqual(again.json()["id"], inv_id)
        mine = [i for i in self.client.get("/api/invitations",
                                            headers=self._owner_a).json()["invitations"]
                if i["email"] == "gaps-resend@example.com"]
        self.assertEqual(len(mine), 1)
        self.client.delete(f"/api/invitations/{inv_id}", headers=self._owner_a)

    def test_invitation_accept_with_existing_account(self):
        created = self.client.post("/api/invitations", headers=self._owner_a, json={
            "email": "gaps-existing@example.com", "staff_role": "reception"})
        self.assertEqual(created.status_code, 201, created.text)
        token = _token_from_url(created.json()["invite_url"])
        # Wrong password for the existing account: 401, not linked.
        wrong = self.client.post("/api/invitations/accept", json={
            "token": token, "password": "not-the-password"})
        self.assertEqual(wrong.status_code, 401)
        # Right password: linked, signed in.
        ok = self.client.post("/api/invitations/accept", json={
            "token": token, "password": "password-five"})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["user"]["role"], "reception")

    def test_invitation_expired_token_rejected(self):
        created = self.client.post("/api/invitations", headers=self._owner_a, json={
            "email": "gaps-expired@example.com", "staff_role": "reception"})
        self.assertEqual(created.status_code, 201, created.text)
        token = _token_from_url(created.json()["invite_url"])
        inv_id = created.json()["id"]

        async def _expire():
            async with SessionLocal() as session:
                row = (await session.execute(
                    select(StaffInvitation).where(StaffInvitation.id == uuid.UUID(inv_id))
                )).scalar_one()
                row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
                await session.commit()
        _run(_expire())
        self.assertEqual(self.client.get("/api/invitations/lookup",
                                         params={"token": token}).status_code, 400)
        self.assertEqual(self.client.post("/api/invitations/accept", json={
            "token": token, "password": "password-six"}).status_code, 400)
        self.client.delete(f"/api/invitations/{inv_id}", headers=self._owner_a)

    # ------------------------------------------- item 7: mailer unit + live
    def test_invitation_mailer_unit(self):
        from app.core.config import Settings

        settings = Settings(smtp_host="", dashboard_url="https://dashboard.example.com")
        self.assertFalse(mailer_configured(settings))
        self.assertFalse(send_staff_invitation_email(
            settings, "a@example.com", "tok", "Clinic", "manager"))
        settings = Settings(smtp_host="127.0.0.1", dashboard_url="")
        self.assertFalse(mailer_configured(settings))

        link = build_invitation_link("https://dashboard.example.com/", "tok-123_ABC")
        self.assertEqual(link, "https://dashboard.example.com/register?invite=tok-123_ABC")
        msg = build_invitation_email(
            "no-reply@clinic.example", "a@example.com", link, "عيادة النور", "manager")
        self.assertIn("عيادة النور", msg.get_content())
        self.assertIn("مدير عيادة", msg.get_content())
        self.assertIn(link, msg.get_content())

    def test_invitation_email_sent_via_fake_smtp(self):
        server = FakeSMTPServer()
        settings = get_settings()
        old = (settings.smtp_host, settings.smtp_port, settings.smtp_username,
               settings.smtp_password, settings.smtp_use_tls, settings.smtp_from,
               settings.dashboard_url)
        try:
            settings.smtp_host = "127.0.0.1"
            settings.smtp_port = server.port
            settings.smtp_username = ""
            settings.smtp_password = ""
            settings.smtp_use_tls = False
            settings.smtp_from = "no-reply@clinic.example"
            settings.dashboard_url = "https://dashboard.example.com"
            created = self.client.post("/api/invitations", headers=self._owner_a, json={
                "email": "gaps-mailer@example.com", "staff_role": "reception"})
            self.assertEqual(created.status_code, 201, created.text)
            body = created.json()
            self.assertTrue(body["email_sent"])
            self.assertTrue(body["mailer_configured"])
            self.assertNotIn("invite_url", body)  # the invitee has the link
            self.assertEqual(len(server.messages), 1)
            mail_from, rcpts, raw = server.messages[0]
            self.assertEqual(mail_from, "<no-reply@clinic.example>")
            self.assertEqual(rcpts, ["<gaps-mailer@example.com>"])
            parsed = BytesParser(policy=default_policy).parsebytes(raw)
            content = parsed.get_content()
            self.assertIn("Gaps Clinic A", content)
            match = TOKEN_RE.search(content)
            self.assertIsNotNone(match, "email must contain an invite link")
            # The token in the email is the live one: it accepts.
            ok = self.client.post("/api/invitations/accept", json={
                "token": match.group(1), "password": "password-seven"})
            self.assertEqual(ok.status_code, 200, ok.text)
        finally:
            (settings.smtp_host, settings.smtp_port, settings.smtp_username,
             settings.smtp_password, settings.smtp_use_tls, settings.smtp_from,
             settings.dashboard_url) = old
            server.stop()


if __name__ == "__main__":
    unittest.main()
