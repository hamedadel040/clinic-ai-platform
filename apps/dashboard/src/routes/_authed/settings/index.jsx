import { createFileRoute } from "@tanstack/react-router";
import useClinicForm from "@/components/app/settings/useClinicForm";
import { Field, SectionCard, SettingsHead, inputClass } from "@/components/app/settings/fields";

export const Route = createFileRoute("/_authed/settings/")({
  component: GeneralSettings,
});

const TIMEZONES = ["Asia/Riyadh", "Asia/Dubai", "Africa/Cairo", "UTC"];
const SPECIALTIES = [
  { v: "dental", l: "أسنان" },
  { v: "derma", l: "جلدية وتجميل" },
];
const SIZES = [
  { v: "solo", l: "عيادة دكتور واحد" },
  { v: "center", l: "مركز فيه كذا دكتور" },
  { v: "group", l: "مجموعة بفروع" },
];
const STATUSES = [
  { v: "active", l: "نشطة" },
  { v: "paused", l: "موقوفة" },
  { v: "draft", l: "مسودة" },
];

function GeneralSettings() {
  const { form, set, canManage, saving, save } = useClinicForm();
  if (!form) return null;

  const submit = () =>
    save({
      name: form.name || "",
      group_name: form.group_name || "",
      specialty: form.specialty || "dental",
      size: form.size || "solo",
      status: form.status || "active",
      timezone: form.timezone || "Asia/Riyadh",
      currency: form.currency || "SAR",
      retention_days: Number(form.retention_days) || 30,
    });

  return (
    <div>
      <SettingsHead
        title="عام"
        subtitle="المعلومات الأساسية للعيادة — بتظهر للبوت وفي كل التقارير."
        onSave={submit}
        pending={saving}
        canManage={canManage}
      />

      <div className="grid gap-3 lg:grid-cols-2">
        <SectionCard title="بيانات العيادة">
          <div className="space-y-3">
            <Field label="اسم العيادة">
              <input className={inputClass} value={form.name || ""} onChange={(e) => set("name", e.target.value)} />
            </Field>
            <Field label="المجموعة / الفرع" hint="لو العيادة فرع من مجموعة">
              <input
                className={inputClass}
                value={form.group_name || ""}
                onChange={(e) => set("group_name", e.target.value)}
              />
            </Field>
            <div className="grid grid-cols-2 gap-3">
              <Field label="التخصص">
                <select
                  className={inputClass}
                  value={form.specialty || "dental"}
                  onChange={(e) => set("specialty", e.target.value)}
                >
                  {SPECIALTIES.map((s) => (
                    <option key={s.v} value={s.v}>
                      {s.l}
                    </option>
                  ))}
                </select>
              </Field>
              <Field label="حجم العيادة">
                <select className={inputClass} value={form.size || "solo"} onChange={(e) => set("size", e.target.value)}>
                  {SIZES.map((s) => (
                    <option key={s.v} value={s.v}>
                      {s.l}
                    </option>
                  ))}
                </select>
              </Field>
            </div>
            <Field label="حالة العيادة" hint="الموقوفة بتوقف ردود البوت مؤقتًا">
              <select
                className={inputClass}
                value={form.status || "active"}
                onChange={(e) => set("status", e.target.value)}
              >
                {STATUSES.map((s) => (
                  <option key={s.v} value={s.v}>
                    {s.l}
                  </option>
                ))}
              </select>
            </Field>
          </div>
        </SectionCard>

        <SectionCard title="التوقيت والخصوصية">
          <div className="space-y-3">
            <div className="grid grid-cols-2 gap-3">
              <Field label="التوقيت">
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
              <Field label="العملة">
                <input
                  className={inputClass}
                  value={form.currency || "SAR"}
                  onChange={(e) => set("currency", e.target.value)}
                />
              </Field>
            </div>
            <Field label="مدة الاحتفاظ بالرسايل (أيام)" hint="الرسايل المتبعتة للموديل الخارجي — أقل بيانات ممكنة">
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
    </div>
  );
}