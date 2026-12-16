// KPI card: small label + icon tile, one big number, quiet hint.
// Tones: default (white surface), brand (deep emerald, the headline
// number), gold (soft amber for spend/limits).
export default function StatCard({ label, value, hint, tone = "default", icon: Icon }) {
  const tones = {
    default: "surface",
    brand: "rounded-[20px] border border-transparent bg-gradient-to-bl from-[hsl(168_72%_22%)] to-[hsl(176_68%_14%)] text-white shadow-[0_20px_40px_-20px_hsl(168_72%_20%/0.55)] dark:from-[hsl(168_45%_18%)] dark:to-[hsl(176_50%_11%)]",
    gold: "rounded-[20px] border border-gold/25 bg-gold-soft/70 dark:border-gold/20",
  };
  const muted = tone === "brand" ? "text-white/70" : "text-muted-foreground";
  const tile =
    tone === "brand"
      ? "bg-white/15 text-white"
      : tone === "gold"
        ? "bg-gold/15 text-gold-ink"
        : "bg-brand-soft text-brand";
  return (
    <div className={`group p-5 transition-transform duration-200 hover:-translate-y-0.5 ${tones[tone]}`}>
      <div className="flex items-start justify-between gap-3">
        <div className={`text-[13px] font-medium ${muted}`}>{label}</div>
        {Icon && (
          <span className={`grid h-9 w-9 shrink-0 place-items-center rounded-[10px] ${tile}`}>
            <Icon className="h-[18px] w-[18px]" />
          </span>
        )}
      </div>
      <div className="mt-2 font-heading text-[32px] font-semibold leading-none">{value}</div>
      {hint && <div className={`mt-2 text-[13px] leading-5 ${muted}`}>{hint}</div>}
    </div>
  );
}
