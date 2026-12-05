import { queryOptions, useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, useContext, useMemo } from "react";
import { authApi, clearToken, getToken } from "@/lib/api";
import { tStatic } from "@/lib/i18n";
import { currentUrl } from "@/lib/authReturnTo";

// Replaces the old platform's AuthContext. Same useAuth() shape:
// { user, isAuthenticated, isLoadingAuth, authError, refresh, logout,
//   navigateToLogin }. Session is resolved once per page load via
// GET /api/auth/me and cached in the router's QueryClient; an anonymous
// visitor (no token, or a 401/403) is { user: null, error: null }.
// Anything else (outage, 429, 503) rejects instead, so it is never cached
// as "signed out" and the next read asks again.
export const authQuery = queryOptions({
  queryKey: ["auth", "me"],
  queryFn: async () => {
    // No token means no session; /me could only answer 401.
    if (!getToken()) return { user: null, error: null };
    try {
      const result = await authApi.me();
      return { user: result?.user ?? result ?? null, error: null };
    } catch (err) {
      if (err?.status === 401 || err?.status === 403) return { user: null, error: null };
      throw err;
    }
  },
  staleTime: Infinity,
  retry: false,
});

const AuthContext = createContext(null);

export function AuthProvider({ children }) {
  const queryClient = useQueryClient();
  const { data, error, isPending } = useQuery(authQuery);

  const value = useMemo(
    () => ({
      user: data?.user ?? null,
      isAuthenticated: !!data?.user,
      isLoadingAuth: isPending,
      authError: data?.error ?? (error ? { type: "unknown", message: error.message ?? tStatic("err.session_failed") } : null),
      refresh: () => queryClient.fetchQuery({ ...authQuery, staleTime: 0 }),
      logout: () => {
        // Revoke server-side too (bumps auth_version); the local token is
        // cleared regardless, so a failed call still signs out.
        void authApi.logout();
        clearToken();
        queryClient.setQueryData(authQuery.queryKey, { user: null, error: null });
        window.location.href = "/login";
      },
      // Full-page sign-in: /login with the current page as the way back.
      navigateToLogin: () => {
        window.location.href = `/login?returnTo=${encodeURIComponent(currentUrl())}`;
      },
    }),
    [data, error, isPending, queryClient],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used within <AuthProvider>");
  return ctx;
}
