"""Audit review-2 item 7 — the three enforced gaps.

(a) Consent store: marketing is opt-in. No record, or an opt-out,
    refuses the promotional door; transactional messages are
    unaffected. (b) LLM daily budget: at/over budget the turn makes
    no model call, hands over with no reply, and records the block.
(c) Daily bot-message cap: at the cap the bot sends nothing and hands
    the thread to a human; the cap state is visible in the dashboard
    API (agent config, reports, conversation detail).
"""

import unittest
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from sqlalchemy import func, select

from app.core.consent import (
    evaluate_outbound_consent,
    get_marketing_consent,
    record_consent,
)
from app.core.events.writer import OutboxEvent
from app.modules.ai.agents.clinic.limits import (
    bot_cap_state,
    clinic_today_str,
    llm_budget_state,
)
from app.modules.ai.agents.clinic.models import LlmUsage
from app.modules.ai.agents.clinic.runner import AgentRunResult
from app.modules.ai.agents.clinic.turn import TurnInput, TurnOutcome, run_clinic_turn
from app.modules.ai.handover import Handover
from app.modules.conversations.gateway.base import InboundMessage
from app.modules.conversations.models import Message
from app.modules.conversations.policy import OutboundBlockedError
from app.modules.conversations.service import ConversationService
from app.modules.customers.service import CustomerService
from app.modules.identity.models import User
from app.routers.dashboard import DashboardAuth
from tests.helpers import (
    AGENT_ID,
    CONVERSATION_ID,
    PATIENT_PHONE,
    TENANT_ID,
    make_session,
    seed_clinic,
)


class FakeRunner:
    """Stand-in for SimpleRunner: returns a grounded result, counts calls."""

    client = None

    def __init__(self):
        self.calls = 0

    async def run(self, session, tenant_id, **kwargs):
        self.calls += 1
        return AgentRunResult(
            content="تنظيف الأسنان بـ 200 ريال",
            tool_calls_made=[
                {
                    "name": "search_services",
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
        )


def _turn_input(**overrides):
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


class TestReview2Gaps(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.clinic = self.seed["clinic"]
        self.today = clinic_today_str(self.clinic.timezone)

    async def asyncTearDown(self):
        await self.session.close()

    # -- shared setup -------------------------------------------------

    async def _conversation(self, channel="whatsapp", phone="+966500000050"):
        """Customer + open conversation with an inbound anchor (window open)."""
        customer = await CustomerService.get_or_create_by_identity(
            self.session, TENANT_ID, channel=channel, external_id=phone,
            name="مريض الاختبار",
        )
        conv = await ConversationService.get_or_create(
            self.session, TENANT_ID, customer_id=customer.id, channel=channel
        )
        await ConversationService.add_message(
            self.session, TENANT_ID, conversation_id=conv.id,
            direction="inbound", sender_type="customer", body="مرحبا",
        )
        await self.session.flush()
        return customer, conv

    async def _add_ai_messages(self, conv, count, body="رد البوت"):
        for _ in range(count):
            await ConversationService.add_message(
                self.session, TENANT_ID, conversation_id=conv.id,
                direction="outbound", sender_type="ai", body=body,
            )
        await self.session.flush()

    async def _ai_message_count(self, conv):
        return int(
            (
                await self.session.execute(
                    select(func.count()).select_from(Message).where(
                        Message.tenant_id == TENANT_ID,
                        Message.conversation_id == conv.id,
                        Message.direction == "outbound",
                        Message.sender_type == "ai",
                    )
                )
            ).scalar_one()
        )

    def _auth(self):
        return DashboardAuth(
            user=User(
                id=uuid.uuid4(), email="owner@example.com", full_name="Owner",
                password_hash="x", is_active=True, auth_version=0,
            ),
            tenant_id=TENANT_ID, role_code="owner", clinic=self.clinic,
        )

    async def _seed_usage(self, cost_usd):
        self.session.add(LlmUsage(
            tenant_id=TENANT_ID, clinic_id=self.clinic.id, date=self.today,
            purpose="chat", model="test", tokens_in=100, tokens_out=50,
            cost_usd=cost_usd,
        ))
        await self.session.flush()

    # -- (a) consent store --------------------------------------------

    async def test_promotional_blocked_without_consent_record(self):
        customer, conv = await self._conversation()
        result = await evaluate_outbound_consent(
            self.session, TENANT_ID, customer_id=customer.id,
            channel="whatsapp",
        )
        self.assertFalse(result.allowed)
        self.assertEqual(result.status, "none")
        with self.assertRaises(OutboundBlockedError):
            await ConversationService.add_promotional_message(
                self.session, TENANT_ID, conversation_id=conv.id,
                body="عرض خاص على التنظيف",
            )

    async def test_opt_in_allows_promotional(self):
        customer, conv = await self._conversation()
        await record_consent(
            self.session, TENANT_ID, customer_id=customer.id,
            status="opt_in", channel="whatsapp", source="dashboard",
        )
        result = await evaluate_outbound_consent(
            self.session, TENANT_ID, customer_id=customer.id,
            channel="whatsapp",
        )
        self.assertTrue(result.allowed)
        self.assertEqual(result.status, "opt_in")
        message = await ConversationService.add_promotional_message(
            self.session, TENANT_ID, conversation_id=conv.id,
            body="عرض خاص على التنظيف",
        )
        self.assertEqual(message.body, "عرض خاص على التنظيف")

    async def test_opt_out_flips_the_check(self):
        customer, conv = await self._conversation()
        await record_consent(
            self.session, TENANT_ID, customer_id=customer.id,
            status="opt_in", channel="whatsapp", source="dashboard",
        )
        self.assertTrue((await evaluate_outbound_consent(
            self.session, TENANT_ID, customer_id=customer.id,
            channel="whatsapp")).allowed)
        await record_consent(
            self.session, TENANT_ID, customer_id=customer.id,
            status="opt_out", channel="whatsapp", source="whatsapp_stop",
        )
        result = await evaluate_outbound_consent(
            self.session, TENANT_ID, customer_id=customer.id,
            channel="whatsapp",
        )
        self.assertFalse(result.allowed)
        self.assertEqual(result.status, "opt_out")
        with self.assertRaises(OutboundBlockedError):
            await ConversationService.add_promotional_message(
                self.session, TENANT_ID, conversation_id=conv.id,
                body="عرض خاص على التنظيف",
            )

    async def test_opt_out_leaves_transactional_allowed(self):
        customer, conv = await self._conversation()
        await record_consent(
            self.session, TENANT_ID, customer_id=customer.id,
            status="opt_out", channel="whatsapp", source="whatsapp_stop",
        )
        # Booking confirmations / reminders are transactional, not
        # marketing — the opt-out must never block them.
        message = await ConversationService.add_message(
            self.session, TENANT_ID, conversation_id=conv.id,
            direction="outbound", sender_type="system",
            body="تم تأكيد موعدك غداً الساعة 10 صباحاً",
        )
        self.assertEqual(message.body, "تم تأكيد موعدك غداً الساعة 10 صباحاً")

    async def test_channel_scoped_opt_out(self):
        customer, wa_conv = await self._conversation(channel="whatsapp")
        # Same customer, second channel: a fresh conversation row on the
        # same customer id (identities are per channel, the customer is not).
        ig_conv = await ConversationService.get_or_create(
            self.session, TENANT_ID, customer_id=customer.id, channel="instagram"
        )
        await ConversationService.add_message(
            self.session, TENANT_ID, conversation_id=ig_conv.id,
            direction="inbound", sender_type="customer", body="مرحبا",
        )
        await self.session.flush()
        await record_consent(
            self.session, TENANT_ID, customer_id=customer.id,
            status="opt_out", channel="whatsapp", source="whatsapp_stop",
        )
        self.assertFalse((await evaluate_outbound_consent(
            self.session, TENANT_ID, customer_id=customer.id,
            channel="whatsapp")).allowed)
        # The WhatsApp opt-out does not touch Instagram — but Instagram
        # still needs its own opt-in (no record there yet).
        self.assertFalse((await evaluate_outbound_consent(
            self.session, TENANT_ID, customer_id=customer.id,
            channel="instagram")).allowed)
        await record_consent(
            self.session, TENANT_ID, customer_id=customer.id,
            status="opt_in", channel="instagram", source="dashboard",
        )
        self.assertTrue((await evaluate_outbound_consent(
            self.session, TENANT_ID, customer_id=customer.id,
            channel="instagram")).allowed)
        message = await ConversationService.add_promotional_message(
            self.session, TENANT_ID, conversation_id=ig_conv.id,
            body="عرض خاص",
        )
        self.assertIsNotNone(message.id)

    async def test_global_opt_out_blocks_every_channel(self):
        customer, _conv = await self._conversation()
        await record_consent(
            self.session, TENANT_ID, customer_id=customer.id,
            status="opt_out", channel=None, source="dashboard",
        )
        for channel in ("whatsapp", "instagram", "messenger"):
            self.assertFalse((await evaluate_outbound_consent(
                self.session, TENANT_ID, customer_id=customer.id,
                channel=channel)).allowed)

    async def test_record_stores_timestamp_and_source(self):
        customer, _conv = await self._conversation()
        row = await record_consent(
            self.session, TENANT_ID, customer_id=customer.id,
            status="opt_in", channel="whatsapp", source="import",
        )
        self.assertIsNotNone(row.created_at)
        self.assertEqual(row.source, "import")
        current = await get_marketing_consent(
            self.session, TENANT_ID, customer_id=customer.id,
            channel="whatsapp",
        )
        self.assertEqual(current["status"], "opt_in")
        self.assertEqual(current["source"], "import")
        self.assertIsNotNone(current["updated_at"])

    # -- (b) LLM daily budget ------------------------------------------

    async def test_under_budget_turn_proceeds(self):
        await self._seed_usage(1.00)
        state = await llm_budget_state(self.session, self.clinic)
        self.assertFalse(state["exceeded"])
        self.assertEqual(state["spend_today_usd"], 1.0)
        runner = FakeRunner()
        outcome = await run_clinic_turn(self.session, _turn_input(), runner=runner)
        self.assertEqual(runner.calls, 1)
        self.assertEqual(outcome.reply, "تنظيف الأسنان بـ 200 ريال")
        self.assertIsNone(outcome.handover_reason)

    async def test_at_budget_turn_blocked_with_technical_ack_and_recorded(self):
        from app.modules.ai.agents.clinic.handover_reply import HANDOVER_ACK_TEXT

        await self._seed_usage(3.00)
        state = await llm_budget_state(self.session, self.clinic)
        self.assertTrue(state["exceeded"])
        runner = FakeRunner()
        outcome = await run_clinic_turn(self.session, _turn_input(), runner=runner)
        # P1-1 + decision 8.4: the block sends the fixed technical
        # ack (zero model calls — the ack needs no model), and the
        # block is still recorded.
        self.assertEqual(runner.calls, 0)
        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["technical"]["ar"]),
            outcome.reply,
        )
        self.assertEqual(outcome.handover_reason, "llm_daily_budget_exceeded")
        self.assertEqual(outcome.blocked_reason, "llm_daily_budget_exceeded")
        events = (
            await self.session.execute(
                select(OutboxEvent).where(
                    OutboxEvent.tenant_id == TENANT_ID,
                    OutboxEvent.event_type == "llm.budget_blocked",
                )
            )
        ).scalars().all()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["spend_today_usd"], 3.0)
        self.assertEqual(events[0].payload["budget_usd"], 3.0)

    async def test_over_budget_turn_blocked(self):
        from app.modules.ai.agents.clinic.handover_reply import HANDOVER_ACK_TEXT

        await self._seed_usage(5.25)
        runner = FakeRunner()
        outcome = await run_clinic_turn(self.session, _turn_input(), runner=runner)
        # Decision 8.4: the fixed technical ack, zero model calls.
        self.assertEqual(runner.calls, 0)
        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["technical"]["ar"]),
            outcome.reply,
        )
        self.assertEqual(outcome.handover_reason, "llm_daily_budget_exceeded")

    async def test_custom_budget_enforced(self):
        from app.modules.ai.agents.clinic.handover_reply import HANDOVER_ACK_TEXT

        self.clinic.limits = {"llm_daily_budget_usd": 0.5}
        await self.session.flush()
        await self._seed_usage(0.60)
        runner = FakeRunner()
        outcome = await run_clinic_turn(self.session, _turn_input(), runner=runner)
        # Decision 8.4: the fixed technical ack, zero model calls.
        self.assertEqual(runner.calls, 0)
        self.assertTrue(
            outcome.reply.startswith(HANDOVER_ACK_TEXT["technical"]["ar"]),
            outcome.reply,
        )
        self.assertEqual(outcome.handover_reason, "llm_daily_budget_exceeded")

    # -- (c) daily bot-message cap --------------------------------------

    async def _set_cap(self, cap):
        self.clinic.limits = {"max_bot_msgs_per_conversation_per_day": cap}
        await self.session.flush()

    async def _run_agent(self, conv, body="أبغى موعد"):
        from app.modules.ai.agents.clinic.webhook_reply import maybe_run_clinic_agent

        return await maybe_run_clinic_agent(
            self.session, tenant_id=TENANT_ID, channel="whatsapp",
            message=InboundMessage(
                channel="whatsapp", channel_message_id=f"wamid-{uuid.uuid4().hex[:8]}",
                customer_ref="+966500000050", customer_name="مريض الاختبار",
                body=body, content_type="text"),
            conversation_id=conv.id,
        )

    async def test_cap_state_counts_today_only(self):
        _customer, conv = await self._conversation()
        await self._set_cap(2)
        # One bot message from yesterday must not count toward today.
        self.session.add(Message(
            tenant_id=TENANT_ID, conversation_id=conv.id, channel="whatsapp",
            direction="outbound", sender_type="ai", body="قديم",
            created_at=datetime.now(UTC) - timedelta(days=1),
        ))
        await self.session.flush()
        state = await bot_cap_state(self.session, self.clinic, conv.id)
        self.assertEqual(state["sent_today"], 0)
        self.assertFalse(state["reached"])
        await self._add_ai_messages(conv, 1)
        state = await bot_cap_state(self.session, self.clinic, conv.id)
        self.assertEqual(state["sent_today"], 1)
        self.assertEqual(state["remaining"], 1)
        self.assertFalse(state["reached"])

    async def test_under_cap_bot_sends(self):
        _customer, conv = await self._conversation()
        await self._set_cap(2)
        await self._add_ai_messages(conv, 1)

        async def _fake_turn(session, params, **kwargs):
            return TurnOutcome(reply="أهلاً بك", grounding="skipped_no_facts")

        with patch(
            "app.modules.ai.agents.clinic.turn.run_clinic_turn", new=_fake_turn
        ):
            tag = await self._run_agent(conv)
        self.assertEqual(tag, "replied")
        self.assertEqual(await self._ai_message_count(conv), 2)
        handovers = (
            await self.session.execute(
                select(Handover).where(Handover.conversation_id == conv.id)
            )
        ).scalars().all()
        self.assertEqual(handovers, [])

    async def test_at_cap_bot_hands_over_without_sending(self):
        _customer, conv = await self._conversation()
        await self._set_cap(2)
        await self._add_ai_messages(conv, 2)
        state = await bot_cap_state(self.session, self.clinic, conv.id)
        self.assertTrue(state["reached"])

        calls = []

        async def _fake_turn(session, params, **kwargs):
            calls.append(1)
            return TurnOutcome(reply="أهلاً بك", grounding="skipped_no_facts")

        with patch(
            "app.modules.ai.agents.clinic.turn.run_clinic_turn", new=_fake_turn
        ):
            tag = await self._run_agent(conv)
        self.assertEqual(tag, "handoff")
        self.assertEqual(calls, [])
        self.assertEqual(await self._ai_message_count(conv), 2)
        handovers = (
            await self.session.execute(
                select(Handover).where(
                    Handover.conversation_id == conv.id,
                    Handover.status == "open",
                )
            )
        ).scalars().all()
        self.assertEqual(len(handovers), 1)
        self.assertEqual(handovers[0].reason, "bot_message_cap_reached")
        current = await ConversationService.get(self.session, TENANT_ID, conv.id)
        self.assertEqual(current.status, "waiting_human")

    # -- dashboard / API visibility --------------------------------------

    async def test_agent_config_shows_budget_and_cap_state(self):
        from app.routers.dashboard import get_agent_config

        _customer, conv = await self._conversation()
        await self._set_cap(2)
        await self._add_ai_messages(conv, 2)
        await self._seed_usage(1.00)
        config = await get_agent_config(session=self.session, auth=self._auth())
        self.assertEqual(config["spend_today_usd"], 1.0)
        self.assertEqual(config["llm_budget_usd"], 3.0)
        self.assertFalse(config["llm_budget_exceeded"])
        self.assertEqual(config["bot_message_cap"]["max_per_conversation_per_day"], 2)
        self.assertEqual(config["bot_message_cap"]["conversations_at_cap_today"], 1)
        await self._seed_usage(2.00)
        config = await get_agent_config(session=self.session, auth=self._auth())
        self.assertTrue(config["llm_budget_exceeded"])

    async def test_reports_show_budget_and_cap_state(self):
        from app.routers.dashboard import get_reports

        _customer, conv = await self._conversation()
        await self._set_cap(2)
        await self._add_ai_messages(conv, 2)
        await self._seed_usage(3.00)
        reports = await get_reports(session=self.session, auth=self._auth())
        self.assertTrue(reports["totals"]["budgetExceeded"])
        self.assertEqual(reports["totals"]["conversationsAtBotCap"], 1)

    async def test_conversation_detail_shows_cap_and_consent(self):
        from app.routers.dashboard import (
            get_conversation,
            record_conversation_consent,
            ConsentRecordRequest,
        )

        customer, conv = await self._conversation()
        await self._set_cap(2)
        await self._add_ai_messages(conv, 1)
        detail = await get_conversation(
            str(conv.id), session=self.session, auth=self._auth())
        self.assertEqual(detail["bot_msgs_today"], 1)
        self.assertEqual(detail["bot_cap"], 2)
        self.assertFalse(detail["bot_cap_reached"])
        self.assertIsNone(detail["marketing_consent"])
        result = await record_conversation_consent(
            str(conv.id), ConsentRecordRequest(status="opt_out"),
            session=self.session, auth=self._auth(),
        )
        self.assertEqual(result["marketing_consent"]["status"], "opt_out")
        detail = await get_conversation(
            str(conv.id), session=self.session, auth=self._auth())
        self.assertEqual(detail["marketing_consent"]["status"], "opt_out")
        self.assertFalse((await evaluate_outbound_consent(
            self.session, TENANT_ID, customer_id=customer.id,
            channel="whatsapp")).allowed)


if __name__ == "__main__":
    unittest.main()
