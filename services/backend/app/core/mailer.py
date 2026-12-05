"""Outbound mail — plain SMTP, stdlib only (no new dependency).

Two senders share this module:

* ``send_password_reset_email`` — ``POST /api/auth/forgot-password``
  hands it a reset token; the email links to the dashboard's
  ``/reset-password?token=<token>`` page. (Wiring lives on branch
  ``sale-ready-mailer``; this branch only carries the shared module so
  the invitation flow below can send through the same mailer.)
* ``send_staff_invitation_email`` — ``POST /api/invitations`` hands it
  an invitation token; the email links to the dashboard's
  ``/register?invite=<token>`` page, where the invitee sets a password
  and joins the clinic's team.

Configuration is env vars only (see ``Settings`` in ``app/core/config.py``
and ``.env.example``): ``SMTP_HOST`` / ``SMTP_PORT`` / ``SMTP_USERNAME`` /
``SMTP_PASSWORD`` / ``SMTP_USE_TLS`` / ``SMTP_FROM`` plus ``DASHBOARD_URL``
(the public base URL of the dashboard, no trailing slash).

Behaviour guarantees, by design:

* A sender never raises into the request handler: ``*_email`` returns
  ``True`` on success, ``False`` otherwise. A failed send is logged
  (without the token or the address) so the operator can see it.
* When ``SMTP_HOST`` or ``DASHBOARD_URL`` is unset the mailer is
  disabled and the senders return ``False`` — the invitation (or reset
  token) is still stored, and the caller reports clearly that no email
  went out. Nothing is ever sent to a real address in tests: the tests
  run this module against a fake SMTP server on localhost (see
  ``tests/test_staff_invitations.py``).
"""

from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage
from urllib.parse import quote

logger = logging.getLogger(__name__)

RESET_PATH = "/reset-password"
RESET_TOKEN_TTL_HOURS = 1
INVITE_PATH = "/register"
INVITE_TOKEN_TTL_DAYS = 7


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


def build_invitation_link(dashboard_url: str, token: str) -> str:
    """``{dashboard_url}/register?invite=<token>``.

    The dashboard's register page reads ``invite`` from the query
    string and accepts the invitation (sets a password, joins the
    clinic's team) instead of creating a new clinic.
    """
    base = (dashboard_url or "").rstrip("/")
    return f"{base}{INVITE_PATH}?invite={quote(token, safe='')}"


def build_invitation_email(
    from_addr: str, to_addr: str, invite_link: str,
    clinic_name: str, staff_role: str,
) -> EmailMessage:
    """The staff-invitation email (Arabic first, then English).

    It names the clinic and the role (manager / reception), states the
    link expires in seven days, and tells the recipient to ignore it if
    they were not expecting an invitation.
    """
    role_label = "مدير عيادة" if staff_role == "manager" else "استقبال"
    role_label_en = "clinic manager" if staff_role == "manager" else "reception"
    msg = EmailMessage()
    msg["Subject"] = f"دعوة للانضمام إلى فريق {clinic_name} — Invitation to join {clinic_name}"
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.set_content(
        f"تمت دعوتك للانضمام إلى فريق {clinic_name} بدور {role_label}.\n"
        "\n"
        "استخدم الرابط التالي لإنشاء حسابك والانضمام إلى الفريق. الرابط\n"
        "ينتهي بعد سبعة أيام:\n"
        "\n"
        f"{invite_link}\n"
        "\n"
        "إذا لم تكن تتوقع هذه الدعوة، تجاهل هذه الرسالة.\n"
        "\n"
        "---\n"
        "\n"
        f"You were invited to join the {clinic_name} team as {role_label_en}.\n"
        "\n"
        "Use the link below to create your account and join the team. The\n"
        "link expires in seven days:\n"
        "\n"
        f"{invite_link}\n"
        "\n"
        "If you were not expecting this invitation, ignore this email.\n"
    )
    return msg


def mailer_configured(settings) -> bool:
    """True only when the mailer has everything it needs to send."""
    return bool(getattr(settings, "smtp_host", "") and getattr(settings, "dashboard_url", ""))


def _send(settings, msg: EmailMessage) -> bool:
    """Deliver one prepared message. Returns True on success, False otherwise.

    Never raises: a misconfigured or failing mail server must not break
    the request that triggered the send.
    """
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
            "email failed to send via %s:%s",
            settings.smtp_host,
            settings.smtp_port,
        )
        return False
    return True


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
    return _send(settings, msg)


def send_staff_invitation_email(
    settings, to_email: str, token: str, clinic_name: str, staff_role: str,
) -> bool:
    """Send the staff-invitation email. Returns True on success, False otherwise.

    Never raises. When the mailer is not configured the caller (the
    invitations endpoint) reports ``email_sent: false`` and hands the
    inviter the link to share by hand instead.
    """
    if not mailer_configured(settings):
        logger.warning(
            "invitation email not sent: mailer not configured "
            "(set SMTP_HOST and DASHBOARD_URL)"
        )
        return False
    from_addr = getattr(settings, "smtp_from", "") or getattr(settings, "smtp_username", "")
    link = build_invitation_link(settings.dashboard_url, token)
    msg = build_invitation_email(from_addr, to_email, link, clinic_name, staff_role)
    return _send(settings, msg)
