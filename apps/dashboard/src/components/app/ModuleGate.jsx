import { Lock } from "lucide-react";
import { Link } from "@tanstack/react-router";
import { MODULE_MAP } from "@/lib/catalog";

export default function ModuleGate({ moduleId, children }) {
  return children;
}

export function LockedModule({ moduleId }) {
  const manifest = MODULE_MAP[moduleId];
  return (
    <div className="rounded-2xl border border-dashed border-black/10 bg-white/60 p-10 text-center">
      <Lock className="mx-auto h-6 w-6 text-muted-foreground" />
      <h2 className="mt-3 font-heading text-base font-semibold">
        موديول «{manifest?.label || moduleId}» غير مفعّل
      </h2>
      <p className="mx-auto mt-2 max-w-md text-[13px] leading-7 text-muted-foreground">
        الموديول غير المفعّل مش بيتحمّل أصلًا — لا أدوات ولا برومبت. فعّله من صفحة الموديولات لو العميل دفع تمنه.
      </p>
      <Link
        to="/modules"
        className="mt-5 inline-flex rounded-full bg-brand px-5 py-2.5 text-sm text-primary-foreground"
      >
        إدارة الموديولات
      </Link>
    </div>
  );
}