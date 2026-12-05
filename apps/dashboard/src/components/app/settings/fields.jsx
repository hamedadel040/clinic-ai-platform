import { Loader2, Save } from "lucide-react";
import { useLang } from "@/lib/i18n";

export const inputClass =
  "w-full rounded-xl border border-border bg-card px-3 py-2 text-[15px] outline-none transition-colors placeholder:text-muted-foreground/50 focus:border-brand/50 focus:ring-2 focus:ring-brand/15";

export function Field({ label, hint, children }) {
  return (
    <label className="block">
      <span className="mb-1.5 block text-[13px] font-medium text-foreground/80">{label}</span>
      {children}
      {hint ? <span className="mt-1.5 block text-[13px] leading-6 text-muted-foreground">{hint}</span> : null}
    </label>
  );
}

export function SectionCard({ title, description, children, className = "" }) {
  return (
    <section className={`rounded-2xl border border-border bg-card p-4 ${className}`}>
      {title && <h2 className="font-heading text-base font-semibold">{title}</h2>}
      {description && <p className="mt-1 text-[13px] leading-6 text-muted-foreground">{description}</p>}
      <div className={title || description ? "mt-3" : ""}>{children}</div>
    </section>
  );
}

export function SaveButton({ onClick, pending, disabled, label }) {
  const { t } = useLang();
  return (
    <button
      onClick={onClick}
      disabled={pending || disabled}
      className="inline-flex shrink-0 items-center gap-2 rounded-full bg-brand px-5 py-3 text-[15px] font-medium text-primary-foreground disabled:opacity-50"
    >
      {pending ? <Loader2 className="h-4 w-4 animate-spin" /> : <Save className="h-4 w-4" />}
      {label || t("common.save")}
    </button>
  );
}

export function SettingsHead({ title, subtitle, onSave, pending, canManage }) {
  const { t } = useLang();
  return (
    <div className="mb-3 flex items-start justify-between gap-3">
      <div className="min-w-0">
        <h1 className="font-heading text-[1.625rem] font-semibold">{title}</h1>
        {subtitle && <p className="mt-1 max-w-2xl text-[15px] leading-6 text-muted-foreground">{subtitle}</p>}
        {!canManage && (
          <p className="mt-2 inline-block rounded-lg bg-gold-soft px-2 py-1.5 text-[15px] text-gold-ink">
            {t("set.read_only_note")}
          </p>
        )}
      </div>
      {onSave && <SaveButton onClick={onSave} pending={pending} disabled={!canManage} />}
    </div>
  );
}
