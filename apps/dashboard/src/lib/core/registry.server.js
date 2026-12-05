// Registry — تسجيل الموديولات وترتيبها الطوبولوجي وفحص الـ capabilities.
// النواة ما تعرفش أي module بالاسم، والـ module ما يعرفش أي adapter بالاسم.
import { MODULE_MAP, topologicalOrder } from "@/lib/catalog";
import { SlotTaken } from "@/lib/core/adapters.server";

function resolveDoctor(clinic, name) {
  const list = clinic.doctors || [];
  if (!name) return list[0] || null;
  return (
    list.find((d) => d.name === name) ||
    list.find((d) => String(d.name).includes(String(name))) ||
    list[0] ||
    null
  );
}

function serviceWords(value) {
  return String(value || "")
    .replace(/[^\p{L}\s]/gu, " ")
    .split(/\s+/)
    .map((word) => word.replace(/^ال/, ""))
    .filter((word) => word.length > 2);
}

function resolveService(clinic, name) {
  const list = clinic.services || [];
  if (!name) return null;
  const direct =
    list.find((s) => s.name === name) ||
    list.find((s) => String(s.name).includes(String(name))) ||
    list.find((s) => String(name).includes(String(s.name)));
  if (direct) return direct;

  // مطابقة كلمات: «تنظيف أسنان» تلاقي «تنظيف وتلميع الأسنان»
  const wanted = serviceWords(name);
  let best = null;
  let bestScore = 0;
  for (const service of list) {
    const score = serviceWords(service.name).filter((word) => wanted.includes(word)).length;
    if (score > bestScore) {
      best = service;
      bestScore = score;
    }
  }
  return bestScore > 0 ? best : null;
}

// أقرب ميعاد مؤكد للمريض — عشان الإلغاء والتغيير ما يحتاجش المريض يعرف رقم الميعاد
async function nextAppointment(c, appointmentId) {
  if (appointmentId) return c.storage.getAppointment(appointmentId);
  const res = await c.base44.asServiceRole.entities.Appointment.filter(
    { clinic_id: c.clinic.id, patient_phone: c.turn.phone, status: "confirmed" },
    { limit: 5, sort: "starts_at" },
  );
  const list = res?.items ?? res ?? [];
  return list[0] || null;
}

const IMPLEMENTATIONS = {
  booking_link: {
    register(ctx) {
      ctx.addPrompt(
        "عند طلب الحجز: اجمع اسم المريض والخدمة والوقت المفضل، وبعدها نادي أداة submit_booking_request. الطلب بيتم تسجيله كطلب استلام وليس تأكيد ميعاد — قول للمريض إن الفريق يأكد له.",
      );
      ctx.addTool({
        name: "submit_booking_request",
        description: "يسجّل طلب حجز (بدون تأكيد ميعاد) ويرجّع رقم الطلب",
        params: { name: "اسم المريض", service: "الخدمة المطلوبة", preferred_time: "الوقت المفضل نصًا" },
        run: async (args, c) => {
          const name = String(args.name || "").trim();
          const missing = [
            !name && "name",
            !String(args.service || "").trim() && "service",
            !String(args.preferred_time || "").trim() && "preferred_time",
          ].filter(Boolean);
          if (missing.length) return { ok: false, error: "missing_fields", missing };

          const service = resolveService(c.clinic, args.service);
          const appt = await c.base44.asServiceRole.entities.Appointment.create({
            clinic_id: c.clinic.id,
            patient_phone: c.turn.phone,
            patient_name: name,
            service_id: service?.id || null,
            service_name: service?.name || args.service || null,
            price: service?.price ?? null,
            starts_at: "",
            preferred_time: args.preferred_time || null,
            status: "requested",
            source: "bot",
            conversation_id: c.turn.conversationId,
          });
          await c.storage.upsertPatient({ phone: c.turn.phone, name, visits: 0 });
          await c.emit("appointment.created", { appointment: appt });
          return { ok: true, appointment: appt, booking_link: c.clinic.booking_link_url || null };
        },
      });
    },
  },

  live_booking: {
    register(ctx) {
      ctx.addPrompt(
        "المواعيد الحقيقية متاحة: استخدم get_free_slots قبل أي وعد بميعاد، وبعد اختيار المريض نادي book_appointment. ممنوع تأكيد أي ميعاد من غير نتيجة الأداة.",
      );
      ctx.addTool({
        name: "get_free_slots",
        description: "يرجّع المواعيد الفاضية الحقيقية في يوم معيّن (أو أقرب أيام متاحة)",
        params: { date: "YYYY-MM-DD", doctor: "اسم الدكتور (اختياري)" },
        run: async (args, c) => {
          const doctor = resolveDoctor(c.clinic, args.doctor);
          const date = args.date && /^\d{4}-\d{2}-\d{2}$/.test(args.date) ? args.date : null;
          if (!date) return { ok: true, days: await c.storage.nextDaysWithSlots(doctor?.id, 3) };
          const slots = await c.storage.freeSlots(doctor?.id, date);
          return { ok: true, date, doctor: doctor?.name || null, slots: slots.slice(0, 8) };
        },
      });
      ctx.addTool({
        name: "book_appointment",
        description: "يحجز ميعاد بعد التأكد من توفره، ويرجّع التأكيد أو بدائل عند التعارض",
        params: { name: "اسم المريض", service: "الخدمة", doctor: "اسم الدكتور", starts_at: "ISO من نتيجة get_free_slots" },
        run: async (args, c) => {
          if (!args.starts_at) return { ok: false, reason: "missing_time" };
          const doctor = resolveDoctor(c.clinic, args.doctor);
          const service = resolveService(c.clinic, args.service);
          const endMs = new Date(args.starts_at).getTime() + 30 * 60 * 1000;
          try {
            const appt = await c.storage.createAppointment({
              patient_phone: c.turn.phone,
              patient_name: args.name || null,
              doctor_id: doctor?.id || null,
              doctor_name: doctor?.name || null,
              service_id: service?.id || null,
              service_name: service?.name || args.service || null,
              price: service?.price ?? null,
              starts_at: args.starts_at,
              ends_at: new Date(endMs).toISOString(),
              status: "confirmed",
              source: "bot",
              conversation_id: c.turn.conversationId,
            });
            await c.storage.upsertPatient({ phone: c.turn.phone, name: args.name, visits: 0 });
            await c.emit("appointment.created", { appointment: appt });
            return { ok: true, appointment: appt };
          } catch (error) {
            if (error instanceof SlotTaken) {
              const alternatives = (await c.storage.freeSlots(doctor?.id, String(args.starts_at).slice(0, 10)))
                .filter((s) => s.starts_at !== args.starts_at)
                .slice(0, 3);
              return { ok: false, reason: "slot_taken", alternatives };
            }
            throw error;
          }
        },
      });
    },
  },

  self_service: {
    register(ctx) {
      ctx.addPrompt(
        "الخدمة الذاتية متاحة: تقدر تعرض مواعيد المريض وتلغي وتغيّر باستخدام الأدوات. الأدوات بتلاقي أقرب ميعاد للمريض من رقم جواله — لا تطلب من المريض رقم الميعاد، نادي الأداة على طول.",
      );
      ctx.addTool({
        name: "my_appointments",
        description: "مواعيد المريض القادمة برقم الهاتف",
        params: {},
        run: async (_args, c) => {
          const res = await c.base44.asServiceRole.entities.Appointment.filter(
            { clinic_id: c.clinic.id, patient_phone: c.turn.phone, status: { $in: ["confirmed", "requested"] } },
            { limit: 10 },
          );
          return { ok: true, appointments: res?.items ?? res ?? [] };
        },
      });
      ctx.addTool({
        name: "cancel_appointment",
        description: "يلغي ميعاد مؤكد ويفتح الميعاد لقائمة الانتظار",
        params: { appointment_id: "معرّف الميعاد (اختياري — لو فاضي نلغي أقرب ميعاد مؤكد للمريض)" },
        run: async (args, c) => {
          const target = await nextAppointment(c, args.appointment_id);
          if (!target) return { ok: false, reason: "no_appointment" };
          const appt = await c.storage.updateAppointment(target.id, { status: "cancelled" });
          await c.emit("appointment.cancelled", { appointment: appt });
          await c.emit("slot.freed", { appointment: appt });
          return { ok: true, appointment: appt };
        },
      });
      ctx.addTool({
        name: "reschedule_appointment",
        description: "يغيّر ميعاد موجود لميعاد جديد متاح",
        params: {
          appointment_id: "معرّف الميعاد (اختياري — لو فاضي نغيّر أقرب ميعاد مؤكد للمريض)",
          starts_at: "ISO للميعاد الجديد",
        },
        run: async (args, c) => {
          const target = await nextAppointment(c, args.appointment_id);
          if (!target) return { ok: false, reason: "no_appointment" };
          const appt = target;
          const doctorId = appt.doctor_id;
          const slots = await c.storage.freeSlots(doctorId, String(args.starts_at).slice(0, 10));
          if (!slots.find((s) => s.starts_at === args.starts_at)) {
            return { ok: false, reason: "slot_taken", alternatives: slots.slice(0, 3) };
          }
          await c.emit("slot.freed", { appointment: appt });
          const updated = await c.storage.updateAppointment(target.id, {
            starts_at: args.starts_at,
            status: "confirmed",
          });
          await c.emit("appointment.updated", { appointment: updated });
          return { ok: true, appointment: updated };
        },
      });
    },
  },

  reminders: {
    register(ctx) {
      ctx.addPrompt("التذكيرات مفعّلة: البوت يقدر يطمن المريض إن هيوصله تذكير قبل الموعد بـ ٢٤ ساعة وساعتين.");
      const offsets = ctx.settings.offsets_hours || [24, 2];
      ctx.on("appointment.created", async ({ appointment }) => {
        if (!appointment?.starts_at) return;
        for (const hours of offsets) {
          const runAt = new Date(new Date(appointment.starts_at).getTime() - hours * 3600 * 1000).toISOString();
          if (new Date(runAt).getTime() <= Date.now()) continue;
          await ctx.base44.asServiceRole.entities.Job.create({
            clinic_id: ctx.clinic.id,
            module: "reminders",
            type: "reminder",
            run_at: runAt,
            status: "pending",
            payload: {
              appointment_id: appointment.id,
              phone: appointment.patient_phone,
              conversation_id: appointment.conversation_id,
              hours,
              starts_at: appointment.starts_at,
            },
          });
        }
      });
      ctx.addJob("reminder", async (job) => {
        const body = `تذكير ودّي من ${ctx.clinic.name}: موعدك بعد ${job.payload.hours} ساعة (${String(job.payload.starts_at).slice(11, 16)}). لو تحتاج تغيّره رد علينا.`;
        await ctx.send({
          phone: job.payload.phone,
          conversationId: job.payload.conversation_id,
          body,
          // قالب appointment_reminder: {{1}} العيادة · {{2}} الساعات · {{3}} الوقت
          template: {
            name: "appointment_reminder",
            params: [ctx.clinic.name, job.payload.hours, String(job.payload.starts_at).slice(11, 16)],
          },
        });
      });
    },
  },

  waitlist: {
    register(ctx) {
      ctx.addPrompt("قائمة الانتظار مفعّلة: لو مفيش ميعاد مناسب، اعرض على المريض يسجّل في قائمة الانتظار.");
      ctx.addTool({
        name: "join_waitlist",
        description: "يسجّل المريض في قائمة الانتظار لأول ميعاد يفاضي",
        params: { name: "اسم المريض", preferred_from: "YYYY-MM-DD", preferred_to: "YYYY-MM-DD" },
        run: async (args, c) => {
          const entry = await c.base44.asServiceRole.entities.WaitlistEntry.create({
            clinic_id: c.clinic.id,
            phone: c.turn.phone,
            name: args.name || null,
            preferred_from: args.preferred_from || null,
            preferred_to: args.preferred_to || null,
            status: "waiting",
          });
          return { ok: true, entry };
        },
      });
      ctx.on("slot.freed", async ({ appointment }) => {
        const res = await ctx.base44.asServiceRole.entities.WaitlistEntry.filter(
          { clinic_id: ctx.clinic.id, status: "waiting" },
          { limit: 1, sort: "created_date" },
        );
        const entry = (res?.items ?? res ?? [])[0];
        if (!entry) return;
        await ctx.base44.asServiceRole.entities.Job.create({
          clinic_id: ctx.clinic.id,
          module: "waitlist",
          type: "waitlist_offer",
          run_at: new Date().toISOString(),
          status: "pending",
          payload: { entry_id: entry.id, phone: entry.phone, starts_at: appointment.starts_at },
        });
      });
      ctx.addJob("waitlist_offer", async (job) => {
        await ctx.base44.asServiceRole.entities.WaitlistEntry.update(job.payload.entry_id, { status: "offered" });
        await ctx.send({
          phone: job.payload.phone,
          body: `فاضي عندنا ميعاد ${String(job.payload.starts_at).slice(11, 16)} — تحب نحجزه لك؟`,
          // قالب waitlist_offer: {{1}} الوقت
          template: { name: "waitlist_offer", params: [String(job.payload.starts_at).slice(11, 16)] },
        });
      });
    },
  },

  recall: {
    register(ctx) {
      ctx.addPrompt("لو المريض قال إنه مش زار العيادة من فترة، طمّنه إن الفريق يقدر يرتّب له زيارة متابعة.");
      ctx.addJob("recall_sweep", async () => {
        const res = await ctx.base44.asServiceRole.entities.Patient.filter({ clinic_id: ctx.clinic.id }, { limit: 50 });
        const patients = res?.items ?? res ?? [];
        const cutoff = Date.now() - 90 * 24 * 3600 * 1000;
        let sent = 0;
        for (const p of patients) {
          const last = p.last_visit ? new Date(p.last_visit).getTime() : 0;
          if (!last || last > cutoff || sent >= 20) continue;
          await ctx.send({
            phone: p.phone,
            body: `وحشتنا ${p.name || ""}! بقالك فترة من غير زيارة ${ctx.clinic.name} — تحب نحجزلك موعد متابعة؟`,
            // قالب recall_patient: {{1}} الاسم · {{2}} العيادة
            template: { name: "recall_patient", params: [p.name || "عميلنا", ctx.clinic.name] },
          });
          sent += 1;
        }
        return { sent };
      });
    },
  },

  multi_doctor: {
    register(ctx) {
      const names = (ctx.clinic.doctors || []).map((d) => d.name).join("، ");
      ctx.addPrompt(`العيادة فيها أكتر من دكتور (${names}). اسأل المريض يفضّل مين، ومرّر اسم الدكتور لأدوات المواعيد.`);
    },
  },

  treatment_plans: {
    register(ctx) {
      ctx.addPrompt("خطط العلاج متاحة: لو المريض سأل عن جلساته، قول له الفريق يبعت له تفاصيل الخطة بعد الزيارة.");
      ctx.on("appointment.completed", async ({ appointment }) => {
        await ctx.base44.asServiceRole.entities.Job.create({
          clinic_id: ctx.clinic.id,
          module: "treatment_plans",
          type: "treatment_followup",
          run_at: new Date(Date.now() + 24 * 3600 * 1000).toISOString(),
          status: "pending",
          payload: { phone: appointment.patient_phone, service: appointment.service_name },
        });
      });
      ctx.addJob("treatment_followup", async (job) => {
        await ctx.send({
          phone: job.payload.phone,
          body: `نتمنى تكون بخير بعد ${job.payload.service || "زيارتك"}. لو محتاج نراجع خطة العلاج مع الدكتور، رد علينا.`,
          // قالب treatment_followup: {{1}} الخدمة
          template: { name: "treatment_followup", params: [job.payload.service || "زيارتك"] },
        });
      });
    },
  },

  reviews: {
    register(ctx) {
      ctx.addPrompt("التقييمات مفعّلة: بعد الزيارة بيوصل للمريض طلب تقييم على جوجل.");
      ctx.on("appointment.completed", async ({ appointment }) => {
        await ctx.base44.asServiceRole.entities.Job.create({
          clinic_id: ctx.clinic.id,
          module: "reviews",
          type: "review_request",
          run_at: new Date(Date.now() + 3 * 3600 * 1000).toISOString(),
          status: "pending",
          payload: { phone: appointment.patient_phone },
        });
      });
      ctx.addJob("review_request", async (job) => {
        const link = ctx.clinic.review_link || "";
        await ctx.send({
          phone: job.payload.phone,
          body: `سعدنا بزيارتك 🌿 لو التجربة عجبتك، تقييمك على جوجل يساعدنا كتير${link ? `: ${link}` : ""}`,
          // قالب review_request: {{1}} العيادة · {{2}} لينك التقييم
          template: { name: "review_request", params: [ctx.clinic.name, link] },
        });
      });
    },
  },

  reports: { register() {} },

  full_dashboard: { register() {} },

  instagram_channel: {
    register(ctx) {
      ctx.addPrompt("قناة إنستجرام مفعّلة — نفس أسلوب الرد على واتساب.");
    },
  },
};

export function buildRegistry({ base44, clinic, storage, send, turn }) {
  const requested = clinic.modules && clinic.modules.length ? clinic.modules : ["booking_link"];
  const order = topologicalOrder(requested);
  const tools = new Map();
  const promptFragments = [];
  const handlers = {};
  const jobHandlers = {};
  const refused = [];
  const active = [];

  const emit = async (event, payload) => {
    for (const fn of handlers[event] || []) await fn(payload);
  };

  for (const id of order) {
    const manifest = MODULE_MAP[id];
    if (!manifest) continue;
    const missing = (manifest.capabilities || []).filter((c) => !storage.capabilities.has(c));
    if (missing.length) {
      refused.push({ id, label: manifest.label, missing });
      continue;
    }
    const impl = IMPLEMENTATIONS[id];
    if (!impl) continue;

    const ctx = {
      base44,
      clinic,
      storage,
      turn: turn || {},
      send,
      emit,
      settings: (clinic.module_settings || {})[id] || {},
      addPrompt: (p) => promptFragments.push(p),
      addTool: (t) => tools.set(t.name, { ...t, run: (args) => t.run(args, ctx) }),
      on: (event, fn) => {
        handlers[event] = [...(handlers[event] || []), fn];
      },
      addJob: (type, fn) => {
        jobHandlers[type] = fn;
      },
    };
    impl.register(ctx);
    active.push(id);
  }

  return { active, refused, tools, promptFragments, emit, jobHandlers, storage };
}