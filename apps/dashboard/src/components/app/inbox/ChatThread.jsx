import { Send, Pause, Play, Loader2, UserRound, Bot, PanelLeftOpen } from "lucide-react";
import { useLang } from "@/lib/i18n";

export default function ChatThread({ active, messages, loading, text, onText, onSend, sending, onToggleBot, onExpand }) {
  const { t } = useLang();
  return (
    <div className="flex min-h-[55vh] min-w-0 flex-1 flex-col lg:min-h-0">
      {!active ? (
        <div className="grid flex-1 place-items-center px-4 text-[15px] text-muted-foreground">{t("inbox.pick_conversation")}</div>
      ) : (
        <>
          <div className="flex items-center justify-between gap-2 border-b border-border px-3 py-1.5">
            <div className="flex min-w-0 items-center gap-2">
              {onExpand && (
                <button
                  onClick={onExpand}
                  title={t("inbox.show_list")}
                  className="grid h-7 w-7 shrink-0 place-items-center rounded-lg text-muted-foreground hover:bg-accent"
                >
                  <PanelLeftOpen className="h-4 w-4" />
                </button>
              )}
              <div className="min-w-0">
                <div className="truncate text-base font-medium">{active.patient_name || active.patient_phone}</div>
                <div className="font-mono text-[13px] text-muted-foreground">{active.patient_phone}</div>
              </div>
            </div>
            <button
              onClick={onToggleBot}
              className={`inline-flex shrink-0 items-center gap-1.5 rounded-full px-2 py-1 text-[15px] ${
                active.bot_paused ? "bg-brand text-primary-foreground" : "border border-border text-foreground/70"
              }`}
            >
              {active.bot_paused ? <Play className="h-3 w-3" /> : <Pause className="h-3 w-3" />}
              {active.bot_paused ? t("inbox.resume_bot") : t("inbox.pause_bot")}
            </button>
          </div>

          <div className="min-h-0 flex-1 space-y-1.5 overflow-y-auto bg-[#F7F5F1] p-3">
            {loading && <div className="text-center text-[13px] text-muted-foreground">{t("dash.loading")}</div>}
            {messages.map((m) => (
              <div key={m.id} className={`flex ${m.direction === "in" ? "justify-start" : "justify-end"}`}>
                <div
                  className={`max-w-[80%] rounded-2xl px-3 py-1.5 text-[15px] leading-6 shadow-sm ${
                    m.direction === "in" ? "bg-card" : m.sender === "staff" ? "bg-brand text-primary-foreground" : "bg-[#DCF3EC] text-[#0d2b25] dark:bg-[hsl(168_40%_20%)] dark:text-[hsl(168_40%_92%)]"
                  }`}
                >
                  <div className="flex items-center gap-1 text-[12px] opacity-60">
                    {m.sender === "staff" ? <UserRound className="h-2.5 w-2.5" /> : <Bot className="h-2.5 w-2.5" />}
                    {m.sender === "patient" ? t("inbox.sender_patient") : m.sender === "staff" ? t("inbox.sender_staff") : t("inbox.sender_bot")}
                    {m.status && m.status !== "received" && ` · ${m.status}`}
                  </div>
                  {m.body}
                </div>
              </div>
            ))}
          </div>

          <div className="flex items-end gap-2 border-t border-border p-2">
            <textarea
              value={text}
              onChange={(e) => onText(e.target.value)}
              rows={1}
              placeholder={t("inbox.reply_placeholder")}
              className="max-h-28 min-h-[38px] flex-1 resize-none rounded-xl border border-border px-2 py-1.5 text-[15px] outline-none focus:border-brand/40"
            />
            <button
              onClick={onSend}
              disabled={sending || !text.trim()}
              className="grid h-9 w-9 shrink-0 place-items-center rounded-xl bg-brand text-primary-foreground disabled:opacity-40"
            >
              {sending ? <Loader2 className="h-4 w-4 animate-spin" /> : <Send className="h-4 w-4" />}
            </button>
          </div>
        </>
      )}
    </div>
  );
}