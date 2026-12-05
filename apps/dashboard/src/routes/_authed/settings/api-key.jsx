import { createFileRoute, Link } from "@tanstack/react-router";
import { useQuery } from "@tanstack/react-query";
import { FlaskConical, KeyRound } from "lucide-react";
import { useClinic } from "@/components/app/ClinicContext";
import { getAgentConfig } from "@/lib/api";
import { SectionCard, SettingsHead } from "@/components/app/settings/fields";
import { useLang } from "@/lib/i18n";

export const Route = createFileRoute("/_authed/settings/api-key")({
  component: ApiKeySettings,
});

// The AI key page, in plain words for a non-technical employee.
//
// Honest by design: the dashboard NEVER receives the key and no endpoint
// accepts one — it lives as the server env var LLM_API_KEY on the
// backend, set by the clinic owner. So this page has no key field to
// type into (a field that saved nowhere would lie to the user) and shows
// no key value, masked or otherwise. What it CAN show, for real: whether
// the agent answered patients today (spend_today_usd from the agent
// config) and how to check with the simulator.
function ApiKeySettings() {
  const { clinic } = useClinic();
  const { t } = useLang();

  const configQuery = useQuery({
    queryKey: ["agent-config", clinic?.id],
    queryFn: () => getAgentConfig({ data: { clinicId: clinic.id } }),
    enabled: !!clinic?.id,
  });

  const config = configQuery.data;
  const spend = Number(config?.spend_today_usd || 0);
  const budget = Number(config?.limits?.llm_daily_budget_usd ?? 3);
  const working = spend > 0;

  return (
    <div>
      <SettingsHead title={t("set.nav_apikey")} subtitle={t("set.apikey_subtitle")} />

      <div className="grid gap-3 lg:grid-cols-2">
        <SectionCard title={t("set.apikey_what_title")}>
          <p className="text-[15px] leading-7 text-muted-foreground">{t("set.apikey_what_body")}</p>
        </SectionCard>

        <SectionCard title={t("set.apikey_status_title")}>
          {configQuery.isLoading ? (
            <p className="py-2 text-[15px] text-muted-foreground">{t("dash.loading")}</p>
          ) : (
            <>
              <p className="text-[15px] leading-7">
                {working ? t("set.apikey_working") : t("set.apikey_unknown")}
              </p>
              <p className="mt-2 text-[13px] leading-6 text-muted-foreground">
                {t("set.agent_spend_today", { spent: `$${spend.toFixed(2)}`, budget: `$${budget.toFixed(2)}` })}
              </p>
              <Link
                to="/simulator"
                className="mt-3 inline-flex items-center gap-2 rounded-full bg-brand px-4 py-2 text-[15px] font-medium text-primary-foreground"
              >
                <FlaskConical className="h-4 w-4" />
                {t("set.apikey_try_sim")}
              </Link>
            </>
          )}
        </SectionCard>

        <SectionCard title={t("set.apikey_where_title")}>
          <p className="text-[15px] leading-7 text-muted-foreground">{t("set.apikey_where_body")}</p>
        </SectionCard>

        <SectionCard title={t("set.apikey_never_title")}>
          <div className="flex items-start gap-2">
            <KeyRound className="mt-1 h-4 w-4 shrink-0 text-muted-foreground" />
            <p className="text-[15px] leading-7 text-muted-foreground">{t("set.apikey_never_body")}</p>
          </div>
        </SectionCard>
      </div>
    </div>
  );
}
