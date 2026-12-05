import { createFileRoute } from "@tanstack/react-router";
import { useEffect, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Send, Loader2, RefreshCw, AlertTriangle } from "lucide-react";
import PageHeader from "@/components/app/PageHeader";
import { useClinic } from "@/components/app/ClinicContext";
import { simulateMessage } from "@/lib/api";
// Desktop shell only: the simulator needs the internet (LLM) — offline
// it is disabled with a clear notice, never a fake reply.
import { DesktopOfflineNotice, useDesktopOnline } from "@/lib/desktop";
import { useLang } from "@/lib/i18n";

export const Route = createFileRoute("/_authed/simulator")({
  component: SimulatorPage,
});

function SimulatorPage() {
  const { clinic } = useClinic();
  const { t } = useLang();
  const { isDesktop, online } = useDesktopOnline();
  // Desktop + offline: the simulator cannot run — the agent needs the
  // internet. Disabled with a notice; the send path never fires.
  const offlineBlocked = isDesktop && !online;
  const send = simulateMessage;
  const qc = useQueryClient();
  const [phone, setPhone] = useState("+966555000111");
  const [text, setText] = useState("");
  const [messages, setMessages] = useState([]);
  const [meta, setMeta] = useState(null);
  const endRef = useRef(null);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages]);

  const mutation = useMutation({
    mutationFn: (payload) => send({ data: { clinicId: clinic.id, ...payload } }),
    onSuccess: (res) => {
      setMessages(res.messages || []);
      setMeta(res);
      qc.invalidateQueries({ queryKey: ["conversations", clinic.id] });
      qc.invalidateQueries({ queryKey: ["appointments", clinic.id] });
      qc.invalidateQueries({ queryKey: ["reports", clinic.id] });
    },
    onError: (e) => toast.error(e?.message || t("toast.sim_failed")),
  });

  const submit = () => {
    if (offlineBlocked) return;
    const value = text.trim();
    if (!value) return;
    setText("");
    mutation.mutate({ phone, text: value });
  };

  const reset = () => {
    setMessages([]);
    setMeta(null);
  };

  return (
    // Full-height page (like the inbox): the chat panel stretches to fill
    // the viewport between the header and the bottom edge instead of
    // sitting in a 62vh box with dead space below it. 100vh - 2rem is
    // AppShell's main padding (py-4 top + bottom).
    <div className="flex flex-col lg:h-[calc(100vh-2rem)]">
      <PageHeader
        title={t("sim.title")}
        subtitle={t("sim.subtitle")}
        actions={
          <button
            onClick={reset}
            className="inline-flex items-center gap-2 rounded-full border border-border bg-card px-4 py-2 text-[15px] text-foreground/70"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            {t("sim.new_chat")}
          </button>
        }
      />

      <DesktopOfflineNotice kind="simulator" />

      <div className="grid min-h-0 flex-1 gap-3 lg:grid-cols-[1fr_280px]">
        <div className="flex min-h-[68vh] flex-col rounded-2xl border border-border bg-card lg:min-h-0">
          <div className="flex items-center justify-between gap-3 border-b border-border px-4 py-3">
            <div>
              <div className="text-[15px] font-medium">{clinic?.name}</div>
              <div className="text-[13px] text-muted-foreground">{t("sim.agent_tag")}</div>
            </div>
            <input
              value={phone}
              onChange={(e) => setPhone(e.target.value)}
              className="w-36 rounded-lg border border-border px-2 py-1 font-mono text-[13px] outline-none"
            />
          </div>

          <div className="flex-1 space-y-2 overflow-y-auto bg-[#F7F5F1] p-4">
            {messages.length === 0 && (
              <div className="rounded-xl bg-card/70 px-4 py-6 text-center text-[15px] leading-7 text-muted-foreground">
                {t("sim.empty_hint")}
              </div>
            )}
            {messages.map((m) => (
              <div key={m.id} className={`flex ${m.direction === "in" ? "justify-start" : "justify-end"}`}>
                <div
                  className={`max-w-[80%] rounded-2xl px-3 py-2 text-[15px] leading-6 shadow-sm ${
                    m.direction === "in" ? "bg-card" : "bg-[#DCF3EC] text-[#0d2b25] dark:bg-[hsl(168_40%_20%)] dark:text-[hsl(168_40%_92%)]"
                  }`}
                >
                  {m.body}
                </div>
              </div>
            ))}
            {mutation.isPending && (
              <div className="flex justify-end">
                <div className="rounded-2xl bg-[#DCF3EC] px-3 py-2">
                  <Loader2 className="h-3.5 w-3.5 animate-spin text-brand" />
                </div>
              </div>
            )}
            <div ref={endRef} />
          </div>

          <div className="flex items-end gap-2 border-t border-border p-3">
            <textarea
              value={text}
              onChange={(e) => setText(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  submit();
                }
              }}
              rows={2}
              disabled={offlineBlocked}
              placeholder={t("sim.input_placeholder")}
              className="min-h-[44px] flex-1 resize-none rounded-xl border border-border px-3 py-2 text-[15px] outline-none focus:border-brand/40 disabled:opacity-40"
            />
            <button
              onClick={submit}
              disabled={offlineBlocked || mutation.isPending || !text.trim()}
              className="grid h-10 w-10 place-items-center rounded-xl bg-brand text-primary-foreground disabled:opacity-40"
            >
              <Send className="h-4 w-4" />
            </button>
          </div>
        </div>

        <div className="space-y-3 lg:min-h-0 lg:overflow-y-auto lg:pb-1">
          <div className="rounded-2xl border border-border bg-card p-4">
            <div className="text-[15px] font-medium text-muted-foreground">{t("sim.last_cycle")}</div>
            <div className="mt-2 space-y-1.5 text-[15px]">
              <div className="flex justify-between">
                <span className="text-muted-foreground">{t("sim.intent")}</span>
                <span className="font-mono">{meta?.intent || "—"}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-muted-foreground">{t("sim.handoff")}</span>
                <span className="font-mono">{meta?.handoff ? t("common.yes") : t("common.no")}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-muted-foreground">{t("sim.bot_status")}</span>
                <span className="font-mono">{meta?.paused ? t("sim.bot_paused") : t("sim.bot_running")}</span>
              </div>
            </div>
          </div>

          {meta?.toolCalls?.length > 0 && (
            <div className="rounded-2xl border border-border bg-card p-4">
              <div className="text-[15px] font-medium text-muted-foreground">{t("sim.tools_run")}</div>
              <ul className="mt-2 space-y-1.5">
                {meta.toolCalls.map((t, i) => (
                  <li key={i} className="rounded-lg bg-muted/70 px-2 py-1.5 font-mono text-[13px]">
                    {t.name} → {t.status || "ok"}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {meta?.notes?.length > 0 && (
            <div className="rounded-2xl border border-gold/30 bg-gold-soft p-4">
              <div className="flex items-center gap-1.5 text-[15px] font-medium text-gold-ink">
                <AlertTriangle className="h-3.5 w-3.5" />
                {t("sim.review_notes")}
              </div>
              <ul className="mt-2 space-y-1 text-[13px] text-gold-ink">
                {meta.notes.map((n, i) => (
                  <li key={i}>• {n}</li>
                ))}
              </ul>
            </div>
          )}

          <div className="rounded-2xl border border-border bg-card p-4">
            <div className="text-[15px] font-medium text-muted-foreground">{t("sim.clinic")}</div>
            <div className="mt-1 text-[15px] font-medium">{clinic?.name || "—"}</div>
            <div className="mt-0.5 text-[15px] text-muted-foreground">
              {clinic?.status === "paused" ? t("sim.clinic_bot_paused") : t("sim.clinic_bot_running")}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}