import { asArray } from "@/lib/core/adapters.server";

export { asArray };

export function isAdmin(user) {
  return user?.role === "admin";
}

// ربط الموظف بالعيادة محفوظ في سجل Staff بمفتاح الإيميل (حساب المستخدم للقراءة فقط).
export async function getStaffLink(base44, user) {
  const email = String(user?.email || "").trim().toLowerCase();
  if (!email) return null;
  const rows = asArray(
    await base44.asServiceRole.entities.Staff.filter({ email, active: true }, { limit: 1 }),
  );
  return rows[0] || null;
}

export async function staffRoleOf(base44, user) {
  if (isAdmin(user)) return "admin";
  const staff = await getStaffLink(base44, user);
  return staff?.staff_role || user?.staff_role || null;
}

// العيادة المسموح للمستخدم بقراءتها/تعديلها. الأدمن يرى الكل.
export async function requireClinic(base44, user, clinicId) {
  const sr = base44.asServiceRole;
  const staff = isAdmin(user) ? null : await getStaffLink(base44, user);
  const userClinicId = staff?.clinic_id || user?.clinic_id || null;
  const id = clinicId || userClinicId;
  if (!id) throw new Error("حسابك غير مربوط بأي عيادة بعد — اطلب من مدير المنصة ربطه.");
  const clinic = await sr.entities.Clinic.get(id);
  if (!clinic) throw new Error("العيادة غير موجودة.");
  if (!isAdmin(user) && clinic.id !== userClinicId) throw new Error("غير مسموح بالوصول لعيادة تانية.");
  return clinic;
}

export async function logAudit(base44, { clinic_id, actor, action, target, details, meta }) {
  try {
    await base44.asServiceRole.entities.AuditLog.create({ clinic_id, actor, action, target, details, meta });
  } catch {
    // السجل ما يعطّلش العملية
  }
}