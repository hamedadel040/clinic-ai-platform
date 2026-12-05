import { Lock, Mail, UserPlus } from "lucide-react";
import { useState } from "react";
import { AuthLayout } from "@/components/auth/AuthLayout";
import { AuthError, AuthLink, SubmitButton } from "@/components/auth/parts";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { authApi } from "@/lib/api";
import { safeReturnTo } from "@/lib/authReturnTo";

// The /register page: register → signed in immediately. The old platform
// flow (email OTP → verifyOtp → access-request approval, MFA) is gone:
// the backend registers directly (see the removal doc §5).
export function RegisterPage() {
  const returnTo = safeReturnTo();
  // بعد إنشاء الحساب نروّح للوحة العيادة، إلا لو في وجهة محددة جاية مع الرابط.
  const destination = returnTo === "/" ? "/dashboard" : returnTo;
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function register(e) {
    e.preventDefault();
    setError("");
    if (password !== confirm) {
      setError("كلمتا المرور غير متطابقتين");
      return;
    }
    setBusy(true);
    try {
      await authApi.register(email, password);
      window.location.href = destination;
    } catch (err) {
      setError(err.message || "تعذّر إنشاء الحساب");
      setBusy(false);
    }
  }

  return (
    <AuthLayout icon={UserPlus} title="أنشئ حسابك" subtitle="سجّل عيادتك في استقبال">
      <AuthError>{error}</AuthError>
      <form onSubmit={register} className="space-y-4">
        <div className="space-y-2">
          <Label htmlFor="register-email">البريد الإلكتروني</Label>
          <div className="relative">
            <Mail className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
            <Input id="register-email" type="email" autoComplete="email" autoFocus placeholder="you@example.com" value={email} onChange={(e) => setEmail(e.target.value)} className="h-12 pl-10" disabled={busy} required />
          </div>
        </div>
        <div className="space-y-2">
          <Label htmlFor="register-password">كلمة المرور</Label>
          <div className="relative">
            <Lock className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
            <Input id="register-password" type="password" autoComplete="new-password" placeholder="••••••••" value={password} onChange={(e) => setPassword(e.target.value)} className="h-12 pl-10" disabled={busy} required />
          </div>
        </div>
        <div className="space-y-2">
          <Label htmlFor="register-confirm">تأكيد كلمة المرور</Label>
          <div className="relative">
            <Lock className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
            <Input id="register-confirm" type="password" autoComplete="new-password" placeholder="••••••••" value={confirm} onChange={(e) => setConfirm(e.target.value)} className="h-12 pl-10" disabled={busy} required />
          </div>
        </div>
        <SubmitButton busy={busy} busyLabel="جاري إنشاء الحساب...">
          إنشاء الحساب
        </SubmitButton>
      </form>
      <p className="mt-6 text-center text-sm text-muted-foreground">
        عندك حساب بالفعل؟{" "}
        <AuthLink to="/login" returnTo={destination}>
          سجّل الدخول
        </AuthLink>
      </p>
    </AuthLayout>
  );
}
