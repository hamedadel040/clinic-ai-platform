import { createFileRoute } from "@tanstack/react-router";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Check, X, UserX, CheckCheck, Loader2 } from "lucide-react";
import PageHeader from "@/components/app/PageHeader";
import { useClinic } from "@/components/app/ClinicContext";
import { listAppointments, setAppointmentStatus } from "@/lib/api";
import { STATUS_LABELS, STATUS_LABELS_EN } from "@/lib/catalog";
import { dateStr, timeLabel } from "@/lib/core/time";
import { useLang } from "@/lib/i18n";

export const Route = createFileRoute("/_authed/appointments")({
  component: AppointmentsPage,
});

const ACTIONS = [
  { status: "confirmed", labelKey: "appt.action_confirm", icon: Check, tone: "bg-brand text-primary-foreground" },
  { status: "completed", labelKey: "appt.action_complete", icon: CheckCheck, tone: "border border-border text-foreground/70" },
  { status: "no_show", labelKey: null, icon: UserX, tone: "border border-border text-foreground/70" },
  { status: "cancelled", labelKey: "appt.action_cancel", icon: X, tone: "border border-red-200 text-red-600 dark:border-red-900 dark:text-red-400" },
];

function AppointmentsPage() {
  const { clinic } = useClinic();
  const { lang, t } = useLang();
  const statusLabels = lang === "en" ? STATUS_LABELS_EN : STATUS_LABELS;
  const [date, setDate] = useState(dateStr());
  const fetchAppointments = listAppointments;
  const setStatus = setAppointmentStatus;
  const qc = useQueryClient();

  const query = useQuery({
    queryKey: ["appointments", clinic?.id, date],
    queryFn: () => fetchAppointments({ data: { clinicId: clinic.id, date } }),
    enabled: !!clinic?.id,
  });

  const mutation = useMutation({
    mutationFn: (payload) => setStatus({ data: { clinicId: clinic.id, ...payload } }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["appointments", clinic.id] });
      qc.invalidateQueries({ queryKey: ["reports", clinic.id] });
      toast.success(t("toast.appt_updated"));
    },
    onError: (e) => toast.error(e?.message || t("toast.appt_update_failed")),
  });

  const items = query.data?.appointments || [];
  const requests = (query.data?.requests || []).filter((r) => !r.starts_at);

  return (
    <div>
      <PageHeader
        title={t("appt.title")}
        subtitle={t("appt.subtitle")}
        actions={
          <input
            type="date"
            value={date}
            onChange={(e) => setDate(e.target.value)}
            className="rounded-full border border-border bg-card px-3 py-2 text-[15px]"
          />
        }
      />

      <div className="grid gap-4 lg:grid-cols-[1.4fr_1fr]">
        <section className="rounded-2xl border border-border bg-card p-4">
          <h2 className="mb-4 font-heading text-base font-semibold">{t("appt.schedule_for", { date })}</h2>
          {query.isLoading ? (
            <div className="py-6 text-center text-[13px] text-muted-foreground">{t("dash.loading")}</div>
          ) : items.length === 0 ? (
            <div className="rounded-xl bg-muted/60 px-4 py-6 text-center text-[15px] text-muted-foreground">
              {t("appt.empty_day")}
            </div>
          ) : (
            <ul className="space-y-2">
              {items.map((a) => (
                <li key={a.id} className="rounded-xl border border-border p-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-3">
                      <span className="rounded-lg bg-brand-soft px-2 py-1 font-mono text-[13px] text-brand">
                        {timeLabel(a.starts_at)}
                      </span>
                      <div>
                        <div className="text-[15px] font-medium">{a.patient_name || a.patient_phone}</div>
                        <div className="text-[13px] text-muted-foreground">
                          {a.service_name || t("appt.fallback_service")} · {a.doctor_name || t("appt.fallback_doctor")} ·{" "}
                          {a.price ? `${a.price} ${clinic?.currency || "SAR"}` : "—"}
                        </div>
                      </div>
                    </div>
                    <span className="rounded-full bg-muted px-2 py-0.5 text-[13px] text-muted-foreground">
                      {statusLabels[a.status] || a.status}
                    </span>
                  </div>
                  <div className="mt-2 flex flex-wrap gap-1.5">
                    {ACTIONS.filter((action) => action.status !== a.status).map((action) => (
                      <button
                        key={action.status}
                        onClick={() => mutation.mutate({ id: a.id, status: action.status })}
                        disabled={mutation.isPending}
                        className={`inline-flex items-center gap-1 rounded-full px-2 py-1 text-[13px] disabled:opacity-50 ${action.tone}`}
                      >
                        {mutation.isPending ? <Loader2 className="h-3 w-3 animate-spin" /> : <action.icon className="h-3 w-3" />}
                        {action.labelKey ? t(action.labelKey) : statusLabels[action.status]}
                      </button>
                    ))}
                  </div>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className="rounded-2xl border border-border bg-card p-4">
          <h2 className="mb-1 font-heading text-base font-semibold">{t("appt.requests_title")}</h2>
          <p className="mb-4 text-[15px] leading-6 text-muted-foreground">
            {t("appt.requests_subtitle")}
          </p>
          {requests.length === 0 ? (
            <div className="rounded-xl bg-muted/60 px-4 py-6 text-center text-[13px] text-muted-foreground">
              {t("appt.no_requests")}
            </div>
          ) : (
            <ul className="space-y-2">
              {requests.map((r) => (
                <li key={r.id} className="rounded-xl border border-border p-3">
                  <div className="text-[15px] font-medium">{r.patient_name || r.patient_phone}</div>
                  <div className="mt-0.5 text-[13px] text-muted-foreground">
                    {r.service_name || t("appt.fallback_service")} · {r.preferred_time || t("appt.no_time")}
                  </div>
                  <div className="mt-2 flex gap-1.5">
                    <button
                      onClick={() => mutation.mutate({ id: r.id, status: "confirmed" })}
                      className="rounded-full bg-brand px-2 py-1 text-[13px] text-primary-foreground"
                    >
                      {t("appt.confirm_request")}
                    </button>
                    <button
                      onClick={() => mutation.mutate({ id: r.id, status: "cancelled" })}
                      className="rounded-full border border-border px-2 py-1 text-[13px] text-foreground/70"
                    >
                      {t("appt.reject_request")}
                    </button>
                  </div>
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>
    </div>
  );
}