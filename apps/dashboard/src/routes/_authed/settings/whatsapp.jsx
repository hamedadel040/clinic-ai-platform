import { createFileRoute } from "@tanstack/react-router";
import { useEffect, useState } from "react";
import useClinicForm from "@/components/app/settings/useClinicForm";
import { Field, SectionCard, SettingsHead, inputClass } from "@/components/app/settings/fields";

export const Route = createFileRoute("/_authed/settings/whatsapp")({
  component: WhatsappSettings,
});

function WhatsappSettings() {
  const { form, set, canManage, saving, save } = useClinicForm();
  const [origin, setOrigin] = useState("");
  // مسودة التوكن المحلية بس — لا تُرسَل للسيرفر أبدًا ولا تُحفَظ في سجل العيادة.
  // تُستخدم لتوليد أمر الحفظ في أسرار Base44 ونسخه (P0-6).
  const [tokenDraft, setTokenDraft] = useState("");
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    setOrigin(window.location.origin);
  }, []);

  if (!form) return null;

  const submit = () =>
    save({
      whatsapp_phone_number_id: form.whatsapp_phone_number_id || "",
      whatsapp_display: form.whatsapp_display || "",
    });

  const copySaveCommand = async () => {
    const token = tokenDraft.trim();
    if (!token) return;
    try {
      await navigator.clipboard.writeText(
        `base44 secrets set WHATSAPP_ACCESS_TOKEN ${token}`,
      );
      setCopied(true);
      setTokenDraft("");
      setTimeout(() => setCopied(false), 3000);
    } catch {
      // النسخ التلقائي فشل — الأمر ظاهر تحت الحقل للنسخ اليدوي
    }
  };

  const webhookUrl = `${origin}/api/whatsapp/webhook`;

  return (
    <div>
      <SettingsHead
        title="واتساب"
        subtitle="ربط رقم الواتساب عبر WhatsApp Cloud API."
        onSave={submit}
        pending={saving}
        canManage={canManage}
      />

      <div className="grid gap-3 lg:grid-cols-2">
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
            <Field
              label="Access Token"
              hint="التوكن لا يُحفَظ في سجل العيادة أبدًا — مكانه أسرار Base44 باسم WHATSAPP_ACCESS_TOKEN. الصق التوكن هنا لتوليد أمر الحفظ، ثم نفّذه في التيرمينال (أو ضعه من لوحة Base44 ← Settings ← Secrets). التوكن لا يغادر متصفحك."
            >
              <input
                type="password"
                className={inputClass}
                dir="ltr"
                value={tokenDraft}
                onChange={(e) => setTokenDraft(e.target.value)}
                placeholder="EAAG…"
                autoComplete="off"
              />
              <button
                type="button"
                className="mt-2 rounded-md border px-3 py-1.5 text-xs font-medium disabled:opacity-50"
                disabled={!tokenDraft.trim()}
                onClick={copySaveCommand}
              >
                {copied ? "اتنسخ ✓ — نفّذ الأمر في التيرمينال" : "نسخ أمر الحفظ إلى أسرار Base44"}
              </button>
              <div className="mt-2 break-all rounded bg-muted p-2 font-mono text-[10.5px]" dir="ltr">
                base44 secrets set WHATSAPP_ACCESS_TOKEN &lt;token&gt;
              </div>
            </Field>
            <Field label="اسم العرض">
              <input
                className={inputClass}
                value={form.whatsapp_display || ""}
                onChange={(e) => set("whatsapp_display", e.target.value)}
              />
            </Field>
          </div>
        </SectionCard>

        <SectionCard title="الويبهوك">
          <div className="rounded-lg bg-white p-3">
            <div className="text-[10.5px] text-muted-foreground">Webhook URL (Meta → WhatsApp → Configuration)</div>
            <code className="mt-1 block truncate font-mono text-[10.5px]" dir="ltr">
              {webhookUrl}
            </code>
            <div className="mt-2 text-[10.5px] leading-6 text-muted-foreground">
              الأسرار المطلوبة في Settings → Secrets: <b>WHATSAPP_APP_SECRET</b> (للتحقق من التوقيع) و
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