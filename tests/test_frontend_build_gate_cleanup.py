#!/usr/bin/env python3
"""Focused fake-process tests for standalone Chromium cleanup order in test_frontend_build_gate."""
from __future__ import annotations

import errno
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import scripts.chromium_cdp as chromium_cdp_mod
import tests.test_frontend_build_gate as build_gate_mod


class _FakeProc:
    def __init__(self, events: list[str], *, wait_outcomes: list[Exception | int]) -> None:
        self._events = events
        self._wait_outcomes = list(wait_outcomes)
        self._returncode: int | None = None

    def poll(self) -> int | None:
        return self._returncode

    def terminate(self) -> None:
        self._events.append("proc.terminate")

    def kill(self) -> None:
        self._events.append("proc.kill")

    def wait(self, timeout: float | None = None) -> int:
        self._events.append(f"proc.wait({timeout})")
        outcome = self._wait_outcomes.pop(0) if self._wait_outcomes else 0
        if isinstance(outcome, Exception):
            raise outcome
        self._returncode = outcome
        return outcome


class _FakeResp:
    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return b'[{"type":"page","webSocketDebuggerUrl":"ws://127.0.0.1:9222/page/1"}]'


class _FakeOpener:
    def open(self, _url: str, timeout: float | None = None) -> _FakeResp:
        return _FakeResp()


class _RecordingTempDir:
    def __init__(
        self,
        events: list[str],
        real_tempdir: type[tempfile.TemporaryDirectory[str]],
        cleanup_outcomes: list[Exception | None] | None = None,
        **kwargs: object,
    ) -> None:
        self._events = events
        self._inner = real_tempdir(**kwargs)
        self._cleanup_outcomes = list(cleanup_outcomes or ())
        self.name = self._inner.name
        self.path = Path(self._inner.name)

    def cleanup(self) -> None:
        self._events.append("tempdir.cleanup")
        if self._cleanup_outcomes:
            outcome = self._cleanup_outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
        self._inner.cleanup()

    def force_cleanup(self) -> None:
        self._inner.cleanup()


class FrontendBuildGateChromiumCleanupTest(unittest.TestCase):
    def _run_with_fake_chrome(
        self,
        *,
        fail_on_navigate: bool = False,
        cleanup_outcomes: list[Exception | None] | None = None,
    ) -> tuple[list[str], list[float], Path]:
        events: list[str] = []
        sleeps: list[float] = []
        recorded_dirs: list[_RecordingTempDir] = []
        fake_proc = _FakeProc(
            events,
            wait_outcomes=[subprocess.TimeoutExpired(cmd="chrome", timeout=5.0), -9],
        )

        def fake_popen(cmd: list[str], **_kwargs: object) -> _FakeProc:
            user_data_arg = next(a for a in cmd if a.startswith("--user-data-dir="))
            prof = Path(user_data_arg.split("=", 1)[1])
            (prof / "DevToolsActivePort").write_text("9222\n/devtools/browser/test\n", encoding="utf-8")
            return fake_proc

        class _FakeCDP:
            def __init__(self, _ws_url: str) -> None:
                self._dom_fallback = False
                self._media_fallback = False

            def call(self, method: str, params: dict[str, object] | None = None) -> dict[str, object]:
                if fail_on_navigate and method == "Page.navigate":
                    raise RuntimeError("simulated navigate failure")
                if method == "Emulation.setEmulatedMedia":
                    features = (params or {}).get("features") or []
                    self._media_fallback = bool(features)
                return {}

            def eval_js(self, expr: str) -> object:
                if "document.readyState === 'complete'" in expr or expr == "window.__shadowReady":
                    return True
                if "classList.add('no-backdrop-blur')" in expr or "setAttribute('data-glass-capability','fallback')" in expr:
                    self._dom_fallback = True
                    return None
                if "removeAttribute('data-glass-capability')" in expr:
                    self._dom_fallback = False
                    return None
                fallback = self._dom_fallback or self._media_fallback
                bg = "rgb(255, 255, 255)" if fallback else "rgba(255, 255, 255, 0.72)"
                snap = {
                    "padding": "36px 24px",
                    "borderRadius": "18px",
                    "borderTopWidth": "1px",
                    "textAlign": "center",
                    "backgroundColor": bg,
                    "color": "rgb(71, 85, 105)",
                    "backdropFilter": "none" if fallback else "blur(18px)",
                    "glass1": "rgba(255, 255, 255, 0.72)",
                    "glass1Fallback": "rgb(255, 255, 255)",
                    "textSecondary": "rgb(71, 85, 105)",
                }
                cd_snap = {
                    "trackHeight": "10px",
                    "fillBgImage": "linear-gradient(90deg, #ff3b30 0%, #ff6b57 100%)",
                    "textColor": "rgb(220, 38, 38)",
                    "dangerText": "rgb(220, 38, 38)",
                }
                return {"doc": snap, "shadow": dict(snap), "docCd": cd_snap, "dmShadowCd": dict(cd_snap)}

            def close(self) -> None:
                events.append("cdp.close")

        real_tempdir = tempfile.TemporaryDirectory

        def make_tempdir(**kw: object) -> _RecordingTempDir:
            td = _RecordingTempDir(events, real_tempdir, cleanup_outcomes=cleanup_outcomes, **kw)
            recorded_dirs.append(td)
            return td

        case = build_gate_mod.FrontendBuildGateTest("test_standalone_state_panel_css_dom_regression")
        try:
            with (
                mock.patch.object(build_gate_mod, "_skip_frontend_build_gate", return_value=False),
                mock.patch("scripts.chromium_cdp.find_chromium_binary", return_value="/usr/bin/fake-chrome"),
                mock.patch("scripts.chromium_cdp.CDPClient", _FakeCDP),
                mock.patch.object(build_gate_mod.subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(build_gate_mod.urllib.request, "build_opener", return_value=_FakeOpener()),
                mock.patch.object(chromium_cdp_mod.tempfile, "TemporaryDirectory", side_effect=make_tempdir),
                mock.patch.object(chromium_cdp_mod.time, "sleep", side_effect=sleeps.append),
            ):
                if fail_on_navigate:
                    with self.assertRaisesRegex(RuntimeError, "simulated navigate failure"):
                        case.test_standalone_state_panel_css_dom_regression()
                else:
                    case.test_standalone_state_panel_css_dom_regression()
        finally:
            for td in recorded_dirs:
                td.force_cleanup()
        self.assertEqual(len(recorded_dirs), 1)
        return events, sleeps, recorded_dirs[0].path

    def test_standalone_state_panel_cleanup_kills_and_reaps_before_tempdir_cleanup(self) -> None:
        events, sleeps, prof_path = self._run_with_fake_chrome(fail_on_navigate=False)
        self.assertEqual(
            events,
            ["cdp.close", "proc.terminate", "proc.wait(5.0)", "proc.kill", "proc.wait(5.0)", "tempdir.cleanup"],
        )
        self.assertEqual(sleeps, [])
        self.assertFalse(prof_path.exists())

    def test_standalone_state_panel_cleanup_kills_and_reaps_on_error(self) -> None:
        events, sleeps, prof_path = self._run_with_fake_chrome(fail_on_navigate=True)
        self.assertEqual(
            events,
            ["cdp.close", "proc.terminate", "proc.wait(5.0)", "proc.kill", "proc.wait(5.0)", "tempdir.cleanup"],
        )
        self.assertEqual(sleeps, [])
        self.assertFalse(prof_path.exists())

    def test_standalone_state_panel_cleanup_retries_transient_enotempty_after_reap(self) -> None:
        transient = OSError(errno.ENOTEMPTY, "Directory not empty", "Default")
        events, sleeps, prof_path = self._run_with_fake_chrome(cleanup_outcomes=[transient, transient, None])
        self.assertEqual(
            events,
            [
                "cdp.close",
                "proc.terminate",
                "proc.wait(5.0)",
                "proc.kill",
                "proc.wait(5.0)",
                "tempdir.cleanup",
                "tempdir.cleanup",
                "tempdir.cleanup",
            ],
        )
        self.assertEqual(sleeps, [0.05, 0.1])
        self.assertFalse(prof_path.exists())

    def test_standalone_state_panel_cleanup_raises_persistent_enotempty(self) -> None:
        persistent = OSError(errno.ENOTEMPTY, "Directory not empty", "Default")
        with self.assertRaises(OSError) as caught:
            self._run_with_fake_chrome(cleanup_outcomes=[persistent] * 4)
        self.assertIs(caught.exception, persistent)

        # Verify bounded retry count (4 attempts, 3 sleeps) directly on the shared helper.
        events: list[str] = []
        sleeps: list[float] = []
        real_tempdir = tempfile.TemporaryDirectory
        holder: list[_RecordingTempDir] = []

        def make_tempdir(**kw: object) -> _RecordingTempDir:
            td = _RecordingTempDir(events, real_tempdir, cleanup_outcomes=[persistent] * 4, **kw)
            holder.append(td)
            return td

        try:
            with (
                mock.patch.object(chromium_cdp_mod.tempfile, "TemporaryDirectory", side_effect=make_tempdir),
                mock.patch.object(chromium_cdp_mod.time, "sleep", side_effect=sleeps.append),
                self.assertRaises(OSError) as direct_caught,
            ):
                with chromium_cdp_mod.chrome_profile_dir(prefix="state-panel-css-"):
                    pass
            self.assertIs(direct_caught.exception, persistent)
            self.assertEqual(events, ["tempdir.cleanup"] * 4)
            self.assertEqual(sleeps, [0.05, 0.1, 0.2])
        finally:
            for td in holder:
                td.force_cleanup()

    def test_standalone_state_panel_cleanup_does_not_retry_non_enotempty(self) -> None:
        denied = OSError(errno.EACCES, "Permission denied", "Default")
        events: list[str] = []
        sleeps: list[float] = []
        real_tempdir = tempfile.TemporaryDirectory
        holder: list[_RecordingTempDir] = []

        def make_tempdir(**kw: object) -> _RecordingTempDir:
            td = _RecordingTempDir(events, real_tempdir, cleanup_outcomes=[denied, None], **kw)
            holder.append(td)
            return td

        try:
            with (
                mock.patch.object(chromium_cdp_mod.tempfile, "TemporaryDirectory", side_effect=make_tempdir),
                mock.patch.object(chromium_cdp_mod.time, "sleep", side_effect=sleeps.append),
                self.assertRaises(OSError) as direct_caught,
            ):
                with chromium_cdp_mod.chrome_profile_dir(prefix="state-panel-css-"):
                    pass
            self.assertIs(direct_caught.exception, denied)
            self.assertEqual(events, ["tempdir.cleanup"])
            self.assertEqual(sleeps, [])
        finally:
            for td in holder:
                td.force_cleanup()

        with self.assertRaises(OSError) as caught:
            self._run_with_fake_chrome(cleanup_outcomes=[denied])
        self.assertIs(caught.exception, denied)


if __name__ == "__main__":
    unittest.main()
