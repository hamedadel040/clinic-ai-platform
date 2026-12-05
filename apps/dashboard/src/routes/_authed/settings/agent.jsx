import { createFileRoute } from "@tanstack/react-router";
import ListEditor from "@/components/app/ListEditor";
import useClinicForm from "@/components/app/settings/useClinicForm";
import { Field, SectionCard, SettingsHead, inputClass } from "@/components/app/settings/fields";

export const Route = createFileRoute("/_authed/settings/agent")({
  component: AgentSettings,
});

function AgentSettings() {
  const { form, set, canManage, saving, save } = useClinicForm();
  if (!form) return null;

  const submit = () =>
    save({
      agent_persona: form.agent_persona || "",
      faq: form.faq || [],
      limits: {
        max_bot_msgs_per_conversation_per_day:
          Number(form.limits?.max_bot_msgs_per_conversation_per_day) || 40,
        llm_daily_budget_usd: Number(form.limits?.llm_daily_budget_usd) || 3,
      },
    });

  return (
    <div>
      <SettingsHead
        title="البوت والأسئلة"
        subtitle="شخصية البوت وحدود الاستخدام والأسئلة الشائعة."
        onSave={submit}
        pending={saving}
        canManage={canManage}
      />

      <div className="grid gap-4 lg:grid-cols-2">
        <SectionCard title="شخصية البوت">
          <Field label="التعليمات / النبرة" hint="النبرة اللي بيرد بيها البوت على المرضى — مختصرة وودودة.">
            <textarea
              className={inputClass}
              rows={7}
              value={form.agent_persona || ""}
              onChange={(e) => set("agent_persona", e.target.value)}
            />
          </Field>
        </SectionCard>

        <SectionCard title="حدود الاستخدام">
          <div className="space-y-3">
            <Field label="حد رسايل البوت / محادثة">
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
            <Field label="حد مصروف LLM اليومي ($)">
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
          </div>
        </SectionCard>

        <SectionCard title="الأسئلة الشائعة" className="lg:col-span-2">
          <ListEditor
            items={form.faq || []}
            onChange={(v) => set("faq", v)}
            fields={[
              { key: "q", placeholder: "السؤال" },
              { key: "a", placeholder: "الإجابة" },
            ]}
            addLabel="إضافة سؤال"
          />
        </SectionCard>
      </div>
    </div>
  );
}