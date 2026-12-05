import { createFileRoute, Link } from "@tanstack/react-router";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Loader2, Plus, Building2, ArrowLeft } from "lucide-react";
import PageHeader from "@/components/app/PageHeader";
import StatCard from "@/components/app/StatCard";
import { useClinic } from "@/components/app/ClinicContext";
import { createClinic, saveModules, updateClinic } from "@/lib/api";
import { getPlatformStats } from "@/lib/api";
import { PACKAGE_MAP, packageModules } from "@/lib/catalog";

export const Route = createFileRoute("/_authed/platform")({
  component: PlatformPage,
});

const inputClass =
  "w-full rounded-lg border border-black/10 bg-white px-3 py-2 text-[12.5px] outline-none focus:border-brand/40";

function PlatformPage() {
  const { isAdmin, clinics, refetch } = useClinic();
  const fetchStats = getPlatformStats;
  const create = createClinic;
  const qc = useQueryClient();

  const [form, setForm] = useState({ name: "", specialty: "dental", size: "solo", plan: "standard", groupName: "" });

  const stats = useQuery({
    queryKey: ["platform-stats"],
    queryFn: () => fetchStats({ data: {} }),
    enabled: isAdmin,
  });

  const createMutation = useMutation({
    // POST /api/clinics only takes name/specialty — size and group_name
    // are not settable at creation, and neither is the plan. Apply them
    // with the follow-up calls so the form's choices actually take effect:
    // PATCH for size/group_name, POST /modules for plan + package modules.
    mutationFn: async () => {
      const clinic = await create({ data: form });
      await updateClinic({ data: { clinicId: clinic.id, patch: { size: form.size, group_name: form.groupName || "" } } });
      await saveModules({
        data: { clinicId: clinic.id, plan: form.plan, modules: packageModules(form.plan), storageAdapter: "embedded" },
      });
      return clinic;
    },
    onSuccess: async () => {
      setForm({ name: "", specialty: "dental", size: "solo", plan: "standard", groupName: "" });
      await refetch();
      qc.invalidateQueries({ queryKey: ["platform-stats"] });
      toast.success("تم إنشاء العيادة وتحميل موديولات الباقة");
    },
    onError: (e) => toast.error(e?.message || "تعذّر الإنشاء"),
  });

  if (!isAdmin) {
    return (
      <div className="rounded-2xl border border-black/5 bg-white p-10 text-center shadow-lift">
        <Building2 className="mx-auto h-6 w-6 text-muted-foreground" />
        <h1 className="mt-3 font-heading text-base font-semibold">لوحة المنصة لمدير المنصة فقط</h1>
      </div>
    );
  }

  const totals = stats.data?.totals;

  return (
    <div>
      <PageHeader
        title="لوحة المنصة"
        subtitle="إنشاء العيادات، تفعيل الباقات، ربط الموظفين، ومتابعة الاستخدام والمصروفات."
      />

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <StatCard label="عيادات" value={totals?.clinics ?? "—"} tone="brand" />
        <StatCard label="محادثات" value={totals?.conversations ?? "—"} />
        <StatCard label="مصروف LLM اليوم" value={`$${(totals?.spendToday ?? 0).toFixed(3)}`} tone="gold" />
        <StatCard label="مهام معلّقة" value={totals?.pendingJobs ?? "—"} />
      </div>

      <div className="mt-5 grid gap-5 lg:grid-cols-2">
        <section className="rounded-2xl border border-black/5 bg-white p-5 shadow-lift">
          <h2 className="mb-3 font-heading text-[14px] font-semibold">عيادة جديدة</h2>
          <div className="space-y-3">
            <input
              className={inputClass}
              placeholder="اسم العيادة"
              value={form.name}
              onChange={(e) => setForm({ ...form, name: e.target.value })}
            />
            <div className="grid grid-cols-2 gap-3">
              <select className={inputClass} value={form.specialty} onChange={(e) => setForm({ ...form, specialty: e.target.value })}>
                <option value="dental">أسنان</option>
                <option value="derma">جلدية وتجميل</option>
              </select>
              <select className={inputClass} value={form.size} onChange={(e) => setForm({ ...form, size: e.target.value })}>
                <option value="solo">عيادة دكتور واحد</option>
                <option value="center">مركز فيه كذا دكتور</option>
                <option value="group">مجموعة عيادات بفروع</option>
              </select>
            </div>
            <div className="grid grid-cols-2 gap-3">
              <select className={inputClass} value={form.plan} onChange={(e) => setForm({ ...form, plan: e.target.value })}>
                {Object.values(PACKAGE_MAP).map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.label} — ${p.price}
                  </option>
                ))}
              </select>
              <input
                className={inputClass}
                placeholder="اسم المجموعة (اختياري)"
                value={form.groupName}
                onChange={(e) => setForm({ ...form, groupName: e.target.value })}
              />
            </div>
            <button
              onClick={() => form.name.trim() && createMutation.mutate()}
              disabled={createMutation.isPending || !form.name.trim()}
              className="inline-flex items-center gap-2 rounded-full bg-brand px-5 py-2.5 text-[12.5px] text-primary-foreground disabled:opacity-50"
            >
              {createMutation.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Plus className="h-3.5 w-3.5" />}
              إنشاء العيادة
            </button>
          </div>
        </section>

        <section className="rounded-2xl border border-black/5 bg-white p-5 shadow-lift">
          <h2 className="mb-1 font-heading text-[14px] font-semibold">الفريق والموظفين</h2>
          <p className="text-[11.5px] leading-6 text-muted-foreground">
            ربط الموظفين بالعيادات وإدارة أدوارهم بقت جوه الإعدادات.
          </p>
          <Link
            to="/settings/team"
            className="mt-3 inline-flex items-center gap-1.5 rounded-full border border-black/10 px-4 py-2 text-[12px] text-foreground/80"
          >
            إدارة الفريق
            <ArrowLeft className="h-3.5 w-3.5" />
          </Link>
        </section>
      </div>

      <section className="mt-5 rounded-2xl border border-black/5 bg-white p-5 shadow-lift">
        <h2 className="mb-3 font-heading text-[14px] font-semibold">العيادات</h2>
        <div className="overflow-x-auto">
          <table className="w-full text-right text-[11.5px]">
            <thead>
              <tr className="text-muted-foreground">
                <th className="pb-2 font-medium">العيادة</th>
                <th className="pb-2 font-medium">الباقة</th>
                <th className="pb-2 font-medium">موديولات</th>
                <th className="pb-2 font-medium">محادثات</th>
                <th className="pb-2 font-medium">مواعيد</th>
                <th className="pb-2 font-medium">المصدر</th>
              </tr>
            </thead>
            <tbody>
              {(stats.data?.clinics || []).map((c) => (
                <tr key={c.id} className="border-t border-black/5">
                  <td className="py-2 font-medium">{c.name}</td>
                  <td className="py-2">{PACKAGE_MAP[c.plan]?.label || c.plan}</td>
                  <td className="py-2 font-mono">{c.modules}</td>
                  <td className="py-2 font-mono">{c.conversations}</td>
                  <td className="py-2 font-mono">{c.appointments}</td>
                  <td className="py-2 font-mono text-[10.5px] text-muted-foreground">{c.adapter}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <div className="mt-5 grid gap-5 lg:grid-cols-2">
        <section className="rounded-2xl border border-black/5 bg-white p-5 shadow-lift">
          <h2 className="mb-3 font-heading text-[14px] font-semibold">سجل التعديلات</h2>
          <ul className="space-y-2">
            {(stats.data?.auditLogs || []).map((log) => (
              <li key={log.id} className="flex items-start justify-between gap-3 border-b border-black/5 pb-2 last:border-0">
                <div>
                  <div className="font-mono text-[11px]">{log.action}</div>
                  <div className="text-[10.5px] text-muted-foreground">{log.details || "—"}</div>
                </div>
                <span className="shrink-0 text-[10px] text-muted-foreground">{String(log.created_at || "").slice(0, 16).replace("T", " ")}</span>
              </li>
            ))}
            {(stats.data?.auditLogs || []).length === 0 && (
              <li className="py-4 text-center text-[11.5px] text-muted-foreground">مفيش سجلات بعد.</li>
            )}
          </ul>
        </section>

        <section className="rounded-2xl border border-black/5 bg-white p-5 shadow-lift">
          <h2 className="mb-3 font-heading text-[14px] font-semibold">أحداث الويبهوك</h2>
          <ul className="space-y-2">
            {(stats.data?.webhookEvents || []).map((ev) => (
              <li key={ev.id} className="flex items-center justify-between gap-2 border-b border-black/5 pb-2 last:border-0">
                <div className="min-w-0">
                  <div className="truncate font-mono text-[10.5px]">
                    {ev.event_type}
                    {ev.provider ? ` · ${ev.provider}` : ""}
                  </div>
                  <div className="truncate text-[10.5px] text-muted-foreground">{ev.preview || "—"}</div>
                </div>
                <span className="shrink-0 rounded-full bg-black/[0.04] px-2 py-0.5 text-[9.5px]">{ev.status}</span>
              </li>
            ))}
            {(stats.data?.webhookEvents || []).length === 0 && (
              <li className="py-4 text-center text-[11.5px] text-muted-foreground">
                مفيش أحداث — الويبهوك لسه متربطش.
              </li>
            )}
          </ul>
        </section>
      </div>
    </div>
  );
}