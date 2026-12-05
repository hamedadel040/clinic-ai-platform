import { Search, PanelLeftClose } from "lucide-react";

const FILTERS = [
  { id: "all", label: "الكل" },
  { id: "active", label: "نشطة" },
  { id: "paused", label: "موقوفة" },
  { id: "closed", label: "مغلقة" },
];

export default function ConversationList({ conversations, activeId, onSelect, query, onQuery, filter, onFilter, onCollapse }) {
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex items-center gap-1.5 border-b border-black/5 px-2 py-1.5">
        <div className="relative flex-1">
          <Search className="absolute start-2 top-[7px] h-3.5 w-3.5 text-muted-foreground" />
          <input
            value={query}
            onChange={(e) => onQuery(e.target.value)}
            placeholder="ابحث بالاسم أو الرقم…"
            className="w-full rounded-lg border border-black/10 bg-white py-1 pe-2 ps-7 text-[12px] outline-none focus:border-brand/40"
          />
        </div>
        <button
          onClick={onCollapse}
          title="طي القايمة"
          className="hidden h-7 w-7 shrink-0 place-items-center rounded-lg text-muted-foreground hover:bg-black/[0.05] lg:grid"
        >
          <PanelLeftClose className="h-4 w-4" />
        </button>
      </div>

      <div className="flex flex-wrap gap-1 border-b border-black/5 px-2 py-1.5">
        {FILTERS.map((f) => (
          <button
            key={f.id}
            onClick={() => onFilter(f.id)}
            className={`rounded-full px-2 py-0.5 text-[11px] transition-colors ${
              filter === f.id ? "bg-brand text-primary-foreground" : "bg-black/[0.04] text-muted-foreground hover:bg-black/[0.07]"
            }`}
          >
            {f.label}
          </button>
        ))}
      </div>

      <div className="min-h-0 flex-1 space-y-0.5 overflow-y-auto p-1.5">
        {conversations.length === 0 && (
          <div className="px-3 py-8 text-center text-[12px] text-muted-foreground">مفيش محادثات مطابقة.</div>
        )}
        {conversations.map((c) => (
          <button
            key={c.id}
            onClick={() => onSelect(c.id)}
            className={`w-full rounded-lg px-2.5 py-1.5 text-right transition-colors ${
              activeId === c.id ? "bg-brand-soft" : "hover:bg-black/[0.03]"
            }`}
          >
            <div className="flex items-center justify-between gap-2">
              <span className="truncate text-[12.5px] font-medium">{c.patient_name || c.patient_phone}</span>
              {c.bot_paused && (
                <span className="shrink-0 rounded-full bg-gold-soft px-1.5 py-0.5 text-[9.5px] text-[hsl(30_60%_34%)]">
                  موقوف
                </span>
              )}
            </div>
            <div className="truncate text-[11px] text-muted-foreground">{c.last_preview || "—"}</div>
            <div className="font-mono text-[9.5px] text-muted-foreground/70">{c.channel}</div>
          </button>
        ))}
      </div>
    </div>
  );
}