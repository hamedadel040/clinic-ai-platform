import { useEffect, useRef, useState } from "react";
import { Link } from "@tanstack/react-router";
import { ChevronUp, Languages, LogOut, Moon, Settings, Sun } from "lucide-react";
import { useTheme } from "next-themes";
import { useLang } from "@/lib/i18n";

// قائمة البروفايل: مكوّن مستقل بقائمة منسدلة بسيطة (بتقفل بالضغط برة أو Esc)
// القائمة هي المكان الوحيد للإعدادات في السايدبار، وفيها كمان تبديل
// الوضع الداكن — مفيش عنصر إعدادات ولا زر ثيم منفصل في السايدبار نفسه.
export default function ProfileMenu({ user, collapsed, onLogout, onToggleLang }) {
  const { t, lang } = useLang();
  const { resolvedTheme, setTheme } = useTheme();
  const [open, setOpen] = useState(false);
  const wrapRef = useRef(null);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (e) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target)) setOpen(false);
    };
    const onKeyDown = (e) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  const initials = (user?.full_name || user?.email || "?").trim().slice(0, 2).toUpperCase();
  // Same toggle as ThemeToggle (next-themes, localStorage key
  // "clinic-theme", system preference by default) — rendered as a menu
  // row here instead of a standalone header button.
  const isDark = resolvedTheme === "dark";
  const themeLabel =
    lang === "en" ? (isDark ? "Light mode" : "Dark mode") : isDark ? "الوضع الفاتح" : "الوضع الداكن";
  const itemClass =
    "flex w-full items-center gap-2.5 rounded-xl px-2.5 py-2 text-start text-[14px] font-medium text-foreground/80 transition-colors hover:bg-accent";

  const item = (to, Icon, label) => (
    <Link to={to} className={itemClass} onClick={() => setOpen(false)}>
      <Icon className="h-4 w-4 shrink-0" />
      {label}
    </Link>
  );

  return (
    <div className="relative" ref={wrapRef}>
      {open && (
        <div className="absolute bottom-full left-0 z-50 mb-2 w-60 rounded-2xl border border-border bg-popover p-1.5 text-popover-foreground shadow-soft">
          <div className="truncate px-2 pb-1.5 pt-1 text-[15px] text-muted-foreground">{t("account")}</div>
          {item("/settings", Settings, t("nav.settings"))}
          <button
            type="button"
            onClick={() => {
              onToggleLang();
              setOpen(false);
            }}
            className={itemClass}
          >
            <Languages className="h-4 w-4 shrink-0" />
            {t("lang_switch")}
          </button>
          <button
            type="button"
            onClick={() => {
              setTheme(isDark ? "light" : "dark");
              setOpen(false);
            }}
            className={itemClass}
          >
            {isDark ? <Sun className="h-4 w-4 shrink-0" /> : <Moon className="h-4 w-4 shrink-0" />}
            {themeLabel}
          </button>
          <div className="my-1 h-px bg-accent" />
          <button
            type="button"
            onClick={() => {
              setOpen(false);
              onLogout();
            }}
            className={`${itemClass} text-destructive`}
          >
            <LogOut className="h-4 w-4 shrink-0" />
            {t("logout")}
          </button>
        </div>
      )}

      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className={`flex w-full items-center gap-2.5 rounded-2xl border border-white/10 bg-white/[0.06] p-2 text-start transition-colors hover:bg-white/[0.1] ${
          collapsed ? "justify-center" : ""
        }`}
      >
        <span className="grid h-9 w-9 shrink-0 place-items-center rounded-full bg-gradient-to-bl from-[hsl(156_55%_38%)] to-[hsl(168_72%_24%)] text-[12px] font-bold text-white">
          {initials}
        </span>
        {!collapsed && (
          <span className="min-w-0 flex-1">
            <span className="block truncate text-[14px] font-semibold text-white">{user?.full_name || user?.email}</span>
            <span className="block truncate text-[12.5px] text-sidebar-foreground/55">{user?.email}</span>
          </span>
        )}
        {!collapsed && <ChevronUp className={`h-4 w-4 shrink-0 text-sidebar-foreground/55 transition-transform ${open ? "rotate-180" : ""}`} />}
      </button>
    </div>
  );
}