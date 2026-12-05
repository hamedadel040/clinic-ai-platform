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
    "flex w-full items-center gap-2 rounded-lg px-2 py-2 text-start text-base text-foreground/80 hover:bg-accent";

  const item = (to, Icon, label) => (
    <Link to={to} className={itemClass} onClick={() => setOpen(false)}>
      <Icon className="h-4 w-4 shrink-0" />
      {label}
    </Link>
  );

  return (
    <div className="relative" ref={wrapRef}>
      {open && (
        <div className="absolute bottom-full left-0 z-50 mb-2 w-56 rounded-xl border border-border bg-card p-1.5 shadow-lift">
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
        className={`flex w-full items-center gap-2 rounded-xl border border-border bg-card p-2 text-start hover:bg-accent ${
          collapsed ? "justify-center" : ""
        }`}
      >
        <span className="grid h-9 w-9 shrink-0 place-items-center rounded-full bg-brand text-[13px] font-semibold text-primary-foreground">
          {initials}
        </span>
        {!collapsed && (
          <span className="min-w-0 flex-1">
            <span className="block truncate text-base font-medium">{user?.full_name || user?.email}</span>
            <span className="block truncate text-[15px] text-muted-foreground">{user?.email}</span>
          </span>
        )}
        {!collapsed && <ChevronUp className={`h-4 w-4 shrink-0 text-muted-foreground ${open ? "rotate-180" : ""}`} />}
      </button>
    </div>
  );
}