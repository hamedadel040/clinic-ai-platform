"""Local file storage — local shim of the platform's ``app.core.storage``.

The platform stores media in S3 (or equivalent) and mints signed URLs.
This assembly stores media under a local directory (``var/media`` by
default) and mints dev ``/files/<key>`` URLs, served by ``app/main.py``.
Same port the copied inbox code uses: ``fetch`` / ``store`` /
``read_object`` / ``signed_url`` / ``delete_objects`` / ``configured``,
plus the ``FetchedMedia`` / ``StoredMedia`` value shapes.

Production must replace this with the real object store — the local URLs
are only reachable from this service.
"""

from __future__ import annotations

import hashlib
import mimetypes
import uuid
from dataclasses import dataclass
from pathlib import Path

import httpx

from app.core.config import get_settings
from app.core.errors import StorageUnavailableError

#: Inbound media cap the copied inbox pipeline enforces (25 MiB).
MAX_MEDIA_BYTES = 25 * 1024 * 1024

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
    """Bytes fetched from a provider URL (or read back from local storage)."""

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


class LocalStorage:
    """Filesystem-backed storage port."""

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

    async def store(
        self,
        media: FetchedMedia,
        *,
        prefix: str = "media",
        original_url: str | None = None,
    ) -> StoredMedia:
        """Persist fetched bytes under a content-addressed key."""
        ext = _CONTENT_TYPE_EXT.get(media.content_type) or mimetypes.guess_extension(media.content_type) or ""
        digest = hashlib.sha256(media.data).hexdigest()
        key = f"{prefix}/{uuid.uuid4().hex}/{digest[:12]}{ext}"
        target = self._path_for(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(media.data)
        return StoredMedia(
            storage_key=key,
            checksum=digest,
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

    def signed_url(self, key: str, *, expires_in: int = 3600) -> str:
        """Dev URL for a stored object (served by ``GET /files/<key>``)."""
        return f"/files/{key}"

    async def delete_objects(self, keys: list[str]) -> None:
        for key in keys:
            try:
                self._path_for(key).unlink(missing_ok=True)
            except StorageUnavailableError:
                continue


_storage: LocalStorage | None = None


def get_storage() -> LocalStorage:
    """Return the process-wide local storage backend."""
    global _storage
    if _storage is None:
        _storage = LocalStorage()
    return _storage
