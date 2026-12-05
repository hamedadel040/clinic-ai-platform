import { Send, Pause, Play, Loader2, UserRound, Bot, PanelLeftOpen } from "lucide-react";
import { useLang } from "@/lib/i18n";

// WhatsApp Web thread: panel header with avatar, chat wallpaper
// background, incoming/outgoing bubbles with tails in WhatsApp's own
// colours (--wa-* tokens, so dark mode follows WhatsApp's dark palette).
// Outgoing = staff + bot (same green as the real app — the sender label
// above the text still says who wrote it). Only the WhatsApp channel is
// styled here — no other channel is wired into this inbox.
export default function ChatThread({ active, messages, loading, text, onText, onSend, sending, onToggleBot, onExpand }) {
  const { t } = useLang();
  return (
    <div className="flex min-h-[55vh] min-w-0 flex-1 flex-col bg-[var(--wa-bg-panel)] lg:min-h-0">
      {!active ? (
        <div className="grid flex-1 place-items-center bg-[var(--wa-bg-chat)] px-4 text-[15px] text-[var(--wa-text-secondary)]">
          {t("inbox.pick_conversation")}
        </div>
      ) : (
        <>
          <div className="flex items-center justify-between gap-2 border-b border-[var(--wa-header-rule)] bg-[var(--wa-bg-header)] px-3 py-1.5">
            <div className="flex min-w-0 items-center gap-2">
              {onExpand && (
                <button
                  onClick={onExpand}
                  title={t("inbox.show_list")}
                  className="grid h-7 w-7 shrink-0 place-items-center rounded-lg text-[var(--wa-text-icon)] hover:bg-[var(--wa-bg-hover)]"
                >
                  <PanelLeftOpen className="h-4 w-4" />
                </button>
              )}
              <span className="grid h-9 w-9 shrink-0 place-items-center rounded-full bg-[var(--wa-avatar-bg)] text-[14px] font-medium text-[var(--wa-avatar-fg)]">
                {(active.patient_name || active.patient_phone || "—").trim().slice(0, 1)}
              </span>
              <div className="min-w-0">
                <div className="truncate text-[15px] font-medium text-[var(--wa-text)]">
                  {active.patient_name || active.patient_phone}
                </div>
                <div className="font-mono text-[13px] text-[var(--wa-text-secondary)]">{active.patient_phone}</div>
              </div>
            </div>
            <button
              onClick={onToggleBot}
              className={`inline-flex shrink-0 items-center gap-1.5 rounded-full px-2 py-1 text-[15px] ${
                active.bot_paused
                  ? "bg-[var(--wa-green)] text-white"
                  : "border border-[var(--wa-divider)] text-[var(--wa-text-secondary)]"
              }`}
            >
              {active.bot_paused ? <Play className="h-3 w-3" /> : <Pause className="h-3 w-3" />}
              {active.bot_paused ? t("inbox.resume_bot") : t("inbox.pause_bot")}
            </button>
          </div>

          <div className="min-h-0 flex-1 space-y-1.5 overflow-y-auto bg-[var(--wa-bg-chat)] p-3">
            {loading && (
              <div className="text-center text-[13px] text-[var(--wa-text-secondary)]">{t("dash.loading")}</div>
            )}
            {messages.map((m) => {
              const out = m.direction !== "in";
              return (
                <div key={m.id} className={`flex ${out ? "justify-end" : "justify-start"}`}>
                  <div
                    className="relative max-w-[80%] rounded-lg px-[9px] py-[6px] text-[14.2px] leading-[19px] shadow-[0_1px_0.5px_rgba(11,20,26,0.13)] sm:max-w-[72%] lg:max-w-[65%]"
                    style={{ background: out ? "var(--wa-bubble-out)" : "var(--wa-bubble-in)", color: "var(--wa-text)" }}
                  >
                    <span
                      aria-hidden="true"
                      className={`absolute top-0 h-[13px] w-2 ${out ? "-end-2" : "-start-2"}`}
                      style={{
                        background: out ? "var(--wa-bubble-out)" : "var(--wa-bubble-in)",
                        clipPath: out ? "polygon(0 0, 100% 0, 0 100%)" : "polygon(0 0, 100% 0, 100% 100%)",
                      }}
                    />
                    <div className="flex items-center gap-1 text-[12px] text-[var(--wa-text-secondary)]">
                      {m.sender === "staff" ? <UserRound className="h-2.5 w-2.5" /> : <Bot className="h-2.5 w-2.5" />}
                      {m.sender === "patient"
                        ? t("inbox.sender_patient")
                        : m.sender === "staff"
                          ? t("inbox.sender_staff")
                          : t("inbox.sender_bot")}
                      {m.status && m.status !== "received" && ` · ${m.status}`}
                    </div>
                    <div dir="auto" className="whitespace-pre-wrap break-words">
                      {m.body}
                    </div>
                  </div>
                </div>
              );
            })}
          </div>

          <div className="flex items-end gap-2 border-t border-[var(--wa-header-rule)] bg-[var(--wa-bg-header)] p-2">
            <textarea
              value={text}
              onChange={(e) => onText(e.target.value)}
              rows={1}
              placeholder={t("inbox.reply_placeholder")}
              className="max-h-28 min-h-[38px] flex-1 resize-none rounded-2xl border border-transparent bg-[var(--wa-bg-capsule)] px-3 py-1.5 text-[15px] text-[var(--wa-text)] outline-none placeholder:text-[var(--wa-text-faint)] focus:border-[var(--wa-green)]/40"
            />
            <button
              onClick={onSend}
              disabled={sending || !text.trim()}
              className="grid h-9 w-9 shrink-0 place-items-center rounded-full bg-[var(--wa-green)] text-white disabled:opacity-40"
            >
              {sending ? <Loader2 className="h-4 w-4 animate-spin" /> : <Send className="h-4 w-4" />}
            </button>
          </div>
        </>
      )}
    </div>
  );
}
