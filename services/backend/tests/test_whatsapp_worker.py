"""WhatsApp delivery worker tests.

Everything verifiable without Meta credentials, against a FAKE Graph
API: a real local HTTP server (ThreadingHTTPServer on 127.0.0.1) that
records every send and answers from a script. The adapter is pointed
at it via WHATSAPP_GRAPH_BASE_URL; no real token, phone number or
network leaves the test process (fake values only).

Coverage: send success (text + template), window rules (free-form
blocked outside the window, template allowed), transient-failure
retry with backoff, permanent-failure no-retry, unknown-result
no-retry, status-callback progression (sent → delivered → read,
monotonic), idempotent drain (never sent twice), stale-claim
recovery, no-credentials skip, env-fallback credentials, the webhook
ingest drain, and the full cron path (POST /api/jobs/run drains
webhook events and delivers the queued reply in one call).
"""

from __future__ import annotations

import asyncio
import json
import threading
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
from sqlalchemy import select
from sqlalchemy import update as sa_update

from app.core.config import settings
from app.modules.conversations.gateway.whatsapp import whatsapp_adapter
from app.modules.conversations.models import Conversation, Message, MessageTemplate
from app.modules.conversations.service import ConversationService
from app.modules.conversations.worker import (
    classify_send_error,
    drain_outbound_whatsapp,
    drain_webhook_events,
)
from app.modules.customers.service import CustomerService
from app.modules.platform.models import Integration, WebhookEvent
from tests.helpers import TENANT_ID, make_session, seed_clinic

PHONE = "+966500000001"
PHONE_NUMBER_ID = "123456789012345"
FAKE_TOKEN = "fake-test-token"
FAKE_WAMID = "wamid.TESTMESSAGEID"


class FakeGraph:
    """A scripted fake Graph API: records POSTs, answers from a queue."""

    def __init__(self):
        self.requests: list[dict] = []
        self.responses: list[tuple[int, dict]] = []
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        # Meta returns a distinct message id per send; the default
        # response must too — the (tenant, channel_message_id) unique
        # constraint would otherwise fail the second send in a batch.
        self._sent_count = 0

    def _next_send_id(self) -> int:
        """1-based serial for the default (unscripted) send response."""
        self._sent_count += 1
        return self._sent_count

    def start(self) -> str:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - http.server naming
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw.decode())
                except ValueError:
                    body = {}
                fake.requests.append(
                    {
                        "path": self.path,
                        "headers": dict(self.headers),
                        "json": body,
                    }
                )
                status, payload = (
                    fake.responses.pop(0)
                    if fake.responses
                    else (
                        200,
                        {"messages": [{"id": f"wamid.TEST{fake._next_send_id()}"}]},
                    )
                )
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):  # noqa: D102 - silence
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        port = self.server.server_address[1]
        return f"http://127.0.0.1:{port}/v27.0"

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()


def _run(coro):
    return asyncio.run(coro)


class WorkerTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeGraph()
        base_url = self.fake.start()
        self._saved = {
            "whatsapp_graph_base_url": settings.whatsapp_graph_base_url,
            "whatsapp_access_token": settings.whatsapp_access_token,
            "whatsapp_phone_number_id": settings.whatsapp_phone_number_id,
            "jobs_run_secret": settings.jobs_run_secret,
        }
        settings.whatsapp_graph_base_url = base_url
        settings.whatsapp_access_token = ""
        settings.whatsapp_phone_number_id = ""
        settings.jobs_run_secret = "test-secret"
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.client = httpx.AsyncClient(trust_env=False)

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.session.close()
        for key, value in self._saved.items():
            setattr(settings, key, value)
        self.fake.stop()

    # -- seeding helpers -------------------------------------------------

    async def _seed_integration(self):
        self.session.add(
            Integration(
                tenant_id=TENANT_ID,
                provider="whatsapp",
                kind="channel",
                status="active",
                credentials={
                    "phone_number_id": PHONE_NUMBER_ID,
                    "access_token": FAKE_TOKEN,
                },
                config={},
            )
        )
        await self.session.commit()

    async def _conversation(self) -> Conversation:
        customer = await CustomerService.get_or_create_by_identity(
            self.session, TENANT_ID, channel="whatsapp", external_id=PHONE
        )
        conversation = await ConversationService.get_or_create(
            self.session, TENANT_ID, customer_id=customer.id, channel="whatsapp"
        )
        await self.session.commit()
        return conversation

    async def _queue_text(self, conversation, body="أهلاً بك في العيادة"):
        """One queued outbound text inside the window (inbound first)."""
        await ConversationService.add_message(
            self.session, TENANT_ID, conversation_id=conversation.id,
            direction="inbound", sender_type="customer", body="مرحبا",
        )
        message = await ConversationService.add_message(
            self.session, TENANT_ID, conversation_id=conversation.id,
            direction="outbound", sender_type="ai", body=body,
        )
        await self.session.commit()
        return message

    async def _set_anchor(self, conversation, hours_ago: float):
        await self.session.execute(
            sa_update(Conversation)
            .where(Conversation.id == conversation.id)
            .values(last_customer_message_at=datetime.now(UTC) - timedelta(hours=hours_ago))
        )
        await self.session.commit()

    async def _message(self, message_id):
        # refresh: the worker writes through Core UPDATEs, so the
        # identity-mapped instance would otherwise report pre-drain
        # values (helpers.make_session uses expire_on_commit=False).
        obj = (
            await self.session.execute(select(Message).where(Message.id == message_id))
        ).scalar_one()
        await self.session.refresh(obj)
        return obj

    async def _drain(self, **kwargs):
        return await drain_outbound_whatsapp(
            self.session, TENANT_ID, http_client=self.client, **kwargs
        )

    # -- send success ----------------------------------------------------

    async def test_send_success_text_inside_window(self):
        await self._seed_integration()
        conversation = await self._conversation()
        message = await self._queue_text(conversation)
        result = await self._drain()
        self.assertEqual(result["sent"], 1)
        self.assertEqual(result["failed"], 0)
        stored = await self._message(message.id)
        self.assertEqual(stored.status, "sent")
        # First default (unscripted) fake response: wamid.TEST1.
        self.assertEqual(stored.channel_message_id, "wamid.TEST1")
        self.assertEqual(stored.send_attempts, 1)
        self.assertEqual(len(self.fake.requests), 1)
        req = self.fake.requests[0]
        self.assertEqual(req["path"], f"/v27.0/{PHONE_NUMBER_ID}/messages")
        self.assertEqual(req["headers"].get("Authorization"), f"Bearer {FAKE_TOKEN}")
        self.assertEqual(req["json"]["messaging_product"], "whatsapp")
        self.assertEqual(req["json"]["to"], PHONE)
        self.assertEqual(req["json"]["type"], "text")
        self.assertEqual(req["json"]["text"]["body"], "أهلاً بك في العيادة")

    async def test_template_outside_window(self):
        await self._seed_integration()
        conversation = await self._conversation()
        await self._set_anchor(conversation, hours_ago=26)
        self.session.add(
            MessageTemplate(
                tenant_id=TENANT_ID, name="appointment_reminder",
                status="approved", language="ar", body_text="تذكير {{1}}",
                provider="whatsapp", category="UTILITY",
            )
        )
        message = await ConversationService.add_message(
            self.session, TENANT_ID, conversation_id=conversation.id,
            direction="outbound", sender_type="ai",
            template_name="appointment_reminder",
            template_vars={"clinic": "عيادة الاختبار", "hours": "24"},
        )
        await self.session.commit()
        result = await self._drain()
        self.assertEqual(result["sent"], 1)
        stored = await self._message(message.id)
        self.assertEqual(stored.status, "sent")
        req = self.fake.requests[0]
        self.assertEqual(req["json"]["type"], "template")
        self.assertEqual(req["json"]["template"]["name"], "appointment_reminder")
        self.assertEqual(req["json"]["template"]["language"]["code"], "ar")

    # -- window rules ----------------------------------------------------

    async def test_freeform_outside_window_blocked_without_http_call(self):
        await self._seed_integration()
        conversation = await self._conversation()
        await self._set_anchor(conversation, hours_ago=26)
        # Insert directly: add_message would (correctly) refuse this.
        message = Message(
            tenant_id=TENANT_ID, conversation_id=conversation.id,
            direction="outbound", sender_type="ai", channel="whatsapp",
            body="نص حر بعد انتهاء النافذة", status="queued",
        )
        self.session.add(message)
        await self.session.commit()
        result = await self._drain()
        self.assertEqual(result["blocked_window"], 1)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(len(self.fake.requests), 0)
        stored = await self._message(message.id)
        self.assertEqual(stored.status, "failed")
        self.assertIn("window", stored.error)

    # -- retries ----------------------------------------------------------

    async def test_transient_failure_retries_then_succeeds(self):
        await self._seed_integration()
        conversation = await self._conversation()
        message = await self._queue_text(conversation)
        self.fake.responses = [
            (500, {"error": {"message": "temporary failure", "code": 500}}),
            (200, {"messages": [{"id": FAKE_WAMID}]}),
        ]
        first = await self._drain()
        self.assertEqual(first["retried"], 1)
        self.assertEqual(first["sent"], 0)
        stored = await self._message(message.id)
        self.assertEqual(stored.status, "queued")
        self.assertEqual(stored.send_attempts, 1)
        self.assertIsNotNone(stored.next_attempt_at)
        # Backoff not elapsed yet: a second drain must not re-send.
        second = await self._drain()
        self.assertEqual(second["checked"], 0)
        self.assertEqual(len(self.fake.requests), 1)
        # Force the retry due, then drain again: the send succeeds.
        await self.session.execute(
            sa_update(Message).where(Message.id == message.id).values(
                next_attempt_at=datetime.now(UTC) - timedelta(seconds=1)
            )
        )
        await self.session.commit()
        third = await self._drain()
        self.assertEqual(third["sent"], 1)
        self.assertEqual(len(self.fake.requests), 2)
        stored = await self._message(message.id)
        self.assertEqual(stored.status, "sent")

    async def test_permanent_failure_no_retry(self):
        await self._seed_integration()
        conversation = await self._conversation()
        message = await self._queue_text(conversation)
        self.fake.responses = [
            (400, {"error": {"message": "131047: Re-engagement message", "code": 131047}}),
        ]
        result = await self._drain()
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["retried"], 0)
        stored = await self._message(message.id)
        self.assertEqual(stored.status, "failed")
        self.assertEqual(stored.send_attempts, 1)
        self.assertIn("131047", stored.error)
        # A failed row is never due again: no second POST.
        again = await self._drain()
        self.assertEqual(again["checked"], 0)
        self.assertEqual(len(self.fake.requests), 1)

    async def test_unknown_result_not_retried(self):
        await self._seed_integration()
        conversation = await self._conversation()
        message = await self._queue_text(conversation)
        self.fake.responses = [(200, {"success": True})]  # 2xx, no message id
        result = await self._drain()
        self.assertEqual(result["unknown"], 1)
        stored = await self._message(message.id)
        self.assertEqual(stored.status, "unknown")
        again = await self._drain()
        self.assertEqual(again["checked"], 0)
        self.assertEqual(len(self.fake.requests), 1)

    async def test_duplicate_provider_id_does_not_kill_batch(self):
        # Meta never reuses a message id — but if it did, the second
        # row's settle must not raise out of the drain and strand the
        # batch: the send was accepted, so the row is 'sent' with the
        # collision noted and no provider id.
        await self._seed_integration()
        conversation = await self._conversation()
        first = await self._queue_text(conversation, body="first")
        second = await self._queue_text(conversation, body="second")
        self.fake.responses = [
            (200, {"messages": [{"id": "wamid.DUPLICATE"}]}),
            (200, {"messages": [{"id": "wamid.DUPLICATE"}]}),
        ]
        result = await self._drain()
        self.assertEqual(result["sent"], 2)
        self.assertEqual(result["failed"], 0)
        self.assertEqual((await self._message(first.id)).status, "sent")
        self.assertEqual(
            (await self._message(first.id)).channel_message_id, "wamid.DUPLICATE"
        )
        stored_second = await self._message(second.id)
        self.assertEqual(stored_second.status, "sent")
        self.assertIsNone(stored_second.channel_message_id)
        self.assertIn("already recorded", stored_second.error)

    def test_classify_send_error(self):
        self.assertEqual(
            classify_send_error(Exception("whatsapp send failed: 500 oops")), "retryable")
        self.assertEqual(
            classify_send_error(Exception("whatsapp send failed: 429 slow down")),
            "retryable",
        )
        self.assertEqual(
            classify_send_error(Exception("whatsapp send failed: 400 bad request")),
            "permanent",
        )
        self.assertEqual(
            classify_send_error(Exception("whatsapp send: no message id in response: {}")),
            "unknown_result",
        )
        self.assertEqual(
            classify_send_error(httpx.ConnectTimeout("connect")), "retryable")

    # -- status callbacks -------------------------------------------------

    async def test_status_callback_progression_is_monotonic(self):
        conversation = await self._conversation()
        message = await self._queue_text(conversation)
        await self.session.execute(
            sa_update(Message).where(Message.id == message.id).values(
                status="sent", channel_message_id="wamid.OUT1"
            )
        )
        await self.session.commit()
        payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "id": PHONE_NUMBER_ID,
                "changes": [{
                    "field": "messages",
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"phone_number_id": PHONE_NUMBER_ID},
                        "statuses": [
                            {"id": "wamid.OUT1", "status": "delivered",
                             "timestamp": "1796000001", "recipient_id": PHONE},
                            {"id": "wamid.OUT1", "status": "read",
                             "timestamp": "1796000002", "recipient_id": PHONE},
                        ],
                    },
                }],
            }],
        }
        from app.modules.conversations.gateway.ingest import IngestService

        updates = whatsapp_adapter.parse_status_updates(payload)
        self.assertEqual([u.status for u in updates], ["delivered", "read"])
        await IngestService.apply_status_updates(self.session, TENANT_ID, updates)
        await self.session.commit()
        self.assertEqual((await self._message(message.id)).status, "read")
        # A late 'sent' receipt must not regress a 'read' row.
        late = whatsapp_adapter.parse_status_updates({
            "entry": [{"changes": [{"value": {"statuses": [
                {"id": "wamid.OUT1", "status": "sent", "timestamp": "1796000000",
                 "recipient_id": PHONE},
            ]}}]}]
        })
        await IngestService.apply_status_updates(self.session, TENANT_ID, late)
        await self.session.commit()
        self.assertEqual((await self._message(message.id)).status, "read")

    # -- idempotency ------------------------------------------------------

    async def test_idempotent_double_drain(self):
        await self._seed_integration()
        conversation = await self._conversation()
        await self._queue_text(conversation)
        first = await self._drain()
        second = await self._drain()
        self.assertEqual(first["sent"], 1)
        self.assertEqual(second["checked"], 0)
        self.assertEqual(second["sent"], 0)
        self.assertEqual(len(self.fake.requests), 1)

    async def test_stale_sending_claim_recovered_fresh_claim_skipped(self):
        await self._seed_integration()
        conversation = await self._conversation()
        stale = await self._queue_text(conversation, body="stale claim")
        fresh = await self._queue_text(conversation, body="fresh claim")
        await self.session.execute(
            sa_update(Message).where(Message.id == stale.id).values(
                status="sending",
                next_attempt_at=datetime.now(UTC) - timedelta(seconds=1),
            )
        )
        await self.session.execute(
            sa_update(Message).where(Message.id == fresh.id).values(
                status="sending",
                next_attempt_at=datetime.now(UTC) + timedelta(minutes=10),
            )
        )
        await self.session.commit()
        result = await self._drain()
        self.assertEqual(result["sent"], 1)
        self.assertEqual((await self._message(stale.id)).status, "sent")
        self.assertEqual((await self._message(fresh.id)).status, "sending")
        self.assertEqual(len(self.fake.requests), 1)

    # -- credentials ------------------------------------------------------

    async def test_no_credentials_skips_without_failing(self):
        conversation = await self._conversation()
        message = await self._queue_text(conversation)
        result = await self._drain()
        self.assertTrue(result["skipped_no_credentials"])
        self.assertEqual(result["sent"], 0)
        self.assertEqual(len(self.fake.requests), 0)
        stored = await self._message(message.id)
        self.assertEqual(stored.status, "queued")
        self.assertEqual(stored.send_attempts, 0)

    async def test_env_fallback_credentials(self):
        settings.whatsapp_phone_number_id = PHONE_NUMBER_ID
        settings.whatsapp_access_token = "env-fake-token"
        conversation = await self._conversation()
        await self._queue_text(conversation)
        result = await self._drain()
        self.assertEqual(result["sent"], 1)
        self.assertEqual(
            self.fake.requests[0]["headers"].get("Authorization"),
            "Bearer env-fake-token",
        )

    # -- settings screen <-> worker unification (review-2 item 6) ------
    # The number saved on the clinic (the settings screen) is the
    # send number; the token comes from the Integration row / env.
    async def _set_clinic_number(self, number):
        self.seed["clinic"].whatsapp_phone_number_id = number
        await self.session.commit()

    async def test_clinic_number_with_env_token_drives_send(self):
        # The screen saved the number, the env carries only the token
        # (no env number at all): the worker still sends, from the
        # saved number. Before the unification this was a silent
        # no-send — the worker never looked at the clinic field.
        await self._set_clinic_number(PHONE_NUMBER_ID)
        settings.whatsapp_access_token = "env-fake-token"
        settings.whatsapp_phone_number_id = ""
        conversation = await self._conversation()
        message = await self._queue_text(conversation)
        result = await self._drain()
        self.assertEqual(result["sent"], 1, result)
        self.assertEqual(
            self.fake.requests[0]["path"], f"/v27.0/{PHONE_NUMBER_ID}/messages")
        stored = await self._message(message.id)
        self.assertEqual(stored.status, "sent")

    async def test_clinic_number_agrees_with_integration_sends(self):
        await self._seed_integration()
        await self._set_clinic_number(PHONE_NUMBER_ID)
        conversation = await self._conversation()
        await self._queue_text(conversation)
        result = await self._drain()
        self.assertEqual(result["sent"], 1, result)
        self.assertEqual(
            self.fake.requests[0]["path"], f"/v27.0/{PHONE_NUMBER_ID}/messages")

    async def test_clinic_number_mismatch_with_integration_skips(self):
        # Saved number disagrees with the connected credentials: the
        # channel is a mismatch, the worker sends nothing (and burns
        # no retries), and the drain says why.
        await self._seed_integration()
        await self._set_clinic_number("999999999999999")
        conversation = await self._conversation()
        message = await self._queue_text(conversation)
        result = await self._drain()
        self.assertTrue(result["skipped_no_credentials"])
        self.assertEqual(result.get("connection_reason"), "number_mismatch")
        self.assertEqual(result["sent"], 0)
        self.assertEqual(len(self.fake.requests), 0)
        stored = await self._message(message.id)
        self.assertEqual(stored.status, "queued")
        self.assertEqual(stored.send_attempts, 0)

    async def test_clinic_number_without_token_skips(self):
        await self._set_clinic_number(PHONE_NUMBER_ID)
        conversation = await self._conversation()
        message = await self._queue_text(conversation)
        result = await self._drain()
        self.assertTrue(result["skipped_no_credentials"])
        self.assertEqual(result.get("connection_reason"), "no_token")
        self.assertEqual(result["sent"], 0)
        stored = await self._message(message.id)
        self.assertEqual(stored.status, "queued")

    async def test_connection_status_reasons(self):
        from app.modules.conversations.worker import whatsapp_connection_status

        # Nothing anywhere: no_number, and no token value in the dict.
        status = await whatsapp_connection_status(self.session, TENANT_ID)
        self.assertFalse(status["connected"])
        self.assertEqual(status["reason"], "no_number")
        self.assertIsNone(status["phone_number_id"])
        self.assertNotIn("access_token", json.dumps(status))
        # Number saved, no token: no_token.
        await self._set_clinic_number(PHONE_NUMBER_ID)
        status = await whatsapp_connection_status(self.session, TENANT_ID)
        self.assertEqual(status["reason"], "no_token")
        self.assertEqual(status["phone_number_id"], PHONE_NUMBER_ID)
        self.assertEqual(status["number_source"], "clinic")
        self.assertIsNone(status["token_source"])
        # Matching Integration: connected, token source named, never valued.
        await self._seed_integration()
        status = await whatsapp_connection_status(self.session, TENANT_ID)
        self.assertTrue(status["connected"])
        self.assertEqual(status["reason"], "connected")
        self.assertEqual(status["token_source"], "integration")
        self.assertNotIn(FAKE_TOKEN, json.dumps(status))

    # -- webhook ingest drain ---------------------------------------------

    async def test_webhook_drain_stores_inbound_and_applies_status(self):
        await self._seed_integration()
        conversation = await self._conversation()
        outbound = await self._queue_text(conversation)
        await self.session.execute(
            sa_update(Message).where(Message.id == outbound.id).values(
                status="sent", channel_message_id="wamid.OUT1"
            )
        )
        event = WebhookEvent(
            tenant_id=TENANT_ID, provider="whatsapp",
            processing_status="pending", attempts=0,
            payload={
                "object": "whatsapp_business_account",
                "entry": [{
                    "id": PHONE_NUMBER_ID,
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "messaging_product": "whatsapp",
                                "metadata": {
                                    "display_phone_number": PHONE,
                                    "phone_number_id": PHONE_NUMBER_ID,
                                },
                                "contacts": [{
                                    "profile": {"name": "Test Patient"},
                                    "wa_id": PHONE,
                                }],
                                "messages": [{
                                    "from": PHONE, "id": "wamid.IN1",
                                    "timestamp": "1796000000", "type": "text",
                                    "text": {"body": "أريد حجز موعد"},
                                }],
                                "statuses": [{
                                    "id": "wamid.OUT1", "status": "delivered",
                                    "timestamp": "1796000001", "recipient_id": PHONE,
                                }],
                            },
                        },
                    ],
                }],
            },
        )
        self.session.add(event)
        await self.session.commit()
        from app.core.events.writer import add_outbox_event

        await add_outbox_event(
            self.session, aggregate_type="webhook", aggregate_id=event.id,
            event_type="webhook.ingest", tenant_id=TENANT_ID,
            payload={"webhook_event_id": str(event.id)},
        )
        await self.session.commit()
        result = await drain_webhook_events(self.session, tenant_id=TENANT_ID)
        self.assertEqual(result["processed"], 1)
        self.assertEqual(result["failed"], 0)
        stored_event = (
            await self.session.execute(select(WebhookEvent).where(WebhookEvent.id == event.id))
        ).scalar_one()
        self.assertEqual(stored_event.processing_status, "processed")
        inbound = (
            await self.session.execute(
                select(Message).where(
                    Message.tenant_id == TENANT_ID,
                    Message.channel_message_id == "wamid.IN1",
                )
            )
        ).scalar_one_or_none()
        self.assertIsNotNone(inbound)
        self.assertEqual(inbound.direction, "inbound")
        self.assertEqual(inbound.body, "أريد حجز موعد")
        self.assertEqual((await self._message(outbound.id)).status, "delivered")
        from app.core.events.writer import OutboxEvent

        outbox = (
            await self.session.execute(
                select(OutboxEvent).where(OutboxEvent.aggregate_id == event.id)
            )
        ).scalar_one()
        self.assertIsNotNone(outbox.processed_at)

    # -- scheduled jobs side ---------------------------------------------

    async def test_jobs_run_delivers_confirmation_reminder_and_no_show(self):
        """Scope note: the jobs side is covered too — a single
        POST /api/jobs/run runs the due jobs (confirmation, 24h
        reminder, no-show follow-up) AND delivers the messages they
        queue, through the same fake Graph API."""
        from fastapi import Request

        from app.modules.ai.agents.clinic.models import Appointment, ClinicAgentJob
        from app.routers.dashboard import run_jobs_cron

        await self._seed_integration()
        conversation = await self._conversation()
        # The patient booked over WhatsApp, so the window is open — and
        # with the template-vars fix all three jobs now send as
        # templates (confirmation and no-show follow-up carry their
        # template name and body variables too).
        await ConversationService.add_message(
            self.session, TENANT_ID, conversation_id=conversation.id,
            direction="inbound", sender_type="customer", body="عايز أحجز",
        )
        # The 24h reminder sends as an approved Utility template.
        self.session.add(
            MessageTemplate(
                tenant_id=TENANT_ID, name="appointment_reminder",
                status="approved", language="ar", body_text="تذكير {{1}}",
                provider="whatsapp", category="UTILITY",
            )
        )
        clinic = self.seed["clinic"]
        appt = Appointment(
            tenant_id=TENANT_ID, clinic_id=clinic.id,
            patient_phone=PHONE, patient_name="Test",
            service_name="تنظيف", doctor_name="د. الاختبار",
            starts_at=datetime.now(UTC) + timedelta(days=1),
            status="confirmed",
        )
        self.session.add(appt)
        # The no-show follow-up belongs to a MISSED appointment: the
        # late-delivery guard (P0-4) only sends it while the appointment
        # is still no_show, so it needs its own no_show row — a
        # follow-up for the confirmed appointment above is exactly
        # what the guard cancels ("we missed you" for a visit that
        # has not happened yet).
        missed = Appointment(
            tenant_id=TENANT_ID, clinic_id=clinic.id,
            patient_phone=PHONE, patient_name="Test",
            service_name="تنظيف", doctor_name="د. الاختبار",
            starts_at=datetime.now(UTC) - timedelta(hours=3),
            status="no_show",
        )
        self.session.add(missed)
        await self.session.flush()
        past = datetime.now(UTC) - timedelta(minutes=1)
        for kind, target in (
            ("booking_confirmation", appt),
            ("reminder_24h", appt),
            ("no_show_followup", missed),
        ):
            self.session.add(
                ClinicAgentJob(
                    tenant_id=TENANT_ID, clinic_id=clinic.id, kind=kind,
                    appointment_id=target.id, patient_phone=PHONE,
                    run_at=past, status="pending", payload={},
                )
            )
        await self.session.commit()
        scope = {
            "type": "http", "method": "POST", "path": "/api/jobs/run",
            "headers": [(b"x-jobs-secret", b"test-secret")],
        }
        response = await run_jobs_cron(Request(scope), None, self.session)
        self.assertTrue(response["ok"])
        mine = [r for r in response["results"] if r["clinic_id"] == str(clinic.id)][0]
        self.assertEqual(mine["total"], 3)
        self.assertEqual(mine["done"], 3)
        self.assertEqual(mine["failed"], 0)
        self.assertEqual(mine["whatsapp"]["sent"], 3)
        self.assertEqual(len(self.fake.requests), 3)
        sent_types = sorted(req["json"]["type"] for req in self.fake.requests)
        self.assertEqual(sent_types, ["template", "template", "template"])
        template_names = sorted(
            req["json"]["template"]["name"]
            for req in self.fake.requests
            if req["json"]["type"] == "template"
        )
        self.assertEqual(
            template_names,
            ["appointment_reminder", "booking_confirmation", "no_show_followup"],
        )
        template_req = next(
            req for req in self.fake.requests
            if req["json"]["type"] == "template"
            and req["json"]["template"]["name"] == "appointment_reminder"
        )
        self.assertEqual(template_req["json"]["template"]["name"], "appointment_reminder")
        jobs = (
            await self.session.execute(
                select(ClinicAgentJob).where(
                    ClinicAgentJob.tenant_id == TENANT_ID,
                    ClinicAgentJob.clinic_id == clinic.id,
                )
            )
        ).scalars().all()
        self.assertEqual(len(jobs), 3)
        self.assertTrue(all(job.status == "done" for job in jobs))
        delivered = (
            await self.session.execute(
                select(Message).where(
                    Message.tenant_id == TENANT_ID,
                    Message.conversation_id == conversation.id,
                    Message.direction == "outbound",
                    Message.status == "sent",
                )
            )
        ).scalars().all()
        self.assertEqual(len(delivered), 3)

    # -- full cron path ----------------------------------------------------

    async def test_jobs_run_wires_webhook_and_outbound(self):
        from fastapi import Request

        from app.routers.dashboard import run_jobs_cron

        await self._seed_integration()
        conversation = await self._conversation()
        queued = await self._queue_text(conversation)
        event = WebhookEvent(
            tenant_id=TENANT_ID, provider="whatsapp",
            processing_status="pending", attempts=0,
            payload={
                "object": "whatsapp_business_account",
                "entry": [{
                    "id": PHONE_NUMBER_ID,
                    "changes": [{
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": PHONE,
                                "phone_number_id": PHONE_NUMBER_ID,
                            },
                            "contacts": [{"profile": {"name": "T"}, "wa_id": PHONE}],
                            "messages": [{
                                "from": PHONE, "id": "wamid.IN2",
                                "timestamp": "1796000000", "type": "text",
                                "text": {"body": "مرحبا"},
                            }],
                        },
                    }],
                }],
            },
        )
        self.session.add(event)
        await self.session.commit()
        scope = {
            "type": "http", "method": "POST", "path": "/api/jobs/run",
            "headers": [(b"x-jobs-secret", b"test-secret")],
        }
        response = await run_jobs_cron(Request(scope), None, self.session)
        self.assertTrue(response["ok"])
        mine = [r for r in response["results"] if r["clinic_id"]][0]
        self.assertEqual(mine["webhook"]["processed"], 1)
        self.assertEqual(mine["whatsapp"]["sent"], 1)
        self.assertEqual((await self._message(queued.id)).status, "sent")
        self.assertEqual(len(self.fake.requests), 1)


if __name__ == "__main__":
    unittest.main()
