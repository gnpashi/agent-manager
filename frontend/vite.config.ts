import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig(({ command }) => ({
  // Relative asset URLs so the same build works at "/" or under BASE_PATH
  // (the backend injects a matching <base href>).
  base: command === "build" ? "./" : "/",
  plugins: [react()],
  server: {
    proxy: {
      "/api": { target: "http://127.0.0.1:8000", ws: true },
    },
  },
}));
