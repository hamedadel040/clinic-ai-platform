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

  // Per-doctor schedules use the same conversion. `form.doctors` is
  // always kept in API form (Python weekday; days_off as "YYYY-MM-DD"
  // strings) and `doctorsEditor` is the derived editor form (JS day;
  // days_off as {date} rows for the ListEditor) — every doctor edit
  // goes through setDoctorsEditor so the two never drift apart.
  const doctorsEditor = (form.doctors || []).map((d) => ({
    ...d,
    working_hours: (d.working_hours || []).map((r) => ({
      ...r,
      day: r.weekday != null ? (r.weekday + 1) % 7 : (r.day ?? 0),
    })),
    days_off: (d.days_off || []).map((x) => (typeof x === "string" ? { date: x } : x)),
  }));
  const setDoctorsEditor = (rows) =>
    set(
      "doctors",
      rows.map((d) => ({
        ...d,
        working_hours: (d.working_hours || []).map((r) => ({
          weekday: (Number(r.day ?? 0) + 6) % 7,
          open: r.open || "",
          close: r.close || "",
        })),
        days_off: (d.days_off || []).map((r) => (typeof r === "string" ? r : r.date)).filter(Boolean),
      })),
    );
  const updateDoctorSchedule = (index, key, value) =>
    setDoctorsEditor(doctorsEditor.map((d, i) => (i === index ? { ...d, [key]: value } : d)));

  const submit = () =>
    save({
      // The backend replaces the whole list and 422s if any row has no
      // name — drop blank rows the editor added instead of failing the save.
      services: (form.services || []).filter((s) => String(s.name || "").trim()),
      doctors: (form.doctors || [])
        .filter((d) => String(d.name || "").trim())
        .map((d) => ({
          ...d,
          // Hours/days-off ride on the row; the backend validates the
          // hours (weekday 0-6, HH:MM) and the days off (YYYY-MM-DD)
          // and persists them with the doctor.
          working_hours: (d.working_hours || []).map((r) => ({
            weekday: r.weekday != null ? r.weekday : (Number(r.day ?? 0) + 6) % 7,
            open: r.open || "",
            close: r.close || "",
          })),
          days_off: (d.days_off || []).map((x) => (typeof x === "string" ? x : x.date)).filter(Boolean),
        })),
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
              { key: "duration_minutes", type: "number", min: 5, placeholder: t("set.service_duration_ph") },
            ]}
            addLabel={t("set.service_add")}
          />
          <p className="mt-2 text-[13px] leading-6 text-muted-foreground">{t("set.service_duration_hint")}</p>
        </SectionCard>

        <SectionCard title={t("set.booking_doctors_title")}>
          <ListEditor
            items={doctorsEditor}
            onChange={setDoctorsEditor}
            fields={[
              { key: "name", placeholder: t("set.doctor_name_ph") },
              { key: "title", placeholder: t("set.doctor_title_ph") },
            ]}
            addLabel={t("set.doctor_add")}
          />
        </SectionCard>

        <SectionCard title={t("set.doctor_schedule_title")} description={t("set.doctor_schedule_hint")} className="lg:col-span-2">
          {doctorsEditor.length === 0 && (
            <div className="rounded-xl bg-muted/60 px-3 py-4 text-center text-[13px] text-muted-foreground">
              {t("set.doctor_schedule_empty")}
            </div>
          )}
          <div className="space-y-4">
            {doctorsEditor.map((doctor, index) => (
              <div key={doctor.id || index} className="rounded-xl border border-border p-3">
                <div className="text-[15px] font-medium">{doctor.name || t("set.doctor_name_ph")}</div>
                <div className="mt-3 grid gap-3 lg:grid-cols-2">
                  <div>
                    <div className="mb-1.5 text-[13px] font-medium text-foreground/80">{t("set.doctor_hours_title")}</div>
                    <ListEditor
                      items={doctor.working_hours || []}
                      onChange={(v) => updateDoctorSchedule(index, "working_hours", v)}
                      fields={[
                        { key: "day", type: "day" },
                        { key: "open", type: "time" },
                        { key: "close", type: "time" },
                      ]}
                      addLabel={t("set.hours_add")}
                    />
                  </div>
                  <div>
                    <div className="mb-1.5 text-[13px] font-medium text-foreground/80">{t("set.doctor_days_off_title")}</div>
                    <ListEditor
                      items={doctor.days_off || []}
                      onChange={(v) => updateDoctorSchedule(index, "days_off", v)}
                      fields={[{ key: "date", type: "date" }]}
                      addLabel={t("set.days_off_add")}
                    />
                  </div>
                </div>
              </div>
            ))}
          </div>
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
