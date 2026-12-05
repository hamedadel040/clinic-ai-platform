// Agent Orchestrator: normalize > intent > policy > tools (من الـ registry بس) > LLM > validate > send
import { makeStorage, asArray } from "@/lib/core/adapters.server";
import { buildRegistry } from "@/lib/core/registry.server";
import { makeSender } from "@/lib/core/channel.server";
import { DAY_NAMES, dateStr, nowLabel } from "@/lib/core/time";

function buildPlanSchema(registry) {
  const tools = [...registry.tools.values()];
  const argumentProps = {};
  for (const tool of tools) {
    for (const key of Object.keys(tool.params || {})) {
      argumentProps[key] = { type: "string", description: tool.params[key] };
    }
  }
  return {
    type: "object",
    properties: {
      intent: {
        type: "string",
        description: "booking | cancel | reschedule | price | hours | location | faq | medical | other",
      },
      reply: { type: "string", description: "رد مبدئي للمريض بالعربي" },
      handoff: { type: "boolean", description: "هل الموضوع محتاج موظف بشري؟" },
      tool_calls: {
        type: "array",
        description: "أدوات مطلوب تنفيذها قبل الرد النهائي",
        items: {
          type: "object",
          properties: {
            name: { type: "string", enum: tools.map((t) => t.name) },
            arguments: { type: "object", properties: argumentProps },
          },
          required: ["name", "arguments"],
        },
      },
    },
    required: ["intent", "reply"],
  };
}

const MEDICAL_RE = /(التشخيص|تشخيصك|روشتة|وصفة طبية|جرعة|مضاد حيوي|أنصحك بتناول|بنصحك بتناول)/;

const PROMISE_RULES = {
  reminders: /(هنفكرك|بنفكرك|هيوصلك تذكير|تذكير قبل)/,
  waitlist: /(قائمة الانتظار|قايمة الانتظار)/,
  reviews: /(طلب تقييم|تقييم على جوجل|تقييمك)/,
  self_service: /(نلغي الموعد|إلغاء الموعد|نغيّر الميعاد|تغيير الميعاد)/,
  live_booking: /(مواعيد فاضية|المواعيد المتاحة|أحجزلك|نحجزلك)/,
  recall: /(رسالة استرجاع|نرجع نطمن)/,
};

export const HANDOFF_MESSAGE =
  "أعتذر، الحالة دي محتاجة موظف من فريق العيادة. حوّلت محادثتك له الآن ويرد عليك في أقرب وقت 🌿";

function buildSystemPrompt({ clinic, registry, today }) {
  const services = (clinic.services || [])
    .map((s) => `- ${s.name}: ${s.price ?? "—"} ${clinic.currency || "SAR"}`)
    .join("\n");
  const doctors = (clinic.doctors || []).map((d) => `- ${d.name}${d.title ? ` (${d.title})` : ""}`).join("\n");
  const hours = (clinic.working_hours || [])
    .map((h) => `- ${DAY_NAMES[h.day]}: ${h.open}–${h.close}`)
    .join("\n");
  const faq = (clinic.faq || []).map((f) => `- ${f.q} → ${f.a}`).join("\n");
  const toolList = [...registry.tools.values()]
    .map((t) => `- ${t.name}: ${t.description} | params: ${Object.keys(t.params || {}).join(", ") || "بدون"}`)
    .join("\n");

  return `أنت موظف استقبال عيادة «${clinic.name}» على واتساب.
التاريخ الآن: ${today} — توقيت العيادة: ${clinic.timezone || "Asia/Riyadh"}.
الشخصية: ${clinic.agent_persona || "استقبال ودود ومختصر بلهجة خليجية مهذبة"}.
لغة الرد: عربي بلهجة خليجية مهذبة ومختصرة (سطرين كحد أقصى)، وإنجليزي لو المريض كتب بالإنجليزي.

الخدمات والأسعار:
${services || "- لا توجد خدمات مسجلة"}

الأطباء:
${doctors || "- دكتور واحد"}

ساعات العمل:
${hours || "- غير محددة"}

أسئلة شائعة:
${faq || "- لا يوجد"}

الأدوات المتاحة (هي الوحيدة المسموح بها):
${toolList || "- لا توجد أدوات"}

قواعد إلزامية:
1. لا تشخيص ولا نصيحة طبية ولا وصف دواء. أي سؤال طبي → handoff = true.
2. لا توعد بأي ميزة غير موجودة في الأدوات المتاحة (تذكير، قائمة انتظار، إلغاء، تغيير ميعاد، تقييم).
3. لا تأكد أي ميعاد من غير نتيجة أداة ناجحة.
4. لو المريض طلب موظف بشري → handoff = true.
5. اجمع البيانات الناقصة (الاسم، الخدمة، الوقت) قبل تنفيذ أداة.

${registry.promptFragments.join("\n")}`;
}

const PLAN_INSTRUCTION = `أخرج JSON فقط بالشكل ده من غير أي كلام إضافي:
{"intent": "...", "reply": "...", "handoff": false, "tool_calls": [{"name": "...", "arguments": {...}}]}`;

function estimateCost(charsIn, charsOut) {
  return Number(((charsIn + charsOut) * 0.0000006).toFixed(6));
}

async function recordUsage(base44, clinic, purpose, charsIn, charsOut) {
  try {
    await base44.asServiceRole.entities.LlmUsage.create({
      clinic_id: clinic.id,
      date: dateStr(),
      purpose,
      chars_in: charsIn,
      chars_out: charsOut,
      cost_usd: estimateCost(charsIn, charsOut),
      model: "automatic",
    });
  } catch {
    // سجل الاستخدام ما يعطّلش الرد
  }
}

export async function runAgentTurn({ base44, clinic, conversation, text }) {
  const sr = base44.asServiceRole;
  const storage = await makeStorage({ base44, clinic });
  const send = makeSender({ base44, clinic });
  const registry = buildRegistry({
    base44,
    clinic,
    storage,
    send,
    turn: { phone: conversation.patient_phone, conversationId: conversation.id, channel: conversation.channel },
  });
  const notes = [];

  const finish = async ({ reply, intent = "other", handoff = false, reason = null, toolCalls = [] }) => {
    const saved = await send({
      phone: conversation.patient_phone,
      conversationId: conversation.id,
      body: reply,
      channel: conversation.channel,
      sender: "bot",
    });
    await sr.entities.Conversation.update(conversation.id, {
      last_message_at: new Date().toISOString(),
      last_preview: reply.slice(0, 120),
      intent,
      ...(handoff
        ? { state: "handoff", bot_paused: true, handoff_reason: reason || intent }
        : { state: "active" }),
    });
    await registry.emit("message.sent", { message: saved });
    if (handoff) {
      await sr.entities.AuditLog.create({
        clinic_id: clinic.id,
        actor: "agent",
        action: "handoff",
        target: conversation.id,
        details: reason || intent,
      });
      await registry.emit("handoff.requested", { conversationId: conversation.id, reason });
    }
    return { reply, intent, handoff, message: saved, toolCalls, notes, modules: registry.active };
  };

  // Guardrail: مصروف الـ LLM اليومي
  const budget = Number(clinic.limits?.llm_daily_budget_usd ?? 3);
  let spent = 0;
  try {
    const usage = asArray(
      await sr.entities.LlmUsage.filter({ clinic_id: clinic.id, date: dateStr() }, { limit: 200 }),
    );
    spent = usage.reduce((sum, u) => sum + (Number(u.cost_usd) || 0), 0);
  } catch {
    spent = 0;
  }
  if (spent >= budget) {
    notes.push(`تم الوصول لحد المصروف اليومي ($${budget}).`);
    return finish({
      reply: "أعتذر، تحويلك لموظف من الفريق أفضل الآن حتى نكمل مساعدتك 🌿",
      intent: "handoff",
      handoff: true,
      reason: "llm_budget",
    });
  }

  // Guardrail: حد رسايل البوت في المحادثة — في اليوم الواحد بس، مش كل الوقت (P0-4).
  const limit = Number(clinic.limits?.max_bot_msgs_per_conversation_per_day ?? 40);
  let botCount = 0;
  try {
    botCount = await sr.entities.Message.count({
      clinic_id: clinic.id,
      conversation_id: conversation.id,
      direction: "out",
      created_date: { $gte: dateStr() },
    });
  } catch {
    botCount = 0;
  }
  if (botCount >= limit) {
    return finish({
      reply: "المحادثة وصلت لحد الرسائل المسموح — حوّلتك لموظف يكمل معك.",
      intent: "handoff",
      handoff: true,
      reason: "message_limit",
    });
  }

  const today = nowLabel();
  const systemPrompt = buildSystemPrompt({ clinic, registry, today });

  // 1) الفهم والنية وطلب الأدوات
  let plan;
  try {
    plan = await sr.integrations.Core.InvokeLLM({
      prompt: `${systemPrompt}\n\n${PLAN_INSTRUCTION}\n\nرسالة المريض: "${text}"`,
      response_json_schema: buildPlanSchema(registry),
    });
    await recordUsage(base44, clinic, "plan", systemPrompt.length + text.length, JSON.stringify(plan || {}).length);
  } catch (error) {
    // سقوط مزوّد الموديل: رد تحويل لموظف بدل السكوت
    return finish({
      reply: "في مشكلة تقنية بسيطة عندنا — حوّلت محادثتك لموظف من الفريق يرد عليك حالًا 🌿",
      intent: "handoff",
      handoff: true,
      reason: `llm_error:${String(error?.message || error).slice(0, 120)}`,
    });
  }

  if (typeof plan === "string") {
    try {
      plan = JSON.parse(plan);
    } catch {
      plan = { intent: "other", reply: plan };
    }
  }

  const intent = plan?.intent || "other";
  const handoffAsked = plan?.handoff === true;

  if (intent === "medical" || MEDICAL_RE.test(text)) {
    return finish({ reply: HANDOFF_MESSAGE, intent: "medical", handoff: true, reason: "medical_question" });
  }

  // 2) تنفيذ الأدوات — من الـ registry المفعّلة بس
  const requested = Array.isArray(plan?.tool_calls) ? plan.tool_calls.slice(0, 4) : [];

  // سياسة: طلب الإلغاء لازم ينفّذ أداة الإلغاء حتى لو الموديل اكتفى بعرض المواعيد
  if (intent === "cancel" && registry.tools.has("cancel_appointment") && !requested.some((c) => c?.name === "cancel_appointment")) {
    requested.push({ name: "cancel_appointment", arguments: {} });
  }

  const toolResults = [];
  for (const call of requested) {
    const tool = registry.tools.get(call?.name);
    if (!tool) {
      notes.push(`أداة مرفوضة: ${call?.name}`);
      toolResults.push({ name: call?.name, error: "tool_not_available" });
      continue;
    }
    try {
      const result = await tool.run(call.arguments || {});
      toolResults.push({ name: call.name, result });
    } catch (error) {
      toolResults.push({ name: call.name, error: String(error?.message || error) });
    }
  }

  // مفيش موعد أصلاً: رد ثابت بدل صياغة
  if (toolResults.some((r) => r?.result?.reason === "no_appointment")) {
    return finish({
      reply: "ما لقيت لك موعد مؤكد مسجّل على هذا الرقم. تحب أساعدك تحجز موعد جديد؟",
      intent,
      toolCalls: toolResults,
    });
  }

  // 3) صياغة الرد من نتايج الأدوات المؤكدة
  let reply = plan?.reply || "";
  if (toolResults.length) {
    try {
      const composed = await sr.integrations.Core.InvokeLLM({
        prompt: `${systemPrompt}

نتايج الأدوات (حقائق مؤكدة):
${JSON.stringify(toolResults)}

اكتب الآن الرد النهائي للمريض كنص عادي فقط — بدون JSON وبدون أقواس وبدون شرح.
مختصر، ودود، بلهجة خليجية، واعتمد على نتايج الأدوات فقط.
لو الأداة رجّعت ok=false بسبب تعارض، اعتذر واعرض البدائل المتاحة.
لو الأداة رجّعت tool_not_available، اعتذر وقول إن موظف الفريق يكمل معه.
ممنوع أي وعد بميزة غير مذكورة.`,
      });
      const cleaned = typeof composed === "string" ? composed.trim() : "";
      const isJson = cleaned.startsWith("{") || cleaned.startsWith("[") || cleaned.includes('"tool_calls"');
      if (cleaned && !isJson) reply = cleaned;
      await recordUsage(base44, clinic, "compose", JSON.stringify(toolResults).length, reply.length);
    } catch {
      notes.push("فشل تجميع الرد — استخدمنا رد الموديل الأول.");
    }
  }

  // 4) مراجعة الرد
  if (MEDICAL_RE.test(reply)) {
    return finish({ reply: HANDOFF_MESSAGE, intent: "medical", handoff: true, reason: "medical_in_reply" });
  }
  const brokenPromise = Object.entries(PROMISE_RULES).find(
    ([moduleId, re]) => !registry.active.includes(moduleId) && re.test(reply),
  );
  if (brokenPromise) {
    notes.push(`وعد بميزة غير مفعّلة: ${brokenPromise[0]}`);
    return finish({
      reply: "الخدمة دي مش متاحة في العيادة حاليًا — حوّلت محادثتك لموظف يساعدك في اللي تحتاجه 🌿",
      intent,
      handoff: true,
      reason: `promise:${brokenPromise[0]}`,
    });
  }
  if (handoffAsked) {
    return finish({ reply: reply || HANDOFF_MESSAGE, intent, handoff: true, reason: "model_requested", toolCalls: toolResults });
  }
  if (!reply.trim()) reply = "وصلتنا رسالتك، ممكن توضح لي أكتر عشان أساعدك؟";

  return finish({ reply, intent, toolCalls: toolResults });
}