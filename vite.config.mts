import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { buildSync, transformSync } from "esbuild";
import path from "node:path";
import fs from "node:fs";
import { createHash } from "node:crypto";
import { fileURLToPath } from "node:url";

process.env.NODE_ENV = "production";

const REPO_ROOT = path.dirname(fileURLToPath(import.meta.url));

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

export const PLUGIN_BRAND_ICONS: Record<string, string> = {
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

// Each workbench gets the shared HyperGlass styles and its own component CSS.
export const plugins = [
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

// Add market-only styles after copying shared styles to each workbench.
export const HUB_ONLY_CSS_FILES = [
  "HubStore.css",
  "HubAboutDialog.css",
  "UpdateCenterDialog.css",
  "PluginInstall.css",
  "MarketSources.css",
  "DiagnosticsModal.css",
  "WebAppCards.css",
  "OfficialAppsMonitor.css",
];

export const HUB_VERSIONED_ASSETS = [
  "theme-init.js",
  "navigation.js",
  "app.js",
  "assets/hub-store.js",
  "styles.css",
  "icon.png",
];

export const WEBAPP_SHELL_VERSIONED_ASSETS = [
  "theme-init.js",
  "styles.css",
  "webapp-shell.css",
  "webapp-shell.js",
];

export function getPluginLegacyEntryRelPath(pluginId: string): string {
  return pluginId === "devicemanager"
    ? "frontend/src/devicemanager-main.tsx"
    : `frontend/src/entries/${pluginId}-main.tsx`;
}

export function getPluginAdapterEntryRelPath(pluginId: string): string {
  return `adapters/${pluginId}/frontend/main.tsx`;
}

export function resolvePluginEntry(pluginId: string, rootDir = REPO_ROOT): string {
  const adapterRel = getPluginAdapterEntryRelPath(pluginId);
  const legacyRel = getPluginLegacyEntryRelPath(pluginId);
  const adapterEntry = path.resolve(rootDir, adapterRel);
  const legacyEntry = path.resolve(rootDir, legacyRel);
  const hasAdapterEntry = fs.existsSync(adapterEntry);
  const hasLegacyEntry = fs.existsSync(legacyEntry);
  if (hasAdapterEntry && hasLegacyEntry) {
    throw new Error(
      `Duplicate frontend entry for plugin ${pluginId}: both ${adapterRel} and ${legacyRel} exist`,
    );
  }
  if (hasAdapterEntry) {
    return adapterEntry;
  }
  if (hasLegacyEntry) {
    return legacyEntry;
  }
  throw new Error(
    `Missing frontend entry for plugin ${pluginId}: expected ${adapterRel} or ${legacyRel}`,
  );
}

export function getPluginVersionedAssets(pluginId: string): string[] {
  const iconRel = PLUGIN_BRAND_ICONS[pluginId];
  if (!iconRel) {
    throw new Error(`Missing brand icon mapping for plugin: ${pluginId}`);
  }
  const iconExt = path.extname(iconRel).toLowerCase();
  return [
    `assets/${pluginId}.js`,
    "styles.css",
    "theme-init.js",
    `icon${iconExt}`,
  ];
}

// The Xiaomi desktop client caches direct-entry assets by URL across window closes.
export function versionDirectAssets(uiOutDir: string, assets: string[], htmlFilename = "index.html"): void {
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

function writeReactNotices(uiOutDir: string, rootDir = REPO_ROOT): void {
  const licenses = new Map<string, string[]>();
  for (const name of ["react", "react-dom", "scheduler"]) {
    const dir = path.resolve(rootDir, "node_modules", name);
    const { version } = JSON.parse(fs.readFileSync(path.join(dir, "package.json"), "utf8"));
    const license = fs.readFileSync(path.join(dir, "LICENSE"), "utf8").replace(/\r\n/g, "\n").trimEnd();
    licenses.set(license, [...(licenses.get(license) ?? []), `${name} ${version}`]);
  }
  const notices = Array.from(licenses, ([text, names]) => `${names.join(", ")}\n\n${text}`);
  notices.push("React DOM event detection includes code from Modernizr 3.0.0pre (Custom Build) | MIT.");
  fs.writeFileSync(path.join(uiOutDir, "assets", "react.LICENSE.txt"), notices.join("\n\n") + "\n");
}

function syncPluginStaticAssets(
  hubOutDir: string,
  uiOutDir: string,
  pluginId: string,
  sharedBaseCss: string,
  workbenchCss = "",
  rootDir = REPO_ROOT,
): void {
  writeReactNotices(uiOutDir, rootDir);
  const pluginCss = path.join(uiOutDir, "styles.css");
  if (sharedBaseCss) {
    fs.writeFileSync(pluginCss, sharedBaseCss, "utf8");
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
  const iconSrc = path.resolve(rootDir, iconRel);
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

export function buildPluginBundle({
  pluginId,
  sharedBaseCss,
  rootDir = REPO_ROOT,
  hubOutDir = path.resolve(rootDir, "hub/web"),
}: {
  pluginId: string;
  sharedBaseCss: string;
  rootDir?: string;
  hubOutDir?: string;
}): void {
  const uiOutDir = path.resolve(rootDir, "adapters", pluginId, "ui");
  const assetsDir = path.join(uiOutDir, "assets");
  fs.mkdirSync(assetsDir, { recursive: true });

  const chunksDir = path.join(assetsDir, "chunks");
  fs.rmSync(chunksDir, { recursive: true, force: true });

  const result = buildSync({
    entryPoints: [resolvePluginEntry(pluginId, rootDir)],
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

  syncPluginStaticAssets(hubOutDir, uiOutDir, pluginId, sharedBaseCss, workbenchCss, rootDir);
  versionDirectAssets(uiOutDir, getPluginVersionedAssets(pluginId));
}

export default defineConfig({
  mode: "production",
  root: path.resolve(REPO_ROOT, "frontend"),
  base: "./",
  plugins: [
    react(),
    {
      name: "build-independent-plugin-closures",
      closeBundle() {
        const hubOutDir = path.resolve(REPO_ROOT, "hub/web");
        writeReactNotices(hubOutDir, REPO_ROOT);
        for (const rel of ["assets/hub-store.js", "styles.css", "theme-init.js", "webapp-shell.css", "webapp-shell.js"]) {
          stripTrailingWhitespace(path.join(hubOutDir, rel));
        }

        // Compile shared base HyperGlass styles (index.css + its @import layers)
        // independently of Hub-only component CSS so each plugin bundles only the
        // colocated primitive stylesheets its own component tree imports.
        const sharedBaseResult = buildSync({
          entryPoints: [path.resolve(REPO_ROOT, "frontend/src/index.css")],
          bundle: true,
          minify: true,
          write: false,
          loader: { ".css": "css" },
        });
        const sharedBaseCss = sharedBaseResult.outputFiles
          .map((file) => file.text.replace(/\r\n/g, "\n"))
          .join("\n")
          .trimEnd();

        for (const pluginId of plugins) {
          buildPluginBundle({ pluginId, sharedBaseCss, rootDir: REPO_ROOT, hubOutDir });
        }

        for (const file of HUB_ONLY_CSS_FILES) {
          const css = fs.readFileSync(path.resolve(REPO_ROOT, "frontend/src/components", file), "utf8");
          const minified = transformSync(css, { loader: "css", minify: true }).code;
          fs.appendFileSync(path.join(hubOutDir, "styles.css"), "\n" + minified.replace(/\r\n/g, "\n"));
        }
        stripTrailingWhitespace(path.join(hubOutDir, "styles.css"));
        versionDirectAssets(hubOutDir, HUB_VERSIONED_ASSETS);
        if (fs.existsSync(path.join(hubOutDir, "webapp-shell.html"))) {
          versionDirectAssets(hubOutDir, WEBAPP_SHELL_VERSIONED_ASSETS, "webapp-shell.html");
        }
      },
    },
  ],
  build: {
    target: "es2020",
    outDir: path.resolve(REPO_ROOT, "hub/web"),
    emptyOutDir: false,
    cssCodeSplit: false,
    cssMinify: true,
    minify: "esbuild",
    rollupOptions: {
      input: path.resolve(REPO_ROOT, "frontend/src/main.tsx"),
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
