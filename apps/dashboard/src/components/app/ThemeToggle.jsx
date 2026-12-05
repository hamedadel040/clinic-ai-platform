import { Moon, Sun } from "lucide-react";
import { useTheme } from "next-themes";
import { useLang } from "@/lib/i18n";

// Dark-mode toggle: sun in dark mode (switch to light), moon in light mode
// (switch to dark). Choice persists in localStorage via next-themes
// (key "clinic-theme"); default follows the system preference.
export default function ThemeToggle({ className = "" }) {
  const { resolvedTheme, setTheme } = useTheme();
  const { lang } = useLang();
  const isDark = resolvedTheme === "dark";
  const label = lang === "en" ? (isDark ? "Light mode" : "Dark mode") : isDark ? "الوضع الفاتح" : "الوضع الداكن";

  return (
    <button
      type="button"
      onClick={() => setTheme(isDark ? "light" : "dark")}
      title={label}
      aria-label={label}
      className={`rounded-lg p-1.5 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground ${className}`}
    >
      {isDark ? <Sun className="h-[18px] w-[18px]" /> : <Moon className="h-[18px] w-[18px]" />}
    </button>
  );
}
