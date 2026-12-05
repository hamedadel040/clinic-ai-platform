"""Postgres TLS — the database connection must VERIFY the server.

Regression tests for the sale-readiness audit (section 3d): ``db.py``
used to build its SSL context with verification disabled, so any
man-in-the-middle could impersonate the database. These tests pin the
opposite: ``CERT_REQUIRED`` + hostname checking on every Postgres
connect, the pinned Supabase roots in the trust store, fail-closed
behaviour on a bad CA file, and no unverified-SSL code path anywhere
under ``app/``.
"""

import hashlib
import re
import ssl
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
APP_ROOT = BACKEND_ROOT / "app"
BUNDLED_CA = APP_ROOT / "core" / "certs" / "supabase-ca.pem"

SUPABASE_URL = "postgresql+asyncpg://postgres:secret@db.prbfmxxgzelbpzphndoc.supabase.co:5432/postgres"
POOLER_URL = "postgresql+asyncpg://postgres.prbfmxxgzelbpzphndoc:secret@aws-0-eu-west-1.pooler.supabase.com:6543/postgres"
GENERIC_URL = "postgresql+asyncpg://user:secret@db.example.com:5432/postgres"

# SHA-256 (DER) of the two pinned Supabase roots. Both share CN
# "Supabase Root 2021 CA" but have different keys (root key rotated
# 2025-09-03) — trust is pinned by fingerprint, not by name.
PINNED_FINGERPRINTS = {
    "807025ad50d4ed219d2c9c7d299c004f824eb00cf7f65afef607d07b72e6cafa",  # prod-ca-2021
    "5f9b77951a7aa1303f9b58eea9bfa89e358cfdc15f9786ff10d4930a722c9ae2",  # prod-ca-2025
}


def _pem_blocks(path):
    text = path.read_text()
    return re.findall(
        r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", text, re.S
    )


def _cert_subjects():
    """openssl subject/issuer lines for each cert in the bundle."""
    import subprocess

    subjects = []
    for block in _pem_blocks(BUNDLED_CA):
        der = ssl.PEM_cert_to_DER_cert(block)
        tmp = BACKEND_ROOT / "var" / "_test_ca.der"
        tmp.parent.mkdir(exist_ok=True)
        tmp.write_bytes(der)
        try:
            out = subprocess.run(
                ["openssl", "x509", "-inform", "DER", "-in", str(tmp),
                 "-noout", "-subject", "-issuer"],
                capture_output=True, text=True, check=True,
            ).stdout
        finally:
            tmp.unlink(missing_ok=True)
        subjects.append(out)
    return subjects


class TestBuildSslContext(unittest.TestCase):
    def test_supabase_direct_host_verifies(self):
        from app.core.db import build_ssl_context

        ctx = build_ssl_context(SUPABASE_URL)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_supabase_pooler_host_verifies(self):
        from app.core.db import build_ssl_context

        ctx = build_ssl_context(POOLER_URL)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_generic_postgres_host_verifies(self):
        from app.core.db import build_ssl_context

        ctx = build_ssl_context(GENERIC_URL)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_bundled_supabase_roots_are_in_the_trust_store(self):
        from app.core.db import SUPABASE_CA_FINGERPRINTS, build_ssl_context

        ctx = build_ssl_context(SUPABASE_URL)
        serials = {c["serialNumber"] for c in ctx.get_ca_certs()}
        # The two pinned roots, by serial (same values as the PEM checks).
        self.assertIn("6CBC4CA1DEB63F692D0A2024C67289C2D13D54F6", serials)
        self.assertIn("797FA0A5F9AC456F5AB05911BE3C978C7C5B7E07", serials)
        self.assertEqual(set(SUPABASE_CA_FINGERPRINTS), PINNED_FINGERPRINTS)

    def test_missing_env_ca_file_fails_closed(self):
        from app.core.config import get_settings
        from app.core.db import build_ssl_context

        settings = get_settings()
        old = settings.database_ssl_ca_file
        settings.database_ssl_ca_file = "/nonexistent/supabase-ca.pem"
        try:
            with self.assertRaises(RuntimeError):
                build_ssl_context(SUPABASE_URL)
        finally:
            settings.database_ssl_ca_file = old

    def test_unreadable_env_ca_file_fails_closed(self):
        from app.core.config import get_settings
        from app.core.db import build_ssl_context

        settings = get_settings()
        old = settings.database_ssl_ca_file
        settings.database_ssl_ca_file = str(BACKEND_ROOT / "README.md")
        try:
            with self.assertRaises(RuntimeError):
                build_ssl_context(SUPABASE_URL)
        finally:
            settings.database_ssl_ca_file = old

    def test_env_ca_file_is_used_when_set(self):
        from app.core.config import get_settings
        from app.core.db import build_ssl_context

        settings = get_settings()
        old = settings.database_ssl_ca_file
        settings.database_ssl_ca_file = str(BUNDLED_CA)
        try:
            ctx = build_ssl_context(GENERIC_URL)
            self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(ctx.check_hostname)
            serials = {c["serialNumber"] for c in ctx.get_ca_certs()}
            self.assertIn("6CBC4CA1DEB63F692D0A2024C67289C2D13D54F6", serials)
        finally:
            settings.database_ssl_ca_file = old


class TestBundledSupabaseCa(unittest.TestCase):
    def test_bundle_has_exactly_the_two_pinned_roots(self):
        blocks = _pem_blocks(BUNDLED_CA)
        self.assertEqual(len(blocks), 2, "bundle must hold exactly 2 certs")
        fingerprints = set()
        for block in blocks:
            der = ssl.PEM_cert_to_DER_cert(block)
            fingerprints.add(hashlib.sha256(der).hexdigest())
        self.assertEqual(fingerprints, PINNED_FINGERPRINTS)

    def test_bundle_contains_no_staging_ca(self):
        # Check the certificates themselves, not the header comment
        # (which mentions the staging root only to say it is excluded).
        for subject in _cert_subjects():
            self.assertNotIn("Staging", subject)
            self.assertIn("Supabase Root 2021 CA", subject)

    def test_pinned_roots_are_self_signed_ca_certs(self):
        for out in _cert_subjects():
            self.assertIn("Supabase Root 2021 CA", out)
            subject = re.search(r"subject=(.*)", out).group(1).strip()
            issuer = re.search(r"issuer=(.*)", out).group(1).strip()
            self.assertEqual(subject, issuer, "pinned root must be self-signed")


class TestGetEnginePassesVerifyingContext(unittest.TestCase):
    def test_postgres_engine_gets_a_verifying_ssl_context(self):
        import app.core.db as db
        from app.core.config import get_settings

        settings = get_settings()
        old_url = settings.database_url
        old_engine, old_sessionmaker = db._engine, db._sessionmaker
        captured = {}

        def fake_create_async_engine(url, connect_args=None, **kwargs):
            captured["url"] = url
            captured["connect_args"] = connect_args or {}
            return object()

        settings.database_url = SUPABASE_URL
        db._engine = None
        db._sessionmaker = None
        real_create = db.create_async_engine
        db.create_async_engine = fake_create_async_engine
        try:
            db.get_engine()
        finally:
            db.create_async_engine = real_create
            settings.database_url = old_url
            db._engine, db._sessionmaker = old_engine, old_sessionmaker
        ctx = captured["connect_args"].get("ssl")
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)


class TestNoUnverifiedSslAnywhere(unittest.TestCase):
    def test_no_cert_none_or_disabled_hostname_check_in_app(self):
        bad = []
        for path in sorted(APP_ROOT.rglob("*.py")):
            text = path.read_text()
            if "CERT_NONE" in text:
                bad.append(f"{path}: CERT_NONE")
            if re.search(r"check_hostname\s*=\s*False", text):
                bad.append(f"{path}: check_hostname = False")
            if "rejectUnauthorized" in text and "False" in text:
                bad.append(f"{path}: rejectUnauthorized disabled")
        self.assertEqual(bad, [], "unverified-TLS code path found under app/")


if __name__ == "__main__":
    unittest.main()
