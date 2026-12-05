import { createServerFn } from "@tanstack/react-start";
import { requireUser } from "@/lib/auth-middleware";
import { makeSender } from "@/lib/core/channel.server";
import { asArray, logAudit, requireClinic } from "@/lib/server/util.server";

export const listConversations = createServerFn({ method: "POST" })
  .middleware([requireUser])
  .handler(async ({ data, context }) => {
    const base44 = context.getBase44();
    const clinic = await requireClinic(base44, context.user, data.clinicId);
    const conversations = asArray(
      await base44.asServiceRole.entities.Conversation.filter(
        { clinic_id: clinic.id },
        { sort: "-last_message_at", limit: 60 },
      ),
    );
    return { conversations };
  });

export const getThread = createServerFn({ method: "POST" })
  .middleware([requireUser])
  .handler(async ({ data, context }) => {
    const base44 = context.getBase44();
    const clinic = await requireClinic(base44, context.user, data.clinicId);
    // آخر 100 رسالة: نجيب تنازليًا بالحد ثم نعكس للعرض التصاعدي (P0-5).
    const messages = asArray(
      await base44.asServiceRole.entities.Message.filter(
        { clinic_id: clinic.id, conversation_id: data.conversationId },
        { sort: "-created_date", limit: 100 },
      ),
    ).reverse();
    return { messages };
  });

export const sendStaffReply = createServerFn({ method: "POST" })
  .middleware([requireUser])
  .handler(async ({ data, context }) => {
    const base44 = context.getBase44();
    const user = context.user;
    const clinic = await requireClinic(base44, user, data.clinicId);
    const sr = base44.asServiceRole;

    const conversation = await sr.entities.Conversation.get(data.conversationId);
    if (conversation.clinic_id !== clinic.id) throw new Error("غير مسموح.");

    const body = String(data.body || "").trim();
    if (!body) throw new Error("الرسالة فاضية.");

    const send = makeSender({ base44, clinic });
    const message = await send({
      phone: conversation.patient_phone,
      conversationId: conversation.id,
      body,
      channel: conversation.channel,
      sender: "staff",
    });

    // الموظف رد بنفسه → البوت يسكت لحد قرار صريح بالرجوع
    await sr.entities.Conversation.update(conversation.id, {
      bot_paused: true,
      last_message_at: new Date().toISOString(),
      last_preview: body.slice(0, 120),
      assigned_to: user.email,
    });
    await logAudit(base44, {
      clinic_id: clinic.id,
      actor: user.email,
      action: "staff.reply",
      target: conversation.id,
      details: "bot_paused = true",
    });

    return { message };
  });

export const setBotPaused = createServerFn({ method: "POST" })
  .middleware([requireUser])
  .handler(async ({ data, context }) => {
    const base44 = context.getBase44();
    const user = context.user;
    const clinic = await requireClinic(base44, user, data.clinicId);
    const sr = base44.asServiceRole;
    const conversation = await sr.entities.Conversation.get(data.conversationId);
    if (conversation.clinic_id !== clinic.id) throw new Error("غير مسموح.");

    const paused = !!data.paused;
    const updated = await sr.entities.Conversation.update(conversation.id, {
      bot_paused: paused,
      state: paused ? "handoff" : "active",
      handoff_reason: paused ? conversation.handoff_reason || "manual_pause" : null,
    });
    await logAudit(base44, {
      clinic_id: clinic.id,
      actor: user.email,
      action: paused ? "bot.paused" : "bot.resumed",
      target: conversation.id,
    });
    return updated;
  });