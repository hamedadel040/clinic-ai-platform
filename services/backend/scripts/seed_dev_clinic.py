"""Seed a dev/demo clinic (DEV ONLY — never run against a real tenant).

Creates the default dev tenant + a realistic Gulf dental clinic so the
agent, the simulator and the dashboard look like a working clinic from
the first minute of a trial: three doctors, seven services with Gulf
prices, insurance, payment methods, Fusha policies and knowledge items.

Usage (from the backend root):

    python scripts/seed_dev_clinic.py [--tenant-id <uuid>] [--demo-day]

``--demo-day`` additionally seeds a believable clinic day (confirmed
appointments today/tomorrow with Gulf patient names and +966 numbers,
plus three WhatsApp conversations, one waiting for a human) so the
Appointments and Inbox pages are not empty in a trial or a demo video.
It is idempotent: rows carry a marker note and are skipped if present.

Ground truth kept stable for the nightly smoke eval: تنظيف الأسنان
200 SAR, فينير الأسنان 1500 SAR, hours Sat–Thu 09:00–21:00, Friday off.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.core.db import SessionLocal, init_db  # noqa: E402
from app.modules.ai.agents.clinic.models import (  # noqa: E402
    Appointment,
    Clinic,
    ClinicKnowledgeItem,
    ClinicPlaybook,
    ClinicService,
    Doctor,
)
from app.modules.conversations.models import Conversation, Message  # noqa: E402
from app.modules.customers.models import Customer, CustomerIdentity  # noqa: E402
from app.modules.identity.models import Tenant, TenantUser, User  # noqa: E402

DEV_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
DEV_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
DEMO_MARKER = "demo-day-seed"
RIYADH = ZoneInfo("Asia/Riyadh")

# Python weekday(): Monday=0 … Friday=4, Saturday=5, Sunday=6.
WORKING_HOURS = [
    {"weekday": day, "open": "09:00", "close": "21:00"}
    for day in (5, 6, 0, 1, 2, 3)
]


async def seed(tenant_id: uuid.UUID, *, demo_day: bool = False) -> None:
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
            if demo_day:
                await _seed_demo_day(session, tenant_id, clinic)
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
            working_hours=WORKING_HOURS,
            branches=[{
                "name": "الفرع الرئيسي",
                "address": "الرياض، حي العليا، طريق الملك فهد، بجوار برج المملكة",
                "phone": "+966112345678",
            }],
            insurance=["التعاونية", "بوبا العربية", "ميدغلف", "الراجحي تكافل"],
            payment_methods=["مدى", "فيزا", "ماستركارد", "Apple Pay", "تمارا", "تابي"],
            policies={
                "cancellation": "الإلغاء أو تغيير الموعد مجاني قبل ٢٤ ساعة من الموعد.",
                "no_show": "عدم الحضور دون إلغاء مسبق يُحتسب موعدًا فائتًا، وبعد مرتين يُطلب عربون للحجز.",
                "late": "نحتفظ بالموعد ١٥ دقيقة بعد وقته، وبعدها قد يُعاد جدولته حسب توفر الطبيب.",
            },
        )
        session.add(clinic)
        await session.flush()

        doctors = [
            Doctor(tenant_id=tenant_id, clinic_id=clinic.id, name="د. سارة أحمد",
                   title="أخصائية تجميل الأسنان", specialty="تجميل الأسنان"),
            Doctor(tenant_id=tenant_id, clinic_id=clinic.id, name="د. خالد المطيري",
                   title="استشاري زراعة الأسنان", specialty="زراعة الأسنان"),
            Doctor(tenant_id=tenant_id, clinic_id=clinic.id, name="د. ريم الشمري",
                   title="أخصائية تقويم الأسنان", specialty="تقويم الأسنان"),
        ]
        session.add_all(doctors)
        await session.flush()
        sara, khaled, reem = doctors

        def service(name, description, price, minutes, doctor, **kw):
            return ClinicService(
                tenant_id=tenant_id, clinic_id=clinic.id, name=name,
                description=description, price=price, duration_minutes=minutes,
                doctor_ids=[str(doctor.id)], **kw,
            )

        session.add_all([
            service("تنظيف الأسنان", "تنظيف وتلميع الأسنان وإزالة الجير.", 200, 30, sara),
            service("فينير الأسنان", "قشور تجميلية للأسنان الأمامية، السعر للسن الواحد.", 1500, 60, sara,
                    prep_instructions="يُفضّل تجنّب الأكل قبل الجلسة بساعتين."),
            service("تبييض الأسنان بالليزر", "تبييض فوري في جلسة واحدة مع حماية اللثة.", 900, 60, sara,
                    aftercare="تجنّب القهوة والشاي والمشروبات الملونة ٤٨ ساعة بعد الجلسة."),
            service("حشو تجميلي", "حشو أبيض بلون السن للأسنان الأمامية والخلفية.", 350, 45, sara),
            service("زراعة الأسنان", "زرعة سويسرية مع التاج، تشمل الكشف والأشعة ثلاثية الأبعاد.", 4500, 90, khaled,
                    prep_instructions="أحضر قائمة أدويتك الحالية، وأخبرنا إن كنت تتناول مميعات دم."),
            service("تقويم الأسنان المعدني", "تقويم ثابت، السعر يشمل التركيب والمتابعة الشهرية.", 6000, 60, reem),
            service("كشف واستشارة", "فحص شامل وخطة علاج مكتوبة، وتُخصم من أول إجراء.", 150, 30, sara),
        ])

        session.add_all([
            ClinicPlaybook(
                tenant_id=tenant_id, clinic_id=clinic.id,
                title="الأكل بعد الحشو",
                problem="المريض يسأل إن كان يستطيع الأكل بعد الحشو",
                steps=["الحشو التجميلي الأبيض يمكن الأكل عليه بعد ساعة",
                       "الحشو الفضي يُنتظر عليه ٢٤ ساعة قبل الأكل"],
                escalate_when="المريض يشتكي من ألم شديد مستمر",
            ),
            ClinicPlaybook(
                tenant_id=tenant_id, clinic_id=clinic.id,
                title="ألم بعد الزراعة",
                problem="المريض يشتكي من ألم أو تورّم بعد زراعة الأسنان",
                steps=["ألم خفيف وتورّم بسيط أول يومين أمر متوقع",
                       "كمادات باردة ومسكن عند الحاجة حسب وصف الطبيب"],
                escalate_when="حرارة، أو نزيف لا يتوقف، أو ألم يزداد بعد اليوم الثالث",
            ),
        ])
        session.add_all([
            ClinicKnowledgeItem(
                tenant_id=tenant_id, clinic_id=clinic.id, title="مواعيد العمل",
                content="العيادة تعمل من السبت إلى الخميس من التاسعة صباحًا حتى التاسعة مساءً. الجمعة إجازة.",
                source_type="policy", source_ref="hours", visibility="customer_facing",
            ),
            ClinicKnowledgeItem(
                tenant_id=tenant_id, clinic_id=clinic.id, title="سياسة الإلغاء",
                content="الإلغاء أو تغيير الموعد مجاني قبل ٢٤ ساعة من الموعد.",
                source_type="policy", source_ref="cancellation", visibility="customer_facing",
            ),
            ClinicKnowledgeItem(
                tenant_id=tenant_id, clinic_id=clinic.id, title="التأمين والدفع",
                content="نقبل التعاونية وبوبا العربية وميدغلف والراجحي تكافل. الدفع بمدى وفيزا وماستركارد وApple Pay، والتقسيط متاح عبر تمارا وتابي.",
                source_type="policy", source_ref="insurance", visibility="customer_facing",
            ),
            ClinicKnowledgeItem(
                tenant_id=tenant_id, clinic_id=clinic.id, title="الوصول والمواقف",
                content="العيادة في حي العليا على طريق الملك فهد بجوار برج المملكة، وتوجد مواقف مجانية خلف المبنى ومدخل مستقل لذوي الاحتياجات الخاصة.",
                source_type="policy", source_ref="parking", visibility="customer_facing",
            ),
        ])
        await session.commit()
        print(f"seeded clinic for tenant {tenant_id}")
        if demo_day:
            await _seed_demo_day(session, tenant_id, clinic)


def _next_working_days(count: int) -> list:
    """Today (if a working day) then the following working days, Riyadh."""
    day = datetime.now(RIYADH).date()
    days = []
    while len(days) < count:
        if day.weekday() != 4:  # Friday off
            days.append(day)
        day += timedelta(days=1)
    return days


async def _seed_demo_day(session, tenant_id: uuid.UUID, clinic: Clinic) -> None:
    existing = (
        await session.execute(
            select(Appointment).where(
                Appointment.tenant_id == tenant_id,
                Appointment.notes == DEMO_MARKER,
            )
        )
    ).scalars().first()
    if existing is not None:
        print("demo day already seeded; skipping")
        return

    doctors = (
        await session.execute(select(Doctor).where(Doctor.clinic_id == clinic.id))
    ).scalars().all()
    services = (
        await session.execute(
            select(ClinicService).where(ClinicService.clinic_id == clinic.id)
        )
    ).scalars().all()
    if not doctors or not services:
        print("no doctors/services yet; seed the clinic first")
        return
    by_name = {s.name: s for s in services}
    today, tomorrow = _next_working_days(2)

    # (day, hour, minute, patient, phone, service, doctor index)
    plan = [
        (today, 10, 0, "سارة العتيبي", "+966551234567", "تنظيف الأسنان", 0),
        (today, 11, 30, "محمد القحطاني", "+966509876543", "كشف واستشارة", 0),
        (today, 13, 0, "نورة الدوسري", "+966533456789", "تبييض الأسنان بالليزر", 0),
        (today, 16, 0, "عبدالله الحربي", "+966544567890", "زراعة الأسنان", 1 % len(doctors)),
        (tomorrow, 10, 30, "ريم العنزي", "+966566789012", "تقويم الأسنان المعدني", 2 % len(doctors)),
        (tomorrow, 12, 0, "فهد الشهري", "+966577890123", "فينير الأسنان", 0),
    ]
    for day, hour, minute, name, phone, service_name, doctor_idx in plan:
        svc = by_name.get(service_name) or services[0]
        doctor = doctors[doctor_idx]
        starts = datetime.combine(day, time(hour, minute), tzinfo=RIYADH)
        session.add(Appointment(
            tenant_id=tenant_id, clinic_id=clinic.id,
            patient_phone=phone, patient_name=name,
            doctor_id=doctor.id, doctor_name=doctor.name,
            service_id=svc.id, service_name=svc.name, price=svc.price,
            starts_at=starts,
            ends_at=starts + timedelta(minutes=svc.duration_minutes or 30),
            status="confirmed", source="agent", notes=DEMO_MARKER,
        ))

    threads = [
        ("سارة العتيبي", "+966551234567", "open", [
            ("inbound", "customer", "السلام عليكم، أبغى أحجز تنظيف أسنان بكرة"),
            ("outbound", "ai", "وعليكم السلام سارة، هلا فيك في عيادة الابتسامة للأسنان. تنظيف الأسنان بـ 200 ريال وياخذ نص ساعة تقريبًا. عندنا موعد بكرة الساعة 10 الصباح مع د. سارة أحمد، يناسبك؟"),
            ("inbound", "customer", "أيوه يناسبني، أكّديه لي"),
            ("outbound", "ai", "تم تأكيد حجزك بكرة الساعة 10 الصباح لتنظيف الأسنان مع د. سارة أحمد. بنرسل لك تذكير قبل الموعد، وإذا احتجت تغيّرينه كلمينا قبلها بيوم."),
        ]),
        ("محمد القحطاني", "+966509876543", "open", [
            ("inbound", "customer", "كم سعر زراعة السن الواحد عندكم؟"),
            ("outbound", "ai", "هلا محمد، زراعة الأسنان عندنا بـ 4500 ريال للسن الواحد، تشمل الزرعة السويسرية والتاج والكشف والأشعة ثلاثية الأبعاد، مع د. خالد المطيري. تحب أحجز لك كشف واستشارة أول؟"),
        ]),
        ("نورة الدوسري", "+966533456789", "waiting_human", [
            ("inbound", "customer", "أنا حجزت تبييض اليوم بس عندي حساسية من قبل، أقدر أكلم أحد من العيادة؟"),
            ("outbound", "ai", "أكيد نورة، حوّلت رسالتك لفريق العيادة وبيتواصلون معك قريب إن شاء الله."),
        ]),
    ]
    now = datetime.now(RIYADH)
    for name, phone, status, messages in threads:
        customer = Customer(tenant_id=tenant_id, name=name, phone=phone)
        session.add(customer)
        await session.flush()
        session.add(CustomerIdentity(
            tenant_id=tenant_id, customer_id=customer.id,
            channel="whatsapp", external_id=phone,
        ))
        conversation = Conversation(
            tenant_id=tenant_id, customer_id=customer.id, channel="whatsapp",
            status=status, last_message_at=now, last_customer_message_at=now,
            unread_count=1 if status == "waiting_human" else 0,
        )
        session.add(conversation)
        await session.flush()
        for direction, sender, body in messages:
            session.add(Message(
                tenant_id=tenant_id, conversation_id=conversation.id,
                direction=direction, sender_type=sender, body=body,
                channel="whatsapp", status="sent" if direction == "outbound" else "received",
            ))
    await session.commit()
    print(f"seeded demo day for tenant {tenant_id}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed a dev/demo clinic")
    parser.add_argument("--tenant-id", default=str(DEV_TENANT_ID))
    parser.add_argument("--demo-day", action="store_true",
                        help="also seed realistic appointments + conversations")
    args = parser.parse_args()
    asyncio.run(seed(uuid.UUID(args.tenant_id), demo_day=args.demo_day))


if __name__ == "__main__":
    main()
