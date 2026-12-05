import { createServerFn } from "@tanstack/react-start";
import { requireUser } from "@/lib/auth-middleware";
import { DEFAULT_CLINIC, MODULE_MAP, missingCapabilities, packageModules } from "@/lib/catalog";
import { asArray, getStaffLink, isAdmin, logAudit, requireClinic, staffRoleOf } from "@/lib/server/util.server";

const DEFAULT_HOURS = [0, 1, 2, 3, 4].map((day) => ({ day, open: "09:00", close: "17:00" }));

// الحقول اللي الواجهة محتاجاها فعلًا — whatsapp_token مش من ضمنها أبدًا (P0-6):
// التوكن يعيش في أسرار Base44 باسم WHATSAPP_ACCESS_TOKEN ويُقرأ عبر secrets.get
// في كود السيرفر فقط، ولا يُرجَع للمتصفح ولا يُخزَّن على سجل العيادة.
const PUBLIC_CLINIC_FIELDS = [
  "id",
  "name",
  "slug",
  "group_name",
  "size",
  "specialty",
  "timezone",
  "currency",
  "languages",
  "channels",
  "plan",
  "modules",
  "module_settings",
  "limits",
  "agent_persona",
  "services",
  "doctors",
  "branches",
  "working_hours",
  "faq",
  "whatsapp_phone_number_id",
  "whatsapp_display",
  "booking_link_url",
  "review_link",
  "retention_days",
  "status",
  "storage_adapter",
  "sheet_id",
  "calendar_adapter",
  "created_date",
  "updated_date",
];

function publicClinic(clinic) {
  if (!clinic) return null;
  const out = {};
  for (const key of PUBLIC_CLINIC_FIELDS) if (key in clinic) out[key] = clinic[key];
  return out;
}

const SEED_SERVICES = {
  dental: [
    { id: "svc-clean", name: "تنظيف وتلميع", price: 250 },
    { id: "svc-fill", name: "حشو تجميلي", price: 350 },
    { id: "svc-implant", name: "استشارة زراعة", price: 150 },
  ],
  derma: [
    { id: "svc-consult", name: "استشارة جلدية", price: 200 },
    { id: "svc-laser", name: "جلسة ليزر", price: 600 },
    { id: "svc-peel", name: "تقشير كيميائي", price: 450 },
  ],
};

const SEED_DOCTORS = {
  dental: [{ id: "doc-1", name: "د. شيرين العتيبي", title: "أسنان وتجميل الأسنان" }],
  derma: [{ id: "doc-1", name: "د. لمى الحربي", title: "جلدية وتجميل" }],
};

export const getSessionContext = createServerFn({ method: "GET" })
  .middleware([requireUser])
  .handler(async ({ context }) => {
    const base44 = context.getBase44();
    const sr = base44.asServiceRole;
    const user = context.user;
    const admin = isAdmin(user);

    // ربط الموظف بالعيادة بيتخزن في سجل Staff (مش على حساب المستخدم)
    const staffRow = admin ? null : await getStaffLink(base44, user);
    const clinicId = staffRow?.clinic_id || user.clinic_id || null;
    const staffRole = staffRow?.staff_role || user.staff_role || null;

    let clinics = [];
    if (admin) {
      clinics = asArray(await sr.entities.Clinic.list({ sort: "-created_date", limit: 50 })).map(
        publicClinic,
      );
    } else if (clinicId) {
      const clinic = await sr.entities.Clinic.get(clinicId).catch(() => null);
      if (clinic) clinics = [publicClinic(clinic)];
    }

    return {
      user: {
        id: user.id,
        email: user.email,
        full_name: user.full_name || user.email,
        role: user.role,
        clinic_id: clinicId,
        staff_role: staffRole,
      },
      isAdmin: admin,
      canManage: admin || staffRole === "manager",
      clinics,
    };
  });

export const updateClinic = createServerFn({ method: "POST" })
  .middleware([requireUser])
  .handler(async ({ data, context }) => {
    const base44 = context.getBase44();
    const user = context.user;
    const clinic = await requireClinic(base44, user, data.clinicId);
    if (!isAdmin(user) && (await staffRoleOf(base44, user)) !== "manager") {
      throw new Error("تعديل الإعدادات من صلاحية مدير العيادة.");
    }

    const allowed = [
      "name",
      "group_name",
      "specialty",
      "size",
      "timezone",
      "currency",
      "agent_persona",
      "services",
      "doctors",
      "branches",
      "working_hours",
      "faq",
      "whatsapp_phone_number_id",
      // whatsapp_token مقصود استبعاده: التوكن لا يُخزَّن على سجل العيادة أبدًا (P0-6).
      "whatsapp_display",
      "booking_link_url",
      "review_link",
      "status",
      "limits",
      "retention_days",
      "module_settings",
      "channels",
      "storage_adapter",
      "sheet_id",
    ];
    const patch = {};
    for (const key of allowed) {
      if (data.patch && key in data.patch) patch[key] = data.patch[key];
    }
    const updated = await base44.asServiceRole.entities.Clinic.update(clinic.id, patch);
    await logAudit(base44, {
      clinic_id: clinic.id,
      actor: user.email,
      action: "clinic.updated",
      target: clinic.id,
      details: Object.keys(patch).join(", "),
    });
    return updated;
  });

export const saveModules = createServerFn({ method: "POST" })
  .middleware([requireUser])
  .handler(async ({ data, context }) => {
    const base44 = context.getBase44();
    const user = context.user;
    const clinic = await requireClinic(base44, user, data.clinicId);
    if (!isAdmin(user)) throw new Error("تفعيل الموديولات من صلاحية مدير المنصة.");

    const modules = Array.from(new Set(data.modules || []));
    const adapterId = data.storageAdapter || clinic.storage_adapter || "embedded";

    const refused = missingCapabilities(modules, adapterId);
    for (const id of modules) {
      const manifest = MODULE_MAP[id];
      if (!manifest) continue;
      const missingDeps = (manifest.requires || []).filter((dep) => !modules.includes(dep));
      if (missingDeps.length) refused.push({ module: manifest.label, missing: missingDeps.map((d) => `يعتمد على ${MODULE_MAP[d]?.label || d}`) });
    }

    if (refused.length) return { ok: false, refused };

    const updated = await base44.asServiceRole.entities.Clinic.update(clinic.id, {
      modules,
      storage_adapter: adapterId,
      plan: data.plan || clinic.plan,
      status: "active",
    });
    await logAudit(base44, {
      clinic_id: clinic.id,
      actor: user.email,
      action: "modules.updated",
      target: clinic.id,
      details: modules.join(", "),
    });
    return { ok: true, clinic: updated };
  });

export const createClinic = createServerFn({ method: "POST" })
  .middleware([requireUser])
  .handler(async ({ data, context }) => {
    const base44 = context.getBase44();
    const user = context.user;
    if (!isAdmin(user)) throw new Error("إنشاء العيادات من صلاحية مدير المنصة.");

    const specialty = data.specialty === "derma" ? "derma" : "dental";
    const size = ["solo", "center", "group"].includes(data.size) ? data.size : "solo";
    const plan = ["starter", "standard", "premium"].includes(data.plan) ? data.plan : "standard";

    const clinic = await base44.asServiceRole.entities.Clinic.create({
      name: data.name,
      slug: String(data.name || "clinic").replace(/\s+/g, "-").toLowerCase().slice(0, 40),
      group_name: data.groupName || null,
      specialty,
      size,
      plan,
      modules: packageModules(plan),
      storage_adapter: data.storageAdapter || "embedded",
      channels: ["whatsapp_cloud"],
      timezone: DEFAULT_CLINIC.timezone,
      currency: DEFAULT_CLINIC.currency,
      languages: DEFAULT_CLINIC.languages,
      agent_persona: DEFAULT_CLINIC.agent_persona,
      limits: DEFAULT_CLINIC.limits,
      retention_days: 30,
      services: SEED_SERVICES[specialty],
      doctors: SEED_DOCTORS[specialty],
      branches: size === "group" ? [{ id: "br-1", name: "الفرع الرئيسي" }] : [],
      working_hours: DEFAULT_HOURS,
      faq: [
        { q: "هل في مواعيد مسائية؟", a: "المواعيد المتاحة بتظهر في المحادثة حسب جدول العيادة." },
        { q: "هل التأمين مقبول؟", a: "الفريق يوضح لك تفاصيل التأمين قبل تأكيد الموعد." },
      ],
      module_settings: { live_booking: { slot_minutes: 30 }, reminders: { offsets_hours: [24, 2] } },
      status: "active",
    });

    await logAudit(base44, {
      clinic_id: clinic.id,
      actor: user.email,
      action: "clinic.created",
      target: clinic.id,
      details: `${clinic.name} · ${plan}`,
    });
    return clinic;
  });

export const assignStaff = createServerFn({ method: "POST" })
  .middleware([requireUser])
  .handler(async ({ data, context }) => {
    const base44 = context.getBase44();
    if (!isAdmin(context.user)) throw new Error("ربط الموظفين من صلاحية مدير المنصة.");
    const sr = base44.asServiceRole;

    const email = String(data.email || "").trim().toLowerCase();
    if (!email || !data.clinicId) return { ok: false, message: "اختار الإيميل والعيادة." };

    const users = asArray(await sr.entities.User.filter({ email }, { limit: 1 }));
    const target = users[0];
    if (!target) return { ok: false, message: "مفيش حساب مسجّل بالإيميل ده — ابعت له دعوة الأول." };

    const staffRole = data.staffRole || "reception";
    const existing = asArray(await sr.entities.Staff.filter({ email }, { limit: 1 }))[0];
    if (existing) {
      await sr.entities.Staff.update(existing.id, {
        clinic_id: data.clinicId,
        staff_role: staffRole,
        name: target.full_name || existing.name || null,
        active: true,
      });
    } else {
      await sr.entities.Staff.create({
        clinic_id: data.clinicId,
        email,
        name: target.full_name || null,
        staff_role: staffRole,
        active: true,
      });
    }
    await logAudit(base44, {
      clinic_id: data.clinicId,
      actor: context.user.email,
      action: "staff.assigned",
      target: email,
      details: `${email} → ${staffRole}`,
    });
    return { ok: true };
  });

export const listStaff = createServerFn({ method: "GET" })
  .middleware([requireUser])
  .handler(async ({ context }) => {
    if (!isAdmin(context.user)) return [];
    return asArray(
      await context.getBase44().asServiceRole.entities.Staff.list({ sort: "-created_date", limit: 100 }),
    );
  });