import { createFileRoute, Link } from "@tanstack/react-router";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Eye, EyeOff, FlaskConical, KeyRound, Loader2, Trash2 } from "lucide-react";
import { useClinic } from "@/components/app/ClinicContext";
import { clearLlmKey, getAgentConfig, getLlmKeyStatus, setLlmKey } from "@/lib/api";
import { Field, SectionCard, SettingsHead, inputClass } from "@/components/app/settings/fields";
import { useLang } from "@/lib/i18n";

export const Route = createFileRoute("/_authed/settings/api-key")({
  component: ApiKeySettings,
});

// The AI key page, in plain words for a non-technical employee.
//
// Wired to the backend (contract §Settings — LLM key): the paste-and-save
// field sends the key ONCE to PUT /api/settings/llm-key (manager+),
// where it is stored encrypted on the server; the status card reads
// GET /api/settings/llm-key/status; "clear key" calls DELETE
// /api/settings/llm-key. The full key is NEVER returned by any endpoint,
// never shown here, never stored in the browser and never logged — only
// the masked hint (•••• + last 4 chars) ever comes back from the server,
// and the input is cleared the moment a save succeeds.
function ApiKeySettings() {
  const { clinic, canManage } = useClinic();
  const { t } = useLang();
  const qc = useQueryClient();

  const [keyValue, setKeyValue] = useState("");
  const [showKey, setShowKey] = useState(false);
  const [saveState, setSaveState] = useState(null); // "saved" | "error" | "empty"
  const [confirmClear, setConfirmClear] = useState(false);
  const [clearState, setClearState] = useState(null); // "cleared" | "error"

  const statusQuery = useQuery({
    queryKey: ["llm-key-status", clinic?.id],
    queryFn: () => getLlmKeyStatus({ data: { clinicId: clinic.id } }),
    enabled: !!clinic?.id,
  });

  const configQuery = useQuery({
    queryKey: ["agent-config", clinic?.id],
    queryFn: () => getAgentConfig({ data: { clinicId: clinic.id } }),
    enabled: !!clinic?.id,
  });

  const saveMutation = useMutation({
    mutationFn: () => setLlmKey({ data: { clinicId: clinic.id, apiKey: keyValue } }),
    onSuccess: () => {
      setKeyValue(""); // never keep the key in the page once it is saved
      setShowKey(false);
      setSaveState("saved");
      setClearState(null);
      qc.invalidateQueries({ queryKey: ["llm-key-status", clinic.id] });
    },
    onError: () => setSaveState("error"),
  });

  const clearMutation = useMutation({
    mutationFn: () => clearLlmKey({ data: { clinicId: clinic.id } }),
    onSuccess: () => {
      setConfirmClear(false);
      setClearState("cleared");
      setSaveState(null);
      qc.invalidateQueries({ queryKey: ["llm-key-status", clinic.id] });
    },
    onError: () => setClearState("error"),
  });

  const save = () => {
    if (!keyValue.trim()) {
      setSaveState("empty");
      return;
    }
    setSaveState(null);
    saveMutation.mutate();
  };

  const config = configQuery.data;
  const spend = Number(config?.spend_today_usd || 0);
  const budget = Number(config?.limits?.llm_daily_budget_usd ?? 3);
  const working = spend > 0;

  const status = statusQuery.data;
  const statusLine = statusQuery.isLoading
    ? t("dash.loading")
    : statusQuery.isError
      ? t("set.apikey_status_failed")
      : status?.configured
        ? `${t("set.apikey_status_configured")} ${
            status.source === "clinic"
              ? t("set.apikey_source_clinic", { hint: status.hint || "" })
              : t("set.apikey_source_environment")
          }`
        : `${t("set.apikey_status_not_configured")} ${t("set.apikey_source_none")}`;

  return (
    <div>
      <SettingsHead
        title={t("set.nav_apikey")}
        subtitle={t("set.apikey_subtitle")}
        canManage={canManage}
      />

      <div className="grid gap-3 lg:grid-cols-2">
        <SectionCard title={t("set.apikey_what_title")}>
          <p className="text-[15px] leading-7 text-muted-foreground">{t("set.apikey_what_body")}</p>
        </SectionCard>

        <SectionCard title={t("set.apikey_status_title")}>
          <p className="text-[15px] leading-7">{statusLine}</p>
          {configQuery.isLoading ? (
            <p className="mt-2 text-[13px] leading-6 text-muted-foreground">{t("dash.loading")}</p>
          ) : (
            <>
              <p className="mt-2 text-[13px] leading-6 text-muted-foreground">
                {working ? t("set.apikey_working") : t("set.apikey_unknown")}
              </p>
              <p className="mt-1 text-[13px] leading-6 text-muted-foreground">
                {t("set.agent_spend_today", { spent: `$${spend.toFixed(2)}`, budget: `$${budget.toFixed(2)}` })}
              </p>
              <Link
                to="/assistant"
                className="mt-3 inline-flex items-center gap-2 rounded-full bg-brand px-4 py-2 text-[15px] font-medium text-primary-foreground"
              >
                <FlaskConical className="h-4 w-4" />
                {t("set.apikey_try_assistant")}
              </Link>
            </>
          )}
          {status?.source === "clinic" && canManage && (
            <div className="mt-4 border-t border-border pt-3">
              {confirmClear ? (
                <div>
                  <p className="text-[15px] leading-7">{t("set.apikey_clear_confirm")}</p>
                  <div className="mt-2 flex flex-wrap gap-1.5">
                    <button
                      onClick={() => clearMutation.mutate()}
                      disabled={clearMutation.isPending}
                      className="inline-flex items-center gap-1 rounded-full bg-destructive px-3 py-1.5 text-[13px] font-medium text-destructive-foreground disabled:opacity-50"
                    >
                      {clearMutation.isPending && <Loader2 className="h-3 w-3 animate-spin" />}
                      {clearMutation.isPending ? t("set.apikey_clearing") : t("set.apikey_clear_yes")}
                    </button>
                    <button
                      onClick={() => setConfirmClear(false)}
                      disabled={clearMutation.isPending}
                      className="rounded-full border border-border px-3 py-1.5 text-[13px] text-foreground/70 disabled:opacity-50"
                    >
                      {t("common.go_back")}
                    </button>
                  </div>
                </div>
              ) : (
                <button
                  onClick={() => {
                    setConfirmClear(true);
                    setClearState(null);
                  }}
                  className="inline-flex items-center gap-1.5 rounded-full border border-red-200 px-3 py-1.5 text-[13px] font-medium text-red-600 dark:border-red-900 dark:text-red-400"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                  {t("set.apikey_clear")}
                </button>
              )}
              {clearState === "cleared" && (
                <p className="mt-2 text-[13px] font-medium text-brand">{t("set.apikey_cleared")}</p>
              )}
              {clearState === "error" && (
                <p className="mt-2 text-[13px] font-medium text-destructive">{t("set.apikey_clear_failed")}</p>
              )}
            </div>
          )}
        </SectionCard>

        <SectionCard title={t("set.apikey_save_title")} description={t("set.apikey_save_body")}>
          <Field label={t("set.apikey_key_label")}>
            <div className="relative">
              <input
                type={showKey ? "text" : "password"}
                value={keyValue}
                onChange={(e) => {
                  setKeyValue(e.target.value);
                  setSaveState(null);
                }}
                placeholder={t("set.apikey_key_placeholder")}
                autoComplete="off"
                autoCapitalize="off"
                autoCorrect="off"
                spellCheck={false}
                disabled={!canManage || saveMutation.isPending}
                dir="ltr"
                className={`${inputClass} pe-11 text-left font-mono`}
              />
              <button
                type="button"
                onClick={() => setShowKey((v) => !v)}
                aria-label={showKey ? t("set.apikey_hide") : t("set.apikey_show")}
                title={showKey ? t("set.apikey_hide") : t("set.apikey_show")}
                disabled={!canManage}
                className="absolute end-2 top-1/2 -translate-y-1/2 rounded-full p-1.5 text-muted-foreground hover:bg-accent hover:text-foreground disabled:opacity-50"
              >
                {showKey ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
              </button>
            </div>
          </Field>
          <div className="mt-3 flex flex-wrap items-center gap-2">
            <button
              onClick={save}
              disabled={!canManage || saveMutation.isPending}
              className="inline-flex items-center gap-2 rounded-full bg-brand px-5 py-2.5 text-[15px] font-medium text-primary-foreground disabled:opacity-50"
            >
              {saveMutation.isPending ? <Loader2 className="h-4 w-4 animate-spin" /> : <KeyRound className="h-4 w-4" />}
              {saveMutation.isPending ? t("set.apikey_saving") : t("set.apikey_save_btn")}
            </button>
            {saveState === "saved" && (
              <span className="text-[13px] font-medium text-brand">{t("set.apikey_saved")}</span>
            )}
            {saveState === "error" && (
              <span className="text-[13px] font-medium text-destructive">{t("set.apikey_save_failed")}</span>
            )}
            {saveState === "empty" && (
              <span className="text-[13px] font-medium text-destructive">{t("set.apikey_empty")}</span>
            )}
          </div>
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
