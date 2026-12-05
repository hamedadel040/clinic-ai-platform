export default function StatCard({ label, value, hint, tone = "default" }) {
  const tones = {
    default: "bg-card",
    brand: "bg-brand text-primary-foreground",
    gold: "bg-gold-soft",
  };
  const muted = tone === "brand" ? "text-primary-foreground/70" : "text-muted-foreground";
  return (
    <div className={`rounded-2xl border border-border px-3 py-3 ${tones[tone]}`}>
      <div className={`text-[15px] ${muted}`}>{label}</div>
      <div className="font-heading text-[1.625rem] font-semibold leading-tight">{value}</div>
      {hint && <div className={`text-[13px] leading-6 ${muted}`}>{hint}</div>}
    </div>
  );
}