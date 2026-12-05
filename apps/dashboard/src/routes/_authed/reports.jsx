import { createFileRoute } from "@tanstack/react-router";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useServerFn } from "@tanstack/react-start";
import { toast } from "sonner";
import { Play, Loader2 } from "lucide-react";
import PageHeader from "@/components/app/PageHeader";
import StatCard from "@/components/app/StatCard";
import { useClinic } from "@/components/app/ClinicContext";
import { getReports } from "@/lib/server/reports";
import { runDueJobs } from "@/lib/server/agent";
import { STATUS_LABELS, APPOINTMENT_SOURCES } from "@/lib/catalog";

export const Route = createFileRoute("/_authed/reports")({
  component: ReportsPage,
});

function Bar({ label, value, total, tone = "bg-brand" }) {
  const pct = total ? Math.round((value / total) * 100) : 0;
  return (
    <div>
      <div className="mb-1 flex justify-between text-[11.5px]">
        <span className="text-muted-foreground">{label}</span>
        <span className="font-mono">{value}</span>
      </div>
      <div className="h-1.5 overflow-hidden rounded-full bg-black/[0.06]">
        <div className={`h-full rounded-full ${tone}`} style={{ width: `${Math.max(2, pct(total, value))}%` }} />
      </div>
    </div>
  );
}

function pct(value, total) {
  if (!total) return 0;
  return Math.min(100, Math.round((value / total) * 100));
}

function ReportsPage() {
  const { clinic } = useClinic();
  const fetchReports = useServerFn(getReports);
  const runJobs = useServerFn(runDueJobs);
  const qc = useQueryClient();

  const query = useQuery({
    queryKey: ["reports", clinic?.id],
    queryFn: () => fetchReports({ data: { clinicId: clinic.id } }),
    enabled: !!clinic?.id,
  });

  const jobsMutation = useMutation({
    mutationFn: () => runJobs({ data: { clinicId: clinic.id } }),
    onSuccess: (res) => {
      toast.success(`اتنفذت ${res.done} مهمة${res.failed ? ` · فشل ${res.failed}` : ""}`);
      qc.invalidateQueries({ queryKey: ["reports", clinic.id] });
    },
    onError: (e) => toast.error(e?.message || "تعذّر التشغيل"),
  });

  const data = query.data;
  const totals = data?.totals;
  const totalAppointments = totals?.appointments || 0;

  return (
    <div>
      <PageHeader
        title="التقارير"
        subtitle="حجوزات ونسبة نو-شو ومصدر الحجز — لكل عيادة، مع المهام المجدولة."
        actions={
          <button
            onClick={() => jobsMutation.mutate()}
            disabled={jobsMutation.isPending}
            className="inline-flex items-center gap-2 rounded-full border border-black/10 bg-white px-4 py-2 text-[12.5px] text-foreground/80 disabled:opacity-50"
          >
            {jobsMutation.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
            تشغيل المهام
          </button>
        }
      />

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <StatCard label="إجمالي الحجوزات" value={totalAppointments} hint={`${totals?.confirmed ?? 0} مؤكد`} />
        <StatCard label="نسبة النو-شو" value={`${totals?.noShowRate ?? 0}%`} hint={`${totals?.noShow ?? 0} حالة`} tone="gold" />
        <StatCard label="حجوزات من البوت" value={`${totals?.botShare ?? 0}%`} hint={`${totals?.fromBot ?? 0} حجز`} tone="brand" />
        <StatCard label="مصروف LLM اليوم" value={`$${(totals?.spendToday ?? 0).toFixed(3)}`} hint={`حد $${totals?.budget ?? 3}`} />
      </div>

      <div className="mt-5 grid gap-5 lg:grid-cols-2">
        <section className="rounded-2xl border border-black/5 bg-white p-5 shadow-lift">
          <h2 className="mb-4 font-heading text-[14px] font-semibold">توزيع الحالات</h2>
          <div className="space-y-3">
            {(data?.byStatus || []).map((row) => (
              <div key={row.status}>
                <div className="mb-1 flex justify-between text-[11.5px]">
                  <span className="text-muted-foreground">{STATUS_LABELS[row.status] || row.status}</span>
                  <span className="font-mono">{row.value}</span>
                </div>
                <div className="h-1.5 overflow-hidden rounded-full bg-black/[0.06]">
                  <div className="h-full rounded-full bg-brand" style={{ width: `${pct(row.value, totalAppointments)}%` }} />
                </div>
              </div>
            ))}
          </div>
        </section>

        <section className="rounded-2xl border border-black/5 bg-white p-5 shadow-lift">
          <h2 className="mb-4 font-heading text-[14px] font-semibold">مصدر الحجز</h2>
          <div className="space-y-3">
            {(data?.bySource || []).map((row) => (
              <div key={row.source}>
                <div className="mb-1 flex justify-between text-[11.5px]">
                  <span className="text-muted-foreground">{APPOINTMENT_SOURCES[row.source] || row.source}</span>
                  <span className="font-mono">{row.value}</span>
                </div>
                <div className="h-1.5 overflow-hidden rounded-full bg-black/[0.06]">
                  <div className="h-full rounded-full bg-gold" style={{ width: `${pct(row.value, totalAppointments)}%` }} />
                </div>
              </div>
            ))}
          </div>
          <div className="mt-5 grid grid-cols-3 gap-2 border-t border-black/5 pt-4 text-center">
            <div>
              <div className="font-heading text-base font-semibold">{totals?.conversations ?? 0}</div>
              <div className="text-[10px] text-muted-foreground">محادثة</div>
            </div>
            <div>
              <div className="font-heading text-base font-semibold">{totals?.messages ?? 0}</div>
              <div className="text-[10px] text-muted-foreground">رسالة</div>
            </div>
            <div>
              <div className="font-heading text-base font-semibold">{totals?.handoffs ?? 0}</div>
              <div className="text-[10px] text-muted-foreground">تحويل</div>
            </div>
          </div>
        </section>
      </div>

      <section className="mt-5 rounded-2xl border border-black/5 bg-white p-5 shadow-lift">
        <h2 className="mb-3 font-heading text-[14px] font-semibold">المهام المجدولة</h2>
        <div className="overflow-x-auto">
          <table className="w-full text-right text-[11.5px]">
            <thead>
              <tr className="text-muted-foreground">
                <th className="pb-2 font-medium">النوع</th>
                <th className="pb-2 font-medium">الموديول</th>
                <th className="pb-2 font-medium">الوقت</th>
                <th className="pb-2 font-medium">الحالة</th>
              </tr>
            </thead>
            <tbody>
              {(data?.jobs || []).slice(0, 10).map((job) => (
                <tr key={job.id} className="border-t border-black/5">
                  <td className="py-2 font-mono">{job.type}</td>
                  <td className="py-2 text-muted-foreground">{job.module}</td>
                  <td className="py-2 font-mono text-[10.5px]">{String(job.run_at || "").slice(0, 16).replace("T", " ")}</td>
                  <td className="py-2">{job.status}</td>
                </tr>
              ))}
              {(data?.jobs || []).length === 0 && (
                <tr>
                  <td colSpan={4} className="py-6 text-center text-muted-foreground">
                    مفيش مهام مجدولة.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}