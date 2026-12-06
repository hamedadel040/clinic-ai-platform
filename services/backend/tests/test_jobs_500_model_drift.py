"""Regression test for the live POST /api/jobs/run 500 (2026-12-06).

Root cause: P1+P2 (commit 5ad6512) added five columns to the
SQLAlchemy models with no migration — clinics.booking_autonomy,
clinics.shadow_mode, clinic_knowledge_items.effective_from,
handovers.accepted_at, handovers.accepted_by. The live Supabase
tables never got them, so every SELECT of a Clinic row failed with
"column clinics.booking_autonomy does not exist". run_jobs_cron loads
every clinic OUTSIDE its per-clinic try, so the whole cron call 500'd
from the P1+P2 deploy until migration 015 added the columns. The
test suite never caught it: the test DB is built with create_all from
the models, so the columns always exist there.

These tests simulate the live pre-015 schema by dropping the drifted
columns, then prove (a) the endpoint fails exactly that way, and
(b) applying migration 015 restores it.
"""

import re
import unittest
from pathlib import Path

from sqlalchemy import text

from tests.helpers import make_session, seed_clinic

MIGRATION_015 = (
    Path(__file__).resolve().parent.parent
    / "migrations"
    / "015_model_drift_columns.sql"
)

# SQLite has no IF NOT EXISTS for ADD COLUMN; the migration is written
# for Postgres, so strip the clause when applying it to the test DB.
_IF_NOT_EXISTS = re.compile(r"\s+IF NOT EXISTS", re.IGNORECASE)


async def _apply_migration_015(session) -> None:
    sql = _IF_NOT_EXISTS.sub("", MIGRATION_015.read_text())
    lines = [ln for ln in sql.splitlines()
             if not ln.strip().startswith("--")]
    for stmt in (s.strip() for s in "\n".join(lines).split(";")):
        if stmt:
            await session.execute(text(stmt))


class _DriftBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.core.config import get_settings

        self._settings = get_settings()
        self._old_secret = self._settings.jobs_run_secret
        self._settings.jobs_run_secret = "test-secret"
        self.session = await make_session()
        await seed_clinic(self.session)
        await self.session.commit()
        # Live schema before migration 015: drop all five drifted columns.
        for table, column in (
            ("clinics", "booking_autonomy"),
            ("clinics", "shadow_mode"),
            ("clinic_knowledge_items", "effective_from"),
            ("handovers", "accepted_at"),
            ("handovers", "accepted_by"),
        ):
            await self.session.execute(
                text(f"ALTER TABLE {table} DROP COLUMN {column}"))
        await self.session.commit()

    async def asyncTearDown(self):
        self._settings.jobs_run_secret = self._old_secret
        await self.session.close()

    async def _call_jobs_run(self):
        from fastapi import Request

        from app.routers.dashboard import run_jobs_cron

        scope = {
            "type": "http", "method": "POST", "path": "/api/jobs/run",
            "headers": [(b"x-jobs-secret", b"test-secret")],
        }
        return await run_jobs_cron(Request(scope), None, self.session)


class TestJobsRunModelDrift(_DriftBase):
    async def test_jobs_run_fails_when_clinic_columns_missing(self):
        """The incident, pinned: the clinic-list query is outside the
        per-clinic try, so a missing Clinic column 500s the whole call
        instead of failing one clinic."""
        from sqlalchemy.exc import OperationalError

        with self.assertRaises(OperationalError) as ctx:
            await self._call_jobs_run()
        self.assertIn("booking_autonomy", str(ctx.exception))

    async def test_migration_015_restores_jobs_run(self):
        """Applying migration 015 to the drifted schema restores the
        drain: the cron returns ok with one clinic result."""
        await _apply_migration_015(self.session)
        await self.session.commit()
        response = await self._call_jobs_run()
        self.assertTrue(response["ok"])
        self.assertEqual(response["clinics"], 1)
        self.assertEqual(response["results"][0]["total"], 0)
