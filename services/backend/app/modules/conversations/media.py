"""§33-34 inbound media ingest — fetch, screen, persist, link.

Channel media URLs EXPIRE within hours (WhatsApp especially), so the only
reliable moment to capture the bytes is message ingest. This module turns an
inbound message's `media_url` into a durable `Attachment` row that points at
our own storage, not at the provider's soon-dead URL.

Where it runs
-------------
Synchronously, from `ConversationService.add_message` — the single choke point
every inbound message already passes through (it enforces the §30-31 channel
policy and the §173 guardrail there). Two reasons:

* A worker hook would be a second, easily-forgotten ingress path. `add_message`
  is the one door; putting it here means a future producer cannot bypass it.
* The provider URL is only known at ingest. Deferring to a worker means hoping
  the worker runs before the URL expires — which is exactly the failure this
  module exists to prevent.

The trade-off is real and recorded: the fetch happens inside the caller's
transaction. It is bounded (30s timeout, `MAX_MEDIA_BYTES` streamed cap) and a
failure never rolls back the message. When a media worker lands, the call
should move there; the pipeline below is already a standalone, idempotent
method so that move is a one-line change.

What this deliberately does NOT do (§35: transcoding, STT)
----------------------------------------------------------
* No transcoding or thumbnailing — ``processing_status`` stays "pending"
  after a durable store, and NOTHING advances it today (the transcoder of
  §33-34 does not exist). ADR-062 records the consequence: the vision gate
  cannot demand ``processing_status="processed"`` without killing the
  feature, so it enforces the scan half only. That gap is documented, not
  faked.
* No speech-to-text — ``transcription_status`` stays NULL until a durable
  audio object queues it below.

What it DOES do now (ADR-062, amended): the scan
------------------------------------------------
Customer images and voice notes are scanned for malware by a ClamAV clamd daemon (see
``app.core.media_scanner``) BEFORE the row can ever be admitted to model
egress, straight on the in-memory bytes at ingest — the same "capture it
while the URL is alive" moment that stores them:

* scanner clean      → ``scan_status="scanned"``  (the ONLY egress-admissible value)
* scanner infected   → ``scan_status="quarantined"`` (logged with the signature)
* scanner unconfigured → the row stays ``scan_status="pending"`` — fail-CLOSED:
  the runtime gate refuses every non-``scanned`` image/audio, so media egress
  is disabled, loudly, until an operator configures a scanner (the settings
  validator logs this once at startup; ingest logs each skip here).
* scanner error      → the row also stays ``pending`` — a scanner outage is
  "not yet scanned" (retryable), never a false "scanned".

Video/documents keep the durable ``stored`` mark: they have no external
interpretation path in this wave. Images and audio require a clean verdict.

The gap this leaves elsewhere: we trust the provider's declared Content-Type.
There is no magic-byte / MIME sniffing, so a file labelled `image/png` is
stored and later served as `image/png` even if its bytes are something else.
Content-type and size screening below is defence against obviously-hostile
*inputs*, not a substitute for the scanner (which now sees the real bytes).

Failure policy
--------------
Capturing media is a BONUS on top of the message, so no media failure may ever
cost the message. Every failure mode — policy refusal, provider fetch error, or
an unexpected error out of the storage client (boto3/botocore, a missing
optional dependency, a socket error) — is contained here: the Attachment is
recorded `scan_status="failed"` and the error is logged. The exception never
escapes to roll back `add_message`.
"""

from __future__ import annotations

import logging
import uuid
from typing import Protocol

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import media_scanner
from app.core.config import get_settings
from app.core.errors import NotFoundError, ValidationError
from app.core.media_scanner import MediaScannerError
from app.core.storage import (
    MAX_MEDIA_BYTES,
    FetchedMedia,
    StoredMedia,
    get_storage,
)
from app.modules.conversations.models import Attachment, Message

logger = logging.getLogger(__name__)


class MediaStorage(Protocol):
    """The slice of the storage port this pipeline needs (injectable in tests)."""

    async def fetch(self, url: str, *, max_bytes: int | None = MAX_MEDIA_BYTES) -> FetchedMedia: ...

    async def store(
        self,
        media: FetchedMedia,
        *,
        prefix: str = "media",
        original_url: str | None = None,
        tenant_id: str | None = None,
    ) -> StoredMedia: ...


class MediaPolicyError(ValidationError):
    """Inbound media refused by policy (type or size)."""

    code = "media_policy_rejected"
    default_message = "inbound media rejected by policy"


# The FULL media type is allow-listed, never just its top-level `image/`
# family. A prefix rule admitted `image/svg` (an SVG without the `+xml`
# suffix), which renders and executes in a browser exactly like
# `image/svg+xml` — matching on the complete type closes that by construction,
# so an unknown subtype is refused instead of inheriting its family's trust.
ALLOWED_MEDIA_TYPES = frozenset(
    {
        # images
        "image/jpeg",
        "image/jpg",
        "image/png",
        "image/gif",
        "image/webp",
        "image/bmp",
        "image/tiff",
        "image/heic",
        "image/heif",
        # audio
        "audio/aac",
        "audio/amr",
        "audio/mpeg",
        "audio/mp4",
        "audio/ogg",
        "audio/wav",
        "audio/x-wav",
        "audio/webm",
        "audio/3gpp",
        # video
        "video/mp4",
        "video/3gpp",
        "video/quicktime",
        "video/webm",
        "video/mpeg",
        "video/x-msvideo",
        # documents
        "application/pdf",
        "text/plain",
        "application/msword",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
)
# Active content, called out explicitly even though the allow-list above
# already refuses it. Kept so the rejection reason is auditable at a glance:
# HTML/SVG/JS execute in a browser when an attachment is rendered inline, and
# executables run on a desktop. `application/octet-stream` is denied because a
# generic binary cannot be validated without the deferred scanner — refusing it
# is the fail-closed choice.
BLOCKED_MEDIA_TYPES = frozenset(
    {
        "image/svg+xml",
        "image/svg",
        "text/html",
        "application/xhtml+xml",
        "application/javascript",
        "text/javascript",
        "application/x-msdownload",
        "application/x-sh",
        "application/x-executable",
        "application/octet-stream",
    }
)


def normalize_mime(content_type: str | None) -> str:
    """Lower-case the media type and drop any parameters (`; charset=...`)."""
    return (content_type or "").split(";")[0].strip().lower()


def check_media_policy(*, content_type: str | None, size: int | None) -> str:
    """Refuse obviously unsafe inbound media; return the normalized MIME type.

    Pure and total: raises `MediaPolicyError` with a machine-readable `reason`
    so the rejection is explainable rather than a silent drop.
    """
    mime = normalize_mime(content_type)
    if not mime:
        raise MediaPolicyError(
            "inbound media has no content type",
            details={"reason": "missing_content_type"},
        )
    if mime in BLOCKED_MEDIA_TYPES:
        raise MediaPolicyError(
            f"content type {mime!r} is not accepted",
            details={"reason": "blocked_content_type", "content_type": mime},
        )
    if mime not in ALLOWED_MEDIA_TYPES:
        raise MediaPolicyError(
            f"content type {mime!r} is not accepted",
            details={"reason": "unsupported_content_type", "content_type": mime},
        )
    if size is not None and size > MAX_MEDIA_BYTES:
        raise MediaPolicyError(
            "inbound media exceeds the size limit",
            details={"reason": "too_large", "size": size, "max_bytes": MAX_MEDIA_BYTES},
        )
    return mime


class MediaService:
    """Attachment rows for inbound channel media."""

    @staticmethod
    async def ingest_inbound_media(
        session: AsyncSession,
        tenant_id: uuid.UUID,
        *,
        message: Message,
        media_url: str,
        declared_media_type: str | None = None,
        storage: MediaStorage | None = None,
    ) -> Attachment | None:
        """Persist `media_url` and link the resulting Attachment to `message`.

        Idempotent for at-least-once redelivery: an Attachment that already
        reached a terminal pipeline state (``scanned``, ``quarantined``, the
        legacy ``stored``) is returned untouched and the provider is not
        fetched again. Two states RETRY, because their causes are transient:

        * ``failed`` — a fetch/store error is recoverable on a healthy pass;
        * ``pending`` WITH a scanner configured — the scan never produced a
          verdict (scanner down at the original ingest), so a re-entry retries
          fetch + scan together. With NO scanner configured a pending row is
          NOT retried: nothing would change, and the provider URL is not
          worth burning.

        Failure policy — media is a bonus, the message is not. A policy
        refusal, a provider fetch error, or ANY unexpected error out of the
        storage client (boto3/botocore `ClientError`, a missing optional
        dependency, a socket error) is contained here: the Attachment is
        recorded `scan_status="failed"` and the error is logged with a
        traceback. Nothing in this method lets a media failure propagate to
        `add_message` and roll back the customer's message. A scanner failure
        is contained the same way but leaves the row `pending` — see
        `_scan_media`.
        """
        if not media_url:
            return None
        storage = storage or get_storage()

        attachment = (
            await session.execute(
                select(Attachment)
                .where(
                    Attachment.tenant_id == tenant_id,
                    Attachment.message_id == message.id,
                )
                .order_by(Attachment.created_at.asc())
                .limit(1)
            )
        ).scalar_one_or_none()

        if attachment is not None:
            retryable = attachment.scan_status == "failed" or (
                attachment.scan_status == "pending" and get_settings().media_scanner_configured
            )
            if not retryable:
                return attachment

        if attachment is None:
            attachment = Attachment(
                tenant_id=tenant_id,
                message_id=message.id,
                conversation_id=message.conversation_id,
                workspace_id=message.workspace_id,
                # NOTE (sale-ready §4): there is no location_id column on
                # Attachment (or Message) — the old
                # ``location_id=message.location_id`` kwarg raised
                # AttributeError on every new attachment, so inbound media
                # was never stored. Dropped, not defaulted: inventing a
                # column is a migration, not a fix.
            )
            session.add(attachment)
            # Flush NOW so the row owns its UUID before the scan below logs
            # (and so a quarantined attachment is triage-able by id from its
            # first log line). Same transaction — no durability change.
            await session.flush()

        # The provider URL is recorded regardless of outcome: it is the only
        # evidence of what the customer actually sent.
        attachment.provider_url = media_url

        try:
            fetched = await storage.fetch(media_url, max_bytes=MAX_MEDIA_BYTES)
            mime = check_media_policy(content_type=fetched.content_type, size=len(fetched.data))
            stored = await storage.store(
                fetched,
                prefix="media",
                original_url=media_url,
                # Tenant-scoped key (<tenant>/media/...) so GET /files/<key>
                # can prove the caller owns the object from the key alone.
                tenant_id=str(tenant_id),
            )
        except ValidationError as exc:
            # Refused by the size cap in the port, or by policy here.
            logger.warning(
                "media.rejected tenant=%s message=%s url=%s reason=%s",
                tenant_id,
                message.id,
                media_url,
                exc.message,
            )
            return await MediaService._mark_failed(session, attachment, declared_media_type)
        except Exception as exc:
            # EVERY other storage failure — httpx transport/status errors,
            # boto3/botocore ClientError, a missing boto3, an OSError from the
            # thread pool. Deliberately broad: the message is already durable
            # and must never be rolled back because a BONUS attachment could
            # not be stored. `logger.exception` keeps it loud (full traceback),
            # so this is contained, never silent. `CancelledError` is a
            # BaseException and still propagates.
            logger.exception(
                "media.ingest_failed tenant=%s message=%s url=%s error=%s: %s",
                tenant_id,
                message.id,
                media_url,
                type(exc).__name__,
                exc,
            )
            return await MediaService._mark_failed(session, attachment, declared_media_type)

        attachment.storage_key = stored.storage_key
        attachment.mime_type = mime
        # The fetched length, not `stored.bytes_written`: the port reports 0
        # for a pass-through, and the row should still record the real size.
        attachment.size = len(fetched.data)
        attachment.checksum = stored.checksum
        if stored.durable:
            # §33-34: the bytes are durable. Processing stays "pending" — no
            # transcoder exists (see the module docstring's ADR-062 gap).
            attachment.processing_status = "pending"
            if mime.startswith(("image/", "audio/")):
                # ADR-062: scan BOTH images and voice notes HERE, on the
                # in-memory bytes, before either can egress to a vision or Omni
                # provider. Voice is customer PII too; the direct audio path
                # must not become a shortcut around the malware gate.
                await MediaService._scan_media(attachment, fetched.data)
            else:
                # Other media has no external interpretation path in this wave.
                attachment.scan_status = "stored"
            if mime.startswith("audio/"):
                # §35: a durable audio object IS a transcription/direct-Omni
                # job. VoiceService has no other trigger.
                attachment.transcription_status = "pending"
        else:
            # S3 is not configured, so the object was NOT persisted durably and
            # only the expiring provider URL remains. That contradicts §33-34
            # ("provider URLs are never the source of truth"), so it is recorded
            # as a failure rather than a success with a lying status.
            logger.error(
                "media.not_durable tenant=%s message=%s url=%s — storage not configured",
                tenant_id,
                message.id,
                media_url,
            )
            attachment.scan_status = "failed"
            attachment.processing_status = "failed"
        await session.flush()
        return attachment

    @staticmethod
    async def _scan_media(attachment: Attachment, data: bytes) -> None:
        """ADR-062: the malware scan that gates image and audio egress.

        The verdict vocabulary is the one ADR-062 (as amended) pins:

        * clean        → ``scanned``      — the ONLY value the runtime gate admits;
        * infected     → ``quarantined``  — logged with the ClamAV signature;
        * no scanner   → stays ``pending`` — fail-closed (boot is never refused
          for this; the settings validator logs the disabled-egress state);
        * scanner error → stays ``pending`` — "not yet scanned" is the honest
          state for an outage, and the gate refuses pending rows, so an
          unreachable clamd can never widen egress.

        The row is (re)set to ``pending`` first so a retried ``failed`` row
        can never inherit its old failure state past this point, and so a
        scanner error below lands on a clean retryable state.
        """
        settings = get_settings()
        attachment.scan_status = "pending"
        if not settings.media_scanner_configured:
            logger.info(
                "media.scan_skipped attachment=%s — no media scanner configured: "
                "the image stays pending and the vision gate refuses it (ADR-062 "
                "fail-closed)",
                attachment.id,
            )
            return
        try:
            result = await media_scanner.scan(
                data,
                host=settings.media_scanner_host.strip(),
                port=settings.media_scanner_port,
            )
        except MediaScannerError as exc:
            logger.warning(
                "media.scan_unavailable attachment=%s — scan_status stays pending "
                "(retryable; the vision gate refuses pending rows): %s",
                attachment.id,
                exc,
            )
            return
        if result.status == "infected":
            attachment.scan_status = "quarantined"
            logger.error(
                "media.quarantined attachment=%s signature=%s — the object stays "
                "in storage and vision egress refuses it",
                attachment.id,
                result.signature,
            )
            return
        attachment.scan_status = "scanned"

    @staticmethod
    async def _mark_failed(
        session: AsyncSession,
        attachment: Attachment,
        declared_media_type: str | None,
    ) -> Attachment:
        attachment.scan_status = "failed"
        attachment.processing_status = "failed"
        # Best-effort record of what the provider CLAIMED, for triage only —
        # never trusted as the stored type.
        attachment.mime_type = normalize_mime(declared_media_type) or None
        await session.flush()
        return attachment

    @staticmethod
    async def rescan_pending_images(
        session: AsyncSession, tenant_id: uuid.UUID, *, limit: int = 100
    ) -> int:
        """ADR-062 sweep: re-scan stored images whose verdict never came back.

        A row lands ``pending`` when the scanner was unreachable at ingest —
        or not deployed at all. The egress gate refuses pending images/audio,
        so this sweep re-reads the DURABLE object by its storage key (the
        provider URL may be long expired) and reuses the exact ingest scan
        path, so verdict vocabulary cannot drift between call sites.

        Returns the number of rows the scan ran on. Rows stay ``pending``
        when the scanner is unconfigured (sweep is a no-op then) or errors —
        fail-closed, never widened.
        """
        settings = get_settings()
        if not settings.media_scanner_configured:
            return 0
        rows = (
            (
                await session.execute(
                    select(Attachment)
                    .where(
                        Attachment.tenant_id == tenant_id,
                        or_(
                            Attachment.mime_type.like("image/%"),
                            Attachment.mime_type.like("audio/%"),
                        ),
                        Attachment.scan_status == "pending",
                        Attachment.storage_key.is_not(None),
                    )
                    .order_by(Attachment.created_at.asc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return 0
        storage = get_storage()
        scanned = 0
        for attachment in rows:
            try:
                fetched = await storage.read_object(attachment.storage_key)
            except Exception:  # noqa: BLE001 — one unreadable object skips, not the sweep
                logger.exception(
                    "media.rescan_fetch_failed tenant=%s attachment=%s",
                    tenant_id,
                    attachment.id,
                )
                continue
            await MediaService._scan_media(attachment, fetched.data)
            scanned += 1
        await session.flush()
        return scanned

    @staticmethod
    async def get(
        session: AsyncSession, tenant_id: uuid.UUID, attachment_id: uuid.UUID
    ) -> Attachment:
        """Tenant-scoped read; a foreign tenant's attachment is not found."""
        attachment = (
            await session.execute(
                select(Attachment).where(
                    Attachment.tenant_id == tenant_id,
                    Attachment.id == attachment_id,
                )
            )
        ).scalar_one_or_none()
        if attachment is None:
            raise NotFoundError("attachment not found")
        return attachment

    @staticmethod
    async def list_for_message(
        session: AsyncSession, tenant_id: uuid.UUID, message_id: uuid.UUID
    ) -> list[Attachment]:
        """Tenant-scoped attachments for one message, oldest first."""
        rows = (
            await session.execute(
                select(Attachment)
                .where(
                    Attachment.tenant_id == tenant_id,
                    Attachment.message_id == message_id,
                )
                .order_by(Attachment.created_at.asc())
            )
        ).scalars()
        return list(rows)


__all__ = [
    "ALLOWED_MEDIA_TYPES",
    "BLOCKED_MEDIA_TYPES",
    "MediaPolicyError",
    "MediaService",
    "MediaStorage",
    "check_media_policy",
    "normalize_mime",
]
