import { createFileRoute } from "@tanstack/react-router";
import useClinicForm from "@/components/app/settings/useClinicForm";
import { Field, SectionCard, SettingsHead, inputClass } from "@/components/app/settings/fields";
import { API_URL } from "@/lib/api";

export const Route = createFileRoute("/_authed/settings/whatsapp")({
  component: WhatsappSettings,
});

function WhatsappSettings() {
  const { form, set, canManage, saving, save } = useClinicForm();

  if (!form) return null;

  const submit = () =>
    save({
      whatsapp_phone_number_id: form.whatsapp_phone_number_id || "",
      whatsapp_display: form.whatsapp_display || "",
    });

  // The webhook lives on the backend now (Railway), not on this dashboard:
  // POST /webhooks/whatsapp (see services/backend/API-CONTRACT.md).
  const webhookUrl = `${API_URL}/webhooks/whatsapp`;

  return (
    <div>
      <SettingsHead
        title="واتساب"
        subtitle="ربط رقم الواتساب عبر WhatsApp Cloud API."
        onSave={submit}
        pending={saving}
        canManage={canManage}
      />

      <div className="grid gap-4 lg:grid-cols-2">
        <SectionCard title="بيانات الحساب">
          <div className="space-y-3">
            <Field label="Phone Number ID">
              <input
                className={inputClass}
                dir="ltr"
                value={form.whatsapp_phone_number_id || ""}
                onChange={(e) => set("whatsapp_phone_number_id", e.target.value)}
                placeholder="1234567890"
              />
            </Field>
            <Field label="اسم العرض">
              <input
                className={inputClass}
                value={form.whatsapp_display || ""}
                onChange={(e) => set("whatsapp_display", e.target.value)}
              />
            </Field>
            <div className="rounded-lg bg-black/[0.02] px-3 py-2 text-[11.5px] leading-6 text-muted-foreground">
              توكن الوصول (Access Token) لا يظهر هنا أبدًا ولا يُحفَظ في المتصفح ولا على سجل العيادة —
              مكانه متغير بيئة على سيرفر الباكند باسم WHATSAPP_ACCESS_TOKEN، ويُقرأ في السيرفر فقط.
            </div>
          </div>
        </SectionCard>

        <SectionCard title="الويبهوك">
          <div className="rounded-lg bg-white p-3">
            <div className="text-[10.5px] text-muted-foreground">Webhook URL (Meta → WhatsApp → Configuration)</div>
            <code className="mt-1 block truncate font-mono text-[10.5px]" dir="ltr">
              {webhookUrl}
            </code>
            <div className="mt-2 text-[10.5px] leading-6 text-muted-foreground">
              الأسرار المطلوبة على سيرفر الباكند: <b>WHATSAPP_APP_SECRET</b> (للتحقق من التوقيع) و
              <b> WHATSAPP_VERIFY_TOKEN</b> (للتحقق من الويبهوك) و<b> WHATSAPP_ACCESS_TOKEN</b>{" "}
              (توكن الإرسال — يُقرأ في السيرفر فقط). من غيرهم الطلبات بترجع 503 أو الرسايل بتتسجل
              not_configured.
            </div>
          </div>
        </SectionCard>
      </div>
    </div>
  );
}
