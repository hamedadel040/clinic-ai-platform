import { createFileRoute } from "@tanstack/react-router";
import { useQuery } from "@tanstack/react-query";
import { useClinic } from "@/components/app/ClinicContext";
import useClinicForm from "@/components/app/settings/useClinicForm";
import { Field, SectionCard, SettingsHead, inputClass } from "@/components/app/settings/fields";
import { API_URL, getWhatsappStatus } from "@/lib/api";
import { useLang } from "@/lib/i18n";

export const Route = createFileRoute("/_authed/settings/whatsapp")({
  component: WhatsappSettings,
});

function WhatsappSettings() {
  const { form, set, canManage, saving, save } = useClinicForm();
  const { clinic } = useClinic();
  const { t } = useLang();

  // The connection status is the SAME answer the delivery worker uses
  // (GET /api/clinics/{id}/whatsapp/status, review-2 item 6) — the
  // screen can never show "connected" while the worker skips for no
  // credentials. The query key carries the clinic's updated_at so a
  // save (which bumps it) refetches the status right away.
  const statusQuery = useQuery({
    queryKey: ["whatsapp-status", clinic?.id, form?.updated_at],
    queryFn: () => getWhatsappStatus({ data: { clinicId: clinic.id } }),
    enabled: !!clinic?.id,
  });
  const status = statusQuery.data;

  if (!form) return null;

  const submit = () =>
    save({
      whatsapp_phone_number_id: form.whatsapp_phone_number_id || "",
      whatsapp_display: form.whatsapp_display || "",
    });

  // The webhook lives on the backend now (Railway), not on this dashboard:
  // POST /webhooks/whatsapp (see services/backend/API-CONTRACT.md).
  const webhookUrl = `${API_URL}/webhooks/whatsapp`;

  const statusMessage = !status
    ? null
    : status.reason === "connected"
      ? t("set.wa_connected")
      : status.reason === "no_token"
        ? t("set.wa_no_token")
        : status.reason === "number_mismatch"
          ? t("set.wa_mismatch")
          : t("set.wa_no_number");

  return (
    <div>
      <SettingsHead
        title={t("set.nav_whatsapp")}
        subtitle={t("set.wa_subtitle")}
        onSave={submit}
        pending={saving}
        canManage={canManage}
      />

      {status && (
        <div
          className={`mb-3 rounded-lg px-3 py-2 text-[15px] leading-6 ${
            status.connected
              ? "bg-emerald-500/10 text-emerald-700 dark:text-emerald-400"
              : "bg-amber-500/10 text-amber-700 dark:text-amber-400"
          }`}
        >
          <div className="font-medium">
            {t("set.wa_status_title")}: {statusMessage}
          </div>
          {status.connected && status.phone_number_id && (
            <div dir="ltr" className="mt-1 text-[13px]">
              {t("set.wa_sending_from")} {status.phone_number_id}
            </div>
          )}
          {status.reason === "number_mismatch" && (
            <div dir="ltr" className="mt-1 space-y-0.5 text-[13px]">
              <div>
                {t("set.wa_saved_number")} {status.saved_phone_number_id}
              </div>
              <div>
                {t("set.wa_connected_number")} {status.credential_phone_number_id}
              </div>
            </div>
          )}
        </div>
      )}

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
