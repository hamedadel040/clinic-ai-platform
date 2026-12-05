export default function StatCard({ label, value, hint, tone = "default" }) {
  const tones = {
    default: "bg-white",
    brand: "bg-brand text-primary-foreground",
    gold: "bg-gold-soft",
  };
  const muted = tone === "brand" ? "text-white/70" : "text-muted-foreground";
  return (
    <div className={`rounded-2xl border border-black/5 px-3.5 py-3 shadow-lift ${tones[tone]}`}>
      <div className={`text-[12.5px] ${muted}`}>{label}</div>
      <div className="font-heading text-[1.7rem] font-semibold leading-tight tracking-tight">{value}</div>
      {hint && <div className={`text-[12px] leading-5 ${muted}`}>{hint}</div>}
    </div>
  );
}