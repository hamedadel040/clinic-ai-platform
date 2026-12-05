import { Lock, LogIn, Mail } from "lucide-react";
import { useState } from "react";
import { AuthLayout } from "@/components/auth/AuthLayout";
import { AuthError, AuthLink, SubmitButton } from "@/components/auth/parts";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { authApi } from "@/lib/api";
import { safeReturnTo } from "@/lib/authReturnTo";
import { useLang } from "@/lib/i18n";

// The /login page. ?returnTo= is where the visitor goes after signing in —
// the login gate sends people here with it.
// No MFA and no Google sign-in: the backend has no endpoints for either
// (see the removal doc §5).
export function LoginPage() {
  const { lang, setLang, t } = useLang();
  const returnTo = safeReturnTo();
  // هذا التطبيق منطقة العمل الوحيدة فيه هي لوحة العيادة، فالافتراضي بعد الدخول هو اللوحة.
  const destination = returnTo === "/" ? "/dashboard" : returnTo;
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(e) {
    e.preventDefault();
    setError("");
    setBusy(true);
    try {
      await authApi.login(email, password);
      // A hard redirect: the app re-initializes with the new session.
      window.location.href = destination;
    } catch (err) {
      setError(err.message || t("auth.bad_credentials"));
      setBusy(false);
    }
  }

  return (
    <AuthLayout icon={LogIn} title={t("auth.title")} subtitle={t("auth.subtitle")}>
      <AuthError>{error}</AuthError>
      <form onSubmit={submit} className="space-y-4">
        <div className="space-y-2">
          <Label htmlFor="login-email">{t("auth.email")}</Label>
          <div className="relative">
            <Mail className="absolute start-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
            <Input id="login-email" type="email" autoComplete="email" autoFocus placeholder="you@example.com" value={email} onChange={(e) => setEmail(e.target.value)} className="h-12 ps-10" required />
          </div>
        </div>
        <div className="space-y-2">
          <div className="flex items-center justify-between">
            <Label htmlFor="login-password">{t("auth.password")}</Label>
            <AuthLink to="/forgot-password" returnTo={destination} className="text-[13px] text-primary hover:underline">
              {t("auth.forgot")}
            </AuthLink>
          </div>
          <div className="relative">
            <Lock className="absolute start-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
            <Input id="login-password" type="password" autoComplete="current-password" placeholder="••••••••" value={password} onChange={(e) => setPassword(e.target.value)} className="h-12 ps-10" required />
          </div>
        </div>
        <SubmitButton busy={busy} busyLabel={t("auth.signing_in")}>
          {t("auth.signin")}
        </SubmitButton>
      </form>
      <p className="mt-6 text-center text-[15px] text-muted-foreground">
        {t("auth.no_account")}{" "}
        <AuthLink to="/register" returnTo={destination}>
          {t("auth.create_account")}
        </AuthLink>
      </p>
      <button
        type="button"
        onClick={() => setLang(lang === "ar" ? "en" : "ar")}
        className="mt-4 w-full text-center text-[13px] text-muted-foreground hover:underline"
      >
        {t("lang_switch")}
      </button>
    </AuthLayout>
  );
}
