// ChannelPort — إرسال الردود وتسجيلها. من غير إعدادات القناة الرسالة تتسجل "not_configured" ومش بتطلع.
import { secrets } from "base44:runtime";
import { asArray } from "@/lib/core/adapters.server";

const WINDOW_MS = 24 * 3600 * 1000;

// قالب ميتا: الاسم + باراميترز الجسم بترتيب {{1}} {{2}} ...
function templatePayload(template) {
  const t = typeof template === "string" ? { name: template } : template;
  const params = (t.params || []).map((p) => ({ type: "text", text: String(p ?? "") }));
  return {
    name: t.name,
    language: { code: t.language || "ar" },
    ...(params.length ? { components: [{ type: "body", parameters: params }] } : {}),
  };
}

// نافذة الـ 24 ساعة: نص حر مسموح بس لو المريض كتب لنا خلال آخر 24 ساعة
async function insideWindow(sr, conversationId) {
  if (!conversationId) return false;
  const last = asArray(
    await sr.entities.Message.filter(
      { conversation_id: conversationId, direction: "in" },
      { sort: "-created_date", limit: 1 },
    ),
  )[0];
  if (!last) return false;
  const at = new Date(last.created_date || last.last_message_at || 0).getTime();
  return Date.now() - at < WINDOW_MS;
}

export function makeSender({ base44, clinic }) {
  return async function send({ phone, conversationId, body, template, sender = "bot", channel = null }) {
    const sr = base44.asServiceRole;
    let status = "simulated";
    let error = null;

    const resolvedChannel = channel || "simulator";
    let waMessageId = null;

    if (resolvedChannel === "whatsapp_cloud" || resolvedChannel === "instagram") {
      // التوكن يعيش في أسرار Base44 (WHATSAPP_ACCESS_TOKEN) — لا يُقرأ أبدًا من
      // سجل العيادة (P0-6). ملاحظة: السر على مستوى التطبيق كله، مش لكل عيادة.
      const token = secrets.get("WHATSAPP_ACCESS_TOKEN");
      if (!clinic.whatsapp_phone_number_id || !token) {
        status = "not_configured";
      } else if (!template && !(await insideWindow(sr, conversationId))) {
        status = "failed";
        error = "outside_24h_window: النص الحر مرفوض بعد 24 ساعة — محتاج قالب معتمد";
      } else {
        try {
          const payload = template
            ? {
                messaging_product: "whatsapp",
                to: phone,
                type: "template",
                template: templatePayload(template),
              }
            : {
                messaging_product: "whatsapp",
                to: phone,
                type: "text",
                text: { body },
              };
          const res = await fetch(
            `https://graph.facebook.com/v21.0/${clinic.whatsapp_phone_number_id}/messages`,
            {
              method: "POST",
              headers: {
                Authorization: `Bearer ${token}`,
                "Content-Type": "application/json",
              },
              body: JSON.stringify(payload),
            },
          );
          status = res.ok ? "sent" : "failed";
          if (res.ok) {
            // نحفظ id رسالة ميتا عشان الويبهوك يطابق تحديثات التوصيل/القراءة (P0-2).
            try {
              const data = await res.json();
              waMessageId = data?.messages?.[0]?.id || null;
            } catch {
              waMessageId = null;
            }
          } else {
            error = `HTTP ${res.status}`;
          }
        } catch (e) {
          status = "failed";
          error = String(e?.message || e);
        }
      }
    }

    return sr.entities.Message.create({
      clinic_id: clinic.id,
      conversation_id: conversationId || null,
      direction: "out",
      sender,
      body,
      channel: resolvedChannel,
      status,
      error,
      wa_message_id: waMessageId,
    });
  };
}