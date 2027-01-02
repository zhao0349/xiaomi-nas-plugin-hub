"""Contract tests for unified frontend entry, Demo shim, and artifact mappings."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from tests.test_adapter_frontend_tooling import (
    REPO_ROOT,
    _link_node_modules,
    _require_node_and_modules,
    _write_file,
)

ALL_PLUGIN_IDS = (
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
)

HUB_VERSIONED_ASSETS = (
    "theme-init.js",
    "navigation.js",
    "app.js",
    "assets/hub-store.js",
    "styles.css",
    "icon.png",
)

WEBAPP_SHELL_VERSIONED_ASSETS = (
    "theme-init.js",
    "styles.css",
    "webapp-shell.css",
    "webapp-shell.js",
)


def _sha256_prefix16(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def _assert_html_fingerprints(
    test_case: unittest.TestCase,
    ui_dir: Path,
    assets: tuple[str, ...] | list[str],
    html_filename: str = "index.html",
) -> None:
    html_path = ui_dir / html_filename
    test_case.assertTrue(html_path.is_file(), f"Missing HTML file: {html_path}")
    html = html_path.read_text(encoding="utf-8")
    for asset in assets:
        asset_path = ui_dir / asset
        test_case.assertTrue(asset_path.is_file(), f"Missing versioned asset: {asset_path}")
        expected_rev = _sha256_prefix16(asset_path)
        pattern = re.compile(rf'(?:href|src)="\./{re.escape(asset)}\?v=([a-f0-9]{{16}})"')
        matches = pattern.findall(html)
        test_case.assertTrue(
            matches,
            f"{html_path.relative_to(ui_dir.parent)} missing fingerprinted reference for ./{asset}",
        )
        for actual_rev in matches:
            test_case.assertEqual(
                actual_rev,
                expected_rev,
                f"Stale fingerprint for ./{asset} in {html_path}: got {actual_rev}, expected {expected_rev}",
            )


def _run_tsx_inline(node_bin: str, env: dict[str, str], script: str) -> str:
    tsx_cli = REPO_ROOT / "node_modules" / "tsx" / "dist" / "cli.mjs"
    proc = subprocess.run(
        [node_bin, str(tsx_cli), "-e", script],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"tsx script failed (exit={proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
    return proc.stdout


class FrontendEntryContractTest(unittest.TestCase):
    def test_current_entries_and_html_asset_fingerprints_match_disk_artifacts(self) -> None:
        self.assertTrue((REPO_ROOT / "frontend" / "src" / "main.tsx").is_file())
        _assert_html_fingerprints(self, REPO_ROOT / "hub" / "web", HUB_VERSIONED_ASSETS, "index.html")
        _assert_html_fingerprints(
            self,
            REPO_ROOT / "hub" / "web",
            WEBAPP_SHELL_VERSIONED_ASSETS,
            "webapp-shell.html",
        )

        for pid in ALL_PLUGIN_IDS:
            with self.subTest(plugin=pid):
                legacy_entry = (
                    REPO_ROOT / "frontend" / "src" / "devicemanager-main.tsx"
                    if pid == "devicemanager"
                    else REPO_ROOT / "frontend" / "src" / "entries" / f"{pid}-main.tsx"
                )
                adapter_entry = REPO_ROOT / "adapters" / pid / "frontend" / "main.tsx"
                self.assertTrue(legacy_entry.is_file(), f"Missing current plugin entry: {legacy_entry}")
                self.assertFalse(
                    adapter_entry.exists(),
                    f"Real plugin {pid} should not be migrated ahead of schedule: {adapter_entry}",
                )
                icon_name = "icon.png" if pid == "motrix" else "icon.svg"
                _assert_html_fingerprints(
                    self,
                    REPO_ROOT / "adapters" / pid / "ui",
                    (f"assets/{pid}.js", "styles.css", "theme-init.js", icon_name),
                )

    def test_vite_contract_exports_and_entry_resolution_guards(self) -> None:
        node_bin, env = _require_node_and_modules(self)
        vite_url = (REPO_ROOT / "vite.config.mts").as_uri()

        with tempfile.TemporaryDirectory(prefix="vite-entry-resolve-") as tmp:
            tmp_root = Path(tmp)
            _write_file(tmp_root / "frontend" / "src" / "entries" / "webdav-main.tsx", "export {};\n")
            _write_file(tmp_root / "adapters" / "dockerctl" / "frontend" / "main.tsx", "export {};\n")
            _write_file(tmp_root / "adapters" / "devicemanager" / "frontend" / "main.tsx", "export {};\n")
            _write_file(tmp_root / "frontend" / "src" / "entries" / "nvr-main.tsx", "export {};\n")
            _write_file(tmp_root / "adapters" / "nvr" / "frontend" / "main.tsx", "export {};\n")

            script = f"""
import path from 'node:path';
import {{
  HUB_ONLY_CSS_FILES,
  HUB_VERSIONED_ASSETS,
  PLUGIN_BRAND_ICONS,
  WEBAPP_SHELL_VERSIONED_ASSETS,
  getPluginVersionedAssets,
  plugins,
  resolvePluginEntry,
}} from {json.dumps(vite_url)};

const tmpRoot = {json.dumps(str(tmp_root))};
const repoRoot = {json.dumps(str(REPO_ROOT))};
const toRel = (base, p) => path.relative(base, p).split(path.sep).join('/');

const repoEntries = Object.fromEntries(
  plugins.map((pid) => [pid, toRel(repoRoot, resolvePluginEntry(pid, repoRoot))]),
);
const versionedByPlugin = Object.fromEntries(
  plugins.map((pid) => [pid, getPluginVersionedAssets(pid)]),
);

let duplicateErr = '';
try {{
  resolvePluginEntry('nvr', tmpRoot);
}} catch (err) {{
  duplicateErr = String(err);
}}

let missingErr = '';
try {{
  resolvePluginEntry('songloft', tmpRoot);
}} catch (err) {{
  missingErr = String(err);
}}

console.log(JSON.stringify({{
  plugins,
  iconKeys: Object.keys(PLUGIN_BRAND_ICONS),
  hubOnlyCssCount: HUB_ONLY_CSS_FILES.length,
  hubVersioned: HUB_VERSIONED_ASSETS,
  webappShellVersioned: WEBAPP_SHELL_VERSIONED_ASSETS,
  repoEntries,
  versionedByPlugin,
  syntheticLegacy: toRel(tmpRoot, resolvePluginEntry('webdav', tmpRoot)),
  syntheticAdapter: toRel(tmpRoot, resolvePluginEntry('dockerctl', tmpRoot)),
  syntheticDmAdapter: toRel(tmpRoot, resolvePluginEntry('devicemanager', tmpRoot)),
  duplicateErr,
  missingErr,
}}));
"""
            payload = json.loads(_run_tsx_inline(node_bin, env, script))
            self.assertEqual(tuple(payload["plugins"]), ALL_PLUGIN_IDS)
            self.assertEqual(set(payload["iconKeys"]), set(ALL_PLUGIN_IDS))
            self.assertGreaterEqual(payload["hubOnlyCssCount"], 8)
            self.assertEqual(tuple(payload["hubVersioned"]), HUB_VERSIONED_ASSETS)
            self.assertEqual(tuple(payload["webappShellVersioned"]), WEBAPP_SHELL_VERSIONED_ASSETS)

            for pid in ALL_PLUGIN_IDS:
                expected_entry = (
                    "frontend/src/devicemanager-main.tsx"
                    if pid == "devicemanager"
                    else f"frontend/src/entries/{pid}-main.tsx"
                )
                self.assertEqual(payload["repoEntries"][pid], expected_entry)
                expected_icon = "icon.png" if pid == "motrix" else "icon.svg"
                self.assertEqual(
                    payload["versionedByPlugin"][pid],
                    [f"assets/{pid}.js", "styles.css", "theme-init.js", expected_icon],
                )

            self.assertEqual(payload["syntheticLegacy"], "frontend/src/entries/webdav-main.tsx")
            self.assertEqual(payload["syntheticAdapter"], "adapters/dockerctl/frontend/main.tsx")
            self.assertEqual(payload["syntheticDmAdapter"], "adapters/devicemanager/frontend/main.tsx")
            self.assertIn("Duplicate frontend entry for plugin nvr", payload["duplicateErr"])
            self.assertIn("Missing frontend entry for plugin songloft", payload["missingErr"])

    def test_synthetic_adapter_frontend_entry_builds_identical_ui_contract(self) -> None:
        node_bin, env = _require_node_and_modules(self)
        vite_url = (REPO_ROOT / "vite.config.mts").as_uri()

        with tempfile.TemporaryDirectory(prefix="synthetic-adapter-build-") as tmp:
            tmp_root = Path(tmp)
            _link_node_modules(tmp_root)
            _write_file(tmp_root / "hub" / "web" / "theme-init.js", "window.__themeInit = true;\n")
            _write_file(
                tmp_root / "assets" / "icons" / "dockerctl.svg",
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"></svg>\n',
            )
            shutil.copy2(
                REPO_ROOT / "adapters" / "motrix" / "assets" / "motrix.png",
                (tmp_root / "adapters" / "motrix" / "assets" / "motrix.png").parent.mkdir(
                    parents=True, exist_ok=True
                )
                or (tmp_root / "adapters" / "motrix" / "assets" / "motrix.png"),
            )
            _write_file(
                tmp_root / "frontend" / "src" / "sharedHelper.ts",
                'export const SHARED_TOKEN = "shared-hyperglass-primitive";\n',
            )
            _write_file(
                tmp_root / "adapters" / "dockerctl" / "frontend" / "Panel.css",
                ".synthetic-docker-panel { display: grid; gap: 8px; }\n",
            )
            _write_file(
                tmp_root / "adapters" / "dockerctl" / "frontend" / "lazyDetail.ts",
                'export const LAZY_DETAIL = "docker-lazy-chunk-marker";\n',
            )
            _write_file(
                tmp_root / "adapters" / "dockerctl" / "frontend" / "main.tsx",
                "\n".join(
                    [
                        "import { SHARED_TOKEN } from '../../../frontend/src/sharedHelper';",
                        "import './Panel.css';",
                        "export async function bootDocker() {",
                        "  const mod = await import('./lazyDetail');",
                        "  return `${SHARED_TOKEN}:${mod.LAZY_DETAIL}`;",
                        "}",
                        "console.log('dockerctl-adapter-root', bootDocker);",
                        "",
                    ]
                ),
            )
            _write_file(
                tmp_root / "adapters" / "dockerctl" / "ui" / "index.html",
                "\n".join(
                    [
                        "<!doctype html><html><head>",
                        '<link rel="icon" href="./icon.svg?v=0000000000000000" />',
                        '<script src="./theme-init.js?v=0000000000000000"></script>',
                        '<link rel="stylesheet" href="./styles.css?v=0000000000000000" />',
                        '</head><body><script type="module" src="./assets/dockerctl.js?v=0000000000000000"></script></body></html>',
                        "",
                    ]
                ),
            )
            _write_file(
                tmp_root / "adapters" / "motrix" / "frontend" / "main.tsx",
                'console.log("motrix-adapter-root");\n',
            )
            _write_file(
                tmp_root / "adapters" / "motrix" / "ui" / "index.html",
                "\n".join(
                    [
                        "<!doctype html><html><head>",
                        '<link rel="icon" href="./icon.png?v=0000000000000000" />',
                        '<script src="./theme-init.js?v=0000000000000000"></script>',
                        '<link rel="stylesheet" href="./styles.css?v=0000000000000000" />',
                        '</head><body><script type="module" src="./assets/motrix.js?v=0000000000000000"></script></body></html>',
                        "",
                    ]
                ),
            )

            script = f"""
import {{ buildPluginBundle }} from {json.dumps(vite_url)};
const rootDir = {json.dumps(str(tmp_root))};
const sharedBaseCss = ':root{{--hg-base:1}}';
buildPluginBundle({{ pluginId: 'dockerctl', sharedBaseCss, rootDir }});
buildPluginBundle({{ pluginId: 'motrix', sharedBaseCss, rootDir }});
"""
            _run_tsx_inline(node_bin, env, script)

            docker_ui = tmp_root / "adapters" / "dockerctl" / "ui"
            docker_js = (docker_ui / "assets" / "dockerctl.js").read_text(encoding="utf-8")
            self.assertIn("shared-hyperglass-primitive", docker_js)
            self.assertIn("dockerctl-adapter-root", docker_js)
            chunks = sorted((docker_ui / "assets" / "chunks").glob("*.js"))
            self.assertTrue(chunks, "Expected code-split chunk under adapters/dockerctl/ui/assets/chunks/")
            self.assertIn("docker-lazy-chunk-marker", chunks[0].read_text(encoding="utf-8"))

            docker_css = (docker_ui / "styles.css").read_text(encoding="utf-8")
            self.assertIn(":root{--hg-base:1}", docker_css)
            self.assertIn(".synthetic-docker-panel{display:grid;gap:8px}", docker_css)
            self.assertNotIn(".hg-plugin-grid", docker_css)
            self.assertTrue((docker_ui / "assets" / "react.LICENSE.txt").is_file())
            _assert_html_fingerprints(
                self,
                docker_ui,
                ("assets/dockerctl.js", "styles.css", "theme-init.js", "icon.svg"),
            )

            motrix_ui = tmp_root / "adapters" / "motrix" / "ui"
            self.assertIn("motrix-adapter-root", (motrix_ui / "assets" / "motrix.js").read_text(encoding="utf-8"))
            self.assertTrue((motrix_ui / "assets" / "react.LICENSE.txt").is_file())
            _assert_html_fingerprints(
                self,
                motrix_ui,
                ("assets/motrix.js", "styles.css", "theme-init.js", "icon.png"),
            )

    def test_synthetic_adapter_frontend_demo_build_and_shims_contract(self) -> None:
        node_bin, env = _require_node_and_modules(self)
        build_demo_url = (REPO_ROOT / "demo" / "scripts" / "build-demo.mjs").as_uri()
        tsc_js = REPO_ROOT / "node_modules" / "typescript" / "bin" / "tsc"

        with tempfile.TemporaryDirectory(prefix="synthetic-adapter-demo-") as tmp:
            tmp_root = Path(tmp)
            _link_node_modules(tmp_root)
            shutil.copy2(
                REPO_ROOT / "demo" / "tsconfig.json",
                (tmp_root / "demo" / "tsconfig.json").parent.mkdir(parents=True, exist_ok=True)
                or (tmp_root / "demo" / "tsconfig.json"),
            )
            _write_file(tmp_root / "hub" / "web" / "theme-init.js", "window.__demoThemeInit = true;\n")
            shutil.copy2(
                REPO_ROOT / "hub" / "web" / "icon.png",
                (tmp_root / "hub" / "web" / "icon.png").parent.mkdir(parents=True, exist_ok=True)
                or (tmp_root / "hub" / "web" / "icon.png"),
            )
            _write_file(
                tmp_root / "frontend" / "src" / "lib" / "navigation.ts",
                'export function getHostLabel(): string { return "REAL_NAV_UNSHIMMED"; }\n',
            )
            _write_file(
                tmp_root / "demo" / "src" / "shims" / "demoNavigation.ts",
                'export function getHostLabel(): string { return "DEMO_SHIM_APPLIED"; }\n',
            )
            _write_file(
                tmp_root / "demo" / "src" / "assets.d.ts",
                "declare module '*.svg?inline' { const src: string; export default src; }\n",
            )
            _write_file(
                tmp_root / "adapters" / "dockerctl" / "frontend" / "DockerPanel.css",
                ".synthetic-demo-adapter { color: #007aff; }\n",
            )
            _write_file(
                tmp_root / "adapters" / "dockerctl" / "frontend" / "badge.svg",
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8"></svg>\n',
            )
            _write_file(
                tmp_root / "adapters" / "dockerctl" / "frontend" / "DockerPanel.tsx",
                "\n".join(
                    [
                        "import { getHostLabel } from '../../../frontend/src/lib/navigation';",
                        "import badgeUrl from './badge.svg?inline';",
                        "import './DockerPanel.css';",
                        "export function DockerPanel(): string {",
                        "  return `${getHostLabel()}|${badgeUrl}`;",
                        "}",
                        "",
                    ]
                ),
            )
            _write_file(
                tmp_root / "demo" / "src" / "main.tsx",
                "\n".join(
                    [
                        "import { DockerPanel } from '../../adapters/dockerctl/frontend/DockerPanel';",
                        "console.log(DockerPanel());",
                        "",
                    ]
                ),
            )
            _write_file(tmp_root / "demo" / "tests" / "noop.test.ts", "export const ok = true;\n")

            # Verify demo/tsconfig.json typechecks demo imports from adapters/*/frontend/.
            tsc_proc = subprocess.run(
                [node_bin, str(tsc_js), "-p", str(tmp_root / "demo" / "tsconfig.json"), "--noEmit"],
                cwd=tmp_root,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(tsc_proc.returncode, 0, tsc_proc.stdout + tsc_proc.stderr)

            demo_script = f"""
import path from 'node:path';
import {{ buildDemo, isDemoShimSourceDir }} from {json.dumps(build_demo_url)};
const tmpRoot = {json.dumps(str(tmp_root))};
const tmpDemo = path.join(tmpRoot, 'demo');
const checks = {{
  frontendSrc: isDemoShimSourceDir(path.join(tmpRoot, 'frontend', 'src', 'workbenches'), tmpRoot, tmpDemo),
  adapterFrontend: isDemoShimSourceDir(path.join(tmpRoot, 'adapters', 'dockerctl', 'frontend'), tmpRoot, tmpDemo),
  adapterFrontendSub: isDemoShimSourceDir(path.join(tmpRoot, 'adapters', 'nvr', 'frontend', 'views'), tmpRoot, tmpDemo),
  adapterUi: isDemoShimSourceDir(path.join(tmpRoot, 'adapters', 'dockerctl', 'ui'), tmpRoot, tmpDemo),
  adapterRuntime: isDemoShimSourceDir(path.join(tmpRoot, 'adapters', 'dockerctl', 'runtime'), tmpRoot, tmpDemo),
  demoSrc: isDemoShimSourceDir(path.join(tmpDemo, 'src'), tmpRoot, tmpDemo),
}};
const summary = await buildDemo({{ repoRoot: tmpRoot, demoDir: tmpDemo, quiet: true }});
console.log(JSON.stringify({{ checks, summary }}));
"""
            proc = subprocess.run(
                [node_bin, "--input-type=module", "-e", demo_script],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(
                payload["checks"],
                {
                    "frontendSrc": True,
                    "adapterFrontend": True,
                    "adapterFrontendSub": True,
                    "adapterUi": False,
                    "adapterRuntime": False,
                    "demoSrc": True,
                },
            )

            site_dir = tmp_root / "demo" / "dist" / "site"
            offline_html_path = tmp_root / "demo" / "dist" / "offline" / "index.html"
            zip_path = site_dir / "xiaomi-nas-plugin-hub-demo-offline.zip"

            self.assertTrue((site_dir / ".nojekyll").is_file())
            site_html = (site_dir / "index.html").read_text(encoding="utf-8")
            self.assertIn('data-demo-mode="online"', site_html)
            self.assertIn('./assets/demo.css', site_html)
            self.assertIn('./assets/demo.js', site_html)

            site_js = (site_dir / "assets" / "demo.js").read_text(encoding="utf-8")
            self.assertIn("DEMO_SHIM_APPLIED", site_js)
            self.assertNotIn("REAL_NAV_UNSHIMMED", site_js)
            self.assertIn("data:image/svg+xml", site_js)

            site_css = (site_dir / "assets" / "demo.css").read_text(encoding="utf-8")
            self.assertIn(".synthetic-demo-adapter", site_css)

            offline_html = offline_html_path.read_text(encoding="utf-8")
            self.assertIn('data-demo-mode="offline"', offline_html)
            self.assertNotRegex(offline_html, r'type=["\']module["\']')
            self.assertIn("DEMO_SHIM_APPLIED", offline_html)
            self.assertNotIn("REAL_NAV_UNSHIMMED", offline_html)
            self.assertIn(".synthetic-demo-adapter", offline_html)

            with zipfile.ZipFile(zip_path) as zf:
                names = set(zf.namelist())
                self.assertIn("xiaomi-nas-plugin-hub-demo/index.html", names)
                self.assertIn("xiaomi-nas-plugin-hub-demo/使用说明.txt", names)
                self.assertEqual(
                    zf.read("xiaomi-nas-plugin-hub-demo/index.html").decode("utf-8"),
                    offline_html,
                )


if __name__ == "__main__":
    unittest.main()
