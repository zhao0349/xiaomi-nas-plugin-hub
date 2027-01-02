"""Unit tests for hub.log_utils dual-tier logging, redaction, rotation, dedup, and cleanup."""

from __future__ import annotations

import io
import logging
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from shared.plugin_runtime import log_utils
from shared.plugin_runtime.security import atomic_write_private_json


class LogUtilsTest(unittest.TestCase):
    def _make_logger(
        self,
        service_id: str,
        *,
        log_dir: Path | None = None,
        root: Path | None = None,
        settings_path: Path | None = None,
        enable_persistent: bool = True,
        level: str | int | None = None,
        max_bytes: int | None = None,
        dedup_window_sec: float = 0.0,
    ) -> tuple[logging.Logger, io.StringIO]:
        stream = io.StringIO()
        default_log_dir = (root / "data/plugin/plugin-hub/logs") if (log_dir is None and root is not None) else None
        logger = log_utils.configure_service_logger(
            service_id,
            log_dir=log_dir,
            default_log_dir=default_log_dir,
            root=root,
            settings_path=settings_path,
            enable_persistent=enable_persistent,
            level=level,
            stream=stream,
            max_bytes=max_bytes,
            dedup_window_sec=dedup_window_sec,
        )
        self.addCleanup(log_utils._close_handlers, logger)
        return logger, stream

    @staticmethod
    def _flush(logger: logging.Logger) -> None:
        for handler in logger.handlers:
            handler.flush()

    @staticmethod
    def _persistent_handler(logger: logging.Logger) -> log_utils.SafePersistentRotatingHandler:
        return next(h for h in logger.handlers if isinstance(h, log_utils.SafePersistentRotatingHandler))

    def test_syslog_priority_prefixes_and_env_level_resolution(self) -> None:
        with patch.dict(os.environ, {"XMHUB_LOG_LEVEL": ""}, clear=False):
            self.assertEqual(log_utils.resolve_log_level(), logging.INFO)
        with patch.dict(os.environ, {"XMHUB_LOG_LEVEL": "debug"}, clear=False):
            self.assertEqual(log_utils.resolve_log_level(), logging.DEBUG)
        with patch.dict(os.environ, {"XMHUB_LOG_LEVEL": "warn"}, clear=False):
            self.assertEqual(log_utils.resolve_log_level(), logging.WARNING)
        with patch.dict(os.environ, {"XMHUB_LOG_LEVEL": "ERROR"}, clear=False):
            self.assertEqual(log_utils.resolve_log_level(), logging.ERROR)
        with patch.dict(os.environ, {"XMHUB_LOG_LEVEL": "nonsense_level"}, clear=False):
            self.assertEqual(log_utils.resolve_log_level(), logging.INFO)

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XMHUB_LOG_DIR", None)
            self.assertIsNone(log_utils.resolve_log_dir())
            self.assertEqual(
                log_utils.resolve_log_dir(default_log_dir=Path("/tmp/default-logs")),
                Path("/tmp/default-logs"),
            )
        with patch.dict(os.environ, {"XMHUB_LOG_DIR": "/tmp/custom-logs"}, clear=False):
            self.assertEqual(
                log_utils.resolve_log_dir(default_log_dir=Path("/tmp/default-logs")),
                Path("/tmp/custom-logs"),
            )
        with patch.dict(os.environ, {"XMHUB_LOG_DIR": "off"}, clear=False):
            self.assertIsNone(log_utils.resolve_log_dir(default_log_dir=Path("/tmp/default-logs")))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            logger, stream = self._make_logger("hub", root=root, level="DEBUG")
            log_utils.log_event(logger, logging.DEBUG, "dbg_evt", persist=True)
            log_utils.log_event(logger, logging.INFO, "info_evt")
            log_utils.log_event(logger, logging.WARNING, "warn_evt")
            log_utils.log_event(logger, logging.ERROR, "err_evt")
            log_utils.log_event(logger, logging.CRITICAL, "crit_evt")

            lines = stream.getvalue().splitlines()
            self.assertEqual(len(lines), 5)
            self.assertTrue(lines[0].startswith("<7>[hub] event=dbg_evt"))
            self.assertTrue(lines[1].startswith("<6>[hub] event=info_evt"))
            self.assertTrue(lines[2].startswith("<4>[hub] event=warn_evt"))
            self.assertTrue(lines[3].startswith("<3>[hub] event=err_evt"))
            self.assertTrue(lines[4].startswith("<3>[hub] event=crit_evt"))

    def test_dual_tier_persistence_routing_and_exception_formatting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            log_dir = root / "data/plugin/plugin-hub/logs"
            logger, stream = self._make_logger("hub", root=root, level="DEBUG")

            # DEBUG must NEVER persist to /data even if persist=True is passed; INFO without persist also stays in journald
            log_utils.log_event(logger, logging.DEBUG, "debug_never_persisted", persist=True, secret="DROP_ME")
            log_utils.log_event(logger, logging.INFO, "normal_info_journal_only", count=1)
            self.assertFalse((log_dir / "hub.log").exists())

            # INFO + persist=True IS persisted; WARNING+ IS persisted
            log_utils.log_event(logger, logging.INFO, "service_started", persist=True, version="1.0.0")
            try:
                raise RuntimeError("boom token=EXC_SECRET_123 at /nas/pool0/u10001/data/file.txt")
            except RuntimeError:
                log_utils.log_event(
                    logger,
                    logging.ERROR,
                    "unhandled_crash",
                    exc_info=True,
                )

            stderr_text = stream.getvalue()
            self.assertIn("raise RuntimeError(", stderr_text)
            self.assertIn("RuntimeError: boom token=[REDACTED]", stderr_text)
            self.assertNotIn("EXC_SECRET_123", stderr_text)

            self._flush(logger)
            log_file = log_dir / "hub.log"
            self.assertTrue(log_file.is_file())
            persistent_text = log_file.read_text(encoding="utf-8")
            self.assertNotIn("debug_never_persisted", persistent_text)
            self.assertNotIn("normal_info_journal_only", persistent_text)
            self.assertIn("[INFO] [hub] event=service_started version=1.0.0", persistent_text)
            self.assertIn("[ERROR] [hub] event=unhandled_crash exc=RuntimeError:", persistent_text)
            self.assertIn("/nas/pool0/u10001/data/file.txt", persistent_text)
            self.assertNotIn("EXC_SECRET_123", persistent_text)
            self.assertNotIn("Traceback (most recent call last):", persistent_text)

    def test_rotation_permissions_and_symlink_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            log_dir = root / "data/plugin/plugin-hub/logs"
            logger, _ = self._make_logger("dockerctl", root=root, max_bytes=4096)

            for i in range(120):
                log_utils.log_event(
                    logger,
                    logging.WARNING,
                    f"warn_{i}",
                    detail="X" * 80,
                )

            self._flush(logger)
            files = sorted(p.name for p in log_dir.iterdir())
            self.assertEqual(files, ["dockerctl.log", "dockerctl.log.1"])
            self.assertLessEqual((log_dir / "dockerctl.log").stat().st_size, 4096)
            self.assertLessEqual((log_dir / "dockerctl.log.1").stat().st_size, 4096)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(log_dir.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE((log_dir / "dockerctl.log").stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE((log_dir / "dockerctl.log.1").stat().st_mode), 0o600)

            if hasattr(os, "symlink"):
                # Symlink log file must be refused cleanly without overwriting target
                target = Path(tmp) / "outside.txt"
                target.write_text("UNTOUCHED", encoding="utf-8")
                sym_root = Path(tmp) / "nas-sym"
                sym_logs = sym_root / "data/plugin/plugin-hub/logs"
                sym_logs.mkdir(parents=True)
                (sym_logs / "webdav.log").symlink_to(target)
                sym_logger, _ = self._make_logger("webdav", root=sym_root)
                log_utils.log_event(sym_logger, logging.ERROR, "should_not_follow_symlink", persist=True)
                self.assertEqual(target.read_text(encoding="utf-8"), "UNTOUCHED")

                # Symlink log directory must be refused cleanly
                sym_dir_root = Path(tmp) / "nas-sym-dir"
                outside_dir = Path(tmp) / "outside-dir"
                outside_dir.mkdir()
                (sym_dir_root / "data/plugin/plugin-hub").mkdir(parents=True)
                (sym_dir_root / "data/plugin/plugin-hub/logs").symlink_to(outside_dir)
                sym_dir_logger, _ = self._make_logger("nvr", root=sym_dir_root)
                log_utils.log_event(sym_dir_logger, logging.ERROR, "dir_symlink_blocked", persist=True)
                self.assertFalse((outside_dir / "nvr.log").exists())

    def test_burst_dedup_suppresses_warnings_but_never_persist_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            log_file = root / "data/plugin/plugin-hub/logs/nvr.log"
            fake_clock = [100.0]
            logger, stream = self._make_logger("nvr", root=root, dedup_window_sec=60.0)

            with patch.object(log_utils.time, "monotonic", side_effect=lambda: fake_clock[0]):
                for i in range(5):
                    fake_clock[0] = 100.0 + i
                    log_utils.log_event(logger, logging.WARNING, "repeat_warn", code=i)
                    # Critical persist=True lifecycle events must never be swallowed
                    log_utils.log_event(logger, logging.INFO, "nvr_engine_started", persist=True, seq=i)

                fake_clock[0] = 170.0
                log_utils.log_event(logger, logging.WARNING, "repeat_warn", code=99)

            self.assertEqual(stream.getvalue().count("event=repeat_warn"), 6)
            self._flush(logger)
            lines = log_file.read_text(encoding="utf-8").splitlines()
            lifecycle_lines = [ln for ln in lines if "event=nvr_engine_started" in ln]
            self.assertEqual(len(lifecycle_lines), 5)
            warn_lines = [ln for ln in lines if "event=repeat_warn" in ln]
            self.assertEqual(len(warn_lines), 3)
            self.assertIn("suppressed=4", warn_lines[1])

    def test_emit_time_redaction_control_stripping_and_local_pool_path_preservation(self) -> None:
        samples = [
            "password=SecretPass123",
            "Authorization: Bearer TOPSECRET_BEARER_XYZ",
            "Authorization: Basic dXNlcjpwYXNz",
            "Cookie: xiaomi_plugin_hub_session=TOPSECRET_COOKIE",
            "X-Hub-Session: HDR_SECRET_1",
            "X-Xiaomi-Proxy-Token=HDR_SECRET_2",
            "X-CSRF-Token: HDR_SECRET_3",
            "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEASECRETKEYDATA\n-----END " + "RSA PRIVATE KEY-----",
            "bundle XMHUB-PAIR-V1:ABCDEF1234567890",
            "url=https://admin:UrlPass99@nas.local:8443/upload?token=LeakQuery",
            "cam=rtsp://camuser:CamPass99@192.168.1.50:554/h264?auth=SecretCam",
            "pat=" + "ghp_" + ("1234567890abcdefghij" * 2),
            "inject line\r\n<3>[hub] fake=injected\tval",
        ]
        fake_pat = "ghp_" + ("1234567890abcdefghij" * 2)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            logger, stream = self._make_logger("pcbackup", root=root)
            for idx, sample in enumerate(samples):
                log_utils.log_event(logger, logging.WARNING, f"redact_{idx}", msg=sample)
            log_utils.log_event(
                logger,
                logging.ERROR,
                "local_pool_err",
                path="/nas/pool0/u10001/data/Backup/report.pdf",
            )

            stderr_text = stream.getvalue()
            self._flush(logger)
            persisted = (root / "data/plugin/plugin-hub/logs/pcbackup.log").read_text(encoding="utf-8")
            combined = stderr_text + "\n" + persisted
            for secret in (
                "SecretPass123",
                "TOPSECRET_BEARER_XYZ",
                "dXNlcjpwYXNz",
                "TOPSECRET_COOKIE",
                "HDR_SECRET_1",
                "HDR_SECRET_2",
                "HDR_SECRET_3",
                "SECRETKEYDATA",
                "ABCDEF1234567890",
                "UrlPass99",
                "LeakQuery",
                "CamPass99",
                "SecretCam",
                fake_pat,
            ):
                self.assertNotIn(secret, combined)

            self.assertIn('Authorization: [REDACTED]"', persisted)
            self.assertIn('Cookie: [REDACTED]"', persisted)
            self.assertIn('X-Hub-Session: [REDACTED]"', persisted)
            self.assertIn('X-CSRF-Token: [REDACTED]"', persisted)
            lines = stderr_text.splitlines()
            self.assertEqual(len(lines), len(samples) + 1)
            for line in lines:
                self.assertTrue(line.startswith("<4>[pcbackup] ") or line.startswith("<3>[pcbackup] "))
                self.assertFalse(line.startswith("<3>[hub]"))
            persisted_lines = persisted.splitlines()
            self.assertEqual(len(persisted_lines), len(samples) + 1)
            for line in persisted_lines:
                self.assertRegex(line, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z \[(?:WARNING|ERROR)\] \[pcbackup\] ")
            injected = [line for line in persisted_lines if f"event=redact_{len(samples)-1} " in line]
            self.assertEqual(len(injected), 1)
            self.assertIn("fake=injected", injected[0])
            self.assertIn("/nas/pool0/u10001/data/Backup/report.pdf", persisted)
            self.assertEqual(
                log_utils.sanitize_route_path("/plugin/u10001/hub/api/list?token=SecretQuery\r\nEvil"),
                "/plugin/u10001/hub/api/list",
            )
            # Linear-time redaction guards against backtracking on repeated tokens
            self.assertEqual(log_utils.redact_secrets("-----begin " + " " * 20000 + "ec"), "-----begin " + " " * 16373)
            self.assertEqual(log_utils.redact_secrets(("http://" * 2000) + "?q=1"), ("http://" * 2000) + "?[REDACTED]")
            self.assertEqual(log_utils.redact_secrets("http://" * 2000), "http://" * 2000)
            self.assertEqual(
                log_utils.redact_secrets("url=https://nas.local/api/test?a=1&b=2#frag"),
                "url=https://nas.local/api/test?[REDACTED]#frag",
            )

    def test_shared_secret_fields_cookie_headers_and_long_quoted_values(self) -> None:
        marker = "SYNTHETIC_CREDENTIAL_ONLY"
        names = ("serviceToken", "ssecurity", "passToken", "userToken", "auth_token",
                 "trust_device_auth_token", "vendor_refreshToken", "credentials.serviceToken", "deviceToken",
                 "private_key", "lan_password", "lanPassword", "appKey",
                 "sessionToken", "SessionToken", "idToken", "csrfToken", "cookieToken", "vendorSessionToken")
        ordinary = "max_tokens=12 token_count=9 appKeyVersion=2 tokenCounter=3"
        fields = " ".join(f"{key}={marker}" for key in names) + " " + ordinary
        self.assertNotIn(marker, log_utils.redact_secrets(fields))
        self.assertIn(ordinary, log_utils.redact_secrets(fields))
        for name in names:
            # The second stage also handles a secret beyond the writer's normal
            # per-message cap when collecting third-party input.
            value = ('prefix' * 3200) + marker
            text = f'{name}="{value}" after=safe'
            redacted = log_utils.redact_secret_fields(text)
            self.assertNotIn(value, redacted)
            self.assertNotIn(marker, redacted)
            self.assertIn("after=safe", redacted)
        incomplete = 'passToken="' + marker * 1000
        self.assertNotIn(marker, log_utils.redact_secrets(incomplete))
        escaped = 'passToken="before' + '\\"' + marker + '" after=safe'
        self.assertNotIn(marker, log_utils.redact_secrets(escaped))
        for header in ("Cookie", "Set-Cookie", "raw_cookie", "upstream.set-cookie"):
            text = f"{header}: first={marker}; unknown={marker}\r\n another={marker}"
            self.assertNotIn(marker, log_utils.redact_secrets(text))
            quoted_header = f'{{"{header}":"first={marker}; unknown={marker}","stage":"safe"}}'
            self.assertNotIn(marker, log_utils.redact_secrets(quoted_header))
            self.assertIn('"stage":"safe"', log_utils.redact_secrets(quoted_header))
        with tempfile.TemporaryDirectory() as tmp:
            logger, stream = self._make_logger("micloudbackup", root=Path(tmp))
            for group in (names[:10], names[10:]):
                log_utils.log_event(logger, logging.WARNING, "auth_fixture", persist=True,
                                    token_count=8, **{key: marker for key in group})
            log_utils.log_event(logger, logging.INFO, "http_fixture", persist=True,
                                msg=f"raw_cookie=first={marker}; second={marker}")
            logger.warning("raw_cookie=a=%s;b=%s", marker, marker)
            self._flush(logger)
            persisted = (Path(tmp) / "data/plugin/plugin-hub/logs/micloudbackup.log").read_text()
            self.assertNotIn(marker, persisted + stream.getvalue())
            self.assertIn("token_count=8", persisted)

    def test_large_message_stays_bounded_and_level_filters_explicit_persist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logger, stream = self._make_logger("nvr", root=root, level="WARNING")
            handler = self._persistent_handler(logger)
            log_utils.log_event(logger, logging.INFO, "below_selected_level", persist=True)
            logger.warning("event=large " + "字" * (64 * 1024))
            log_file = handler.log_dir / handler.filename
            handler.close()
            persisted = log_file.read_bytes()
            self.assertIn(b"event=large", persisted)
            self.assertLess(len(persisted), log_utils.PERSISTENT_BUFFER_BYTES)
            self.assertNotIn(b"below_selected_level", persisted)
            self.assertNotIn("below_selected_level", stream.getvalue())

    def test_persistent_buffer_deadline_threshold_and_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logger, stream = self._make_logger("hub", root=root, level="DEBUG")
            handler = self._persistent_handler(logger)
            log_file = handler.log_dir / handler.filename

            # Timer is armed only for pending durable data. Simulate deadline and
            # a cancelled timer racing a new batch without sleeping 60 seconds.
            with patch.object(log_utils.threading, "Timer", side_effect=lambda delay, callback: Mock(
                    delay=delay, callback=callback)) as timers:
                log_utils.log_event(logger, logging.DEBUG, "debug_only", persist=True)
                log_utils.log_event(logger, logging.INFO, "normal_info")
                self.assertFalse(timers.called)
                self.assertFalse(log_file.exists())
                log_utils.log_event(logger, logging.WARNING, "first")
                timer1 = handler._flush_timer
                self.assertEqual(timer1.delay, 60.0)
                self.assertFalse(log_file.exists())
                log_utils.log_event(logger, logging.WARNING, "second")
                self.assertEqual(timers.call_count, 1)
                timer1.callback()
                self.assertIn("event=first", log_file.read_text())
                self.assertIn("event=second", log_file.read_text())
                self.assertIsNone(handler._flush_timer)
                log_utils.log_event(logger, logging.WARNING, "new_batch")
                timer2 = handler._flush_timer
                timer1.callback()
                self.assertIs(handler._flush_timer, timer2)
                self.assertNotIn("event=new_batch", log_file.read_text())
                handler.close()
                timer2.callback()
                handler.close()  # Normal shutdown and a stale timeout may both occur.
                self.assertEqual(log_file.read_text().count("event=new_batch"), 1)
                self.assertNotIn("debug_only", log_file.read_text())
                self.assertIn("event=debug_only", stream.getvalue())

            # Verify the exact byte threshold and full-record single batch.
            threshold_handler = log_utils.SafePersistentRotatingHandler("nvr", root / "threshold")
            self.addCleanup(threshold_handler.close)
            line = (b"x" * 1023) + b"\n"
            with patch.object(log_utils.threading, "Timer"), \
                    patch.object(threshold_handler, "_write_bytes_locked", wraps=threshold_handler._write_bytes_locked) as write:
                with threshold_handler._io_lock:
                    for _ in range(63):
                        threshold_handler._queue_line_locked(line)
                    self.assertEqual(threshold_handler._pending_bytes, 63 * 1024)
                    self.assertFalse(write.called)
                    threshold_handler._queue_line_locked(line)
                    self.assertEqual(threshold_handler._pending_bytes, 0)
                write.assert_called_once_with(line * 64)
            self.assertEqual((root / "threshold/nvr.log").stat().st_size, 64 * 1024)

    def test_persistent_timer_really_flushes_idle_batch_and_write_failure_is_best_effort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logger, stream = self._make_logger("hub", root=root)
            handler = self._persistent_handler(logger)
            log_file = handler.log_dir / handler.filename
            wrote = threading.Event()
            original_write = handler._write_bytes_locked
            def observed_write(payload):
                original_write(payload)
                wrote.set()
            with patch.object(log_utils, "PERSISTENT_FLUSH_SECONDS", 0.02), \
                    patch.object(handler, "_write_bytes_locked", side_effect=observed_write) as write:
                log_utils.log_event(logger, logging.WARNING, "deadline")
                self.assertTrue(wrote.wait(timeout=3), "pending log was not flushed while idle")
                self.assertEqual(write.call_count, 1)
                handler.flush()
                self.assertEqual(write.call_count, 1)
            self.assertIn("event=deadline", log_file.read_text())
            failure_notices = io.StringIO()
            with patch.object(handler, "_write_bytes_locked", side_effect=OSError("SYNTHETIC_PRIVATE_FAILURE")), \
                    patch.object(sys, "stderr", failure_notices):
                log_utils.log_event(logger, logging.ERROR, "failure", persist=True)
                log_utils.log_event(logger, logging.ERROR, "failure", persist=True)
                self.assertEqual(handler._pending_bytes, 0)
            self.assertEqual(failure_notices.getvalue().count("event=log_persist_batch_dropped"), 1)
            self.assertNotIn("SYNTHETIC_PRIVATE_FAILURE", failure_notices.getvalue())
            self.assertIn("event=failure", stream.getvalue())
            log_utils.log_event(logger, logging.ERROR, "major_failure", persist=True)
            self.assertIn("event=major_failure", log_file.read_text())
            log_utils.log_event(logger, logging.INFO, "specific_critical_event", flush=True)
            self.assertIn("event=specific_critical_event", log_file.read_text())

    def test_oversized_persistent_record_reports_drop_without_disrupting_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logger, _ = self._make_logger("hub", root=root)
            handler = self._persistent_handler(logger)
            notices = io.StringIO()
            log_utils.log_event(logger, logging.WARNING, "pending")
            before = handler._pending_bytes
            # Private queue guard: emulate a future/custom formatter returning
            # larger records than the normal bounded formatter.
            with patch.object(sys, "stderr", notices), handler._io_lock:
                large = b"synthetic_private_record" + b"x" * log_utils.PERSISTENT_BUFFER_BYTES
                handler._queue_line_locked(large)
                handler._queue_line_locked(large)
            self.assertEqual(handler._pending_bytes, before)
            self.assertEqual(notices.getvalue().count("event=log_persist_batch_dropped batch_records=1"), 1)
            self.assertNotIn("synthetic_private_record", notices.getvalue())
            handler.flush()
            self.assertIn("event=pending", (handler.log_dir / handler.filename).read_text())

    @unittest.skipIf(log_utils.fcntl is None, "Linux advisory directory locking")
    def test_independent_handler_waits_for_rotation_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            log_dir.mkdir()
            handler = log_utils.SafePersistentRotatingHandler("hub", log_dir, max_bytes=4096)
            self.addCleanup(handler.close)
            entered = threading.Event()
            completed = threading.Event()
            def write():
                entered.set()
                handler._write_bytes_locked(b"next record\n")
                completed.set()
            thread = threading.Thread(target=write, daemon=True)
            with log_utils._locked_log_directory(log_dir):
                (log_dir / "hub.log").write_bytes(b"X" * 4096)
                thread.start()
                self.assertTrue(entered.wait(2))
                self.assertFalse(completed.wait(0.05))
                self.assertFalse((log_dir / "hub.log.1").exists())
            self.assertTrue(completed.wait(2))
            thread.join(timeout=2)
            self.assertEqual((log_dir / "hub.log").read_bytes(), b"next record\n")
            self.assertEqual((log_dir / "hub.log.1").stat().st_size, 4096)

    def test_persistent_settings_refresh_and_reload_without_overriding_custom_logger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "XMHUB_LOG_LEVEL": "", "XMHUB_LOG_SETTINGS_FILE": ""}):
            root = Path(tmp)
            config = root / "explicit-settings" / "custom.json"
            decoy = root / "data/plugin/plugin-hub/security/log-settings.json"
            atomic_write_private_json(decoy, {"level": "CRITICAL", "maxFileMiB": 8})
            # Even a root/log directory resembling the host must not imply a
            # configuration path. An independent build may use that layout.
            independent, _ = self._make_logger("webdav", root=root)
            self.assertEqual(independent.level, logging.INFO)
            self.assertEqual(self._persistent_handler(independent).max_bytes, 1024 * 1024)
            clock = [10.0]
            with patch.object(log_utils.time, "monotonic", side_effect=lambda: clock[0]):
                logger, stream = self._make_logger("hub", root=root, settings_path=config)
                handler = self._persistent_handler(logger)
                self.assertEqual((logger.level, handler.max_bytes), (logging.INFO, 1024 * 1024))
                atomic_write_private_json(config, {"level": "DEBUG", "maxFileMiB": 2})
                log_utils.log_event(logger, logging.DEBUG, "before_ttl")
                self.assertNotIn("before_ttl", stream.getvalue())
                clock[0] += log_utils.LOG_SETTINGS_CHECK_SECONDS
                log_utils.log_event(logger, logging.DEBUG, "after_ttl", persist=True)
                self.assertIn("after_ttl", stream.getvalue())
                self.assertEqual(handler.max_bytes, 2 * 1024 * 1024)
                self.assertFalse((handler.log_dir / handler.filename).exists())
                log_utils._close_handlers(logger)
                logger, _ = self._make_logger("hub", root=root, settings_path=config)
                self.assertEqual(logger.level, logging.DEBUG)
                atomic_write_private_json(config, {"level": "ERROR", "maxFileMiB": 1})
                clock[0] += log_utils.LOG_SETTINGS_CHECK_SECONDS
                log_utils.log_event(logger, logging.WARNING, "next_setting")
                self.assertEqual(logger.level, logging.ERROR)
                self.assertEqual(self._persistent_handler(logger).max_bytes, 1024 * 1024)
                ext, _ = self._make_logger("external", root=root)
                self.assertEqual(ext.level, logging.INFO)
                custom, _ = self._make_logger("webdav", root=root, settings_path=config,
                                              level="WARNING", max_bytes=4096)
                self.assertEqual(custom.level, logging.WARNING)
                self.assertEqual(self._persistent_handler(custom).max_bytes, 4096)
                # First-party unit opt-in works at any explicitly provided path.
                with patch.dict(os.environ, {"XMHUB_LOG_SETTINGS_FILE": str(decoy)}):
                    managed, _ = self._make_logger("dockerctl", log_dir=root / "ordinary-logs")
                    self.assertEqual(managed.level, logging.CRITICAL)
                    self.assertEqual(self._persistent_handler(managed).max_bytes, 8 * 1024 * 1024)
                    atomic_write_private_json(decoy, {"level": "DEBUG", "maxFileMiB": 3})
                    clock[0] += log_utils.LOG_SETTINGS_CHECK_SECONDS
                    log_utils.log_event(managed, logging.DEBUG, "managed_setting_changed")
                    self.assertEqual(managed.level, logging.DEBUG)
                    self.assertEqual(self._persistent_handler(managed).max_bytes, 3 * 1024 * 1024)
                    explicit = log_utils.get_service_logger("nvr", root=root,
                                                            default_log_dir=root / "lazy-logs", settings_path=config)
                    self.addCleanup(log_utils._close_handlers, explicit)
                    self.assertEqual(explicit.level, logging.ERROR)
                    self.assertEqual(self._persistent_handler(explicit).max_bytes, 1024 * 1024)
                config.write_text("not valid json", encoding="utf-8")
                self.assertEqual(log_utils.read_log_settings(config), log_utils.LOG_SETTINGS_DEFAULTS)
                with self.assertRaises(ValueError):
                    log_utils.read_log_settings(config, strict=True)

    def test_log_settings_trusted_boundary_and_invalid_environment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "XMHUB_LOG_LEVEL": "INVALID_SYNTHETIC_LEVEL", "XMHUB_LOG_SETTINGS_FILE": ""}):
            base = Path(tmp)
            actual = base / "system"
            actual.mkdir()
            alias = actual
            if os.name == "posix":
                alias = base / "alias"
                alias.symlink_to(actual, target_is_directory=True)
            trusted_root = alias / "trusted"
            config = trusted_root / "cfg" / "settings.json"
            atomic_write_private_json(actual / "trusted/cfg/settings.json", {"level":"DEBUG","maxFileMiB":3})
            # A normal OS-level alias above an explicitly trusted root isn't
            # a symlink inside the root or a symlink to the settings file.
            self.assertEqual(log_utils.read_log_settings(config, strict=True, stop_at=trusted_root)["level"], "DEBUG")
            logger, stream = self._make_logger("hub", root=trusted_root, settings_path=config,
                                              log_dir=actual / "logs")
            self.assertEqual(logger.level, logging.DEBUG)
            self.assertEqual(self._persistent_handler(logger).max_bytes, 3 * 1024 * 1024)
            self.assertIn("event=invalid_log_level_environment", stream.getvalue())
            self.assertNotIn("INVALID_SYNTHETIC_LEVEL", stream.getvalue())
            log_utils._close_handlers(logger)
            # A link inside the trust boundary must still fail closed.
            if os.name == "posix":
                link_parent = actual / "trusted/link"
                link_parent.symlink_to(config.parent.resolve(), target_is_directory=True)
                link_file = actual / "trusted/cfg/linked.json"
                link_file.symlink_to(config.resolve())
                for unsafe in (trusted_root / "link/settings.json", trusted_root / "cfg/linked.json"):
                    self.assertEqual(log_utils.read_log_settings(unsafe, stop_at=trusted_root), log_utils.LOG_SETTINGS_DEFAULTS)
                    with self.assertRaises(ValueError):
                        log_utils.read_log_settings(unsafe, strict=True, stop_at=trusted_root)
            # The log sandbox is not necessarily the settings directory.
            external = base / "external/a/b/c/settings.json"
            atomic_write_private_json(external, {"level":"ERROR","maxFileMiB":2})
            independent, _ = self._make_logger("dockerctl", root=actual / "other-root", settings_path=external)
            self.assertEqual(independent.level, logging.ERROR)
            self.assertEqual(self._persistent_handler(independent).max_bytes, 2 * 1024 * 1024)

    def test_cleanup_service_logs_allowlist_and_dir_removal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            log_dir = root / "data/plugin/plugin-hub/logs"
            log_dir.mkdir(parents=True)
            for name in ("hub.log", "hub.log.1", "dockerctl.log", "dockerctl.log.1", "custom-keep.log"):
                (log_dir / name).write_text("line\n", encoding="utf-8")

            removed_plugin = log_utils.cleanup_service_logs(log_dir, ["dockerctl", "../etc/passwd"], stop_at=root)
            self.assertEqual(set(removed_plugin), {"dockerctl.log", "dockerctl.log.1"})
            self.assertFalse((log_dir / "dockerctl.log").exists())
            self.assertFalse((log_dir / "dockerctl.log.1").exists())
            self.assertTrue((log_dir / "hub.log").is_file())
            self.assertTrue((log_dir / "custom-keep.log").is_file())

            # Not empty -> directory stays even with remove_empty_dir=True
            log_utils.cleanup_service_logs(log_dir, ["hub"], remove_empty_dir=True, stop_at=root)
            self.assertFalse((log_dir / "hub.log").exists())
            self.assertTrue(log_dir.is_dir())

            # Empty after removing remaining files -> remove_empty_dir=True removes directory
            (log_dir / "custom-keep.log").unlink()
            log_utils.cleanup_service_logs(log_dir, ["hub"], remove_empty_dir=True, stop_at=root)
            self.assertFalse(log_dir.exists())


if __name__ == "__main__":
    unittest.main()
