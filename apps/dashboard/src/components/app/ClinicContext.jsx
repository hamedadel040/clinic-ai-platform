import { createContext, useContext, useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { getSessionContext } from "@/lib/api";

const ClinicContext = createContext(null);

// Single-clinic dashboard: the backend session carries the one clinic
// this account belongs to (GET /api/session -> {user, isAdmin, canManage,
// clinics}). There is no clinic switcher, no platform view, no
// multi-clinic management — `clinic` is always the first (only) clinic.
export function ClinicProvider({ children }) {
  const fetchSession = getSessionContext;
  const { data, isLoading, refetch } = useQuery({
    queryKey: ["session"],
    queryFn: () => fetchSession({ data: {} }),
    staleTime: 30_000,
  });

  const clinic = data?.clinics?.[0] || null;

  const value = useMemo(
    () => ({
      user: data?.user || null,
      isAdmin: !!data?.isAdmin,
      canManage: !!data?.canManage,
      clinic,
      refetch,
      isLoading,
    }),
    [data, clinic, isLoading, refetch],
  );

  return <ClinicContext.Provider value={value}>{children}</ClinicContext.Provider>;
}

export function useClinic() {
  const ctx = useContext(ClinicContext);
  if (!ctx) throw new Error("useClinic must be used inside ClinicProvider");
  return ctx;
}
