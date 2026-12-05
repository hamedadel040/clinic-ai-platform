import { useEffect, useState } from "react";
import { Link } from "@tanstack/react-router";
import {
  LayoutDashboard,
  Inbox,
  CalendarDays,
  MessageSquareCode,
  BarChart3,
  Settings,
  Boxes,
  Building2,
  LogOut,
  Loader2,
  ChevronDown,
  PanelLeftClose,
  PanelLeftOpen,
} from "lucide-react";
import ProfileMenu from "@/components/app/ProfileMenu";
import { useAuth } from "@/lib/AuthContext";
import { useClinic } from "@/components/app/ClinicContext";
import { useLang } from "@/lib/i18n";
import { PACKAGE_MAP } from "@/lib/catalog";

const NAV = [
  { to: "/dashboard", key: "nav.overview", icon: LayoutDashboard },
  { to: "/inbox", key: "nav.inbox", icon: Inbox },
  { to: "/appointments", key: "nav.appointments", icon: CalendarDays },
  { to: "/simulator", key: "nav.simulator", icon: MessageSquareCode },
  { to: "/reports", key: "nav.reports", icon: BarChart3 },
  { to: "/modules", key: "nav.modules", icon: Boxes },
  { to: "/settings", key: "nav.settings", icon: Settings },
];

const MIN_W = 200;
const MAX_W = 380;
const COLLAPSED_W = 76;

function NavItem({ to, label, icon: Icon, collapsed }) {
  return (
    <Link
      to={to}
      title={label}
      className={`flex items-center rounded-xl text-[14.5px] text-muted-foreground transition-colors hover:bg-black/[0.04] hover:text-foreground ${
        collapsed ? "justify-center px-0 py-2.5" : "gap-3 px-3 py-2.5"
      }`}
      activeProps={{ className: "bg-brand-soft text-brand font-medium hover:bg-brand-soft hover:text-brand" }}
    >
      <Icon className="h-[18px] w-[18px] shrink-0" />
      {!collapsed && label}
    </Link>
  );
}

export default function AppShell({ children }) {
  const { user, isAdmin, clinic, clinics, setClinicId, isLoading } = useClinic();
  const { logout } = useAuth();
  const { lang, setLang, t } = useLang();
  const [collapsed, setCollapsed] = useState(false);
  const [width, setWidth] = useState(256);

  const toggleLang = () => setLang(lang === "ar" ? "en" : "ar");

  useEffect(() => {
    const savedWidth = Number(window.localStorage.getItem("sb_width"));
    if (savedWidth >= MIN_W && savedWidth <= MAX_W) setWidth(savedWidth);
    setCollapsed(window.localStorage.getItem("sb_collapsed") === "1");
  }, []);

  useEffect(() => {
    window.localStorage.setItem("sb_width", String(width));
    window.localStorage.setItem("sb_collapsed", collapsed ? "1" : "0");
  }, [width, collapsed]);

  // تحجيم السايدبار بالسحب بالماوس
  const startResize = (e) => {
    e.preventDefault();
    const startX = e.clientX;
    const startWidth = width;
    const move = (ev) => setWidth(Math.min(MAX_W, Math.max(MIN_W, startWidth + (ev.clientX - startX))));
    const stop = () => {
      window.removeEventListener("mousemove", move);
      window.removeEventListener("mouseup", stop);
      document.body.style.cursor = "";
      document.body.style.userSelect = "";
    };
    window.addEventListener("mousemove", move);
    window.addEventListener("mouseup", stop);
    document.body.style.cursor = "col-resize";
    document.body.style.userSelect = "none";
  };

  if (isLoading) {
    return (
      <div className="grid min-h-screen place-items-center bg-background">
        <Loader2 className="h-6 w-6 animate-spin text-brand" />
      </div>
    );
  }

  if (!clinic) {
    return (
      <div className="grid min-h-screen place-items-center bg-background px-6">
        <div className="max-w-md rounded-2xl border border-black/5 bg-white p-8 text-center shadow-lift">
          <Building2 className="mx-auto h-7 w-7 text-brand" />
          <h1 className="mt-4 font-heading text-lg font-semibold">{t("no_clinic_title")}</h1>
          <p className="mt-2 text-[13px] text-muted-foreground">
            {t("no_clinic_as")} <span className="font-medium text-foreground">{user?.email}</span>
          </p>
          <p className="mt-2 text-[14px] leading-7 text-muted-foreground">
            {isAdmin ? t("no_clinic_admin") : t("no_clinic_user")}
          </p>
          <div className="mt-6 flex justify-center gap-2">
            {isAdmin && (
              <Link to="/platform" className="rounded-full bg-brand px-5 py-2.5 text-sm text-primary-foreground">
                {t("nav.platform")}
              </Link>
            )}
            <button
              onClick={() => logout()}
              className="rounded-full border border-black/10 px-5 py-2.5 text-sm text-foreground/70"
            >
              {t("logout")}
            </button>
            <button
              onClick={toggleLang}
              className="rounded-full border border-black/10 px-5 py-2.5 text-sm text-foreground/70"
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
        className="fixed inset-y-0 left-0 z-40 hidden flex-col border-r border-black/5 bg-white/80 px-3 py-4 backdrop-blur lg:flex"
      >
        <div className={`flex items-center ${collapsed ? "justify-center" : "justify-between"} gap-2`}>
          <Link to="/" className="flex items-center gap-2.5">
            <span className="grid h-9 w-9 shrink-0 place-items-center rounded-xl bg-brand text-primary-foreground">
              <span className="font-heading text-sm font-semibold">ا</span>
            </span>
            {!collapsed && <span className="font-heading text-[16px] font-semibold">{t("brand")}</span>}
          </Link>
          {!collapsed && (
            <button
              onClick={() => setCollapsed(true)}
              title={t("collapse")}
              className="rounded-lg p-1.5 text-muted-foreground hover:bg-black/[0.05]"
            >
              <PanelLeftClose className="h-[18px] w-[18px]" />
            </button>
          )}
        </div>

        {collapsed && (
          <button
            onClick={() => setCollapsed(false)}
            title={t("expand")}
            className="mx-auto mt-3 rounded-lg p-1.5 text-muted-foreground hover:bg-black/[0.05]"
          >
            <PanelLeftOpen className="h-[18px] w-[18px]" />
          </button>
        )}

        {!collapsed && (
          <div className="mt-4 rounded-xl border border-black/5 bg-white p-2.5">
            <div className="relative">
              <select
                value={clinic.id}
                onChange={(e) => setClinicId(e.target.value)}
                className="w-full appearance-none rounded-lg bg-transparent px-2 py-1 text-[14px] font-medium outline-none"
              >
                {clinics.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.name}
                  </option>
                ))}
              </select>
              <ChevronDown className="pointer-events-none absolute end-1 top-2 h-4 w-4 text-muted-foreground" />
            </div>
            <div className="mt-1 flex items-center gap-2 px-2">
              <span className="rounded-full bg-brand-soft px-2 py-0.5 text-[11px] font-medium text-brand">
                {PACKAGE_MAP[clinic.plan]?.label || clinic.plan}
              </span>
              <span className="text-[11px] text-muted-foreground">
                {t("modules_count", { n: (clinic.modules || []).length })}
              </span>
            </div>
          </div>
        )}

        <nav className={`mt-4 flex flex-1 flex-col gap-1 overflow-y-auto ${collapsed ? "items-stretch" : ""}`}>
          {NAV.map((item) => (
            <NavItem key={item.to} to={item.to} label={t(item.key)} icon={item.icon} collapsed={collapsed} />
          ))}
          {isAdmin && <NavItem to="/platform" label={t("nav.platform")} icon={Building2} collapsed={collapsed} />}
        </nav>

        <div className="border-t border-black/5 pt-3">
          <ProfileMenu
            user={user}
            isAdmin={isAdmin}
            collapsed={collapsed}
            onLogout={() => logout()}
            onToggleLang={toggleLang}
          />
        </div>

        {!collapsed && (
          <div
            onMouseDown={startResize}
            onDoubleClick={() => setWidth(256)}
            title="Drag to resize"
            className="absolute inset-y-0 right-0 w-1.5 cursor-col-resize transition-colors hover:bg-brand/25"
          />
        )}
      </aside>

      <div className="lg:pl-[var(--sb-w)]" style={{ "--sb-w": `${collapsed ? COLLAPSED_W : width}px` }}>
        <header className="sticky top-0 z-30 border-b border-black/5 bg-background/85 px-4 py-2.5 backdrop-blur lg:hidden">
          <div className="flex items-center justify-between gap-3">
            <Link to="/" className="font-heading text-base font-semibold">
              {t("brand")}
            </Link>
            <div className="flex items-center gap-2">
              <select
                value={clinic.id}
                onChange={(e) => setClinicId(e.target.value)}
                className="rounded-lg border border-black/10 bg-white px-2 py-1 text-[12.5px]"
              >
                {clinics.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.name}
                  </option>
                ))}
              </select>
              <button
                onClick={toggleLang}
                className="rounded-lg border border-black/10 bg-white px-2 py-1 text-[12.5px] text-muted-foreground"
              >
                {t("lang_switch")}
              </button>
              <button
                onClick={() => logout()}
                title={t("logout")}
                className="rounded-lg border border-black/10 bg-white p-1.5 text-muted-foreground"
              >
                <LogOut className="h-4 w-4" />
              </button>
            </div>
          </div>
          <nav className="-mx-1 mt-2 flex gap-1 overflow-x-auto pb-1">
            {NAV.map((item) => (
              <Link
                key={item.to}
                to={item.to}
                className="whitespace-nowrap rounded-full px-3 py-1.5 text-[13px] text-muted-foreground"
                activeProps={{ className: "bg-brand-soft text-brand font-medium" }}
              >
                {t(item.key)}
              </Link>
            ))}
            {isAdmin && (
              <Link to="/platform" className="whitespace-nowrap rounded-full px-3 py-1.5 text-[13px] text-muted-foreground">
                {t("nav.platform_short")}
              </Link>
            )}
          </nav>
        </header>

        <main className="w-full px-4 py-3 sm:px-6 sm:py-4">{children}</main>
      </div>
    </div>
  );
}