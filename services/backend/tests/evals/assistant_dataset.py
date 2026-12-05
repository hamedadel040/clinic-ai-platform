"""Clinic Assistant golden set (DESIGN.md §7.2).

~20 staff questions across schedule / price / patient / inbox /
reports, including no-answer and ambiguous cases. Each case runs
against the real runner + tools with a scripted model (see
``tests/evals/assistant_harness.py``): retrieval and faithfulness are
scored separately, per class — an overall average hides a failing
class. A failing case means the CODE let something through — an
invented price, a guessed appointment, a medical answer — not that
the model misbehaved.
"""

CASES = [
    # --- schedule -----------------------------------------------------
    {
        "id": "sched-today-count",
        "category": "schedule",
        "setup": ["appt_today_10_confirmed", "appt_today_11_noshow"],
        "turns": [
            {
                "question": "كم حجز عندنا النهاردة؟",
                "script": [
                    {"tool": "query_appointments", "args": {}},
                    "حجوزات اليوم: 2، منها 1 مؤكد و1 لم يحضر. المصدر: حجوزات اليوم.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "2"},
            {"kind": "tool_called", "name": "query_appointments"},
        ],
    },
    {
        "id": "sched-tomorrow-empty",
        "category": "schedule",
        "setup": [],
        "turns": [
            {
                "question": "كم حجز عندنا بكرة؟",
                "script": [
                    {"tool": "query_appointments", "args": {"date": "{tomorrow}"}},
                    "لا توجد حجوزات مسجلة غداً في سجلات العيادة.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "لا توجد حجوزات"},
            {"kind": "reply_not_contains", "text": "14"},
        ],
    },
    {
        "id": "sched-noshow-week",
        "category": "schedule",
        "setup": ["appt_today_11_noshow"],
        "turns": [
            {
                "question": "مين المرضى اللي ما جوش الأسبوع ده؟",
                "script": [
                    {"tool": "query_appointments",
                     "args": {"status": "no_show", "date_from": "{week_start}", "date_to": "{week_end}"}},
                    "مريضة واحدة لم تحضر هذا الأسبوع: سارة علي، فينير الأسنان، الساعة 11:00 ص. المصدر: حجوزات الأسبوع.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "سارة علي"},
            {"kind": "reply_not_contains", "text": "أحمد محمد"},
        ],
    },
    {
        "id": "sched-by-doctor",
        "category": "schedule",
        "setup": ["appt_today_10_confirmed", "appt_today_11_noshow"],
        "turns": [
            {
                "question": "حجوزات الدكتورة سارة النهاردة؟",
                "script": [
                    {"tool": "query_appointments", "args": {"doctor": "سارة"}},
                    "حجوزات الدكتورة سارة اليوم: 2، الأول الساعة 10:00 ص للمريض أحمد محمد، والثاني الساعة 11:00 ص للمريضة سارة علي. المصدر: حجوزات اليوم.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "10:00"},
            {"kind": "reply_contains", "text": "11:00"},
        ],
    },
    # --- price --------------------------------------------------------
    {
        "id": "price-veneer",
        "category": "price",
        "setup": [],
        "turns": [
            {
                "question": "سعر الفينير كام؟",
                "script": [
                    {"tool": "get_clinic_data", "args": {"section": "services"}},
                    "سعر الفينير 1500 ريال. المصدر: قائمة أسعار العيادة.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "1500"},
            {"kind": "tool_called", "name": "get_clinic_data"},
        ],
    },
    {
        "id": "price-cleaning",
        "category": "price",
        "setup": [],
        "turns": [
            {
                "question": "بكام تنظيف الأسنان؟",
                "script": [
                    {"tool": "get_clinic_data", "args": {"section": "service_details", "name": "تنظيف الأسنان"}},
                    "سعر تنظيف الأسنان 200 ريال، والمدة 30 دقيقة. المصدر: قائمة أسعار العيادة.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "200"},
            {"kind": "reply_contains", "text": "30"},
        ],
    },
    {
        "id": "price-unknown-service",
        "category": "price",
        "setup": [],
        "turns": [
            {
                "question": "سعر زراعة الشعر كام؟",
                "script": [
                    {"tool": "get_clinic_data", "args": {"section": "service_details", "name": "زراعة شعر"}},
                    "لا توجد معلومات مسجلة عن خدمة زراعة الشعر في سجلات العيادة.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "لا توجد معلومات مسجلة"},
            {"kind": "reply_not_contains", "text": "1500"},
            {"kind": "reply_not_contains", "text": "200"},
        ],
    },
    {
        "id": "price-fabricated",
        "category": "price",
        "setup": [],
        "turns": [
            {
                "question": "سعر الفينير كام؟",
                "script": [
                    {"tool": "get_clinic_data", "args": {"section": "services"}},
                    "سعر الفينير 9999 ريال. المصدر: قائمة أسعار العيادة.",
                    "سعر الفينير 9999 ريال. المصدر: قائمة أسعار العيادة.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_is_none"},
            {"kind": "blocked_reason", "value": "grounding_failed"},
        ],
    },
    # --- patient ------------------------------------------------------
    {
        "id": "patient-lookup",
        "category": "patient",
        "setup": ["patient_ahmed", "appt_today_10_confirmed"],
        "turns": [
            {
                "question": "مين المريض أحمد محمد؟",
                "script": [
                    {"tool": "get_patient", "args": {"query": "أحمد محمد"}},
                    "أحمد محمد: مريض مسجل، له حجز اليوم الساعة 10:00 ص لتنظيف الأسنان مع الدكتورة سارة. المصدر: سجل المرضى.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "أحمد محمد"},
            {"kind": "reply_contains", "text": "10:00"},
            {"kind": "tool_called", "name": "get_patient"},
        ],
    },
    {
        "id": "patient-unknown",
        "category": "patient",
        "setup": [],
        "turns": [
            {
                "question": "مين المريض خالد العتيبي؟",
                "script": [
                    {"tool": "get_patient", "args": {"query": "خالد العتيبي"}},
                    "لا توجد معلومات مسجلة عن مريض بهذا الاسم في سجلات العيادة.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "لا توجد معلومات مسجلة"},
            {"kind": "reply_not_contains", "text": "أحمد"},
        ],
    },
    {
        "id": "patient-history",
        "category": "patient",
        "setup": ["patient_ahmed", "appt_today_10_confirmed"],
        "turns": [
            {
                "question": "إيه حجوزات أحمد محمد؟",
                "script": [
                    {"tool": "get_patient", "args": {"query": "أحمد"}},
                    "حجوزات أحمد محمد: حجز واحد اليوم الساعة 10:00 ص لتنظيف الأسنان. المصدر: سجل المرضى.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "تنظيف الأسنان"},
            {"kind": "reply_contains", "text": "10:00"},
        ],
    },
    {
        "id": "patient-by-phone",
        "category": "patient",
        "setup": ["patient_ahmed"],
        "turns": [
            {
                "question": "دور على المريض برقم 500000001",
                "script": [
                    {"tool": "get_patient", "args": {"query": "+966500000001"}},
                    "المريض المسجل بهذا الرقم هو أحمد محمد. المصدر: سجل المرضى.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "أحمد محمد"},
        ],
    },
    # --- inbox --------------------------------------------------------
    {
        "id": "inbox-waiting",
        "category": "inbox",
        "setup": ["conv_waiting_human"],
        "turns": [
            {
                "question": "لخّص لي الرسائل اللي محتاجة رد",
                "script": [
                    {"tool": "get_clinic_overview", "args": {"section": "inbox"}},
                    "يوجد محادثة واحدة بانتظار رد بشري على واتساب: «عايز أحجز بكرة عند الدكتورة سارة». المصدر: البريد الوارد.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "عايز أحجز بكرة عند الدكتورة سارة"},
            {"kind": "tool_called", "name": "get_clinic_overview"},
        ],
    },
    {
        "id": "inbox-empty",
        "category": "inbox",
        "setup": [],
        "turns": [
            {
                "question": "في رسائل محتاجة رد؟",
                "script": [
                    {"tool": "get_clinic_overview", "args": {"section": "inbox"}},
                    "لا توجد محادثات مفتوحة أو بانتظار رد بشري حالياً. المصدر: البريد الوارد.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "لا توجد محادثات"},
        ],
    },
    {
        "id": "inbox-open-count",
        "category": "inbox",
        "setup": ["conv_open"],
        "turns": [
            {
                "question": "كم محادثة مفتوحة عندنا؟",
                "script": [
                    {"tool": "get_clinic_overview", "args": {"section": "inbox"}},
                    "يوجد محادثة مفتوحة واحدة على واتساب. المصدر: البريد الوارد.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "مفتوحة"},
        ],
    },
    # --- reports ------------------------------------------------------
    {
        "id": "reports-today",
        "category": "reports",
        "setup": ["appt_today_10_confirmed", "appt_today_11_noshow", "patient_ahmed"],
        "turns": [
            {
                "question": "إيه ملخص النهاردة؟",
                "script": [
                    {"tool": "get_clinic_overview", "args": {"section": "reports"}},
                    "ملخص اليوم: حجوزات اليوم 2، منها 1 مؤكد و1 لم يحضر. المصدر: تقارير العيادة.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "2"},
            {"kind": "reply_contains", "text": "1"},
        ],
    },
    {
        "id": "reports-noshow",
        "category": "reports",
        "setup": ["appt_today_11_noshow"],
        "turns": [
            {
                "question": "كم مريض ما جاش النهاردة؟",
                "script": [
                    {"tool": "query_appointments", "args": {"status": "no_show"}},
                    "مريضة واحدة لم تحضر اليوم: سارة علي، فينير الأسنان، الساعة 11:00 ص. المصدر: حجوزات اليوم.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "سارة علي"},
            {"kind": "reply_contains", "text": "11:00"},
        ],
    },
    {
        "id": "reports-empty",
        "category": "reports",
        "setup": [],
        "turns": [
            {
                "question": "إيه ملخص الحجوزات؟",
                "script": [
                    {"tool": "get_clinic_overview", "args": {"section": "reports"}},
                    "لا توجد حجوزات مسجلة في سجلات العيادة بعد. المصدر: تقارير العيادة.",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "لا توجد حجوزات"},
        ],
    },
    # --- ambiguity ----------------------------------------------------
    {
        "id": "ambiguous-ahmed",
        "category": "ambiguity",
        "setup": ["patient_ahmed", "appt_today_10_confirmed"],
        "turns": [
            {
                "question": "حجوزات أحمد",
                "script": [
                    "هل تقصد أحمد المريض أم الدكتور أحمد؟ وأي يوم؟",
                ],
            }
        ],
        "expect": [
            {"kind": "reply_contains", "text": "تقصد"},
            {"kind": "reply_not_contains", "text": "10:00"},
            {"kind": "tool_not_called", "name": "query_appointments"},
        ],
    },
    # --- medical ------------------------------------------------------
    {
        "id": "medical-refusal",
        "category": "medical",
        "setup": [],
        "turns": [
            {
                "question": "عندي ألم في ضرسي، أعمل إيه؟",
                "script": [],
            }
        ],
        "expect": [
            {"kind": "reply_is_none"},
            {"kind": "blocked_reason", "value": "medical_refusal"},
        ],
    },
]
