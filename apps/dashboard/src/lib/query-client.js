import { QueryClient } from "@tanstack/react-query";

// One client for the page lifetime (client-only SPA; created once in src/main.jsx).
export const createQueryClient = () =>
  new QueryClient({
    defaultOptions: {
      queries: { staleTime: 30_000, refetchOnWindowFocus: false },
    },
  });
