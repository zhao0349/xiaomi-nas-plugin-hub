#!/usr/bin/env python3
"""Focused synthetic tests for picker CLI cleanup and UI smoke strict-failure screenshots."""
from __future__ import annotations

from contextlib import ExitStack
import errno
from pathlib import Path
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from scripts import check_picker_interactions as picker_mod
from scripts import chromium_cdp as cdp_mod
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
        cdp_mod.terminate_process(proc, timeout=5.0)
        self.assertEqual(
            events,
            ["proc.terminate", "proc.wait(5.0)", "proc.kill", "proc.wait(5.0)"],
        )
        # Subsequent cleanup invocation is a no-op once reaped.
        cdp_mod.terminate_process(proc, timeout=5.0)
        self.assertEqual(len(events), 4)

    def test_launch_chromium_passes_extra_args_cwd_and_enable_domains(self) -> None:
        events: list[str] = []
        captured_cmds: list[list[str]] = []
        captured_cwds: list[object] = []
        enabled_domains: list[str] = []
        fake_proc = _FakeProc(events)

        def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProc:
            captured_cmds.append(list(cmd))
            captured_cwds.append(kwargs.get("cwd"))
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

            def call(self, method: str, _params: object = None) -> None:
                enabled_domains.append(method)

            def close(self) -> None:
                events.append("cdp.close")

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(cdp_mod, "find_chromium_binary", return_value="/usr/bin/fake-chrome"),
            mock.patch.object(cdp_mod.subprocess, "Popen", side_effect=fake_popen),
            mock.patch.object(cdp_mod, "no_proxy_open", return_value=_FakeResp()),
            mock.patch.object(cdp_mod, "CDPClient", _FakeCDP),
        ):
            root = Path(tmp)
            with ExitStack() as stack:
                cdp_mod.launch_chromium(
                    root,
                    stack,
                    extra_args=("--no-proxy-server", "--ignore-certificate-errors"),
                    enable_domains=(),
                    cwd=root,
                )

        self.assertEqual(len(captured_cmds), 1)
        self.assertIn("--no-proxy-server", captured_cmds[0])
        self.assertIn("--ignore-certificate-errors", captured_cmds[0])
        self.assertEqual(captured_cwds, [root])
        self.assertEqual(enabled_domains, [])
        self.assertEqual(events, ["cdp.close", "proc.terminate", "proc.wait(5.0)"])

    @staticmethod
    def _fake_cdp_list_resp() -> object:
        class _FakeResp:
            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_args: object) -> None:
                return None

            def read(self) -> bytes:
                return b'[{"type":"page","webSocketDebuggerUrl":"ws://127.0.0.1:9222/page/1"}]'

        return _FakeResp()

    @staticmethod
    def _make_recording_tempdir_factory(
        events: list[str],
        created_dirs: list[tempfile.TemporaryDirectory[str]],
        *,
        cleanup_outcomes: list[Exception | None] | None = None,
        indexed_labels: bool = False,
    ) -> object:
        real_tempdir = tempfile.TemporaryDirectory
        outcomes = list(cleanup_outcomes or ())

        class _RecordingTempDir:
            def __init__(self, **kwargs: object) -> None:
                self._inner = real_tempdir(**kwargs)
                created_dirs.append(self._inner)
                self.name = self._inner.name
                self._label = f"profile-{len(created_dirs) - 1}" if indexed_labels else "profile"

            def cleanup(self) -> None:
                events.append(f"{self._label}.cleanup")
                if outcomes:
                    outcome = outcomes.pop(0)
                    if isinstance(outcome, Exception):
                        raise outcome
                self._inner.cleanup()

        return _RecordingTempDir

    def test_launch_chromium_cleanup_order_closes_cdp_reaps_proc_then_cleans_profile(self) -> None:
        events: list[str] = []
        sleeps: list[float] = []
        fake_proc = _FakeProc(
            events,
            wait_outcomes=[subprocess.TimeoutExpired(cmd="chrome", timeout=5.0), -9],
        )
        transient = OSError(errno.ENOTEMPTY, "Directory not empty", "Default")
        created_dirs: list[tempfile.TemporaryDirectory[str]] = []
        td_cls = self._make_recording_tempdir_factory(events, created_dirs, cleanup_outcomes=[transient, None])

        def fake_popen(cmd: list[str], **_kwargs: object) -> _FakeProc:
            prof = Path(next(a for a in cmd if a.startswith("--user-data-dir=")).split("=", 1)[1])
            (prof / "DevToolsActivePort").write_text("9222\n/devtools/browser/test\n", encoding="utf-8")
            return fake_proc

        class _FakeCDP:
            def __init__(self, _ws_url: str) -> None:
                pass

            def call(self, _method: str, _params: object = None) -> None:
                return None

            def close(self) -> None:
                events.append("cdp.close")

        try:
            with (
                tempfile.TemporaryDirectory() as tmp,
                mock.patch.object(cdp_mod, "find_chromium_binary", return_value="/usr/bin/fake-chrome"),
                mock.patch.object(cdp_mod.subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(cdp_mod, "no_proxy_open", return_value=self._fake_cdp_list_resp()),
                mock.patch.object(cdp_mod, "CDPClient", _FakeCDP),
                mock.patch.object(cdp_mod.tempfile, "TemporaryDirectory", side_effect=td_cls),
                mock.patch.object(cdp_mod.time, "sleep", side_effect=sleeps.append),
            ):
                with ExitStack() as stack:
                    cdp_mod.launch_chromium(Path(tmp), stack)
        finally:
            for td in created_dirs:
                td.cleanup()

        self.assertEqual(
            events,
            [
                "cdp.close",
                "proc.terminate",
                "proc.wait(5.0)",
                "proc.kill",
                "proc.wait(5.0)",
                "profile.cleanup",
                "profile.cleanup",
            ],
        )
        self.assertEqual(sleeps, [0.05])

    def test_launch_chromium_failed_attempt_cleans_up_independently_before_retry(self) -> None:
        events: list[str] = []
        attempt_idx = 0
        created_dirs: list[tempfile.TemporaryDirectory[str]] = []
        td_cls = self._make_recording_tempdir_factory(events, created_dirs, indexed_labels=True)

        def fake_popen(cmd: list[str], **_kwargs: object) -> _FakeProc:
            nonlocal attempt_idx
            idx = attempt_idx
            attempt_idx += 1
            events.append(f"popen-{idx}")
            proc = _FakeProc(events)
            if idx == 1:
                prof = Path(next(a for a in cmd if a.startswith("--user-data-dir=")).split("=", 1)[1])
                (prof / "DevToolsActivePort").write_text("9222\n/devtools/browser/test\n", encoding="utf-8")
            return proc

        class _FakeCDP:
            def __init__(self, _ws_url: str) -> None:
                pass

            def call(self, _method: str, _params: object = None) -> None:
                return None

            def close(self) -> None:
                events.append("cdp.close")

        try:
            with (
                tempfile.TemporaryDirectory() as tmp,
                mock.patch.object(cdp_mod, "find_chromium_binary", return_value="/usr/bin/fake-chrome"),
                mock.patch.object(cdp_mod.subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(cdp_mod, "no_proxy_open", return_value=self._fake_cdp_list_resp()),
                mock.patch.object(cdp_mod, "CDPClient", _FakeCDP),
                mock.patch.object(cdp_mod.tempfile, "TemporaryDirectory", side_effect=td_cls),
            ):
                with ExitStack() as stack:
                    cdp_mod.launch_chromium(Path(tmp), stack, startup_timeout=0.01, retries=2)
                    events.append("launched")
        finally:
            for td in created_dirs:
                td.cleanup()

        self.assertEqual(
            events,
            [
                "popen-0",
                "proc.terminate",
                "proc.wait(5.0)",
                "profile-0.cleanup",
                "popen-1",
                "launched",
                "cdp.close",
                "proc.terminate",
                "proc.wait(5.0)",
                "profile-1.cleanup",
            ],
        )

    def test_launch_chromium_enable_domain_failure_cleans_up_independently(self) -> None:
        events: list[str] = []
        fake_proc = _FakeProc(events)
        created_dirs: list[tempfile.TemporaryDirectory[str]] = []
        td_cls = self._make_recording_tempdir_factory(events, created_dirs)

        def fake_popen(cmd: list[str], **_kwargs: object) -> _FakeProc:
            prof = Path(next(a for a in cmd if a.startswith("--user-data-dir=")).split("=", 1)[1])
            (prof / "DevToolsActivePort").write_text("9222\n/devtools/browser/test\n", encoding="utf-8")
            return fake_proc

        class _FailingCDP:
            def __init__(self, _ws_url: str) -> None:
                pass

            def call(self, method: str, _params: object = None) -> None:
                if method == "Runtime.enable":
                    raise RuntimeError("domain enable failed")

            def close(self) -> None:
                events.append("cdp.close")

        try:
            with (
                tempfile.TemporaryDirectory() as tmp,
                mock.patch.object(cdp_mod, "find_chromium_binary", return_value="/usr/bin/fake-chrome"),
                mock.patch.object(cdp_mod.subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(cdp_mod, "no_proxy_open", return_value=self._fake_cdp_list_resp()),
                mock.patch.object(cdp_mod, "CDPClient", _FailingCDP),
                mock.patch.object(cdp_mod.tempfile, "TemporaryDirectory", side_effect=td_cls),
            ):
                with ExitStack() as stack:
                    with self.assertRaisesRegex(RuntimeError, "domain enable failed"):
                        cdp_mod.launch_chromium(Path(tmp), stack)
                    events.append("after-failed-launch")
        finally:
            for td in created_dirs:
                td.cleanup()

        self.assertEqual(
            events,
            ["cdp.close", "proc.terminate", "proc.wait(5.0)", "profile.cleanup", "after-failed-launch"],
        )

    def test_serve_fixture_dir_registers_lifo_teardown(self) -> None:
        events: list[str] = []
        fake_srv = _FakeServer(events)
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(cdp_mod, "ThreadingHTTPServer", return_value=fake_srv),
        ):
            with ExitStack() as stack:
                origin = cdp_mod.serve_fixture_dir(Path(tmp), stack)
                self.assertEqual(origin, "http://127.0.0.1:43210")
        self.assertEqual(
            [e for e in events if e != "server.serve_forever"],
            ["server.shutdown", "server.close"],
        )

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
            mock.patch.object(cdp_mod, "find_chromium_binary", return_value="/usr/bin/fake-chrome"),
            mock.patch.object(cdp_mod, "ThreadingHTTPServer", return_value=fake_srv),
            mock.patch.object(cdp_mod.subprocess, "Popen", side_effect=fake_popen),
            mock.patch.object(cdp_mod, "no_proxy_open", return_value=_FakeResp()),
            mock.patch.object(cdp_mod, "CDPClient", _FakeCDP),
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
            mock.patch.object(cdp_mod, "find_chromium_binary", return_value="/usr/bin/fake-chrome"),
            mock.patch.object(cdp_mod, "ThreadingHTTPServer", return_value=fake_srv),
            mock.patch.object(cdp_mod.subprocess, "Popen", side_effect=fake_popen),
            mock.patch.object(cdp_mod, "no_proxy_open", return_value=_FakeResp()),
            mock.patch.object(cdp_mod, "CDPClient", _FakeCDP),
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


class PickerWaitForContractTest(unittest.TestCase):
    def _run_wait_for_harness(self, scenario_js: str) -> dict[str, object]:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node must be available to run synthetic __waitFor tests")
        script = f"""
const observers = new Set();
const listeners = new Map();
const rafs = new Map();
let nextRafId = 1;
let totalObserved = 0;
let totalDisconnected = 0;
let mutationBursts = 0;

class FakeMutationObserver {{
  constructor(cb) {{
    this._cb = cb;
    this._active = false;
  }}
  observe() {{
    if (!this._active) {{
      this._active = true;
      totalObserved += 1;
      observers.add(this);
    }}
  }}
  disconnect() {{
    if (this._active) {{
      this._active = false;
      totalDisconnected += 1;
      observers.delete(this);
    }}
  }}
  _notify() {{
    if (!this._active) return;
    queueMicrotask(() => {{
      if (this._active) this._cb([]);
    }});
  }}
}}

const attrs = new Map();
const documentElement = {{
  getAttribute(k) {{ return attrs.has(k) ? attrs.get(k) : null; }},
  setAttribute(k, v) {{
    attrs.set(k, String(v));
    mutationBursts += 1;
    for (const obs of Array.from(observers)) obs._notify();
  }},
  removeAttribute(k) {{
    attrs.delete(k);
    mutationBursts += 1;
    for (const obs of Array.from(observers)) obs._notify();
  }},
}};

globalThis.window = globalThis;
globalThis.MutationObserver = FakeMutationObserver;
globalThis.document = {{
  documentElement,
  body: {{ shadowRoot: null }},
  querySelector: () => null,
  addEventListener(type, fn) {{
    if (!listeners.has(type)) listeners.set(type, new Set());
    listeners.get(type).add(fn);
  }},
  removeEventListener(type, fn) {{
    listeners.get(type)?.delete(fn);
  }},
}};
globalThis.requestAnimationFrame = (cb) => {{
  const id = nextRafId++;
  const t = setTimeout(() => {{
    rafs.delete(id);
    cb(Date.now());
  }}, 16);
  rafs.set(id, t);
  return id;
}};
globalThis.cancelAnimationFrame = (id) => {{
  const t = rafs.get(id);
  if (t) {{
    clearTimeout(t);
    rafs.delete(id);
  }}
}};

{cdp_mod.WAIT_FOR_JS}

(async () => {{
  const result = await ({scenario_js})();
  console.log(JSON.stringify({{
    ...result,
    activeObservers: observers.size,
    totalObserved,
    totalDisconnected,
    focusinListeners: listeners.get('focusin')?.size || 0,
    activeRafs: rafs.size,
    mutationBursts,
  }}));
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
        proc = subprocess.run(
            [node_bin, "-e", script],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5.0,
        )
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_picker_reuses_shared_wait_for_js(self) -> None:
        self.assertIs(picker_mod.WAIT_FOR_JS, cdp_mod.WAIT_FOR_JS)

    def test_false_predicate_with_attribute_mutations_times_out_and_cleans_observers(self) -> None:
        result = self._run_wait_for_harness(
            """async () => {
              let evals = 0;
              const started = Date.now();
              const mutator = setInterval(() => {
                document.documentElement.setAttribute('data-theme', 'light');
                document.documentElement.setAttribute('data-theme', 'dark');
                document.documentElement.removeAttribute('data-theme');
              }, 5);
              try {
                const ok = await window.__waitFor(() => { evals += 1; return false; }, 60);
                return { ok, evals, elapsedMs: Date.now() - started };
              } finally {
                clearInterval(mutator);
              }
            }"""
        )
        self.assertIs(result["ok"], False)
        self.assertLess(int(result["elapsedMs"]), 500)
        self.assertGreaterEqual(int(result["mutationBursts"]), 3)
        self.assertGreaterEqual(int(result["totalObserved"]), 1)
        self.assertEqual(result["activeObservers"], 0)
        self.assertEqual(result["focusinListeners"], 0)
        self.assertEqual(result["activeRafs"], 0)

    def test_mutating_false_predicate_does_not_starve_timeout_and_cleans_observers(self) -> None:
        result = self._run_wait_for_harness(
            """async () => {
              let evals = 0;
              const started = Date.now();
              const ok = await window.__waitFor(() => {
                evals += 1;
                document.documentElement.setAttribute('data-theme', 'light');
                document.documentElement.setAttribute('data-theme', 'dark');
                document.documentElement.removeAttribute('data-theme');
                return false;
              }, 60);
              return { ok, evals, elapsedMs: Date.now() - started };
            }"""
        )
        self.assertIs(result["ok"], False)
        self.assertLess(int(result["elapsedMs"]), 500)
        self.assertGreaterEqual(int(result["totalObserved"]), 1)
        self.assertEqual(result["activeObservers"], 0)
        self.assertEqual(result["focusinListeners"], 0)
        self.assertEqual(result["activeRafs"], 0)

    def test_predicate_resolves_true_on_attribute_mutation_and_cleans_observers(self) -> None:
        result = self._run_wait_for_harness(
            """async () => {
              const started = Date.now();
              setTimeout(() => document.documentElement.setAttribute('data-ready', 'yes'), 10);
              const ok = await window.__waitFor(
                () => document.documentElement.getAttribute('data-ready') === 'yes',
                500,
              );
              return { ok, elapsedMs: Date.now() - started };
            }"""
        )
        self.assertIs(result["ok"], True)
        self.assertLess(int(result["elapsedMs"]), 400)
        self.assertEqual(result["activeObservers"], 0)
        self.assertEqual(result["focusinListeners"], 0)
        self.assertEqual(result["activeRafs"], 0)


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
