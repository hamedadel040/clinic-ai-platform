import { Loader2, Save } from "lucide-react";

export const inputClass =
  "w-full rounded-xl border border-black/10 bg-white px-3.5 py-2.5 text-[13px] outline-none transition-colors placeholder:text-muted-foreground/50 focus:border-brand/50 focus:ring-2 focus:ring-brand/15";

export function Field({ label, hint, children }) {
  return (
    <label className="block">
      <span className="mb-1.5 block text-[12px] font-medium text-foreground/80">{label}</span>
      {children}
      {hint ? <span className="mt-1.5 block text-[11px] leading-5 text-muted-foreground">{hint}</span> : null}
    </label>
  );
}

export function SectionCard({ title, description, children, className = "" }) {
  return (
    <section className={`rounded-2xl border border-black/5 bg-white p-5 shadow-lift ${className}`}>
      {title && <h2 className="font-heading text-[14.5px] font-semibold">{title}</h2>}
      {description && <p className="mt-1 text-[12px] leading-6 text-muted-foreground">{description}</p>}
      <div className={title || description ? "mt-4" : ""}>{children}</div>
    </section>
  );
}

export function SaveButton({ onClick, pending, disabled, label = "حفظ" }) {
  return (
    <button
      onClick={onClick}
      disabled={pending || disabled}
      className="inline-flex shrink-0 items-center gap-2 rounded-full bg-brand px-5 py-2.5 text-[13px] font-medium text-primary-foreground disabled:opacity-50"
    >
      {pending ? <Loader2 className="h-4 w-4 animate-spin" /> : <Save className="h-4 w-4" />}
      {label}
    </button>
  );
}

export function SettingsHead({ title, subtitle, onSave, pending, canManage }) {
  return (
    <div className="mb-5 flex items-start justify-between gap-3">
      <div className="min-w-0">
        <h1 className="font-heading text-[1.35rem] font-semibold tracking-tight">{title}</h1>
        {subtitle && <p className="mt-1 max-w-2xl text-[13px] leading-6 text-muted-foreground">{subtitle}</p>}
        {!canManage && (
          <p className="mt-2 inline-block rounded-lg bg-gold-soft px-2.5 py-1.5 text-[11.5px] text-[hsl(30_60%_32%)]">
            التعديل متاح لمدير العيادة فقط — العرض للقراءة.
          </p>
        )}
      </div>
      {onSave && <SaveButton onClick={onSave} pending={pending} disabled={!canManage} />}
    </div>
  );
}
