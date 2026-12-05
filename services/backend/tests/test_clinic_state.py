"""State tests — ported assertions from the store agent's state suite."""

import unittest
import uuid

from app.modules.ai.agents.clinic.state import (
    StaleStateError,
    apply_patch,
    load_state,
    set_last_appointment,
    set_pending_booking,
)
from tests.helpers import CONVERSATION_ID, TENANT_ID, make_session


class TestState(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = await make_session()

    async def asyncTearDown(self):
        await self.session.close()

    async def test_patch_appends_and_dedupes(self):
        service_id = str(uuid.uuid4())
        state = await apply_patch(
            self.session, TENANT_ID, CONVERSATION_ID, {"shown_services": [service_id]}
        )
        self.assertEqual(state.state_version, 1)
        self.assertEqual(state.shown_services, [service_id])
        # Re-applying the same id is a no-op: version does not move.
        state = await apply_patch(
            self.session,
            TENANT_ID,
            CONVERSATION_ID,
            {"shown_services": [service_id]},
            expected_version=1,
        )
        self.assertEqual(state.state_version, 1)

    async def test_unknown_patch_key_fails_loudly(self):
        with self.assertRaises(Exception) as ctx:
            await apply_patch(
                self.session, TENANT_ID, CONVERSATION_ID, {"shown_items": ["x"]}
            )
        self.assertIn("unknown state patch keys", str(ctx.exception))

    async def test_stale_version_raises_and_retry_works(self):
        await apply_patch(
            self.session, TENANT_ID, CONVERSATION_ID, {"shown_services": ["a"]}
        )
        with self.assertRaises(StaleStateError):
            await apply_patch(
                self.session,
                TENANT_ID,
                CONVERSATION_ID,
                {"shown_services": ["b"]},
                expected_version=0,
            )
        state = await apply_patch(
            self.session, TENANT_ID, CONVERSATION_ID, {"shown_services": ["b"]}
        )
        self.assertEqual(state.shown_services, ["a", "b"])

    async def test_pending_booking_is_server_side_replace(self):
        await set_pending_booking(
            self.session,
            TENANT_ID,
            CONVERSATION_ID,
            {"service_id": "s1", "starts_at": "2026-12-06T10:00:00+00:00"},
        )
        state = await load_state(self.session, TENANT_ID, CONVERSATION_ID)
        self.assertEqual(state.pending_booking["service_id"], "s1")
        # Patient changes their mind: replaced, not appended.
        await set_pending_booking(
            self.session,
            TENANT_ID,
            CONVERSATION_ID,
            {"service_id": "s2", "starts_at": "2026-12-07T10:00:00+00:00"},
        )
        state = await load_state(self.session, TENANT_ID, CONVERSATION_ID)
        self.assertEqual(state.pending_booking["service_id"], "s2")

    async def test_last_appointment_set_from_tool_result(self):
        appt_id = uuid.uuid4()
        await set_last_appointment(self.session, TENANT_ID, CONVERSATION_ID, appt_id)
        state = await load_state(self.session, TENANT_ID, CONVERSATION_ID)
        self.assertEqual(state.last_appointment_id, appt_id)


if __name__ == "__main__":
    unittest.main()
