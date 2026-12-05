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
# CLINICAL_PHOTO_ACK). They are gone on purpose: standing rule — every
# reply the patient sees is computed live by the model, so the image
# gate asks the model to write the handover reply
# (``handover_reply.generate_handover_reply``) and the verifier checks
# it carries the required content. No canned line ever reaches a patient.


async def classify_image_kind(client, image_url: str) -> ImageKind:
    """One closed-vocabulary classification call through the model client.

    Failure degrades to OTHER — never to a match, never to a diagnosis.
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
            timeout=30.0,
        )
        raw = (result.content or "").strip().lower()
        for kind in ImageKind:
            if kind.value in raw:
                return kind
        return ImageKind.OTHER
    except Exception:  # noqa: BLE001 — the classify call must never fail the turn
        logger.warning("clinic.image_classify_failed — degrading to other", exc_info=True)
        return ImageKind.OTHER
