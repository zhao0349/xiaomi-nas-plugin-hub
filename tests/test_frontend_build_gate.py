"""CI gate verifying Node toolchain (.nvmrc), TypeScript typecheck, unit tests, and production bundle freshness."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
M5C_PLUGIN_IDS = (
    "nvr",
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
            REPO_ROOT / "adapters" / "nvr" / "ui" / "index.html",
            REPO_ROOT / "hub" / "web" / "assets" / "hub-store.js",
            REPO_ROOT / "hub" / "web" / "styles.css",
            REPO_ROOT / "hub" / "web" / "theme-init.js",
            REPO_ROOT / "adapters" / "devicemanager" / "ui" / "assets" / "devicemanager.js",
            REPO_ROOT / "adapters" / "devicemanager" / "ui" / "styles.css",
            REPO_ROOT / "adapters" / "devicemanager" / "ui" / "theme-init.js",
            REPO_ROOT / "adapters" / "devicemanager" / "ui" / "icon.svg",
        ]
        for pid in M5C_PLUGIN_IDS:
            tracked_bundles.extend(
                [
                    REPO_ROOT / "adapters" / pid / "ui" / "assets" / f"{pid}.js",
                    REPO_ROOT / "adapters" / pid / "ui" / "styles.css",
                    REPO_ROOT / "adapters" / pid / "ui" / "theme-init.js",
                    REPO_ROOT / "adapters" / pid / "ui" / ("icon.png" if pid == "motrix" else "icon.svg"),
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
            "nvr": ("standalone-workbench-", 'pluginId:"nvr"', "nvr-workbench"),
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
            "nvr": ('pluginId:"nvr"', "nvr-workbench"),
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

    def test_walkthrough_strict_inner_checks_gate(self) -> None:
        walkthrough_path = REPO_ROOT / "scripts" / "ui_smoke_walkthrough.py"
        spec = importlib.util.spec_from_file_location("ui_smoke_walkthrough", walkthrough_path)
        assert spec is not None and spec.loader is not None
        vw_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(vw_mod)

        valid_pill = {"symmetricPadding": True, "maxDeltaY": 0.5}
        valid_brand_logo = {
            "isImg": True,
            "hasSpanLogo": False,
            "loaded": True,
            "width": 34.0,
            "height": 34.0,
            "centerDeltaY": 0.5,
            "srcPath": "/plugin/10001/pluginhub/apps/demo/icon.svg",
        }
        valid_dm_inner = {
            "upsToggle": {"trackWidth": 48.0, "trackHeight": 28.0, "thumbFitsTrack": True},
            "chartWell": {"width": 960, "height": 220, "svgFitsHorizontally": True, "readoutFitsHorizontally": True},
            "statusStripAlignment": {"stripCount": 1, "maxRowCenterDeltaY": 0.0},
            "panelHeadAlignment": {"count": 5, "maxIconTitleDeltaY": 0.5},
            "brandLogo": valid_brand_logo,
        }
        valid_ups_layout = {
            "countdownBelowBody": True,
            "countdownFullWidth": True,
            "controlNotStretched": True,
            "desktopViewport": True,
        }
        valid_captures = [
            {
                "name": "01_pc_app_hub_light",
                "audit": {
                    "innerChecks": {
                        "searchClearInside": {"withinHorizontalBounds": True, "withinVerticalBounds": True, "centerDeltaY": 0.0},
                        "officialPillAlignment": valid_pill,
                    }
                },
            },
            {"name": "01a_pc_app_hub_official_alert_light", "audit": {"innerChecks": {"officialPillAlignment": valid_pill}}},
            {"name": "03_pc_app_shadow_dm_normal_light", "audit": {"innerChecks": valid_dm_inner}},
            {"name": "04_pc_app_shadow_dm_ups_emergency_dark", "audit": {"innerChecks": {**valid_dm_inner, "upsCountdownLayout": valid_ups_layout}}},
            {"name": "04a_pc_app_shadow_dm_high_usage_light", "audit": {"innerChecks": valid_dm_inner}},
            {"name": "05_pc_app_inline_dockerctl_light", "audit": {"innerChecks": {"brandLogo": valid_brand_logo}}},
            {
                "name": "07_mobile_app_390_dm_ups_dark",
                "audit": {"innerChecks": {**valid_dm_inner, "upsCountdownLayout": {**valid_ups_layout, "desktopViewport": False}}},
            },
            {"name": "08_desktop_chromium_lan_login_light", "audit": {"innerChecks": {"lanAuthCard": {"width": 440.0}}}},
            {"name": "08a_desktop_chromium_lan_reset_light", "audit": {"innerChecks": {"lanAuthCard": {"width": 440.0}}}},
            {"name": "09_desktop_chromium_docker_light", "audit": {"innerChecks": {"brandLogo": valid_brand_logo}}},
            {"name": "10_desktop_chromium_webdav_nested_modal_light", "audit": {"innerChecks": {"brandLogo": valid_brand_logo}}},
            {"name": "11_desktop_chromium_download_dark", "audit": {"innerChecks": {"brandLogo": valid_brand_logo}}},
            {"name": "12_desktop_chromium_cloudsync_qr_dark", "audit": {"innerChecks": {"qrFrameBg": "rgb(255, 255, 255)", "brandLogo": valid_brand_logo}}},
            {"name": "13_mobile_chromium_wheel_picker_light", "audit": {"innerChecks": {"wheelLensAlignment": {"rowCount": 5, "lensHeight": 40.0, "itemHeight": 40.0, "lensInsideViewport": True, "deltaY": 0.0}}}},
            {"name": "14_mobile_chromium_pcbackup_guidance_light", "audit": {"innerChecks": {"brandLogo": valid_brand_logo}}},
        ]
        self.assertEqual(vw_mod.validate_expected_inner_checks(valid_captures), [])

        bad_pill = [{"name": "01a_pc_app_hub_official_alert_light", "audit": {"innerChecks": {"officialPillAlignment": {"symmetricPadding": False, "maxDeltaY": 1.0}}}} if c["name"] == "01a_pc_app_hub_official_alert_light" else c for c in valid_captures]
        self.assertTrue(any("officialPillAlignment" in m for m in vw_mod.validate_expected_inner_checks(bad_pill)))

        bad_strip = [{"name": "03_pc_app_shadow_dm_normal_light", "audit": {"innerChecks": {**valid_dm_inner, "statusStripAlignment": {"stripCount": 1, "maxRowCenterDeltaY": 4.2}}}} if c["name"] == "03_pc_app_shadow_dm_normal_light" else c for c in valid_captures]
        self.assertTrue(any("statusStripAlignment" in m for m in vw_mod.validate_expected_inner_checks(bad_strip)))

        bad_ups = [{"name": "04_pc_app_shadow_dm_ups_emergency_dark", "audit": {"innerChecks": {**valid_dm_inner, "upsCountdownLayout": {**valid_ups_layout, "countdownFullWidth": False}}}} if c["name"] == "04_pc_app_shadow_dm_ups_emergency_dark" else c for c in valid_captures]
        self.assertTrue(any("upsCountdownLayout" in m for m in vw_mod.validate_expected_inner_checks(bad_ups)))

        missing_wheel = [{"name": "13_mobile_chromium_wheel_picker_light", "audit": {"innerChecks": {}}} if c["name"] == "13_mobile_chromium_wheel_picker_light" else c for c in valid_captures]
        self.assertTrue(any("missing wheelLensAlignment probe" in m for m in vw_mod.validate_expected_inner_checks(missing_wheel)))

        misaligned = [{"name": "13_mobile_chromium_wheel_picker_light", "audit": {"innerChecks": {"wheelLensAlignment": {"rowCount": 5, "lensHeight": 40.0, "itemHeight": 40.0, "lensInsideViewport": True, "deltaY": 6.5}}}} if c["name"] == "13_mobile_chromium_wheel_picker_light" else c for c in valid_captures]
        self.assertTrue(any("deltaY" in m for m in vw_mod.validate_expected_inner_checks(misaligned)))

        bad_brand = [{"name": "05_pc_app_inline_dockerctl_light", "audit": {"innerChecks": {"brandLogo": {**valid_brand_logo, "hasSpanLogo": True, "centerDeltaY": 6.0}}}} if c["name"] == "05_pc_app_inline_dockerctl_light" else c for c in valid_captures]
        self.assertTrue(any("brandLogo" in m for m in vw_mod.validate_expected_inner_checks(bad_brand)))

        bad_auth_width = [{"name": "08a_desktop_chromium_lan_reset_light", "audit": {"innerChecks": {"lanAuthCard": {"width": 250.0}}}} if c["name"] == "08a_desktop_chromium_lan_reset_light" else c for c in valid_captures]
        self.assertTrue(any("lanAuthCard" in m for m in vw_mod.validate_expected_inner_checks(bad_auth_width)))


if __name__ == "__main__":
    unittest.main()
