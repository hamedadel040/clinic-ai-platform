import { createFileRoute } from "@tanstack/react-router";
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import ListEditor from "@/components/app/ListEditor";
import { useClinic } from "@/components/app/ClinicContext";
import { getAgentConfig, updateAgentConfig, updateClinic } from "@/lib/api";
import { Field, SectionCard, SettingsHead, inputClass } from "@/components/app/settings/fields";
import { useLang } from "@/lib/i18n";
// Desktop shell only: plain offline notice for the agent (renders null
// on the web and whenever online) — the agent needs the internet.
import { DesktopOfflineNotice } from "@/lib/desktop";

export const Route = createFileRoute("/_authed/settings/agent")({
  component: AgentSettings,
});

// Dedicated agent page — everything the agent does lives here, in plain
// words. Data comes from GET/PATCH /api/agent/config (never invented
// fields): greeting, response_language (ar/en/auto), show_prices,
// handoff_enabled, persona, limits, FAQ, spend_today_usd. The dialect
// is NOT picked here: it follows the clinic's country (GET returns
// ``country`` + ``country_options``; the country itself is picked on the
// General settings page). On/off is the clinic status (same switch as the
// General page's danger zone) — there is no separate agent-level flag.
// The LLM key itself is NOT here: it lives on the server, see the
// "AI key" settings page.
function Toggle({ on, onChange, disabled, label }) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={on}
      aria-label={label}
      disabled={disabled}
      onClick={() => onChange(!on)}
      className={`flex h-6 w-11 shrink-0 items-center rounded-full px-0.5 transition-colors disabled:opacity-50 ${
        on ? "justify-end bg-brand" : "justify-start bg-muted"
      }`}
    >
      <span className="h-5 w-5 rounded-full bg-white shadow" />
    </button>
  );
}

function AgentSettings() {
  const { clinic, canManage, refetch } = useClinic();
  const { t } = useLang();
  const qc = useQueryClient();
  const [form, setForm] = useState(null);

  const configQuery = useQuery({
    queryKey: ["agent-config", clinic?.id],
    queryFn: () => getAgentConfig({ data: { clinicId: clinic.id } }),
    enabled: !!clinic?.id,
  });

  // Fresh form per clinic; never wipe the user's unsaved edits on a
  // background refetch.
  useEffect(() => {
    setForm(null);
  }, [clinic?.id]);
  useEffect(() => {
    if (configQuery.data) setForm((prev) => prev || { ...configQuery.data });
  }, [configQuery.data]);

  const mutation = useMutation({
    mutationFn: (patch) => updateAgentConfig({ data: { clinicId: clinic.id, patch } }),
    onSuccess: (data) => {
      setForm({ ...data });
      qc.invalidateQueries({ queryKey: ["agent-config", clinic.id] });
      toast.success(t("toast.settings_saved"));
    },
    onError: (e) => toast.error(e?.message || t("toast.save_failed")),
  });

  const statusMutation = useMutation({
    mutationFn: (status) => updateClinic({ data: { clinicId: clinic.id, patch: { status } } }),
    onSuccess: async () => {
      await refetch();
      toast.success(t("toast.settings_saved"));
    },
    onError: (e) => toast.error(e?.message || t("toast.save_failed")),
  });

  if (!form || !clinic) return null;

  const set = (key, value) => setForm((prev) => ({ ...prev, [key]: value }));
  const agentOn = clinic.status !== "paused";
  const spend = Number(form.spend_today_usd || 0);
  const budget = Number(form.limits?.llm_daily_budget_usd ?? 3);

  const submit = () =>
    mutation.mutate({
      agent_persona: form.agent_persona || "",
      greeting: form.greeting || "",
      response_language: form.response_language || "ar",
      show_prices: !!form.show_prices,
      handoff_enabled: !!form.handoff_enabled,
      limits: {
        max_bot_msgs_per_conversation_per_day:
          Number(form.limits?.max_bot_msgs_per_conversation_per_day) || 40,
        llm_daily_budget_usd: budget,
      },
      // The backend replaces the whole FAQ and skips rows with no
      // question — drop blank rows the editor added instead.
      faq: (form.faq || []).filter((f) => String(f.q || "").trim()),
    });

  return (
    <div>
      <SettingsHead
        title={t("set.nav_agent")}
        subtitle={t("set.agent_subtitle")}
        onSave={submit}
        pending={mutation.isPending}
        canManage={canManage}
      />

      <DesktopOfflineNotice kind="agent" />

      <div className="grid gap-3 lg:grid-cols-2">
        <SectionCard title={t("set.agent_onoff_title")}>
          <div className="flex items-center justify-between gap-3">
            <div>
              <div className="text-[15px] font-medium">{agentOn ? t("set.agent_on") : t("set.agent_off")}</div>
              <p className="mt-1 text-[13px] leading-6 text-muted-foreground">
                {agentOn ? t("set.agent_onoff_on") : t("set.agent_onoff_off")}
              </p>
            </div>
            <Toggle
              on={agentOn}
              disabled={statusMutation.isPending || !canManage}
              label={agentOn ? t("set.agent_switch_off") : t("set.agent_switch_on")}
              onChange={(next) => statusMutation.mutate(next ? "active" : "paused")}
            />
          </div>
          <p className="mt-2 text-[13px] leading-6 text-muted-foreground">{t("set.agent_onoff_hint")}</p>
        </SectionCard>

        <SectionCard title={t("set.agent_greeting_title")}>
          <Field label={t("set.agent_greeting_label")} hint={t("set.agent_greeting_hint")}>
            <textarea
              className={inputClass}
              rows={3}
              value={form.greeting || ""}
              onChange={(e) => set("greeting", e.target.value)}
            />
          </Field>
        </SectionCard>

        <SectionCard title={t("set.agent_lang_title")}>
          <div className="space-y-3">
            <Field label={t("set.agent_lang_label")} hint={t("set.agent_lang_hint")}>
              <select
                className={inputClass}
                value={form.response_language || "ar"}
                onChange={(e) => set("response_language", e.target.value)}
              >
                <option value="ar">{t("set.agent_lang_ar")}</option>
                <option value="en">{t("set.agent_lang_en")}</option>
                <option value="auto">{t("set.agent_lang_auto")}</option>
              </select>
            </Field>
            <Field label={t("set.agent_dialect_label")} hint={t("set.agent_dialect_hint")}>
              <div className="rounded-xl border border-border bg-muted/40 px-3 py-2.5 text-[15px] leading-7">
                {t("set.country_dialect_line", {
                  country: t(`set.country_${form.country || "sa"}`),
                  dialect: t(`set.dialect_${form.dialect || "saudi"}`),
                })}
              </div>
              <p className="mt-1 text-[13px] leading-6 text-muted-foreground">
                {t("set.agent_dialect_from_country")}
              </p>
            </Field>
          </div>
        </SectionCard>

        <SectionCard title={t("set.agent_handover_title")}>
          <div className="flex items-center justify-between gap-3">
            <p className="text-[15px] leading-6 text-muted-foreground">{t("set.agent_handover_hint")}</p>
            <Toggle
              on={!!form.handoff_enabled}
              disabled={!canManage}
              label={t("set.agent_handover_title")}
              onChange={(next) => set("handoff_enabled", next)}
            />
          </div>
        </SectionCard>

        <SectionCard title={t("set.agent_prices_title")}>
          <div className="flex items-center justify-between gap-3">
            <p className="text-[15px] leading-6 text-muted-foreground">{t("set.agent_prices_hint")}</p>
            <Toggle
              on={!!form.show_prices}
              disabled={!canManage}
              label={t("set.agent_prices_title")}
              onChange={(next) => set("show_prices", next)}
            />
          </div>
        </SectionCard>

        <SectionCard title={t("set.agent_persona_title")}>
          <Field label={t("set.agent_persona_label")} hint={t("set.agent_persona_hint")}>
            <textarea
              className={inputClass}
              rows={5}
              value={form.agent_persona || ""}
              onChange={(e) => set("agent_persona", e.target.value)}
            />
          </Field>
        </SectionCard>

        <SectionCard title={t("set.agent_limits_title")}>
          <div className="space-y-3">
            <Field label={t("set.agent_msg_limit")}>
              <input
                type="number"
                className={inputClass}
                value={form.limits?.max_bot_msgs_per_conversation_per_day ?? 40}
                onChange={(e) =>
                  set("limits", {
                    ...(form.limits || {}),
                    max_bot_msgs_per_conversation_per_day: Number(e.target.value),
                  })
                }
              />
            </Field>
            <Field label={t("set.agent_llm_budget")}>
              <input
                type="number"
                step="0.5"
                className={inputClass}
                value={form.limits?.llm_daily_budget_usd ?? 3}
                onChange={(e) =>
                  set("limits", { ...(form.limits || {}), llm_daily_budget_usd: Number(e.target.value) })
                }
              />
            </Field>
            <p className="text-[13px] leading-6 text-muted-foreground">
              {t("set.agent_spend_today", {
                spent: `$${spend.toFixed(2)}`,
                budget: `$${budget.toFixed(2)}`,
              })}
            </p>
          </div>
        </SectionCard>

        <SectionCard title={t("set.agent_faq_title")} className="lg:col-span-2">
          <ListEditor
            items={form.faq || []}
            onChange={(v) => set("faq", v)}
            fields={[
              { key: "q", placeholder: t("set.faq_q_placeholder") },
              { key: "a", placeholder: t("set.faq_a_placeholder") },
            ]}
            addLabel={t("set.faq_add")}
          />
        </SectionCard>
      </div>
    </div>
  );
}
