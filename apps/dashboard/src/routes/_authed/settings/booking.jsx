import { createFileRoute } from "@tanstack/react-router";
import ListEditor from "@/components/app/ListEditor";
import useClinicForm from "@/components/app/settings/useClinicForm";
import { Field, SectionCard, SettingsHead, inputClass } from "@/components/app/settings/fields";

export const Route = createFileRoute("/_authed/settings/booking")({
  component: BookingSettings,
});

function BookingSettings() {
  const { form, set, canManage, saving, save } = useClinicForm();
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
      branches: form.branches || [],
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
        title="الخدمات والمواعيد"
        subtitle="الخدمات والأسعار والأطباء وساعات العمل — دي اللي البوت بيحجز منها."
        onSave={submit}
        pending={saving}
        canManage={canManage}
      />

      <div className="grid gap-3 lg:grid-cols-2">
        <SectionCard title="الخدمات والأسعار">
          <ListEditor
            items={form.services || []}
            onChange={(v) => set("services", v)}
            fields={[
              { key: "name", placeholder: "اسم الخدمة" },
              { key: "price", type: "number", placeholder: "السعر" },
            ]}
            addLabel="إضافة خدمة"
          />
        </SectionCard>

        <SectionCard title="الأطباء" description="أكثر من دكتور يحتاج موديول «أطباء متعددين» — من غيره البوت بيستخدم أول دكتور بس.">
          <ListEditor
            items={form.doctors || []}
            onChange={(v) => set("doctors", v)}
            fields={[
              { key: "name", placeholder: "اسم الدكتور" },
              { key: "title", placeholder: "التخصص" },
            ]}
            addLabel="إضافة دكتور"
          />
        </SectionCard>

        <SectionCard title="ساعات العمل">
          <ListEditor
            items={hoursForEditor}
            onChange={setHoursFromEditor}
            fields={[
              { key: "day", type: "day" },
              { key: "open", type: "time" },
              { key: "close", type: "time" },
            ]}
            addLabel="إضافة يوم"
          />
        </SectionCard>

        <SectionCard title="الفروع">
          <ListEditor
            items={form.branches || []}
            onChange={(v) => set("branches", v)}
            fields={[{ key: "name", placeholder: "اسم الفرع" }]}
            addLabel="إضافة فرع"
          />
        </SectionCard>

        <SectionCard title="الروابط" className="lg:col-span-2">
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="لينك الحجز (booking_link)">
              <input
                className={inputClass}
                dir="ltr"
                value={form.booking_link_url || ""}
                onChange={(e) => set("booking_link_url", e.target.value)}
              />
            </Field>
            <Field label="لينك تقييم جوجل">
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