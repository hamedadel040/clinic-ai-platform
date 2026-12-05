"""Per-clinic LLM API key — encrypted at rest, stdlib only.

A clinic admin can paste the clinic's own LLM key through
``PUT /api/settings/llm-key``; the agent then uses it instead of the
platform-wide ``LLM_API_KEY`` env var (which stays the fallback).
Storage rules (the key is a secret, treat it like a password):

* The key is NEVER stored in plaintext, NEVER logged, NEVER returned
  by any endpoint, and NEVER put in an error message. Only the last 4
  characters (``key_hint``) ever leave the server, via the status
  endpoint, masked as ``••••1234``.
* Encryption is a documented stdlib-only construction (this assembly
  takes no new dependency): a 64-byte key is derived from
  ``AUTH_SECRET`` with PBKDF2-HMAC-SHA256 (per-tenant salt), split into
  an encryption key and a MAC key. The plaintext is XORed with a
  keystream of HMAC-SHA256 blocks (counter mode with the HMAC as the
  PRF, random 16-byte nonce per store), then authenticated with an
  HMAC-SHA256 tag (encrypt-then-MAC). Decryption verifies the tag in
  constant time before touching the ciphertext, so a tampered blob or
  a rotated ``AUTH_SECRET`` fails closed — the caller falls back to
  the env key instead of crashing.
* Rotating ``AUTH_SECRET`` invalidates every stored key (decryption
  fails closed); the clinic admin must re-paste the key afterwards.
  That is the price of deriving the encryption key from a server
  secret with no separate key-management service.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.modules.ai.agents.clinic.llm import (
    AnthropicModelClient,
    EnvModelClient,
    ModelClient,
    is_anthropic_model,
    model_client_for,
)
from app.modules.ai.agents.clinic.models import Clinic, ClinicLlmKey

logger = logging.getLogger(__name__)

#: PBKDF2 work factor for the AUTH_SECRET -> per-tenant key derivation.
_PBKDF2_ITERATIONS = 100_000
#: Envelope version prefix on every stored blob.
_ENVELOPE_VERSION = "v1"


def _derive_keys(tenant_id: uuid.UUID) -> tuple[bytes, bytes]:
    """(encryption key, MAC key) for one tenant, from AUTH_SECRET."""
    material = hashlib.pbkdf2_hmac(
        "sha256",
        get_settings().auth_secret.encode("utf-8"),
        f"clinic-llm-key-v1:{tenant_id}".encode("utf-8"),
        _PBKDF2_ITERATIONS,
        dklen=64,
    )
    return material[:32], material[32:]


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    """HMAC-SHA256 counter-mode keystream (the HMAC is the PRF)."""
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(
            enc_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256
        ).digest()
        counter += 1
    return bytes(out[:length])


def encrypt_llm_key(plaintext: str, tenant_id: uuid.UUID) -> str:
    """Encrypt one key for storage. Returns the ``v1:`` base64 envelope."""
    enc_key, mac_key = _derive_keys(tenant_id)
    raw = plaintext.encode("utf-8")
    nonce = secrets.token_bytes(16)
    stream = _keystream(enc_key, nonce, len(raw))
    ciphertext = bytes(a ^ b for a, b in zip(raw, stream))
    tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
    return _ENVELOPE_VERSION + ":" + base64.urlsafe_b64encode(nonce + tag + ciphertext).decode("ascii")


def decrypt_llm_key(blob: str, tenant_id: uuid.UUID) -> str:
    """Decrypt a stored envelope. Raises ValueError on any failure
    (wrong version, bad base64, bad tag, bad UTF-8) — never returns
    partial plaintext, and never includes key material in the error."""
    try:
        version, encoded = blob.split(":", 1)
        if version != _ENVELOPE_VERSION:
            raise ValueError("unsupported envelope version")
        data = base64.urlsafe_b64decode(encoded.encode("ascii"))
        nonce, tag, ciphertext = data[:16], data[16:48], data[48:]
        if len(nonce) != 16 or len(tag) != 32:
            raise ValueError("short envelope")
        enc_key, mac_key = _derive_keys(tenant_id)
        expected_tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected_tag):
            raise ValueError("authentication tag mismatch")
        stream = _keystream(enc_key, nonce, len(ciphertext))
        return bytes(a ^ b for a, b in zip(ciphertext, stream)).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("stored LLM key cannot be decrypted") from exc


def mask_hint(api_key: str) -> str:
    """The only form of a key that ever leaves the server: ``••••`` + last 4."""
    tail = (api_key or "")[-4:]
    return f"••••{tail}"


async def get_stored_llm_key(session: AsyncSession, tenant_id: uuid.UUID) -> str | None:
    """The clinic's stored key, decrypted — or None when there is none
    or it cannot be decrypted (tampered blob / rotated AUTH_SECRET).
    A decryption failure is logged WITHOUT key material and falls back
    to the env key; it must never fail a turn."""
    row = (
        await session.execute(
            select(ClinicLlmKey).where(ClinicLlmKey.tenant_id == tenant_id)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    try:
        return decrypt_llm_key(row.encrypted_key, tenant_id)
    except ValueError:
        logger.warning("clinic.llm_key_undecryptable tenant=%s", tenant_id)
        return None


async def set_clinic_llm_key(
    session: AsyncSession, tenant_id: uuid.UUID, clinic_id: uuid.UUID, api_key: str
) -> ClinicLlmKey:
    """Store (or replace) the clinic's key. Caller commits."""
    row = (
        await session.execute(
            select(ClinicLlmKey).where(ClinicLlmKey.tenant_id == tenant_id)
        )
    ).scalar_one_or_none()
    encrypted = encrypt_llm_key(api_key, tenant_id)
    if row is None:
        row = ClinicLlmKey(
            tenant_id=tenant_id, clinic_id=clinic_id,
            encrypted_key=encrypted, key_hint=mask_hint(api_key),
        )
        session.add(row)
    else:
        row.clinic_id = clinic_id
        row.encrypted_key = encrypted
        row.key_hint = mask_hint(api_key)
    await session.flush()
    return row


async def clear_clinic_llm_key(session: AsyncSession, tenant_id: uuid.UUID) -> bool:
    """Delete the clinic's stored key. Returns True when a row existed."""
    row = (
        await session.execute(
            select(ClinicLlmKey).where(ClinicLlmKey.tenant_id == tenant_id)
        )
    ).scalar_one_or_none()
    if row is None:
        return False
    await session.delete(row)
    await session.flush()
    return True


async def effective_llm_model(session: AsyncSession, tenant_id: uuid.UUID) -> tuple[str | None, str]:
    """(model id, source) for one clinic's turns.

    The clinic's own choice (``clinics.llm_model``, set via ``PATCH
    /api/agent/config``) wins; otherwise the platform default
    (``LLM_MODEL`` env var). ``source`` is ``"clinic"`` or
    ``"platform"`` — the agent-config endpoint and the usage recorder
    report it so a clinic can see which model it is actually on.
    """
    row = (
        await session.execute(
            select(Clinic).where(Clinic.tenant_id == tenant_id)
        )
    ).scalar_one_or_none()
    if row is not None and (row.llm_model or "").strip():
        return row.llm_model.strip(), "clinic"
    return get_settings().llm_model or None, "platform"


async def model_client_for_tenant(session: AsyncSession, tenant_id: uuid.UUID) -> ModelClient:
    """The model client for one clinic's turn.

    Resolution order: the clinic's model choice (else the platform
    default) decides the model; the provider follows the model — a
    Claude model with a direct Anthropic key goes direct
    (``ANTHROPIC_API_KEY`` env only), everything else goes through the
    gateway client. The clinic's stored key wins as the *gateway* key
    when present (and decrypts); otherwise the env-configured client
    is used (``LLM_API_KEY``), and when neither exists the loud null
    client — the turn answers 503, never a fake reply.
    """
    model, _source = await effective_llm_model(session, tenant_id)
    settings = get_settings()
    if is_anthropic_model(model) and settings.anthropic_api_key:
        client: ModelClient = AnthropicModelClient(model=model)
        if client.configured:
            return client
    stored = await get_stored_llm_key(session, tenant_id)
    if stored:
        client = model_client_for(model, gateway_api_key=stored)
        if client.configured:
            return client
    # No stored key and no direct key: the clinic's model choice still
    # applies, served by the platform gateway key. (Was
    # ``default_model_client()`` — the platform default — which silently
    # ignored a clinic's llm_model whenever it had no stored key: a
    # clinic that picked Claude Sonnet 5.5 in the dashboard still ran
    # on Qwen. Found 2026-12-05 via the timings.model field.)
    return model_client_for(model, gateway_api_key=None)
