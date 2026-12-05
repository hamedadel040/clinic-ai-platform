import { createFileRoute } from "@tanstack/react-router";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useServerFn } from "@tanstack/react-start";
import { toast } from "sonner";
import { Loader2, UserPlus, Users } from "lucide-react";
import { useClinic } from "@/components/app/ClinicContext";
import { assignStaff, listStaff } from "@/lib/server/clinic";
import { Field, SectionCard, SettingsHead, inputClass } from "@/components/app/settings/fields";

export const Route = createFileRoute("/_authed/settings/team")({
  component: TeamSettings,
});

function TeamSettings() {
  const { isAdmin, clinics, clinic } = useClinic();
  const fetchStaff = useServerFn(listStaff);
  const assign = useServerFn(assignStaff);
  const qc = useQueryClient();

  const [staff, setStaff] = useState({
    email: "",
    clinicId: clinic?.id || "",
    staffRole: "manager",
  });

  const staffList = useQuery({
    queryKey: ["staff"],
    queryFn: () => fetchStaff({ data: {} }),
    enabled: isAdmin,
  });

  const mutation = useMutation({
    mutationFn: () => assign({ data: staff }),
    onSuccess: (res) => {
      if (res.ok === false) return toast.error(res.message);
      toast.success("تم ربط الموظف بالعيادة");
      setStaff({ ...staff, email: "" });
      qc.invalidateQueries({ queryKey: ["staff"] });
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
        subtitle="ربط الموظفين بالعيادات — الموظف لازم يكون مسجّل في المنصة الأول."
      />

      <div className="grid gap-3 lg:grid-cols-2">
        <SectionCard title="ربط موظف بعيادة">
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
            <div className="grid grid-cols-2 gap-3">
              <Field label="العيادة">
                <select
                  className={inputClass}
                  value={staff.clinicId}
                  onChange={(e) => setStaff({ ...staff, clinicId: e.target.value })}
                >
                  <option value="">اختار العيادة</option>
                  {clinics.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.name}
                    </option>
                  ))}
                </select>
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
            </div>
            <button
              onClick={() => staff.email.trim() && staff.clinicId && mutation.mutate()}
              disabled={mutation.isPending || !staff.email.trim() || !staff.clinicId}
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
                  {s.staff_role === "manager" ? "مدير عيادة" : "استقبال"} ·{" "}
                  {clinics.find((c) => c.id === s.clinic_id)?.name || "—"}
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