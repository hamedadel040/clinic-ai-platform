import { createFileRoute } from "@tanstack/react-router";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Play, Loader2 } from "lucide-react";
import PageHeader from "@/components/app/PageHeader";
import StatCard from "@/components/app/StatCard";
import { useClinic } from "@/components/app/ClinicContext";
import { getReports } from "@/lib/api";
import { runDueJobs } from "@/lib/api";
import { STATUS_LABELS, STATUS_LABELS_EN, APPOINTMENT_SOURCES, APPOINTMENT_SOURCES_EN } from "@/lib/catalog";
import { useLang } from "@/lib/i18n";

export const Route = createFileRoute("/_authed/reports")({
  component: ReportsPage,
});

function pct(value, total) {
  if (!total) return 0;
  return Math.min(100, Math.round((value / total) * 100));
}

function ReportsPage() {
  const { clinic } = useClinic();
  const { lang, t } = useLang();
  const statusLabels = lang === "en" ? STATUS_LABELS_EN : STATUS_LABELS;
  const sourceLabels = lang === "en" ? APPOINTMENT_SOURCES_EN : APPOINTMENT_SOURCES;
  const fetchReports = getReports;
  const runJobs = runDueJobs;
  const qc = useQueryClient();

  const query = useQuery({
    queryKey: ["reports", clinic?.id],
    queryFn: () => fetchReports({ data: { clinicId: clinic.id } }),
    enabled: !!clinic?.id,
  });

  const jobsMutation = useMutation({
    mutationFn: () => runJobs({ data: { clinicId: clinic.id } }),
    onSuccess: (res) => {
      toast.success(`${t("dash.jobs_done", { done: res.done })}${res.failed ? t("dash.jobs_failed", { failed: res.failed }) : ""}`);
      qc.invalidateQueries({ queryKey: ["reports", clinic.id] });
    },
    onError: (e) => toast.error(e?.message || t("toast.jobs_failed")),
  });

  const data = query.data;
  const totals = data?.totals;
  const totalAppointments = totals?.appointments || 0;

  return (
    <div>
      <PageHeader
        title={t("rep.title")}
        subtitle={t("rep.subtitle")}
        actions={
          <button
            onClick={() => jobsMutation.mutate()}
            disabled={jobsMutation.isPending}
            className="inline-flex items-center gap-2 rounded-full border border-border bg-card px-4 py-2 text-[15px] text-foreground/80 disabled:opacity-50"
          >
            {jobsMutation.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
            {t("rep.run_jobs")}
          </button>
        }
      />

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <StatCard label={t("rep.total_bookings")} value={totalAppointments} hint={t("rep.confirmed_hint", { n: totals?.confirmed ?? 0 })} />
        <StatCard label={t("rep.no_show_rate")} value={`${totals?.noShowRate ?? 0}%`} hint={t("rep.no_show_hint", { n: totals?.noShow ?? 0 })} tone="gold" />
        <StatCard label={t("rep.bot_bookings")} value={`${totals?.botShare ?? 0}%`} hint={t("rep.bot_hint", { n: totals?.fromBot ?? 0 })} tone="brand" />
        <StatCard label={t("rep.llm_spend")} value={`$${(totals?.spendToday ?? 0).toFixed(3)}`} hint={t("rep.budget_hint", { budget: `$${totals?.budget ?? 3}` })} />
      </div>

      <div className="mt-4 grid gap-4 lg:grid-cols-2">
        <section className="rounded-2xl border border-border bg-card p-4">
          <h2 className="mb-4 font-heading text-[15px] font-semibold">{t("rep.by_status")}</h2>
          <div className="space-y-3">
            {(data?.byStatus || []).map((row) => (
              <div key={row.status}>
                <div className="mb-1 flex justify-between text-[15px]">
                  <span className="text-muted-foreground">{statusLabels[row.status] || row.status}</span>
                  <span className="font-mono">{row.value}</span>
                </div>
                <div className="h-1.5 overflow-hidden rounded-full bg-muted">
                  <div className="h-full rounded-full bg-brand" style={{ width: `${pct(row.value, totalAppointments)}%` }} />
                </div>
              </div>
            ))}
          </div>
        </section>

        <section className="rounded-2xl border border-border bg-card p-4">
          <h2 className="mb-4 font-heading text-[15px] font-semibold">{t("rep.by_source")}</h2>
          <div className="space-y-3">
            {(data?.bySource || []).map((row) => (
              <div key={row.source}>
                <div className="mb-1 flex justify-between text-[15px]">
                  <span className="text-muted-foreground">{sourceLabels[row.source] || row.source}</span>
                  <span className="font-mono">{row.value}</span>
                </div>
                <div className="h-1.5 overflow-hidden rounded-full bg-muted">
                  <div className="h-full rounded-full bg-gold" style={{ width: `${pct(row.value, totalAppointments)}%` }} />
                </div>
              </div>
            ))}
          </div>
          <div className="mt-4 grid grid-cols-3 gap-2 border-t border-border pt-4 text-center">
            <div>
              <div className="font-heading text-base font-semibold">{totals?.conversations ?? 0}</div>
              <div className="text-[13px] text-muted-foreground">{t("rep.conversations")}</div>
            </div>
            <div>
              <div className="font-heading text-base font-semibold">{totals?.messages ?? 0}</div>
              <div className="text-[13px] text-muted-foreground">{t("rep.messages")}</div>
            </div>
            <div>
              <div className="font-heading text-base font-semibold">{totals?.handoffs ?? 0}</div>
              <div className="text-[13px] text-muted-foreground">{t("rep.handoffs")}</div>
            </div>
          </div>
        </section>
      </div>

      <section className="mt-4 rounded-2xl border border-border bg-card p-4">
        <h2 className="mb-3 font-heading text-[15px] font-semibold">{t("rep.jobs_title")}</h2>
        <div className="overflow-x-auto">
          <table className="w-full text-right text-[15px]">
            <thead>
              <tr className="text-muted-foreground">
                <th className="pb-2 font-medium">{t("rep.job_type")}</th>
                <th className="pb-2 font-medium">{t("rep.job_phone")}</th>
                <th className="pb-2 font-medium">{t("rep.job_time")}</th>
                <th className="pb-2 font-medium">{t("rep.job_status")}</th>
              </tr>
            </thead>
            <tbody>
              {(data?.jobs || []).slice(0, 10).map((job) => (
                <tr key={job.id} className="border-t border-border">
                  <td className="py-2 font-mono">{job.type}</td>
                  <td className="py-2 font-mono text-[13px]">{job.patient_phone || "—"}</td>
                  <td className="py-2 font-mono text-[13px]">{String(job.run_at || "").slice(0, 16).replace("T", " ")}</td>
                  <td className="py-2">{job.status}</td>
                </tr>
              ))}
              {(data?.jobs || []).length === 0 && (
                <tr>
                  <td colSpan={4} className="py-6 text-center text-muted-foreground">
                    {t("rep.no_jobs")}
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