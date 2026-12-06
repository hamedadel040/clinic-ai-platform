"""Shared test helpers: in-memory SQLite engine + seeded clinic data.

Every test builds its own isolated database (StaticPool over ``:memory:``)
and passes sessions explicitly — the tests never touch the global
``SessionLocal`` / ``var/clinic.db``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.db import Base

# Import model modules so every table registers on Base.metadata.
import app.core.audit  # noqa: F401
import app.core.consent  # noqa: F401
import app.core.events.writer  # noqa: F401
import app.modules.ai.agents.clinic.models  # noqa: F401
import app.modules.ai.handover  # noqa: F401
import app.modules.conversations.models  # noqa: F401
import app.modules.customers.models  # noqa: F401
import app.modules.identity.models  # noqa: F401
import app.modules.operations.models  # noqa: F401
import app.modules.platform.models  # noqa: F401
from app.modules.ai.agents.clinic.models import (  # noqa: E402
    Clinic,
    ClinicKnowledgeItem,
    ClinicPlaybook,
    ClinicService,
    Doctor,
)

TENANT_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
CONVERSATION_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
AGENT_ID = uuid.UUID("33333333-3333-3333-3333-333333333333")
PATIENT_PHONE = "+966500000001"


async def make_session() -> AsyncSession:
    """A fresh in-memory session with all tables created."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    return maker()


async def seed_clinic(session: AsyncSession, *, tenant_id: uuid.UUID = TENANT_ID) -> dict:
    """One clinic + doctor + two services + playbook + knowledge. Returns ids."""
    clinic = Clinic(
        tenant_id=tenant_id,
        name="عيادة الاختبار",
        specialty="dental",
        timezone="Asia/Riyadh",
        currency="SAR",
        dialect="gulf",
        response_language="ar",
        show_prices=True,
        handoff_enabled=True,
        deposit_policy=None,
        working_hours=[
            {"weekday": day, "open": "09:00", "close": "17:00"} for day in range(0, 6)
        ],
        branches=[{"name": "الفرع الرئيسي", "address": "الرياض"}],
        insurance=["التعاونية"],
        payment_methods=["كاش"],
        policies={"cancellation": "الإلغاء مجاني قبل 24 ساعة."},
    )
    session.add(clinic)
    await session.flush()

    doctor = Doctor(
        tenant_id=tenant_id,
        clinic_id=clinic.id,
        name="د. سارة أحمد",
        title="أخصائية",
        specialty="تجميل الأسنان",
    )
    session.add(doctor)
    await session.flush()

    cleaning = ClinicService(
        tenant_id=tenant_id,
        clinic_id=clinic.id,
        name="تنظيف الأسنان",
        description="تنظيف وتلميع وإزالة الجير",
        price=200,
        duration_minutes=30,
        doctor_ids=[str(doctor.id)],
    )
    veneer = ClinicService(
        tenant_id=tenant_id,
        clinic_id=clinic.id,
        name="فينير الأسنان",
        description="قشور تجميلية",
        price=1500,
        duration_minutes=60,
        prep_instructions="ممنوع الأكل قبل الجلسة بساعتين.",
        doctor_ids=[str(doctor.id)],
    )
    session.add_all([cleaning, veneer])

    session.add(
        ClinicPlaybook(
            tenant_id=tenant_id,
            clinic_id=clinic.id,
            title="أكل بعد الحشو",
            problem="المريض بيسأل يقدر ياكل بعد الحشو ولا لأ",
            steps=["الحشو الأبيض تقدر تاكل عليه بعد ساعة"],
            escalate_when="ألم شديد مستمر",
        )
    )
    session.add(
        ClinicKnowledgeItem(
            tenant_id=tenant_id,
            clinic_id=clinic.id,
            title="سياسة الإلغاء",
            content="الإلغاء مجاني قبل 24 ساعة من المعاد.",
            source_type="policy",
            source_ref="cancellation",
            visibility="customer_facing",
        )
    )
    await session.commit()
    return {
        "clinic": clinic,
        "doctor": doctor,
        "cleaning": cleaning,
        "veneer": veneer,
    }


def next_weekday_at(hour: int = 10, minute: int = 0) -> datetime:
    """A future datetime on a working day (Mon-Sat) in Asia/Riyadh.

    Always at least 24h out: "tomorrow 10:00" is under 24h away once
    the suite runs after 10:00 Riyadh (07:00 UTC), and then
    reminder_24h is never scheduled (correct production behaviour) —
    so tests asserting a 24h reminder would fail half the day.
    """
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Asia/Riyadh")
    now = datetime.now(tz)
    day = now + timedelta(days=1)
    while day.weekday() == 6:  # Friday is closed in the seed data
        day += timedelta(days=1)
    candidate = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
    while candidate - now < timedelta(hours=24):
        candidate += timedelta(days=1)
        while candidate.weekday() == 6:  # Friday is closed in the seed data
            candidate += timedelta(days=1)
    return candidate
