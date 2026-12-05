import { createFileRoute } from "@tanstack/react-router";
import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Brain, ChevronDown, ChevronUp, Loader2 } from "lucide-react";
import PageHeader from "@/components/app/PageHeader";
import { useClinic } from "@/components/app/ClinicContext";
import { getAgentTrace, listAgentTraces } from "@/lib/api";
import { useLang } from "@/lib/i18n";

export const Route = createFileRoute("/_authed/traces")({
  component: TracesPage,
});

const OUTCOME_FILTERS = ["all", "replied", "withheld", "handed_over"];
const PAGE_SIZE = 25;

function outcomeLabel(t, outcome) {
  return t(`traces.outcome_${outcome}`) || outcome;
}

function outcomeTone(outcome) {
  if (outcome === "replied") return "text-emerald-600 dark:text-emerald-400";
  if (outcome === "withheld") return "text-amber-600 dark:text-amber-400";
  if (outcome === "handed_over") return "text-sky-600 dark:text-sky-400";
  return "text-muted-foreground";
}

function fmtTime(iso, lang) {
  if (!iso) return "—";
  try {
    return new Date(iso).toLocaleString(lang === "ar" ? "ar" : "en-GB", {
      day: "numeric",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return iso;
  }
}

function fmtSeconds(value, t) {
  if (value === null || value === undefined) return "—";
  return `${Number(value).toFixed(1)} ${t("traces.seconds")}`;
}

/** Long text, collapsed to a few lines with a show-more toggle. */
function LongText({ text, lines = 6 }) {
  const [open, setOpen] = useState(false);
  const { t } = useLang();
  const str = typeof text === "string" ? text : JSON.stringify(text, null, 2);
  const long = str.length > 600;
  return (
    <div>
      <pre
        className={`whitespace-pre-wrap break-words font-sans text-[14px] leading-6 text-foreground/90 ${open ? "" : "line-clamp-6"}`}
        style={open ? undefined : { WebkitLineClamp: lines }}
      >
        {str}
      </pre>
      {long && (
        <button
          type="button"
          onClick={() => setOpen(!open)}
          className="mt-1 inline-flex items-center gap-1 text-[13px] font-medium text-brand hover:underline"
        >
          {open ? t("traces.show_less") : t("traces.show_more")}
          {open ? <ChevronUp className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
        </button>
      )}
    </div>
  );
}

function Section({ title, children }) {
  return (
    <section className="rounded-2xl border border-border bg-card p-4">
      <h3 className="mb-3 text-[15px] font-semibold">{title}</h3>
      <div className="space-y-3">{children}</div>
    </section>
  );
}

function Labeled({ label, children }) {
  return (
    <div>
      <div className="mb-1 text-[13px] font-medium text-muted-foreground">{label}</div>
      {children}
    </div>
  );
}

function verdictText(t, decisions) {
  const verifier = decisions?.verifier;
  if (verifier === "passed") return t("traces.verifier_passed");
  if (verifier && verifier !== "not_run") return `${t("traces.verifier_failed")}: ${verifier}`;
  return "—";
}

/** One trace, step by step, in plain language. */
function TraceDetail({ trace }) {
  const { t, lang } = useLang();
  const decisions = trace.decisions || {};
  const transcript = trace.transcript || [];
  const toolCalls = trace.tool_calls || [];
  const timings = trace.timings || {};
  const modelCalls = timings.runner?.model_calls || [];

  // Step 1 — what the agent was told: the base prompt, then the
  // system context lines, then history, then the patient message.
  const systemMessages = transcript.filter((m) => m.role === "system");
  const basePrompt = systemMessages[0];
  const contextMessages = systemMessages.slice(1);
  const historyMessages = transcript.filter((m) => m.role === "user" || m.role === "assistant");
  const patientMessages = historyMessages.filter((m) => m.role === "user");
  const lastPatient = patientMessages[patientMessages.length - 1];

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-x-5 gap-y-1 rounded-2xl border border-border bg-card px-4 py-3 text-[14px]">
        <span>
          <span className="text-muted-foreground">{t("traces.patient")}: </span>
          <span className="font-medium">{trace.patient_name || trace.patient_phone || "—"}</span>
        </span>
        <span>
          <span className="text-muted-foreground">{t("traces.channel")}: </span>
          {trace.channel || "—"}
        </span>
        <span>
          <span className="text-muted-foreground">{t("traces.model")}: </span>
          {trace.model || "—"}
        </span>
        <span>
          <span className="text-muted-foreground">{t("traces.duration")}: </span>
          {fmtSeconds(timings.total_s, t)}
        </span>
        <span>
          <span className="text-muted-foreground">{t("traces.tokens")}: </span>
          {trace.tokens_in + trace.tokens_out}
        </span>
        <span className={`font-medium ${outcomeTone(trace.outcome)}`}>
          {outcomeLabel(t, trace.outcome)}
        </span>
      </div>

      <Section title={`1. ${t("traces.step_told")}`}>
        {basePrompt ? (
          <Labeled label={t("traces.system_prompt")}>
            <LongText text={basePrompt.content} />
          </Labeled>
        ) : (
          <p className="text-[14px] text-muted-foreground">{t("traces.no_transcript")}</p>
        )}
        {contextMessages.map((m, i) => (
          <Labeled key={i} label={t("traces.context")}>
            <LongText text={m.content} />
          </Labeled>
        ))}
        {patientMessages.length > 1 && (
          <Labeled label={t("traces.history")}>
            {patientMessages.slice(0, -1).map((m, i) => (
              <p key={i} className="text-[14px] leading-6 text-foreground/90">
                {typeof m.content === "string" ? m.content : ""}
              </p>
            ))}
          </Labeled>
        )}
        {lastPatient && (
          <Labeled label={t("traces.patient_message")}>
            <p className="text-[14px] leading-6 text-foreground/90">
              {typeof lastPatient.content === "string" ? lastPatient.content : ""}
            </p>
          </Labeled>
        )}
      </Section>

      <Section title={`2. ${t("traces.step_checked")}`}>
        {toolCalls.length === 0 ? (
          <p className="text-[14px] text-muted-foreground">{t("traces.no_tools")}</p>
        ) : (
          toolCalls.map((call, i) => (
            <div key={i} className="rounded-xl border border-border bg-background/60 p-3">
              <div className="flex flex-wrap items-center gap-2 text-[14px]">
                <span className="font-semibold">{call.name}</span>
                <span className={call.status === "ok" ? "text-emerald-600 dark:text-emerald-400" : "text-red-600 dark:text-red-400"}>
                  {call.status}
                </span>
                {call.prefetched && (
                  <span className="rounded-full bg-muted px-2 py-0.5 text-[12px] text-muted-foreground">
                    {t("traces.tool_prefetched")}
                  </span>
                )}
                {call.cached && (
                  <span className="rounded-full bg-muted px-2 py-0.5 text-[12px] text-muted-foreground">
                    {t("traces.tool_cached")}
                  </span>
                )}
              </div>
              <div className="mt-2">
                <LongText text={call.arguments ?? {}} lines={3} />
              </div>
              {call.status === "ok" && call.result !== undefined && (
                <div className="mt-2">
                  <div className="mb-1 text-[13px] font-medium text-muted-foreground">{t("traces.tool_result")}</div>
                  <LongText text={call.result} lines={4} />
                </div>
              )}
              {call.status !== "ok" && call.error && (
                <div className="mt-2">
                  <div className="mb-1 text-[13px] font-medium text-muted-foreground">{t("traces.tool_error")}</div>
                  <p className="text-[14px] text-red-600 dark:text-red-400">{String(call.error)}</p>
                </div>
              )}
            </div>
          ))
        )}
        {modelCalls.length > 0 && (
          <Labeled label={t("traces.timings")}>
            <p className="text-[14px] leading-6 text-foreground/90">
              {t("traces.total_time")}: {fmtSeconds(timings.total_s, t)}
              {" · "}
              {modelCalls.map((c) => `${c.kind}: ${fmtSeconds(c.seconds, t)}`).join(" · ")}
            </p>
          </Labeled>
        )}
      </Section>

      <Section title={`3. ${t("traces.step_decided")}`}>
        <dl className="grid gap-2 text-[14px] sm:grid-cols-2">
          <div>
            <dt className="text-muted-foreground">{t("traces.grounding")}</dt>
            <dd className="font-medium">
              {decisions.grounding === "ok"
                ? t("traces.grounding_ok")
                : decisions.grounding === "failed"
                  ? t("traces.grounding_failed")
                  : decisions.grounding || "—"}
            </dd>
          </div>
          <div>
            <dt className="text-muted-foreground">{t("traces.verdict")}</dt>
            <dd className="font-medium">{verdictText(t, decisions)}</dd>
          </div>
          <div>
            <dt className="text-muted-foreground">{t("traces.medical_gate")}</dt>
            <dd className="font-medium">{decisions.medical_gate || "—"}</dd>
          </div>
          <div>
            <dt className="text-muted-foreground">{t("traces.image_gate")}</dt>
            <dd className="font-medium">{decisions.image_gate || "—"}</dd>
          </div>
          {decisions.guardrail && (
            <div>
              <dt className="text-muted-foreground">{t("traces.guardrail")}</dt>
              <dd className="font-medium">{decisions.guardrail}</dd>
            </div>
          )}
          {decisions.handover && (
            <div>
              <dt className="text-muted-foreground">{t("traces.handover")}</dt>
              <dd className="font-medium">
                {decisions.handover.reason}
                {decisions.handover.note ? ` — ${decisions.handover.note}` : ""}
              </dd>
            </div>
          )}
          {decisions.blocked_reason && (
            <div>
              <dt className="text-muted-foreground">{t("traces.blocked")}</dt>
              <dd className="font-medium">{decisions.blocked_reason}</dd>
            </div>
          )}
          {decisions.draft_commit && (
            <div>
              <dt className="text-muted-foreground">{t("traces.draft_commit")}</dt>
              <dd className="font-medium">{decisions.draft_commit}</dd>
            </div>
          )}
        </dl>
      </Section>

      <Section title={`4. ${t("traces.step_reply")}`}>
        {trace.reply ? (
          <p className="text-[15px] leading-7">{trace.reply}</p>
        ) : (
          <p className="text-[14px] text-muted-foreground">
            {decisions.blocked_reason || outcomeLabel(t, trace.outcome)}
          </p>
        )}
      </Section>
    </div>
  );
}

function TracesPage() {
  const { clinic } = useClinic();
  const { lang, t } = useLang();
  const [filter, setFilter] = useState("all");
  const [selectedId, setSelectedId] = useState(null);

  const listQuery = useQuery({
    queryKey: ["agent-traces", clinic?.id, filter],
    queryFn: () =>
      listAgentTraces({
        data: {
          clinicId: clinic.id,
          limit: PAGE_SIZE,
          outcome: filter === "all" ? undefined : filter,
        },
      }),
    enabled: !!clinic?.id,
  });

  const traces = listQuery.data?.traces || [];
  const selected = useMemo(
    () => traces.find((row) => row.id === selectedId) || traces[0] || null,
    [traces, selectedId],
  );

  const detailQuery = useQuery({
    queryKey: ["agent-trace", clinic?.id, selected?.id],
    queryFn: () => getAgentTrace({ data: { clinicId: clinic.id, traceId: selected.id } }),
    enabled: !!clinic?.id && !!selected?.id,
  });

  return (
    <div>
      <PageHeader title={t("traces.title")} subtitle={t("traces.subtitle")} />

      <div className="mb-3 flex flex-wrap gap-2">
        {OUTCOME_FILTERS.map((f) => (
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
            {f === "all" ? t("traces.filter_all") : outcomeLabel(t, f)}
          </button>
        ))}
      </div>

      {listQuery.isPending ? (
        <p className="flex items-center gap-2 text-[15px] text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" /> {t("traces.loading")}
        </p>
      ) : listQuery.isError ? (
        <p className="text-[15px] text-red-600 dark:text-red-400">{t("traces.load_error")}</p>
      ) : traces.length === 0 ? (
        <p className="text-[15px] text-muted-foreground">{t("traces.empty")}</p>
      ) : (
        <div className="grid gap-4 lg:grid-cols-[340px_1fr]">
          <div className="space-y-2">
            {traces.map((row) => (
              <button
                key={row.id}
                type="button"
                onClick={() => setSelectedId(row.id)}
                className={`w-full rounded-2xl border p-3 text-start ${
                  selected?.id === row.id
                    ? "border-brand bg-card"
                    : "border-border bg-card/60 hover:bg-card"
                }`}
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="flex items-center gap-1.5 text-[14px] font-medium">
                    <Brain className="h-4 w-4 text-muted-foreground" />
                    {row.patient_name || row.patient_phone || "—"}
                  </span>
                  <span className="text-[13px] text-muted-foreground">{fmtTime(row.created_at, lang)}</span>
                </div>
                <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[13px] text-muted-foreground">
                  <span className={`font-medium ${outcomeTone(row.outcome)}`}>
                    {outcomeLabel(t, row.outcome)}
                  </span>
                  <span>
                    {t("traces.tools")}: {row.tool_call_count}
                  </span>
                  <span>{fmtSeconds(row.duration_s, t)}</span>
                  {row.channel && <span>{row.channel}</span>}
                </div>
              </button>
            ))}
          </div>

          <div>
            {detailQuery.isPending ? (
              <p className="flex items-center gap-2 text-[15px] text-muted-foreground">
                <Loader2 className="h-4 w-4 animate-spin" /> {t("traces.loading")}
              </p>
            ) : detailQuery.isError ? (
              <p className="text-[15px] text-red-600 dark:text-red-400">{t("traces.load_error")}</p>
            ) : detailQuery.data?.trace ? (
              <TraceDetail trace={detailQuery.data.trace} />
            ) : null}
          </div>
        </div>
      )}
    </div>
  );
}
