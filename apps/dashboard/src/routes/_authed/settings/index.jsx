import { createFileRoute } from "@tanstack/react-router";
import useClinicForm from "@/components/app/settings/useClinicForm";
import { Field, SectionCard, SettingsHead, inputClass } from "@/components/app/settings/fields";
import { useLang } from "@/lib/i18n";

export const Route = createFileRoute("/_authed/settings/")({
  component: GeneralSettings,
});

const TIMEZONES = [
  "Asia/Riyadh",
  "Asia/Dubai",
  "Asia/Qatar",
  "Asia/Kuwait",
  "America/New_York",
  "Europe/London",
  "Europe/Berlin",
  "Europe/Paris",
  "Africa/Cairo",
  "UTC",
];
// Target markets only — no Egypt. Picking a country sets the agent's
// dialect automatically (and fills timezone + currency); the dialect
// itself is never picked separately.
const COUNTRIES = [
  { v: "sa", key: "set.country_sa", tz: "Asia/Riyadh", currency: "SAR", dialect: "saudi" },
  { v: "ae", key: "set.country_ae", tz: "Asia/Dubai", currency: "AED", dialect: "emirati" },
  { v: "qa", key: "set.country_qa", tz: "Asia/Qatar", currency: "QAR", dialect: "gulf" },
  { v: "kw", key: "set.country_kw", tz: "Asia/Kuwait", currency: "KWD", dialect: "gulf" },
  { v: "us", key: "set.country_us", tz: "America/New_York", currency: "USD", dialect: "gulf" },
  { v: "gb", key: "set.country_gb", tz: "Europe/London", currency: "GBP", dialect: "gulf" },
  { v: "de", key: "set.country_de", tz: "Europe/Berlin", currency: "EUR", dialect: "gulf" },
  { v: "fr", key: "set.country_fr", tz: "Europe/Paris", currency: "EUR", dialect: "gulf" },
];
const SPECIALTIES = [
  { v: "dental", key: "cat.specialty.dental" },
  { v: "derma", key: "cat.specialty.derma" },
];
const SIZES = [
  { v: "solo", key: "set.size_solo" },
  { v: "center", key: "set.size_center" },
];
const STATUSES = [
  { v: "active", key: "set.status_active" },
  { v: "paused", key: "set.status_paused" },
  { v: "draft", key: "set.status_draft" },
];

function GeneralSettings() {
  const { form, set, canManage, saving, save } = useClinicForm();
  const { t } = useLang();
  if (!form) return null;

  const country = COUNTRIES.find((c) => c.v === (form.country || "sa")) || COUNTRIES[0];

  // Changing the country fills timezone + currency from the same row
  // (the user can still change either afterwards) and the dialect
  // follows on the server when the save lands.
  const onCountry = (code) => {
    const next = COUNTRIES.find((c) => c.v === code) || COUNTRIES[0];
    set("country", next.v);
    set("timezone", next.tz);
    set("currency", next.currency);
  };

  const submit = () =>
    save({
      name: form.name || "",
      specialty: form.specialty || "dental",
      size: form.size || "solo",
      status: form.status || "active",
      country: form.country || "sa",
      timezone: form.timezone || "Asia/Riyadh",
      currency: form.currency || "SAR",
      retention_days: Number(form.retention_days) || 30,
    });

  return (
    <div>
      <SettingsHead
        title={t("set.nav_general")}
        subtitle={t("set.general_subtitle")}
        onSave={submit}
        pending={saving}
        canManage={canManage}
      />

      <div className="grid gap-3 lg:grid-cols-2">
        <SectionCard title={t("set.general_clinic_title")}>
          <div className="space-y-3">
            <Field label={t("set.clinic_name")}>
              <input className={inputClass} value={form.name || ""} onChange={(e) => set("name", e.target.value)} />
            </Field>
            <div className="grid grid-cols-2 gap-3">
              <Field label={t("set.clinic_specialty")}>
                <select
                  className={inputClass}
                  value={form.specialty || "dental"}
                  onChange={(e) => set("specialty", e.target.value)}
                >
                  {SPECIALTIES.map((s) => (
                    <option key={s.v} value={s.v}>
                      {t(s.key)}
                    </option>
                  ))}
                </select>
              </Field>
              <Field label={t("set.clinic_size")}>
                <select className={inputClass} value={form.size || "solo"} onChange={(e) => set("size", e.target.value)}>
                  {SIZES.map((s) => (
                    <option key={s.v} value={s.v}>
                      {t(s.key)}
                    </option>
                  ))}
                </select>
              </Field>
            </div>
            <Field label={t("set.country_label")} hint={t("set.country_hint")}>
              <select
                className={inputClass}
                value={form.country || "sa"}
                onChange={(e) => onCountry(e.target.value)}
              >
                {COUNTRIES.map((c) => (
                  <option key={c.v} value={c.v}>
                    {t(c.key)}
                  </option>
                ))}
              </select>
              <p className="mt-1 text-[13px] leading-6 text-muted-foreground">
                {t("set.country_dialect_line", {
                  country: t(country.key),
                  dialect: t(`set.dialect_${country.dialect}`),
                })}
              </p>
            </Field>
            <Field label={t("set.clinic_status")} hint={t("set.clinic_status_hint")}>
              <select
                className={inputClass}
                value={form.status || "active"}
                onChange={(e) => set("status", e.target.value)}
              >
                {STATUSES.map((s) => (
                  <option key={s.v} value={s.v}>
                    {t(s.key)}
                  </option>
                ))}
              </select>
            </Field>
          </div>
        </SectionCard>

        <SectionCard title={t("set.tz_privacy_title")}>
          <div className="space-y-3">
            <div className="grid grid-cols-2 gap-3">
              <Field label={t("set.timezone")}>
                <select
                  className={inputClass}
                  value={form.timezone || "Asia/Riyadh"}
                  onChange={(e) => set("timezone", e.target.value)}
                >
                  {TIMEZONES.map((tz) => (
                    <option key={tz} value={tz}>
                      {tz}
                    </option>
                  ))}
                </select>
              </Field>
              <Field label={t("set.currency")}>
                <input
                  className={inputClass}
                  value={form.currency || "SAR"}
                  onChange={(e) => set("currency", e.target.value)}
                />
              </Field>
            </div>
            <Field label={t("set.retention")} hint={t("set.retention_hint")}>
              <input
                type="number"
                className={inputClass}
                value={form.retention_days ?? 30}
                onChange={(e) => set("retention_days", Number(e.target.value))}
              />
            </Field>
          </div>
        </SectionCard>
      </div>

      {/* Danger zone: destructive actions live in a separate card at the
          bottom, with the consequence spelled out. Pausing stops every
          bot reply on WhatsApp immediately; nothing is deleted. */}
      <section className="mt-3 rounded-2xl border border-destructive/40 bg-card p-4">
        <h2 className="font-heading text-base font-semibold text-destructive">{t("set.danger_title")}</h2>
        <p className="mt-1 text-[15px] leading-7 text-muted-foreground">
          {form.status === "paused" ? t("set.danger_paused") : t("set.danger_active")}
        </p>
        <div className="mt-4">
          <button
            onClick={() => {
              const next = form.status === "paused" ? "active" : "paused";
              save({
                name: form.name || "",
                specialty: form.specialty || "dental",
                size: form.size || "solo",
                status: next,
                country: form.country || "sa",
                timezone: form.timezone || "Asia/Riyadh",
                currency: form.currency || "SAR",
                retention_days: Number(form.retention_days) || 30,
              });
            }}
            disabled={saving || !canManage}
            className="inline-flex items-center gap-2 rounded-full border border-destructive/40 px-5 py-3 text-[15px] font-medium text-destructive transition-colors hover:bg-destructive/10 disabled:opacity-50"
          >
            {form.status === "paused" ? t("set.danger_resume") : t("set.danger_pause")}
          </button>
        </div>
      </section>
    </div>
  );
}