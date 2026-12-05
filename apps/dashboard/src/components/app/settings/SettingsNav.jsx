import { Link } from "@tanstack/react-router";
import { ArrowRight, Building2, CalendarDays, Bot, KeyRound, MessageSquare, Users } from "lucide-react";
import { useLang } from "@/lib/i18n";

// Settings sections for a single clinic. No "data source" section — the
// embedded database is the only source now; no adapter choice exists.
const SECTIONS = [
  { to: "/settings", label: "عام", labelEn: "General", icon: Building2, exact: true },
  { to: "/settings/booking", label: "الخدمات والمواعيد", labelEn: "Services & booking", icon: CalendarDays },
  { to: "/settings/agent", label: "الوكيل الذكي والأسئلة", labelEn: "Bot & FAQ", icon: Bot },
  { to: "/settings/api-key", label: "مفتاح الذكاء", labelEn: "AI key", icon: KeyRound },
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
          className="inline-flex items-center gap-1.5 rounded-full border border-border bg-card px-3 py-1.5 text-[15px] font-medium text-foreground/80 transition-colors hover:bg-accent"
        >
          <ArrowRight className="h-4 w-4 ltr:-scale-x-100" />
          {t("settings.back")}
        </Link>
        <div className="mt-4 text-[13px] font-medium text-muted-foreground">{t("set.nav_heading")}</div>
        <div className="mt-0.5 truncate font-heading text-base font-semibold">{clinicName || "—"}</div>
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
              className="flex shrink-0 items-center gap-2 whitespace-nowrap rounded-xl px-3 py-2 text-base text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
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
