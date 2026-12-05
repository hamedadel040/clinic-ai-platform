export default function PageHeader({ title, subtitle, actions }) {
  return (
    <div className="mb-3 flex flex-wrap items-end justify-between gap-3">
      <div>
        <h1 className="font-heading text-[1.75rem] font-semibold sm:text-[1.625rem]">{title}</h1>
        {subtitle && <p className="mt-0.5 max-w-3xl text-[15px] leading-6 text-muted-foreground">{subtitle}</p>}
      </div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </div>
  );
}