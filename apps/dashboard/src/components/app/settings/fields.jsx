import { Loader2, Save } from "lucide-react";
import { useLang } from "@/lib/i18n";

export const inputClass =
  "h-11 w-full rounded-xl border border-input bg-card px-3.5 text-[14px] outline-none transition-all placeholder:text-muted-foreground/60 hover:border-brand/35 focus:border-brand/60 focus:ring-4 focus:ring-brand/10";

export function Field({ label, hint, children }) {
  return (
    <label className="block">
      <span className="mb-1.5 block text-[13px] font-medium text-foreground/85">{label}</span>
      {children}
      {hint ? <span className="mt-1.5 block text-[13px] leading-6 text-muted-foreground">{hint}</span> : null}
    </label>
  );
}

export function SectionCard({ title, description, children, className = "" }) {
  return (
    <section className={`surface p-5 sm:p-6 ${className}`}>
      {title && <h2 className="font-heading text-[17px] font-semibold">{title}</h2>}
      {description && <p className="mt-1 text-[13px] leading-6 text-muted-foreground">{description}</p>}
      <div className={title || description ? "mt-4" : ""}>{children}</div>
    </section>
  );
}

export function SaveButton({ onClick, pending, disabled, label }) {
  const { t } = useLang();
  return (
    <button
      onClick={onClick}
      disabled={pending || disabled}
      className="btn-primary h-11 shrink-0 px-5"
    >
      {pending ? <Loader2 className="h-4 w-4 animate-spin" /> : <Save className="h-4 w-4" />}
      {label || t("common.save")}
    </button>
  );
}

export function SettingsHead({ title, subtitle, onSave, pending, canManage }) {
  const { t } = useLang();
  return (
    <div className="mb-6 flex items-start justify-between gap-4">
      <div className="min-w-0">
        <h1 className="font-heading text-[26px] font-semibold leading-snug">{title}</h1>
        {subtitle && <p className="mt-1 max-w-2xl text-[14px] leading-6 text-muted-foreground">{subtitle}</p>}
        {!canManage && (
          <p className="mt-3 inline-block rounded-xl bg-gold-soft px-3 py-2 text-[13px] font-medium text-gold-ink">
            {t("set.read_only_note")}
          </p>
        )}
      </div>
      {onSave && <SaveButton onClick={onSave} pending={pending} disabled={!canManage} />}
    </div>
  );
}
