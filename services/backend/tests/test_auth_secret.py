"""AUTH_SECRET hardening (P0-1).

The app must refuse to boot when ``AUTH_SECRET`` is empty, still the
shipped default, or shorter than 32 characters while ``DEV_MODE`` is
false — the secret signs session tokens, signed file URLs and derives
per-clinic LLM keys, so a known or short value breaks all three at once.
Local dev (``DEV_MODE=true``) still allows the default so a fresh
checkout boots without setup.
"""

import unittest

from app.core.config import DEFAULT_AUTH_SECRET, Settings, validate_auth_secret

#: A valid secret: exactly the 32-character minimum.
GOOD_SECRET = "t" * 32


class TestValidateAuthSecret(unittest.TestCase):
    def test_default_secret_refused_outside_dev(self):
        cfg = Settings(auth_secret=DEFAULT_AUTH_SECRET, dev_mode=False)
        with self.assertRaises(RuntimeError) as ctx:
            validate_auth_secret(cfg)
        self.assertIn("default", str(ctx.exception))

    def test_empty_secret_refused_outside_dev(self):
        cfg = Settings(auth_secret="", dev_mode=False)
        with self.assertRaises(RuntimeError):
            validate_auth_secret(cfg)

    def test_short_secret_refused_outside_dev(self):
        cfg = Settings(auth_secret="only-11-chars", dev_mode=False)
        with self.assertRaises(RuntimeError) as ctx:
            validate_auth_secret(cfg)
        self.assertIn("too short", str(ctx.exception))

    def test_31_chars_refused_outside_dev(self):
        cfg = Settings(auth_secret="t" * 31, dev_mode=False)
        with self.assertRaises(RuntimeError):
            validate_auth_secret(cfg)

    def test_32_char_secret_accepted_outside_dev(self):
        cfg = Settings(auth_secret=GOOD_SECRET, dev_mode=False)
        validate_auth_secret(cfg)  # must not raise

    def test_longer_secret_accepted_outside_dev(self):
        cfg = Settings(auth_secret="t" * 64, dev_mode=False)
        validate_auth_secret(cfg)  # must not raise

    def test_default_secret_allowed_in_dev_mode(self):
        cfg = Settings(auth_secret=DEFAULT_AUTH_SECRET, dev_mode=True)
        validate_auth_secret(cfg)  # must not raise

    def test_empty_secret_allowed_in_dev_mode(self):
        cfg = Settings(auth_secret="", dev_mode=True)
        validate_auth_secret(cfg)  # must not raise


class TestStartupEnforcesAuthSecret(unittest.TestCase):
    """Booting the real app through TestClient runs the startup hook."""

    def setUp(self):
        import app.main
        from app.core.config import settings as _settings

        self._app = app.main.app
        self._settings = _settings
        self._prev_secret = _settings.auth_secret
        self._prev_dev_mode = _settings.dev_mode

    def tearDown(self):
        self._settings.auth_secret = self._prev_secret
        self._settings.dev_mode = self._prev_dev_mode

    def _boot(self):
        from fastapi.testclient import TestClient

        return TestClient(self._app)

    def test_boot_fails_with_default_secret(self):
        self._settings.auth_secret = DEFAULT_AUTH_SECRET
        self._settings.dev_mode = False
        with self.assertRaises(RuntimeError):
            with self._boot():
                pass

    def test_boot_fails_with_empty_secret(self):
        self._settings.auth_secret = ""
        self._settings.dev_mode = False
        with self.assertRaises(RuntimeError):
            with self._boot():
                pass

    def test_boot_fails_with_short_secret(self):
        self._settings.auth_secret = "too-short"
        self._settings.dev_mode = False
        with self.assertRaises(RuntimeError):
            with self._boot():
                pass

    def test_boot_succeeds_with_proper_secret(self):
        self._settings.auth_secret = GOOD_SECRET
        self._settings.dev_mode = False
        with self._boot() as client:
            response = client.get("/health")
        self.assertEqual(response.status_code, 200)

    def test_boot_succeeds_with_default_secret_in_dev_mode(self):
        self._settings.auth_secret = DEFAULT_AUTH_SECRET
        self._settings.dev_mode = True
        with self._boot() as client:
            response = client.get("/health")
        self.assertEqual(response.status_code, 200)


if __name__ == "__main__":
    unittest.main()
