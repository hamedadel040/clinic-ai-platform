import { Link } from "@tanstack/react-router";
import { Button } from "@/components/ui/button";
import { useLang } from "@/lib/i18n";

export function NotFound({ children }) {
  const { t } = useLang();
  return (
    <div className="mx-auto flex max-w-lg flex-col items-center gap-4 py-24 text-center">
      <p className="text-6xl font-semibold">404</p>
      <p className="text-muted-foreground">{children ?? t("err.page_not_found")}</p>
      <div className="flex gap-2">
        <Button variant="outline" onClick={() => window.history.back()}>
          {t("common.go_back")}
        </Button>
        <Button asChild>
          <Link to="/">{t("common.start_over")}</Link>
        </Button>
      </div>
    </div>
  );
}
