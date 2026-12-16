import { createFileRoute, Link } from "@tanstack/react-router";
import { useEffect, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Send,
  Loader2,
  RefreshCw,
  AlertTriangle,
  CalendarDays,
  Inbox,
  Bot,
  UserRound,
  ListChecks,
} from "lucide-react";
import PageHeader from "@/components/app/PageHeader";
import { useClinic } from "@/components/app/ClinicContext";
import { simulateMessage } from "@/lib/api";
import { DesktopOfflineNotice, useDesktopOnline } from "@/lib/desktop";
import { useLang } from "@/lib/i18n";

export const Route = createFileRoute("/_authed/simulator")({
  component: SimulatorPage,
});

// The patient simulator (محاكي المريض): talk to the clinic's smart AI
// agent exactly as a patient would on WhatsApp, without touching a real
// WhatsApp number. The backend (POST /api/agent/simulate) runs a real
// agent turn on the `simulator` channel and persists it, so a booking
// made here lands in Appointments and the thread appears in the Inbox —
// that end-to-end proof is the trial's first five minutes.
//
// Each simulated patient is keyed by phone number server-side, so
// "new patient" mints a fresh number and therefore a clean conversation
// (no leftover state, no waiting_human lock from a previous run).
//
// Styling follows the 2026-12-16 redesign: the chat panel is the inbox's
// WhatsApp surface (--wa-* tokens, bubble tails, sender labels — patient
// name vs الايجنت الذكي), the side cards are the dashboard `.surface`.
function freshPhone() {
  const tail = String(Math.floor(10000000 + Math.random() * 90000000));
  return `+9665${tail}`;
}

function SimulatorPage() {
  const { clinic } = useClinic();
  const { t } = useLang();
  const { isDesktop, online } = useDesktopOnline();
  const offlineBlocked = isDesktop && !online;
  const queryClient = useQueryClient();
  const [text, setText] = useState("");
  const [messages, setMessages] = useState([]);
  const [meta, setMeta] = useState(null);
  const [patientName, setPatientName] = useState("سارة العتيبي");
  const [phone, setPhone] = useState(freshPhone);
  const idRef = useRef(0);
  const endRef = useRef(null);

  const nextId = () => {
    idRef.current += 1;
    return idRef.current;
  };

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages]);

  const mutation = useMutation({
    mutationFn: (value) =>
      simulateMessage({
        data: { clinicId: clinic.id, phone, name: patientName.trim() || undefined, text: value },
      }),
    onSuccess: (res) => {
      setMeta(res);
      if (res?.paused) {
        setMessages((prev) => [...prev, { id: nextId(), role: "notice", text: t("sim.paused") }]);
      } else if (res?.reply) {
        setMessages((prev) => [...prev, { id: nextId(), role: "agent", text: res.reply }]);
        if (res.handoff) {
          setMessages((prev) => [...prev, { id: nextId(), role: "notice", text: t("sim.handoff") }]);
        }
      } else {
        setMessages((prev) => [...prev, { id: nextId(), role: "notice", text: t("sim.no_reply") }]);
      }
      // A booking or handover made here must show up immediately on the
      // pages the trial checklist sends the visitor to next.
      queryClient.invalidateQueries({ queryKey: ["appointments"] });
      queryClient.invalidateQueries({ queryKey: ["conversations"] });
      queryClient.invalidateQueries({ queryKey: ["unaccepted-handovers"] });
    },
    onError: (e) => {
      const textKey = e?.status === 503 ? "sim.err_no_llm" : "sim.err_failed";
      setMessages((prev) => [...prev, { id: nextId(), role: "notice", text: t(textKey) }]);
    },
  });

  const send = (value) => {
    if (offlineBlocked || mutation.isPending || !clinic?.id) return;
    const question = value.trim();
    if (!question) return;
    setMessages((prev) => [...prev, { id: nextId(), role: "patient", text: question }]);
    mutation.mutate(question);
  };

  const submit = () => {
    const value = text;
    setText("");
    send(value);
  };

  const newPatient = () => {
    setPhone(freshPhone());
    setMessages([]);
    setMeta(null);
  };

  return (
    <div className="flex flex-col lg:h-[calc(100vh-3.5rem)]">
      <PageHeader
        title={t("sim.title")}
        subtitle={t("sim.subtitle")}
        actions={
          <button onClick={newPatient} className="btn-secondary">
            <RefreshCw className="h-3.5 w-3.5" />
            {t("sim.new_patient")}
          </button>
        }
      />

      <DesktopOfflineNotice kind="assistant" />

      <div className="grid min-h-0 flex-1 gap-4 lg:grid-cols-[1fr_300px]">
        {/* WhatsApp thread surface, same as the inbox (patient's view:
            own messages green at the end side, the smart AI agent's
            replies white at the start side). */}
        <div className="wa-scope flex min-h-[68vh] flex-col overflow-hidden rounded-[20px] border border-[var(--wa-divider)] bg-[var(--wa-bg-panel)] shadow-[0_24px_48px_-28px_hsl(174_45%_12%/0.35)] lg:min-h-0">
          <div className="flex flex-wrap items-center gap-3 border-b border-[var(--wa-header-rule)] bg-[var(--wa-bg-header)] px-4 py-2.5">
            <span className="grid h-10 w-10 shrink-0 place-items-center rounded-full bg-[var(--wa-avatar-bg)] text-[14px] font-semibold text-[var(--wa-avatar-fg)]">
              {(clinic?.name || "—").trim().slice(0, 1)}
            </span>
            <div className="min-w-0 flex-1">
              <div className="truncate text-[15px] font-semibold text-[var(--wa-text)]">{clinic?.name}</div>
              <div className="text-[13px] text-[var(--wa-text-secondary)]">{t("sim.as_patient")}</div>
            </div>
            <label className="flex items-center gap-2 text-[13px] text-[var(--wa-text-secondary)]">
              {t("sim.patient_name")}
              <input
                value={patientName}
                onChange={(e) => setPatientName(e.target.value)}
                disabled={messages.length > 0}
                className="w-36 rounded-full border border-transparent bg-[var(--wa-bg-input)] px-3 py-1.5 text-[14px] text-[var(--wa-text)] outline-none transition-all focus:border-[var(--wa-green)]/50 disabled:opacity-50"
              />
            </label>
            <span className="font-mono text-[13px] text-[var(--wa-text-secondary)]">{phone}</span>
          </div>

          <div className="min-h-0 flex-1 space-y-2 overflow-y-auto bg-[var(--wa-bg-chat)] px-4 py-4 sm:px-6">
            {messages.length === 0 && (
              <div className="mx-auto mt-6 max-w-xl rounded-[20px] bg-[var(--wa-bg-panel)] px-6 py-7 text-center shadow-[0_1px_2px_rgba(11,20,26,0.08),0_16px_36px_-24px_rgba(11,20,26,0.25)]">
                <span className="icon-tile mx-auto">
                  <Bot className="h-5 w-5" />
                </span>
                <p className="mt-3 text-[15px] leading-7 text-muted-foreground">{t("sim.empty_line")}</p>
                <div className="mt-4 flex flex-wrap justify-center gap-2">
                  {[1, 2, 3, 4].map((n) => (
                    <button
                      key={n}
                      type="button"
                      onClick={() => send(t(`sim.example_${n}`))}
                      disabled={offlineBlocked || mutation.isPending}
                      className="btn-secondary h-9 rounded-full px-3.5 text-[13.5px]"
                    >
                      {t(`sim.example_${n}`)}
                    </button>
                  ))}
                </div>
              </div>
            )}
            {messages.map((m) => {
              if (m.role === "notice") {
                return (
                  <div
                    key={m.id}
                    className="flex items-start gap-2 rounded-2xl border border-gold/30 bg-gold-soft px-3 py-3 text-[15px] leading-7 text-gold-ink"
                  >
                    <AlertTriangle className="mt-1 h-4 w-4 shrink-0" />
                    <p dir="auto">{m.text}</p>
                  </div>
                );
              }
              const own = m.role === "patient";
              return (
                <div key={m.id} className={`flex ${own ? "justify-end" : "justify-start"}`}>
                  <div
                    className="relative max-w-[80%] rounded-xl px-3 py-2 text-[14.2px] leading-[20px] shadow-[0_1px_1px_rgba(11,20,26,0.13)] sm:max-w-[72%] lg:max-w-[62%]"
                    style={{
                      background: own ? "var(--wa-bubble-out)" : "var(--wa-bubble-in)",
                      color: "var(--wa-text)",
                    }}
                  >
                    <span
                      aria-hidden="true"
                      className={`absolute top-0 h-[13px] w-2 ${own ? "-end-2" : "-start-2"}`}
                      style={{
                        background: own ? "var(--wa-bubble-out)" : "var(--wa-bubble-in)",
                        clipPath: own
                          ? "polygon(0 0, 100% 0, 0 100%)"
                          : "polygon(0 0, 100% 0, 100% 100%)",
                      }}
                    />
                    <div className="flex items-center gap-1 text-[12px] text-[var(--wa-text-secondary)]">
                      {own ? <UserRound className="h-2.5 w-2.5" /> : <Bot className="h-2.5 w-2.5" />}
                      {own ? patientName.trim() || t("inbox.sender_patient") : t("inbox.sender_bot")}
                    </div>
                    <div dir="auto" className="whitespace-pre-wrap break-words">
                      {m.text}
                    </div>
                  </div>
                </div>
              );
            })}
            {mutation.isPending && (
              <div className="flex justify-start">
                <div className="flex items-center gap-2 rounded-xl bg-[var(--wa-bubble-in)] px-3 py-2 text-[14px] text-[var(--wa-text-secondary)] shadow-[0_1px_1px_rgba(11,20,26,0.13)]">
                  <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--wa-green)]" />
                  {t("sim.thinking")}
                </div>
              </div>
            )}
            <div ref={endRef} />
          </div>

          <div className="flex items-end gap-2.5 border-t border-[var(--wa-header-rule)] bg-[var(--wa-bg-header)] px-3 py-2.5">
            <textarea
              value={text}
              onChange={(e) => setText(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  submit();
                }
              }}
              rows={1}
              dir="auto"
              disabled={offlineBlocked}
              placeholder={t("sim.input_placeholder")}
              className="max-h-28 min-h-[44px] flex-1 resize-none rounded-[22px] border border-transparent bg-[var(--wa-bg-capsule)] px-4 py-2.5 text-[14.5px] text-[var(--wa-text)] outline-none transition-all placeholder:text-[var(--wa-text-faint)] focus:border-[var(--wa-green)]/50 disabled:opacity-40"
            />
            <button
              onClick={submit}
              disabled={offlineBlocked || mutation.isPending || !text.trim()}
              className="grid h-11 w-11 shrink-0 place-items-center rounded-full bg-[var(--wa-green)] text-white shadow-[0_8px_18px_-8px_var(--wa-green)] transition-all hover:brightness-110 active:scale-95 disabled:opacity-40 disabled:shadow-none"
            >
              <Send className="h-4 w-4" />
            </button>
          </div>
        </div>

        <div className="space-y-4 lg:min-h-0 lg:overflow-y-auto lg:pb-1">
          <section className="surface p-5">
            <div className="flex items-center gap-2.5">
              <span className="icon-tile h-9 w-9">
                <ListChecks className="h-[18px] w-[18px]" />
              </span>
              <h2 className="font-heading text-[16px] font-semibold">{t("sim.checklist_title")}</h2>
            </div>
            <ol className="mt-4 space-y-3.5">
              {[t("sim.step_1"), t("sim.step_2"), t("sim.step_3")].map((step, i) => (
                <li key={i} className="flex items-start gap-2.5 text-[14.5px] leading-6 text-muted-foreground">
                  <span className="mt-0.5 grid h-6 w-6 shrink-0 place-items-center rounded-full bg-brand-soft text-[12.5px] font-semibold text-brand">
                    {i + 1}
                  </span>
                  <span>{step}</span>
                </li>
              ))}
            </ol>
            <div className="mt-5 flex flex-wrap gap-2">
              <Link to="/appointments" className="btn-primary h-9 px-3.5 text-[13px]">
                <CalendarDays className="h-3.5 w-3.5" />
                {t("sim.open_appointments")}
              </Link>
              <Link to="/inbox" className="btn-secondary h-9 px-3.5 text-[13px]">
                <Inbox className="h-3.5 w-3.5" />
                {t("sim.open_inbox")}
              </Link>
            </div>
          </section>

          {meta?.toolCalls?.length > 0 && (
            <section className="surface p-5">
              <h2 className="font-heading text-[16px] font-semibold">{t("assistant.tools_run")}</h2>
              <ul className="mt-3 space-y-1.5">
                {meta.toolCalls.map((tc, i) => (
                  <li key={i} className="rounded-lg bg-muted/70 px-2 py-1.5 font-mono text-[13px]" dir="ltr">
                    <bdi>{tc.name}</bdi> → {tc.status || "ok"}
                  </li>
                ))}
              </ul>
            </section>
          )}
        </div>
      </div>
    </div>
  );
}
