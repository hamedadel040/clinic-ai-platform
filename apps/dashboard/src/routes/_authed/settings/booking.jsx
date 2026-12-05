import { createFileRoute } from "@tanstack/react-router";
import ListEditor from "@/components/app/ListEditor";
import useClinicForm from "@/components/app/settings/useClinicForm";
import { Field, SectionCard, SettingsHead, inputClass } from "@/components/app/settings/fields";
import { useLang } from "@/lib/i18n";

export const Route = createFileRoute("/_authed/settings/booking")({
  component: BookingSettings,
});

function BookingSettings() {
  const { form, set, canManage, saving, save } = useClinicForm();
  const { t } = useLang();
  if (!form) return null;

  // The backend agent reads `weekday` (Python: Monday = 0) from
  // working_hours; the editor's day picker is JS-indexed (Sunday = 0).
  // Convert at the boundary so a saved "الأحد" is really Sunday.
  const hoursForEditor = (form.working_hours || []).map((r) => ({
    ...r,
    day: r.weekday != null ? (r.weekday + 1) % 7 : (r.day ?? 0),
  }));
  const setHoursFromEditor = (rows) =>
    set(
      "working_hours",
      rows.map((r) => ({ weekday: (Number(r.day ?? 0) + 6) % 7, open: r.open || "", close: r.close || "" })),
    );

  const submit = () =>
    save({
      // The backend replaces the whole list and 422s if any row has no
      // name — drop blank rows the editor added instead of failing the save.
      services: (form.services || []).filter((s) => String(s.name || "").trim()),
      doctors: (form.doctors || []).filter((d) => String(d.name || "").trim()),
      working_hours: (form.working_hours || []).map((r) => ({
        weekday: r.weekday != null ? r.weekday : (Number(r.day ?? 0) + 6) % 7,
        open: r.open || "",
        close: r.close || "",
      })),
      booking_link_url: form.booking_link_url || "",
      review_link: form.review_link || "",
    });

  return (
    <div>
      <SettingsHead
        title={t("set.nav_booking")}
        subtitle={t("set.booking_subtitle")}
        onSave={submit}
        pending={saving}
        canManage={canManage}
      />

      <div className="grid gap-3 lg:grid-cols-2">
        <SectionCard title={t("set.booking_services_title")}>
          <ListEditor
            items={form.services || []}
            onChange={(v) => set("services", v)}
            fields={[
              { key: "name", placeholder: t("set.service_name_ph") },
              { key: "price", type: "number", placeholder: t("set.service_price_ph") },
            ]}
            addLabel={t("set.service_add")}
          />
        </SectionCard>

        <SectionCard title={t("set.booking_doctors_title")}>
          <ListEditor
            items={form.doctors || []}
            onChange={(v) => set("doctors", v)}
            fields={[
              { key: "name", placeholder: t("set.doctor_name_ph") },
              { key: "title", placeholder: t("set.doctor_title_ph") },
            ]}
            addLabel={t("set.doctor_add")}
          />
        </SectionCard>

        <SectionCard title={t("set.booking_hours_title")}>
          <ListEditor
            items={hoursForEditor}
            onChange={setHoursFromEditor}
            fields={[
              { key: "day", type: "day" },
              { key: "open", type: "time" },
              { key: "close", type: "time" },
            ]}
            addLabel={t("set.hours_add")}
          />
        </SectionCard>

        <SectionCard title={t("set.booking_links_title")} className="lg:col-span-2">
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label={t("set.booking_link_label")}>
              <input
                className={inputClass}
                dir="ltr"
                value={form.booking_link_url || ""}
                onChange={(e) => set("booking_link_url", e.target.value)}
              />
            </Field>
            <Field label={t("set.review_link_label")}>
              <input
                className={inputClass}
                dir="ltr"
                value={form.review_link || ""}
                onChange={(e) => set("review_link", e.target.value)}
              />
            </Field>
          </div>
        </SectionCard>
      </div>
    </div>
  );
}