import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider } from "@tanstack/react-router";
import { getRouter } from "./router";
import { createQueryClient } from "./lib/query-client";
import "./index.css";

// Client-only entry: no SSR, no Worker. The router is created once for the
// page lifetime; the QueryClient lives in the same module scope.
const queryClient = createQueryClient();
const router = getRouter(queryClient);

createRoot(document.getElementById("root")).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>
  </StrictMode>,
);
