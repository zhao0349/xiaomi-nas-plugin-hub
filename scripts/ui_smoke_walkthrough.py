#!/usr/bin/env python3
"""Headless Chromium UI smoke walkthrough & basic a11y/geometry audit harness across 4 client modes."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import shutil
import sys
import tempfile
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.chromium_cdp import find_chromium_binary, launch_chromium, serve_fixture_dir
from scripts.ui_smoke_session import BrowserWalkthroughSession as BrowserWalkthroughSession
from scripts.ui_smoke.checks import (
    AUDIT_PROBE_JS as AUDIT_PROBE_JS,
    PLUGIN_BRAND_SCREENS,
    STRICT_FLAG_KEYS as STRICT_FLAG_KEYS,
    _WalkthroughSession,
    _capture_diagnostic_screenshot_if_needed,
    _has_strict_failure,
    validate_expected_inner_checks as validate_expected_inner_checks,
    verify_lan_diagnostics_zip as verify_lan_diagnostics_zip,
    verify_update_check_focus as verify_update_check_focus,
)
from scripts.ui_smoke.env_lan import (
    _run_env3_desktop_lan_workbenches,
    _run_env4_mobile_chromium,
)
from scripts.ui_smoke.env_xiaomi import (
    _run_env1_pc_xiaomi_app,
    _run_env2_mobile_xiaomi_app,
)
from scripts.ui_smoke.fixtures import (
    AppGatewayHandler as AppGatewayHandler,
    AppGatewayServer as AppGatewayServer,
    MockDeviceMonitorBackend as MockDeviceMonitorBackend,
    WalkthroughCloudGateway as WalkthroughCloudGateway,
    WalkthroughDownloadDriver as WalkthroughDownloadDriver,
    WalkthroughUps as WalkthroughUps,
    start_walkthrough_cluster,
)
from scripts.ui_smoke.loader import (
    PLUGIN_BACKEND_REGISTRY as PLUGIN_BACKEND_REGISTRY,
    build_walkthrough_fixture as build_walkthrough_fixture,
    load_plugin_backend_module as load_plugin_backend_module,
)


def run_walkthrough(output_dir: Path, capture_screenshots: bool = False) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    chrome_bin = find_chromium_binary()
    with tempfile.TemporaryDirectory(prefix="ui-smoke-") as tmp, ExitStack() as stack:
        root = Path(tmp)
        installer = build_walkthrough_fixture(root)
        cluster = start_walkthrough_cluster(root, installer, stack)

        # Give synthetic pages a real, isolated storage origin. Only serve the fixture files.
        fixtures = root / "ui-fixtures"
        for name in (
            "tests/webapp_shell_copy.html",
            "hub/web/styles.css",
            "hub/web/webapp-shell.css",
            "hub/web/webapp-shell.js",
        ):
            (fixtures / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO_ROOT / name, fixtures / name)
        fixture_origin = serve_fixture_dir(fixtures, stack)

        cdp = launch_chromium(root, stack, chrome_bin=chrome_bin)
        session = _WalkthroughSession(
            cdp=cdp,
            gw_port=cluster.gw_port,
            lan_port=cluster.lan_port,
            fixture_origin=fixture_origin,
            output_dir=output_dir,
            capture_screenshots=capture_screenshots,
            root=root,
            installer=installer,
            dm_b=cluster.dm_b,
            finish_pull=cluster.finish_pull,
            cache_attached=cluster.cache_attached,
            finish_webdav_copy=cluster.finish_webdav_copy,
            qb_driver=cluster.qb_driver,
            active_task=cluster.active_task,
            gw_115=cluster.gw_115,
            nvr_sandbox=cluster.nvr_sandbox,
            nvr_engine=cluster.nvr_engine,
            password=cluster.password,
        )
        try:
            env1 = _run_env1_pc_xiaomi_app(session)
            _run_env2_mobile_xiaomi_app(session)
            env3 = _run_env3_desktop_lan_workbenches(session, hub_slider_ok=bool(env1["_hub_slider_ok"]))
            env4 = _run_env4_mobile_chromium(session, nvr_shadow_ok=bool(env1["_nvr_shadow_ok"]))

            inner_failures = validate_expected_inner_checks(session.captures)
            mx_logo_err = env3["_mx_logo_err"]
            ali_logo_err = env3["_ali_logo_err"]
            for extra_err in (mx_logo_err, ali_logo_err):
                if extra_err is not None:
                    inner_failures.append(extra_err)
            plugin_brand_icons_ok = (
                mx_logo_err is None
                and ali_logo_err is None
                and not any(
                    "brandLogo" in err or any(err.startswith(f"{s}:") for s in PLUGIN_BRAND_SCREENS)
                    for err in inner_failures
                )
            )
            lan_auth_card_width_ok = not any(
                "lanAuthCard" in err
                or err.startswith("08_desktop_chromium_lan_login_light:")
                or err.startswith("08a_desktop_chromium_lan_reset_light:")
                for err in inner_failures
            )

            summary = {
                "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "chromeBinary": chrome_bin,
                "captureCount": len(session.captures),
                "iframeSingleTopbarVerified": env1["iframeSingleTopbarVerified"],
                "iframeWorkbenchReturnClosed": env1["iframeWorkbenchReturnClosed"],
                "nestedEscapeSingleLayerDismissal": env3["nestedEscapeSingleLayerDismissal"],
                "hubMoreMenuVerified": env1["hubMoreMenuVerified"],
                "desktopMicroAppScrollVerified": env1["desktopMicroAppScrollVerified"],
                "chartPopoverVerified": env1["chartPopoverVerified"],
                "modalBlurAndZeroJitterVerified": env3["modalBlurAndZeroJitterVerified"],
                "folderBrowserHierarchyVerified": env3["folderBrowserHierarchyVerified"],
                "downloadNatCheckboxVerified": env3["downloadNatCheckboxVerified"],
                "pcbackupCompanionAndPairingVerified": env4["pcbackupCompanionAndPairingVerified"],
                "glassButtonsVerified": env3["glassButtonsVerified"],
                "springSliderVerified": env3["springSliderVerified"],
                "officialMonitorVerified": env1["officialMonitorVerified"],
                "semanticCapacityCopyVerified": env1["semanticCapacityCopyVerified"],
                "noWaitingRateCopyVerified": env3["noWaitingRateCopyVerified"],
                "dockerVolumesNetworksVerified": env3["dockerVolumesNetworksVerified"],
                "webdavEditConnVerified": env3["webdavEditConnVerified"],
                "webdavAutoCompletionVerified": env3["webdavAutoCompletionVerified"],
                "webdavConfirmDeleteVerified": env3["webdavConfirmDeleteVerified"],
                "downloadErrorStateVerified": env3["downloadErrorStateVerified"],
                "nvrWorkbenchVerified": env4["nvrWorkbenchVerified"],
                "pluginBrandIconsVerified": plugin_brand_icons_ok,
                "lanAuthCardWidthVerified": lan_auth_card_width_ok,
                "sliderNoOverflowVerified": env1["sliderNoOverflowVerified"],
                "pluginInfoStorageVerified": env3["pluginInfoStorageVerified"],
                "pinnedIndicatorAndToastVerified": env3["pinnedIndicatorAndToastVerified"],
                "mobileDockerImagesWrapVerified": env4["mobileDockerImagesWrapVerified"],
                "mobileDownloadWrapVerified": env4["mobileDownloadWrapVerified"],
                "mobileModalToastAvoidanceVerified": env4["mobileModalToastAvoidanceVerified"],
                "mobilePickerFullscreenVerified": env4["mobilePickerFullscreenVerified"],
                "consoleErrors": cdp.console_errors,
                "pageErrors": cdp.page_errors,
                "innerCheckFailures": inner_failures,
                "captures": session.captures,
            }
            _capture_diagnostic_screenshot_if_needed(
                cdp,
                output_dir,
                summary,
                capture_screenshots=capture_screenshots,
            )
            (output_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            return summary
        except Exception:
            try:
                cdp.screenshot(output_dir / "failure_crash.png", full_page=False)
            except Exception:
                pass
            raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path(tempfile.gettempdir()) / "ui-smoke-screenshots")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--capture-screenshots", action="store_true")
    args = parser.parse_args()
    summary = run_walkthrough(args.output_dir, capture_screenshots=args.capture_screenshots)
    ov = sum(1 for c in summary["captures"] if c["audit"]["horizontalOverflowPx"] > 0)
    un = sum(len(c["audit"]["unlabeledControls"]) for c in summary["captures"])
    cl = sum(len(c["audit"]["clippedButtons"]) for c in summary["captures"])
    cw = sum(len(c["audit"]["contrastWarnings"]) for c in summary["captures"])
    in_fail = list(summary.get("innerCheckFailures") or [])
    print(json.dumps({
        "captureCount": summary["captureCount"],
        **{k: summary[k] for k in STRICT_FLAG_KEYS},
        "consoleErrorCount": len(summary["consoleErrors"]),
        "pageErrorCount": len(summary["pageErrors"]),
        "overflowScreens": ov,
        "unlabeledControlInstances": un,
        "clippedButtonInstances": cl,
        "contrastWarningInstances": cw,
        "innerCheckFailureCount": len(in_fail),
        "innerCheckFailures": in_fail,
        "summaryFile": str(args.output_dir / "summary.json"),
    }, ensure_ascii=False, indent=2))
    if args.strict and _has_strict_failure(summary):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
