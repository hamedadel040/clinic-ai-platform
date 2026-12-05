import { ErrorComponent, Link, rootRouteId, useMatch, useRouter } from "@tanstack/react-router";
import { Button } from "@/components/ui/button";
import { useLang } from "@/lib/i18n";

export function DefaultCatchBoundary({ error }) {
  const router = useRouter();
  const { t } = useLang();
  const isRoot = useMatch({ strict: false, select: (state) => state.id === rootRouteId });

  return (
    <div className="mx-auto flex max-w-2xl flex-col items-center gap-4 py-24">
      <ErrorComponent error={error} />
      <div className="flex gap-2">
        <Button variant="outline" onClick={() => router.invalidate()}>
          {t("common.try_again")}
        </Button>
        <Button asChild>{isRoot ? <Link to="/">{t("common.home")}</Link> : <Link to="/" onClick={(e) => { e.preventDefault(); window.history.back(); }}>{t("common.go_back")}</Link>}</Button>
      </div>
    </div>
  );
}
