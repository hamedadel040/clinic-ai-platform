"""Media scanner client — local shim of the platform's ``app.core.media_scanner``.

The copied inbox pipeline scans inbound media before it can ever reach
the model (``media.py``). The scanner itself is not bundled: callers
check ``settings.media_scanner_configured`` first and skip scanning when
it is off (the default here), leaving attachments ``pending`` — which the
vision/image gate then refuses. When configured, ``scan`` POSTs the bytes
to the scanner host and raises ``MediaScannerError`` on any failure, so
callers fail closed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)


class MediaScannerError(Exception):
    """The scanner could not be reached or refused the scan."""


@dataclass
class ScanResult:
    status: str  # "clean" | "infected" | "unknown"
    signature: str | None = None


async def scan(data: bytes, *, host: str, port: int) -> ScanResult:
    """Scan ``data`` with the external scanner at ``host:port``."""
    url = f"http://{host}:{port}/scan"
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(url, content=data)
            response.raise_for_status()
            payload = response.json()
        return ScanResult(status=str(payload.get("status", "unknown")), signature=payload.get("signature"))
    except Exception as exc:
        raise MediaScannerError(f"media scanner at {host}:{port} failed: {exc}") from exc
