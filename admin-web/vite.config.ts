import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// In development the API runs separately (Docker: http://127.0.0.1:8010).
// In production nginx serves this app and proxies /api to the backend (same origin).
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/api": { target: process.env.API_PROXY_TARGET ?? "http://127.0.0.1:8010", changeOrigin: true },
    },
  },
});
