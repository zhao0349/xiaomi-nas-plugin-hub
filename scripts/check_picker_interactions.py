#!/usr/bin/env python3
"""Synthetic component keyboard and scroll regression checks for the frontend gate."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.chromium_cdp import (
    CDPClient,
    WAIT_FOR_JS,
    launch_chromium,
    serve_fixture_dir,
    terminate_process,
)
from scripts.picker_checks.desktop_checks import (
    _check_desktop_nvr_fullscreen_bar,
    _check_desktop_picker_and_diagnostics,
    _check_songloft_and_nvr_busy_flows,
)
from scripts.picker_checks.mobile_checks import (
    _check_mobile_modal_focus_traps,
    _check_mobile_nvr_fullscreen_and_wheel,
    _check_mobile_nvr_picker_and_folder_browser,
)
from scripts.picker_checks.page import _PickerPage
from scripts.picker_checks.workbench_checks import (
    _check_desktop_skiplink,
    _check_micloudbackup_flows,
    _check_modal_recovery_and_account_modals,
    _check_songloft_reorder_focus_and_live_region,
)

# Preserve shared process cleanup import used by tests/test_frontend_build_gate.py.
_terminate_process = terminate_process

_FIXTURE_ENTRY = Path(__file__).resolve().parent / 'picker_checks' / 'fixture.tsx'
_SHARED_CSS_ENTRY = "\n".join(
    f'@import "./{path}";'
    for path in (
        'frontend/src/index.css',
        'frontend/src/components/AdaptivePicker.css',
        'frontend/src/components/FolderBrowserModal.css',
        'frontend/src/components/HyperGlassNumberInput.css',
        'frontend/src/components/NotificationBell.css',
        'frontend/src/components/SegmentedControl.css',
        'frontend/src/components/TimePicker.css',
        'frontend/src/components/ToastBanner.css',
        'frontend/src/components/WorkbenchErrorState.css',
        'frontend/src/workbenches/micloudbackup/micloudbackup.css',
        'frontend/src/workbenches/micloudbackup/BatchManageTasksModal.css',
        'frontend/src/workbenches/micloudbackup/AccountModals.css',
        'frontend/src/workbenches/micloudbackup/FailedItemsModal.css',
        'frontend/src/workbenches/micloudbackup/VerifyModal.css',
        'frontend/src/workbenches/songloft/songloft.css',
        'frontend/src/workbenches/songloft/library-manager.css',
        'adapters/nvr/frontend/components/NvrWorkbench.css',
        'adapters/nvr/frontend/components/nvrTimeline.css',
        'adapters/nvr/frontend/components/nvrPlayerControls.css',
        'adapters/nvr/frontend/components/NvrRecordingMode.css',
    )
)


def _build_fixture_bundle(repo_root: Path, output_path: Path) -> None:
    """Bundle shared frontend CSS and scripts/picker_checks/fixture.tsx with esbuild."""
    entry_rel = str(_FIXTURE_ENTRY.relative_to(repo_root)).replace('\\', '/')
    payload = json.dumps({
        'cssEntry': _SHARED_CSS_ENTRY,
        'entryRel': entry_rel,
        'waitForJs': WAIT_FOR_JS,
    }).encode('utf-8')
    build_script = (
        "const fs = require('fs');"
        "const esbuild = require('esbuild');"
        "const cfg = JSON.parse(fs.readFileSync(0, 'utf8'));"
        "const cssRes = esbuild.buildSync({"
        "stdin:{contents:cfg.cssEntry,loader:'css',resolveDir:process.cwd()},"
        "bundle:true,write:false,minify:false});"
        "const jsRes = esbuild.buildSync({"
        "entryPoints:[cfg.entryRel],"
        "bundle:true,write:false,"
        "loader:{'.css':'text','.svg':'dataurl'},"
        "jsx:'automatic',"
        "banner:{js:cfg.waitForJs},"
        "define:{'process.env.NODE_ENV':'\"production\"','__FIXTURE_CSS__':JSON.stringify(cssRes.outputFiles[0].text)}"
        "});"
        "process.stdout.write(jsRes.outputFiles[0].text);"
    )
    with output_path.open('wb') as bundle:
        subprocess.run(['node', '-e', build_script], cwd=repo_root, input=payload, stdout=bundle, check=True)


def _run_picker_pass(cdp: CDPClient, filename: str, fixture_url: str) -> None:
    """Run all mobile and desktop interaction checks for a single fixture document."""
    page = _PickerPage(cdp, filename, fixture_url)
    page.set_viewport(390, 844, mobile=True, touch=True)
    _check_mobile_nvr_picker_and_folder_browser(page)
    _check_mobile_modal_focus_traps(page)
    _check_mobile_nvr_fullscreen_and_wheel(page)

    page.set_viewport(1000, 840, mobile=False, touch=False)
    _check_desktop_picker_and_diagnostics(page)
    _check_desktop_nvr_fullscreen_bar(page)
    _check_songloft_and_nvr_busy_flows(page)
    _check_micloudbackup_flows(page)
    _check_modal_recovery_and_account_modals(page)
    _check_songloft_reorder_focus_and_live_region(page)
    _check_desktop_skiplink(page)


def check_picker_interactions(cdp: CDPClient, repo_root: Path, fixture_dir: Path, fixture_url: str) -> None:
    """Exercise production components in a standalone DOM and managed-plugin ShadowRoot concurrently."""
    fixture_dir.mkdir()
    for filename in ('document.html', 'shadow.html'):
        (fixture_dir / filename).write_text(
            '<meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            '<meta name="plugin-base-path" content=""><link rel="icon" href="data:,">'
            '<body><script src="fixture.js"></script>',
            encoding='utf-8',
        )

    with ExitStack() as stack:
        shadow_root = Path(stack.enter_context(
            tempfile.TemporaryDirectory(prefix='picker-shadow-', ignore_cleanup_errors=True)
        ))
        with ThreadPoolExecutor(max_workers=2) as pool:
            build_future = pool.submit(_build_fixture_bundle, repo_root, fixture_dir / 'fixture.js')
            shadow_cdp = launch_chromium(shadow_root, stack)
            build_future.result()

            doc_future = pool.submit(_run_picker_pass, cdp, 'document.html', fixture_url)
            shadow_future = pool.submit(_run_picker_pass, shadow_cdp, 'shadow.html', fixture_url)

            failures: list[tuple[str, BaseException]] = []
            for label, fut in (('document.html', doc_future), ('shadow.html', shadow_future)):
                try:
                    fut.result()
                except BaseException as exc:  # noqa: BLE001 - aggregate all worker failures
                    failures.append((label, exc))

        if shadow_cdp.console_errors:
            cdp.console_errors.extend(f'[shadow.html] {err}' for err in shadow_cdp.console_errors)
        if shadow_cdp.page_errors:
            cdp.page_errors.extend(f'[shadow.html] {err}' for err in shadow_cdp.page_errors)

        if failures:
            details = '; '.join(f'{label}: {type(exc).__name__}: {exc}' for label, exc in failures)
            raise AssertionError(f'Picker interaction checks failed ({details})') from failures[0][1]

    print('Picker keyboard and wheel regressions passed (document + ShadowRoot).')


def run_standalone(repo_root: Path = REPO_ROOT) -> None:
    """Launch headless Chromium, serve the bundled picker fixture, and run all checks."""
    with ExitStack() as stack:
        root = Path(stack.enter_context(
            tempfile.TemporaryDirectory(prefix='picker-interactions-', ignore_cleanup_errors=True)
        ))
        fixtures = root / 'ui-fixtures'
        fixtures.mkdir()
        fixture_origin = serve_fixture_dir(fixtures, stack)

        cdp = launch_chromium(root, stack)
        check_picker_interactions(cdp, repo_root, fixtures / 'picker', f'{fixture_origin}/picker')
        if cdp.console_errors or cdp.page_errors:
            raise AssertionError(
                f'Picker interactions reported browser errors: '
                f'console={cdp.console_errors!r}, page={cdp.page_errors!r}'
            )


def main() -> int:
    run_standalone()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
