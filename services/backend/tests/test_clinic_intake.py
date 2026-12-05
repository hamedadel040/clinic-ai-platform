"""Intake tests — ported assertions from the store agent's intake suite."""

import unittest

from app.modules.ai.agents.clinic.intake import build_turn


class TestIntake(unittest.TestCase):
    def test_text_turn(self):
        turn = build_turn(body="عايز أحجز", content_type="text", attachments=[])
        self.assertEqual(turn.text, "عايز أحجز")
        self.assertFalse(turn.image_keys)
        self.assertFalse(turn.has_voice)

    def test_photo_with_caption_keeps_both(self):
        turn = build_turn(
            body="ده اللي واجعني",
            content_type="image",
            attachments=[("image/jpeg", "media/abc123")],
        )
        self.assertEqual(turn.image_keys, ["media/abc123"])
        self.assertEqual(turn.text_hint(), "ده اللي واجعني")

    def test_voice_without_transcript_is_visible_state(self):
        turn = build_turn(body=None, content_type="voice", attachments=[])
        self.assertTrue(turn.has_voice)
        self.assertIsNone(turn.voice_transcript)

    def test_other_media_acknowledged_not_interpreted(self):
        turn = build_turn(body=None, content_type="location", attachments=[])
        self.assertTrue(turn.other_media)

    def test_attachment_without_storage_key_skipped(self):
        turn = build_turn(
            body=None, content_type="image", attachments=[("image/jpeg", None)]
        )
        self.assertEqual(turn.image_keys, [])


if __name__ == "__main__":
    unittest.main()
