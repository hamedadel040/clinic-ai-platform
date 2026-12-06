"""No "preparing your reply" placeholder is ever sent to a patient.

Hamed's order (2026-12-06): the holding message "جارٍ تجهيز ردك، لحظة
من فضلك…" / "Working on your reply, one moment…" is not appropriate
and must be removed entirely — the patient simply waits for the real
reply. This test runs a SLOW turn (longer than the old 5 s holding
delay) and asserts the turn produces exactly the real reply and zero
placeholder messages.
"""

import asyncio
import unittest
import uuid
from unittest.mock import patch

from sqlalchemy import select

from app.modules.ai.agents.clinic.turn import TurnOutcome
from app.modules.ai.agents.clinic.webhook_reply import maybe_run_clinic_agent
from app.modules.conversations.gateway.base import InboundMessage
from app.modules.conversations.models import Message
from app.modules.conversations.service import ConversationService
from app.modules.customers.service import CustomerService
from tests.helpers import TENANT_ID, make_session, seed_clinic

PLACEHOLDER_TEXTS = (
    "جارٍ تجهيز ردك",
    "Working on your reply",
)


class TestNoHoldingPlaceholder(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self.clinic = self.seed["clinic"]
        # Generous bot-message cap so the cap never interferes.
        self.clinic.limits = {"max_bot_msgs_per_conversation_per_day": 100}
        await self.session.flush()

    async def asyncTearDown(self):
        await self.session.close()

    async def _conversation(self):
        customer = await CustomerService.get_or_create_by_identity(
            self.session, TENANT_ID, channel="whatsapp",
            external_id="+966500000060", name="مريض الاختبار",
        )
        conv = await ConversationService.get_or_create(
            self.session, TENANT_ID, customer_id=customer.id, channel="whatsapp"
        )
        await ConversationService.add_message(
            self.session, TENANT_ID, conversation_id=conv.id,
            direction="inbound", sender_type="customer", body="مرحبا",
        )
        await self.session.flush()
        return conv

    async def _ai_messages(self, conv):
        return (
            await self.session.execute(
                select(Message).where(
                    Message.tenant_id == TENANT_ID,
                    Message.conversation_id == conv.id,
                    Message.direction == "outbound",
                    Message.sender_type == "ai",
                )
            )
        ).scalars().all()

    async def test_slow_turn_sends_only_the_real_reply(self):
        conv = await self._conversation()

        async def _slow_turn(session, params, **kwargs):
            # Slower than the old 5 s holding delay: on the old code the
            # holding message fires while this turn is still running.
            await asyncio.sleep(7)
            return TurnOutcome(reply="أهلاً بك", grounding="skipped_no_facts")

        with patch(
            "app.modules.ai.agents.clinic.turn.run_clinic_turn", new=_slow_turn
        ):
            tag = await maybe_run_clinic_agent(
                self.session, tenant_id=TENANT_ID, channel="whatsapp",
                message=InboundMessage(
                    channel="whatsapp",
                    channel_message_id=f"wamid-{uuid.uuid4().hex[:8]}",
                    customer_ref="+966500000060", customer_name="مريض الاختبار",
                    body="أبغى موعد", content_type="text"),
                conversation_id=conv.id,
            )
        self.assertEqual(tag, "replied")
        messages = await self._ai_messages(conv)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].body, "أهلاً بك")
        for message in messages:
            for placeholder in PLACEHOLDER_TEXTS:
                self.assertNotIn(placeholder, message.body or "")


if __name__ == "__main__":
    unittest.main()
