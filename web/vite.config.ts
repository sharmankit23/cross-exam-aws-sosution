// The screen calls /api/... only. In development Vite forwards /api to the API (default
// http://localhost:8000, started with `.\run.ps1 up`); in Docker, app/ui/server.py does the same.
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const api = process.env.API_URL ?? "http://localhost:8000";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/api": { target: api, changeOrigin: true, rewrite: (p) => p.replace(/^\/api/, "") },
    },
  },
});
