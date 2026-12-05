import { Search, PanelLeftClose } from "lucide-react";
import { useLang } from "@/lib/i18n";

const FILTERS = [
  { id: "all", key: "inbox.filter_all" },
  { id: "active", key: "inbox.filter_active" },
  { id: "paused", key: "inbox.filter_paused" },
  { id: "closed", key: "inbox.filter_closed" },
];

export default function ConversationList({ conversations, activeId, onSelect, query, onQuery, filter, onFilter, onCollapse }) {
  const { t } = useLang();
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex items-center gap-1.5 border-b border-border px-2 py-1.5">
        <div className="relative flex-1">
          <Search className="absolute start-2 top-[7px] h-3.5 w-3.5 text-muted-foreground" />
          <input
            value={query}
            onChange={(e) => onQuery(e.target.value)}
            placeholder={t("inbox.search_placeholder")}
            className="w-full rounded-lg border border-border bg-card py-1 pe-2 ps-7 text-[13px] outline-none focus:border-brand/40"
          />
        </div>
        <button
          onClick={onCollapse}
          title={t("inbox.collapse_list")}
          className="hidden h-7 w-7 shrink-0 place-items-center rounded-lg text-muted-foreground hover:bg-accent lg:grid"
        >
          <PanelLeftClose className="h-4 w-4" />
        </button>
      </div>

      <div className="flex flex-wrap gap-1 border-b border-border px-2 py-1.5">
        {FILTERS.map((f) => (
          <button
            key={f.id}
            onClick={() => onFilter(f.id)}
            className={`rounded-full px-2 py-0.5 text-[13px] transition-colors ${
              filter === f.id ? "bg-brand text-primary-foreground" : "bg-muted text-muted-foreground hover:bg-accent"
            }`}
          >
            {f.key ? t(f.key) : f.label}
          </button>
        ))}
      </div>

      <div className="min-h-0 flex-1 space-y-0.5 overflow-y-auto p-1.5">
        {conversations.length === 0 && (
          <div className="px-3 py-6 text-center text-[13px] text-muted-foreground">{t("inbox.no_matches")}</div>
        )}
        {conversations.map((c) => (
          <button
            key={c.id}
            onClick={() => onSelect(c.id)}
            className={`w-full rounded-lg px-2 py-1.5 text-right transition-colors ${
              activeId === c.id ? "bg-brand-soft" : "hover:bg-accent"
            }`}
          >
            <div className="flex items-center justify-between gap-2">
              <span className="truncate text-[15px] font-medium">{c.patient_name || c.patient_phone}</span>
              {c.bot_paused && (
                <span className="shrink-0 rounded-full bg-gold-soft px-1.5 py-0.5 text-[12px] text-gold-ink">
                  {t("inbox.paused_badge")}
                </span>
              )}
            </div>
            <div className="truncate text-[13px] text-muted-foreground">{c.last_preview || "—"}</div>
            <div className="font-mono text-[12px] text-muted-foreground/70">{c.channel}</div>
          </button>
        ))}
      </div>
    </div>
  );
}