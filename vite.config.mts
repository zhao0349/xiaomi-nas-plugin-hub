import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import path from "node:path";
import fs from "node:fs";

process.env.NODE_ENV = "production";

export default defineConfig({
  mode: "production",
  root: path.resolve(__dirname, "frontend"),
  base: "./",
  plugins: [
    react(),
    {
      name: "strip-trailing-whitespace",
      closeBundle() {
        const outDir = path.resolve(__dirname, "hub/web");
        for (const rel of ["assets/hub-store.js", "styles.css"]) {
          const file = path.join(outDir, rel);
          if (fs.existsSync(file)) {
            const cleaned = fs.readFileSync(file, "utf8").split("\n").map(l => l.replace(/[ \t\r]+$/, "")).join("\n");
            fs.writeFileSync(file, cleaned);
          }
        }
      },
    },
  ],
  build: {
    target: "es2020",
    outDir: path.resolve(__dirname, "hub/web"),
    emptyOutDir: false,
    cssCodeSplit: false,
    cssMinify: false,
    minify: "esbuild",
    rollupOptions: {
      input: path.resolve(__dirname, "frontend/src/main.tsx"),
      output: {
        entryFileNames: "assets/hub-store.js",
        chunkFileNames: "assets/[name].js",
        assetFileNames: (assetInfo) => {
          if (assetInfo.name && assetInfo.name.endsWith(".css")) {
            return "styles.css";
          }
          return "assets/[name][extname]";
        },
      },
    },
  },
});
