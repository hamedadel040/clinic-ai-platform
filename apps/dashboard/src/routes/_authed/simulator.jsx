import { createFileRoute } from "@tanstack/react-router";
import { useEffect, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useServerFn } from "@tanstack/react-start";
import { toast } from "sonner";
import { Send, Loader2, RefreshCw, AlertTriangle } from "lucide-react";
import PageHeader from "@/components/app/PageHeader";
import { useClinic } from "@/components/app/ClinicContext";
import { simulateMessage } from "@/lib/server/agent";
import { MODULE_MAP } from "@/lib/catalog";

export const Route = createFileRoute("/_authed/simulator")({
  component: SimulatorPage,
});

function SimulatorPage() {
  const { clinic } = useClinic();
  const send = useServerFn(simulateMessage);
  const qc = useQueryClient();
  const [phone, setPhone] = useState("+966555000111");
  const [text, setText] = useState("");
  const [messages, setMessages] = useState([]);
  const [meta, setMeta] = useState(null);
  const endRef = useRef(null);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages]);

  const mutation = useMutation({
    mutationFn: (payload) => send({ data: { clinicId: clinic.id, ...payload } }),
    onSuccess: (res) => {
      setMessages(res.messages || []);
      setMeta(res);
      qc.invalidateQueries({ queryKey: ["conversations", clinic.id] });
      qc.invalidateQueries({ queryKey: ["appointments", clinic.id] });
      qc.invalidateQueries({ queryKey: ["reports", clinic.id] });
    },
    onError: (e) => toast.error(e?.message || "تعذّر تشغيل المحادثة"),
  });

  const submit = () => {
    const value = text.trim();
    if (!value) return;
    setText("");
    mutation.mutate({ phone, text: value });
  };

  const reset = () => {
    setMessages([]);
    setMeta(null);
  };

  return (
    <div>
      <PageHeader
        title="المحاكي"
        subtitle="نفس النواة والأدوات والمراجعة — من غير أي رسالة حقيقية تطلع. بيرد بنفس البرومبت المفعّل للعيادة."
        actions={
          <button
            onClick={reset}
            className="inline-flex items-center gap-2 rounded-full border border-black/10 bg-white px-4 py-2 text-[12.5px] text-foreground/70"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            محادثة جديدة
          </button>
        }
      />

      <div className="grid gap-4 lg:grid-cols-[1fr_300px]">
        <div className="flex min-h-[62vh] flex-col rounded-2xl border border-black/5 bg-white shadow-lift">
          <div className="flex items-center justify-between gap-3 border-b border-black/5 px-4 py-3">
            <div>
              <div className="text-[13px] font-medium">{clinic?.name}</div>
              <div className="text-[10.5px] text-muted-foreground">موظف الاستقبال الذكي · محاكي</div>
            </div>
            <input
              value={phone}
              onChange={(e) => setPhone(e.target.value)}
              className="w-36 rounded-lg border border-black/10 px-2 py-1 font-mono text-[11px] outline-none"
            />
          </div>

          <div className="flex-1 space-y-2 overflow-y-auto bg-[#F7F5F1] p-4">
            {messages.length === 0 && (
              <div className="rounded-xl bg-white/70 px-4 py-6 text-center text-[12.5px] leading-7 text-muted-foreground">
                اكتب أول رسالة زي ما المريض بيكتب — مثال: «مساء الخير، أبغى موعد بكرة للتنظيف».
              </div>
            )}
            {messages.map((m) => (
              <div key={m.id} className={`flex ${m.direction === "in" ? "justify-start" : "justify-end"}`}>
                <div
                  className={`max-w-[80%] rounded-2xl px-3.5 py-2 text-[12.5px] leading-6 shadow-sm ${
                    m.direction === "in" ? "bg-white" : "bg-[#DCF3EC] text-[#0d2b25]"
                  }`}
                >
                  {m.body}
                </div>
              </div>
            ))}
            {mutation.isPending && (
              <div className="flex justify-end">
                <div className="rounded-2xl bg-[#DCF3EC] px-3.5 py-2">
                  <Loader2 className="h-3.5 w-3.5 animate-spin text-brand" />
                </div>
              </div>
            )}
            <div ref={endRef} />
          </div>

          <div className="flex items-end gap-2 border-t border-black/5 p-3">
            <textarea
              value={text}
              onChange={(e) => setText(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  submit();
                }
              }}
              rows={2}
              placeholder="اكتب رسالة المريض…"
              className="min-h-[44px] flex-1 resize-none rounded-xl border border-black/10 px-3 py-2 text-[12.5px] outline-none focus:border-brand/40"
            />
            <button
              onClick={submit}
              disabled={mutation.isPending || !text.trim()}
              className="grid h-10 w-10 place-items-center rounded-xl bg-brand text-primary-foreground disabled:opacity-40"
            >
              <Send className="h-4 w-4" />
            </button>
          </div>
        </div>

        <div className="space-y-4">
          <div className="rounded-2xl border border-black/5 bg-white p-4 shadow-lift">
            <div className="text-[11.5px] font-medium text-muted-foreground">آخر دورة</div>
            <div className="mt-2 space-y-1.5 text-[11.5px]">
              <div className="flex justify-between">
                <span className="text-muted-foreground">النية</span>
                <span className="font-mono">{meta?.intent || "—"}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-muted-foreground">تحويل لموظف</span>
                <span className="font-mono">{meta?.handoff ? "نعم" : "لا"}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-muted-foreground">حالة البوت</span>
                <span className="font-mono">{meta?.paused ? "موقوف" : "شغّال"}</span>
              </div>
            </div>
          </div>

          {meta?.toolCalls?.length > 0 && (
            <div className="rounded-2xl border border-black/5 bg-white p-4 shadow-lift">
              <div className="text-[11.5px] font-medium text-muted-foreground">الأدوات اللي اتنفذت</div>
              <ul className="mt-2 space-y-1.5">
                {meta.toolCalls.map((t, i) => (
                  <li key={i} className="rounded-lg bg-black/[0.03] px-2 py-1.5 font-mono text-[10.5px]">
                    {t.name} → {t.error ? `error: ${t.error}` : t.result?.ok === false ? `refused: ${t.result.reason}` : "ok"}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {meta?.notes?.length > 0 && (
            <div className="rounded-2xl border border-gold/30 bg-gold-soft p-4">
              <div className="flex items-center gap-1.5 text-[11.5px] font-medium text-[hsl(30_60%_32%)]">
                <AlertTriangle className="h-3.5 w-3.5" />
                ملاحظات المراجعة
              </div>
              <ul className="mt-2 space-y-1 text-[11px] text-[hsl(30_60%_32%)]">
                {meta.notes.map((n, i) => (
                  <li key={i}>• {n}</li>
                ))}
              </ul>
            </div>
          )}

          <div className="rounded-2xl border border-black/5 bg-white p-4 shadow-lift">
            <div className="text-[11.5px] font-medium text-muted-foreground">الموديولات المحمّلة في الدورة</div>
            <div className="mt-2 flex flex-wrap gap-1">
              {(meta?.modules || clinic?.modules || []).map((id) => (
                <span key={id} className="rounded-full bg-brand-soft px-2 py-0.5 text-[10px] text-brand">
                  {MODULE_MAP[id]?.label || id}
                </span>
              ))}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}