import { createContext, useContext, useEffect, useState } from "react";

const DICT = {
  ar: {
    brand: "استقبال",
    "nav.overview": "نظرة عامة",
    "nav.inbox": "الإنبوكس",
    "nav.appointments": "المواعيد",
    "nav.simulator": "المحاكي",
    "nav.reports": "التقارير",
    "nav.settings": "الإعدادات",
    logout: "تسجيل الخروج",
    lang_switch: "English",
    account: "الحساب",
    collapse: "طي القائمة",
    expand: "توسيع القائمة",
    no_clinic_title: "حسابك لسه مش مربوط بعيادة",
    no_clinic_as: "داخل بحساب:",
    no_clinic_help: "تأكد إنك داخل بحساب العيادة الصح، أو تواصل معنا عشان نربط حسابك بعيادتك.",
    "settings.back": "رجوع للوحة",
    "auth.title": "تسجيل الدخول",
    "auth.subtitle": "ادخل على لوحة عيادتك",
    "auth.email": "البريد الإلكتروني",
    "auth.password": "كلمة المرور",
    "auth.forgot": "نسيت كلمة المرور؟",
    "auth.signin": "دخول",
    "auth.signing_in": "جاري الدخول...",
    "auth.no_account": "ما عندك حساب؟",
    "auth.create_account": "أنشئ حساب",
    "auth.bad_credentials": "البريد الإلكتروني أو كلمة المرور غير صحيحة",
    "dash.title": "نظرة عامة",
    "dash.subtitle": "حالة الموظف الذكي الآن: المحادثات، المواعيد، والحدود المفروضة على الردود.",
    "dash.try_chat": "جرّب محادثة",
    "dash.run_jobs": "تشغيل المهام المستحقة",
    "dash.jobs_done": "اتنفذت {done} مهمة",
    "dash.jobs_failed": " · فشل {failed}",
    "dash.jobs_error": "تعذّر تشغيل المهام",
    "dash.stat_conversations": "المحادثات",
    "dash.stat_messages": "{n} رسالة",
    "dash.stat_confirmed": "حجوزات مؤكدة",
    "dash.stat_from_bot": "{n} من البوت",
    "dash.stat_handoffs": "محوّلة لموظف",
    "dash.stat_spend": "مصروف اليوم",
    "dash.stat_of_budget": "من حد ${budget}",
    "dash.today": "مواعيد اليوم",
    "dash.all_appointments": "كل المواعيد",
    "dash.loading": "جاري التحميل…",
    "dash.empty_day": "مفيش مواعيد في {date}. جرّب تحجز من المحاكي.",
    "dash.service": "خدمة",
    "dash.doctor": "الطبيب",
    "dash.clinic_status": "حالة العيادة",
    "dash.status_active": "نشطة — البوت بيرد",
    "dash.status_paused": "موقوفة — البوت متوقف مؤقتًا",
    "dash.open_settings": "فتح الإعدادات",
    "dash.limits": "الحدود والسياسات",
    "dash.llm_spend": "مصروف الـ LLM اليوم",
    "dash.bot_limit": "حد رسايل البوت / محادثة",
    "dash.timezone": "توقيت العيادة",
    "dash.retention": "مدة الاحتفاظ بالرسايل",
    "dash.days": "{n} يوم",
    "dash.manage_only": "تعديل الإعدادات متاح لمدير العيادة فقط.",
  },
  en: {
    brand: "Istiqbal",
    "nav.overview": "Overview",
    "nav.inbox": "Inbox",
    "nav.appointments": "Appointments",
    "nav.simulator": "Simulator",
    "nav.reports": "Reports",
    "nav.settings": "Settings",
    logout: "Sign out",
    lang_switch: "العربية",
    account: "Account",
    collapse: "Collapse sidebar",
    expand: "Expand sidebar",
    no_clinic_title: "Your account isn't linked to a clinic yet",
    no_clinic_as: "Signed in as:",
    no_clinic_help: "Make sure you're signed in with your clinic account, or contact us to link your account to your clinic.",
    "settings.back": "Back to dashboard",
    "auth.title": "Sign in",
    "auth.subtitle": "Sign in to your clinic dashboard",
    "auth.email": "Email",
    "auth.password": "Password",
    "auth.forgot": "Forgot password?",
    "auth.signin": "Sign in",
    "auth.signing_in": "Signing in…",
    "auth.no_account": "Don't have an account?",
    "auth.create_account": "Create one",
    "auth.bad_credentials": "Incorrect email or password",
    "dash.title": "Overview",
    "dash.subtitle": "Your agent right now: conversations, appointments, and the limits on its replies.",
    "dash.try_chat": "Try a chat",
    "dash.run_jobs": "Run due jobs",
    "dash.jobs_done": "{done} jobs completed",
    "dash.jobs_failed": " · {failed} failed",
    "dash.jobs_error": "Couldn't run the jobs",
    "dash.stat_conversations": "Conversations",
    "dash.stat_messages": "{n} messages",
    "dash.stat_confirmed": "Confirmed bookings",
    "dash.stat_from_bot": "{n} by the bot",
    "dash.stat_handoffs": "Handed off",
    "dash.stat_spend": "Spend today",
    "dash.stat_of_budget": "of ${budget} cap",
    "dash.today": "Today's appointments",
    "dash.all_appointments": "All appointments",
    "dash.loading": "Loading…",
    "dash.empty_day": "No appointments on {date}. Try booking from the simulator.",
    "dash.service": "Service",
    "dash.doctor": "Doctor",
    "dash.clinic_status": "Clinic status",
    "dash.status_active": "Active — the bot is answering",
    "dash.status_paused": "Paused — the bot is stopped for now",
    "dash.open_settings": "Open settings",
    "dash.limits": "Limits & policies",
    "dash.llm_spend": "LLM spend today",
    "dash.bot_limit": "Bot messages per conversation",
    "dash.timezone": "Clinic timezone",
    "dash.retention": "Message retention",
    "dash.days": "{n} days",
    "dash.manage_only": "Only the clinic manager can change settings.",
  },
};

const LanguageContext = createContext(null);

export function LanguageProvider({ children }) {
  const [lang, setLang] = useState("ar");

  useEffect(() => {
    const saved = window.localStorage.getItem("lang");
    if (saved === "ar" || saved === "en") setLang(saved);
  }, []);

  useEffect(() => {
    document.documentElement.lang = lang;
    document.documentElement.dir = lang === "ar" ? "rtl" : "ltr";
  }, [lang]);

  const change = (next) => {
    setLang(next);
    window.localStorage.setItem("lang", next);
  };

  const t = (key, vars) => {
    let text = DICT[lang]?.[key] ?? DICT.ar[key] ?? key;
    if (vars) {
      for (const [k, v] of Object.entries(vars)) text = text.split(`{${k}}`).join(String(v));
    }
    return text;
  };

  return (
    <LanguageContext.Provider value={{ lang, dir: lang === "ar" ? "rtl" : "ltr", setLang: change, t }}>
      {children}
    </LanguageContext.Provider>
  );
}

export function useLang() {
  const ctx = useContext(LanguageContext);
  if (!ctx) throw new Error("useLang must be used inside LanguageProvider");
  return ctx;
}