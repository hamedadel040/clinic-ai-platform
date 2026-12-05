"""Password-reset mailer — plain SMTP, stdlib only (no new dependency).

``POST /api/auth/forgot-password`` stores a one-time reset token (only its
SHA-256 hash, 1-hour expiry) and hands it to this module, which emails the
user a link to the dashboard's ``/reset-password?token=<token>`` page
(the page reads the token straight from the query string — see
``apps/dashboard/src/components/auth/ResetPasswordPage.jsx``).

Configuration is env vars only (see ``Settings`` in ``app/core/config.py``
and ``.env.example``): ``SMTP_HOST`` / ``SMTP_PORT`` / ``SMTP_USERNAME`` /
``SMTP_PASSWORD`` / ``SMTP_USE_TLS`` / ``SMTP_FROM`` plus ``DASHBOARD_URL``
(the public base URL of the dashboard, no trailing slash).

Behaviour guarantees, by design:

* The sender never raises into the request handler and never changes the
  API response: ``forgot-password`` always answers ``{ok: true}`` whether
  the account exists or not, and whether the mail was sent or not. A
  failed send is logged (without the token or the address) so the
  operator can see it; the client learns nothing.
* When ``SMTP_HOST`` or ``DASHBOARD_URL`` is unset the mailer is
  disabled and ``send_password_reset_email`` returns ``False`` — the
  token is still stored, and in ``DEV_MODE`` it is still returned in the
  response for local use. Nothing is ever sent to a real address in
  tests: the tests run this module against a fake SMTP server on
  localhost (see ``tests/test_password_reset_mailer.py``).
"""

from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage
from urllib.parse import quote

logger = logging.getLogger(__name__)

RESET_PATH = "/reset-password"
RESET_TOKEN_TTL_HOURS = 1


def build_password_reset_link(dashboard_url: str, token: str) -> str:
    """``{dashboard_url}/reset-password?token=<token>``.

    The dashboard's reset page reads ``token`` from the query string, so
    the token goes in the URL exactly as issued (URL-encoded).
    """
    base = (dashboard_url or "").rstrip("/")
    return f"{base}{RESET_PATH}?token={quote(token, safe='')}"


def build_password_reset_email(from_addr: str, to_addr: str, reset_link: str) -> EmailMessage:
    """The reset email, in plain language (Arabic first, then English).

    The dashboard UI is Modern Standard Arabic with an English
    translation, so the mail follows the same order. It states the link
    works once and expires in one hour, and tells the recipient to
    ignore it if they did not ask for a reset.
    """
    msg = EmailMessage()
    msg["Subject"] = "إعادة تعيين كلمة المرور — Reset your password"
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.set_content(
        "طلبت إعادة تعيين كلمة المرور لحسابك في لوحة تحكم العيادة.\n"
        "\n"
        "استخدم الرابط التالي لتعيين كلمة مرور جديدة. الرابط يعمل مرة\n"
        "واحدة فقط وينتهي بعد ساعة واحدة:\n"
        "\n"
        f"{reset_link}\n"
        "\n"
        "إذا لم تطلب إعادة تعيين كلمة المرور، تجاهل هذه الرسالة.\n"
        "\n"
        "---\n"
        "\n"
        "You asked to reset the password for your clinic dashboard account.\n"
        "\n"
        "Use the link below to set a new password. The link works once\n"
        "and expires in one hour:\n"
        "\n"
        f"{reset_link}\n"
        "\n"
        "If you did not ask for a password reset, ignore this email.\n"
    )
    return msg


def mailer_configured(settings) -> bool:
    """True only when the mailer has everything it needs to send."""
    return bool(getattr(settings, "smtp_host", "") and getattr(settings, "dashboard_url", ""))


def send_password_reset_email(settings, to_email: str, token: str) -> bool:
    """Send the reset email. Returns True on success, False otherwise.

    Never raises: a misconfigured or failing mail server must not break
    the forgot-password request (which always answers ``{ok: true}``).
    The token is never logged.
    """
    if not mailer_configured(settings):
        logger.warning(
            "password-reset email not sent: mailer not configured "
            "(set SMTP_HOST and DASHBOARD_URL)"
        )
        return False
    from_addr = getattr(settings, "smtp_from", "") or getattr(settings, "smtp_username", "")
    link = build_password_reset_link(settings.dashboard_url, token)
    msg = build_password_reset_email(from_addr, to_email, link)
    try:
        with smtplib.SMTP(
            settings.smtp_host, settings.smtp_port, timeout=10
        ) as smtp:
            smtp.ehlo()
            if getattr(settings, "smtp_use_tls", True):
                smtp.starttls()
                smtp.ehlo()
            if getattr(settings, "smtp_username", ""):
                smtp.login(settings.smtp_username, settings.smtp_password)
            smtp.send_message(msg)
    except Exception:
        # No token, no address in the log — the operator only needs to
        # know the send failed and which host was tried.
        logger.exception(
            "password-reset email failed to send via %s:%s",
            settings.smtp_host,
            settings.smtp_port,
        )
        return False
    return True
