"""Unit tests for hub.log_utils dual-tier logging, redaction, rotation, dedup, and cleanup."""

from __future__ import annotations

import io
import logging
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import log_utils


class LogUtilsTest(unittest.TestCase):
    def _make_logger(
        self,
        service_id: str,
        *,
        log_dir: Path | None = None,
        root: Path | None = None,
        enable_persistent: bool = True,
        level: str | int | None = None,
        max_bytes: int = log_utils.PERSISTENT_MAX_BYTES,
        dedup_window_sec: float = 0.0,
    ) -> tuple[logging.Logger, io.StringIO]:
        stream = io.StringIO()
        default_log_dir = (root / "data/plugin/plugin-hub/logs") if (log_dir is None and root is not None) else None
        logger = log_utils.configure_service_logger(
            service_id,
            log_dir=log_dir,
            default_log_dir=default_log_dir,
            root=root,
            enable_persistent=enable_persistent,
            level=level,
            stream=stream,
            max_bytes=max_bytes,
            dedup_window_sec=dedup_window_sec,
        )
        self.addCleanup(log_utils._close_handlers, logger)
        return logger, stream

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

            self.assertNotIn("fake=injected", "fake=forged")
            self.assertIn('Authorization: [REDACTED]"', persisted)
            self.assertIn('Cookie: [REDACTED]"', persisted)
            self.assertIn('X-Hub-Session: [REDACTED]"', persisted)
            self.assertIn('X-CSRF-Token: [REDACTED]"', persisted)
            lines = stderr_text.splitlines()
            self.assertEqual(len(lines), 14)
            for line in lines:
                self.assertTrue(line.startswith("<4>[pcbackup] ") or line.startswith("<3>[pcbackup] "))
                self.assertFalse(line.startswith("<3>[hub]"))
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
