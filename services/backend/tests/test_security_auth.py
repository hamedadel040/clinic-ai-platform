"""Security tests — sale-readiness audit §3c (header-trust hole).

Proves the hole is closed:

* forged ``X-Tenant-Id`` / ``X-User-Id`` / ``X-Role`` / ``X-Permissions``
  headers with no Bearer token get 401 on the inbox routes and on
  ``POST /agent/clinic/chat`` / ``/handback``;
* a valid Bearer token for tenant A cannot reach tenant B's data (the
  inbox list is tenant-scoped; the agent chat refuses a tenant-B body
  with 403; the role-derived permission set is enforced);
* the WhatsApp webhook still accepts a correctly signed Meta delivery
  and rejects unsigned / wrongly signed ones;
* legitimate callers still work: a staff Bearer token reads the inbox
  and drives the agent chat; a valid service token drives the agent
  endpoints.

Runs against the local dev SQLite database (``var/clinic.db``), like
test_dashboard_api.py: seeds two tenants + users + clinics, exercises
the API over HTTP, then deletes everything it created.
"""

import asyncio
import hashlib
import hmac
import json
import unittest
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import delete, select

import app.main
from app.core.config import settings as _settings
from app.core.db import SessionLocal, init_db
from app.core.security import create_access_token, hash_password
from app.modules.ai.agents.clinic.models import Clinic
from app.modules.conversations.models import Conversation, Message
from app.modules.conversations.service import ConversationService
from app.modules.customers.models import Customer
from app.modules.customers.service import CustomerService
from app.modules.identity.models import Tenant, TenantUser, User

_SERVICE_TOKEN = "security-test-service-token"
_APP_SECRET = "security-test-whatsapp-app-secret"


def _run(coro):
    return asyncio.run(coro)


class TestHeaderTrustHoleClosed(unittest.TestCase):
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
        cls.conv_a_id = None
        cls.conv_b_id = None
        cls._prev_service_token = _settings.agent_service_token
        cls._prev_app_secret = _settings.whatsapp_app_secret
        _settings.agent_service_token = _SERVICE_TOKEN
        _settings.whatsapp_app_secret = _APP_SECRET

        async def _seed():
            async with SessionLocal() as session:
                for tenant_id in (cls.tenant_a, cls.tenant_b):
                    session.add(Tenant(id=tenant_id, name="t-sec", lifecycle_state="active"))
                session.add(User(id=cls.owner_a_id, email="sec-owner-a@example.com",
                                 full_name="Owner A", password_hash=hash_password("password-one"),
                                 is_active=True, auth_version=0))
                session.add(User(id=cls.reception_a_id, email="sec-reception-a@example.com",
                                 full_name="Reception A", password_hash=hash_password("password-two"),
                                 is_active=True, auth_version=0))
                session.add(User(id=cls.owner_b_id, email="sec-owner-b@example.com",
                                 full_name="Owner B", password_hash=hash_password("password-three"),
                                 is_active=True, auth_version=0))
                session.add(TenantUser(tenant_id=cls.tenant_a, user_id=cls.owner_a_id, role_code="owner"))
                session.add(TenantUser(tenant_id=cls.tenant_a, user_id=cls.reception_a_id, role_code="reception"))
                session.add(TenantUser(tenant_id=cls.tenant_b, user_id=cls.owner_b_id, role_code="owner"))
                session.add_all([
                    Clinic(tenant_id=cls.tenant_a, name="Clinic A", specialty="dental",
                           timezone="Asia/Riyadh", currency="SAR"),
                    Clinic(tenant_id=cls.tenant_b, name="Clinic B", specialty="derma",
                           timezone="Asia/Riyadh", currency="SAR"),
                ])
                await session.commit()
                for tenant_id, phone in ((cls.tenant_a, "+966500000101"),
                                         (cls.tenant_b, "+966500000102")):
                    customer = await CustomerService.get_or_create_by_identity(
                        session, tenant_id, channel="whatsapp",
                        external_id=phone, name="Patient",
                    )
                    conv = await ConversationService.get_or_create(
                        session, tenant_id, customer_id=customer.id, channel="whatsapp"
                    )
                    await ConversationService.add_message(
                        session, tenant_id, conversation_id=conv.id,
                        direction="inbound", sender_type="customer", body="hello",
                    )
                    if tenant_id == cls.tenant_a:
                        cls.conv_a_id = conv.id
                    else:
                        cls.conv_b_id = conv.id
                await session.commit()

        _run(_seed())
        cls._owner_a = {"Authorization": f"Bearer {create_access_token(cls.owner_a_id, cls.tenant_a, role='owner')}"}
        cls._reception_a = {"Authorization": f"Bearer {create_access_token(cls.reception_a_id, cls.tenant_a, role='reception')}"}
        cls._owner_b = {"Authorization": f"Bearer {create_access_token(cls.owner_b_id, cls.tenant_b, role='owner')}"}
        cls._svc = {"X-Agent-Service-Token": _SERVICE_TOKEN}
        # The exact forgery the old code trusted: any tenant, any user,
        # owner role, every permission — with no token at all.
        cls._forged = {
            "X-Tenant-Id": str(cls.tenant_b),
            "X-User-Id": str(cls.owner_b_id),
            "X-Role": "owner",
            "X-Permissions": "conversations:read,conversations:write,pii:read,settings:write",
        }

    @classmethod
    def tearDownClass(cls):
        async def _cleanup():
            async with SessionLocal() as session:
                tenants = [cls.tenant_a, cls.tenant_b]
                await session.execute(delete(Message).where(Message.tenant_id.in_(tenants)))
                await session.execute(delete(Conversation).where(Conversation.tenant_id.in_(tenants)))
                await session.execute(delete(Customer).where(Customer.tenant_id.in_(tenants)))
                await session.execute(delete(Clinic).where(Clinic.tenant_id.in_(tenants)))
                await session.execute(delete(TenantUser).where(TenantUser.tenant_id.in_(tenants)))
                await session.execute(delete(User).where(User.id.in_(
                    [cls.owner_a_id, cls.reception_a_id, cls.owner_b_id])))
                await session.execute(delete(Tenant).where(Tenant.id.in_(tenants)))
                await session.commit()

        _run(_cleanup())
        _settings.agent_service_token = cls._prev_service_token
        _settings.whatsapp_app_secret = cls._prev_app_secret

    # ------------------------------------------------------- forged headers

    def test_forged_headers_rejected_on_inbox_list(self):
        resp = self.client.get("/conversations", headers=self._forged)
        self.assertEqual(resp.status_code, 401)

    def test_forged_headers_rejected_on_inbox_write(self):
        resp = self.client.post(
            f"/conversations/{self.conv_a_id}/read", headers=self._forged
        )
        self.assertEqual(resp.status_code, 401)

    def test_forged_headers_rejected_on_agent_chat(self):
        resp = self.client.post(
            "/agent/clinic/chat",
            headers=self._forged,
            json={"tenant_id": str(self.tenant_b), "patient_phone": "+966500000102",
                  "text": "بكام تنظيف الأسنان؟"},
        )
        self.assertEqual(resp.status_code, 401)

    def test_forged_headers_rejected_on_agent_handback(self):
        resp = self.client.post(
            "/agent/clinic/handback",
            headers=self._forged,
            json={"tenant_id": str(self.tenant_b), "conversation_id": str(self.conv_b_id)},
        )
        self.assertEqual(resp.status_code, 401)

    def test_garbage_bearer_rejected(self):
        resp = self.client.get(
            "/conversations", headers={"Authorization": "Bearer not-a-real-token"}
        )
        self.assertEqual(resp.status_code, 401)

    # ------------------------------------------------------- tenant isolation

    def test_bearer_token_can_read_own_thread(self):
        # Positive control: a valid Bearer token reads the inbox.
        # (The list endpoint GET /conversations runs Postgres-only SQL
        # in InboxQuery, so on SQLite the thread endpoint is the
        # tenant-scoping probe for the old inbox surface.)
        resp = self.client.get(
            f"/conversations/{self.conv_a_id}/messages", headers=self._owner_a
        )
        self.assertEqual(resp.status_code, 200)
        bodies = [m["body"] for m in resp.json()["items"]]
        self.assertIn("hello", bodies)

    def test_bearer_token_cannot_read_other_tenant_thread(self):
        resp = self.client.get(
            f"/conversations/{self.conv_b_id}/messages", headers=self._owner_a
        )
        self.assertEqual(resp.status_code, 404)

    def test_bearer_token_cannot_cross_tenant_on_agent_chat(self):
        resp = self.client.post(
            "/agent/clinic/chat",
            headers=self._owner_a,
            json={"tenant_id": str(self.tenant_b), "patient_phone": "+966500000102",
                  "text": "بكام تنظيف الأسنان؟"},
        )
        self.assertEqual(resp.status_code, 403)

    def test_bearer_token_cannot_cross_tenant_via_header_on_agent_chat(self):
        # A forged X-Tenant-Id alongside a valid token must not move the
        # caller to another tenant either — the token tenant wins.
        headers = dict(self._owner_a)
        headers["X-Tenant-Id"] = str(self.tenant_b)
        resp = self.client.post(
            "/agent/clinic/chat",
            headers=headers,
            json={"patient_phone": "+966500000101", "text": "بكام تنظيف الأسنان؟"},
        )
        self.assertEqual(resp.status_code, 403)

    def test_reception_lacks_settings_write(self):
        # Role-derived permissions: reception has no settings:write, so
        # the Page-fields route refuses before touching Meta.
        resp = self.client.patch(
            "/facebook/page",
            headers=self._reception_a,
            json={"values": {"description": "x"}},
        )
        self.assertEqual(resp.status_code, 403)

    # ------------------------------------------------------- agent auth paths

    def test_staff_bearer_can_drive_agent_chat(self):
        # Positive control: owner A's token + tenant A reaches the agent
        # (503 = no LLM configured in tests, i.e. auth passed).
        resp = self.client.post(
            "/agent/clinic/chat",
            headers=self._owner_a,
            json={"tenant_id": str(self.tenant_a), "patient_phone": "+966500000101",
                  "text": "بكام تنظيف الأسنان؟"},
        )
        self.assertEqual(resp.status_code, 503)
        self.assertIn("LLM", resp.json()["detail"])

    def test_service_token_drives_agent_chat(self):
        resp = self.client.post(
            "/agent/clinic/chat",
            headers=self._svc,
            json={"tenant_id": str(self.tenant_b), "patient_phone": "+966500000102",
                  "text": "بكام تنظيف الأسنان؟"},
        )
        self.assertEqual(resp.status_code, 503)
        self.assertIn("LLM", resp.json()["detail"])

    def test_wrong_service_token_rejected(self):
        resp = self.client.post(
            "/agent/clinic/chat",
            headers={"X-Agent-Service-Token": "wrong-token"},
            json={"tenant_id": str(self.tenant_b), "patient_phone": "+966500000102",
                  "text": "بكام تنظيف الأسنان؟"},
        )
        self.assertEqual(resp.status_code, 401)

    def test_service_token_disabled_when_unset(self):
        prev = _settings.agent_service_token
        try:
            _settings.agent_service_token = ""
            resp = self.client.post(
                "/agent/clinic/chat",
                headers=self._svc,
                json={"tenant_id": str(self.tenant_b), "patient_phone": "+966500000102",
                      "text": "بكام تنظيف الأسنان؟"},
            )
            self.assertEqual(resp.status_code, 401)
        finally:
            _settings.agent_service_token = prev

    # ------------------------------------------------------- webhook signatures

    def _whatsapp_payload(self):
        return json.dumps({
            "object": "whatsapp_business_account",
            "entry": [{
                "id": "123456789",
                "changes": [{
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"phone_number_id": "999999999"},
                        "messages": [{
                            "from": "+966500000102", "id": "wamid.SECURITYTEST",
                            "timestamp": "1796000000", "type": "text",
                            "text": {"body": "hello"},
                        }],
                    },
                    "field": "messages",
                }],
            }],
        }).encode()

    def test_webhook_rejects_unsigned(self):
        resp = self.client.post(
            "/webhooks/whatsapp", content=self._whatsapp_payload(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp.status_code, 403)

    def test_webhook_rejects_wrong_signature(self):
        resp = self.client.post(
            "/webhooks/whatsapp", content=self._whatsapp_payload(),
            headers={"Content-Type": "application/json",
                     "X-Hub-Signature-256": "sha256=" + "0" * 64},
        )
        self.assertEqual(resp.status_code, 403)

    def test_webhook_accepts_correctly_signed(self):
        # NOTE: tenant resolution calls the Postgres SECURITY DEFINER
        # function public.resolve_channel_tenant, which SQLite cannot
        # run — so the lookup itself is stubbed to "unknown tenant"
        # here. The signature check under test runs for real; the
        # full signed-delivery path is verified live against Railway
        # Postgres (see the deployment notes in the task report).
        from unittest.mock import AsyncMock, patch

        from app.modules.conversations.gateway.ingest import IngestService

        raw = self._whatsapp_payload()
        sig = "sha256=" + hmac.new(
            _APP_SECRET.encode(), raw, hashlib.sha256
        ).hexdigest()
        with (
            patch.object(IngestService, "resolve_tenant",
                         new=AsyncMock(return_value=None)),
            patch.object(IngestService, "resolve_account_tenant",
                         new=AsyncMock(return_value=None)),
        ):
            resp = self.client.post(
                "/webhooks/whatsapp", content=raw,
                headers={"Content-Type": "application/json",
                         "X-Hub-Signature-256": sig},
            )
        self.assertEqual(resp.status_code, 200)
        # Unknown phone_number_id → acknowledged, nothing ingested.
        self.assertEqual(resp.json(), {"ok": True})


if __name__ == "__main__":
    unittest.main()
