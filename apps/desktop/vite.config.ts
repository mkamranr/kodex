import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Dev: `kodex serve --port 8484` + `npm run dev`, then open http://localhost:1420/#token=<token from ~/.kodex/runtime.json>
export default defineConfig({
  plugins: [react()],
  clearScreen: false,
  server: {
    port: 1420,
    strictPort: true,
    proxy: { "/api": { target: "http://127.0.0.1:8484", changeOrigin: false } },
  },
  // No inlined data: assets: the runtime serves the UI under a strict CSP (default-src 'self').
  build: { target: "es2021", outDir: "dist", sourcemap: false, chunkSizeWarningLimit: 900, assetsInlineLimit: 0 },
  test: { environment: "node", include: ["src/**/*.test.ts"] },
} as any);
