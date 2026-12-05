import { createFileRoute, Link } from "@tanstack/react-router";
import useClinicForm from "@/components/app/settings/useClinicForm";
import { Field, SectionCard, SettingsHead, inputClass } from "@/components/app/settings/fields";
import { ADAPTERS, ADAPTER_MAP } from "@/lib/catalog";

export const Route = createFileRoute("/_authed/settings/data")({
  component: DataSettings,
});

function DataSettings() {
  const { form, set, canManage, saving, save } = useClinicForm();
  if (!form) return null;

  const adapter = form.storage_adapter || "embedded";
  const info = ADAPTER_MAP[adapter];

  const submit = () => save({ storage_adapter: adapter, sheet_id: form.sheet_id || "" });

  return (
    <div>
      <SettingsHead
        title="مصدر البيانات"
        subtitle="الموديولات بتتكلم مع Ports بس. الـ adapter هو اللي بيعلن اللي يقدر يعمله."
        onSave={submit}
        pending={saving}
        canManage={canManage}
      />

      <div className="grid gap-3 lg:grid-cols-2">
        <SectionCard title="المصدر الحالي" className="lg:col-span-2">
          <div className="grid gap-2 sm:grid-cols-2">
            {ADAPTERS.map((a) => (
              <button
                key={a.id}
                onClick={() => canManage && set("storage_adapter", a.id)}
                className={`rounded-xl border p-3 text-right transition-colors ${
                  adapter === a.id ? "border-brand bg-brand-soft" : "border-black/10 bg-white hover:bg-black/[0.02]"
                }`}
              >
                <div className="flex items-center justify-between">
                  <span className="text-[13px] font-medium">{a.label}</span>
                  <span
                    className={`rounded-full px-2 py-0.5 text-[10px] ${
                      a.atomic ? "bg-brand-soft text-brand" : "bg-gold-soft text-[hsl(30_60%_34%)]"
                    }`}
                  >
                    {a.atomic ? "atomic" : "بدون atomic"}
                  </span>
                </div>
                <div className="mt-1 text-[11px] text-muted-foreground">{a.note}</div>
                <div className="mt-2 font-mono text-[10px] text-muted-foreground/70">
                  {a.capabilities.length} capability
                </div>
              </button>
            ))}
          </div>
          <p className="mt-3 text-[10.5px] leading-6 text-muted-foreground">
            {info?.capabilities?.length || 0} capability متاحة — الموديولات اللي محتاجة capability ناقصة بتترفض من صفحة{" "}
            <Link to="/modules" className="font-medium text-brand">
              الموديولات والباقة
            </Link>
            .
          </p>
        </SectionCard>

        {adapter === "google_sheets" && (
          <SectionCard title="ربط Google Sheets" className="lg:col-span-2">
            <div className="grid gap-3 sm:grid-cols-2">
              <Field label="Sheet ID" hint="من رابط الشيت: ‎/spreadsheets/d/«الجزء ده»/edit">
                <input
                  className={inputClass}
                  dir="ltr"
                  value={form.sheet_id || ""}
                  onChange={(e) => set("sheet_id", e.target.value)}
                  placeholder="1AbC…"
                />
              </Field>
            </div>
            <p className="mt-3 rounded-lg bg-gold-soft px-3 py-2 text-[11px] leading-6 text-[hsl(30_60%_32%)]">
              Google Sheets ماعندهوش transactions ولا locks: الحجز الحي بيشغّل طابور كتابة واحد وإعادة قراءة بعد الحفظ،
              ولو حصل تعارض يعتذر ويعرض بديل. الربط بيتطلب حساب جوجل مربوط بالمنصة.
            </p>
          </SectionCard>
        )}
      </div>
    </div>
  );
}