import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { buildSync, transformSync } from "esbuild";
import path from "node:path";
import fs from "node:fs";
import { createHash } from "node:crypto";

process.env.NODE_ENV = "production";

function stripTrailingWhitespace(filePath: string): void {
  if (!fs.existsSync(filePath)) {
    return;
  }
  const cleaned = fs
    .readFileSync(filePath, "utf8")
    .split("\n")
    .map((line) => line.replace(/[ \t\r]+$/, ""))
    .join("\n")
    .replace(/\n+$/, "\n");
  fs.writeFileSync(filePath, cleaned, "utf8");
}

const PLUGIN_BRAND_ICONS: Record<string, string> = {
  devicemanager: "assets/icons/devicemanager.svg",
  dockerctl: "assets/icons/dockerctl.svg",
  pcbackup: "assets/icons/pcbackup.svg",
  webdav: "assets/icons/webdav.svg",
  "115sync": "assets/icons/115sync.svg",
  aliyundrivesync: "assets/icons/aliyundrivesync.svg",
  micloudbackup: "assets/icons/micloudbackup.svg",
  nvr: "assets/icons/nvr.svg",
  songloft: "assets/icons/songloft.svg",
  qbittorrent: "adapters/qbittorrent/licenses/qbittorrent-tray.svg",
  motrix: "adapters/motrix/assets/motrix.png",
};

// The Xiaomi desktop client caches direct-entry assets by URL across window closes.
function versionDirectAssets(uiOutDir: string, assets: string[], htmlFilename = "index.html"): void {
  const indexPath = path.join(uiOutDir, htmlFilename);
  const html = fs.readFileSync(indexPath, "utf8").replace(
    /((?:href|src)="\.\/)([^"?]+)(?:\?v=[a-f0-9]+)?"/g,
    (ref, prefix, asset) => {
      if (!assets.includes(asset)) return ref;
      const bytes = fs.readFileSync(path.join(uiOutDir, asset));
      const revision = createHash("sha256").update(bytes).digest("hex").slice(0, 16);
      return `${prefix}${asset}?v=${revision}"`;
    },
  );
  fs.writeFileSync(indexPath, html);
}

function writeReactNotices(uiOutDir: string): void {
  const licenses = new Map<string, string[]>();
  for (const name of ["react", "react-dom", "scheduler"]) {
    const dir = path.resolve(__dirname, "node_modules", name);
    const { version } = JSON.parse(fs.readFileSync(path.join(dir, "package.json"), "utf8"));
    const license = fs.readFileSync(path.join(dir, "LICENSE"), "utf8").replace(/\r\n/g, "\n").trimEnd();
    licenses.set(license, [...(licenses.get(license) ?? []), `${name} ${version}`]);
  }
  const notices = Array.from(licenses, ([text, names]) => `${names.join(", ")}\n\n${text}`);
  notices.push("React DOM event detection includes code from Modernizr 3.0.0pre (Custom Build) | MIT.");
  fs.writeFileSync(path.join(uiOutDir, "assets", "react.LICENSE.txt"), notices.join("\n\n") + "\n");
}

function syncPluginStaticAssets(hubOutDir: string, uiOutDir: string, pluginId: string, workbenchCss = ""): void {
  writeReactNotices(uiOutDir);
  const hubCss = path.join(hubOutDir, "styles.css");
  const pluginCss = path.join(uiOutDir, "styles.css");
  if (fs.existsSync(hubCss)) {
    fs.copyFileSync(hubCss, pluginCss);
    if (workbenchCss) fs.appendFileSync(pluginCss, "\n" + workbenchCss);
    stripTrailingWhitespace(pluginCss);
  }

  const hubThemeInit = path.join(hubOutDir, "theme-init.js");
  const pluginThemeInit = path.join(uiOutDir, "theme-init.js");
  if (fs.existsSync(hubThemeInit)) {
    fs.copyFileSync(hubThemeInit, pluginThemeInit);
    stripTrailingWhitespace(pluginThemeInit);
  }

  const iconRel = PLUGIN_BRAND_ICONS[pluginId];
  if (!iconRel) {
    throw new Error(`Missing brand icon mapping for plugin: ${pluginId}`);
  }
  const iconSrc = path.resolve(__dirname, iconRel);
  if (!fs.existsSync(iconSrc)) {
    throw new Error(`Missing brand icon source for ${pluginId}: ${iconSrc}`);
  }
  const ext = path.extname(iconRel).toLowerCase();
  const iconDst = path.join(uiOutDir, `icon${ext}`);
  fs.copyFileSync(iconSrc, iconDst);
  if (ext === ".svg") {
    stripTrailingWhitespace(iconDst);
  }
}

export default defineConfig({
  mode: "production",
  root: path.resolve(__dirname, "frontend"),
  base: "./",
  plugins: [
    react(),
    {
      name: "build-independent-plugin-closures",
      buildStart() {
        fs.rmSync(path.resolve(__dirname, "hub/web/assets/chunks"), { recursive: true, force: true });
      },
      closeBundle() {
        const hubOutDir = path.resolve(__dirname, "hub/web");
        writeReactNotices(hubOutDir);
        for (const rel of ["assets/hub-store.js", "styles.css", "theme-init.js", "webapp-shell.css", "webapp-shell.js"]) {
          stripTrailingWhitespace(path.join(hubOutDir, rel));
        }
        const hubChunksDir = path.join(hubOutDir, "assets", "chunks");
        if (fs.existsSync(hubChunksDir)) {
          for (const entry of fs.readdirSync(hubChunksDir)) {
            if (entry.endsWith(".js")) {
              stripTrailingWhitespace(path.join(hubChunksDir, entry));
            }
          }
        }

        // Each workbench gets the shared HyperGlass styles and its own component CSS.
        const plugins = [
          "devicemanager",
          "nvr",
          "songloft",
          "dockerctl",
          "pcbackup",
          "webdav",
          "qbittorrent",
          "motrix",
          "115sync",
          "aliyundrivesync",
          "micloudbackup",
        ];
        for (const pluginId of plugins) {
          const uiOutDir = path.resolve(__dirname, "adapters", pluginId, "ui");
          const assetsDir = path.join(uiOutDir, "assets");
          fs.mkdirSync(assetsDir, { recursive: true });

          const chunksDir = path.join(assetsDir, "chunks");
          fs.rmSync(chunksDir, { recursive: true, force: true });

          const result = buildSync({
            entryPoints: [path.resolve(__dirname, "frontend/src",
              pluginId === "devicemanager" ? "devicemanager-main.tsx" : `entries/${pluginId}-main.tsx`)],
            outdir: assetsDir,
            splitting: true,
            entryNames: pluginId,
            chunkNames: "chunks/[name]-[hash]",
            write: false,
            bundle: true,
            format: "esm",
            target: ["es2020"],
            minify: true,
            jsx: "automatic",
            define: {
              "process.env.NODE_ENV": '"production"',
            },
            loader: {
              ".css": "css",
            },
          });
          let workbenchCss = "";
          for (const file of result.outputFiles) {
            if (file.path.endsWith(".css")) {
              workbenchCss += (workbenchCss ? "\n" : "") + file.text;
            } else {
              fs.mkdirSync(path.dirname(file.path), { recursive: true });
              fs.writeFileSync(file.path, file.contents);
              if (file.path.endsWith(".js")) {
                stripTrailingWhitespace(file.path);
              }
            }
          }

          syncPluginStaticAssets(hubOutDir, uiOutDir, pluginId, workbenchCss);
          const versionedAssets = [
            `assets/${pluginId}.js`,
            "styles.css",
            "theme-init.js",
            pluginId === "motrix" ? "icon.png" : "icon.svg",
          ];
          versionDirectAssets(uiOutDir, versionedAssets);
        }

        // Add market-only styles after copying shared styles to each workbench.
        for (const file of ["HubAboutDialog.css", "UpdateCenterDialog.css", "PluginInstall.css", "MarketSources.css", "DiagnosticsModal.css", "WebAppCards.css"]) {
          const css = fs.readFileSync(path.resolve(__dirname, "frontend/src/components", file), "utf8");
          const minified = transformSync(css, { loader: "css", minify: true }).code.trimEnd();
          if (minified) {
            fs.appendFileSync(path.join(hubOutDir, "styles.css"), "\n" + minified + "\n");
          }
        }
        stripTrailingWhitespace(path.join(hubOutDir, "styles.css"));
        versionDirectAssets(hubOutDir, ["theme-init.js", "navigation.js", "app.js", "assets/hub-store.js", "styles.css", "icon.png"]);
        if (fs.existsSync(path.join(hubOutDir, "webapp-shell.html"))) {
          versionDirectAssets(
            hubOutDir,
            ["theme-init.js", "styles.css", "webapp-shell.css", "webapp-shell.js"],
            "webapp-shell.html",
          );
        }
      },
    },
  ],
  build: {
    target: "es2020",
    outDir: path.resolve(__dirname, "hub/web"),
    emptyOutDir: false,
    cssCodeSplit: false,
    cssMinify: true,
    minify: "esbuild",
    rollupOptions: {
      input: path.resolve(__dirname, "frontend/src/main.tsx"),
      output: {
        entryFileNames: "assets/hub-store.js",
        chunkFileNames: "assets/chunks/[name]-[hash].js",
        // Keep shared modules out of assets/hub-store.js because index.html loads it with ?v=<hash>;
        // lazy chunks importing ../hub-store.js without ?v= would execute a duplicate entry module.
        manualChunks(id, { getModuleInfo }) {
          const seen = new Set<string>();
          const stack = [id];
          let fromEntry = false;
          let fromDynamic = false;
          while (stack.length > 0) {
            const cur = stack.pop()!;
            if (seen.has(cur)) continue;
            seen.add(cur);
            const info = getModuleInfo(cur);
            if (!info) continue;
            if (info.isEntry) fromEntry = true;
            if (info.dynamicImporters.length > 0) fromDynamic = true;
            if (fromEntry && fromDynamic) return "hub-shared";
            for (const imp of info.importers) {
              if (!seen.has(imp)) stack.push(imp);
            }
          }
          return undefined;
        },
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
