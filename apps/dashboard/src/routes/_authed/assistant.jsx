import { createFileRoute, Link } from "@tanstack/react-router";
import { useEffect, useRef, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { Send, Loader2, RefreshCw, AlertTriangle } from "lucide-react";
import PageHeader from "@/components/app/PageHeader";
import { useClinic } from "@/components/app/ClinicContext";
import { assistantChat } from "@/lib/api";
// Desktop shell only: the assistant needs the internet (LLM) — offline
// it is disabled with a clear notice, never a fake reply.
import { DesktopOfflineNotice, useDesktopOnline } from "@/lib/desktop";
import { useLang } from "@/lib/i18n";

export const Route = createFileRoute("/_authed/assistant")({
  component: AssistantPage,
});

// The Clinic Assistant (مساعد العيادة): the staff member asks in plain
// words, the assistant answers from the clinic's own records — read-only
// in v1 (no booking, cancelling, sending or changing settings). History
// is client-held: the page sends the last ≤8 turns with each question.
// A failed turn never shows a stack trace or an invented answer: the
// error is rendered as a notice with a reason, a retry where retrying
// makes sense, and a link to the manual page.
function AssistantPage() {
  const { clinic } = useClinic();
  const { t } = useLang();
  const { isDesktop, online } = useDesktopOnline();
  // Desktop + offline: the assistant cannot run — it needs the internet.
  // Disabled with a notice; the send path never fires.
  const offlineBlocked = isDesktop && !online;
  const [text, setText] = useState("");
  const [messages, setMessages] = useState([]);
  const [meta, setMeta] = useState(null);
  const idRef = useRef(0);
  const lastQuestionRef = useRef("");
  const endRef = useRef(null);

  const nextId = () => {
    idRef.current += 1;
    return idRef.current;
  };

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages]);

  const mutation = useMutation({
    mutationFn: ({ text: q, history }) => assistantChat({ data: { clinicId: clinic.id, text: q, history } }),
    onSuccess: (res) => {
      if (res?.reply) {
        setMessages((prev) => [...prev, { id: nextId(), role: "assistant", text: res.reply }]);
      } else {
        // reply: null — the turn was blocked (model_error, grounding
        // failure, medical refusal, no LLM). Render the reason, never
        // a canned answer.
        setMessages((prev) => [
          ...prev,
          { id: nextId(), role: "error", blocked: res?.blocked_reason || "model_error", question: lastQuestionRef.current },
        ]);
      }
      setMeta(res);
    },
    onError: (e) => {
      // 503 = no LLM configured on the server; anything else is a
      // transport/server failure. Both render as a notice with Retry.
      const blocked = e?.status === 503 ? "no_llm" : "request_failed";
      setMessages((prev) => [
        ...prev,
        { id: nextId(), role: "error", blocked, question: lastQuestionRef.current },
      ]);
    },
  });

  const sendQuestion = (value) => {
    if (offlineBlocked || mutation.isPending || !clinic?.id) return;
    const question = value.trim();
    if (!question) return;
    lastQuestionRef.current = question;
    // History is the conversation so far (user + assistant turns only),
    // last 8 turns — the backend is stateless per turn.
    const history = messages
      .filter((m) => m.role === "user" || m.role === "assistant")
      .map((m) => ({ role: m.role, content: m.text }))
      .slice(-8);
    setMessages((prev) => [...prev, { id: nextId(), role: "user", text: question }]);
    mutation.mutate({ text: question, history });
  };

  const submit = () => {
    const value = text;
    setText("");
    sendQuestion(value);
  };

  const reset = () => {
    setMessages([]);
    setMeta(null);
  };

  const errorText = (blocked) => {
    switch (blocked) {
      case "no_llm":
        return t("assistant.err_no_llm");
      case "grounding_failed":
        return t("assistant.err_grounding");
      case "medical_refusal":
        return t("assistant.err_medical");
      case "request_failed":
        return t("assistant.err_failed");
      default:
        return t("assistant.err_unavailable");
    }
  };

  return (
    // Full-height page (like the inbox): the chat panel stretches to fill
    // the viewport between the header and the bottom edge instead of
    // sitting in a 62vh box with dead space below it. 100vh - 2rem is
    // AppShell's main padding (py-4 top + bottom).
    <div className="flex flex-col lg:h-[calc(100vh-2rem)]">
      <PageHeader
        title={t("assistant.title")}
        subtitle={t("assistant.subtitle")}
        actions={
          <button
            onClick={reset}
            className="inline-flex items-center gap-2 rounded-full border border-border bg-card px-4 py-2 text-[15px] text-foreground/70"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            {t("assistant.new_chat")}
          </button>
        }
      />

      <DesktopOfflineNotice kind="assistant" />

      <div className="grid min-h-0 flex-1 gap-3 lg:grid-cols-[1fr_280px]">
        <div className="flex min-h-[68vh] flex-col rounded-2xl border border-border bg-card lg:min-h-0">
          <div className="flex items-center justify-between gap-3 border-b border-border px-4 py-3">
            <div>
              <div className="text-[15px] font-medium">{clinic?.name}</div>
              <div className="text-[13px] text-muted-foreground" dir="ltr">
                {clinic?.timezone || ""}
              </div>
            </div>
          </div>

          <div className="flex-1 space-y-2 overflow-y-auto bg-[#F7F5F1] p-4 dark:bg-muted/40">
            {messages.length === 0 && (
              <div className="rounded-xl bg-card/70 px-4 py-6 text-center">
                <p className="text-[15px] leading-7 text-muted-foreground">{t("assistant.empty_line")}</p>
                <div className="mt-4 flex flex-wrap justify-center gap-2">
                  {[1, 2, 3, 4].map((n) => (
                    <button
                      key={n}
                      type="button"
                      onClick={() => sendQuestion(t(`assistant.example_${n}`))}
                      disabled={offlineBlocked || mutation.isPending}
                      className="rounded-full border border-border bg-card px-4 py-2 text-[15px] text-foreground/80 hover:border-brand/40 disabled:opacity-40"
                    >
                      {t(`assistant.example_${n}`)}
                    </button>
                  ))}
                </div>
              </div>
            )}
            {messages.map((m) => {
              if (m.role === "error") {
                return (
                  <div
                    key={m.id}
                    className="rounded-2xl border border-gold/30 bg-gold-soft px-3 py-3 text-[15px] leading-7 text-gold-ink"
                  >
                    <div className="flex items-start gap-2">
                      <AlertTriangle className="mt-1 h-4 w-4 shrink-0" />
                      <div className="min-w-0 flex-1">
                        <p dir="auto">{errorText(m.blocked)}</p>
                        <div className="mt-2 flex flex-wrap gap-2">
                          {m.blocked !== "medical_refusal" && (
                            <button
                              type="button"
                              onClick={() => sendQuestion(m.question)}
                              disabled={offlineBlocked || mutation.isPending}
                              className="inline-flex items-center gap-1.5 rounded-full bg-brand px-3 py-1.5 text-[13px] font-medium text-primary-foreground disabled:opacity-40"
                            >
                              <RefreshCw className="h-3 w-3" />
                              {t("assistant.retry")}
                            </button>
                          )}
                          <Link
                            to="/appointments"
                            className="inline-flex items-center rounded-full border border-border bg-card px-3 py-1.5 text-[13px] font-medium text-foreground/80"
                          >
                            {t("assistant.open_bookings")}
                          </Link>
                          {m.blocked !== "medical_refusal" && (
                            <Link
                              to="/reports"
                              className="inline-flex items-center rounded-full border border-border bg-card px-3 py-1.5 text-[13px] font-medium text-foreground/80"
                            >
                              {t("assistant.open_reports")}
                            </Link>
                          )}
                        </div>
                      </div>
                    </div>
                  </div>
                );
              }
              return (
                <div key={m.id} className={`flex ${m.role === "assistant" ? "justify-start" : "justify-end"}`}>
                  <div
                    dir="auto"
                    className={`max-w-[80%] whitespace-pre-line rounded-2xl px-3 py-2 text-[15px] leading-6 shadow-sm ${
                      m.role === "assistant"
                        ? "bg-card"
                        : "bg-[#DCF3EC] text-[#0d2b25] dark:bg-[hsl(168_40%_20%)] dark:text-[hsl(168_40%_92%)]"
                    }`}
                  >
                    {m.text}
                  </div>
                </div>
              );
            })}
            {mutation.isPending && (
              <div className="flex justify-start">
                <div className="flex items-center gap-2 rounded-2xl bg-card px-3 py-2 text-[15px] text-muted-foreground shadow-sm">
                  <Loader2 className="h-3.5 w-3.5 animate-spin text-brand" />
                  {t("assistant.thinking")}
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
              dir="auto"
              disabled={offlineBlocked}
              placeholder={t("assistant.input_placeholder")}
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
            <div className="text-[15px] font-medium text-muted-foreground">{t("assistant.see_title")}</div>
            <div className="mt-2 space-y-2 text-[15px] leading-7 text-muted-foreground">
              <p>{t("assistant.see_can")}</p>
              <p>{t("assistant.see_limits")}</p>
              <p>{t("assistant.see_privacy")}</p>
            </div>
          </div>

          {meta?.toolCalls?.length > 0 && (
            <div className="rounded-2xl border border-border bg-card p-4">
              <div className="text-[15px] font-medium text-muted-foreground">{t("assistant.tools_run")}</div>
              <ul className="mt-2 space-y-1.5">
                {meta.toolCalls.map((tc, i) => (
                  <li key={i} className="rounded-lg bg-muted/70 px-2 py-1.5 font-mono text-[13px]" dir="ltr">
                    <bdi>{tc.name}</bdi> → {tc.status || "ok"}
                  </li>
                ))}
              </ul>
            </div>
          )}

          <div className="rounded-2xl border border-border bg-card p-4">
            <div className="text-[15px] font-medium text-muted-foreground">{t("assistant.clinic")}</div>
            <div className="mt-1 text-[15px] font-medium">{clinic?.name || "—"}</div>
            {clinic?.timezone && (
              <div className="mt-0.5 text-[15px] text-muted-foreground" dir="ltr">
                {clinic.timezone}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
