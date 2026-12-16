import { Link } from "@tanstack/react-router";
import { ArrowRight, Building2, CalendarDays, Bot, KeyRound, MessageSquare, Users } from "lucide-react";
import { useLang } from "@/lib/i18n";

// Settings sections for a single clinic. No "data source" section — the
// embedded database is the only source now; no adapter choice exists.
const SECTIONS = [
  { to: "/settings", label: "عام", labelEn: "General", icon: Building2, exact: true },
  { to: "/settings/booking", label: "الخدمات والمواعيد", labelEn: "Services & booking", icon: CalendarDays },
  { to: "/settings/agent", label: "الايجنت الذكي والأسئلة", labelEn: "AI agent & FAQ", icon: Bot },
  { to: "/settings/api-key", label: "مفتاح الذكاء", labelEn: "AI key", icon: KeyRound },
  { to: "/settings/whatsapp", label: "واتساب", labelEn: "WhatsApp", icon: MessageSquare },
  { to: "/settings/team", label: "الفريق", labelEn: "Team", icon: Users },
];

export default function SettingsNav({ clinicName }) {
  const { lang, t } = useLang();

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="px-4 pb-3 pt-5">
        <Link
          to="/dashboard"
          className="inline-flex h-9 items-center gap-1.5 rounded-full border border-white/15 bg-white/[0.06] px-3.5 text-[13.5px] font-medium text-white transition-colors hover:bg-white/[0.12]"
        >
          <ArrowRight className="h-4 w-4 ltr:-scale-x-100" />
          {t("settings.back")}
        </Link>
        <div className="mt-5 text-[12px] font-semibold text-sidebar-foreground/45">{t("set.nav_heading")}</div>
        <div className="mt-1 truncate font-heading text-[16px] font-semibold text-white">{clinicName || "—"}</div>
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
              className="flex h-10 shrink-0 items-center gap-2.5 whitespace-nowrap rounded-xl px-3 text-[14.5px] text-sidebar-foreground/70 transition-all hover:bg-sidebar-accent hover:text-white"
              activeProps={{
                className: "bg-sidebar-active text-white font-semibold shadow-[inset_0_1px_0_hsl(0_0%_100%/0.08)] hover:bg-sidebar-active hover:text-white",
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
