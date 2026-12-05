import { useEffect, useRef, useState } from "react";
import { Link } from "@tanstack/react-router";
import { Building2, Boxes, ChevronUp, Languages, LogOut, Settings } from "lucide-react";
import { useLang } from "@/lib/i18n";

// قائمة البروفايل: مكوّن مستقل بقائمة منسدلة بسيطة (بتقفل بالضغط برة أو Esc)
export default function ProfileMenu({ user, isAdmin, collapsed, onLogout, onToggleLang }) {
  const { t } = useLang();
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
  const itemClass =
    "flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-start text-[13.5px] text-foreground/80 hover:bg-black/[0.05]";

  const item = (to, Icon, label) => (
    <Link to={to} className={itemClass} onClick={() => setOpen(false)}>
      <Icon className="h-4 w-4 shrink-0" />
      {label}
    </Link>
  );

  return (
    <div className="relative" ref={wrapRef}>
      {open && (
        <div className="absolute bottom-full left-0 z-50 mb-2 w-56 rounded-xl border border-black/10 bg-white p-1.5 shadow-lift">
          <div className="truncate px-2.5 pb-1.5 pt-1 text-[11.5px] text-muted-foreground">{t("account")}</div>
          {item("/settings", Settings, t("nav.settings"))}
          {item("/modules", Boxes, t("nav.modules"))}
          {isAdmin && item("/platform", Building2, t("nav.platform"))}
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
          <div className="my-1 h-px bg-black/[0.07]" />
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
        className={`flex w-full items-center gap-2.5 rounded-xl border border-black/5 bg-white p-2 text-start hover:bg-black/[0.03] ${
          collapsed ? "justify-center" : ""
        }`}
      >
        <span className="grid h-9 w-9 shrink-0 place-items-center rounded-full bg-brand text-[12px] font-semibold text-primary-foreground">
          {initials}
        </span>
        {!collapsed && (
          <span className="min-w-0 flex-1">
            <span className="block truncate text-[13.5px] font-medium">{user?.full_name || user?.email}</span>
            <span className="block truncate text-[11.5px] text-muted-foreground">{user?.email}</span>
          </span>
        )}
        {!collapsed && <ChevronUp className={`h-4 w-4 shrink-0 text-muted-foreground ${open ? "rotate-180" : ""}`} />}
      </button>
    </div>
  );
}