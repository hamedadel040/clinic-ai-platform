import { Link } from "@tanstack/react-router";
import { AlertTriangle, Lock } from "lucide-react";
import { useState } from "react";
import { authApi } from "@/lib/api";
import { AuthLayout } from "@/components/auth/AuthLayout";
import { AuthError, SubmitButton } from "@/components/auth/parts";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useLang } from "@/lib/i18n";

// The /reset-password page; the reset email links here with ?token=.
export function ResetPasswordPage() {
  const { t } = useLang();
  // Read raw: the router's search parser would turn an all-digit token into a number.
  const token = new URLSearchParams(window.location.search).get("token");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(e) {
    e.preventDefault();
    setError("");
    if (password !== confirm) {
      setError(t("auth.password_mismatch"));
      return;
    }
    setBusy(true);
    try {
      await authApi.resetPassword({ token, newPassword: password });
      window.location.href = "/login";
    } catch (err) {
      setError(err.message || t("auth.reset_failed"));
      setBusy(false);
    }
  }

  if (!token) {
    return (
      <AuthLayout
        icon={AlertTriangle}
        title={t("auth.invalid_link_title")}
        subtitle={t("auth.invalid_link_subtitle")}
        footer={
          <Link to="/forgot-password" className="font-medium text-primary hover:underline">
            {t("auth.request_new_link")}
          </Link>
        }
      >
        <p className="text-center text-[15px] text-foreground">{t("auth.invalid_link_body")}</p>
      </AuthLayout>
    );
  }
  return (
    <AuthLayout icon={Lock} title={t("auth.new_password_title")} subtitle={t("auth.new_password_subtitle")}>
      <AuthError>{error}</AuthError>
      <form onSubmit={submit} className="space-y-4">
        <div className="space-y-2">
          <Label htmlFor="reset-password">{t("auth.new_password")}</Label>
          <div className="relative">
            <Lock className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
            <Input id="reset-password" type="password" autoComplete="new-password" autoFocus placeholder="••••••••" value={password} onChange={(e) => setPassword(e.target.value)} className="h-12 pl-10" required />
          </div>
        </div>
        <div className="space-y-2">
          <Label htmlFor="reset-confirm">{t("auth.confirm_password")}</Label>
          <div className="relative">
            <Lock className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
            <Input id="reset-confirm" type="password" autoComplete="new-password" placeholder="••••••••" value={confirm} onChange={(e) => setConfirm(e.target.value)} className="h-12 pl-10" required />
          </div>
        </div>
        <SubmitButton busy={busy} busyLabel={t("auth.resetting")}>
          {t("auth.reset_password_btn")}
        </SubmitButton>
      </form>
    </AuthLayout>
  );
}
