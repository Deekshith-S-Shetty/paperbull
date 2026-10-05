/// <reference types="vitest/config" />
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  // The e2e webServer points this at its own isolated API (see
  // playwright.config.ts); the default keeps the ordinary dev experience
  // unchanged.
  server: { port: 5173, proxy: { "/api": process.env.PAPERBULL_API_ORIGIN ?? "http://localhost:8000" } },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    include: ["src/**/*.test.{ts,tsx}"],
  },
});
