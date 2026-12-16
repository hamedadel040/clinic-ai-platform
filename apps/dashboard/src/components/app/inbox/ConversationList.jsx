import { Search, PanelLeftClose } from "lucide-react";
import { useLang } from "@/lib/i18n";

const FILTERS = [
  { id: "all", key: "inbox.filter_all" },
  { id: "active", key: "inbox.filter_active" },
  { id: "paused", key: "inbox.filter_paused" },
  { id: "closed", key: "inbox.filter_closed" },
];

// WhatsApp Web list: search pill, filter pills, avatar rows with a
// hairline between them. Colours come from the --wa-* tokens (index.css),
// so dark mode follows WhatsApp's own dark palette. Only the WhatsApp
// channel is styled here — no other channel is wired into this inbox.
export default function ConversationList({ conversations, activeId, onSelect, query, onQuery, filter, onFilter, onCollapse }) {
  const { t } = useLang();
  return (
    <div className="flex min-h-0 flex-1 flex-col bg-[var(--wa-bg-panel)]">
      <div className="flex items-center gap-2 px-3 pb-2 pt-3">
        <div className="relative flex-1">
          <Search className="absolute start-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[var(--wa-text-icon)]" />
          <input
            value={query}
            onChange={(e) => onQuery(e.target.value)}
            placeholder={t("inbox.search_placeholder")}
            className="h-10 w-full rounded-full border border-transparent bg-[var(--wa-bg-input)] pe-3 ps-9 text-[13.5px] text-[var(--wa-text)] outline-none transition-all placeholder:text-[var(--wa-text-faint)] focus:border-[var(--wa-green)]/50 focus:bg-[var(--wa-bg-panel)]"
          />
        </div>
        <button
          onClick={onCollapse}
          title={t("inbox.collapse_list")}
          className="hidden h-9 w-9 shrink-0 place-items-center rounded-full text-[var(--wa-text-icon)] transition-colors hover:bg-[var(--wa-bg-hover)] lg:grid"
        >
          <PanelLeftClose className="h-4 w-4" />
        </button>
      </div>

      <div className="flex flex-wrap gap-1.5 border-b border-[var(--wa-divider)] px-3 pb-3">
        {FILTERS.map((f) => (
          <button
            key={f.id}
            onClick={() => onFilter(f.id)}
            data-pill={filter === f.id ? "active" : "idle"}
            className="h-7 rounded-full px-3 text-[12.5px] font-medium transition-colors"
          >
            {f.key ? t(f.key) : f.label}
          </button>
        ))}
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto">
        {conversations.length === 0 && (
          <div className="flex h-full flex-col items-center justify-center gap-2 px-6 py-16 text-center">
            <span className="grid h-12 w-12 place-items-center rounded-full bg-[var(--wa-bg-chip)] text-[var(--wa-text-icon)]">
              <Search className="h-5 w-5" />
            </span>
            <span className="text-[13.5px] text-[var(--wa-text-secondary)]">{t("inbox.no_matches")}</span>
          </div>
        )}
        {conversations.map((c) => {
          const name = c.patient_name || c.patient_phone || "—";
          return (
            <button
              key={c.id}
              onClick={() => onSelect(c.id)}
              className={`relative flex w-full items-center gap-3 px-3.5 py-3 text-start transition-colors ${
                activeId === c.id ? "bg-[var(--wa-bg-active)]" : "hover:bg-[var(--wa-bg-hover)]"
              }`}
            >
              <span className="grid h-11 w-11 shrink-0 place-items-center rounded-full bg-[var(--wa-avatar-bg)] text-[15px] font-semibold text-[var(--wa-avatar-fg)]">
                {name.trim().slice(0, 1)}
              </span>
              <span className="min-w-0 flex-1">
                <span className="flex items-center justify-between gap-2">
                  <span className="truncate text-[14.5px] font-semibold text-[var(--wa-text)]">{name}</span>
                  {c.bot_paused && (
                    <span className="shrink-0 rounded-full bg-gold-soft px-2 py-0.5 text-[11px] font-medium text-gold-ink">
                      {t("inbox.paused_badge")}
                    </span>
                  )}
                </span>
                <span className="mt-0.5 block truncate text-[13px] text-[var(--wa-text-secondary)]">
                  {c.last_preview || "—"}
                </span>
                <span className="block font-mono text-[12px] text-[var(--wa-text-faint)]">{c.channel}</span>
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );
}
