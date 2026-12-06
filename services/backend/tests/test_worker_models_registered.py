"""Worker process model registration — the live 2026-12-06 worker-loop bug.

The worker-loop service crashed every cycle with
``sqlalchemy.exc.NoReferencedTableError: ... could not find table
'tenants'``. Root cause: the worker process never imports
``app.modules.identity.models``, so the ``tenants`` (and ``users``)
tables are absent from ``Base.metadata`` — while every TenantMixin
model FKs to ``tenants.id`` and several conversation models FK to
``users.id``. The first ``session.flush()`` of a TenantMixin row in a
drain (e.g. creating the Customer for an inbound WhatsApp message)
makes SQLAlchemy's unit-of-work resolve the FK and raise, poisoning
the session (``PendingRollbackError`` in the rest of the cycle).

The web backend never hit this: ``app/main.py`` imports every model
module for side-effect registration. The test suite never caught it
either: ``tests/helpers.py`` does the same import, so the pytest
process always has complete metadata.

So this test runs its probe in a SUBPROCESS with a fresh interpreter
that imports ONLY the worker entrypoint's chain (exactly what
``scripts/run_worker.py`` imports) — the same isolation the
worker-loop service has. It asserts the `tenants`/`users` tables are
registered, that ``create_all`` works, and that flushing a Customer
and an Integration (the two tables named in the live error) succeeds.
Before the fix the probe fails (missing tables / NoReferencedTableError);
after it, it passes.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent

_PROBE_BODY = '''
from app.core.db import Base
from app.modules.ai.agents.clinic.models import Clinic
from app.modules.conversations.worker import run_worker_cycle

assert "tenants" in Base.metadata.tables, "tenants table not registered in worker process"
assert "users" in Base.metadata.tables, "users table not registered in worker process"

import asyncio
import uuid

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.modules.customers.models import Customer
from app.modules.platform.models import Integration


async def main():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    tid = uuid.uuid4()
    async with maker() as session:
        session.add(Customer(tenant_id=tid, name="t", phone="+966500000001"))
        await session.flush()
        session.add(Integration(tenant_id=tid, provider="whatsapp"))
        await session.flush()


asyncio.run(main())
print("WORKER_METADATA_OK")
'''


def _probe_source() -> str:
    return (
        "import sys\n"
        f"sys.path.insert(0, {str(BACKEND_DIR)!r})\n"
        "# Exactly the worker entrypoint's import chain (run_worker.py) —\n"
        "# no app.main, no tests.helpers, no identity.models import here.\n"
        + _PROBE_BODY
    )


def test_worker_process_registers_tenant_tables() -> None:
    """The worker's own import chain registers `tenants` + `users`."""
    result = subprocess.run(
        [sys.executable, "-c", _probe_source()],
        cwd=str(BACKEND_DIR),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, (
        "worker-chain probe failed (see stderr):\n"
        f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
    assert "WORKER_METADATA_OK" in result.stdout
