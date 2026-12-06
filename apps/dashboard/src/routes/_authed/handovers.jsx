import { createFileRoute, Link } from "@tanstack/react-router";
import { useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Handshake, Loader2, MessageSquareText, RefreshCw } from "lucide-react";
import PageHeader from "@/components/app/PageHeader";
import { useClinic } from "@/components/app/ClinicContext";
import { listConversations, listUnacceptedHandovers } from "@/lib/api";
import { TZ, localDateTime } from "@/lib/core/time";
import { useLang } from "@/lib/i18n";

export const Route = createFileRoute("/_authed/handovers")({
  component: HandoversPage,
});

// Handover reasons the backend actually writes (handover_to_human tool,
// failure-path handovers in turn.py / webhook_reply.py, manual pause from
// the inbox). Unknown reasons fall back to the raw reason string, so a
// new backend reason still shows something readable instead of a key.
const REASON_KEYS = [
  "emergency",
  "medical",
  "complaint",
  "complex_problem",
  "missing_data",
  "customer_request",
  "voice_or_media",
  "bot_message_cap_reached",
  "llm_daily_budget_exceeded",
  "manual_pause",
  "whatsapp_business_app_reply",
  "meta_thread_control",
];

function reasonLabel(t, reason) {
  if (!reason) return "—";
  if (REASON_KEYS.includes(reason)) return t(`handovers.reason_${reason}`);
  return reason;
}

function waitingMinutes(createdAt) {
  if (!createdAt) return null;
  const ms = Date.now() - new Date(createdAt).getTime();
  if (Number.isNaN(ms) || ms < 0) return 0;
  return Math.floor(ms / 60000);
}

// Clinic-local "YYYY-MM-DD · HH:MM" — never a raw slice of the UTC text
// the backend sends (see src/lib/core/time.js).
function fmtTime(iso, tz) {
  if (!iso) return "—";
  const [date, time] = localDateTime(iso, tz);
  return `${date} · ${time}`;
}

function HandoversPage() {
  const { clinic } = useClinic();
  const { t } = useLang();
  const qc = useQueryClient();
  const tz = clinic?.timezone || TZ;
  const [filter, setFilter] = useState("all");
  const [selectedId, setSelectedId] = useState(null);

  const handoversQuery = useQuery({
    queryKey: ["unaccepted-handovers", clinic?.id],
    queryFn: () => listUnacceptedHandovers(),
    enabled: !!clinic?.id,
    // A queue staff watch while they work: refresh on its own clock so
    // a handover accepted elsewhere (or a new one) shows up without a
    // manual reload. Same polling shape as the inbox list (15 s there).
    refetchInterval: 30000,
  });

  // The endpoint carries no patient/channel fields, so the page joins
  // each handover to its conversation from the inbox list — same query
  // key ["conversations", clinicId], so this is served from the cache
  // the sidebar and the inbox page already fill.
  const convsQuery = useQuery({
    queryKey: ["conversations", clinic?.id],
    queryFn: () => listConversations({ data: { clinicId: clinic.id } }),
    enabled: !!clinic?.id,
    staleTime: 30000,
  });

  const handovers = handoversQuery.data?.handovers || [];
  const slaMinutes = handoversQuery.data?.sla_minutes ?? 15;
  const conversations = convsQuery.data?.conversations || [];
  const convById = useMemo(() => {
    const map = new Map();
    for (const c of conversations) map.set(c.id, c);
    return map;
  }, [conversations]);

  // Backend order is oldest first — the longest-waiting handover is the
  // one that needs staff first, so the list keeps that order.
  const filtered = handovers.filter((h) => (filter === "overdue" ? h.overdue : true));
  const overdueCount = handovers.filter((h) => h.overdue).length;
  const selected =
    useMemo(
      () => filtered.find((h) => h.id === selectedId) || filtered[0] || null,
      [filtered, selectedId],
    );

  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["unaccepted-handovers", clinic?.id] });
    qc.invalidateQueries({ queryKey: ["conversations", clinic?.id] });
  };

  return (
    <div className="mx-auto w-full max-w-[1120px]">
      <PageHeader
        title={t("handovers.title")}
        subtitle={t("handovers.subtitle")}
        actions={
          <button
            type="button"
            onClick={refresh}
            disabled={handoversQuery.isFetching}
            className="inline-flex items-center gap-2 rounded-full border border-border bg-card px-4 py-2 text-[15px] text-foreground/80 disabled:opacity-50"
          >
            <RefreshCw className={`h-4 w-4 ${handoversQuery.isFetching ? "animate-spin" : ""}`} />
            {t("handovers.refresh")}
          </button>
        }
      />

      {handoversQuery.isPending ? (
        <p className="flex items-center gap-2 text-[15px] text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" /> {t("handovers.loading")}
        </p>
      ) : handoversQuery.isError ? (
        <p className="text-[15px] text-red-600 dark:text-red-400">{t("handovers.load_error")}</p>
      ) : handovers.length === 0 ? (
        <p className="text-[15px] text-muted-foreground">{t("handovers.empty")}</p>
      ) : (
        <>
          <p className="mb-3 text-[15px] text-muted-foreground">
            {t("handovers.summary", { total: handovers.length, overdue: overdueCount })}
            {` · ${t("handovers.sla", { n: slaMinutes })}`}
          </p>

          <div className="mb-3 flex flex-wrap gap-2">
            {["all", "overdue"].map((f) => (
              <button
                key={f}
                type="button"
                onClick={() => setFilter(f)}
                className={`rounded-full border px-3 py-1.5 text-[14px] ${
                  filter === f
                    ? "border-brand bg-brand text-white"
                    : "border-border bg-card text-foreground/80"
                }`}
              >
                {f === "all"
                  ? t("handovers.filter_all")
                  : t("handovers.filter_overdue")}
              </button>
            ))}
          </div>

          {filtered.length === 0 ? (
            <p className="text-[15px] text-muted-foreground">{t("handovers.empty_overdue")}</p>
          ) : (
            <div className="grid gap-4 lg:grid-cols-[340px_1fr]">
              <div className="space-y-2">
                {filtered.map((h) => {
                  const conv = convById.get(h.conversation_id);
                  const name = conv?.patient_name || conv?.patient_phone || "—";
                  const wait = waitingMinutes(h.created_at);
                  return (
                    <button
                      key={h.id}
                      type="button"
                      onClick={() => setSelectedId(h.id)}
                      className={`w-full rounded-2xl border p-3 text-start ${
                        selected?.id === h.id
                          ? "border-brand bg-card"
                          : "border-border bg-card/60 hover:bg-card"
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="flex min-w-0 items-center gap-1.5 text-[14px] font-medium">
                          <Handshake className="h-4 w-4 shrink-0 text-muted-foreground" />
                          <span className="truncate">{name}</span>
                        </span>
                        <span className="shrink-0 text-[13px] text-muted-foreground">
                          {fmtTime(h.created_at, tz)}
                        </span>
                      </div>
                      <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[13px] text-muted-foreground">
                        <span className="font-medium text-foreground">
                          {reasonLabel(t, h.reason)}
                        </span>
                        {conv?.channel && <span>{conv.channel}</span>}
                        {wait !== null && (
                          <span>{t("handovers.waiting_minutes", { n: wait })}</span>
                        )}
                        {h.overdue && (
                          <span className="rounded-full bg-red-100 px-2 py-0.5 text-[12px] font-medium text-red-700 dark:bg-red-950 dark:text-red-300">
                            {t("handovers.overdue")}
                          </span>
                        )}
                      </div>
                      {conv?.last_preview && (
                        <p className="mt-1 truncate text-[13px] text-muted-foreground">
                          {conv.last_preview}
                        </p>
                      )}
                    </button>
                  );
                })}
              </div>

              <div>
                {selected ? (
                  <HandoverDetail
                    handover={selected}
                    conv={convById.get(selected.conversation_id)}
                    slaMinutes={slaMinutes}
                    tz={tz}
                  />
                ) : null}
              </div>
            </div>
          )}
        </>
      )}
    </div>
  );
}

// Everything staff need to take over without re-asking the patient:
// who, on which channel, why the agent handed over, what the agent
// wrote down, how long the patient has waited, and the way in — the
// conversation itself, in the inbox. There is no "accept" button: the
// backend exposes no accept endpoint, so accepting happens by opening
// the thread and replying there (the reply pauses the bot on it).
function HandoverDetail({ handover, conv, slaMinutes, tz }) {
  const { t } = useLang();
  const wait = waitingMinutes(handover.created_at);
  const name = conv?.patient_name || conv?.patient_phone || "—";
  return (
    <div className="space-y-4">
      <div className="rounded-2xl border border-border bg-card p-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-[17px] font-semibold">{name}</h2>
          {handover.overdue ? (
            <span className="rounded-full bg-red-100 px-2.5 py-1 text-[13px] font-medium text-red-700 dark:bg-red-950 dark:text-red-300">
              {t("handovers.overdue")}
            </span>
          ) : (
            <span className="rounded-full bg-amber-100 px-2.5 py-1 text-[13px] font-medium text-amber-800 dark:bg-amber-950 dark:text-amber-300">
              {t("handovers.open")}
            </span>
          )}
        </div>
        <dl className="mt-3 grid gap-3 text-[14px] sm:grid-cols-2">
          <div>
            <dt className="text-muted-foreground">{t("handovers.patient")}</dt>
            <dd className="font-medium" dir="ltr">
              {conv?.patient_phone || "—"}
            </dd>
          </div>
          <div>
            <dt className="text-muted-foreground">{t("handovers.channel")}</dt>
            <dd className="font-medium">{conv?.channel || "—"}</dd>
          </div>
          <div>
            <dt className="text-muted-foreground">{t("handovers.reason")}</dt>
            <dd className="font-medium">{reasonLabel(t, handover.reason)}</dd>
          </div>
          <div>
            <dt className="text-muted-foreground">{t("handovers.created_at")}</dt>
            <dd className="font-medium">{fmtTime(handover.created_at, tz)}</dd>
          </div>
          <div>
            <dt className="text-muted-foreground">{t("handovers.waiting")}</dt>
            <dd className="font-medium">
              {wait === null
                ? "—"
                : `${t("handovers.waiting_minutes", { n: wait })} · ${t("handovers.sla", { n: slaMinutes })}`}
            </dd>
          </div>
          <div>
            <dt className="text-muted-foreground">{t("handovers.status")}</dt>
            <dd className="font-medium">{t("handovers.open")}</dd>
          </div>
        </dl>
        {handover.note && (
          <div className="mt-3">
            <div className="mb-1 text-[13px] font-medium text-muted-foreground">
              {t("handovers.note")}
            </div>
            <p className="whitespace-pre-wrap break-words text-[14px] leading-6 text-foreground/90">
              {handover.note}
            </p>
          </div>
        )}
        {conv?.last_preview && (
          <div className="mt-3">
            <div className="mb-1 text-[13px] font-medium text-muted-foreground">
              {t("handovers.last_message")}
            </div>
            <p className="flex items-start gap-1.5 text-[14px] leading-6 text-foreground/90">
              <MessageSquareText className="mt-1 h-4 w-4 shrink-0 text-muted-foreground" />
              {conv.last_preview}
            </p>
          </div>
        )}
        <div className="mt-4">
          <Link
            to="/inbox"
            search={{ conversation: handover.conversation_id }}
            className="inline-flex items-center gap-2 rounded-full bg-brand px-4 py-2 text-[15px] text-primary-foreground"
          >
            {t("handovers.open_inbox")}
          </Link>
        </div>
      </div>
    </div>
  );
}
