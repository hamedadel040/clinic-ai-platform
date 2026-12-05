// كتالوج الموديولات والباقات ومصادر البيانات — مصدر واحد للحقيقة (frontend + backend).
// الـ module غير المفعّل = مش موجود: البرومبت والأدوات والمهام بتتبني من القايمة دي بس.

export const MODULES = [
  {
    id: "booking_link",
    label: "رابط الحجز",
    icon: "Link2",
    pitch: "يجمع طلب الحجز أو يبعت لينك الفورم ويأكد الاستلام.",
    requires: [],
    capabilities: [],
    templates: false,
    fallback: "أساسي في كل باقة",
    core: true,
  },
  {
    id: "live_booking",
    label: "الحجز الحي",
    icon: "CalendarClock",
    pitch: "يعرض المواعيد الفاضية الحقيقية ويحجز من غير تعارض.",
    requires: [],
    capabilities: ["appointments.query_by_date", "appointments.create"],
    templates: false,
    fallback: "يرجع لرابط الحجز",
  },
  {
    id: "self_service",
    label: "الخدمة الذاتية",
    icon: "UserCog",
    pitch: "تأكيد وإلغاء وتغيير الميعاد من الشات من غير موظف.",
    requires: ["live_booking"],
    capabilities: ["appointments.update"],
    templates: false,
    fallback: "تحويل لموظف",
  },
  {
    id: "reminders",
    label: "التذكيرات",
    icon: "BellRing",
    pitch: "تذكير قبل الميعاد بـ ٢٤ ساعة وساعتين بقوالب معتمدة.",
    requires: ["live_booking"],
    capabilities: ["appointments.query_by_date"],
    templates: true,
    fallback: "مفيش تذكير والبوت ما يوعدش بيه",
  },
  {
    id: "waitlist",
    label: "قائمة الانتظار",
    icon: "ListOrdered",
    pitch: "يملّي الميعاد الملغي بأول واحد في القائمة تلقائيًا.",
    requires: ["live_booking", "self_service"],
    capabilities: ["appointments.query_by_date"],
    templates: true,
    fallback: "الميعاد الملغي يفضل فاضي",
  },
  {
    id: "recall",
    label: "استرجاع المرضى",
    icon: "Repeat2",
    pitch: "رسائل للمرضى اللي غابوا من زمان يرجّعهم للعيادة.",
    requires: [],
    capabilities: ["patients.read"],
    templates: true,
    fallback: "مفيش رسائل استرجاع",
  },
  {
    id: "multi_doctor",
    label: "أطباء متعددين",
    icon: "Stethoscope",
    pitch: "كالندر لكل دكتور وفرع، والبوت يسأل عن الدكتور.",
    requires: ["live_booking"],
    capabilities: ["doctors.multi"],
    templates: false,
    fallback: "دكتور واحد",
  },
  {
    id: "treatment_plans",
    label: "خطط العلاج",
    icon: "ClipboardList",
    pitch: "متابعة جلسات وخطة كل مريض بعد الزيارة.",
    requires: ["live_booking"],
    capabilities: ["patients.write"],
    templates: true,
    fallback: "مفيش متابعة خطط",
  },
  {
    id: "reviews",
    label: "التقييمات",
    icon: "Star",
    pitch: "طلب تقييم جوجل بعد الزيارة بساعات.",
    requires: ["live_booking"],
    capabilities: ["appointments.query_by_date"],
    templates: true,
    fallback: "مفيش طلب تقييم",
  },
  {
    id: "reports",
    label: "التقارير",
    icon: "BarChart3",
    pitch: "حجوزات ونسبة نو-شو ومصدر الحجز لكل عيادة.",
    requires: ["live_booking"],
    capabilities: ["appointments.query_by_date"],
    templates: false,
    fallback: "مفيش تقارير",
  },
  {
    id: "full_dashboard",
    label: "اللوحة الكاملة",
    icon: "LayoutDashboard",
    pitch: "إنبوكس ومواعيد وإعدادات في واجهة واحدة للعيادة.",
    requires: [],
    capabilities: [],
    templates: false,
    fallback: "الشيت أو الكالندر كلوحة متابعة",
  },
  {
    id: "instagram_channel",
    label: "إنستجرام وماسنجر",
    icon: "Instagram",
    pitch: "نفس الإنبوكس على إنستجرام وماسنجر مع واتساب.",
    requires: [],
    capabilities: [],
    templates: true,
    fallback: "واتساب بس",
  },
];

export const MODULE_MAP = Object.fromEntries(MODULES.map((m) => [m.id, m]));

export const PACKAGES = [
  {
    id: "starter",
    label: "Starter",
    price: 400,
    sar: 1500,
    tagline: "للعيادة اللي عايزة تبدأ من غير مخاطرة",
    modules: ["booking_link"],
  },
  {
    id: "standard",
    label: "Standard",
    price: 750,
    sar: 2800,
    tagline: "الأكثر طلبًا: حجز حي وخدمة ذاتية وتذكيرات",
    modules: ["booking_link", "live_booking", "self_service", "reminders", "waitlist", "recall", "reports"],
    highlight: true,
  },
  {
    id: "premium",
    label: "Premium",
    price: 1200,
    sar: 4500,
    tagline: "عيادات متعددة الأطباء وخطط علاج وتقييمات",
    modules: [
      "booking_link",
      "live_booking",
      "self_service",
      "reminders",
      "waitlist",
      "recall",
      "reports",
      "multi_doctor",
      "treatment_plans",
      "reviews",
      "instagram_channel",
    ],
  },
];

export const PACKAGE_MAP = Object.fromEntries(PACKAGES.map((p) => [p.id, p]));

export const ADAPTERS = [
  {
    id: "embedded",
    label: "قاعدة البيانات المدمجة",
    note: "حجز ذري (atomic) — أسرع وأأمن خيار",
    atomic: true,
    capabilities: [
      "services.read",
      "doctors.read",
      "doctors.multi",
      "appointments.query_by_date",
      "appointments.create",
      "appointments.update",
      "appointments.atomic",
      "patients.read",
      "patients.write",
    ],
  },
];
// Google Sheets was removed as a data-source choice in Phase 2
// (2026-12-05): the backend has no Sheets endpoint — `storage_adapter:
// google_sheets` is stored but inert (see API-CONTRACT.md §Gaps 5 and
// the removal doc §5). The only adapter the dashboard offers is
// `embedded`. A clinic whose stored adapter is still `google_sheets`
// (from the old platform) sees a notice on the data settings page
// asking it to switch to the embedded database.

export const ADAPTER_MAP = Object.fromEntries(ADAPTERS.map((a) => [a.id, a]));

export const FLOW_STEPS = [
  { title: "الويبهوك", text: "رسالة واتساب توصل للجارِد، التحقق من التوقيع ومنع التكرار بـ message id." },
  { title: "المحادثة", text: "الحفظ في المتجر، ولو الموظف رد بنفسه البوت يسكت (bot_paused)." },
  { title: "النية والسياسات", text: "تصنيف الطلب وفحص سياسة «لا نصيحة طبية» وحدود المصروفات." },
  { title: "الأدوات", text: "تنفيذ أدوات الموديولات المفعّلة بس — أي أداة خارج الـ registry مرفوضة." },
  { title: "الصياغة", text: "الموديل يصيغ الرد من نتايج الأدوات المؤكدة، مش من تخمين." },
  { title: "المراجعة والإرسال", text: "رفض أي وعد بميزة مش مفعّلة، وبعدين إرسال وحفظ وإطلاق message.sent." },
];

export const DEFAULT_CLINIC = {
  timezone: "Asia/Riyadh",
  currency: "SAR",
  languages: ["ar-gulf", "en"],
  storage_adapter: "embedded",
  calendar_adapter: "none",
  channels: ["whatsapp_cloud"],
  plan: "standard",
  agent_persona: "استقبال ودود ومختصر بلهجة خليجية مهذبة",
  limits: { max_bot_msgs_per_conversation_per_day: 40, llm_daily_budget_usd: 3 },
};

export function packageModules(planId) {
  return PACKAGE_MAP[planId]?.modules ?? PACKAGE_MAP.starter.modules;
}

export function missingCapabilities(moduleIds, adapterId) {
  const adapter = ADAPTER_MAP[adapterId] || ADAPTER_MAP.embedded;
  const have = new Set(adapter.capabilities);
  return (moduleIds || [])
    .map((id) => MODULE_MAP[id])
    .filter(Boolean)
    .map((m) => ({ module: m.label, missing: (m.capabilities || []).filter((c) => !have.has(c)) }))
    .filter((row) => row.missing.length > 0);
}

export function topologicalOrder(moduleIds) {
  const enabled = new Set(moduleIds || []);
  const visited = new Set();
  const out = [];
  const visit = (id) => {
    if (!id || visited.has(id) || !enabled.has(id)) return;
    visited.add(id);
    const m = MODULE_MAP[id];
    (m?.requires || []).forEach(visit);
    out.push(id);
  };
  enabled.forEach(visit);
  return out;
}

export const STATUS_LABELS = {
  requested: "طلب جديد",
  confirmed: "مؤكد",
  cancelled: "ملغي",
  completed: "تمت الزيارة",
  no_show: "لم يحضر",
};

export const APPOINTMENT_SOURCES = { bot: "البوت", staff: "موظف", form: "فورم" };

export const STATUS_LABELS_EN = {
  requested: "Requested",
  confirmed: "Confirmed",
  cancelled: "Cancelled",
  completed: "Completed",
  no_show: "No-show",
};

export const MODULE_LABELS_EN = {
  booking_link: "Booking link",
  live_booking: "Live booking",
  self_service: "Self-service",
  reminders: "Reminders",
  waitlist: "Waitlist",
  recall: "Patient recall",
  multi_doctor: "Multiple doctors",
  treatment_plans: "Treatment plans",
  reviews: "Reviews",
  reports: "Reports",
  full_dashboard: "Full dashboard",
  instagram_channel: "Instagram & Messenger",
};