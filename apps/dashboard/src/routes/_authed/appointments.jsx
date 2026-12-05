import { createFileRoute } from "@tanstack/react-router";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useServerFn } from "@tanstack/react-start";
import { toast } from "sonner";
import { Check, X, UserX, CheckCheck, Loader2 } from "lucide-react";
import PageHeader from "@/components/app/PageHeader";
import { useClinic } from "@/components/app/ClinicContext";
import { listAppointments, setAppointmentStatus } from "@/lib/server/agent";
import { STATUS_LABELS } from "@/lib/catalog";
import { dateStr, timeLabel } from "@/lib/core/time";

export const Route = createFileRoute("/_authed/appointments")({
  component: AppointmentsPage,
});

const ACTIONS = [
  { status: "confirmed", label: "تأكيد", icon: Check, tone: "bg-brand text-primary-foreground" },
  { status: "completed", label: "تمت", icon: CheckCheck, tone: "border border-black/10 text-foreground/70" },
  { status: "no_show", label: "لم يحضر", icon: UserX, tone: "border border-black/10 text-foreground/70" },
  { status: "cancelled", label: "إلغاء", icon: X, tone: "border border-red-200 text-red-600" },
];

function AppointmentsPage() {
  const { clinic } = useClinic();
  const [date, setDate] = useState(dateStr());
  const fetchAppointments = useServerFn(listAppointments);
  const setStatus = useServerFn(setAppointmentStatus);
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
      toast.success("تم تحديث حالة الموعد");
    },
    onError: (e) => toast.error(e?.message || "تعذّر التحديث"),
  });

  const items = query.data?.appointments || [];
  const requests = (query.data?.requests || []).filter((r) => !r.starts_at);

  return (
    <div>
      <PageHeader
        title="المواعيد"
        subtitle="مواعيد اليوم من مصدر بيانات العيادة، وطلبات الحجز اللي وصلت من البوت."
        actions={
          <input
            type="date"
            value={date}
            onChange={(e) => setDate(e.target.value)}
            className="rounded-full border border-black/10 bg-white px-3 py-2 text-[12.5px]"
          />
        }
      />

      <div className="grid gap-5 lg:grid-cols-[1.4fr_1fr]">
        <section className="rounded-2xl border border-black/5 bg-white p-5 shadow-lift">
          <h2 className="mb-4 font-heading text-[14.5px] font-semibold">جدول {date}</h2>
          {query.isLoading ? (
            <div className="py-10 text-center text-[12px] text-muted-foreground">جاري التحميل…</div>
          ) : items.length === 0 ? (
            <div className="rounded-xl bg-black/[0.02] px-4 py-10 text-center text-[12.5px] text-muted-foreground">
              مفيش مواعيد في اليوم ده.
            </div>
          ) : (
            <ul className="space-y-2">
              {items.map((a) => (
                <li key={a.id} className="rounded-xl border border-black/5 p-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-3">
                      <span className="rounded-lg bg-brand-soft px-2 py-1 font-mono text-[11px] text-brand">
                        {timeLabel(a.starts_at)}
                      </span>
                      <div>
                        <div className="text-[13px] font-medium">{a.patient_name || a.patient_phone}</div>
                        <div className="text-[11px] text-muted-foreground">
                          {a.service_name || "خدمة"} · {a.doctor_name || "الطبيب"} ·{" "}
                          {a.price ? `${a.price} ${clinic?.currency || "SAR"}` : "—"}
                        </div>
                      </div>
                    </div>
                    <span className="rounded-full bg-black/[0.04] px-2 py-0.5 text-[10.5px] text-muted-foreground">
                      {STATUS_LABELS[a.status] || a.status}
                    </span>
                  </div>
                  <div className="mt-2.5 flex flex-wrap gap-1.5">
                    {ACTIONS.filter((action) => action.status !== a.status).map((action) => (
                      <button
                        key={action.status}
                        onClick={() => mutation.mutate({ id: a.id, status: action.status })}
                        disabled={mutation.isPending}
                        className={`inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-[11px] disabled:opacity-50 ${action.tone}`}
                      >
                        {mutation.isPending ? <Loader2 className="h-3 w-3 animate-spin" /> : <action.icon className="h-3 w-3" />}
                        {action.label}
                      </button>
                    ))}
                  </div>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className="rounded-2xl border border-black/5 bg-white p-5 shadow-lift">
          <h2 className="mb-1 font-heading text-[14.5px] font-semibold">طلبات حجز من البوت</h2>
          <p className="mb-4 text-[11.5px] leading-6 text-muted-foreground">
            طلبات وصلت من موديول رابط الحجز — تحتاج تأكيد من الفريق.
          </p>
          {requests.length === 0 ? (
            <div className="rounded-xl bg-black/[0.02] px-4 py-8 text-center text-[12px] text-muted-foreground">
              مفيش طلبات جديدة.
            </div>
          ) : (
            <ul className="space-y-2">
              {requests.map((r) => (
                <li key={r.id} className="rounded-xl border border-black/5 p-3">
                  <div className="text-[13px] font-medium">{r.patient_name || r.patient_phone}</div>
                  <div className="mt-0.5 text-[11px] text-muted-foreground">
                    {r.service_name || "خدمة"} · {r.preferred_time || "وقت غير محدد"}
                  </div>
                  <div className="mt-2 flex gap-1.5">
                    <button
                      onClick={() => mutation.mutate({ id: r.id, status: "confirmed" })}
                      className="rounded-full bg-brand px-2.5 py-1 text-[11px] text-primary-foreground"
                    >
                      تأكيد الطلب
                    </button>
                    <button
                      onClick={() => mutation.mutate({ id: r.id, status: "cancelled" })}
                      className="rounded-full border border-black/10 px-2.5 py-1 text-[11px] text-foreground/70"
                    >
                      رفض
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