import { Loader2, Save } from "lucide-react";

export const inputClass =
  "w-full rounded-lg border border-black/10 bg-white px-3 py-2 text-[12.5px] outline-none focus:border-brand/40";

export function Field({ label, hint, children }) {
  return (
    <label className="block">
      <span className="mb-1 block text-[11.5px] font-medium text-muted-foreground">{label}</span>
      {children}
      {hint ? <span className="mt-1 block text-[10.5px] text-muted-foreground/80">{hint}</span> : null}
    </label>
  );
}

export function SectionCard({ title, description, children, className = "" }) {
  return (
    <section className={`rounded-xl border border-black/5 bg-black/[0.015] p-4 ${className}`}>
      {title && <h2 className="font-heading text-[13.5px] font-semibold">{title}</h2>}
      {description && <p className="mt-0.5 text-[11px] leading-5 text-muted-foreground">{description}</p>}
      <div className={title || description ? "mt-3" : ""}>{children}</div>
    </section>
  );
}

export function SaveButton({ onClick, pending, disabled, label = "حفظ" }) {
  return (
    <button
      onClick={onClick}
      disabled={pending || disabled}
      className="inline-flex shrink-0 items-center gap-2 rounded-full bg-brand px-4 py-2 text-[12.5px] text-primary-foreground disabled:opacity-50"
    >
      {pending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
      {label}
    </button>
  );
}

export function SettingsHead({ title, subtitle, onSave, pending, canManage }) {
  return (
    <div className="mb-3 flex items-start justify-between gap-3">
      <div className="min-w-0">
        <h1 className="font-heading text-[1.1rem] font-semibold">{title}</h1>
        {subtitle && <p className="mt-0.5 text-[11.5px] leading-5 text-muted-foreground">{subtitle}</p>}
        {!canManage && (
          <p className="mt-1.5 inline-block rounded-lg bg-gold-soft px-2 py-1 text-[10.5px] text-[hsl(30_60%_32%)]">
            التعديل متاح لمدير العيادة فقط — العرض للقراءة.
          </p>
        )}
      </div>
      {onSave && <SaveButton onClick={onSave} pending={pending} disabled={!canManage} />}
    </div>
  );
}