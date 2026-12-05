import { createFileRoute, Link } from "@tanstack/react-router";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { ArrowLeft, Play, ShieldCheck, Loader2 } from "lucide-react";
import PageHeader from "@/components/app/PageHeader";
import StatCard from "@/components/app/StatCard";
import { useClinic } from "@/components/app/ClinicContext";
import { useLang } from "@/lib/i18n";
import { getReports } from "@/lib/api";
import { listAppointments, runDueJobs } from "@/lib/api";
import { STATUS_LABELS, STATUS_LABELS_EN } from "@/lib/catalog";
import { TZ, dateStr, timeLabel } from "@/lib/core/time";

export const Route = createFileRoute("/_authed/dashboard")({
  component: DashboardPage,
});

function DashboardPage() {
  const { clinic, canManage } = useClinic();
  const { lang, t } = useLang();
  const fetchReports = getReports;
  const fetchAppointments = listAppointments;
  const runJobs = runDueJobs;
  const qc = useQueryClient();
  const tz = clinic?.timezone || TZ;
  const today = dateStr(new Date(), tz);

  const reports = useQuery({
    queryKey: ["reports", clinic?.id],
    queryFn: () => fetchReports({ data: { clinicId: clinic.id } }),
    enabled: !!clinic?.id,
  });
  const appts = useQuery({
    queryKey: ["appointments", clinic?.id, today],
    queryFn: () => fetchAppointments({ data: { clinicId: clinic.id, date: today } }),
    enabled: !!clinic?.id,
  });

  const jobsMutation = useMutation({
    mutationFn: () => runJobs({ data: { clinicId: clinic.id } }),
    onSuccess: (res) => {
      toast.success(`${t("dash.jobs_done", { done: res.done })}${res.failed ? t("dash.jobs_failed", { failed: res.failed }) : ""}`);
      qc.invalidateQueries({ queryKey: ["reports", clinic.id] });
    },
    onError: (e) => toast.error(e?.message || t("dash.jobs_error")),
  });

  const totals = reports.data?.totals;
  const dayItems = appts.data?.appointments || [];
  const budget = totals?.budget || 3;
  const spend = totals?.spendToday || 0;
  const spendPct = Math.min(100, Math.round((spend / budget) * 100));
  const statusLabels = lang === "en" ? STATUS_LABELS_EN : STATUS_LABELS;
  const isPaused = clinic?.status === "paused";

  return (
    <div>
      <PageHeader
        title={`${t("dash.title")} · ${clinic?.name || ""}`}
        subtitle={t("dash.subtitle")}
        actions={
          <>
            <Link
              to="/simulator"
              className="inline-flex items-center gap-2 rounded-full bg-brand px-4 py-2 text-[15px] text-primary-foreground"
            >
              {t("dash.try_chat")}
              <ArrowLeft className="h-4 w-4" />
            </Link>
            <button
              onClick={() => jobsMutation.mutate()}
              disabled={jobsMutation.isPending}
              className="inline-flex items-center gap-2 rounded-full border border-border bg-card px-4 py-2 text-[15px] text-foreground/80 disabled:opacity-50"
            >
              {jobsMutation.isPending ? <Loader2 className="h-4 w-4 animate-spin" /> : <Play className="h-4 w-4" />}
              {t("dash.run_jobs")}
            </button>
          </>
        }
      />

      <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
        <StatCard
          label={t("dash.stat_conversations")}
          value={totals?.conversations ?? "—"}
          hint={t("dash.stat_messages", { n: totals?.messages ?? 0 })}
        />
        <StatCard
          label={t("dash.stat_confirmed")}
          value={totals?.confirmed ?? "—"}
          hint={t("dash.stat_from_bot", { n: totals?.fromBot ?? 0 })}
          tone="brand"
        />
        <StatCard label={t("dash.stat_handoffs")} value={totals?.handoffs ?? "—"} />
        <StatCard
          label={t("dash.stat_spend")}
          value={`$${spend.toFixed(2)}`}
          hint={t("dash.stat_of_budget", { budget: `$${budget}` })}
          tone="gold"
        />
      </div>

      <div className="mt-3 grid gap-3 lg:grid-cols-[1.6fr_1fr]">
        <section className="rounded-2xl border border-border bg-card p-3">
          <div className="mb-2 flex items-center justify-between">
            <h2 className="font-heading text-[17px] font-semibold">{t("dash.today")}</h2>
            <Link to="/appointments" className="text-[15px] text-brand hover:underline">
              {t("dash.all_appointments")}
            </Link>
          </div>

          {appts.isLoading ? (
            <div className="py-6 text-center text-[15px] text-muted-foreground">{t("dash.loading")}</div>
          ) : dayItems.length === 0 ? (
            <div className="rounded-xl bg-muted/60 px-4 py-6 text-center text-base text-muted-foreground">
              {t("dash.empty_day", { date: today })}
            </div>
          ) : (
            <ul className="divide-y divide-border">
              {dayItems.slice(0, 8).map((a) => (
                <li key={a.id} className="flex items-center justify-between gap-3 py-2">
                  <div className="flex items-center gap-3">
                    <span className="rounded-lg bg-brand-soft px-2 py-1 font-mono text-[13px] text-brand">
                      {timeLabel(a.starts_at, tz)}
                    </span>
                    <div>
                      <div className="text-[15px] font-medium">{a.patient_name || a.patient_phone}</div>
                      <div className="text-[13px] text-muted-foreground">
                        {a.service_name || t("dash.service")} · {a.doctor_name || t("dash.doctor")}
                      </div>
                    </div>
                  </div>
                  <span className="rounded-full bg-muted px-2 py-0.5 text-[15px] text-muted-foreground">
                    {statusLabels[a.status] || a.status}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </section>

        <div className="space-y-3">
          <section className="rounded-2xl border border-border bg-card p-3">
            <div className="mb-2 flex items-center justify-between">
              <h2 className="font-heading text-[17px] font-semibold">{t("dash.clinic_status")}</h2>
              <Link to="/settings" className="text-[15px] text-brand hover:underline">
                {t("dash.open_settings")}
              </Link>
            </div>
            <div className="flex items-center gap-2">
              <span
                className={`h-2.5 w-2.5 shrink-0 rounded-full ${isPaused ? "bg-gold" : "bg-brand"}`}
                title={isPaused ? t("dash.status_paused") : t("dash.status_active")}
              />
              <span className="text-base font-medium">
                {isPaused ? t("dash.status_paused") : t("dash.status_active")}
              </span>
            </div>
            <p className="mt-2 text-[13px] leading-6 text-muted-foreground">
              {clinic?.name}
              {clinic?.specialty ? ` · ${clinic.specialty === "derma" ? t("cat.specialty.derma") : t("cat.specialty.dental")}` : ""}
            </p>
          </section>

          <section className="rounded-2xl border border-border bg-card p-3">
            <div className="flex items-center gap-2">
              <ShieldCheck className="h-4 w-4 text-brand" />
              <h2 className="font-heading text-[17px] font-semibold">{t("dash.limits")}</h2>
            </div>
            <div className="mt-2 space-y-2 text-[15px]">
              <div>
                <div className="mb-1 flex justify-between text-muted-foreground">
                  <span>{t("dash.llm_spend")}</span>
                  <span className="font-mono">${spend.toFixed(3)} / ${budget}</span>
                </div>
                <div className="h-1.5 overflow-hidden rounded-full bg-muted">
                  <div className="h-full rounded-full bg-brand transition-all" style={{ width: `${spendPct}%` }} />
                </div>
              </div>
              <div className="flex justify-between">
                <span className="text-muted-foreground">{t("dash.bot_limit")}</span>
                <span className="font-mono">{clinic?.limits?.max_bot_msgs_per_conversation_per_day ?? 40}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-muted-foreground">{t("dash.timezone")}</span>
                <span className="font-mono">{clinic?.timezone}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-muted-foreground">{t("dash.retention")}</span>
                <span className="font-mono">{t("dash.days", { n: clinic?.retention_days ?? 30 })}</span>
              </div>
            </div>
            {!canManage && (
              <p className="mt-3 rounded-lg bg-gold-soft px-3 py-2 text-[13px] text-gold-ink">
                {t("dash.manage_only")}
              </p>
            )}
          </section>
        </div>
      </div>
    </div>
  );
}