"""Password-reset mailer tests.

A fake SMTP server (plain SMTP on localhost, no TLS, no real sending)
receives the mail, so the tests prove the real ``smtplib`` path end to
end: ``forgot-password`` -> email with a ``/reset-password?token=``
link -> the token works once -> expired/invalid tokens are rejected ->
unknown emails get the same response and no email.

The route functions are called directly with an isolated in-memory
SQLite session (``tests.helpers.make_session``), so these tests never
touch the shared dev database or the network.
"""

from __future__ import annotations

import asyncio
import re
import socket
import socketserver
import threading
import unittest
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from email.parser import BytesParser
from email.policy import default as default_policy
from unittest import mock

from fastapi import HTTPException
from sqlalchemy import select

from app.core.config import Settings
from app.core.mailer import (
    build_password_reset_link,
    mailer_configured,
    send_password_reset_email,
)
from app.core.security import hash_password, hash_reset_token, verify_password
from app.modules.identity.models import User
from app.routers.dashboard import (
    ForgotRequest,
    ResetRequest,
    forgot_password,
    reset_password,
)
from tests.helpers import make_session

TOKEN_RE = re.compile(r"reset-password\?token=([A-Za-z0-9_\-\.~%]+)")


def _run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------- fake SMTP


class _SMTPHandler(socketserver.StreamRequestHandler):
    """Minimal SMTP: EHLO/HELO, MAIL, RCPT, DATA, RSET, NOOP, QUIT."""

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


def _free_port() -> int:
    """A port nothing listens on (for the connection-failure test)."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _decoded(raw: bytes):
    """Parse a captured message and return (headers dict, plain-text body)."""
    msg = BytesParser(policy=default_policy).parsebytes(raw)
    return msg, msg.get_content()


def _settings(**overrides) -> Settings:
    kw = dict(
        smtp_host="127.0.0.1",
        smtp_port=0,
        smtp_use_tls=False,
        smtp_username="",
        smtp_password="",
        smtp_from="no-reply@clinic.example",
        dashboard_url="https://dashboard.example.com",
        dev_mode=False,
    )
    kw.update(overrides)
    return Settings(**kw)


# ------------------------------------------------------------ mailer unit


class TestMailerUnit(unittest.TestCase):
    def test_link_builder_matches_dashboard_reset_page(self):
        # The dashboard reset page reads ?token= from the query string.
        link = build_password_reset_link("https://dashboard.example.com/", "tok-123_ABC")
        self.assertEqual(
            link, "https://dashboard.example.com/reset-password?token=tok-123_ABC"
        )

    def test_send_delivers_reset_link_to_fake_smtp(self):
        server = FakeSMTPServer()
        try:
            settings = _settings(smtp_port=server.port)
            sent = send_password_reset_email(settings, "owner@example.com", "tok-abc")
            self.assertTrue(sent)
            self.assertEqual(len(server.messages), 1)
            mail_from, rcpts, raw = server.messages[0]
            self.assertEqual(mail_from, "<no-reply@clinic.example>")
            self.assertEqual(rcpts, ["<owner@example.com>"])
            headers, body = _decoded(raw)
            self.assertEqual(headers["To"], "owner@example.com")
            self.assertIn(
                "https://dashboard.example.com/reset-password?token=tok-abc", body
            )
            self.assertIn("tok-abc", body)
        finally:
            server.stop()

    def test_disabled_without_smtp_host(self):
        server = FakeSMTPServer()
        try:
            settings = _settings(smtp_host="", smtp_port=server.port)
            self.assertFalse(mailer_configured(settings))
            self.assertFalse(
                send_password_reset_email(settings, "owner@example.com", "tok")
            )
            self.assertEqual(server.messages, [])  # no connection attempted
        finally:
            server.stop()

    def test_disabled_without_dashboard_url(self):
        settings = _settings(dashboard_url="")
        self.assertFalse(mailer_configured(settings))
        self.assertFalse(send_password_reset_email(settings, "owner@example.com", "tok"))

    def test_smtp_failure_returns_false_not_raise(self):
        settings = _settings(smtp_port=_free_port())
        self.assertFalse(send_password_reset_email(settings, "owner@example.com", "tok"))


# ------------------------------------------------------- endpoint behaviour


class TestForgotPasswordMailer(unittest.TestCase):
    def setUp(self):
        self.server = FakeSMTPServer()
        self.settings = _settings(smtp_port=self.server.port)
        self.session = _run(make_session())

        async def _seed():
            self.session.add(User(
                email="owner@example.com", full_name="Owner",
                password_hash=hash_password("password-one"), is_active=True,
            ))
            self.session.add(User(
                email="inactive@example.com", full_name="Inactive",
                password_hash=hash_password("password-one"), is_active=False,
            ))
            await self.session.commit()

        _run(_seed())
        patcher = mock.patch(
            "app.routers.dashboard.get_settings", return_value=self.settings
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        async def _close():
            engine = self.session.get_bind()
            await self.session.close()
            if engine is not None:
                engine.dispose()  # sync in SQLAlchemy 2.x AsyncEngine

        _run(_close())
        self.server.stop()

    async def _user(self, email):
        return (await self.session.execute(
            select(User).where(User.email == email)
        )).scalar_one()

    def test_reset_requested_sends_email_and_token_works_once(self):
        resp = _run(forgot_password(ForgotRequest(email="owner@example.com"), self.session))
        self.assertEqual(resp, {"ok": True})
        self.assertEqual(len(self.server.messages), 1)
        _, _, raw = self.server.messages[0]
        headers, body = _decoded(raw)
        self.assertEqual(headers["To"], "owner@example.com")
        match = TOKEN_RE.search(body)
        self.assertIsNotNone(match, "email must contain a reset link")
        token = match.group(1)

        # The token in the email is the live one: it resets the password.
        ok = _run(reset_password(
            ResetRequest(token=token, new_password="brand-new-pass1"), self.session
        ))
        self.assertEqual(ok, {"ok": True})
        user = _run(self._user("owner@example.com"))
        self.assertTrue(verify_password("brand-new-pass1", user.password_hash))
        self.assertIsNone(user.reset_token_hash)  # consumed

        # ... and only once: the same token is now rejected.
        with self.assertRaises(HTTPException) as ctx:
            _run(reset_password(
                ResetRequest(token=token, new_password="another-pass1"), self.session
            ))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_unknown_email_same_response_no_email(self):
        resp = _run(forgot_password(ForgotRequest(email="nobody@example.com"), self.session))
        self.assertEqual(resp, {"ok": True})
        self.assertEqual(self.server.messages, [])

    def test_inactive_user_gets_no_email(self):
        resp = _run(forgot_password(
            ForgotRequest(email="inactive@example.com"), self.session
        ))
        self.assertEqual(resp, {"ok": True})
        self.assertEqual(self.server.messages, [])

    def test_expired_and_invalid_tokens_rejected(self):
        async def _set_token(expires_at):
            user = await self._user("owner@example.com")
            user.reset_token_hash = hash_reset_token("expired-token")
            user.reset_expires_at = expires_at
            await self.session.commit()

        _run(_set_token(datetime.now(UTC) - timedelta(minutes=1)))
        with self.assertRaises(HTTPException) as ctx:
            _run(reset_password(
                ResetRequest(token="expired-token", new_password="new-password-1"),
                self.session,
            ))
        self.assertEqual(ctx.exception.status_code, 400)
        with self.assertRaises(HTTPException) as ctx:
            _run(reset_password(
                ResetRequest(token="never-issued", new_password="new-password-1"),
                self.session,
            ))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_mailer_disabled_still_answers_ok(self):
        # No SMTP host configured (and no server behind it): the request
        # still succeeds — the token is stored, nothing is sent.
        with mock.patch(
            "app.routers.dashboard.get_settings",
            return_value=_settings(smtp_host=""),
        ):
            resp = _run(forgot_password(
                ForgotRequest(email="owner@example.com"), self.session
            ))
        self.assertEqual(resp, {"ok": True})
        self.assertEqual(self.server.messages, [])


if __name__ == "__main__":
    unittest.main()
