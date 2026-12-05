import { Lock, Mail, User, UserPlus } from "lucide-react";
import { useEffect, useState } from "react";
import { AuthLayout } from "@/components/auth/AuthLayout";
import { AuthError, AuthLink, SubmitButton } from "@/components/auth/parts";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { authApi, acceptInvitation, lookupInvitation } from "@/lib/api";
import { safeReturnTo } from "@/lib/authReturnTo";
import { useLang } from "@/lib/i18n";

// The /register page: register → signed in immediately. The old platform
// flow (email OTP → verifyOtp → access-request approval, MFA) is gone:
// the backend registers directly (see the removal doc §5).
//
// Invitation mode: /register?invite=<token> accepts a staff invitation
// instead of creating a new clinic. The token fixes the email, the
// clinic and the role (the lookup call shows them before the invitee
// sets a password); accepting signs the invitee in as a member of that
// clinic. An expired or already-used token shows an error and the
// invitee has to ask the clinic owner for a new invitation.
export function RegisterPage() {
  const { t } = useLang();
  const returnTo = safeReturnTo();
  // بعد إنشاء الحساب نروّح للوحة العيادة، إلا لو في وجهة محددة جاية مع الرابط.
  const destination = returnTo === "/" ? "/dashboard" : returnTo;
  const [email, setEmail] = useState("");
  const [fullName, setFullName] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [inviteToken] = useState(() => {
    try {
      return new URLSearchParams(window.location.search).get("invite") || "";
    } catch {
      return "";
    }
  });
  const [inviteInfo, setInviteInfo] = useState(null);
  const [inviteChecked, setInviteChecked] = useState(!inviteToken);

  useEffect(() => {
    if (!inviteToken) return;
    let cancelled = false;
    lookupInvitation(inviteToken)
      .then((info) => {
        if (!cancelled) {
          setInviteInfo(info);
          setEmail(info.email || "");
          setInviteChecked(true);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setError(err?.message || t("auth.invite_invalid"));
          setInviteChecked(true);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [inviteToken]);

  async function register(e) {
    e.preventDefault();
    setError("");
    if (password !== confirm) {
      setError(t("auth.password_mismatch"));
      return;
    }
    setBusy(true);
    try {
      if (inviteToken) {
        await acceptInvitation({
          data: { token: inviteToken, password, fullName: fullName.trim() || undefined },
        });
      } else {
        await authApi.register(email, password);
      }
      window.location.href = destination;
    } catch (err) {
      setError(err.message || t("auth.create_failed"));
      setBusy(false);
    }
  }

  const inviteMode = !!inviteToken;
  const title = inviteMode ? t("auth.invite_title") : t("auth.register_title");
  const subtitle = inviteMode
    ? inviteInfo
      ? t("auth.invite_subtitle", { clinic: inviteInfo.clinic_name || "", role: inviteInfo.staff_role })
      : t("auth.invite_checking")
    : t("auth.register_subtitle");

  return (
    <AuthLayout icon={UserPlus} title={title} subtitle={subtitle}>
      <AuthError>{error}</AuthError>
      <form onSubmit={register} className="space-y-4">
        <div className="space-y-2">
          <Label htmlFor="register-email">{t("auth.email")}</Label>
          <div className="relative">
            <Mail className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
            <Input
              id="register-email"
              type="email"
              autoComplete="email"
              autoFocus={!inviteMode}
              placeholder="you@example.com"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              className="h-12 pl-10"
              disabled={busy || inviteMode}
              required
            />
          </div>
        </div>
        {inviteMode && (
          <div className="space-y-2">
            <Label htmlFor="register-fullname">{t("auth.full_name")}</Label>
            <div className="relative">
              <User className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
              <Input
                id="register-fullname"
                type="text"
                autoComplete="name"
                placeholder={t("auth.full_name_ph")}
                value={fullName}
                onChange={(e) => setFullName(e.target.value)}
                className="h-12 pl-10"
                disabled={busy || !inviteChecked}
              />
            </div>
          </div>
        )}
        <div className="space-y-2">
          <Label htmlFor="register-password">{t("auth.password")}</Label>
          <div className="relative">
            <Lock className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
            <Input id="register-password" type="password" autoComplete="new-password" placeholder="••••••••" value={password} onChange={(e) => setPassword(e.target.value)} className="h-12 pl-10" disabled={busy || (inviteMode && !inviteChecked)} required />
          </div>
        </div>
        <div className="space-y-2">
          <Label htmlFor="register-confirm">{t("auth.confirm_password")}</Label>
          <div className="relative">
            <Lock className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
            <Input id="register-confirm" type="password" autoComplete="new-password" placeholder="••••••••" value={confirm} onChange={(e) => setConfirm(e.target.value)} className="h-12 pl-10" disabled={busy || (inviteMode && !inviteChecked)} required />
          </div>
        </div>
        <SubmitButton busy={busy} busyLabel={t("auth.creating_account")}>
          {inviteMode ? t("auth.invite_accept_btn") : t("auth.create_account_btn")}
        </SubmitButton>
      </form>
      <p className="mt-6 text-center text-[15px] text-muted-foreground">
        {t("auth.have_account")}{" "}
        <AuthLink to="/login" returnTo={destination}>
          {t("auth.sign_in_link")}
        </AuthLink>
      </p>
    </AuthLayout>
  );
}
