import { createFileRoute, Link } from "@tanstack/react-router";
import useClinicForm from "@/components/app/settings/useClinicForm";
import { SectionCard, SettingsHead } from "@/components/app/settings/fields";
import { ADAPTERS, ADAPTER_MAP } from "@/lib/catalog";

export const Route = createFileRoute("/_authed/settings/data")({
  component: DataSettings,
});

function DataSettings() {
  const { form, set, canManage, saving, save } = useClinicForm();
  if (!form) return null;

  const adapter = form.storage_adapter || "embedded";
  const info = ADAPTER_MAP[adapter];
  // A clinic created on the old platform may still have google_sheets
  // stored — the backend keeps the value but has no Sheets adapter, so
  // nothing reads or writes the sheet. Offer the switch, don't offer
  // the (dead) choice. See the removal doc §5.
  const isLegacySheets = adapter === "google_sheets";

  const submit = () => save({ storage_adapter: adapter });

  return (
    <div>
      <SettingsHead
        title="مصدر البيانات"
        subtitle="الموديولات بتتكلم مع Ports بس. الـ adapter هو اللي بيعلن اللي يقدر يعمله."
        onSave={submit}
        pending={saving}
        canManage={canManage}
      />

      {isLegacySheets && (
        <div className="mb-3 rounded-xl border border-gold/30 bg-gold-soft px-4 py-3 text-[12px] leading-6 text-[hsl(30_60%_32%)]">
          مصدر البيانات الحالي Google Sheets — والخيار ده اتلغى: الباكند ماعندهوش ربط Sheets، فمفيش أي
          قراءة أو كتابة بتحصل من الشيت. اختار «قاعدة البيانات المدمجة» واحفظ عشان الحجوزات ترجع
          تتسجّل.
          <button
            onClick={() => canManage && set("storage_adapter", "embedded")}
            disabled={!canManage}
            className="ms-2 rounded-full bg-brand px-3 py-1 text-[11.5px] text-primary-foreground disabled:opacity-50"
          >
            التحويل لقاعدة البيانات المدمجة
          </button>
        </div>
      )}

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
      </div>
    </div>
  );
}
