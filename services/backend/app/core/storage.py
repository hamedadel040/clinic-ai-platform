"""File storage — Object Storage (Supabase Storage) with a local dev fallback.

Patient files (photos, documents, voice notes) live in a PRIVATE object-store
bucket. Nothing here ever serves a file to an unauthenticated caller:

* uploads go to the configured bucket under a tenant-scoped key
  (``<tenant-id>/<prefix>/...`` — the tenant is part of the key, so the
  owner of any key is computable from the key alone);
* downloads are via short-lived signed URLs minted by ``signed_url`` —
  Supabase signs them server-side (``POST /storage/v1/object/sign/...``),
  the local fallback signs them with an HMAC query token (``?exp=&sig=``)
  that ``GET /files/<key>`` verifies before serving a byte;
* ``GET /files/<key>`` (``app/main.py``) additionally accepts a staff
  Bearer token and refuses any key whose tenant does not match the caller.

Backend selection is env-driven (``app.core.config.Settings``):

* ``STORAGE_SUPABASE_URL`` + ``STORAGE_SUPABASE_SERVICE_ROLE_KEY`` +
  ``STORAGE_SUPABASE_BUCKET`` all set → :class:`SupabaseStorage`;
* otherwise → :class:`LocalStorage`, the dev-only filesystem fallback.
  It is NEVER active when the storage env vars are set, and it logs a
  warning on first use outside dev mode so a production deploy without
  storage configured is loud instead of silently local.

No keys in code: the service-role key comes only from the environment.
The same port the copied inbox code uses is kept — ``fetch`` / ``store`` /
``read_object`` / ``signed_url`` / ``delete_objects`` / ``configured`` —
plus the ``FetchedMedia`` / ``StoredMedia`` value shapes, so existing
callers do not change.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import mimetypes
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx

from app.core.config import get_settings
from app.core.errors import StorageUnavailableError

logger = logging.getLogger(__name__)

#: Inbound media cap the copied inbox pipeline enforces (25 MiB).
MAX_MEDIA_BYTES = 25 * 1024 * 1024

#: Default lifetime of a signed URL (seconds). Overridable per call and
#: via STORAGE_SIGNED_URL_TTL_SECONDS.
DEFAULT_SIGNED_URL_TTL_SECONDS = 3600

#: Prefixes whose second segment is the owning tenant (callers already
#: embed the tenant there, e.g. ``social-outbox/<tenant>/...``).
_TENANT_SECOND_SEGMENT_PREFIXES = frozenset({"social-outbox", "outbound-media"})

#: Bare prefixes that take a tenant first segment when ``store`` is given
#: one (``media``, ``avatars``). A prefix containing a slash already
#: carries its tenant and is left alone.
_CONTENT_TYPE_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "audio/ogg": ".ogg",
    "audio/mpeg": ".mp3",
    "video/mp4": ".mp4",
    "application/pdf": ".pdf",
}


@dataclass
class FetchedMedia:
    """Bytes fetched from a provider URL (or read back from storage)."""

    data: bytes
    content_type: str
    checksum: str = ""


@dataclass
class StoredMedia:
    """A durably stored media object."""

    storage_key: str
    checksum: str = ""
    durable: bool = True
    bytes_written: int = 0


def _dashed_uuid(value: str | None) -> str | None:
    """Return ``value`` when it is a UUID in dashed (``str(uuid)``) form.

    The dashed check matters: ``store`` keys contain a bare-hex uuid4
    segment (``media/<32-hex>/...``) that ``uuid.UUID`` would also parse,
    so a legacy key must never be mistaken for a tenant-scoped one.
    """
    if not value:
        return None
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return None
    return str(parsed) if str(parsed) == value else None


def tenant_from_key(key: str) -> str | None:
    """Owning tenant of a storage key, or None for a legacy/unscoped key.

    Known layouts (see ``store``):

    * ``<tenant>/<prefix>/...`` — media ingest, avatars;
    * ``social-outbox/<tenant>/...`` and ``outbound-media/<tenant>/...`` —
      temporary publish files whose prefix already embeds the tenant.

    Anything else (legacy ``media/<hex>/...`` keys from before tenant
    scoping, or a malformed key) has no computable owner and is refused
    by ``GET /files/<key>`` — fail closed, never served to a guesser.
    """
    parts = key.split("/")
    if len(parts) >= 3:
        owner = _dashed_uuid(parts[0])
        if owner is not None:
            return owner
    if len(parts) >= 3 and parts[0] in _TENANT_SECOND_SEGMENT_PREFIXES:
        return _dashed_uuid(parts[1])
    return None


def _local_sig_payload(key: str, exp: int) -> bytes:
    return f"v1\n{key}\n{exp}".encode()


def sign_local_url(key: str, *, expires_in: int = DEFAULT_SIGNED_URL_TTL_SECONDS) -> str:
    """Mint a ``/files/<key>?exp=&sig=`` URL for the local fallback.

    The signature is HMAC-SHA256 over the key + expiry with the service's
    own ``AUTH_SECRET`` — the same secret that signs staff access tokens —
    so a minted URL is unforgeable without it and stops working at ``exp``.
    """
    exp = int(time.time()) + int(expires_in)
    sig = hmac.new(
        get_settings().auth_secret.encode(), _local_sig_payload(key, exp), hashlib.sha256
    ).hexdigest()
    return f"/files/{key}?exp={exp}&sig={sig}"


def verify_local_url(key: str, *, exp: str | None, sig: str | None) -> bool:
    """True when ``exp``/``sig`` is a live signature for ``key``."""
    if not exp or not sig:
        return False
    try:
        exp_int = int(exp)
    except ValueError:
        return False
    if exp_int < int(time.time()):
        return False
    expected = hmac.new(
        get_settings().auth_secret.encode(),
        _local_sig_payload(key, exp_int),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, sig)


def _object_key(prefix: str, media: FetchedMedia, tenant_id: str | None) -> str:
    """Content-addressed key, tenant-scoped when a tenant is given.

    ``<tenant>/<prefix>/<uuid-hex>/<sha12><ext>`` when ``tenant_id`` is
    set and the prefix is bare (``media``, ``avatars``); a prefix that
    already contains a slash (``social-outbox/<tenant>``) is left alone
    so its existing ownership checks keep working.
    """
    ext = _CONTENT_TYPE_EXT.get(media.content_type) or mimetypes.guess_extension(media.content_type) or ""
    digest = hashlib.sha256(media.data).hexdigest()
    base = f"{prefix}/{uuid.uuid4().hex}/{digest[:12]}{ext}"
    if tenant_id and "/" not in prefix:
        return f"{tenant_id}/{base}"
    return base


async def _fetch_url(url: str, *, max_bytes: int | None = MAX_MEDIA_BYTES) -> FetchedMedia:
    """Download a provider URL, enforcing the byte cap."""
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes(65536):
                    total += len(chunk)
                    if max_bytes is not None and total > max_bytes:
                        raise StorageUnavailableError("media exceeds max bytes")
                    chunks.append(chunk)
                data = b"".join(chunks)
        content_type = response.headers.get("content-type", "application/octet-stream").split(";")[0].strip()
        return FetchedMedia(
            data=data,
            content_type=content_type,
            checksum=hashlib.sha256(data).hexdigest(),
        )
    except StorageUnavailableError:
        raise
    except Exception as exc:
        raise StorageUnavailableError(f"could not fetch media: {exc}") from exc


class LocalStorage:
    """Filesystem-backed storage port. DEV ONLY — see the module docstring.

    Active only when the Supabase Storage env vars are NOT set. Files live
    under ``var/media`` (or ``STORAGE_LOCAL_ROOT``) and are served by
    ``GET /files/<key>`` after the auth + tenant checks there; the URLs
    this class mints carry a signed ``?exp=&sig=`` query token.
    """

    def __init__(self, root: Path | None = None):
        settings = get_settings()
        self.root = Path(root or settings.storage_local_root or Path(__file__).resolve().parent.parent.parent / "var" / "media")
        self.root.mkdir(parents=True, exist_ok=True)

    @property
    def configured(self) -> bool:
        return True

    def _path_for(self, key: str) -> Path:
        # Keys are always relative; never let one escape the root.
        target = (self.root / key).resolve()
        if not str(target).startswith(str(self.root.resolve())):
            raise StorageUnavailableError("invalid storage key")
        return target

    async def fetch(self, url: str, *, max_bytes: int | None = MAX_MEDIA_BYTES) -> FetchedMedia:
        """Download a provider URL, enforcing the byte cap."""
        return await _fetch_url(url, max_bytes=max_bytes)

    async def store(
        self,
        media: FetchedMedia,
        *,
        prefix: str = "media",
        original_url: str | None = None,
        tenant_id: str | None = None,
    ) -> StoredMedia:
        """Persist fetched bytes under a content-addressed, tenant-scoped key."""
        key = _object_key(prefix, media, tenant_id)
        target = self._path_for(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(media.data)
        return StoredMedia(
            storage_key=key,
            checksum=hashlib.sha256(media.data).hexdigest(),
            durable=True,
            bytes_written=len(media.data),
        )

    async def read_object(self, storage_key: str) -> FetchedMedia:
        """Read a stored object back by key."""
        target = self._path_for(storage_key)
        if not target.exists():
            raise StorageUnavailableError("stored object not found")
        data = target.read_bytes()
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        return FetchedMedia(data=data, content_type=content_type, checksum=hashlib.sha256(data).hexdigest())

    def signed_url(self, key: str, *, expires_in: int | None = None) -> str:
        """Short-lived signed URL for a stored object (``GET /files/<key>``)."""
        ttl = int(expires_in) if expires_in is not None else get_settings().storage_signed_url_ttl_seconds
        return sign_local_url(key, expires_in=ttl)

    async def delete_objects(self, keys: list[str]) -> None:
        for key in keys:
            try:
                self._path_for(key).unlink(missing_ok=True)
            except StorageUnavailableError:
                continue


class SupabaseStorage:
    """Supabase Storage backend (private bucket) over its REST API.

    Uses the project's own Supabase project (the same one that hosts the
    Postgres database) — no new vendor. All calls use the **service-role**
    key, so the bucket can stay private with no Storage RLS policies
    granting anonymous access: the backend is the only reader/writer and
    hands out short-lived signed URLs instead of public ones.

    Endpoints (``{SUPABASE_URL}/storage/v1``):

    * upload  ``POST /object/{bucket}/{path}`` (``x-upsert: true``)
    * sign    ``POST /object/sign/{bucket}/{path}`` ``{"expiresIn": n}``
    * download ``GET /object/{bucket}/{path}``
    * delete  ``DELETE /object/{bucket}`` ``{"prefixes": [...]}``

    ``transport`` is injectable so tests can fake the Storage API with an
    ``httpx.MockTransport`` — no real credentials in tests.
    """

    def __init__(
        self,
        *,
        url: str,
        service_role_key: str,
        bucket: str,
        transport: httpx.BaseTransport | None = None,
    ):
        self.base_url = url.rstrip("/")
        self.service_role_key = service_role_key
        self.bucket = bucket
        self._transport = transport

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.service_role_key and self.bucket)

    def _headers(self, content_type: str | None = None) -> dict[str, str]:
        headers = {
            "apikey": self.service_role_key,
            "Authorization": f"Bearer {self.service_role_key}",
        }
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def _object_url(self, key: str) -> str:
        return f"{self.base_url}/storage/v1/object/{self.bucket}/{quote(key, safe='/')}"

    def _async_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self._transport, timeout=30.0)

    def _sync_client(self) -> httpx.Client:
        # signed_url is called from sync call sites (avatar URLs, provider
        # links), so signing stays a sync call; it is one fast POST.
        return httpx.Client(transport=self._transport, timeout=30.0)

    async def fetch(self, url: str, *, max_bytes: int | None = MAX_MEDIA_BYTES) -> FetchedMedia:
        """Download a provider URL, enforcing the byte cap."""
        return await _fetch_url(url, max_bytes=max_bytes)

    async def store(
        self,
        media: FetchedMedia,
        *,
        prefix: str = "media",
        original_url: str | None = None,
        tenant_id: str | None = None,
    ) -> StoredMedia:
        """Upload bytes to the private bucket under a tenant-scoped key."""
        key = _object_key(prefix, media, tenant_id)
        try:
            async with self._async_client() as client:
                response = await client.post(
                    self._object_url(key),
                    headers={**self._headers(media.content_type), "x-upsert": "true"},
                    content=media.data,
                )
        except Exception as exc:
            raise StorageUnavailableError(f"could not upload to object storage: {exc}") from exc
        if response.status_code not in (200, 201):
            raise StorageUnavailableError(
                f"object storage upload failed ({response.status_code})"
            )
        return StoredMedia(
            storage_key=key,
            checksum=hashlib.sha256(media.data).hexdigest(),
            durable=True,
            bytes_written=len(media.data),
        )

    async def read_object(self, storage_key: str) -> FetchedMedia:
        """Download a stored object by key (server-side, service-role auth)."""
        try:
            async with self._async_client() as client:
                response = await client.get(
                    self._object_url(storage_key), headers=self._headers()
                )
        except Exception as exc:
            raise StorageUnavailableError(f"could not read from object storage: {exc}") from exc
        if response.status_code == 404:
            raise StorageUnavailableError("stored object not found")
        if response.status_code != 200:
            raise StorageUnavailableError(
                f"object storage download failed ({response.status_code})"
            )
        content_type = response.headers.get("content-type", "application/octet-stream").split(";")[0].strip()
        return FetchedMedia(
            data=response.content,
            content_type=content_type,
            checksum=hashlib.sha256(response.content).hexdigest(),
        )

    def signed_url(self, key: str, *, expires_in: int | None = None) -> str:
        """Short-lived Supabase signed URL for a stored object.

        The ``signedURL`` in the response is a path relative to the
        Storage API root (``/object/sign/...`` — older responses already
        carry the ``/storage/v1`` prefix); both shapes are normalized to
        a full URL here.
        """
        ttl = int(expires_in) if expires_in is not None else get_settings().storage_signed_url_ttl_seconds
        try:
            with self._sync_client() as client:
                response = client.post(
                    f"{self.base_url}/storage/v1/object/sign/{self.bucket}/{quote(key, safe='/')}",
                    headers=self._headers(),
                    json={"expiresIn": ttl},
                )
        except Exception as exc:
            raise StorageUnavailableError(f"could not sign object URL: {exc}") from exc
        if response.status_code != 200:
            raise StorageUnavailableError(
                f"object storage sign failed ({response.status_code})"
            )
        try:
            signed_path = response.json()["signedURL"]
        except Exception as exc:
            raise StorageUnavailableError("object storage sign returned no URL") from exc
        if signed_path.startswith("/storage/v1/"):
            return f"{self.base_url}{signed_path}"
        return f"{self.base_url}/storage/v1{signed_path}"

    async def delete_objects(self, keys: list[str]) -> None:
        if not keys:
            return
        try:
            async with self._async_client() as client:
                response = await client.request(
                    "DELETE",
                    f"{self.base_url}/storage/v1/object/{self.bucket}",
                    headers=self._headers(),
                    json={"prefixes": list(keys)},
                )
        except Exception as exc:
            raise StorageUnavailableError(f"could not delete from object storage: {exc}") from exc
        if response.status_code not in (200, 201):
            raise StorageUnavailableError(
                f"object storage delete failed ({response.status_code})"
            )


StorageBackend = LocalStorage | SupabaseStorage

_storage: StorageBackend | None = None
_storage_sig: tuple | None = None
_local_fallback_warned = False


def _storage_signature(settings) -> tuple:
    """What decides the backend — rebuild when any of it changes."""
    return (
        bool(settings.storage_supabase_url),
        bool(settings.storage_supabase_service_role_key),
        settings.storage_supabase_bucket,
        settings.storage_supabase_url,
    )


def get_storage() -> StorageBackend:
    """Return the process-wide storage backend for the current settings.

    Supabase Storage when ``STORAGE_SUPABASE_URL`` +
    ``STORAGE_SUPABASE_SERVICE_ROLE_KEY`` + ``STORAGE_SUPABASE_BUCKET``
    are all set; the local dev fallback otherwise. The backend is rebuilt
    when the storage settings change (tests switch backends this way).
    """
    global _storage, _storage_sig, _local_fallback_warned
    settings = get_settings()
    sig = _storage_signature(settings)
    if _storage is None or _storage_sig != sig:
        if sig[0] and sig[1] and sig[2]:
            _storage = SupabaseStorage(
                url=settings.storage_supabase_url,
                service_role_key=settings.storage_supabase_service_role_key,
                bucket=settings.storage_supabase_bucket,
            )
        else:
            _storage = LocalStorage()
            if not settings.dev_mode and not _local_fallback_warned:
                logger.warning(
                    "storage.local_fallback — no Supabase Storage configured "
                    "(STORAGE_SUPABASE_URL / STORAGE_SUPABASE_SERVICE_ROLE_KEY / "
                    "STORAGE_SUPABASE_BUCKET): patient files stay on local disk. "
                    "Set the storage env vars before using this in production."
                )
                _local_fallback_warned = True
        _storage_sig = sig
    return _storage


def reset_storage() -> None:
    """Drop the cached backend (tests switch storage settings per test)."""
    global _storage, _storage_sig, _local_fallback_warned
    _storage = None
    _storage_sig = None
    _local_fallback_warned = False
