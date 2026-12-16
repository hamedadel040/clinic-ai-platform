import { useEffect, useState } from "react";
import { Link } from "@tanstack/react-router";
import { useQuery } from "@tanstack/react-query";
import {
  LayoutDashboard,
  Inbox,
  Handshake,
  CalendarDays,
  Sparkles,
  MessageCircle,
  BarChart3,
  Brain,
  Building2,
  LogOut,
  Loader2,
  PanelLeftClose,
  PanelLeftOpen,
} from "lucide-react";
import ProfileMenu from "@/components/app/ProfileMenu";
import ThemeToggle from "@/components/app/ThemeToggle";
// Desktop shell only (renders null on the web): offline/online status pill.
import { DesktopStatusPill } from "@/lib/desktop";
import { useAuth } from "@/lib/auth";
import { useClinic } from "@/components/app/ClinicContext";
import { useLang } from "@/lib/i18n";
import { listAppointments, listConversations, listUnacceptedHandovers } from "@/lib/api";
import { TZ, dateStr } from "@/lib/core/time";

// Single-clinic navigation: overview, inbox, appointments, assistant,
// reports, settings. No modules page, no platform console — this
// dashboard serves one clinic only.
//
// Sidebar spec (research: shadcn sidebar + Primer tokens): fixed 256px on
// the PHYSICAL LEFT in both languages (Hamed's instruction — the sidebar
// never follows the reading-start side, so it is left in RTL Arabic and
// left in LTR English alike; page text stays RTL/LTR per locale). 48px
// icon rail when collapsed, clinic card on top, job-named groups in the
// middle, settings + user at the bottom. Active = fill + weight +
// marker together. Badges only for actionable counts.
const NAV_MAIN = [
  { to: "/dashboard", key: "nav.overview", icon: LayoutDashboard },
  { to: "/inbox", key: "nav.inbox", icon: Inbox, badge: "inbox" },
  { to: "/handovers", key: "nav.handovers", icon: Handshake, badge: "handovers" },
  { to: "/appointments", key: "nav.appointments", icon: CalendarDays, badge: "appointments" },
];
const NAV_TOOLS = [
  { to: "/simulator", key: "nav.simulator", icon: MessageCircle },
  { to: "/assistant", key: "nav.assistant", icon: Sparkles },
  { to: "/traces", key: "nav.traces", icon: Brain },
  { to: "/reports", key: "nav.reports", icon: BarChart3 },
];

const SPECIALTY_LABELS = {
  dental: { ar: "أسنان", en: "Dental" },
  derma: { ar: "جلدية وتجميل", en: "Dermatology & aesthetics" },
};

const MIN_W = 240;
const MAX_W = 320;
const COLLAPSED_W = 48;

function NavItem({ to, label, icon: Icon, badge, collapsed }) {
  return (
    <Link
      to={to}
      title={label}
      className={`relative flex h-10 items-center rounded-xl text-[14.5px] text-sidebar-foreground/70 transition-all hover:bg-sidebar-accent sidebar-hover-strong ${
        collapsed ? "justify-center px-0" : "gap-2.5 px-3"
      }`}
      activeProps={{ className: "nav-active bg-sidebar-active font-semibold sidebar-strong hover:bg-sidebar-active" }}
    >
      <span className="absolute inset-y-2 right-0 w-[3px] rounded-full bg-[hsl(var(--sidebar-primary))] opacity-0 transition-opacity [.nav-active_&]:opacity-100" />
      <Icon className="h-[18px] w-[18px] shrink-0 opacity-90" />
      {!collapsed && <span className="flex-1 truncate">{label}</span>}
      {!collapsed && badge > 0 && (
        <span className="grid h-[18px] min-w-[18px] shrink-0 place-items-center rounded-full bg-[hsl(152_55%_72%)] px-1 text-[11px] font-bold leading-none text-[hsl(174_58%_11%)]">
          {badge > 99 ? "99+" : badge}
        </span>
      )}
      {collapsed && badge > 0 && (
        <span className="absolute right-0.5 top-0.5 grid h-4 min-w-4 place-items-center rounded-full bg-[hsl(152_55%_72%)] px-1 text-[10px] font-bold leading-none text-[hsl(174_58%_11%)]">
          {badge > 99 ? "99+" : badge}
        </span>
      )}
    </Link>
  );
}

function NavGroup({ label, items, badges, collapsed }) {
  return (
    <div>
      {!collapsed && label && (
        <div className="mb-1.5 mt-5 px-3 text-[12px] font-semibold text-sidebar-foreground/45 first:mt-1">{label}</div>
      )}
      <div className="flex flex-col gap-1">
        {items.map((item) => (
          <NavItem
            key={item.to}
            to={item.to}
            label={item.label}
            icon={item.icon}
            badge={item.badge ? badges[item.badge] || 0 : 0}
            collapsed={collapsed}
          />
        ))}
      </div>
    </div>
  );
}

export default function AppShell({ children }) {
  const { user, clinic, isLoading } = useClinic();
  const { logout } = useAuth();
  const { lang, setLang, t } = useLang();
  const [collapsed, setCollapsed] = useState(false);
  const [width, setWidth] = useState(256);

  const toggleLang = () => setLang(lang === "ar" ? "en" : "ar");
  const toggleCollapsed = () => setCollapsed((v) => !v);

  // Sidebar badges share the pages' query keys, so TanStack Query serves
  // them from cache — no extra network cost once a page has loaded.
  // "Today" is the clinic-local date, so the badge counts today's
  // appointments in clinic time, not UTC.
  const tz = clinic?.timezone || TZ;
  const today = dateStr(new Date(), tz);
  const convs = useQuery({
    queryKey: ["conversations", clinic?.id],
    queryFn: () => listConversations({ data: { clinicId: clinic.id } }),
    enabled: !!clinic?.id,
    staleTime: 30000,
  });
  const appts = useQuery({
    queryKey: ["appointments", clinic?.id, today],
    queryFn: () => listAppointments({ data: { clinicId: clinic.id, date: today } }),
    enabled: !!clinic?.id,
    staleTime: 30000,
  });
  // Same ["unaccepted-handovers", clinicId] key as the handovers page,
  // so the badge is served from its cache once the page has loaded.
  const handovers = useQuery({
    queryKey: ["unaccepted-handovers", clinic?.id],
    queryFn: () => listUnacceptedHandovers(),
    enabled: !!clinic?.id,
    staleTime: 30000,
  });
  const badges = {
    // Actionable only: unread messages + threads waiting for a human,
    // on real channels. Counting every non-closed thread pinned the
    // badge at the list limit (60) forever, simulator residue included.
    inbox: (convs.data?.conversations || [])
      .filter((c) => c.channel !== "simulator" && c.state !== "closed")
      .reduce((n, c) => n + (c.unread_count || 0) + (c.state === "handoff" ? 1 : 0), 0),
    handovers: (handovers.data?.handovers || []).length,
    appointments: (appts.data?.appointments || []).length,
  };
  const navMain = NAV_MAIN.map((i) => ({ ...i, label: t(i.key) }));
  const navTools = NAV_TOOLS.map((i) => ({ ...i, label: t(i.key) }));
  const groupMain = lang === "en" ? "Clinic" : "العيادة";
  const groupTools = lang === "en" ? "Tools" : "أدوات";
  const specialty = SPECIALTY_LABELS[clinic?.specialty || ""];
  const pausedText = t("common.paused_suffix");

  useEffect(() => {
    const savedWidth = Number(window.localStorage.getItem("sb_width"));
    if (savedWidth >= MIN_W && savedWidth <= MAX_W) setWidth(savedWidth);
    setCollapsed(window.localStorage.getItem("sb_collapsed") === "1");
  }, []);

  useEffect(() => {
    window.localStorage.setItem("sb_width", String(width));
    window.localStorage.setItem("sb_collapsed", collapsed ? "1" : "0");
  }, [width, collapsed]);

  // Cmd/Ctrl+B toggles the sidebar rail (shadcn pattern).
  useEffect(() => {
    const onKey = (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "b") {
        e.preventDefault();
        toggleCollapsed();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // تحجيم السايدبار بالسحب بالماوس — السايدبار على اليسار فيزيائيًا في
  // كل اللغات، فالسحب لليمين يكبّر العرض دائمًا (لا انعكاس في RTL).
  const startResize = (e) => {
    e.preventDefault();
    const startX = e.clientX;
    const startWidth = width;
    const move = (ev) => {
      const delta = ev.clientX - startX;
      setWidth(Math.min(MAX_W, Math.max(MIN_W, startWidth + delta)));
    };
    const stop = () => {
      window.removeEventListener("mousemove", move);
      window.removeEventListener("mouseup", stop);
      document.body.style.cursor = "";
      document.body.style.userSelect = "";
    };
    window.addEventListener("mousemove", move);
    window.addEventListener("mouseup", stop);
    document.body.style.cursor = "col-resize";
    document.body.style.userSelect = "";
  };

  if (isLoading) {
    return (
      <div className="grid min-h-screen place-items-center bg-background">
        <div className="flex flex-col items-center gap-3"><span className="grid h-12 w-12 place-items-center rounded-2xl bg-brand font-heading text-lg font-semibold text-primary-foreground">ا</span><Loader2 className="h-5 w-5 animate-spin text-brand" /></div>
      </div>
    );
  }

  if (!clinic) {
    return (
      <div className="grid min-h-screen place-items-center bg-background px-6">
        <div className="surface max-w-md p-8 text-center">
          <Building2 className="mx-auto h-7 w-7 text-brand" />
          <h1 className="mt-4 font-heading text-lg font-semibold">{t("no_clinic_title")}</h1>
          <p className="mt-2 text-[15px] text-muted-foreground">
            {t("no_clinic_as")} <span className="font-medium text-foreground">{user?.email}</span>
          </p>
          <p className="mt-2 text-base leading-7 text-muted-foreground">{t("no_clinic_help")}</p>
          <div className="mt-6 flex justify-center gap-2">
            <button
              onClick={() => logout()}
              className="btn-secondary px-5"
            >
              {t("logout")}
            </button>
            <button
              onClick={toggleLang}
              className="btn-secondary px-5"
            >
              {t("lang_switch")}
            </button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="min-h-screen bg-background">
      <aside
        style={{ width: collapsed ? COLLAPSED_W : width }}
        className="sidebar-surface fixed inset-y-0 left-0 z-40 hidden flex-col border-r border-sidebar-border px-3 py-4 text-sidebar-foreground lg:flex"
      >
        <div className={`flex items-center ${collapsed ? "justify-center" : "justify-between"} gap-1`}>
          <Link to="/" className="flex items-center gap-2">
            <span className="grid h-10 w-10 shrink-0 place-items-center rounded-xl bg-gradient-to-bl from-[hsl(156_55%_38%)] to-[hsl(168_72%_24%)] text-white shadow-[0_10px_24px_-10px_hsl(156_60%_40%/0.8)]">
              <span className="font-heading text-[15px] font-semibold">ا</span>
            </span>
            {!collapsed && <span className="font-heading text-[18px] font-semibold sidebar-strong">{t("brand")}</span>}
          </Link>
          {!collapsed && (
            <button
              onClick={() => setCollapsed(true)}
              title={t("collapse")}
              className="rounded-lg p-1.5 text-sidebar-foreground/60 transition-colors hover:bg-sidebar-accent sidebar-hover-strong"
            >
              <PanelLeftClose className="h-[18px] w-[18px]" />
            </button>
          )}
        </div>

        {collapsed && (
          <div className="mt-4 flex flex-col items-center gap-1">
            <button
              onClick={() => setCollapsed(false)}
              title={t("expand")}
              className="rounded-lg p-1.5 text-sidebar-foreground/60 transition-colors hover:bg-sidebar-accent sidebar-hover-strong"
            >
              <PanelLeftOpen className="h-[18px] w-[18px]" />
            </button>
          </div>
        )}

        {!collapsed && (
          <div className="mt-5 rounded-2xl sidebar-card p-3.5">
            <div className="flex items-center gap-2">
              <span
                className={`h-2 w-2 shrink-0 rounded-full ${clinic.status === "paused" ? "bg-gold" : "bg-[hsl(152_60%_60%)] shadow-[0_0_0_3px_hsl(152_60%_60%/0.18)]"}`}
              />
              <div className="min-w-0 truncate text-[14.5px] font-semibold sidebar-strong">{clinic.name}</div>
            </div>
            <div className="mt-0.5 ps-4 text-[13px] text-sidebar-foreground/60">
              {specialty ? specialty[lang] || specialty.ar : clinic.specialty || "—"}
              {clinic.status === "paused" ? pausedText : ""}
            </div>
          </div>
        )}

        <nav className="mt-3 flex flex-1 flex-col gap-1 overflow-y-auto">
          <NavGroup label={groupMain} items={navMain} badges={badges} collapsed={collapsed} />
          <NavGroup label={groupTools} items={navTools} badges={badges} collapsed={collapsed} />
        </nav>

        {/* Bottom: desktop sync status (null on the web) + user card.
            Settings lives ONLY inside the profile dropdown (ProfileMenu)
            — no standalone Settings item here. The dark-mode toggle lives
            in that dropdown too, not in the sidebar header. */}
        <div className="border-t border-sidebar-border pt-3">
          <DesktopStatusPill collapsed={collapsed} />
          <ProfileMenu user={user} collapsed={collapsed} onLogout={() => logout()} onToggleLang={toggleLang} />
        </div>

        {!collapsed && (
          <div
            onMouseDown={startResize}
            onDoubleClick={() => setWidth(256)}
            title={t("common.drag_resize")}
            className="absolute inset-y-0 right-0 w-1.5 cursor-col-resize transition-colors hover:bg-sidebar-accent"
          />
        )}
      </aside>

      <div className="lg:pl-[var(--sb-w)]" style={{ "--sb-w": `${collapsed ? COLLAPSED_W : width}px` }}>
        <header className="sticky top-0 z-30 border-b border-border bg-background/85 px-4 py-3 backdrop-blur-xl lg:hidden">
          <div className="flex items-center justify-between gap-3">
            <Link to="/" className="font-heading text-base font-semibold">
              {t("brand")}
            </Link>
            <div className="flex items-center gap-1.5">
              <span className="max-w-[40vw] truncate text-base font-medium text-foreground/80">{clinic.name}</span>
              <ThemeToggle />
              <button
                onClick={toggleLang}
                className="rounded-lg border border-border bg-card px-2 py-1 text-base text-muted-foreground"
              >
                {t("lang_switch")}
              </button>
              <button
                onClick={() => logout()}
                title={t("logout")}
                className="rounded-lg border border-border bg-card p-1.5 text-muted-foreground"
              >
                <LogOut className="h-4 w-4" />
              </button>
            </div>
          </div>
          <nav className="-mx-1 mt-2 flex gap-1 overflow-x-auto pb-1">
            {[...navMain, ...navTools, { to: "/settings", label: t("nav.settings") }].map((item) => (
              <Link
                key={item.to}
                to={item.to}
                className="whitespace-nowrap rounded-full px-3.5 py-1.5 text-[13.5px] font-medium text-muted-foreground transition-colors"
                activeProps={{ className: "bg-brand font-semibold text-primary-foreground" }}
              >
                {item.label}
              </Link>
            ))}
          </nav>
        </header>

        <main className="mx-auto w-full max-w-[1440px] px-4 py-5 sm:px-6 lg:px-8 lg:py-7">{children}</main>
      </div>
    </div>
  );
}
