import { createFileRoute, Link } from "@tanstack/react-router";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { ArrowLeft, Play, ShieldCheck, Loader2, MessagesSquare, CalendarCheck2, Handshake, Wallet, CalendarDays } from "lucide-react";
import PageHeader from "@/components/app/PageHeader";
import StatCard from "@/components/app/StatCard";
import { EmptyState, SkeletonCards, SkeletonRows } from "@/components/app/states";
import { useClinic } from "@/components/app/ClinicContext";
import { useLang } from "@/lib/i18n";
import { getReports } from "@/lib/api";
import { listAppointments, runDueJobs } from "@/lib/api";
import { STATUS_LABELS, STATUS_LABELS_EN } from "@/lib/catalog";
import { TZ, dateStr, timeLabel } from "@/lib/core/time";

export const Route = createFileRoute("/_authed/dashboard")({
  component: DashboardPage,
});

// Plain-language timezone for the overview (the raw IANA name stays in
// Settings, where it is edited). Unknown zones fall back to the city part.
const TZ_LABELS = {
  "Asia/Riyadh": { ar: "توقيت السعودية (الرياض)", en: "Saudi Arabia (Riyadh)" },
  "Asia/Dubai": { ar: "توقيت الإمارات (دبي)", en: "UAE (Dubai)" },
  "Asia/Qatar": { ar: "توقيت قطر (الدوحة)", en: "Qatar (Doha)" },
  "Asia/Kuwait": { ar: "توقيت الكويت", en: "Kuwait" },
  "Asia/Bahrain": { ar: "توقيت البحرين (المنامة)", en: "Bahrain (Manama)" },
  "Asia/Muscat": { ar: "توقيت عُمان (مسقط)", en: "Oman (Muscat)" },
};
function tzLabel(zone, lang) {
  if (!zone) return "—";
  return TZ_LABELS[zone]?.[lang === "en" ? "en" : "ar"] || zone.split("/").pop().replace(/_/g, " ");
}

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
              to="/assistant"
              className="btn-primary"
            >
              {t("dash.try_chat")}
              <ArrowLeft className="h-4 w-4" />
            </Link>
            <button
              onClick={() => jobsMutation.mutate()}
              disabled={jobsMutation.isPending}
              className="btn-secondary"
            >
              {jobsMutation.isPending ? <Loader2 className="h-4 w-4 animate-spin" /> : <Play className="h-4 w-4" />}
              {t("dash.run_jobs")}
            </button>
          </>
        }
      />

      {reports.isLoading ? <SkeletonCards /> : (
      <div className="grid grid-cols-2 gap-4 xl:grid-cols-4">
        <StatCard
          label={t("dash.stat_conversations")}
          value={totals?.conversations ?? "—"}
          hint={t("dash.stat_messages", { n: totals?.messages ?? 0 })}
          icon={MessagesSquare}
        />
        <StatCard
          label={t("dash.stat_confirmed")}
          value={totals?.confirmed ?? "—"}
          hint={t("dash.stat_from_bot", { n: totals?.fromBot ?? 0 })}
          tone="brand"
          icon={CalendarCheck2}
        />
        <StatCard label={t("dash.stat_handoffs")} value={totals?.handoffs ?? "—"} icon={Handshake} />
        <StatCard
          label={t("dash.stat_spend")}
          value={`$${spend.toFixed(2)}`}
          hint={t("dash.stat_of_budget", { budget: `\u2066$${budget}\u2069` })}
          tone="gold"
          icon={Wallet}
        />
      </div>
      )}

      <div className="mt-4 grid gap-4 lg:grid-cols-[1.6fr_1fr]">
        <section className="surface p-5">
          <div className="mb-4 flex items-center justify-between">
            <h2 className="font-heading text-[16px] font-semibold">{t("dash.today")}</h2>
            <Link to="/appointments" className="text-[13px] font-medium text-brand hover:underline">
              {t("dash.all_appointments")}
            </Link>
          </div>

          {appts.isLoading ? (
            <SkeletonRows rows={4} />
          ) : dayItems.length === 0 ? (
            <EmptyState icon={CalendarDays} title={t("dash.empty_day", { date: today })} />
          ) : (
            <ul className="divide-y divide-border">
              {dayItems.slice(0, 8).map((a) => (
                <li key={a.id} className="-mx-2 flex items-center justify-between gap-3 rounded-xl px-2 py-3 transition-colors hover:bg-muted/50">
                  <div className="flex items-center gap-3">
                    <span className="rounded-lg bg-brand-soft px-2.5 py-1.5 font-mono text-[12.5px] font-semibold text-brand">
                      {timeLabel(a.starts_at, tz)}
                    </span>
                    <div>
                      <div className="text-[14.5px] font-semibold">{a.patient_name || a.patient_phone}</div>
                      <div className="text-[13px] text-muted-foreground">
                        {a.service_name || t("dash.service")} · {a.doctor_name || t("dash.doctor")}
                      </div>
                    </div>
                  </div>
                  <span className="chip bg-muted text-muted-foreground">
                    {statusLabels[a.status] || a.status}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </section>

        <div className="space-y-4">
          <section className="surface p-5">
            <div className="mb-4 flex items-center justify-between">
              <h2 className="font-heading text-[16px] font-semibold">{t("dash.clinic_status")}</h2>
              <Link to="/settings" className="text-[13px] font-medium text-brand hover:underline">
                {t("dash.open_settings")}
              </Link>
            </div>
            <div className="flex items-center gap-2">
              <span
                className={`h-2.5 w-2.5 shrink-0 rounded-full ${isPaused ? "bg-gold" : "bg-[hsl(152_55%_42%)] shadow-[0_0_0_4px_hsl(152_55%_42%/0.15)]"}`}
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

          <section className="surface p-5">
            <div className="flex items-center gap-2">
              <ShieldCheck className="h-4 w-4 text-brand" />
              <h2 className="font-heading text-[16px] font-semibold">{t("dash.limits")}</h2>
            </div>
            <div className="mt-3 space-y-3 text-[14px]">
              <div>
                <div className="mb-1 flex justify-between text-muted-foreground">
                  <span>{t("dash.llm_spend")}</span>
                  <span className="font-mono">${spend.toFixed(2)} / ${budget}</span>
                </div>
                <div className="h-2 overflow-hidden rounded-full bg-muted">
                  <div className="h-full rounded-full bg-brand transition-all" style={{ width: `${spendPct}%` }} />
                </div>
              </div>
              <div className="flex justify-between">
                <span className="text-muted-foreground">{t("dash.bot_limit")}</span>
                <span className="font-mono">{clinic?.limits?.max_bot_msgs_per_conversation_per_day ?? 40}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-muted-foreground">{t("dash.timezone")}</span>
                <span>{tzLabel(clinic?.timezone, lang)}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-muted-foreground">{t("dash.retention")}</span>
                <span className="font-mono">{t("dash.days", { n: clinic?.retention_days ?? 30 })}</span>
              </div>
            </div>
            {!canManage && (
              <p className="mt-4 rounded-xl bg-gold-soft px-3.5 py-2.5 text-[13px] font-medium text-gold-ink">
                {t("dash.manage_only")}
              </p>
            )}
          </section>
        </div>
      </div>
    </div>
  );
}