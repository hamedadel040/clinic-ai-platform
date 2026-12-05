// StoragePort — الواجهة الوحيدة اللي الموديولات بتتكلم بيها. مفيش اسم adapter جوه أي module.
import { ADAPTER_MAP } from "@/lib/catalog";
import { isoAt, weekdayOf, toMinutes, fromMinutes, isPast, dateStr, addDays } from "@/lib/core/time";
import {
  appendAppointment,
  ensureHeader,
  patchSheetAppointment,
  readAppointments,
  sheetsToken,
} from "@/lib/core/sheets.server";

export class SlotTaken extends Error {
  constructor(message = "الميعاد اتحجز في نفس اللحظة") {
    super(message);
    this.name = "SlotTaken";
  }
}

export function asArray(res) {
  if (Array.isArray(res)) return res;
  return res?.items ?? [];
}

// طابور كتابة واحد لمصادر البيانات اللي مش atomic (Google Sheets):
// كل كتابة بتمر في سلسلة واحدة داخل نفس الطلب، وبعدها إعادة قراءة للتحقق.
let writeChain = Promise.resolve();
function enqueue(fn) {
  const run = writeChain.then(fn, fn);
  writeChain = run.catch(() => {});
  return run;
}

export async function makeStorage({ base44, clinic }) {
  const sr = base44.asServiceRole;
  const adapterId = ADAPTER_MAP[clinic.storage_adapter] ? clinic.storage_adapter : "embedded";
  const adapter = ADAPTER_MAP[adapterId];
  const capabilities = new Set(adapter.capabilities);
  const settings = (clinic.module_settings || {}).live_booking || {};
  const slotMinutes = Number(settings.slot_minutes) || 30;

  // Google Sheets: الشيت هو مرجع الحجز. من غير ربط حساب جوجل أو sheet_id بنرجع للمدمج.
  const sheetId = String(clinic.sheet_id || "").trim();
  let sheet = null;
  if (adapterId === "google_sheets" && sheetId) {
    const token = await sheetsToken(base44);
    if (token) {
      await ensureHeader(token, sheetId).catch(() => {});
      sheet = { token, sheetId };
    }
  }

  const doctors = () => clinic.doctors || [];
  const services = () => clinic.services || [];

  async function appointmentsOn(date) {
    if (sheet) {
      const rows = await readAppointments(sheet.token, sheet.sheetId);
      return rows.filter((a) => String(a.starts_at).startsWith(date));
    }
    const res = await sr.entities.Appointment.filter(
      {
        clinic_id: clinic.id,
        starts_at: { $gte: isoAt(date, "00:00"), $lte: isoAt(date, "23:59") },
      },
      { limit: 200 },
    );
    return asArray(res);
  }

  return {
    adapterId,
    sheetMode: !!sheet,
    atomic: !!adapter.atomic,
    capabilities,
    has: (cap) => capabilities.has(cap),

    async listServices() {
      return services();
    },

    async listDoctors() {
      const list = doctors();
      return capabilities.has("doctors.multi") ? list : list.slice(0, 1);
    },

    async workingHours(doctorId) {
      const all = clinic.working_hours || [];
      return doctorId ? all.filter((w) => !w.doctor_id || w.doctor_id === doctorId) : all;
    },

    async freeSlots(doctorId, date) {
      if (!capabilities.has("appointments.query_by_date")) return [];
      const doc = doctorId || doctors()[0]?.id;
      const windows = (clinic.working_hours || []).filter((w) => Number(w.day) === weekdayOf(date));
      const taken = await appointmentsOn(date);
      const takenKeys = new Set(
        taken
          .filter((a) => a.status !== "cancelled" && (!doc || a.doctor_id === doc))
          .map((a) => String(a.starts_at).slice(11, 16)),
      );
      const out = [];
      for (const w of windows) {
        for (let m = toMinutes(w.open); m + slotMinutes <= toMinutes(w.close); m += slotMinutes) {
          const time = fromMinutes(m);
          if (takenKeys.has(time) || isPast(date, time)) continue;
          out.push({ starts_at: isoAt(date, time), time, doctor_id: doc });
        }
      }
      return out;
    },

    async nextDaysWithSlots(doctorId, days = 3) {
      const out = [];
      let cursor = dateStr();
      for (let i = 0; i < days; i += 1) {
        const slots = await this.freeSlots(doctorId, cursor);
        if (slots.length) out.push({ date: cursor, slots: slots.slice(0, 6) });
        cursor = addDays(cursor, 1);
      }
      return out;
    },

    async createAppointment(appt) {
      if (!capabilities.has("appointments.create")) throw new Error("appointments.create غير مدعومة");
      const date = String(appt.starts_at || "").slice(0, 10);
      const sameSlot = (list) =>
        list.find(
          (a) =>
            a.status !== "cancelled" &&
            a.starts_at === appt.starts_at &&
            (a.doctor_id || "") === (appt.doctor_id || ""),
        );

      const write = async () => {
        const existing = await appointmentsOn(date);
        const conflict = sameSlot(existing);
        // تعارض ظاهر في القراءة = الميعاد محجوز فعلاً، نرفض على طول (نفس السلوك للمصدرين)
        if (conflict) throw new SlotTaken();
        const created = await sr.entities.Appointment.create({ clinic_id: clinic.id, ...appt });
        if (sheet) {
          await appendAppointment(sheet.token, sheet.sheetId, {
            ...appt,
            id: created.id,
            status: created.status || appt.status || "confirmed",
          });
        }
        if (!this.atomic) {
          // تعويض: إعادة قراءة بعد الكتابة — لو فيه أكتر من حجز على نفس الميعاد نلغي حجزنا ونعتذر.
          const after = await appointmentsOn(date);
          const duplicates = after.filter(
            (a) =>
              a.status !== "cancelled" &&
              a.starts_at === appt.starts_at &&
              (a.doctor_id || "") === (appt.doctor_id || ""),
          );
          if (duplicates.length > 1) {
            await sr.entities.Appointment.update(created.id, { status: "cancelled", notes: "تعارض كتابة — أُلغي تلقائيًا" });
            if (sheet) {
              await patchSheetAppointment(sheet.token, sheet.sheetId, created.id, {
                status: "cancelled",
                notes: "تعارض كتابة — أُلغي تلقائيًا",
              }).catch(() => {});
            }
            throw new SlotTaken();
          }
        }
        return created;
      };

      return this.atomic ? write() : enqueue(write);
    },

    async updateAppointment(id, changes) {
      if (!capabilities.has("appointments.update")) throw new Error("appointments.update غير مدعومة");
      const updated = await sr.entities.Appointment.update(id, changes);
      if (sheet) await patchSheetAppointment(sheet.token, sheet.sheetId, id, changes).catch(() => {});
      return updated;
    },

    async getAppointment(id) {
      return sr.entities.Appointment.get(id);
    },

    async appointmentsOn(date) {
      return appointmentsOn(date);
    },

    async findPatient(phone) {
      const res = await sr.entities.Patient.filter({ clinic_id: clinic.id, phone }, { limit: 1 });
      return asArray(res)[0] || null;
    },

    async upsertPatient(patient) {
      if (!capabilities.has("patients.write")) return null;
      const existing = await this.findPatient(patient.phone);
      if (existing) {
        return sr.entities.Patient.update(existing.id, {
          name: patient.name || existing.name,
          last_visit: patient.last_visit || existing.last_visit,
          visits: (existing.visits || 0) + (patient.visits || 0),
        });
      }
      return sr.entities.Patient.create({ clinic_id: clinic.id, ...patient });
    },
  };
}