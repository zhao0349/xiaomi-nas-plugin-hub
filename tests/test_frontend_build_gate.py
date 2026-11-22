"""CI gate verifying Node toolchain (.nvmrc), TypeScript typecheck, unit tests, and production bundle freshness."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
M5C_PLUGIN_IDS = (
    "dockerctl",
    "pcbackup",
    "webdav",
    "qbittorrent",
    "motrix",
    "115sync",
    "aliyundrivesync",
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_node_env() -> dict[str, str]:
    env = dict(os.environ)
    nvmrc = (REPO_ROOT / ".nvmrc").read_text(encoding="utf-8").strip()
    toolcache = Path("/opt/hostedtoolcache/node")
    if toolcache.is_dir():
        candidates = sorted(toolcache.glob(f"{nvmrc}.*"), reverse=True)
        for cand in candidates:
            bin_dir = cand / "x64" / "bin"
            if (bin_dir / "node").is_file():
                env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
                break
    return env


class FrontendBuildGateTest(unittest.TestCase):
    def test_frontend_typecheck_unit_tests_and_bundle_freshness(self) -> None:
        nvmrc_path = REPO_ROOT / ".nvmrc"
        self.assertTrue(nvmrc_path.is_file(), ".nvmrc must exist at repository root")
        self.assertEqual(nvmrc_path.read_text(encoding="utf-8").strip(), "22")

        npm_bin = shutil.which("npm", path=_build_node_env().get("PATH"))
        self.assertIsNotNone(npm_bin, "npm must be available in CI/test environment")

        env = _build_node_env()
        install_env = {k: v for k, v in env.items() if k != "NODE_ENV"}
        build_env = {**env, "NODE_ENV": "production"}
        if not (REPO_ROOT / "node_modules").is_dir():
            subprocess.run(
                [npm_bin, "ci", "--no-audit", "--no-fund"],
                cwd=REPO_ROOT,
                env=install_env,
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )

        tracked_bundles = [
            REPO_ROOT / "hub" / "web" / "assets" / "hub-store.js",
            REPO_ROOT / "hub" / "web" / "styles.css",
            REPO_ROOT / "hub" / "web" / "theme-init.js",
            REPO_ROOT / "adapters" / "devicemanager" / "ui" / "assets" / "devicemanager.js",
            REPO_ROOT / "adapters" / "devicemanager" / "ui" / "styles.css",
            REPO_ROOT / "adapters" / "devicemanager" / "ui" / "theme-init.js",
        ]
        for pid in M5C_PLUGIN_IDS:
            tracked_bundles.extend(
                [
                    REPO_ROOT / "adapters" / pid / "ui" / "assets" / f"{pid}.js",
                    REPO_ROOT / "adapters" / pid / "ui" / "styles.css",
                    REPO_ROOT / "adapters" / pid / "ui" / "theme-init.js",
                ]
            )
        for path in tracked_bundles:
            self.assertTrue(path.is_file(), f"Required static closure file missing: {path}")

        hashes_before = {path: _sha256(path) for path in tracked_bundles}

        subprocess.run(
            [npm_bin, "run", "typecheck"],
            cwd=REPO_ROOT,
            env=build_env,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        subprocess.run(
            [npm_bin, "run", "test:unit"],
            cwd=REPO_ROOT,
            env=build_env,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        subprocess.run(
            [npm_bin, "run", "build"],
            cwd=REPO_ROOT,
            env=build_env,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        for path, digest_before in hashes_before.items():
            rel = path.relative_to(REPO_ROOT).as_posix()
            self.assertEqual(
                _sha256(path),
                digest_before,
                f"{rel} is out of sync with frontend/src; run 'npm run build'",
            )

    def test_m5c_independent_closures_isolation_and_csp_html(self) -> None:
        required_by_plugin = {
            "dockerctl": ("standalone-workbench-", 'pluginId:"dockerctl"', "docker-workbench"),
            "pcbackup": ("standalone-workbench-", 'pluginId:"pcbackup"', "pcbackup-workbench"),
            "webdav": ("standalone-workbench-", 'pluginId:"webdav"', "webdav-workbench"),
            "qbittorrent": ("standalone-workbench-", 'pluginId:"qbittorrent"', "download-workbench-"),
            "motrix": ("standalone-workbench-", 'pluginId:"motrix"', "download-workbench-"),
            "115sync": ("standalone-workbench-", 'pluginId:"115sync"', "cloudsync-workbench-"),
            "aliyundrivesync": (
                "standalone-workbench-",
                'pluginId:"aliyundrivesync"',
                "cloudsync-workbench-",
            ),
        }
        forbidden_if_foreign = {
            "dockerctl": ('pluginId:"dockerctl"', "docker-workbench"),
            "pcbackup": ('pluginId:"pcbackup"', "pcbackup-workbench"),
            "webdav": ('pluginId:"webdav"', "webdav-workbench"),
            "qbittorrent": ('pluginId:"qbittorrent"',),
            "motrix": ('pluginId:"motrix"',),
            "115sync": ('pluginId:"115sync"',),
            "aliyundrivesync": ('pluginId:"aliyundrivesync"',),
        }
        hub_store_js = (REPO_ROOT / "hub" / "web" / "assets" / "hub-store.js").read_text(
            encoding="utf-8"
        )
        for markers in required_by_plugin.values():
            for marker in markers:
                self.assertNotIn(
                    marker,
                    hub_store_js,
                    f"Hub Store bundle leaked plugin workbench marker {marker!r}",
                )

        for pid in M5C_PLUGIN_IDS:
            with self.subTest(plugin=pid):
                ui_dir = REPO_ROOT / "adapters" / pid / "ui"
                html = (ui_dir / "index.html").read_text(encoding="utf-8")
                self.assertIn('name="plugin-base-path" content="__COMMUNITY_BASE_PATH__"', html)
                self.assertIn('name="plugin-market-path" content="__PLUGIN_MARKET_PATH__"', html)
                self.assertIn('name="csrf-token" content="__CSRF_TOKEN__"', html)
                self.assertIn('name="session-token" content="__SESSION_TOKEN__"', html)
                self.assertIn('name="m5c-ui-engine" content="react-hyperglass"', html)
                self.assertIn("./theme-init.js", html)
                self.assertIn("./styles.css", html)
                self.assertIn(f"./assets/{pid}.js", html)
                self.assertIn("data-return-to-market", html)
                self.assertNotRegex(html, r"<style\b")
                self.assertNotRegex(html, r"\son[a-z]+\s*=")
                script_tags = re.findall(r"<script\b[^>]*>", html, flags=re.IGNORECASE)
                self.assertGreaterEqual(len(script_tags), 2)
                for tag in script_tags:
                    self.assertRegex(tag, r'\bsrc=["\']', f"Inline script violates CSP in {pid}: {tag}")

                bundle_js = (ui_dir / "assets" / f"{pid}.js").read_text(encoding="utf-8")
                for own_marker in required_by_plugin[pid]:
                    self.assertIn(own_marker, bundle_js)
                self.assertNotIn("dm-shell", bundle_js)
                self.assertNotIn("hubRoot", bundle_js)
                for other_pid, other_markers in forbidden_if_foreign.items():
                    if other_pid == pid:
                        continue
                    for forbidden in other_markers:
                        self.assertNotIn(
                            forbidden,
                            bundle_js,
                            f"{pid}.js leaked sibling workbench marker {forbidden!r} from {other_pid}",
                        )
                if pid not in ("qbittorrent", "motrix"):
                    self.assertNotIn("download-workbench-", bundle_js)
                if pid not in ("115sync", "aliyundrivesync"):
                    self.assertNotIn("cloudsync-workbench-", bundle_js)


if __name__ == "__main__":
    unittest.main()
