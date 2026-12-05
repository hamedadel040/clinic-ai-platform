import { createFileRoute } from "@tanstack/react-router";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Loader2, UserPlus, Users } from "lucide-react";
import { useClinic } from "@/components/app/ClinicContext";
import { assignStaff, listStaff } from "@/lib/api";
import { Field, SectionCard, SettingsHead, inputClass } from "@/components/app/settings/fields";

export const Route = createFileRoute("/_authed/settings/team")({
  component: TeamSettings,
});

function TeamSettings() {
  const { isAdmin, clinic } = useClinic();
  const fetchStaff = listStaff;
  const assign = assignStaff;
  const qc = useQueryClient();

  const [staff, setStaff] = useState({
    email: "",
    staffRole: "manager",
  });

  const staffList = useQuery({
    queryKey: ["staff", clinic?.id],
    queryFn: () => fetchStaff({ data: { clinicId: clinic.id } }),
    enabled: isAdmin && !!clinic?.id,
  });

  const mutation = useMutation({
    mutationFn: () => assign({ data: { ...staff, clinicId: clinic.id } }),
    onSuccess: (res) => {
      if (res.ok === false) return toast.error(res.message);
      toast.success("تم ربط الموظف بالعيادة");
      setStaff({ email: "", staffRole: "manager" });
      qc.invalidateQueries({ queryKey: ["staff", clinic.id] });
    },
    onError: (e) => toast.error(e?.message || "تعذّر الربط"),
  });

  if (!isAdmin) {
    return (
      <div>
        <SettingsHead title="الفريق" subtitle="الموظفين المرتبطين بالعيادة." canManage={false} />
        <SectionCard>
          <div className="flex items-center gap-2 py-6 text-[12px] text-muted-foreground">
            <Users className="h-4 w-4" />
            ربط الموظفين من صلاحية مدير المنصة.
          </div>
        </SectionCard>
      </div>
    );
  }

  return (
    <div>
      <SettingsHead
        title="الفريق"
        subtitle={`ربط الموظفين بعيادة ${clinic?.name || ""} — الموظف لازم يكون مسجّل في المنصة الأول.`}
      />

      <div className="grid gap-4 lg:grid-cols-2">
        <SectionCard title="ربط موظف بالعيادة">
          <div className="space-y-3">
            <Field label="إيميل الموظف">
              <input
                className={inputClass}
                dir="ltr"
                placeholder="name@clinic.com"
                value={staff.email}
                onChange={(e) => setStaff({ ...staff, email: e.target.value })}
              />
            </Field>
            <Field label="الدور">
              <select
                className={inputClass}
                value={staff.staffRole}
                onChange={(e) => setStaff({ ...staff, staffRole: e.target.value })}
              >
                <option value="manager">مدير عيادة</option>
                <option value="reception">استقبال</option>
              </select>
            </Field>
            <button
              onClick={() => staff.email.trim() && mutation.mutate()}
              disabled={mutation.isPending || !staff.email.trim()}
              className="inline-flex items-center gap-2 rounded-full bg-brand px-4 py-2 text-[12.5px] text-primary-foreground disabled:opacity-50"
            >
              {mutation.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <UserPlus className="h-3.5 w-3.5" />}
              ربط
            </button>
          </div>
        </SectionCard>

        <SectionCard title="الموظفين المربوطين">
          <ul className="space-y-1.5">
            {(staffList.data || []).map((s) => (
              <li
                key={s.id}
                className="flex items-center justify-between gap-2 border-b border-black/5 pb-1.5 text-[11.5px] last:border-0"
              >
                <span className="truncate font-mono text-[10.5px]" dir="ltr">
                  {s.email}
                </span>
                <span className="shrink-0 text-muted-foreground">
                  {s.staff_role === "manager" ? "مدير عيادة" : "استقبال"}
                </span>
              </li>
            ))}
            {(staffList.data || []).length === 0 && (
              <li className="py-4 text-center text-[11.5px] text-muted-foreground">مفيش موظفين مربوطين بعد.</li>
            )}
          </ul>
        </SectionCard>
      </div>
    </div>
  );
}
