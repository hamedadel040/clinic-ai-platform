import { createFileRoute } from "@tanstack/react-router";
import useClinicForm from "@/components/app/settings/useClinicForm";
import { Field, SectionCard, SettingsHead, inputClass } from "@/components/app/settings/fields";
import { API_URL } from "@/lib/api";
import { useLang } from "@/lib/i18n";

export const Route = createFileRoute("/_authed/settings/whatsapp")({
  component: WhatsappSettings,
});

function WhatsappSettings() {
  const { form, set, canManage, saving, save } = useClinicForm();
  const { t } = useLang();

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
        title={t("set.nav_whatsapp")}
        subtitle={t("set.wa_subtitle")}
        onSave={submit}
        pending={saving}
        canManage={canManage}
      />

      <div className="grid gap-3 lg:grid-cols-2">
        <SectionCard title={t("set.wa_account_title")}>
          <div className="space-y-3">
            <Field label={t("set.wa_phone_id")}>
              <input
                className={inputClass}
                dir="ltr"
                value={form.whatsapp_phone_number_id || ""}
                onChange={(e) => set("whatsapp_phone_number_id", e.target.value)}
                placeholder="1234567890"
              />
            </Field>
            <Field label={t("set.wa_display_name")}>
              <input
                className={inputClass}
                value={form.whatsapp_display || ""}
                onChange={(e) => set("whatsapp_display", e.target.value)}
              />
            </Field>
            <div className="rounded-lg bg-muted/60 px-3 py-2 text-[15px] leading-6 text-muted-foreground">
              {t("set.wa_token_note")}
            </div>
          </div>
        </SectionCard>

        <SectionCard title={t("set.wa_webhook_title")}>
          <div className="rounded-lg bg-card p-3">
            <div className="text-[13px] text-muted-foreground">{t("set.wa_webhook_url_label")}</div>
            <code className="mt-1 block truncate font-mono text-[13px]" dir="ltr">
              {webhookUrl}
            </code>
            <div className="mt-2 text-[13px] leading-6 text-muted-foreground">
              {t("set.wa_secrets_a")} <b>WHATSAPP_APP_SECRET</b> {t("set.wa_secrets_b")}{" "}
              <b>WHATSAPP_VERIFY_TOKEN</b> {t("set.wa_secrets_c")} <b>WHATSAPP_ACCESS_TOKEN</b>{" "}
              {t("set.wa_secrets_d")}
            </div>
          </div>
        </SectionCard>
      </div>
    </div>
  );
}
