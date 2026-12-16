import { Inbox } from "lucide-react";

// Shared empty / loading states so every page fails soft the same way.
export function EmptyState({ icon: Icon = Inbox, title, hint, action }) {
  return (
    <div className="empty-state">
      <span className="icon-tile h-11 w-11 rounded-2xl">
        <Icon className="h-5 w-5" />
      </span>
      {title && <div className="text-[15px] font-medium text-foreground">{title}</div>}
      {hint && <p className="max-w-sm text-[13px] leading-6 text-muted-foreground">{hint}</p>}
      {action}
    </div>
  );
}

export function SkeletonRows({ rows = 4 }) {
  return (
    <div className="space-y-2.5" aria-busy="true">
      {Array.from({ length: rows }).map((_, i) => (
        <div key={i} className="skeleton h-14" style={{ opacity: 1 - i * 0.18 }} />
      ))}
    </div>
  );
}

export function SkeletonCards({ cards = 4 }) {
  return (
    <div className="grid grid-cols-2 gap-4 xl:grid-cols-4" aria-busy="true">
      {Array.from({ length: cards }).map((_, i) => (
        <div key={i} className="skeleton h-[118px]" />
      ))}
    </div>
  );
}
