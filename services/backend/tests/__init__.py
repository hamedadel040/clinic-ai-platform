"""Test package bootstrap.

Sets a long random-looking ``AUTH_SECRET`` for the whole suite BEFORE any
test module imports the app: the process-wide settings singleton is built
at import time (``app.core.config.settings``), and since P0-1 the app
refuses to boot with the shipped default secret when ``DEV_MODE`` is
false — which is the default. ``setdefault`` keeps an explicitly provided
``AUTH_SECRET`` (CI, local ``.env``) untouched. This is test-only; the
value never leaves the test process.
"""

import os

os.environ.setdefault("AUTH_SECRET", "test-auth-secret-for-unit-tests-32")
