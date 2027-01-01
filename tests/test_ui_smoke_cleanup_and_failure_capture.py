#!/usr/bin/env python3
"""Focused synthetic tests for picker CLI cleanup and UI smoke strict-failure screenshots."""
from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from scripts import check_picker_interactions as picker_mod
from scripts import ui_smoke_walkthrough as smoke_mod


class _FakeServer:
    def __init__(self, events: list[str]) -> None:
        self.server_port = 43210
        self._events = events
        self._stopped = threading.Event()

    def serve_forever(self) -> None:
        self._events.append("server.serve_forever")
        self._stopped.wait(timeout=2.0)

    def shutdown(self) -> None:
        self._events.append("server.shutdown")
        self._stopped.set()

    def server_close(self) -> None:
        self._events.append("server.close")


class _FakeProc:
    def __init__(
        self,
        events: list[str],
        *,
        terminate_exc: Exception | None = None,
        wait_outcomes: list[Exception | int] | None = None,
    ) -> None:
        self._events = events
        self._terminate_exc = terminate_exc
        self._wait_outcomes = list(wait_outcomes) if wait_outcomes is not None else [0]
        self._returncode: int | None = None

    def poll(self) -> int | None:
        return self._returncode

    def terminate(self) -> None:
        self._events.append("proc.terminate")
        if self._terminate_exc is not None:
            raise self._terminate_exc

    def kill(self) -> None:
        self._events.append("proc.kill")

    def wait(self, timeout: float | None = None) -> int:
        self._events.append(f"proc.wait({timeout})")
        outcome = self._wait_outcomes.pop(0) if self._wait_outcomes else 0
        if isinstance(outcome, Exception):
            raise outcome
        self._returncode = outcome
        return outcome


class PickerStandaloneCleanupTest(unittest.TestCase):
    def test_terminate_process_kills_and_waits_again_on_timeout(self) -> None:
        events: list[str] = []
        proc = _FakeProc(
            events,
            wait_outcomes=[subprocess.TimeoutExpired(cmd="chrome", timeout=5.0), 0],
        )
        picker_mod._terminate_process(proc, timeout=5.0)
        self.assertEqual(
            events,
            ["proc.terminate", "proc.wait(5.0)", "proc.kill", "proc.wait(5.0)"],
        )
        # Subsequent cleanup invocation is a no-op once reaped.
        picker_mod._terminate_process(proc, timeout=5.0)
        self.assertEqual(len(events), 4)

    def test_run_standalone_still_cleans_up_server_when_proc_terminate_raises(self) -> None:
        events: list[str] = []
        fake_srv = _FakeServer(events)
        fake_proc = _FakeProc(events, terminate_exc=RuntimeError("terminate failed"))

        def fake_popen(cmd: list[str], **_kwargs: object) -> _FakeProc:
            user_data_arg = next(a for a in cmd if a.startswith("--user-data-dir="))
            prof = Path(user_data_arg.split("=", 1)[1])
            (prof / "DevToolsActivePort").write_text("9222\n/devtools/browser/test\n", encoding="utf-8")
            return fake_proc

        class _FakeResp:
            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_args: object) -> None:
                return None

            def read(self) -> bytes:
                return b'[{"type":"page","webSocketDebuggerUrl":"ws://127.0.0.1:9222/page/1"}]'

        class _FakeCDP:
            def __init__(self, _ws_url: str) -> None:
                self.console_errors: list[str] = []
                self.page_errors: list[str] = []

            def call(self, _method: str, _params: object = None) -> None:
                return None

            def close(self) -> None:
                events.append("cdp.close")

        with (
            mock.patch.object(picker_mod, "find_chromium_binary", return_value="/usr/bin/fake-chrome"),
            mock.patch.object(picker_mod, "ThreadingHTTPServer", return_value=fake_srv),
            mock.patch.object(picker_mod.subprocess, "Popen", side_effect=fake_popen),
            mock.patch.object(picker_mod, "_NO_PROXY_OPEN", return_value=_FakeResp()),
            mock.patch.object(picker_mod, "CDPClient", _FakeCDP),
            mock.patch.object(picker_mod, "check_picker_interactions", return_value=None),
        ):
            with self.assertRaisesRegex(RuntimeError, "terminate failed"):
                picker_mod.run_standalone()

        self.assertIn("cdp.close", events)
        self.assertIn("proc.terminate", events)
        self.assertIn("server.shutdown", events)
        self.assertIn("server.close", events)
        self.assertLess(events.index("cdp.close"), events.index("proc.terminate"))
        self.assertLess(events.index("proc.terminate"), events.index("server.shutdown"))
        self.assertLess(events.index("server.shutdown"), events.index("server.close"))

    def test_run_standalone_cleans_up_all_resources_when_check_fails(self) -> None:
        events: list[str] = []
        fake_srv = _FakeServer(events)
        fake_proc = _FakeProc(
            events,
            wait_outcomes=[subprocess.TimeoutExpired(cmd="chrome", timeout=5.0), 0],
        )

        def fake_popen(cmd: list[str], **_kwargs: object) -> _FakeProc:
            user_data_arg = next(a for a in cmd if a.startswith("--user-data-dir="))
            prof = Path(user_data_arg.split("=", 1)[1])
            (prof / "DevToolsActivePort").write_text("9222\n/devtools/browser/test\n", encoding="utf-8")
            return fake_proc

        class _FakeResp:
            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_args: object) -> None:
                return None

            def read(self) -> bytes:
                return b'[{"type":"page","webSocketDebuggerUrl":"ws://127.0.0.1:9222/page/1"}]'

        class _FakeCDP:
            def __init__(self, _ws_url: str) -> None:
                self.console_errors: list[str] = []
                self.page_errors: list[str] = []

            def call(self, _method: str, _params: object = None) -> None:
                return None

            def close(self) -> None:
                events.append("cdp.close")

        with (
            mock.patch.object(picker_mod, "find_chromium_binary", return_value="/usr/bin/fake-chrome"),
            mock.patch.object(picker_mod, "ThreadingHTTPServer", return_value=fake_srv),
            mock.patch.object(picker_mod.subprocess, "Popen", side_effect=fake_popen),
            mock.patch.object(picker_mod, "_NO_PROXY_OPEN", return_value=_FakeResp()),
            mock.patch.object(picker_mod, "CDPClient", _FakeCDP),
            mock.patch.object(picker_mod, "check_picker_interactions", side_effect=AssertionError("picker failed")),
        ):
            with self.assertRaisesRegex(AssertionError, "picker failed"):
                picker_mod.run_standalone()

        self.assertEqual(
            [e for e in events if e != "server.serve_forever"],
            [
                "cdp.close",
                "proc.terminate",
                "proc.wait(5.0)",
                "proc.kill",
                "proc.wait(5.0)",
                "server.shutdown",
                "server.close",
            ],
        )


class UiSmokeStrictFailureScreenshotTest(unittest.TestCase):
    def _clean_summary(self) -> dict[str, object]:
        summary: dict[str, object] = {flag: True for flag in smoke_mod.STRICT_FLAG_KEYS}
        summary.update(
            {
                "consoleErrors": [],
                "pageErrors": [],
                "innerCheckFailures": [],
                "captures": [
                    {
                        "name": "01_pc_app_hub_light",
                        "environment": "pc_xiaomi_app",
                        "screenshot": None,
                        "audit": {
                            "horizontalOverflowPx": 0,
                            "unlabeledControls": [],
                            "clippedButtons": [],
                            "contrastWarnings": [],
                        },
                    }
                ],
            }
        )
        return summary

    def test_strict_flag_count_is_preserved(self) -> None:
        self.assertEqual(len(smoke_mod.STRICT_FLAG_KEYS), 30)

    def test_confirmation_checks_are_strict_failures(self) -> None:
        for flag in ("webdavConfirmDeleteVerified", "mobileModalToastAvoidanceVerified"):
            with self.subTest(flag=flag):
                self.assertIn(flag, smoke_mod.STRICT_FLAG_KEYS)
                summary = self._clean_summary()
                self.assertFalse(smoke_mod._has_strict_failure(summary))
                summary[flag] = False
                self.assertTrue(smoke_mod._has_strict_failure(summary))

    def test_strict_flag_false_with_clean_audits_captures_single_diagnostic_png(self) -> None:
        summary = self._clean_summary()
        summary["mobileDownloadWrapVerified"] = False
        calls: list[tuple[Path, bool]] = []

        class _FakeCDP:
            def screenshot(self, path: Path, *, full_page: bool = False) -> None:
                calls.append((path, full_page))
                path.write_bytes(b"\x89PNG\r\n\x1a\n")

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            diag = smoke_mod._capture_diagnostic_screenshot_if_needed(
                _FakeCDP(),
                out_dir,
                summary,
                capture_screenshots=False,
            )
            expected = out_dir / "failure_strict.png"
            self.assertEqual(diag, expected)
            self.assertTrue(expected.is_file())
            self.assertEqual(calls, [(expected, False)])
            self.assertEqual(summary.get("failureScreenshot"), str(expected))

    def test_passing_run_captures_no_diagnostic_png(self) -> None:
        summary = self._clean_summary()
        calls: list[tuple[Path, bool]] = []

        class _FakeCDP:
            def screenshot(self, path: Path, *, full_page: bool = False) -> None:
                calls.append((path, full_page))

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            diag = smoke_mod._capture_diagnostic_screenshot_if_needed(
                _FakeCDP(),
                out_dir,
                summary,
                capture_screenshots=False,
            )
            self.assertIsNone(diag)
            self.assertEqual(calls, [])
            self.assertNotIn("failureScreenshot", summary)

    def test_existing_probe_failure_png_skips_duplicate_diagnostic_png(self) -> None:
        summary = self._clean_summary()
        summary["hubMoreMenuVerified"] = False
        summary["captures"][0]["screenshot"] = "/tmp/01_pc_app_hub_light.png"
        calls: list[tuple[Path, bool]] = []

        class _FakeCDP:
            def screenshot(self, path: Path, *, full_page: bool = False) -> None:
                calls.append((path, full_page))

        with tempfile.TemporaryDirectory() as tmp:
            diag = smoke_mod._capture_diagnostic_screenshot_if_needed(
                _FakeCDP(),
                Path(tmp),
                summary,
                capture_screenshots=False,
            )
            self.assertIsNone(diag)
            self.assertEqual(calls, [])

    def test_full_capture_mode_skips_extra_diagnostic_png(self) -> None:
        summary = self._clean_summary()
        summary["hubMoreMenuVerified"] = False
        calls: list[tuple[Path, bool]] = []

        class _FakeCDP:
            def screenshot(self, path: Path, *, full_page: bool = False) -> None:
                calls.append((path, full_page))

        with tempfile.TemporaryDirectory() as tmp:
            diag = smoke_mod._capture_diagnostic_screenshot_if_needed(
                _FakeCDP(),
                Path(tmp),
                summary,
                capture_screenshots=True,
            )
            self.assertIsNone(diag)
            self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
