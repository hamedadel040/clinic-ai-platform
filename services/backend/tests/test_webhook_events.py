"""Webhook ingress regression — migration 012 (webhook_event_columns).

The ingress insert in routers/webhooks.py `_ingest_one` names
`external_event_id` (the S10 replay-guard digest) and `signature_valid`,
but neither the WebhookEvent model nor migration 001 had those columns,
so every real signed delivery died in production with:
  sqlalchemy.exc.CompileError: Unconsumed column names:
  external_event_id, signature_valid
(found live 2026-12-05 while Hamed tested the WhatsApp test number).

These tests prove, against the local dev SQLite database like
test_security_auth.py:
* a signed delivery with a resolvable tenant returns 200 and stores a
  WebhookEvent row with the sha256 digest and signature_valid=True;
* replaying the identical body is a no-op duplicate (200, one row).
"""

import asyncio
import hashlib
import hmac
import json
import unittest
import uuid
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import delete, select

import app.main
from app.core.config import settings as _settings
from app.core.db import SessionLocal, init_db
from app.core.events.writer import OutboxEvent
from app.modules.ai.agents.clinic.models import Clinic
from app.modules.conversations.gateway.ingest import IngestService
from app.modules.identity.models import Tenant
from app.modules.platform.models import WebhookEvent

_APP_SECRET = "test-app-secret-for-webhook-events"


def _run(coro):
    return asyncio.run(coro)


class TestWebhookEventColumns(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = app.main.app
        cls.client = TestClient(cls.app)
        _run(init_db())
        cls.tenant_id = uuid.uuid4()
        cls._prev_app_secret = _settings.whatsapp_app_secret
        _settings.whatsapp_app_secret = _APP_SECRET

        async def _seed():
            async with SessionLocal() as session:
                session.add(Tenant(id=cls.tenant_id, name="t-webhook-events",
                                   lifecycle_state="active"))
                session.add(Clinic(tenant_id=cls.tenant_id, name="Webhook Clinic",
                                   specialty="dental", timezone="Asia/Riyadh",
                                   currency="SAR"))
                await session.commit()

        _run(_seed())

    @classmethod
    def tearDownClass(cls):
        async def _cleanup():
            async with SessionLocal() as session:
                await session.execute(
                    delete(OutboxEvent).where(
                        OutboxEvent.tenant_id == cls.tenant_id))
                await session.execute(
                    delete(WebhookEvent).where(
                        WebhookEvent.tenant_id == cls.tenant_id))
                await session.execute(
                    delete(Clinic).where(Clinic.tenant_id == cls.tenant_id))
                await session.execute(
                    delete(Tenant).where(Tenant.id == cls.tenant_id))
                await session.commit()

        _run(_cleanup())
        _settings.whatsapp_app_secret = cls._prev_app_secret

    def _payload(self, mid="WEBHOOKEVENTS"):
        return json.dumps({
            "object": "whatsapp_business_account",
            "entry": [{
                "id": "123456789",
                "changes": [{
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"phone_number_id": "999999999"},
                        "messages": [{
                            "from": "+966500000101", "id": f"wamid.{mid}",
                            "timestamp": "1796000000", "type": "text",
                            "text": {"body": "hello"},
                        }],
                    },
                    "field": "messages",
                }],
            }],
        }).encode()

    def _post_signed(self, raw):
        sig = "sha256=" + hmac.new(
            _APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
        return self.client.post(
            "/webhooks/whatsapp", content=raw,
            headers={"Content-Type": "application/json",
                     "X-Hub-Signature-256": sig},
        )

    def _stored_events(self):
        async def _query():
            async with SessionLocal() as session:
                rows = (await session.execute(
                    select(WebhookEvent).where(
                        WebhookEvent.tenant_id == self.tenant_id)
                )).scalars().all()
                return [(r.external_event_id, r.signature_valid,
                         r.processing_status) for r in rows]

        return _run(_query())

    def test_signed_delivery_stores_event_with_digest(self):
        # NOTE: tenant resolution calls the Postgres SECURITY DEFINER
        # function public.resolve_channel_tenant, which SQLite cannot run,
        # so the lookup is stubbed to the seeded tenant here — exactly as
        # test_security_auth.py stubs it to None. The signature check, the
        # insert (incl. the pg_insert replay guard), and the outbox staging
        # all run for real.
        raw = self._payload(f"WEBHOOKEVENTS-FIRST-{uuid.uuid4().hex[:8]}")
        with (
            patch.object(IngestService, "resolve_tenant",
                         new=AsyncMock(return_value=self.tenant_id)),
            patch.object(IngestService, "resolve_account_tenant",
                         new=AsyncMock(return_value=None)),
        ):
            resp = self._post_signed(raw)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"ok": True, "queued": True})
        rows = [r for r in self._stored_events()
                if r[0] == hashlib.sha256(raw).hexdigest()]
        self.assertEqual(len(rows), 1)
        digest, signature_valid, status = rows[0]
        self.assertEqual(digest, hashlib.sha256(raw).hexdigest())
        self.assertIs(signature_valid, True)
        self.assertEqual(status, "pending")

    def test_replay_of_same_body_is_noop_duplicate(self):
        raw = self._payload(f"WEBHOOKEVENTS-REPLAY-{uuid.uuid4().hex[:8]}")
        patches = (
            patch.object(IngestService, "resolve_tenant",
                         new=AsyncMock(return_value=self.tenant_id)),
            patch.object(IngestService, "resolve_account_tenant",
                         new=AsyncMock(return_value=None)),
        )
        with patches[0], patches[1]:
            first = self._post_signed(raw)
            second = self._post_signed(raw)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json(), {"ok": True, "queued": True})
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json(), {"ok": True, "duplicate": True})
        rows = [r for r in self._stored_events()
                if r[0] == hashlib.sha256(raw).hexdigest()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], hashlib.sha256(raw).hexdigest())

    def test_index_backfilled_on_stale_db(self):
        # A dev DB created before migration 012 has the two columns
        # (backfilled by _ensure_dashboard_columns) but no unique index,
        # so the ON CONFLICT insert fails with "ON CONFLICT clause does
        # not match any PRIMARY KEY or UNIQUE constraint". init_db must
        # create the index on such a stale database.
        import sqlalchemy as _sa

        from app.core.db import _ensure_dashboard_indexes

        engine = _sa.create_engine("sqlite://")
        with engine.begin() as conn:
            conn.execute(_sa.text(
                "CREATE TABLE webhook_events ("
                "id TEXT PRIMARY KEY, provider VARCHAR(63), "
                "external_event_id TEXT)"
            ))
            _ensure_dashboard_indexes(conn)
            _ensure_dashboard_indexes(conn)  # idempotent on re-run
            names = {i["name"] for i in _sa.inspect(conn).get_indexes("webhook_events")}
        self.assertIn("uq_webhook_events_provider_external", names)


if __name__ == "__main__":
    unittest.main()
