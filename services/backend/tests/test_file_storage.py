"""Patient file storage tests — Object Storage + signed URLs + access control.

Covers the sale-readiness audit §4 move from local files to Object Storage:

* uploads land in the configured bucket under a tenant-scoped key;
* ``GET /files/<key>`` refuses unauthenticated callers (401) and
  cross-tenant callers (403), and never serves a legacy unscoped key;
* signed URLs carry a real expiry — the local HMAC URL stops working
  after ``exp`` (proven end to end here), and the Supabase signer is
  proven to request exactly the TTL it is asked for on every call
  (server-side enforcement is Supabase's; it is verified live once
  credentials exist — see the report);
* the Supabase client is faked with an ``httpx.MockTransport`` — no real
  credentials anywhere in this file.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import httpx
from fastapi.testclient import TestClient

import app.main
from app.core.config import get_settings, settings
from app.core.security import create_access_token
from app.core.storage import (
    FetchedMedia,
    LocalStorage,
    SupabaseStorage,
    get_storage,
    reset_storage,
    sign_local_url,
    tenant_from_key,
    verify_local_url,
)
from app.modules.conversations.media import MediaService
from app.modules.conversations.models import Message
from tests.helpers import TENANT_ID, make_session

TENANT_A = TENANT_ID
TENANT_B = uuid.UUID("99999999-9999-9999-9999-999999999999")
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
SUPABASE_URL = "https://abcdef123456.supabase.co"
SERVICE_KEY = "service-role-key-for-tests-only"
BUCKET = "clinic-files"


def _supabase_transport(calls: list, *, sign_token: str = "tok-123") -> httpx.MockTransport:
    """Fake Supabase Storage API: records requests, answers like Storage."""

    def handler(request: httpx.Request) -> httpx.Response:
        is_json = "application/json" in request.headers.get("content-type", "")
        calls.append(
            {
                "method": request.method,
                "path": request.url.path,
                "headers": dict(request.headers),
                "json": json.loads(request.content) if is_json and request.content else None,
                "body": bytes(request.content),
            }
        )
        path = request.url.path
        if request.method == "POST" and "/object/sign/" in path:
            return httpx.Response(
                200,
                json={"signedURL": f"/object/sign/{BUCKET}/x.png?token={sign_token}"},
            )
        if request.method == "POST" and "/object/" in path:
            return httpx.Response(200, json={"Key": path.split("/object/")[1]})
        if request.method == "GET" and "/object/" in path:
            return httpx.Response(200, content=PNG_BYTES, headers={"content-type": "image/png"})
        if request.method == "DELETE" and path.endswith(f"/object/{BUCKET}"):
            return httpx.Response(200, json=[{"key": "x"}])
        return httpx.Response(404, json={"message": "not found"})

    return httpx.MockTransport(handler)


def _run(coro):
    return asyncio.run(coro)


class StorageUnitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    # -- key ownership ---------------------------------------------------

    def test_tenant_from_key(self):
        self.assertEqual(tenant_from_key(f"{TENANT_A}/media/abc123/file.png"), str(TENANT_A))
        self.assertEqual(tenant_from_key(f"{TENANT_A}/avatars/abc123/a.jpg"), str(TENANT_A))
        self.assertEqual(
            tenant_from_key(f"social-outbox/{TENANT_A}/abc123/p.jpg"), str(TENANT_A)
        )
        self.assertEqual(
            tenant_from_key(f"outbound-media/{TENANT_A}/abc123/m.mp3"), str(TENANT_A)
        )
        # Legacy unscoped keys have no computable owner — fail closed.
        self.assertIsNone(tenant_from_key("media/abcdef0123456789abcdef0123456789/ab12.png"))
        self.assertIsNone(tenant_from_key("media/foo/bar.png"))
        self.assertIsNone(tenant_from_key(""))
        self.assertIsNone(tenant_from_key("../etc/passwd"))

    async def test_local_store_scopes_key_to_tenant(self):
        storage = LocalStorage(root=self.root)
        stored = await storage.store(
            FetchedMedia(data=PNG_BYTES, content_type="image/png"),
            prefix="media",
            tenant_id=str(TENANT_A),
        )
        self.assertTrue(stored.storage_key.startswith(f"{TENANT_A}/media/"))
        self.assertTrue((self.root / stored.storage_key).exists())
        self.assertEqual(tenant_from_key(stored.storage_key), str(TENANT_A))

    async def test_local_store_without_tenant_keeps_legacy_key(self):
        storage = LocalStorage(root=self.root)
        stored = await storage.store(
            FetchedMedia(data=PNG_BYTES, content_type="image/png"), prefix="media"
        )
        self.assertTrue(stored.storage_key.startswith("media/"))
        self.assertIsNone(tenant_from_key(stored.storage_key))

    async def test_media_ingest_stores_tenant_scoped_key(self):
        """The inbox media pipeline passes its tenant into store()."""

        class StubStorage:
            def __init__(self, real):
                self.real = real

            async def fetch(self, url, *, max_bytes=None):
                return FetchedMedia(data=PNG_BYTES, content_type="image/png")

            async def store(self, media, *, prefix="media", original_url=None, tenant_id=None):
                return await self.real.store(
                    media, prefix=prefix, original_url=original_url, tenant_id=tenant_id
                )

        session = await make_session()
        try:
            message = Message(
                tenant_id=TENANT_A,
                conversation_id=uuid.uuid4(),
                direction="inbound",
                sender_type="customer",
                body="",
                content_type="image",
            )
            session.add(message)
            await session.flush()
            attachment = await MediaService.ingest_inbound_media(
                session,
                TENANT_A,
                message=message,
                media_url="https://example.invalid/photo.png",
                storage=StubStorage(LocalStorage(root=self.root)),
            )
            self.assertIsNotNone(attachment)
            self.assertTrue(attachment.storage_key.startswith(f"{TENANT_A}/media/"))
        finally:
            await session.close()

    # -- local signed URLs ------------------------------------------------

    def test_local_signed_url_verifies_and_expires(self):
        key = f"{TENANT_A}/media/abc/file.png"
        url = sign_local_url(key, expires_in=3600)
        query = dict(part.split("=", 1) for part in url.split("?", 1)[1].split("&"))
        self.assertTrue(verify_local_url(key, exp=query["exp"], sig=query["sig"]))
        # Tampered key, tampered signature, and an expired URL all fail.
        self.assertFalse(verify_local_url(f"{TENANT_B}/media/abc/file.png", exp=query["exp"], sig=query["sig"]))
        self.assertFalse(verify_local_url(key, exp=query["exp"], sig="0" * 64))
        expired = sign_local_url(key, expires_in=-10)
        query = dict(part.split("=", 1) for part in expired.split("?", 1)[1].split("&"))
        self.assertFalse(verify_local_url(key, exp=query["exp"], sig=query["sig"]))
        self.assertFalse(verify_local_url(key, exp=None, sig=None))

    # -- Supabase backend (fake transport) --------------------------------

    async def test_supabase_store_uploads_to_configured_bucket(self):
        calls: list = []
        storage = SupabaseStorage(
            url=SUPABASE_URL, service_role_key=SERVICE_KEY, bucket=BUCKET,
            transport=_supabase_transport(calls),
        )
        self.assertTrue(storage.configured)
        stored = await storage.store(
            FetchedMedia(data=PNG_BYTES, content_type="image/png"),
            prefix="media",
            tenant_id=str(TENANT_A),
        )
        self.assertTrue(stored.storage_key.startswith(f"{TENANT_A}/media/"))
        upload = [c for c in calls if c["method"] == "POST" and "/object/sign/" not in c["path"]]
        self.assertEqual(len(upload), 1)
        self.assertIn(f"/storage/v1/object/{BUCKET}/{TENANT_A}/media/", upload[0]["path"])
        self.assertEqual(upload[0]["headers"]["apikey"], SERVICE_KEY)
        self.assertEqual(upload[0]["headers"]["authorization"], f"Bearer {SERVICE_KEY}")
        self.assertEqual(upload[0]["headers"]["x-upsert"], "true")
        self.assertEqual(upload[0]["headers"]["content-type"], "image/png")
        self.assertEqual(upload[0]["body"], PNG_BYTES)

    def test_supabase_signed_url_requests_exact_ttl_every_time(self):
        """Signed URLs expire: each call asks Storage for exactly the TTL
        given (60s here), and no URL is ever cached/reused — a fresh sign
        request goes out per call. Supabase enforces the expiry
        server-side; the live check runs once credentials exist."""
        calls: list = []
        storage = SupabaseStorage(
            url=SUPABASE_URL, service_role_key=SERVICE_KEY, bucket=BUCKET,
            transport=_supabase_transport(calls),
        )
        key = f"{TENANT_A}/media/abc/file.png"
        url1 = storage.signed_url(key, expires_in=60)
        url2 = storage.signed_url(key, expires_in=60)
        signs = [c for c in calls if "/object/sign/" in c["path"]]
        self.assertEqual(len(signs), 2)
        for call in signs:
            self.assertEqual(call["json"], {"expiresIn": 60})
            self.assertEqual(call["headers"]["apikey"], SERVICE_KEY)
        self.assertTrue(url1.startswith(f"{SUPABASE_URL}/storage/v1/object/sign/{BUCKET}/"))
        self.assertIn("token=tok-123", url1)
        self.assertEqual(url1, url2)  # same fake token; real tokens differ per call

    async def test_supabase_read_and_delete(self):
        calls: list = []
        storage = SupabaseStorage(
            url=SUPABASE_URL, service_role_key=SERVICE_KEY, bucket=BUCKET,
            transport=_supabase_transport(calls),
        )
        key = f"{TENANT_A}/media/abc/file.png"
        fetched = await storage.read_object(key)
        self.assertEqual(fetched.data, PNG_BYTES)
        self.assertEqual(fetched.content_type, "image/png")
        await storage.delete_objects([key])
        delete = [c for c in calls if c["method"] == "DELETE"]
        self.assertEqual(len(delete), 1)
        self.assertEqual(delete[0]["json"], {"prefixes": [key]})

    def test_get_storage_selects_backend_from_env(self):
        saved = (
            settings.storage_supabase_url,
            settings.storage_supabase_service_role_key,
            settings.storage_supabase_bucket,
        )
        try:
            settings.storage_supabase_url = ""
            settings.storage_supabase_service_role_key = ""
            settings.storage_supabase_bucket = ""
            reset_storage()
            self.assertIsInstance(get_storage(), LocalStorage)
            settings.storage_supabase_url = SUPABASE_URL
            settings.storage_supabase_service_role_key = SERVICE_KEY
            settings.storage_supabase_bucket = BUCKET
            reset_storage()
            backend = get_storage()
            self.assertIsInstance(backend, SupabaseStorage)
            self.assertTrue(backend.configured)
            self.assertEqual(backend.bucket, BUCKET)
        finally:
            (settings.storage_supabase_url,
             settings.storage_supabase_service_role_key,
             settings.storage_supabase_bucket) = saved
            reset_storage()


class FilesEndpointTests(unittest.TestCase):
    """GET /files/<key> over HTTP: auth + tenancy, local fallback."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls._saved_root = settings.storage_local_root
        cls._saved_supabase = (
            settings.storage_supabase_url,
            settings.storage_supabase_service_role_key,
            settings.storage_supabase_bucket,
        )
        settings.storage_local_root = cls.tmp.name
        settings.storage_supabase_url = ""
        settings.storage_supabase_service_role_key = ""
        settings.storage_supabase_bucket = ""
        reset_storage()
        cls.storage = get_storage()
        assert isinstance(cls.storage, LocalStorage)
        cls.key_a = _run(cls.storage.store(
            FetchedMedia(data=PNG_BYTES, content_type="image/png"),
            prefix="media",
            tenant_id=str(TENANT_A),
        )).storage_key
        cls.legacy_key = _run(cls.storage.store(
            FetchedMedia(data=PNG_BYTES, content_type="image/png"), prefix="media"
        )).storage_key
        cls.client = TestClient(app.main.app)
        cls.token_a = create_access_token(uuid.uuid4(), TENANT_A)
        cls.token_b = create_access_token(uuid.uuid4(), TENANT_B)

    @classmethod
    def tearDownClass(cls):
        settings.storage_local_root = cls._saved_root
        (settings.storage_supabase_url,
         settings.storage_supabase_service_role_key,
         settings.storage_supabase_bucket) = cls._saved_supabase
        reset_storage()
        cls.tmp.cleanup()

    def test_unauthenticated_is_401(self):
        resp = self.client.get(f"/files/{self.key_a}")
        self.assertEqual(resp.status_code, 401)

    def test_cross_tenant_bearer_is_403(self):
        resp = self.client.get(
            f"/files/{self.key_a}",
            headers={"Authorization": f"Bearer {self.token_b}"},
        )
        self.assertEqual(resp.status_code, 403)

    def test_bad_bearer_is_403(self):
        resp = self.client.get(
            f"/files/{self.key_a}",
            headers={"Authorization": "Bearer not-a-real-token"},
        )
        self.assertEqual(resp.status_code, 403)

    def test_same_tenant_bearer_serves_file(self):
        resp = self.client.get(
            f"/files/{self.key_a}",
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, PNG_BYTES)
        self.assertIn("image/png", resp.headers["content-type"])

    def test_signed_url_serves_without_bearer(self):
        url = self.storage.signed_url(self.key_a, expires_in=3600)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, PNG_BYTES)

    def test_expired_signed_url_is_403(self):
        url = self.storage.signed_url(self.key_a, expires_in=-10)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 403)

    def test_tampered_signed_url_is_403(self):
        url = self.storage.signed_url(self.key_a, expires_in=3600)
        tampered = url.rsplit("sig=", 1)[0] + "sig=" + "0" * 64
        resp = self.client.get(tampered)
        self.assertEqual(resp.status_code, 403)

    def test_legacy_unscoped_key_is_404_even_for_owner(self):
        resp = self.client.get(
            f"/files/{self.legacy_key}",
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(resp.status_code, 404)

    def test_traversal_key_is_404(self):
        resp = self.client.get(
            f"/files/{TENANT_A}/..%2F..%2Fetc%2Fpasswd",
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(resp.status_code, 404)

    def test_missing_file_is_404(self):
        resp = self.client.get(
            f"/files/{TENANT_A}/media/nope/missing.png",
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(resp.status_code, 404)

    def test_supabase_mode_redirects_to_signed_url(self):
        """With Supabase configured, /files/<key> 302s to a fresh signed
        URL instead of streaming bytes through the app server."""
        calls: list = []
        backend = SupabaseStorage(
            url=SUPABASE_URL, service_role_key=SERVICE_KEY, bucket=BUCKET,
            transport=_supabase_transport(calls),
        )
        key = f"{TENANT_A}/media/abc/file.png"
        with mock.patch("app.core.storage.get_storage", return_value=backend):
            resp = self.client.get(
                f"/files/{key}",
                headers={"Authorization": f"Bearer {self.token_a}"},
                follow_redirects=False,
            )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(
            resp.headers["location"].startswith(
                f"{SUPABASE_URL}/storage/v1/object/sign/{BUCKET}/"
            )
        )
        self.assertIn("token=tok-123", resp.headers["location"])
        signs = [c for c in calls if "/object/sign/" in c["path"]]
        self.assertEqual(len(signs), 1)
        self.assertEqual(signs[0]["json"], {"expiresIn": get_settings().storage_signed_url_ttl_seconds})
        # And the redirect path still enforces tenancy.
        with mock.patch("app.core.storage.get_storage", return_value=backend):
            resp = self.client.get(
                f"/files/{key}",
                headers={"Authorization": f"Bearer {self.token_b}"},
                follow_redirects=False,
            )
        self.assertEqual(resp.status_code, 403)


if __name__ == "__main__":
    unittest.main()
