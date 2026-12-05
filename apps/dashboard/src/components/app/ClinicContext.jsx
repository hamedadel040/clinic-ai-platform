import { createContext, useContext, useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useServerFn } from "@tanstack/react-start";
import { getSessionContext } from "@/lib/server/clinic";

const ClinicContext = createContext(null);

export function ClinicProvider({ children }) {
  const fetchSession = useServerFn(getSessionContext);
  const { data, isLoading, refetch } = useQuery({
    queryKey: ["session"],
    queryFn: () => fetchSession({ data: {} }),
    staleTime: 30_000,
  });

  const [clinicId, setClinicId] = useState(null);

  useEffect(() => {
    const list = data?.clinics || [];
    if (!list.length) return;
    if (clinicId && list.some((c) => c.id === clinicId)) return;
    const saved = typeof window !== "undefined" ? window.localStorage.getItem("clinic_id") : null;
    const pick = list.find((c) => c.id === saved) || list[0];
    setClinicId(pick.id);
  }, [data, clinicId]);

  const selectClinic = (id) => {
    setClinicId(id);
    if (typeof window !== "undefined") window.localStorage.setItem("clinic_id", id);
  };

  const clinics = data?.clinics || [];
  const clinic = clinics.find((c) => c.id === clinicId) || clinics[0] || null;

  const value = useMemo(
    () => ({
      user: data?.user || null,
      isAdmin: !!data?.isAdmin,
      canManage: !!data?.canManage,
      clinics,
      clinic,
      setClinicId: selectClinic,
      refetch,
      isLoading,
    }),
    [data, clinics, clinic, isLoading, refetch],
  );

  return <ClinicContext.Provider value={value}>{children}</ClinicContext.Provider>;
}

export function useClinic() {
  const ctx = useContext(ClinicContext);
  if (!ctx) throw new Error("useClinic must be used inside ClinicProvider");
  return ctx;
}