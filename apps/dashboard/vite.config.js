import { fileURLToPath, URL } from "node:url";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// Plain Vite + React, client-side only. No SSR, no Worker, no platform
// plugins: `vite build` emits static files under dist/ that Vercel serves.
// The `@` alias used to come from the old platform plugin; it is explicit now.
export default defineConfig({
  resolve: {
    alias: {
      "@": fileURLToPath(new URL("./src", import.meta.url)),
    },
  },
  plugins: [react()],
});
