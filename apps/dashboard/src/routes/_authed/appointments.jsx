import { createFileRoute } from "@tanstack/react-router";
import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Check, ChevronLeft, ChevronRight, CalendarClock, Loader2, UserX, X, CheckCheck, Plus } from "lucide-react";
import PageHeader from "@/components/app/PageHeader";
import { useClinic } from "@/components/app/ClinicContext";
import { createAppointment, listAppointments, rescheduleAppointment, setAppointmentStatus } from "@/lib/api";
import { inputClass } from "@/components/app/settings/fields";
import { STATUS_LABELS, STATUS_LABELS_EN } from "@/lib/catalog";
import {
  DAY_NAMES,
  DAY_NAMES_EN,
  TZ,
  addDays,
  dateLabel,
  dateStr,
  isoAt,
  isPast,
  localDateTime,
  shiftIsoMinutes,
  timeLabel,
  weekdayOf,
} from "@/lib/core/time";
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

// Chip tint per appointment status (same tokens in light and dark mode).
const STATUS_CHIP = {
  confirmed: "bg-brand-soft text-brand",
  requested: "bg-gold-soft text-gold-ink",
  completed: "bg-muted text-muted-foreground",
  cancelled: "bg-destructive/10 text-destructive line-through",
  no_show: "bg-destructive/10 text-destructive",
};

const STATUS_DOT = {
  confirmed: "bg-brand",
  requested: "bg-gold",
  completed: "bg-muted-foreground",
  cancelled: "bg-destructive/60",
  no_show: "bg-destructive",
};

const VIEWS = ["month", "week", "day"];

// Inline move-an-appointment form in the expanded day-panel row.
// Submits POST /api/appointments/{id}/reschedule with a fresh
// idempotency key per attempt; the new time is picked in clinic-local
// time (isoAt) and the end keeps the original duration. Backend errors
// are translated to plain language by status: 409 slot taken / outside
// hours, 422 past slot, 404 appointment gone.
function RescheduleForm({ appointment, clinic, onMoved }) {
  const { t } = useLang();
  const qc = useQueryClient();
  const tz = clinic?.timezone || TZ;
  const [initialDate, initialTime] = localDateTime(appointment.starts_at, tz);
  const [date, setDate] = useState(initialDate);
  const [time, setTime] = useState(initialTime);
  const [error, setError] = useState(null);

  const mutation = useMutation({
    mutationFn: () => {
      const startsAt = isoAt(date, time, tz);
      let endsAt;
      if (appointment.starts_at && appointment.ends_at) {
        const durationMin =
          (new Date(appointment.ends_at).getTime() - new Date(appointment.starts_at).getTime()) / 60000;
        if (durationMin > 0) endsAt = shiftIsoMinutes(startsAt, durationMin, tz);
      }
      return rescheduleAppointment({
        data: {
          id: appointment.id,
          startsAt,
          endsAt,
          doctorId: appointment.doctor_id || undefined,
          serviceId: appointment.service_id || undefined,
          idempotencyKey:
            typeof crypto !== "undefined" && crypto.randomUUID
              ? crypto.randomUUID()
              : `${Date.now()}-${Math.random().toString(36).slice(2)}`,
        },
      });
    },
    onSuccess: () => {
      // Refresh the calendar grid (range query) and the selected day's
      // panel, so the moved appointment shows at its new time.
      qc.invalidateQueries({ queryKey: ["appointments-range", clinic.id] });
      qc.invalidateQueries({ queryKey: ["appointments", clinic.id] });
      qc.invalidateQueries({ queryKey: ["reports", clinic.id] });
      toast.success(t("appt.rescheduled"));
      onMoved();
    },
    onError: (e) => {
      const status = e?.status;
      if (status === 409) setError(t("appt.reschedule_slot_taken"));
      else if (status === 422) setError(t("appt.reschedule_past"));
      else if (status === 404) setError(t("appt.reschedule_not_found"));
      else setError(e?.message || t("appt.reschedule_failed"));
    },
  });

  const submit = () => {
    if (!date || !time) return;
    if (isPast(date, time, new Date(), tz)) {
      setError(t("appt.reschedule_past"));
      return;
    }
    setError(null);
    mutation.mutate();
  };

  return (
    <div className="mt-3 rounded-xl bg-muted/60 p-3">
      <div className="text-[13px] font-medium">{t("appt.reschedule")}</div>
      <div className="mt-2 flex flex-wrap items-end gap-2">
        <label className="block">
          <span className="mb-1 block text-[13px] text-muted-foreground">{t("appt.reschedule_date")}</span>
          <input
            type="date"
            value={date}
            onChange={(e) => setDate(e.target.value)}
            disabled={mutation.isPending}
            className={inputClass}
          />
        </label>
        <label className="block">
          <span className="mb-1 block text-[13px] text-muted-foreground">{t("appt.reschedule_time")}</span>
          <input
            type="time"
            value={time}
            onChange={(e) => setTime(e.target.value)}
            disabled={mutation.isPending}
            className={inputClass}
          />
        </label>
        <button
          onClick={submit}
          disabled={mutation.isPending || !date || !time}
          className="inline-flex items-center gap-1 rounded-full bg-brand px-3 py-2 text-[13px] font-medium text-primary-foreground disabled:opacity-50"
        >
          {mutation.isPending ? <Loader2 className="h-3 w-3 animate-spin" /> : <CalendarClock className="h-3 w-3" />}
          {mutation.isPending ? t("appt.reschedule_moving") : t("appt.reschedule_btn")}
        </button>
      </div>
      {error && <p className="mt-2 text-[13px] font-medium text-destructive">{error}</p>}
    </div>
  );
}

// Inline manual-booking form above the calendar. Submits the same
// POST /api/appointments the agent's booking path uses — no second
// endpoint: the start is picked in clinic-local time (isoAt), the end
// is the service's duration_minutes (30 when the service has none),
// and the server answers 409 when the slot is already taken and 422
// for a bad value, both translated to plain language below.
function NewAppointmentForm({ clinic, selected, onClose, onBooked }) {
  const { t } = useLang();
  const qc = useQueryClient();
  const tz = clinic?.timezone || TZ;
  const services = (clinic?.services || []).filter((s) => s.is_active !== false);
  const doctors = (clinic?.doctors || []).filter((d) => d.is_active !== false);
  const [phone, setPhone] = useState("");
  const [name, setName] = useState("");
  const [serviceId, setServiceId] = useState("");
  const [doctorId, setDoctorId] = useState("");
  const [date, setDate] = useState(selected);
  const [time, setTime] = useState("");
  const [error, setError] = useState(null);

  const service = services.find((s) => s.id === serviceId) || null;
  const duration = service?.duration_minutes || 30;

  const mutation = useMutation({
    mutationFn: () => {
      const startsAt = isoAt(date, time, tz);
      return createAppointment({
        data: {
          patientPhone: phone.trim(),
          patientName: name.trim() || undefined,
          serviceId: serviceId || undefined,
          doctorId: doctorId || undefined,
          startsAt,
          endsAt: shiftIsoMinutes(startsAt, duration, tz),
          status: "confirmed",
        },
      });
    },
    onSuccess: (appt) => {
      qc.invalidateQueries({ queryKey: ["appointments-range", clinic.id] });
      qc.invalidateQueries({ queryKey: ["appointments", clinic.id] });
      qc.invalidateQueries({ queryKey: ["reports", clinic.id] });
      toast.success(t("appt.booked"));
      onBooked(appt);
    },
    onError: (e) => {
      const status = e?.status;
      if (status === 409) setError(t("appt.booking_slot_taken"));
      else if (status === 422) setError(e?.message || t("appt.booking_failed"));
      else setError(e?.message || t("appt.booking_failed"));
    },
  });

  const submit = () => {
    if (!phone.trim() || !date || !time) return;
    if (isPast(date, time, new Date(), tz)) {
      setError(t("appt.reschedule_past"));
      return;
    }
    setError(null);
    mutation.mutate();
  };

  return (
    <section className="mb-3 rounded-2xl border border-border bg-card p-4">
      <div className="flex items-center justify-between gap-2">
        <h2 className="font-heading text-base font-semibold">{t("appt.new_booking_title")}</h2>
        <button
          onClick={onClose}
          title={t("common.go_back")}
          aria-label={t("common.go_back")}
          className="grid h-8 w-8 place-items-center rounded-full text-muted-foreground hover:bg-accent hover:text-foreground"
        >
          <X className="h-4 w-4" />
        </button>
      </div>
      <div className="mt-3 grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
        <label className="block">
          <span className="mb-1 block text-[13px] text-muted-foreground">{t("appt.patient_phone")}</span>
          <input
            type="tel"
            dir="ltr"
            value={phone}
            onChange={(e) => setPhone(e.target.value)}
            placeholder="+9665…"
            disabled={mutation.isPending}
            className={inputClass}
          />
        </label>
        <label className="block">
          <span className="mb-1 block text-[13px] text-muted-foreground">{t("appt.patient_name")}</span>
          <input
            type="text"
            value={name}
            onChange={(e) => setName(e.target.value)}
            disabled={mutation.isPending}
            className={inputClass}
          />
        </label>
        <label className="block">
          <span className="mb-1 block text-[13px] text-muted-foreground">{t("appt.service")}</span>
          <select value={serviceId} onChange={(e) => setServiceId(e.target.value)} disabled={mutation.isPending} className={inputClass}>
            <option value="">{t("appt.no_service")}</option>
            {services.map((s) => (
              <option key={s.id} value={s.id}>
                {s.name}
                {s.price ? ` — ${s.price} ${clinic?.currency || "SAR"}` : ""}
              </option>
            ))}
          </select>
        </label>
        <label className="block">
          <span className="mb-1 block text-[13px] text-muted-foreground">{t("appt.doctor")}</span>
          <select value={doctorId} onChange={(e) => setDoctorId(e.target.value)} disabled={mutation.isPending} className={inputClass}>
            <option value="">{t("appt.any_doctor")}</option>
            {doctors.map((d) => (
              <option key={d.id} value={d.id}>
                {d.name}
              </option>
            ))}
          </select>
        </label>
        <label className="block">
          <span className="mb-1 block text-[13px] text-muted-foreground">{t("appt.reschedule_date")}</span>
          <input
            type="date"
            value={date}
            onChange={(e) => setDate(e.target.value)}
            disabled={mutation.isPending}
            className={inputClass}
          />
        </label>
        <label className="block">
          <span className="mb-1 block text-[13px] text-muted-foreground">{t("appt.reschedule_time")}</span>
          <input
            type="time"
            value={time}
            onChange={(e) => setTime(e.target.value)}
            disabled={mutation.isPending}
            className={inputClass}
          />
        </label>
      </div>
      <p className="mt-2 text-[13px] text-muted-foreground">{t("appt.booking_duration", { n: duration })}</p>
      {error && <p className="mt-2 text-[13px] font-medium text-destructive">{error}</p>}
      <div className="mt-3">
        <button
          onClick={submit}
          disabled={mutation.isPending || !phone.trim() || !date || !time}
          className="inline-flex items-center gap-1.5 rounded-full bg-brand px-4 py-2 text-[15px] font-medium text-primary-foreground disabled:opacity-50"
        >
          {mutation.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Plus className="h-3.5 w-3.5" />}
          {mutation.isPending ? t("appt.booking") : t("appt.book_btn")}
        </button>
      </div>
    </section>
  );
}

// "YYYY-MM-01" of the visible month.
function shiftMonth(cursor, delta) {
  const [y, m] = cursor.split("-").map(Number);
  const d = new Date(Date.UTC(y, m - 1 + delta, 1));
  return `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, "0")}-01`;
}

function monthDays(cursor) {
  const [y, m] = cursor.split("-").map(Number);
  const days = new Date(Date.UTC(y, m, 0)).getUTCDate();
  const out = [];
  for (let d = 1; d <= days; d++) out.push(`${cursor.slice(0, 8)}${String(d).padStart(2, "0")}`);
  return out;
}

// Week starts Sunday — the same Sunday = 0 convention as DAY_NAMES and the
// booking settings day picker.
function weekDaysOf(date) {
  const start = addDays(date, -weekdayOf(date));
  return Array.from({ length: 7 }, (_, i) => addDays(start, i));
}

function AppointmentsPage() {
  const { clinic } = useClinic();
  const { lang, t } = useLang();
  const statusLabels = lang === "en" ? STATUS_LABELS_EN : STATUS_LABELS;
  const dayNames = lang === "en" ? DAY_NAMES_EN : DAY_NAMES;
  const locale = lang === "ar" ? "ar-u-ca-gregory" : "en";
  const fetchAppointments = listAppointments;
  const setStatus = setAppointmentStatus;
  const qc = useQueryClient();
  const tz = clinic?.timezone || TZ;

  const today = dateStr(new Date(), tz);
  const [view, setView] = useState("month");
  const [cursor, setCursor] = useState(`${today.slice(0, 7)}-01`);
  const [selected, setSelected] = useState(today);
  const [expandedId, setExpandedId] = useState(null);
  const [bookingOpen, setBookingOpen] = useState(false);

  // Grid data: ONE range query for the visible month (or week) — the
  // backend serves `from_date`/`to_date` with a 500-row cap, so a whole
  // month loads in a single request and every day shows its appointments
  // + counts. The selected day's panel keeps its own per-day query
  // (same key the rest of the app uses) because only it carries the
  // open booking requests.
  const range = useMemo(() => {
    if (view === "month") {
      const days = monthDays(cursor);
      return { from: days[0], to: days[days.length - 1] };
    }
    if (view === "week") {
      const days = weekDaysOf(selected);
      return { from: days[0], to: days[6] };
    }
    return null;
  }, [view, cursor, selected]);

  const rangeQuery = useQuery({
    queryKey: ["appointments-range", clinic?.id, range?.from, range?.to],
    queryFn: () =>
      fetchAppointments({ data: { clinicId: clinic.id, fromDate: range.from, toDate: range.to, limit: 500 } }),
    enabled: !!clinic?.id && !!range,
    staleTime: 30000,
  });

  const byDay = useMemo(() => {
    const map = {};
    for (const a of rangeQuery.data?.appointments || []) {
      // Group by the CLINIC-local date, not the UTC date slice — an
      // appointment at 00:30 clinic time is 21:30 UTC the day before.
      const day = dateLabel(a.starts_at, tz);
      if (!day) continue;
      (map[day] ||= []).push(a);
    }
    return map;
  }, [rangeQuery.data, tz]);

  const dayQuery = useQuery({
    queryKey: ["appointments", clinic?.id, selected],
    queryFn: () => fetchAppointments({ data: { clinicId: clinic.id, date: selected } }),
    enabled: !!clinic?.id,
    staleTime: 30000,
  });

  const mutation = useMutation({
    mutationFn: (payload) => setStatus({ data: { clinicId: clinic.id, ...payload } }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["appointments-range", clinic.id] });
      qc.invalidateQueries({ queryKey: ["appointments", clinic.id] });
      qc.invalidateQueries({ queryKey: ["reports", clinic.id] });
      toast.success(t("toast.appt_updated"));
    },
    onError: (e) => toast.error(e?.message || t("toast.appt_update_failed")),
  });

  const monthTitle = (isoDate) =>
    new Intl.DateTimeFormat(locale, { month: "long", year: "numeric" }).format(
      new Date(`${isoDate.slice(0, 10)}T12:00:00Z`),
    );

  const dayTitle = (isoDate) =>
    new Intl.DateTimeFormat(locale, { weekday: "long", day: "numeric", month: "long", year: "numeric" }).format(
      new Date(`${isoDate.slice(0, 10)}T12:00:00Z`),
    );

  const title =
    view === "month" ? monthTitle(cursor) : view === "week" ? monthTitle(weekDaysOf(selected)[0]) : dayTitle(selected);

  const goToday = () => {
    setSelected(today);
    setCursor(`${today.slice(0, 7)}-01`);
  };
  const step = (delta) => {
    if (view === "month") setCursor((c) => shiftMonth(c, delta));
    else if (view === "week") {
      const next = addDays(selected, delta * 7);
      setSelected(next);
      setCursor(`${next.slice(0, 7)}-01`);
    } else {
      const next = addDays(selected, delta);
      setSelected(next);
      setCursor(`${next.slice(0, 7)}-01`);
    }
  };
  const pickDay = (day) => {
    setSelected(day);
    setCursor(`${day.slice(0, 7)}-01`);
    setExpandedId(null);
  };

  const dayData = dayQuery.data || { appointments: [], requests: [] };
  const items = dayData.appointments || [];
  const requests = (dayData.requests || []).filter((r) => !r.starts_at);
  const selectedLoading = dayQuery.isLoading;

  const appointmentRow = (a) => {
    const expanded = expandedId === a.id;
    return (
      <li key={a.id} className="overflow-hidden rounded-xl border border-border">
        <button
          type="button"
          onClick={() => setExpandedId(expanded ? null : a.id)}
          className="flex w-full flex-wrap items-center justify-between gap-2 p-3 text-start"
        >
          <span className="flex min-w-0 items-center gap-3">
            <span className="shrink-0 rounded-lg bg-brand-soft px-2 py-1 font-mono text-[13px] text-brand">
              {timeLabel(a.starts_at, tz)}
            </span>
            <span className="min-w-0">
              <span className="block truncate text-[15px] font-medium">{a.patient_name || a.patient_phone}</span>
              <span className="block truncate text-[13px] text-muted-foreground">
                {a.service_name || t("appt.fallback_service")}
              </span>
            </span>
          </span>
          <span className="shrink-0 rounded-full bg-muted px-2 py-0.5 text-[13px] text-muted-foreground">
            {statusLabels[a.status] || a.status}
          </span>
        </button>
        {expanded && (
          <div className="border-t border-border px-3 py-2">
            <div className="text-[13px] text-muted-foreground">
              {a.service_name || t("appt.fallback_service")} · {a.doctor_name || t("appt.fallback_doctor")} ·{" "}
              {a.price ? `${a.price} ${clinic?.currency || "SAR"}` : "—"}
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
            {(a.status === "confirmed" || a.status === "requested") && a.starts_at && (
              <RescheduleForm appointment={a} clinic={clinic} onMoved={() => setExpandedId(null)} />
            )}
          </div>
        )}
      </li>
    );
  };

  const dayPanel = (
    <section className="rounded-2xl border border-border bg-card p-4">
      <h2 className="font-heading text-base font-semibold">{t("appt.schedule_for", { date: selected })}</h2>
      {selectedLoading ? (
        <div className="py-6 text-center text-[13px] text-muted-foreground">{t("dash.loading")}</div>
      ) : items.length === 0 ? (
        <div className="mt-3 rounded-xl bg-muted/60 px-4 py-6 text-center text-[15px] text-muted-foreground">
          {t("appt.empty_day")}
        </div>
      ) : (
        <ul className="mt-3 space-y-2">{items.map(appointmentRow)}</ul>
      )}

      <h3 className="mb-1 mt-5 font-heading text-base font-semibold">{t("appt.requests_title")}</h3>
      <p className="mb-3 text-[15px] leading-6 text-muted-foreground">{t("appt.requests_subtitle")}</p>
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
  );

  // Month grid cells: leading blanks + the month's days (trailing cells
  // are blank — only the visible month's days are fetched, so adjacent
  // months show no dots).
  const monthCells = useMemo(() => {
    const leading = weekdayOf(cursor);
    const days = monthDays(cursor);
    const cells = Array.from({ length: leading }, () => null);
    days.forEach((d) => cells.push(d));
    while (cells.length % 7 !== 0) cells.push(null);
    return cells;
  }, [cursor]);

  const monthGrid = (
    <div className="overflow-hidden rounded-2xl border border-border bg-card">
      <div className="grid grid-cols-7 border-b border-border bg-muted/40">
        {dayNames.map((d) => (
          <div key={d} className="truncate px-1 py-2 text-center text-[13px] font-medium text-muted-foreground">
            {d}
          </div>
        ))}
      </div>
      <div className="grid grid-cols-7 gap-px bg-border">
        {monthCells.map((day, i) => {
          if (!day) return <div key={`blank-${i}`} className="min-h-[92px] bg-card opacity-40" />;
          const list = byDay[day] || [];
          const isToday = day === today;
          const isSelected = day === selected;
          const shown = list.slice(0, 3);
          return (
            <button
              key={day}
              type="button"
              onClick={() => pickDay(day)}
              className={`min-h-[92px] bg-card p-1.5 text-start align-top transition-colors hover:bg-accent/50 ${
                isSelected ? "bg-brand-soft/50 ring-2 ring-inset ring-brand" : ""
              }`}
            >
              <span
                className={`grid h-6 w-6 place-items-center rounded-full text-[13px] font-medium ${
                  isToday ? "bg-brand text-primary-foreground" : "text-foreground/80"
                }`}
              >
                {Number(day.slice(8, 10))}
              </span>
              <span className="mt-1 block space-y-0.5">
                {shown.map((a) => (
                  <span
                    key={a.id}
                    className={`block truncate rounded px-1 py-px text-[12px] leading-5 ${STATUS_CHIP[a.status] || "bg-muted text-muted-foreground"}`}
                  >
                    {timeLabel(a.starts_at, tz)} {a.patient_name || a.patient_phone}
                  </span>
                ))}
                {list.length > 3 && (
                  <span className="block px-1 text-[12px] font-medium text-muted-foreground">
                    {t("cal.more", { n: list.length - 3 })}
                  </span>
                )}
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );

  const weekDays = view === "week" ? weekDaysOf(selected) : [];
  const weekGrid = (
    <div className="grid grid-cols-1 gap-2 sm:grid-cols-7">
      {weekDays.map((day) => {
        const list = byDay[day] || [];
        const isToday = day === today;
        const isSelected = day === selected;
        return (
          <button
            key={day}
            type="button"
            onClick={() => pickDay(day)}
            className={`min-h-[120px] rounded-2xl border border-border bg-card p-2 text-start transition-colors hover:bg-accent/50 ${
              isSelected ? "bg-brand-soft/50 ring-2 ring-inset ring-brand" : ""
            }`}
          >
            <span className="flex items-center justify-between gap-1">
              <span className="truncate text-[13px] font-medium text-muted-foreground">{dayNames[weekdayOf(day)]}</span>
              <span
                className={`grid h-6 w-6 shrink-0 place-items-center rounded-full text-[13px] font-medium ${
                  isToday ? "bg-brand text-primary-foreground" : "text-foreground/80"
                }`}
              >
                {Number(day.slice(8, 10))}
              </span>
            </span>
            <span className="mt-2 block space-y-1">
              {list.length === 0 && <span className="block text-[12px] text-muted-foreground/60">—</span>}
              {list.map((a) => (
                <span
                  key={a.id}
                  className={`block truncate rounded px-1 py-px text-[12px] leading-5 ${STATUS_CHIP[a.status] || "bg-muted text-muted-foreground"}`}
                >
                  {timeLabel(a.starts_at, tz)} {a.patient_name || a.patient_phone}
                </span>
              ))}
            </span>
          </button>
        );
      })}
    </div>
  );

  return (
    <div>
      <PageHeader
        title={t("appt.title")}
        subtitle={t("appt.subtitle")}
        actions={
          <div className="flex flex-wrap items-center gap-2">
            <button
              onClick={() => setBookingOpen((v) => !v)}
              className="inline-flex items-center gap-1.5 rounded-full bg-brand px-4 py-2 text-[15px] font-medium text-primary-foreground"
            >
              <Plus className="h-4 w-4" />
              {t("appt.new_booking")}
            </button>
            <div className="flex rounded-full border border-border bg-card p-0.5">
              {VIEWS.map((v) => (
                <button
                  key={v}
                  onClick={() => setView(v)}
                  className={`rounded-full px-3 py-1.5 text-[15px] transition-colors ${
                    view === v ? "bg-brand font-medium text-primary-foreground" : "text-muted-foreground hover:text-foreground"
                  }`}
                >
                  {t(`cal.view_${v}`)}
                </button>
              ))}
            </div>
            <div className="flex items-center gap-1 rounded-full border border-border bg-card p-0.5">
              <button
                onClick={() => step(-1)}
                title={t("cal.prev")}
                aria-label={t("cal.prev")}
                className="grid h-8 w-8 place-items-center rounded-full text-muted-foreground hover:bg-accent hover:text-foreground"
              >
                <ChevronLeft className="h-4 w-4 rtl:rotate-180" />
              </button>
              <button
                onClick={goToday}
                className="rounded-full px-3 py-1.5 text-[15px] font-medium text-foreground/80 hover:bg-accent"
              >
                {t("cal.today")}
              </button>
              <button
                onClick={() => step(1)}
                title={t("cal.next")}
                aria-label={t("cal.next")}
                className="grid h-8 w-8 place-items-center rounded-full text-muted-foreground hover:bg-accent hover:text-foreground"
              >
                <ChevronRight className="h-4 w-4 rtl:rotate-180" />
              </button>
            </div>
          </div>
        }
      />

      {bookingOpen && (
        <NewAppointmentForm
          clinic={clinic}
          selected={selected}
          onClose={() => setBookingOpen(false)}
          onBooked={(appt) => {
            setBookingOpen(false);
            if (appt?.starts_at) {
              const [day] = localDateTime(appt.starts_at, tz);
              if (day) pickDay(day);
            }
          }}
        />
      )}

      <div className="mb-3 flex items-center justify-between gap-3">
        <h2 className="font-heading text-lg font-semibold">{title}</h2>
        <span className="flex flex-wrap items-center gap-2 text-[13px] text-muted-foreground">
          {["confirmed", "requested", "completed", "no_show", "cancelled"].map((s) => (
            <span key={s} className="inline-flex items-center gap-1">
              <span className={`inline-block h-2.5 w-2.5 rounded-full ${STATUS_DOT[s]}`} />
              {statusLabels[s] || s}
            </span>
          ))}
        </span>
      </div>

      {view === "day" ? (
        dayPanel
      ) : (
        <div className="grid gap-3 lg:grid-cols-[1fr_340px]">
          {view === "month" ? monthGrid : weekGrid}
          {dayPanel}
        </div>
      )}
    </div>
  );
}
