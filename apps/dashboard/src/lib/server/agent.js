import { createServerFn } from "@tanstack/react-start";
import { requireUser } from "@/lib/auth-middleware";
import { makeStorage, asArray } from "@/lib/core/adapters.server";
import { buildRegistry } from "@/lib/core/registry.server";
import { makeSender } from "@/lib/core/channel.server";
import { runAgentTurn } from "@/lib/core/orchestrator.server";
import { dateStr } from "@/lib/core/time";
import { logAudit, requireClinic, staffRoleOf, isAdmin } from "@/lib/server/util.server";
import { runDueJobsForClinic } from "@/lib/server/jobs.server";

export const simulateMessage = createServerFn({ method: "POST" })
  .middleware([requireUser])
  .handler(async ({ data, context }) => {
    const base44 = context.getBase44();
    const clinic = await requireClinic(base44, context.user, data.clinicId);
    const sr = base44.asServiceRole;
    const phone = String(data.phone || "+966500000000");
    const text = String(data.text || "").trim();
    if (!text) throw new Error("اكتب رسالة الأول.");

    const existing = asArray(
      await sr.entities.Conversation.filter(
        { clinic_id: clinic.id, patient_phone: phone, channel: "simulator" },
        { limit: 1 },
      ),
    )[0];

    const conversation =
      existing ||
      (await sr.entities.Conversation.create({
        clinic_id: clinic.id,
        patient_phone: phone,
        patient_name: data.name || "مريض تجريبي",
        channel: "simulator",
        state: "active",
        bot_paused: false,
        last_message_at: new Date().toISOString(),
      }));

    await sr.entities.Message.create({
      clinic_id: clinic.id,
      conversation_id: conversation.id,
      direction: "in",
      sender: "patient",
      body: text,
      channel: "simulator",
      status: "received",
    });

    if (conversation.bot_paused) {
      return {
        paused: true,
        conversationId: conversation.id,
        reply: "البوت موقوف على المحادثة دي — الموظف هو اللي بيرد.",
      };
    }

    const result = await runAgentTurn({ base44, clinic, conversation, text });

    const messages = asArray(
      await sr.entities.Message.filter(
        { clinic_id: clinic.id, conversation_id: conversation.id },
        { sort: "created_date", limit: 100 },
      ),
    );

    return {
      paused: false,
      conversationId: conversation.id,
      reply: result.reply,
      handoff: result.handoff,
      intent: result.intent,
      toolCalls: result.toolCalls,
      notes: result.notes,
      modules: result.modules,
      messages,
    };
  });

export const listAppointments = createServerFn({ method: "POST" })
  .middleware([requireUser])
  .handler(async ({ data, context }) => {
    const base44 = context.getBase44();
    const clinic = await requireClinic(base44, context.user, data.clinicId);
    const sr = base44.asServiceRole;
    const date = data.date || dateStr();

    const dayItems = asArray(
      await sr.entities.Appointment.filter(
        { clinic_id: clinic.id, starts_at: { $gte: `${date}T00:00`, $lte: `${date}T23:59` } },
        { sort: "starts_at", limit: 100 },
      ),
    );
    const requests = asArray(
      await sr.entities.Appointment.filter(
        { clinic_id: clinic.id, status: "requested" },
        { sort: "-created_date", limit: 20 },
      ),
    );

    return { date, appointments: dayItems, requests };
  });

const APPOINTMENT_STATUSES = ["requested", "confirmed", "cancelled", "completed", "no_show"];

export const setAppointmentStatus = createServerFn({ method: "POST" })
  .middleware([requireUser])
  .handler(async ({ data, context }) => {
    const base44 = context.getBase44();
    const user = context.user;
    const clinic = await requireClinic(base44, user, data.clinicId);
    // تغيير حالة الموعد من صلاحية مدير العيادة بس (P0-1).
    if (!isAdmin(user) && (await staffRoleOf(base44, user)) !== "manager") {
      throw new Error("تغيير حالة الموعد من صلاحية مدير العيادة.");
    }
    const status = String(data.status || "");
    if (!APPOINTMENT_STATUSES.includes(status)) throw new Error("حالة موعد غير صالحة.");
    const sr = base44.asServiceRole;

    // تحقق من الملكية قبل أي تعديل: الموعد لازم يكون لنفس العيادة (P0-1).
    const appointment = await sr.entities.Appointment.get(data.id).catch(() => null);
    if (!appointment) throw new Error("الموعد غير موجود.");
    if (appointment.clinic_id !== clinic.id) throw new Error("غير مسموح.");

    const updated = await sr.entities.Appointment.update(data.id, { status });
    await logAudit(base44, {
      clinic_id: clinic.id,
      actor: user.email,
      action: `appointment.${status}`,
      target: data.id,
    });

    if (status === "completed" || status === "cancelled") {
      const storage = await makeStorage({ base44, clinic });
      const send = makeSender({ base44, clinic });
      const registry = buildRegistry({ base44, clinic, storage, send, turn: {} });
      await registry.emit(
        status === "completed" ? "appointment.completed" : "appointment.cancelled",
        { appointment: updated },
      );
      if (status === "cancelled") await registry.emit("slot.freed", { appointment: updated });
    }
    return updated;
  });

export const runDueJobs = createServerFn({ method: "POST" })
  .middleware([requireUser])
  .handler(async ({ data, context }) => {
    const base44 = context.getBase44();
    const clinic = await requireClinic(base44, context.user, data.clinicId);
    return runDueJobsForClinic({ base44, clinic });
  });

export const listJobs = createServerFn({ method: "POST" })
  .middleware([requireUser])
  .handler(async ({ data, context }) => {
    const base44 = context.getBase44();
    const clinic = await requireClinic(base44, context.user, data.clinicId);
    const jobs = asArray(
      await base44.asServiceRole.entities.Job.filter(
        { clinic_id: clinic.id },
        { sort: "-created_date", limit: 25 },
      ),
    );
    return { jobs };
  });

export const seedDemoConversation = createServerFn({ method: "POST" })
  .middleware([requireUser])
  .handler(async ({ data, context }) => {
    const base44 = context.getBase44();
    const clinic = await requireClinic(base44, context.user, data.clinicId);
    const sr = base44.asServiceRole;
    const conversation = await sr.entities.Conversation.create({
      clinic_id: clinic.id,
      patient_phone: data.phone || "+966555000111",
      patient_name: data.name || "نورة القحطاني",
      channel: "simulator",
      state: "active",
      bot_paused: false,
      last_message_at: new Date().toISOString(),
      last_preview: "مساء الخير، أبغى موعد بكرة",
    });
    await sr.entities.Message.create({
      clinic_id: clinic.id,
      conversation_id: conversation.id,
      direction: "in",
      sender: "patient",
      body: "مساء الخير، أبغى موعد بكرة",
      channel: "simulator",
      status: "received",
    });
    return conversation;
  });