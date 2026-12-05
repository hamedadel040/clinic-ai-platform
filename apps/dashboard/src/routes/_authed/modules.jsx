import { createFileRoute, Link } from "@tanstack/react-router";
import { useEffect, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { useServerFn } from "@tanstack/react-start";
import { toast } from "sonner";
import { Loader2, Check, AlertTriangle, Lock } from "lucide-react";
import PageHeader from "@/components/app/PageHeader";
import ModuleIcon from "@/components/ModuleIcon";
import { useClinic } from "@/components/app/ClinicContext";
import { saveModules } from "@/lib/server/clinic";
import {
  ADAPTER_MAP,
  MODULES,
  MODULE_MAP,
  PACKAGES,
  missingCapabilities,
  packageModules,
} from "@/lib/catalog";

export const Route = createFileRoute("/_authed/modules")({
  component: ModulesPage,
});

function ModulesPage() {
  const { clinic, isAdmin, refetch } = useClinic();
  const save = useServerFn(saveModules);

  const [plan, setPlan] = useState(clinic?.plan || "standard");
  const [selected, setSelected] = useState(clinic?.modules || []);
  const [refused, setRefused] = useState([]);

  useEffect(() => {
    if (!clinic) return;
    setPlan(clinic.plan || "standard");
    setSelected(clinic.modules || []);
    setRefused([]);
  }, [clinic?.id, clinic?.updated_date]);

  const adapter = clinic?.storage_adapter || "embedded";

  const mutation = useMutation({
    mutationFn: () => save({ data: { clinicId: clinic.id, plan, modules: selected, storageAdapter: adapter } }),
    onSuccess: async (res) => {
      if (res.ok === false) {
        setRefused(res.refused || []);
        toast.error("التفعيل مرفوض — فيه capability ناقصة");
        return;
      }
      setRefused([]);
      await refetch();
      toast.success("تم تحديث الموديولات");
    },
    onError: (e) => toast.error(e?.message || "تعذّر الحفظ"),
  });

  const toggle = (id) => {
    setRefused([]);
    setSelected((prev) => {
      if (prev.includes(id)) {
        const next = prev.filter((m) => m !== id);
        // نشيل أي موديول بيعتمد على اللي اتقفل
        return next.filter((m) => !(MODULE_MAP[m]?.requires || []).some((r) => !next.includes(r)));
      }
      const withDeps = new Set([...prev, id]);
      const addDeps = (moduleId) => {
        (MODULE_MAP[moduleId]?.requires || []).forEach((dep) => {
          if (!withDeps.has(dep)) {
            withDeps.add(dep);
            addDeps(dep);
          }
        });
      };
      addDeps(id);
      return Array.from(withDeps);
    });
  };

  const preview = missingCapabilities(selected, adapter);

  return (
    <div>
      <PageHeader
        title="الموديولات والباقة"
        subtitle="الباقة = قايمة موديولات. أي موديول محتاج capability مش معلنة عند مصدر البيانات بيرفض التفعيل ويقول السبب."
        actions={
          <button
            onClick={() => mutation.mutate()}
            disabled={mutation.isPending || !isAdmin}
            className="inline-flex items-center gap-2 rounded-full bg-brand px-5 py-2.5 text-[13px] text-primary-foreground disabled:opacity-50"
          >
            {mutation.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Check className="h-3.5 w-3.5" />}
            حفظ التفعيل
          </button>
        }
      />

      {!isAdmin && (
        <div className="mb-5 rounded-xl bg-gold-soft px-4 py-3 text-[12px] text-[hsl(30_60%_32%)]">
          تفعيل الموديولات من صلاحية مدير المنصة — العرض للقراءة فقط.
        </div>
      )}

      <section className="mb-5 grid gap-3 sm:grid-cols-3">
        {PACKAGES.map((p) => (
          <button
            key={p.id}
            onClick={() => {
              if (!isAdmin) return;
              setPlan(p.id);
              setSelected(packageModules(p.id));
              setRefused([]);
            }}
            className={`rounded-2xl border p-4 text-right transition-all ${
              plan === p.id ? "border-brand bg-brand text-primary-foreground shadow-soft" : "border-black/5 bg-white hover:shadow-lift"
            }`}
          >
            <div className="flex items-center justify-between">
              <span className="font-heading text-[14px] font-semibold">{p.label}</span>
              <span className="text-[12px]">${p.price}</span>
            </div>
            <div className={`mt-1 text-[11px] ${plan === p.id ? "text-white/70" : "text-muted-foreground"}`}>
              {p.modules.length} موديول
            </div>
          </button>
        ))}
      </section>

      <section className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-black/5 bg-black/[0.015] px-4 py-2.5">
        <div className="text-[11.5px] text-muted-foreground">
          مصدر البيانات الحالي: <b className="text-foreground">{ADAPTER_MAP[adapter]?.label || adapter}</b> — التغيير من
          الإعدادات.
        </div>
        <Link to="/settings/data" className="text-[11.5px] font-medium text-brand">
          فتح إعدادات مصدر البيانات
        </Link>
      </section>

      <section className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
        {MODULES.map((m) => {
          const on = selected.includes(m.id);
          const lacks = (m.capabilities || []).filter((c) => !(ADAPTER_MAP[adapter]?.capabilities || []).includes(c));
          return (
            <button
              key={m.id}
              onClick={() => isAdmin && toggle(m.id)}
              className={`rounded-2xl border p-4 text-right transition-all ${
                on ? "border-brand/30 bg-white shadow-lift" : "border-black/5 bg-white/60"
              }`}
            >
              <div className="flex items-start justify-between">
                <span
                  className={`grid h-9 w-9 place-items-center rounded-xl ${
                    on ? "bg-brand text-primary-foreground" : "bg-black/[0.04] text-muted-foreground"
                  }`}
                >
                  <ModuleIcon name={m.icon} className="h-4 w-4" />
                </span>
                <span
                  className={`flex h-5 w-9 items-center rounded-full p-0.5 transition-colors ${
                    on ? "bg-brand" : "bg-black/10"
                  }`}
                >
                  <span
                    className={`h-4 w-4 rounded-full bg-white shadow transition-transform ${
                      on ? "-translate-x-4" : "translate-x-0"
                    }`}
                  />
                </span>
              </div>
              <div className="mt-3 text-[13px] font-medium">{m.label}</div>
              <div className="mt-1 text-[11px] leading-6 text-muted-foreground">{m.pitch}</div>
              <div className="mt-2 flex flex-wrap items-center gap-1">
                {m.templates && (
                  <span className="rounded-full bg-gold-soft px-1.5 py-0.5 text-[9.5px] text-[hsl(30_60%_34%)]">
                    قالب ميتا
                  </span>
                )}
                {lacks.length > 0 ? (
                  <span className="inline-flex items-center gap-1 rounded-full bg-red-50 px-1.5 py-0.5 text-[9.5px] text-red-600">
                    <AlertTriangle className="h-2.5 w-2.5" />
                    {lacks.length} capability ناقصة
                  </span>
                ) : (
                  <span className="rounded-full bg-brand-soft px-1.5 py-0.5 text-[9.5px] text-brand">جاهز</span>
                )}
                {!on && m.fallback && (
                  <span className="rounded-full bg-black/[0.04] px-1.5 py-0.5 text-[9.5px] text-muted-foreground">
                    {m.fallback}
                  </span>
                )}
              </div>
            </button>
          );
        })}
      </section>

      {(refused.length > 0 || preview.length > 0) && (
        <section className="mt-5 rounded-2xl border border-red-200 bg-red-50/70 p-4">
          <div className="flex items-center gap-2 text-[12.5px] font-medium text-red-700">
            <Lock className="h-4 w-4" />
            {refused.length ? "الـ adapter رفض التفعيل" : "تحذير قبل الحفظ"}
          </div>
          <ul className="mt-2 space-y-1 text-[11.5px] text-red-700">
            {(refused.length ? refused : preview).map((row, i) => (
              <li key={i}>
                • <b>{row.module}</b>: {row.missing.join("، ")}
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}