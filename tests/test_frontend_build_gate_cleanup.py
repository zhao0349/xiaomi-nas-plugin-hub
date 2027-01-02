#!/usr/bin/env python3
"""Focused fake-process tests for standalone Chromium cleanup order in test_frontend_build_gate."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
    def __init__(self, events: list[str], real_tempdir: type[tempfile.TemporaryDirectory[str]], **kwargs: object) -> None:
        self._events = events
        self._inner = real_tempdir(**kwargs)

    def __enter__(self) -> str:
        return self._inner.__enter__()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._events.append("tempdir.cleanup")
        self._inner.__exit__(exc_type, exc, tb)


class FrontendBuildGateChromiumCleanupTest(unittest.TestCase):
    def _run_with_fake_chrome(self, *, fail_on_navigate: bool = False) -> list[str]:
        events: list[str] = []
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
                self._fallback = False

            def call(self, method: str, params: dict[str, object] | None = None) -> dict[str, object]:
                if fail_on_navigate and method == "Page.navigate":
                    raise RuntimeError("simulated navigate failure")
                if method == "Emulation.setEmulatedMedia":
                    features = (params or {}).get("features") or []
                    self._fallback = bool(features)
                return {}

            def eval_js(self, expr: str) -> object:
                if "document.readyState === 'complete'" in expr or expr == "window.__shadowReady":
                    return True
                if "classList.add('no-backdrop-blur')" in expr or "setAttribute('data-glass-capability','fallback')" in expr:
                    self._fallback = True
                    return None
                if "removeAttribute('data-glass-capability')" in expr:
                    self._fallback = False
                    return None
                bg = "rgb(255, 255, 255)" if self._fallback else "rgba(255, 255, 255, 0.72)"
                snap = {
                    "padding": "36px 24px",
                    "borderRadius": "18px",
                    "borderTopWidth": "1px",
                    "textAlign": "center",
                    "backgroundColor": bg,
                    "color": "rgb(71, 85, 105)",
                    "backdropFilter": "none" if self._fallback else "blur(18px)",
                    "glass1": "rgba(255, 255, 255, 0.72)",
                    "glass1Fallback": "rgb(255, 255, 255)",
                    "textSecondary": "rgb(71, 85, 105)",
                }
                return {"doc": snap, "shadow": dict(snap)}

            def close(self) -> None:
                events.append("cdp.close")

        real_tempdir = tempfile.TemporaryDirectory
        case = build_gate_mod.FrontendBuildGateTest("test_standalone_state_panel_css_dom_regression")
        with (
            mock.patch.object(build_gate_mod, "_skip_frontend_build_gate", return_value=False),
            mock.patch("scripts.chromium_cdp.find_chromium_binary", return_value="/usr/bin/fake-chrome"),
            mock.patch("scripts.chromium_cdp.CDPClient", _FakeCDP),
            mock.patch.object(build_gate_mod.subprocess, "Popen", side_effect=fake_popen),
            mock.patch.object(build_gate_mod.urllib.request, "build_opener", return_value=_FakeOpener()),
            mock.patch.object(
                build_gate_mod.tempfile,
                "TemporaryDirectory",
                side_effect=lambda **kw: _RecordingTempDir(events, real_tempdir, **kw),
            ),
        ):
            if fail_on_navigate:
                with self.assertRaisesRegex(RuntimeError, "simulated navigate failure"):
                    case.test_standalone_state_panel_css_dom_regression()
            else:
                case.test_standalone_state_panel_css_dom_regression()
        return events

    def test_standalone_state_panel_cleanup_kills_and_reaps_before_tempdir_cleanup(self) -> None:
        events = self._run_with_fake_chrome(fail_on_navigate=False)
        self.assertEqual(
            events,
            ["cdp.close", "proc.terminate", "proc.wait(5.0)", "proc.kill", "proc.wait(5.0)", "tempdir.cleanup"],
        )

    def test_standalone_state_panel_cleanup_kills_and_reaps_on_error(self) -> None:
        events = self._run_with_fake_chrome(fail_on_navigate=True)
        self.assertEqual(
            events,
            ["cdp.close", "proc.terminate", "proc.wait(5.0)", "proc.kill", "proc.wait(5.0)", "tempdir.cleanup"],
        )


if __name__ == "__main__":
    unittest.main()
