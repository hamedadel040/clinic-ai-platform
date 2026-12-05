import { Link } from "@tanstack/react-router";
import { ArrowRight, Building2, CalendarDays, Bot, MessageSquare, Users } from "lucide-react";
import { useLang } from "@/lib/i18n";

// Settings sections for a single clinic. No "data source" section — the
// embedded database is the only source now; no adapter choice exists.
const SECTIONS = [
  { to: "/settings", label: "عام", labelEn: "General", icon: Building2, exact: true },
  { to: "/settings/booking", label: "الخدمات والمواعيد", labelEn: "Services & booking", icon: CalendarDays },
  { to: "/settings/agent", label: "البوت والأسئلة", labelEn: "Bot & FAQ", icon: Bot },
  { to: "/settings/whatsapp", label: "واتساب", labelEn: "WhatsApp", icon: MessageSquare },
  { to: "/settings/team", label: "الفريق", labelEn: "Team", icon: Users },
];

export default function SettingsNav({ clinicName }) {
  const { lang, t } = useLang();

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="px-4 pb-3 pt-4">
        <Link
          to="/dashboard"
          className="inline-flex items-center gap-1.5 rounded-full border border-black/10 bg-white px-3 py-1.5 text-[12.5px] font-medium text-foreground/80 transition-colors hover:bg-black/[0.03]"
        >
          <ArrowRight className="h-4 w-4" />
          {t("settings.back")}
        </Link>
        <div className="mt-4 text-[11px] font-medium tracking-wide text-muted-foreground">الإعدادات</div>
        <div className="mt-0.5 truncate font-heading text-[15px] font-semibold">{clinicName || "—"}</div>
      </div>

      <nav className="flex gap-1 overflow-x-auto px-3 pb-3 lg:mt-1 lg:flex-col lg:gap-1 lg:overflow-visible">
        {SECTIONS.map((s) => {
          const Icon = s.icon;
          const label = lang === "en" ? s.labelEn : s.label;
          return (
            <Link
              key={s.to}
              to={s.to}
              activeOptions={{ exact: !!s.exact }}
              className="flex shrink-0 items-center gap-2.5 whitespace-nowrap rounded-xl px-3 py-2.5 text-[13.5px] text-muted-foreground transition-colors hover:bg-black/[0.04] hover:text-foreground"
              activeProps={{
                className: "bg-brand-soft text-brand font-medium hover:bg-brand-soft hover:text-brand",
              }}
            >
              <Icon className="h-[18px] w-[18px] shrink-0" />
              {label}
            </Link>
          );
        })}
      </nav>
    </div>
  );
}
