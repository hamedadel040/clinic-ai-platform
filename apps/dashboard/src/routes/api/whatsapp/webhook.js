import { createFileRoute } from "@tanstack/react-router";
import { secrets } from "base44:runtime";
import { createClientFromRequest } from "@base44/sdk";
import { asArray } from "@/lib/core/adapters.server";
import { runAgentTurn } from "@/lib/core/orchestrator.server";

async function hmacHex(secret, raw) {
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    enc.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const sig = await crypto.subtle.sign("HMAC", key, enc.encode(raw));
  return [...new Uint8Array(sig)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function signatureValid(raw, header, secret) {
  if (!header || !header.startsWith("sha256=")) return false;
  const expected = header.slice(7);
  const actual = await hmacHex(secret, raw);
  if (actual.length !== expected.length) return false;
  let diff = 0;
  for (let i = 0; i < actual.length; i += 1) diff |= actual.charCodeAt(i) ^ expected.charCodeAt(i);
  return diff === 0;
}

// تسمية العرض لكل نوع رسالة غير نصية (P0-7).
function mediaLabel(message) {
  switch (message?.type) {
    case "image":
      return "[صورة]";
    case "video":
      return "[فيديو]";
    case "document":
      return "[مستند]";
    case "audio":
      return "[رسالة صوتية]";
    case "sticker":
      return "[ملصق]";
    case "location":
      return "[موقع]";
    case "contacts":
      return "[جهة اتصال]";
    case "reaction":
      return message.reaction?.emoji ? `[تفاعل ${message.reaction.emoji}]` : "[تفاعل]";
    case "interactive":
      return "[رد تفاعلي]";
    default:
      return message?.type ? `[${message.type}]` : "[رسالة]";
  }
}

// النص القابل للمعالجة من الرسالة (P0-7):
//  - نص عادي → body
//  - رد تفاعلي (زر/قائمة) → عنوان الاختيار اللي المريض داس عليه
//  - صورة/فيديو/مستند بكابشن → الكابشن
//  - غير كده → "" (وسائط بلا نص، موقع، ملصق، تفاعل، جهة اتصال)
function extractText(message) {
  if (message?.text?.body) return message.text.body;
  const interactive = message?.interactive;
  if (interactive?.type === "button_reply") return interactive.button_reply?.title || "";
  if (interactive?.type === "list_reply") return interactive.list_reply?.title || "";
  if (message?.type === "interactive") {
    return interactive?.button_reply?.title || interactive?.list_reply?.title || "";
  }
  return (
    message?.image?.caption || message?.video?.caption || message?.document?.caption || ""
  );
}

// تحديثات حالة التوصيل/القراءة من ميتا (P0-2): نطابق برسالة ميتا id اللي
// حفظناه على الرسالة الصادرة في makeSender، ونحدّث status بس للرسائل الصادرة.
async function handleStatuses(sr, clinic, statuses) {
  const map = { sent: "sent", delivered: "delivered", read: "read", failed: "failed" };
  let updated = 0;
  for (const st of statuses || []) {
    const next = map[st?.status];
    if (!next || !st?.id) continue;
    const rows = asArray(
      await sr.entities.Message.filter(
        { clinic_id: clinic.id, wa_message_id: st.id },
        { limit: 1 },
      ),
    );
    const row = rows[0];
    if (row && row.direction === "out" && row.status !== next) {
      await sr.entities.Message.update(row.id, { status: next });
      updated += 1;
    }
  }
  return updated;
}

// معالجة رسالة واردة واحدة. ترجع وسم نتيجة للعدّاد في الرد.
async function handleInboundMessage({ sr, base44, clinic, value, message }) {
  // منع المعالجة المكررة بنفس message id
  const seen = asArray(
    await sr.entities.WebhookEvent.filter(
      { clinic_id: clinic.id, wa_message_id: message.id },
      { limit: 1 },
    ),
  );
  if (seen.length) return "duplicate";

  const text = extractText(message);
  const label = mediaLabel(message);

  const event = await sr.entities.WebhookEvent.create({
    clinic_id: clinic.id,
    wa_message_id: message.id,
    status: "processed",
    phone: message.from,
    preview: (text || label).slice(0, 120),
    signature_ok: true,
  });

  try {
    const phone = message.from;

    const existing = asArray(
      await sr.entities.Conversation.filter(
        { clinic_id: clinic.id, patient_phone: phone },
        { limit: 1 },
      ),
    )[0];
    const conversation =
      existing ||
      (await sr.entities.Conversation.create({
        clinic_id: clinic.id,
        patient_phone: phone,
        patient_name: value?.contacts?.[0]?.profile?.name || null,
        channel: "whatsapp_cloud",
        state: "active",
        bot_paused: false,
        last_message_at: new Date().toISOString(),
      }));

    await sr.entities.Message.create({
      clinic_id: clinic.id,
      conversation_id: conversation.id,
      direction: "in",
      sender: "patient",
      body: text || label,
      channel: "whatsapp_cloud",
      status: "received",
      wa_message_id: message.id,
    });

    // الفويس نوت بس هو اللي بيتحول لموظف في النسخة الأولى (P0-7) — باقي
    // الوسائط بتتخزن بتسميتها الصح وبتظهر للموظف في الإنبوكس.
    if (message.type === "audio") {
      await sr.entities.Conversation.update(conversation.id, {
        bot_paused: true,
        state: "handoff",
        handoff_reason: "voice_or_media",
        last_message_at: new Date().toISOString(),
        last_preview: "[رسالة صوتية]",
      });
      return "handoff_voice";
    }

    // وسائط/تفاعل/موقع بلا نص: نخزنها ونحدّث المعاينة من غير ما نشغّل البوت
    // ومن غير تحويل لموظف — الموظف يشوفها في الإنبوكس ويرد بنفسه.
    if (!text) {
      await sr.entities.Conversation.update(conversation.id, {
        last_message_at: new Date().toISOString(),
        last_preview: label.slice(0, 120),
        ...(conversation.bot_paused ? { unread: (conversation.unread || 0) + 1 } : {}),
      });
      return "stored_media";
    }

    if (conversation.bot_paused) {
      await sr.entities.Conversation.update(conversation.id, {
        last_message_at: new Date().toISOString(),
        last_preview: text.slice(0, 120),
        unread: (conversation.unread || 0) + 1,
      });
      return "paused";
    }

    const result = await runAgentTurn({ base44, clinic, conversation, text });
    return result.handoff ? "handoff" : "replied";
  } catch (error) {
    await sr.entities.WebhookEvent.update(event.id, {
      status: "error",
      error: String(error?.message || error).slice(0, 300),
    });
    return "error";
  }
}

export const Route = createFileRoute("/api/whatsapp/webhook")({
  server: {
    handlers: {
      GET: async ({ request }) => {
        const url = new URL(request.url);
        const mode = url.searchParams.get("hub.mode");
        const token = url.searchParams.get("hub.verify_token");
        const challenge = url.searchParams.get("hub.challenge");
        const expected = secrets.get("WHATSAPP_VERIFY_TOKEN");
        if (!expected) {
          return Response.json({ error: "WHATSAPP_VERIFY_TOKEN غير مضبوط في الأسرار" }, { status: 503 });
        }
        if (mode === "subscribe" && token === expected) {
          return new Response(challenge || "ok", { status: 200 });
        }
        return new Response("forbidden", { status: 403 });
      },

      POST: async ({ request }) => {
        const appSecret = secrets.get("WHATSAPP_APP_SECRET");
        if (!appSecret) {
          return Response.json({ error: "WHATSAPP_APP_SECRET غير مضبوط في الأسرار" }, { status: 503 });
        }

        const raw = await request.text();
        const ok = await signatureValid(raw, request.headers.get("x-hub-signature-256"), appSecret);
        if (!ok) return Response.json({ error: "invalid signature" }, { status: 401 });

        let payload;
        try {
          payload = JSON.parse(raw);
        } catch {
          return Response.json({ error: "invalid json" }, { status: 400 });
        }

        const base44 = createClientFromRequest(request);
        const sr = base44.asServiceRole;

        // P0-2: ميتا بتبعت دفعات — نلف على كل entry → change → message/status،
        // مش أول رسالة بس.
        const counts = {
          processed: 0,
          duplicate: 0,
          statuses: 0,
          ignored: 0,
          errors: 0,
          handoff: 0,
          paused: 0,
        };
        for (const entry of payload?.entry || []) {
          for (const change of entry?.changes || []) {
            const value = change?.value || {};
            const phoneNumberId = value?.metadata?.phone_number_id;
            const messages = value?.messages || [];
            const statuses = value?.statuses || [];
            if (!phoneNumberId || (!messages.length && !statuses.length)) {
              counts.ignored += 1;
              continue;
            }

            const clinics = asArray(
              await sr.entities.Clinic.filter(
                { whatsapp_phone_number_id: phoneNumberId },
                { limit: 1 },
              ),
            );
            const clinic = clinics[0];
            if (!clinic) {
              for (const message of messages) {
                await sr.entities.WebhookEvent.create({
                  wa_message_id: message.id,
                  status: "ignored",
                  phone: message.from,
                  preview: "رقم واتساب غير مربوط بأي عيادة",
                  signature_ok: true,
                });
              }
              counts.ignored += messages.length;
              continue;
            }

            counts.statuses += await handleStatuses(sr, clinic, statuses);
            for (const message of messages) {
              if (!message?.id) {
                counts.ignored += 1;
                continue;
              }
              const tag = await handleInboundMessage({ sr, base44, clinic, value, message });
              if (tag === "duplicate") counts.duplicate += 1;
              else if (tag === "error") counts.errors += 1;
              else if (tag === "handoff" || tag === "handoff_voice") counts.handoff += 1;
              else if (tag === "paused") counts.paused += 1;
              else counts.processed += 1;
            }
          }
        }

        return Response.json({ ok: true, ...counts });
      },
    },
  },
});
