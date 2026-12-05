import { Link } from "@tanstack/react-router";
import { Building2, CalendarDays, Bot, MessageSquare, Database, Users } from "lucide-react";

const SECTIONS = [
  { to: "/settings", label: "عام", icon: Building2, exact: true },
  { to: "/settings/booking", label: "الخدمات والمواعيد", icon: CalendarDays },
  { to: "/settings/agent", label: "البوت والأسئلة", icon: Bot },
  { to: "/settings/whatsapp", label: "واتساب", icon: MessageSquare },
  { to: "/settings/data", label: "مصدر البيانات", icon: Database },
  { to: "/settings/team", label: "الفريق", icon: Users },
];

export default function SettingsNav({ clinicName }) {
  return (
    <aside className="shrink-0 border-b border-black/5 lg:w-56 lg:border-b-0 lg:border-e">
      <div className="hidden px-3 pt-3 lg:block">
        <div className="text-[10.5px] text-muted-foreground">إعدادات</div>
        <div className="truncate font-heading text-[13.5px] font-semibold">{clinicName || "—"}</div>
      </div>
      <nav className="flex gap-1 overflow-x-auto p-2 lg:mt-2 lg:flex-col lg:gap-0.5 lg:overflow-visible">
        {SECTIONS.map((s) => {
          const Icon = s.icon;
          return (
            <Link
              key={s.to}
              to={s.to}
              activeOptions={{ exact: !!s.exact }}
              className="flex shrink-0 items-center gap-2 whitespace-nowrap rounded-lg px-2.5 py-1.5 text-[12.5px] text-muted-foreground transition-colors hover:bg-black/[0.04] hover:text-foreground"
              activeProps={{
                className: "bg-brand-soft text-brand font-medium hover:bg-brand-soft hover:text-brand",
              }}
            >
              <Icon className="h-4 w-4 shrink-0" />
              {s.label}
            </Link>
          );
        })}
      </nav>
    </aside>
  );
}