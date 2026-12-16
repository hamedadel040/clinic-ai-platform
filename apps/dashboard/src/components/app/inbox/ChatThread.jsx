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
        <div className="grid flex-1 place-items-center bg-[var(--wa-bg-chat)] px-4 text-center text-[14px] text-[var(--wa-text-secondary)]">
          {t("inbox.pick_conversation")}
        </div>
      ) : (
        <>
          <div className="flex items-center justify-between gap-2 border-b border-[var(--wa-header-rule)] bg-[var(--wa-bg-header)] px-4 py-2.5">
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
              <span className="grid h-10 w-10 shrink-0 place-items-center rounded-full bg-[var(--wa-avatar-bg)] text-[14px] font-semibold text-[var(--wa-avatar-fg)]">
                {(active.patient_name || active.patient_phone || "—").trim().slice(0, 1)}
              </span>
              <div className="min-w-0">
                <div className="truncate text-[15px] font-semibold text-[var(--wa-text)]">
                  {active.patient_name || active.patient_phone}
                </div>
                <div className="font-mono text-[13px] text-[var(--wa-text-secondary)]">{active.patient_phone}</div>
              </div>
            </div>
            <button
              onClick={onToggleBot}
              className={`inline-flex h-9 shrink-0 items-center gap-1.5 rounded-full px-3.5 text-[13px] font-medium transition-all hover:brightness-105 ${
                active.bot_paused
                  ? "bg-[var(--wa-green)] text-white"
                  : "border border-[var(--wa-divider)] text-[var(--wa-text-secondary)]"
              }`}
            >
              {active.bot_paused ? <Play className="h-3 w-3" /> : <Pause className="h-3 w-3" />}
              {active.bot_paused ? t("inbox.resume_bot") : t("inbox.pause_bot")}
            </button>
          </div>

          <div className="min-h-0 flex-1 space-y-2 overflow-y-auto bg-[var(--wa-bg-chat)] px-4 py-4 sm:px-6">
            {loading && (
              <div className="mx-auto flex w-fit items-center gap-2 rounded-full bg-[var(--wa-bg-panel)] px-3.5 py-1.5 text-[12.5px] text-[var(--wa-text-secondary)] shadow-sm">
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
                {t("dash.loading")}
              </div>
            )}
            {messages.map((m) => {
              const out = m.direction !== "in" && m.direction !== "inbound";
              // Sender label: trust the API's `sender` (patient|staff|bot|
              // system); when it is absent, derive from direction so a
              // patient's own message is never labeled as the AI agent.
              const sender = m.sender || (out ? "bot" : "patient");
              const senderLabel =
                sender === "patient"
                  ? active.patient_name || t("inbox.sender_patient")
                  : sender === "staff"
                    ? t("inbox.sender_staff")
                    : sender === "system"
                      ? t("inbox.sender_system")
                      : t("inbox.sender_bot");
              return (
                <div key={m.id} className={`flex ${out ? "justify-end" : "justify-start"}`}>
                  <div
                    className="relative max-w-[80%] rounded-xl px-3 py-2 text-[14.2px] leading-[20px] shadow-[0_1px_1px_rgba(11,20,26,0.13)] sm:max-w-[72%] lg:max-w-[62%]"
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
                      {sender === "bot" ? <Bot className="h-2.5 w-2.5" /> : <UserRound className="h-2.5 w-2.5" />}
                      {senderLabel}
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

          <div className="flex items-end gap-2.5 border-t border-[var(--wa-header-rule)] bg-[var(--wa-bg-header)] px-3 py-2.5">
            <textarea
              value={text}
              onChange={(e) => onText(e.target.value)}
              rows={1}
              placeholder={t("inbox.reply_placeholder")}
              className="max-h-28 min-h-[44px] flex-1 resize-none rounded-[22px] border border-transparent bg-[var(--wa-bg-capsule)] px-4 py-2.5 text-[14.5px] text-[var(--wa-text)] outline-none transition-all placeholder:text-[var(--wa-text-faint)] focus:border-[var(--wa-green)]/50"
            />
            <button
              onClick={onSend}
              disabled={sending || !text.trim()}
              className="grid h-11 w-11 shrink-0 place-items-center rounded-full bg-[var(--wa-green)] text-white shadow-[0_8px_18px_-8px_var(--wa-green)] transition-all hover:brightness-110 active:scale-95 disabled:opacity-40 disabled:shadow-none"
            >
              {sending ? <Loader2 className="h-4 w-4 animate-spin" /> : <Send className="h-4 w-4" />}
            </button>
          </div>
        </>
      )}
    </div>
  );
}
