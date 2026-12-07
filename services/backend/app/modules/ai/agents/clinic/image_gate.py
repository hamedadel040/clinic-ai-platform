"""Image classifier gate — the only vision piece the clinic keeps.

AGENT-CLINIC-PLAN.md §4: the product-matching pipeline is DROPPED
(clinics have no product catalog to match against). What stays is the
one closed-vocabulary classifier call, with clinic kinds:

* ``payment_proof`` / ``complaint`` → model-generated reply + handover,
  no model call on the image's content.
* ``clinical_photo`` (rash, tooth, wound, X-ray) → handover with reason
  ``medical`` — never diagnosed, never described back as a diagnosis.
* ``other`` → the model answers from the image itself, no retrieval egress.

Fail-closed: classifier failure degrades to ``other`` (no retrieval),
never to a match. With no model client configured the classifier
returns ``other`` without calling anything.
"""

from __future__ import annotations

import enum
import logging

logger = logging.getLogger(__name__)


class ImageKind(str, enum.Enum):
    CLINICAL_PHOTO = "clinical_photo"
    PAYMENT_PROOF = "payment_proof"
    COMPLAINT = "complaint"
    OTHER = "other"


_IMAGE_CLASSIFY_PROMPT = (
    "صنّف الصورة دي بكلمة واحدة من القائمة دي بس: "
    "clinical_photo أو payment_proof أو complaint أو other. "
    "clinical_photo يعني صورة طبية (طفح أو سن أو جرح أو أشعة أو أي جزء من الجسم). "
    "payment_proof يعني إيصال أو إثبات دفع. "
    "complaint يعني شكوى مكتوبة أو صورة لمشكلة في المكان. "
    "اكتب الكلمة الإنجليزي بس من غير أي كلام تاني."
)

#: Kinds that mean a human handles the image — enforced server-side
#: BEFORE any model call on the image's content.
SENSITIVE_IMAGE_KINDS = frozenset({ImageKind.PAYMENT_PROOF, ImageKind.COMPLAINT})

# NOTE: there used to be fixed ack strings here (SENSITIVE_IMAGE_ACK /
# CLINICAL_PHOTO_ACK). They were removed in 2026-12-06 under the
# no-fixed-templates rule — and restored in 2026-12-07 as the fixed,
# pre-verified handover acks in ``handover_reply`` (decision 8.4, the
# narrow approved exception for system safety messages): the image
# gate's reply is the fixed ack for its kind, never model-generated.


async def classify_image_kind(
    client, image_url: str, *, timeout: float = 30.0
) -> ImageKind:
    """One closed-vocabulary classification call through the model client.

    Legacy behaviour (kept for callers that treat failure as OTHER):
    failure degrades to OTHER — never to a match, never to a diagnosis.
    New code must use ``classify_image_kind_strict`` (P1-2, fail-closed).
    """
    if client is None:
        return ImageKind.OTHER
    try:
        result = await client.complete(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": _IMAGE_CLASSIFY_PROMPT},
                        {"type": "image_url", "image_url": {"url": image_url}},
                    ],
                }
            ],
            tools=None,
            timeout=timeout,
        )
        raw = (result.content or "").strip().lower()
        for kind in ImageKind:
            if kind.value in raw:
                return kind
        return ImageKind.OTHER
    except Exception:  # noqa: BLE001 — the classify call must never fail the turn
        logger.warning("clinic.image_classify_failed — degrading to other", exc_info=True)
        return ImageKind.OTHER


async def classify_image_kind_strict(
    client, image_url: str, *, timeout: float = 30.0
) -> ImageKind | None:
    """Fail-CLOSED classifier (P1-2).

    Returns the kind, or None when the classification could not be
    made (no client configured is None too — without a classifier the
    turn cannot prove the image is safe, so the caller must hand over
    rather than let the model answer from the photo). ``timeout`` is
    the turn's REMAINING budget, never a fixed 30 s outside the
    45 s turn deadline.
    """
    if client is None:
        return None
    try:
        result = await client.complete(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": _IMAGE_CLASSIFY_PROMPT},
                        {"type": "image_url", "image_url": {"url": image_url}},
                    ],
                }
            ],
            tools=None,
            timeout=max(1.0, timeout),
        )
    except Exception:  # noqa: BLE001 — failure is a handover, not a crash
        logger.warning("clinic.image_classify_failed — fail-closed", exc_info=True)
        return None
    raw = (result.content or "").strip().lower()
    for kind in ImageKind:
        if kind.value in raw:
            return kind
    return None


async def classify_image_kind_strict(
    client, image_url: str, *, timeout: float = 30.0
) -> ImageKind | None:
    """Fail-CLOSED classifier (P1-2).

    Returns the kind, or None when the classification could not be
    made (no client configured is None too — without a classifier the
    turn cannot prove the image is safe, so the caller must hand over
    rather than let the model answer from the photo). ``timeout`` is
    the turn's REMAINING budget, never a fixed 30 s outside the
    45 s turn deadline.
    """
    if client is None:
        return None
    try:
        result = await client.complete(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": _IMAGE_CLASSIFY_PROMPT},
                        {"type": "image_url", "image_url": {"url": image_url}},
                    ],
                }
            ],
            tools=None,
            timeout=max(1.0, timeout),
        )
    except Exception:  # noqa: BLE001 — failure is a handover, not a crash
        logger.warning("clinic.image_classify_failed — fail-closed", exc_info=True)
        return None
    raw = (result.content or "").strip().lower()
    for kind in ImageKind:
        if kind.value in raw:
            return kind
    return None
