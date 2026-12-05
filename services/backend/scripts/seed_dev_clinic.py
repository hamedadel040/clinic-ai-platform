"""Seed a dev clinic (DEV ONLY — never run against a real tenant).

Creates the default dev tenant + a dental clinic with two services, one
doctor, working hours, one playbook and a few knowledge items, so the
agent chat endpoint answers instead of 404ing.

Usage (from the backend root):

    python scripts/seed_dev_clinic.py [--tenant-id <uuid>]
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.core.db import SessionLocal, init_db  # noqa: E402
from app.modules.ai.agents.clinic.models import (  # noqa: E402
    Clinic,
    ClinicKnowledgeItem,
    ClinicPlaybook,
    ClinicService,
    Doctor,
)
from app.modules.identity.models import Tenant, TenantUser, User  # noqa: E402

DEV_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
DEV_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


async def seed(tenant_id: uuid.UUID) -> None:
    await init_db()
    async with SessionLocal() as session:
        tenant = (
            await session.execute(select(Tenant).where(Tenant.id == tenant_id))
        ).scalar_one_or_none()
        if tenant is None:
            session.add(Tenant(id=tenant_id, name="Dev Clinic Tenant", lifecycle_state="active"))
            session.add(User(id=DEV_USER_ID, email="dev@example.invalid", is_active=True, auth_version=0))
            session.add(TenantUser(tenant_id=tenant_id, user_id=DEV_USER_ID, role_code="owner"))
            await session.flush()

        clinic = (
            await session.execute(select(Clinic).where(Clinic.tenant_id == tenant_id))
        ).scalar_one_or_none()
        if clinic is not None:
            print(f"clinic already exists for tenant {tenant_id} (id={clinic.id})")
            return

        clinic = Clinic(
            tenant_id=tenant_id,
            name="عيادة الابتسامة للأسنان",
            specialty="dental",
            timezone="Asia/Riyadh",
            currency="SAR",
            country="sa",
            dialect="saudi",
            response_language="ar",
            greeting="هلا فيك في عيادة الابتسامة للأسنان",
            persona_prompt="بنت سعودية اسمها نور، مهذبة وودودة ومختصرة، تتكلم باللهجة السعودية.",
            show_prices=True,
            handoff_enabled=True,
            deposit_policy=None,
            working_hours=[
                {"weekday": 5, "open": "09:00", "close": "21:00"},
                {"weekday": 6, "open": "09:00", "close": "21:00"},
                {"weekday": 0, "open": "09:00", "close": "21:00"},
                {"weekday": 1, "open": "09:00", "close": "21:00"},
                {"weekday": 2, "open": "09:00", "close": "21:00"},
                {"weekday": 3, "open": "09:00", "close": "21:00"},
            ],
            branches=[{"name": "الفرع الرئيسي", "address": "الرياض، حي العليا، طريق الملك فهد", "phone": "+966500000000"}],
            insurance=["التعاونية", "بوبا"],
            payment_methods=["كاش", "شبكة", "فيزا"],
            policies={
                "cancellation": "إلغاء أو تغيير المعاد مجاني قبل 24 ساعة من المعاد.",
                "no_show": "عدم الحضور من غير إلغاء بيتحسب معاد فايت.",
            },
        )
        session.add(clinic)
        await session.flush()

        doctor = Doctor(
            tenant_id=tenant_id,
            clinic_id=clinic.id,
            name="د. سارة أحمد",
            title="أخصائية تجميل الأسنان",
            specialty="تجميل الأسنان",
        )
        session.add(doctor)
        await session.flush()

        cleaning = ClinicService(
            tenant_id=tenant_id,
            clinic_id=clinic.id,
            name="تنظيف الأسنان",
            description="تنظيف وتلميع الأسنان وإزالة الجير.",
            price=200,
            duration_minutes=30,
            doctor_ids=[str(doctor.id)],
        )
        veneer = ClinicService(
            tenant_id=tenant_id,
            clinic_id=clinic.id,
            name="فينير الأسنان",
            description="قشور تجميلية للأسنان الأمامية.",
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
                steps=["الحشو الأبيض تقدر تاكل عليه بعد ساعة", "الحشو الفضي استنى 24 ساعة قبل الأكل عليه"],
                escalate_when="المريض بيشتكي من ألم شديد مستمر",
            )
        )
        session.add_all(
            [
                ClinicKnowledgeItem(
                    tenant_id=tenant_id,
                    clinic_id=clinic.id,
                    title="مواعيد العمل",
                    content="العيادة شغالة من السبت للخميس من 9 الصبح لـ 9 بالليل. الجمعة إجازة.",
                    source_type="policy",
                    source_ref="hours",
                    visibility="customer_facing",
                ),
                ClinicKnowledgeItem(
                    tenant_id=tenant_id,
                    clinic_id=clinic.id,
                    title="سياسة الإلغاء",
                    content="إلغاء أو تغيير المعاد مجاني قبل 24 ساعة من المعاد.",
                    source_type="policy",
                    source_ref="cancellation",
                    visibility="customer_facing",
                ),
            ]
        )
        await session.commit()
    print(f"seeded clinic for tenant {tenant_id}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed a dev clinic")
    parser.add_argument("--tenant-id", default=str(DEV_TENANT_ID))
    args = parser.parse_args()
    asyncio.run(seed(uuid.UUID(args.tenant_id)))


if __name__ == "__main__":
    main()
