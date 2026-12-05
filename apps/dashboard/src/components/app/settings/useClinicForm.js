import { useEffect, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { useServerFn } from "@tanstack/react-start";
import { toast } from "sonner";
import { useClinic } from "@/components/app/ClinicContext";
import { updateClinic } from "@/lib/server/clinic";

export default function useClinicForm() {
  const { clinic, canManage, refetch } = useClinic();
  const saveFn = useServerFn(updateClinic);
  const [form, setForm] = useState(null);

  useEffect(() => {
    if (clinic) setForm({ ...clinic });
  }, [clinic?.id, clinic?.updated_date]);

  const mutation = useMutation({
    mutationFn: (patch) => saveFn({ data: { clinicId: clinic.id, patch } }),
    onSuccess: async () => {
      await refetch();
      toast.success("تم حفظ الإعدادات");
    },
    onError: (e) => toast.error(e?.message || "تعذّر الحفظ"),
  });

  const set = (key, value) => setForm((prev) => ({ ...prev, [key]: value }));

  return {
    form,
    set,
    canManage,
    saving: mutation.isPending,
    save: (patch) => mutation.mutate(patch),
  };
}