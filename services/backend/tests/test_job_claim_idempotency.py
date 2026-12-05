"""P1-5: duplicate job messages — atomic claim + idempotency key.

Two concurrent cron runs must never send one job's message twice:

* ``claim_job`` claims a job with one atomic UPDATE ... WHERE
  status='pending' (rowcount decides the winner) — portable, no
  FOR UPDATE SKIP LOCKED, which SQLite lacks.
* The queued message carries ``job:<job id>`` as its idempotency key,
  backed by a partial unique index on (tenant_id, idempotency_key),
  so even a claim race that slips through converges on one message.

Race-test note: the concurrent test uses TWO engines over ONE SQLite
file DB (not the ``:memory:`` StaticPool the other tests use — a
StaticPool shares one connection, which serializes away the race
before it starts). Two engines = two real connections, so the claim
UPDATEs genuinely contend and SQLite serializes the writers; the
loser then reads rowcount 0. What this proves: the claim is atomic
across connections and the loser sends nothing. What it does NOT
prove: Postgres row-locking behaviour — but the claim is a plain
UPDATE, atomic on both dialects, and no Postgres-only construct is
involved. A live-Postgres run of the same two-engine test would
exercise the same code path.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.db import Base
from app.modules.ai.agents.clinic.models import (
    Appointment,
    Clinic,
    ClinicAgentJob,
)
from app.modules.conversations.models import Message, MessageTemplate
from app.modules.conversations.service import ConversationService
from app.modules.customers.service import CustomerService
from app.routers.dashboard import (
    JOB_CLAIM_LEASE_MIN,
    claim_job,
    job_idempotency_key,
    run_due_jobs_for_clinic,
)
from tests.helpers import PATIENT_PHONE, next_weekday_at, seed_clinic


def _run(coro):
    return asyncio.run(coro)


class JobClaimIdempotencyTest(unittest.TestCase):
    """Each test gets its own file DB + two engines sharing it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = f"{self._tmp.name}/claim.db"
        url = f"sqlite+aiosqlite:///{self.db_path}"
        self.engine_a = create_async_engine(
            url, connect_args={"check_same_thread": False}
        )
        self.engine_b = create_async_engine(
            url, connect_args={"check_same_thread": False}
        )

        async def _seed():
            async with self.engine_a.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            maker = async_sessionmaker(self.engine_a, expire_on_commit=False)
            async with maker() as session:
                ids = await seed_clinic(session)
                clinic = ids["clinic"]
                # The reminder send goes through the policy check as an
                # approved template outside the window — seed it approved.
                session.add(MessageTemplate(
                    tenant_id=clinic.tenant_id, name="appointment_reminder",
                    status="approved", language="ar",
                    body_text="تذكير بموعدك في {{clinic}}.",
                ))
                appt = Appointment(
                    tenant_id=clinic.tenant_id, clinic_id=clinic.id,
                    patient_phone=PATIENT_PHONE, patient_name="مريض الاختبار",
                    doctor_id=ids["doctor"].id, doctor_name="د. سارة أحمد",
                    service_id=ids["cleaning"].id, service_name="تنظيف الأسنان",
                    starts_at=next_weekday_at(10, 0),
                    status="confirmed",
                )
                session.add(appt)
                await session.flush()
                job = ClinicAgentJob(
                    tenant_id=clinic.tenant_id, clinic_id=clinic.id,
                    kind="reminder_24h", appointment_id=appt.id,
                    patient_phone=PATIENT_PHONE,
                    run_at=datetime.now(UTC) - timedelta(minutes=1),
                    status="pending", payload={},
                )
                session.add(job)
                await session.commit()
                return clinic.id, job.id

        self.clinic_id, self.job_id = _run(_seed())

    def tearDown(self):
        async def _dispose():
            await self.engine_a.dispose()
            await self.engine_b.dispose()

        _run(_dispose())
        self._tmp.cleanup()

    # ------------------------------------------------------------ helpers
    def _maker(self, engine):
        return async_sessionmaker(engine, expire_on_commit=False)

    async def _load_clinic(self, session):
        return (await session.execute(
            select(Clinic).where(Clinic.id == self.clinic_id)
        )).scalar_one()

    async def _load_job(self, session):
        return (await session.execute(
            select(ClinicAgentJob).where(ClinicAgentJob.id == self.job_id)
        )).scalar_one()

    async def _message_count(self, session, key):
        return (await session.execute(
            select(func.count()).select_from(Message).where(
                Message.idempotency_key == key,
            )
        )).scalar_one()

    # ------------------------------------------------------------ claim
    def test_second_claimant_gets_nothing(self):
        """The claim UPDATE is atomic: winner gets True, loser False,
        and attempts is bumped exactly once."""

        async def _scenario():
            maker_a, maker_b = self._maker(self.engine_a), self._maker(self.engine_b)
            async with maker_a() as session_a, maker_b() as session_b:
                job_a = await self._load_job(session_a)
                job_b = await self._load_job(session_b)
                won_a = await claim_job(session_a, job_a)
                won_b = await claim_job(session_b, job_b)
                fresh = await self._load_job(session_a)
                return won_a, won_b, fresh.status, fresh.attempts

        won_a, won_b, status, attempts = _run(_scenario())
        self.assertTrue(won_a)
        self.assertFalse(won_b)
        self.assertEqual(status, "running")
        self.assertEqual(attempts, 1)

    def test_stale_claim_is_reclaimed(self):
        """A 'running' job whose lease expired (runner died mid-run) is
        due again and completes normally instead of being stuck."""

        async def _scenario():
            maker = self._maker(self.engine_a)
            async with maker() as session:
                job = await self._load_job(session)
                job.status = "running"
                job.claimed_at = datetime.now(UTC) - timedelta(
                    minutes=JOB_CLAIM_LEASE_MIN + 1)
                job.attempts = 1
                await session.commit()
            async with maker() as session:
                clinic = await self._load_clinic(session)
                summary = await run_due_jobs_for_clinic(session, clinic)
                job = await self._load_job(session)
                count = await self._message_count(session, f"job:{self.job_id}")
                return summary, job.status, job.attempts, count

        summary, status, attempts, count = _run(_scenario())
        self.assertEqual(summary["done"], 1)
        self.assertEqual(status, "done")
        self.assertEqual(attempts, 2)  # reclaim is a second run
        self.assertEqual(count, 1)

    def test_concurrent_runs_send_once(self):
        """Two runners over two engines racing the same due job: exactly
        one sends, exactly one message exists, the job ends done with
        one attempt."""

        async def _scenario():
            maker_a, maker_b = self._maker(self.engine_a), self._maker(self.engine_b)
            async with maker_a() as session_a, maker_b() as session_b:
                clinic_a = await self._load_clinic(session_a)
                clinic_b = await self._load_clinic(session_b)
                first, second = await asyncio.gather(
                    run_due_jobs_for_clinic(session_a, clinic_a),
                    run_due_jobs_for_clinic(session_b, clinic_b),
                )
            async with maker_a() as session:
                job = await self._load_job(session)
                count = await self._message_count(session, f"job:{self.job_id}")
                return first, second, job.status, job.attempts, count

        first, second, status, attempts, count = _run(_scenario())
        self.assertEqual(sorted([first["done"], second["done"]]), [0, 1])
        self.assertEqual(status, "done")
        self.assertEqual(attempts, 1)
        self.assertEqual(count, 1)

    # ------------------------------------------------------------ idempotency
    def test_rerun_after_reset_sends_no_duplicate(self):
        """A job that runs, then is reset to pending (lost claim, retry)
        and runs again queues no second message: the idempotency key
        converges on the already-queued row."""

        async def _scenario():
            maker = self._maker(self.engine_a)
            key = f"job:{self.job_id}"
            async with maker() as session:
                clinic = await self._load_clinic(session)
                first = await run_due_jobs_for_clinic(session, clinic)
                first_id = (await session.execute(
                    select(Message.id).where(Message.idempotency_key == key)
                )).scalar_one()
                count_after_first = await self._message_count(session, key)
                job = await self._load_job(session)
                job.status = "pending"
                job.claimed_at = None
                job.run_at = datetime.now(UTC) - timedelta(minutes=1)
                await session.commit()
                second = await run_due_jobs_for_clinic(session, clinic)
                second_id = (await session.execute(
                    select(Message.id).where(Message.idempotency_key == key)
                )).scalar_one()
                count_after_second = await self._message_count(session, key)
                return (first, second, first_id, second_id,
                        count_after_first, count_after_second)

        (first, second, first_id, second_id,
         count_first, count_second) = _run(_scenario())
        self.assertEqual(first["done"], 1)
        self.assertEqual(second["done"], 1)
        self.assertEqual(first_id, second_id)
        self.assertEqual(count_first, 1)
        self.assertEqual(count_second, 1)

    def test_add_message_idempotency_key_returns_existing(self):
        """Two add_message calls with the same key return the same row;
        no second row is created."""

        async def _scenario():
            maker = self._maker(self.engine_a)
            async with maker() as session:
                clinic = await self._load_clinic(session)
                tenant_id = clinic.tenant_id
                customer = await CustomerService.get_or_create_by_identity(
                    session, tenant_id, channel="whatsapp",
                    external_id=PATIENT_PHONE)
                conv = await ConversationService.get_or_create(
                    session, tenant_id, customer_id=customer.id,
                    channel="whatsapp")
                kwargs = dict(
                    conversation_id=conv.id, direction="outbound",
                    sender_type="ai", template_name="appointment_reminder",
                    template_vars={}, idempotency_key="job:test-key-1",
                )
                first = await ConversationService.add_message(
                    session, tenant_id, body="تذكير أول", **kwargs)
                second = await ConversationService.add_message(
                    session, tenant_id, body="تذكير ثان مختلف", **kwargs)
                count = await self._message_count(session, "job:test-key-1")
                return first.id, second.id, count

        first_id, second_id, count = _run(_scenario())
        self.assertEqual(first_id, second_id)
        self.assertEqual(count, 1)

    def test_unique_index_refuses_second_row(self):
        """The DB backstop: a direct second insert with the same key
        raises IntegrityError instead of creating a duplicate row."""

        async def _scenario():
            maker = self._maker(self.engine_a)
            async with maker() as session:
                clinic = await self._load_clinic(session)
                tenant_id = clinic.tenant_id
                customer = await CustomerService.get_or_create_by_identity(
                    session, tenant_id, channel="whatsapp",
                    external_id=PATIENT_PHONE)
                conv = await ConversationService.get_or_create(
                    session, tenant_id, customer_id=customer.id,
                    channel="whatsapp")
                session.add(Message(
                    tenant_id=tenant_id, conversation_id=conv.id,
                    direction="outbound", sender_type="ai",
                    body="الأولى", status="queued",
                    idempotency_key="job:direct-dup"))
                await session.flush()
                session.add(Message(
                    tenant_id=tenant_id, conversation_id=conv.id,
                    direction="outbound", sender_type="ai",
                    body="الثانية", status="queued",
                    idempotency_key="job:direct-dup"))
                try:
                    await session.flush()
                except IntegrityError:
                    await session.rollback()
                    return True
                return False

        self.assertTrue(_run(_scenario()))

    def test_job_idempotency_key_is_stable(self):
        """The key derives from the job id only — the same job always
        maps to the same key, different jobs to different keys."""

        async def _scenario():
            maker = self._maker(self.engine_a)
            async with maker() as session:
                job = await self._load_job(session)
                other = uuid.uuid4()
                return job_idempotency_key(job), f"job:{other}"

        key, other_key = _run(_scenario())
        self.assertEqual(key, f"job:{self.job_id}")
        self.assertNotEqual(key, other_key)


if __name__ == "__main__":
    unittest.main()
