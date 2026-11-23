import { fileURLToPath, URL } from "node:url";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": fileURLToPath(new URL("./src", import.meta.url)),
    },
  },
  server: {
    port: Number(process.env.WEATHER_UI_PORT || 5174),
    strictPort: true,
    proxy: {
      "/healthz": {
        target: process.env.WEATHER_API_PROXY || "http://127.0.0.1:8080",
        changeOrigin: true,
      },
      "/v1": {
        target: process.env.WEATHER_API_PROXY || "http://127.0.0.1:8080",
        changeOrigin: true,
      },
      "/metrics": {
        target: process.env.WEATHER_API_PROXY || "http://127.0.0.1:8080",
        changeOrigin: true,
      },
    },
  },
});
