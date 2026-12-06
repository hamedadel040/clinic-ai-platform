"""Worker loop mode + jobs health endpoint tests (P0-2).

Loop mode (``scripts/run_worker.py --loop``): bounded cycles stop
cleanly, a stop event stops the loop, the CLI interval band is
15–30 s, a real cycle drives the drain, and SIGTERM stops a running
loop process with exit code 0. Health (``GET /api/jobs/health``):
empty queues are healthy, an old pending webhook event / a dead
event / a failed job / an old queued message degrade it, the last
successful run is reported, and the route uses the same shared
secret as ``POST /api/jobs/run``. The GitHub Actions workflow file
is checked in and calls the same endpoint.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import signal
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import HTTPException, Request
from sqlalchemy import update as sa_update

from app.core.config import settings
from app.modules.ai.agents.clinic.models import ClinicAgentJob
from app.modules.conversations.models import Conversation, Message
from app.modules.conversations.service import ConversationService
from app.modules.customers.service import CustomerService
from app.modules.platform.models import WebhookEvent
from app.routers.dashboard import (
    JOBS_HEALTH_MAX_LAST_RUN_AGE_SECONDS,
    JOBS_HEALTH_MAX_PENDING_AGE_SECONDS,
    get_jobs_health,
    jobs_health,
)
from tests.helpers import TENANT_ID, make_session, seed_clinic

PHONE = "+966500000001"
BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = BACKEND_DIR.parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "jobs-run.yml"
WORKER_CONFIG = BACKEND_DIR / "railway-worker.json"

_spec = importlib.util.spec_from_file_location(
    "run_worker_under_test", BACKEND_DIR / "scripts" / "run_worker.py"
)
run_worker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_worker)


class _SessionFactory:
    """SessionLocal replacement returning the test session."""

    def __init__(self, session):
        self._session = session

    def __call__(self):
        return self._session


class LoopHealthTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._saved = {
            "jobs_run_secret": settings.jobs_run_secret,
            "whatsapp_access_token": settings.whatsapp_access_token,
            "whatsapp_phone_number_id": settings.whatsapp_phone_number_id,
        }
        settings.jobs_run_secret = "test-secret"
        settings.whatsapp_access_token = ""
        settings.whatsapp_phone_number_id = ""
        self.session = await make_session()
        self.seed = await seed_clinic(self.session)
        self._orig_session_local = run_worker.SessionLocal
        run_worker.SessionLocal = _SessionFactory(self.session)

    async def asyncTearDown(self):
        run_worker.SessionLocal = self._orig_session_local
        await self.session.close()
        for key, value in self._saved.items():
            setattr(settings, key, value)

    # -- helpers -------------------------------------------------------

    async def _conversation(self) -> Conversation:
        customer = await CustomerService.get_or_create_by_identity(
            self.session, TENANT_ID, channel="whatsapp", external_id=PHONE
        )
        conversation = await ConversationService.get_or_create(
            self.session, TENANT_ID, customer_id=customer.id, channel="whatsapp"
        )
        await self.session.commit()
        return conversation

    async def _queue_text(self, conversation, body="أهلاً بك في العيادة"):
        await ConversationService.add_message(
            self.session, TENANT_ID, conversation_id=conversation.id,
            direction="inbound", sender_type="customer", body="مرحبا",
        )
        message = await ConversationService.add_message(
            self.session, TENANT_ID, conversation_id=conversation.id,
            direction="outbound", sender_type="ai", body=body,
        )
        await self.session.commit()
        return message

    def _request(self, secret: str | None = "test-secret") -> Request:
        headers = (
            [(b"x-jobs-secret", secret.encode())] if secret is not None else []
        )
        return Request({
            "type": "http", "method": "GET", "path": "/api/jobs/health",
            "headers": headers,
        })

    # -- loop: bounded cycles ------------------------------------------

    async def test_loop_runs_bounded_cycles_and_stops_cleanly(self):
        calls: list[int] = []
        seen: list[tuple[int, dict]] = []

        async def fake_cycle():
            calls.append(1)
            return {"tenants": 0, "results": []}

        result = await run_worker.run_loop(
            interval_s=0.01, max_cycles=3, cycle_fn=fake_cycle,
            on_cycle=lambda n, s: seen.append((n, s)),
        )
        self.assertEqual(result["cycles"], 3)
        self.assertEqual(result["stopped"], "max_cycles")
        self.assertEqual(len(calls), 3)
        self.assertEqual([n for n, _ in seen], [1, 2, 3])

    async def test_loop_stops_when_event_set(self):
        stop = asyncio.Event()
        calls: list[int] = []

        async def fake_cycle():
            calls.append(1)
            return {"tenants": 0, "results": []}

        def on_cycle(n, summary):
            if n == 1:
                stop.set()

        result = await run_worker.run_loop(
            interval_s=30, max_cycles=100, stop_event=stop,
            cycle_fn=fake_cycle, on_cycle=on_cycle,
        )
        self.assertEqual(result["cycles"], 1)
        self.assertEqual(result["stopped"], "stop_requested")
        self.assertEqual(len(calls), 1)

    async def test_loop_zero_max_cycles_runs_nothing(self):
        calls: list[int] = []

        async def fake_cycle():
            calls.append(1)
            return {"tenants": 0, "results": []}

        result = await run_worker.run_loop(
            interval_s=0.01, max_cycles=0, cycle_fn=fake_cycle,
        )
        self.assertEqual(result["cycles"], 0)
        self.assertEqual(result["stopped"], "max_cycles")
        self.assertEqual(calls, [])

    async def test_loop_already_stopped_runs_nothing(self):
        stop = asyncio.Event()
        stop.set()
        calls: list[int] = []

        async def fake_cycle():
            calls.append(1)
            return {"tenants": 0, "results": []}

        result = await run_worker.run_loop(
            interval_s=0.01, max_cycles=5, stop_event=stop,
            cycle_fn=fake_cycle,
        )
        self.assertEqual(result["cycles"], 0)
        self.assertEqual(result["stopped"], "stop_requested")
        self.assertEqual(calls, [])

    async def test_loop_error_summary_does_not_stop_loop(self):
        """A cycle that reports a per-tenant error (what the real
        _run_once produces — it never raises) does not stop the loop:
        the next cycle still runs."""
        calls: list[int] = []

        async def flaky_cycle():
            calls.append(1)
            if len(calls) == 1:
                return {"tenants": 1, "results": [{"error": "boom"}]}
            return {"tenants": 1, "results": []}

        result = await run_worker.run_loop(
            interval_s=0.01, max_cycles=2, cycle_fn=flaky_cycle,
        )
        self.assertEqual(result["cycles"], 2)
        self.assertEqual(result["stopped"], "max_cycles")
        self.assertEqual(len(calls), 2)

    async def test_loop_cli_interval_band(self):
        args = run_worker._parse_args(["--loop"])
        self.assertTrue(args.loop)
        self.assertEqual(args.interval, 20)
        self.assertEqual(
            run_worker._parse_args(["--loop", "--interval", "15"]).interval, 15)
        self.assertEqual(
            run_worker._parse_args(["--loop", "--interval", "30"]).interval, 30)
        for bad in ("14", "31", "abc"):
            with self.assertRaises(SystemExit):
                run_worker._parse_args(["--loop", "--interval", bad])
        args = run_worker._parse_args(["--loop", "--max-cycles", "2"])
        self.assertEqual(args.max_cycles, 2)

    async def test_loop_runs_real_cycle_without_credentials(self):
        conversation = await self._conversation()
        await self._queue_text(conversation)
        result = await run_worker.run_loop(
            interval_s=0.01, max_cycles=1,
        )
        self.assertEqual(result["cycles"], 1)
        self.assertEqual(result["stopped"], "max_cycles")
        last = result["last"]
        self.assertEqual(last["tenants"], 1)
        mine = last["results"][0]
        self.assertEqual(mine["webhook"]["checked"], 0)
        # No Integration row and no env fallback: the message stays
        # queued and is reported, never failed.
        self.assertTrue(mine["whatsapp"]["skipped_no_credentials"])

    async def test_loop_process_stops_cleanly_on_sigterm(self):
        """The real CLI: --loop as a subprocess, SIGTERM → exit 0
        with a final {"stopped": ...} line. Runs against a throwaway
        SQLite file (tables pre-created), never the dev database."""
        from sqlalchemy.ext.asyncio import create_async_engine

        from app.core.db import Base

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "loop.db"
            engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            await engine.dispose()
            env = dict(os.environ)
            env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path}"
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "scripts/run_worker.py", "--loop",
                cwd=str(BACKEND_DIR), env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                first = await asyncio.wait_for(
                    proc.stdout.readline(), timeout=60)
                self.assertIn(b'"cycle": 1', first)
                proc.send_signal(signal.SIGTERM)
                await asyncio.wait_for(proc.wait(), timeout=30)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            rest = await proc.stdout.read()
            self.assertEqual(proc.returncode, 0)
            self.assertIn(b'"stopped": "stop_requested"', rest)

    # -- health: healthy -----------------------------------------------

    async def test_health_empty_is_healthy(self):
        now = datetime.now(UTC)
        health = await get_jobs_health(self.session, now=now)
        self.assertEqual(health["status"], "healthy")
        self.assertIsNone(health["oldest_pending_age_seconds"])
        self.assertIsNone(health["last_successful_run"])
        self.assertIsNone(health["last_successful_run_age_seconds"])
        self.assertEqual(health["pending"], {
            "webhook_events": 0, "due_jobs": 0, "queued_messages": 0})
        self.assertEqual(health["failed"], {
            "webhook_events": 0, "jobs": 0, "messages": 0})
        self.assertEqual(health["dead"], {"webhook_events": 0})
        self.assertEqual(health["thresholds"], {
            "max_pending_age_seconds": JOBS_HEALTH_MAX_PENDING_AGE_SECONDS,
            "max_last_run_age_seconds": JOBS_HEALTH_MAX_LAST_RUN_AGE_SECONDS,
        })

    async def test_health_last_successful_run_reported(self):
        now = datetime.now(UTC)
        self.session.add(WebhookEvent(
            tenant_id=TENANT_ID, provider="whatsapp",
            processing_status="processed", attempts=1, payload={},
            created_at=now - timedelta(minutes=2),
            updated_at=now - timedelta(seconds=60),
        ))
        await self.session.commit()
        health = await get_jobs_health(self.session, now=now)
        self.assertEqual(health["status"], "healthy")
        self.assertIsNotNone(health["last_successful_run"])
        self.assertGreaterEqual(health["last_successful_run_age_seconds"], 55)
        self.assertLessEqual(health["last_successful_run_age_seconds"], 65)

    # -- health: degraded ----------------------------------------------

    async def test_health_old_pending_webhook_is_degraded(self):
        now = datetime.now(UTC)
        self.session.add(WebhookEvent(
            tenant_id=TENANT_ID, provider="whatsapp",
            processing_status="pending", attempts=0, payload={},
            created_at=now - timedelta(minutes=10),
        ))
        await self.session.commit()
        health = await get_jobs_health(self.session, now=now)
        self.assertEqual(health["status"], "degraded")
        self.assertGreaterEqual(health["oldest_pending_age_seconds"], 600)
        self.assertEqual(health["pending"]["webhook_events"], 1)

    async def test_health_dead_event_is_degraded(self):
        now = datetime.now(UTC)
        self.session.add(WebhookEvent(
            tenant_id=TENANT_ID, provider="whatsapp",
            processing_status="dead", attempts=5, payload={},
            created_at=now - timedelta(minutes=1),
        ))
        await self.session.commit()
        health = await get_jobs_health(self.session, now=now)
        self.assertEqual(health["status"], "degraded")
        self.assertEqual(health["dead"]["webhook_events"], 1)

    async def test_health_failed_job_is_degraded(self):
        now = datetime.now(UTC)
        clinic = self.seed["clinic"]
        self.session.add(ClinicAgentJob(
            tenant_id=TENANT_ID, clinic_id=clinic.id, kind="reminder_24h",
            appointment_id=None, patient_phone=PHONE,
            run_at=now - timedelta(hours=1), status="failed", payload={},
        ))
        await self.session.commit()
        health = await get_jobs_health(self.session, now=now)
        self.assertEqual(health["status"], "degraded")
        self.assertEqual(health["failed"]["jobs"], 1)

    async def test_health_old_queued_message_is_degraded(self):
        t0 = datetime.now(UTC)
        conversation = await self._conversation()
        message = await self._queue_text(conversation)
        await self.session.execute(
            sa_update(Message)
            .where(Message.id == message.id)
            .values(created_at=t0 - timedelta(minutes=6))
        )
        await self.session.commit()
        health = await get_jobs_health(self.session, now=datetime.now(UTC))
        self.assertEqual(health["status"], "degraded")
        self.assertEqual(health["pending"]["queued_messages"], 1)
        self.assertGreaterEqual(health["oldest_pending_age_seconds"], 360)

    async def test_health_stale_last_run_is_degraded(self):
        now = datetime.now(UTC)
        self.session.add(WebhookEvent(
            tenant_id=TENANT_ID, provider="whatsapp",
            processing_status="processed", attempts=1, payload={},
            created_at=now - timedelta(hours=3),
            updated_at=now - timedelta(hours=2),
        ))
        await self.session.commit()
        health = await get_jobs_health(self.session, now=now)
        self.assertEqual(health["status"], "degraded")
        self.assertGreaterEqual(
            health["last_successful_run_age_seconds"], 2 * 3600)

    async def test_health_recent_pending_is_still_healthy(self):
        now = datetime.now(UTC)
        self.session.add(WebhookEvent(
            tenant_id=TENANT_ID, provider="whatsapp",
            processing_status="pending", attempts=0, payload={},
            created_at=now - timedelta(seconds=60),
        ))
        await self.session.commit()
        health = await get_jobs_health(self.session, now=now)
        self.assertEqual(health["status"], "healthy")
        self.assertGreaterEqual(health["oldest_pending_age_seconds"], 55)
        self.assertLessEqual(health["oldest_pending_age_seconds"], 65)

    # -- health: auth ---------------------------------------------------

    async def test_health_route_requires_secret(self):
        with self.assertRaises(HTTPException) as ctx:
            await jobs_health(self._request(secret=None), self.session)
        self.assertEqual(ctx.exception.status_code, 401)
        with self.assertRaises(HTTPException) as ctx:
            await jobs_health(self._request(secret="wrong"), self.session)
        self.assertEqual(ctx.exception.status_code, 401)
        settings.jobs_run_secret = ""
        try:
            with self.assertRaises(HTTPException) as ctx:
                await jobs_health(self._request(), self.session)
            self.assertEqual(ctx.exception.status_code, 503)
        finally:
            settings.jobs_run_secret = "test-secret"

    async def test_health_route_returns_healthy_with_secret(self):
        health = await jobs_health(self._request(), self.session)
        self.assertEqual(health["status"], "healthy")

    # -- workflow file ---------------------------------------------------

    def test_github_workflow_calls_jobs_run(self):
        self.assertTrue(WORKFLOW.is_file(), f"missing {WORKFLOW}")
        text = WORKFLOW.read_text()
        self.assertIn("*/10 * * * *", text)
        self.assertIn("/api/jobs/run", text)
        self.assertIn("secrets.BACKEND_URL", text)
        self.assertIn("secrets.JOBS_RUN_SECRET", text)
        self.assertIn("workflow_dispatch", text)
        self.assertIn("jobs-cron", text)  # documents the live scheduler

    # -- worker-loop Railway service -----------------------------------

    def test_worker_loop_railway_config(self):
        # The long-running worker-loop service (Railway, same project
        # as the backend) runs off this config file: root directory
        # services/backend, config file railway-worker.json. It must
        # start the loop — not uvicorn — and restart on failure, so a
        # crashed loop comes back on its own instead of silently
        # stopping the drain.
        self.assertTrue(WORKER_CONFIG.is_file(), f"missing {WORKER_CONFIG}")
        config = json.loads(WORKER_CONFIG.read_text())
        self.assertEqual(config["build"]["builder"], "NIXPACKS")
        self.assertEqual(
            config["deploy"]["startCommand"],
            "python scripts/run_worker.py --loop",
        )
        self.assertEqual(config["deploy"]["restartPolicyType"], "ON_FAILURE")


if __name__ == "__main__":
    unittest.main()
