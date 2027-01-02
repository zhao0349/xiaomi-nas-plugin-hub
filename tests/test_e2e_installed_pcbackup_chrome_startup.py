#!/usr/bin/env python3
"""Synthetic coverage for installed-build Chrome readiness and cleanup."""

import errno
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock
import urllib.error

from scripts import e2e_installed_pcbackup as e2e


_PAGE = {"type": "page", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/page/1"}


class _FakeProc:
    def __init__(self, code=None, wait_outcomes=()):
        self.code = code
        self.events = []
        self.wait_outcomes = list(wait_outcomes)

    def poll(self):
        return self.code

    def terminate(self):
        self.events.append("terminate")

    def kill(self):
        self.events.append("kill")

    def wait(self, timeout=None):
        self.events.append(("wait", timeout))
        outcome = self.wait_outcomes.pop(0) if self.wait_outcomes else 0
        if isinstance(outcome, Exception):
            raise outcome
        self.code = outcome
        return outcome


class ChromeStartupTest(unittest.TestCase):
    def test_exited_process_reports_code_without_waiting_or_http(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(e2e.urllib.request, "build_opener") as opener,
            mock.patch.object(e2e.time, "sleep") as sleep,
        ):
            with self.assertRaisesRegex(e2e._ChromeStartupError, r"exited \(7\).*DevToolsActivePort"):
                e2e._wait_chrome_tab(_FakeProc(code=7), Path(tmp))
            opener.return_value.open.assert_not_called()
            sleep.assert_not_called()

    def test_slow_startup_partial_port_and_wrong_page_lists_are_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            port_file = profile / "DevToolsActivePort"
            now = [0.0]
            states = iter(((0.1, ""), (5.0, "invalid"), (10.0, "70000"), (20.5, "9222\n")))
            next_state = next(states, None)
            opener = mock.Mock()
            opener.open.side_effect = [
                urllib.error.URLError("not ready"),
                io.BytesIO(json.dumps({"type": "page"}).encode("utf-8")),
                io.BytesIO(json.dumps(["invalid", {"type": "other"}]).encode("utf-8")),
                io.BytesIO(json.dumps([_PAGE]).encode("utf-8")),
            ]

            def sleep(seconds):
                nonlocal next_state
                now[0] += seconds
                if next_state is not None and now[0] >= next_state[0]:
                    port_file.write_text(next_state[1], encoding="utf-8")
                    next_state = next(states, None)

            with (
                mock.patch.object(e2e.time, "monotonic", side_effect=lambda: now[0]),
                mock.patch.object(e2e.time, "sleep", side_effect=sleep),
                mock.patch.object(e2e.urllib.request, "build_opener", return_value=opener),
            ):
                self.assertEqual(e2e._wait_chrome_tab(_FakeProc(), profile), _PAGE)
            self.assertGreater(now[0], 20)
            self.assertLess(now[0], 45)
            self.assertEqual(opener.open.call_count, 4)
            for call in opener.open.call_args_list:
                self.assertEqual(call.args, ("http://127.0.0.1:9222/json/list",))
                self.assertGreater(call.kwargs["timeout"], 0)
                self.assertLessEqual(call.kwargs["timeout"], 2)

    def test_timeout_is_bounded_even_with_an_incomplete_port_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            (profile / "DevToolsActivePort").write_text("not a port", encoding="utf-8")
            now = [0.0]

            def sleep(seconds):
                now[0] += seconds

            with (
                mock.patch.object(e2e.time, "monotonic", side_effect=lambda: now[0]),
                mock.patch.object(e2e.time, "sleep", side_effect=sleep),
                mock.patch.object(e2e.urllib.request, "build_opener") as opener,
            ):
                with self.assertRaisesRegex(e2e._ChromeStartupError, "Timed out.*DevToolsActivePort"):
                    e2e._wait_chrome_tab(_FakeProc(), profile, timeout=0.25)
            self.assertAlmostEqual(now[0], 0.25)
            opener.return_value.open.assert_not_called()

    def test_successful_probe_after_deadline_is_not_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            (profile / "DevToolsActivePort").write_text("9222\n", encoding="utf-8")
            now = [0.0]
            opener = mock.Mock()

            def late_probe(_url, timeout):
                self.assertLessEqual(timeout, 0.25)
                now[0] = 0.26
                return io.BytesIO(json.dumps([_PAGE]).encode("utf-8"))

            opener.open.side_effect = late_probe
            with (
                mock.patch.object(e2e.time, "monotonic", side_effect=lambda: now[0]),
                mock.patch.object(e2e.time, "sleep") as sleep,
                mock.patch.object(e2e.urllib.request, "build_opener", return_value=opener),
            ):
                with self.assertRaisesRegex(e2e._ChromeStartupError, "Timed out.*page target"):
                    e2e._wait_chrome_tab(_FakeProc(), profile, timeout=0.25)
            opener.open.assert_called_once()
            sleep.assert_not_called()

    def test_retry_uses_fresh_profile_and_cleans_first_process_before_second(self):
        children = []
        profiles = []

        def launch(cmd, **_kwargs):
            if children:
                self.assertEqual(children[-1].events, ["terminate", ("wait", 8)])
                self.assertFalse(profiles[-1].exists())
            profiles.append(Path(cmd[-1]))
            child = _FakeProc()
            children.append(child)
            return child

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(e2e.subprocess, "Popen", side_effect=launch),
            mock.patch.object(e2e, "_wait_chrome_tab", side_effect=[
                e2e._ChromeStartupError("first not ready"), _PAGE,
            ]),
        ):
            with e2e._ready_chrome(Path(tmp), lambda p: ["fake", str(p)]) as page:
                self.assertEqual(page, _PAGE)
                self.assertNotEqual(profiles[0], profiles[1])
                self.assertEqual(children[1].events, [])
            self.assertEqual(children[1].events, ["terminate", ("wait", 8)])
            self.assertTrue(all(not p.exists() for p in profiles))

    def test_two_failed_attempts_report_only_bounded_startup_stderr(self):
        children = []

        def launch(_cmd, **kwargs):
            kwargs["stderr"].write(b"omit-this-prefix" + b"x" * 3000 + b"END-OF-STARTUP")
            kwargs["stderr"].flush()
            child = _FakeProc()
            children.append(child)
            return child

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(e2e.subprocess, "Popen", side_effect=launch) as popen,
            mock.patch.object(e2e, "_wait_chrome_tab", side_effect=e2e._ChromeStartupError("not ready")),
        ):
            with self.assertRaises(RuntimeError) as caught:
                with e2e._ready_chrome(Path(tmp), lambda p: ["fake", str(p)]):
                    self.fail("startup must not yield")
            message = str(caught.exception)
            self.assertEqual(popen.call_count, 2)
            self.assertEqual(message.count("END-OF-STARTUP"), 2)
            self.assertNotIn("omit-this-prefix", message)
            self.assertLess(len(message), 4300)
            self.assertTrue(all(c.events == ["terminate", ("wait", 8)] for c in children))

    def test_caller_failure_even_same_startup_error_type_is_not_retried(self):
        child = _FakeProc()
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(e2e.subprocess, "Popen", return_value=child) as popen,
            mock.patch.object(e2e, "_wait_chrome_tab", return_value=_PAGE),
        ):
            with self.assertRaisesRegex(e2e._ChromeStartupError, "caller failed"):
                with e2e._ready_chrome(Path(tmp), lambda p: ["fake", str(p)]):
                    raise e2e._ChromeStartupError("caller failed")
            popen.assert_called_once()
            self.assertEqual(child.events, ["terminate", ("wait", 8)])

    def test_chrome_cleanup_kills_and_reaps_with_bounded_wait(self):
        child = _FakeProc(wait_outcomes=[subprocess.TimeoutExpired("chrome", 8), 0])
        e2e._stop_chrome(child)
        self.assertEqual(child.events, ["terminate", ("wait", 8), "kill", ("wait", 8)])
        exited = _FakeProc(code=7, wait_outcomes=[7])
        e2e._stop_chrome(exited)
        self.assertEqual(exited.events, [("wait", 8)])

    def test_late_profile_write_retries_only_cleanup_after_chrome_is_reaped(self):
        child = _FakeProc()
        rmdir = os.rmdir
        removals = 0

        def late_write(path, **kwargs):
            nonlocal removals
            if Path(path).name == "Default":
                self.assertEqual(child.events, ["terminate", ("wait", 8)])
                removals += 1
                if removals == 1:
                    # Recreate the race between directory enumeration and rmdir.
                    (default / "late-write").touch()
            return rmdir(path, **kwargs)

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(e2e.subprocess, "Popen", return_value=child) as popen,
            mock.patch.object(e2e, "_wait_chrome_tab", return_value=_PAGE),
            mock.patch("os.rmdir", side_effect=late_write),
            mock.patch.object(e2e.time, "sleep") as sleep,
        ):
            with e2e._ready_chrome(Path(tmp), lambda p: ["fake", str(p)]) as page:
                self.assertEqual(page, _PAGE)
                profile, = Path(tmp).glob("chrome-*")
                default = profile / "Default"
                default.mkdir()
            self.assertFalse(profile.exists())
            self.assertEqual(removals, 2)
            sleep.assert_called_once()
            popen.assert_called_once()

    def test_profile_cleanup_error_stops_startup_retry(self):
        for code, attempts in ((errno.EACCES, 1), (errno.ENOTEMPTY, 4)):
            error = OSError(code, "profile cleanup failed")
            with (
                self.subTest(code=code),
                tempfile.TemporaryDirectory() as tmp,
                mock.patch.object(e2e.subprocess, "Popen", return_value=_FakeProc()) as popen,
                mock.patch.object(e2e, "_wait_chrome_tab", side_effect=e2e._ChromeStartupError("not ready")),
                mock.patch("shutil.rmtree", side_effect=[error] * attempts) as remove,
                mock.patch.object(e2e.time, "sleep") as sleep,
            ):
                with self.assertRaises(OSError) as caught:
                    with e2e._ready_chrome(Path(tmp), lambda p: ["fake", str(p)]):
                        self.fail("startup must not yield")
                self.assertIs(caught.exception, error)
                self.assertEqual(remove.call_count, attempts)
                self.assertEqual(sleep.call_count, attempts - 1)
                popen.assert_called_once()

    def test_teardown_failure_does_not_start_a_second_attempt(self):
        child = _FakeProc(wait_outcomes=[
            subprocess.TimeoutExpired("chrome", 8),
            subprocess.TimeoutExpired("chrome", 8),
        ])
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(e2e.subprocess, "Popen", return_value=child) as popen,
            mock.patch.object(e2e, "_wait_chrome_tab", side_effect=e2e._ChromeStartupError("not ready")),
        ):
            with self.assertRaises(subprocess.TimeoutExpired):
                with e2e._ready_chrome(Path(tmp), lambda p: ["fake", str(p)]):
                    self.fail("startup must not yield")
            popen.assert_called_once()
            self.assertEqual(child.events, ["terminate", ("wait", 8), "kill", ("wait", 8)])
