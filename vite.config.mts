import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { buildSync } from "esbuild";
import path from "node:path";
import fs from "node:fs";

process.env.NODE_ENV = "production";

function stripTrailingWhitespace(filePath: string): void {
  if (!fs.existsSync(filePath)) {
    return;
  }
  const cleaned = fs
    .readFileSync(filePath, "utf8")
    .split("\n")
    .map((line) => line.replace(/[ \t\r]+$/, ""))
    .join("\n");
  fs.writeFileSync(filePath, cleaned, "utf8");
}

export default defineConfig({
  mode: "production",
  root: path.resolve(__dirname, "frontend"),
  base: "./",
  plugins: [
    react(),
    {
      name: "build-independent-plugin-closures",
      closeBundle() {
        const hubOutDir = path.resolve(__dirname, "hub/web");
        for (const rel of ["assets/hub-store.js", "styles.css", "theme-init.js"]) {
          stripTrailingWhitespace(path.join(hubOutDir, rel));
        }

        const dmOutDir = path.resolve(__dirname, "adapters/devicemanager/ui");
        const dmAssetsDir = path.join(dmOutDir, "assets");
        fs.mkdirSync(dmAssetsDir, { recursive: true });

        // Build self-contained Device Manager M5b React HyperGlass bundle
        const dmBundlePath = path.join(dmAssetsDir, "devicemanager.js");
        buildSync({
          entryPoints: [path.resolve(__dirname, "frontend/src/devicemanager-main.tsx")],
          outfile: dmBundlePath,
          bundle: true,
          format: "esm",
          target: ["es2020"],
          minify: true,
          jsx: "automatic",
          define: {
            "process.env.NODE_ENV": '"production"',
          },
          loader: {
            ".css": "empty",
          },
        });
        stripTrailingWhitespace(dmBundlePath);

        // Sync shared HyperGlass stylesheet and zero-FOUC theme-init into Device Manager static closure
        const hubCss = path.join(hubOutDir, "styles.css");
        const dmCss = path.join(dmOutDir, "styles.css");
        if (fs.existsSync(hubCss)) {
          fs.copyFileSync(hubCss, dmCss);
          stripTrailingWhitespace(dmCss);
        }

        const hubThemeInit = path.join(hubOutDir, "theme-init.js");
        const dmThemeInit = path.join(dmOutDir, "theme-init.js");
        if (fs.existsSync(hubThemeInit)) {
          fs.copyFileSync(hubThemeInit, dmThemeInit);
          stripTrailingWhitespace(dmThemeInit);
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
