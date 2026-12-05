import { useEffect, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { toast } from "sonner";
import { useClinic } from "@/components/app/ClinicContext";
import { updateClinic } from "@/lib/api";
import { useLang } from "@/lib/i18n";

export default function useClinicForm() {
  const { clinic, canManage, refetch } = useClinic();
  const { t } = useLang();
  const saveFn = updateClinic;
  const [form, setForm] = useState(null);

  useEffect(() => {
    if (clinic) setForm({ ...clinic });
  }, [clinic?.id, clinic?.updated_at]);

  const mutation = useMutation({
    mutationFn: (patch) => saveFn({ data: { clinicId: clinic.id, patch } }),
    onSuccess: async () => {
      await refetch();
      toast.success(t("toast.settings_saved"));
    },
    onError: (e) => toast.error(e?.message || t("toast.save_failed")),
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