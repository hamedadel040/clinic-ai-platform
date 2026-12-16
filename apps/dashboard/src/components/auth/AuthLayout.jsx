// Full-screen card shared by the auth pages; it sets its own color tokens so it stays readable under any theme.
export function AuthLayout({ icon: Icon, title, subtitle, footer, children }) {
  return (
    <div className="relative flex min-h-screen items-center justify-center overflow-hidden bg-background px-4 py-10 text-foreground">
      <div aria-hidden="true" className="pointer-events-none absolute inset-0 bg-[radial-gradient(720px_420px_at_85%_-10%,hsl(156_50%_85%/0.55),transparent),radial-gradient(640px_420px_at_0%_110%,hsl(168_45%_88%/0.5),transparent)] dark:bg-[radial-gradient(720px_420px_at_85%_-10%,hsl(168_50%_16%/0.6),transparent)]" />
      <div className="relative w-full max-w-md">
        <div className="mb-8 text-center">
          <div className="mb-5 inline-flex h-14 w-14 items-center justify-center rounded-[18px] bg-gradient-to-bl from-[hsl(156_55%_34%)] to-[hsl(174_65%_16%)] shadow-[0_20px_40px_-16px_hsl(168_72%_20%/0.6)]">
            <Icon className="h-7 w-7 text-primary-foreground" aria-hidden="true" />
          </div>
          <h1 className="font-heading text-[28px] font-semibold leading-snug">{title}</h1>
          {subtitle && <p className="mt-2 text-[14px] leading-6 text-muted-foreground">{subtitle}</p>}
        </div>
        <div className="surface p-8 text-card-foreground">{children}</div>
        {footer && <p className="mt-6 text-center text-[15px] text-muted-foreground">{footer}</p>}
      </div>
    </div>
  );
}
