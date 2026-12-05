import { createRouter } from "@tanstack/react-router";
import { routeTree } from "./routeTree";
import { DefaultCatchBoundary } from "@/components/DefaultCatchBoundary";
import { NotFound } from "@/components/NotFound";

// Client-only router: no SSR, no TanStack Start, no ssr-query integration.
// The QueryClient is created once in src/main.jsx and passed in as context.
export function getRouter(queryClient) {
  return createRouter({
    routeTree,
    context: { queryClient },
    defaultPreload: "intent",
    defaultPreloadStaleTime: 0,
    defaultErrorComponent: DefaultCatchBoundary,
    defaultNotFoundComponent: () => <NotFound />,
    scrollRestoration: true,
  });
}
