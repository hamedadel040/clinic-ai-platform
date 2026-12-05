"""Smoke tests — the app boots, the inbox mounts, the chat endpoint is honest.

Runs against the local dev SQLite database (``var/clinic.db``, gitignored).
The chat test seeds a clinic, asserts the endpoint reports "no LLM
configured" (503) instead of pretending to answer, then cleans up.
"""

import unittest
import uuid

from fastapi.testclient import TestClient

from app.core.config import settings as _settings

#: Service token the smoke tests use for the agent endpoints (audit §3c:
#: they require a staff Bearer token or the shared service token now).
_SMOKE_SERVICE_TOKEN = "smoke-test-service-token"

#: AUTH_SECRET the smoke tests boot with. Since P0-1 the app refuses to
#: boot with the shipped default secret when DEV_MODE is false, and these
#: tests fire the startup hook (``with TestClient(...)``) — so they set a
#: long test secret here, the same way they set the service token above.
#: (``tests/__init__.py`` also sets one via the environment, but that
#: only runs when the tests package itself is imported, which
#: ``python -m unittest discover -s tests`` does not do.)
_SMOKE_AUTH_SECRET = "test-auth-secret-for-unit-tests-32"


class TestSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app.main

        cls.app = app.main.app
        cls._prev_service_token = _settings.agent_service_token
        _settings.agent_service_token = _SMOKE_SERVICE_TOKEN
        cls._prev_auth_secret = _settings.auth_secret
        _settings.auth_secret = _SMOKE_AUTH_SECRET
        cls._svc = {"X-Agent-Service-Token": _SMOKE_SERVICE_TOKEN}

    @classmethod
    def tearDownClass(cls):
        _settings.agent_service_token = cls._prev_service_token
        _settings.auth_secret = cls._prev_auth_secret

    def test_health(self):
        with TestClient(self.app) as client:
            response = client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_inbox_routes_mounted(self):
        paths = set(self.app.openapi()["paths"])
        for expected in (
            "/conversations",
            "/conversations/stream",
            "/webhooks/{channel}",
            "/webchat/{public_key}/messages",
            "/message-templates",
        ):
            self.assertIn(expected, paths, f"missing inbox route {expected}")

    def test_clinic_tools_listed(self):
        with TestClient(self.app) as client:
            response = client.get("/agent/clinic/tools")
        self.assertEqual(response.status_code, 200)
        tools = response.json()["tools"]
        for expected in (
            "search_services",
            "get_free_slots",
            "propose_booking",
            "propose_cancellation",
            "propose_reschedule",
            "handover_to_human",
        ):
            self.assertIn(expected, tools)
        # The commit tools are code-only: they must never be listed
        # for the model.
        for forbidden in (
            "book_appointment",
            "cancel_appointment",
            "reschedule_appointment",
        ):
            self.assertNotIn(forbidden, tools)

    def test_chat_without_auth_is_401(self):
        # Audit §3c: no Bearer token and no service token → 401, even
        # with a tenant_id in the body.
        with TestClient(self.app) as client:
            response = client.post(
                "/agent/clinic/chat",
                json={
                    "tenant_id": str(uuid.uuid4()),
                    "patient_phone": "+966500000001",
                    "text": "بكام تنظيف الأسنان؟",
                },
            )
        self.assertEqual(response.status_code, 401)

    def test_chat_without_clinic_is_404(self):
        with TestClient(self.app) as client:
            response = client.post(
                "/agent/clinic/chat",
                headers=self._svc,
                json={
                    "tenant_id": str(uuid.uuid4()),
                    "patient_phone": "+966500000001",
                    "text": "بكام تنظيف الأسنان؟",
                },
            )
        self.assertEqual(response.status_code, 404)

    def test_chat_without_llm_is_503_not_a_fake_reply(self):
        import asyncio

        from app.core.db import SessionLocal
        from app.modules.ai.agents.clinic.models import Clinic

        tenant_id = uuid.uuid4()

        async def _seed():
            async with SessionLocal() as session:
                session.add(
                    Clinic(
                        tenant_id=tenant_id,
                        name="عيادة الدخان",
                        specialty="dental",
                        timezone="Asia/Riyadh",
                        currency="SAR",
                    )
                )
                await session.commit()

        asyncio.run(_seed())
        try:
            with TestClient(self.app) as client:
                response = client.post(
                    "/agent/clinic/chat",
                    headers=self._svc,
                    json={
                        "tenant_id": str(tenant_id),
                        "patient_phone": "+966500000001",
                        "text": "بكام تنظيف الأسنان؟",
                    },
                )
            self.assertEqual(response.status_code, 503)
            self.assertIn("LLM", response.json()["detail"])
        finally:

            async def _cleanup():
                from sqlalchemy import delete

                async with SessionLocal() as session:
                    await session.execute(delete(Clinic).where(Clinic.tenant_id == tenant_id))
                    await session.commit()

            asyncio.run(_cleanup())


if __name__ == "__main__":
    unittest.main()
