"""Windows PC Backup companion scanner filter patterns and full-verify propagation tests."""

from __future__ import annotations

import io
import json
import os
import secrets
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from companion.pcbackup import scanner
from companion.pcbackup.cli import main as companion_cli_main
from companion.pcbackup.engine import CompanionController
from companion.pcbackup.scanner import scan_authorized_directory
from companion.pcbackup.tls_client import NasApiError, PinnedNasClient
from tests._pcbackup_tls import start_live_tls_nas


class PcBackupCompanionFiltersVerifyTest(unittest.TestCase):
    def test_scanner_filters_matching_directories_and_relative_patterns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "project"
            (src_dir / "project.tmp").mkdir(parents=True)
            (src_dir / "node_modules" / "pkg").mkdir(parents=True)
            (src_dir / "cache").mkdir(parents=True)
            (src_dir / "nested" / "cache").mkdir(parents=True)
            (src_dir / "docs").mkdir(parents=True)
            (src_dir / "build").mkdir(parents=True)
            (src_dir / "sub" / "cache").mkdir(parents=True)
            (src_dir / "other" / "cache").mkdir(parents=True)
            (src_dir / "logs" / "cache").mkdir(parents=True)
            (src_dir / "logs" / "sub" / "cache").mkdir(parents=True)
            (src_dir / "logs" / "app.log").mkdir(parents=True)
            (src_dir / "ignored.del").mkdir(parents=True)

            (src_dir / "keep.txt").write_text("keep", encoding="utf-8")
            (src_dir / ".env.example").write_text("PORT=8080\n", encoding="utf-8")
            (src_dir / "scratch.tmp").write_text("temp", encoding="utf-8")
            # Legacy *.tmp rule must NOT skip project.tmp/ directory or its regular files
            (src_dir / "project.tmp" / "report.txt").write_text("important", encoding="utf-8")
            (src_dir / "project.tmp" / "temp.tmp").write_text("temp inside dir", encoding="utf-8")
            # Non-trailing-slash rule matches files only, not directories
            (src_dir / "node_modules" / "pkg" / "index.js").write_text("module.exports = {};\n", encoding="utf-8")
            (src_dir / "nested" / "node_modules").write_text("regular file named node_modules", encoding="utf-8")
            # Trailing-slash directory rules prune matching directories without affecting same-named files
            (src_dir / "cache" / "root.bin").write_bytes(b"cached")
            (src_dir / "nested" / "cache" / "deep.bin").write_bytes(b"cached")
            (src_dir / "docs" / "cache").write_text("regular file named cache", encoding="utf-8")
            (src_dir / "build" / "out.bin").write_bytes(b"artifact")
            (src_dir / "nested" / "build").write_text("regular file named build", encoding="utf-8")
            (src_dir / "sub" / "cache" / "skip.txt").write_text("skip", encoding="utf-8")
            (src_dir / "other" / "cache" / "keep.txt").write_text("keep", encoding="utf-8")
            (src_dir / "logs" / "cache" / "skip.bin").write_bytes(b"log-cache")
            (src_dir / "logs" / "sub" / "cache" / "keep.txt").write_text("keep", encoding="utf-8")
            (src_dir / "logs" / "debug.log").write_text("log", encoding="utf-8")
            (src_dir / "logs" / "summary.txt").write_text("summary", encoding="utf-8")
            # Non-trailing-slash relative file rule logs\*.log must NOT prune directory logs/app.log/
            (src_dir / "logs" / "app.log" / "keep.txt").write_text("keep", encoding="utf-8")
            (src_dir / "ignored.del" / "child.txt").write_text("ignored", encoding="utf-8")

            logs_src = root / "logs-depth"
            (logs_src / "logs" / "year").mkdir(parents=True)
            (logs_src / "logs" / "current.log").write_text("current", encoding="utf-8")
            (logs_src / "logs" / "year" / "historic.log").write_text("historic", encoding="utf-8")
            (logs_src / "logs" / "year" / "memo.txt").write_text("memo", encoding="utf-8")

            ctrl = CompanionController(data_dir=root / "comp")
            try:
                auth_src = ctrl.authorize_directory(src_dir, label="Project")
                src_obj = ctrl.config_store.resolve_authorized_source(auth_src["sourceId"])
                # Synthetic regression combining legacy default file rules + new trailing-slash directory rules
                legacy_patterns = list(ctrl.config_store.config.filterPatterns)
                patterns = [
                    *legacy_patterns,
                    "node_modules",
                    "cache/",
                    "logs/cache/",
                    "build/",
                    r"sub\cache\\",
                    r"logs\*.log",
                    "*.del/",
                    "/",
                ]
                res = scan_authorized_directory(src_obj, filter_patterns=patterns)

                # Relative-only directory rule (without global cache/) verifies logs/cache/ only prunes logs/cache
                res_rel_dir = scan_authorized_directory(src_obj, filter_patterns=[*legacy_patterns, "logs/cache/", "*.del/"])

                logs_auth = ctrl.authorize_directory(logs_src, label="LogsDepth")
                logs_obj = ctrl.config_store.resolve_authorized_source(logs_auth["sourceId"])
                res_rel_log = scan_authorized_directory(logs_obj, filter_patterns=["logs/*.log"])
                res_any_log = scan_authorized_directory(logs_obj, filter_patterns=["*.log"])
            finally:
                ctrl.close()

            rel_set = {f.rel_path for f in res.files}
            self.assertEqual(
                rel_set,
                {
                    "keep.txt",
                    ".env.example",
                    "project.tmp/report.txt",
                    "node_modules/pkg/index.js",
                    "docs/cache",
                    "nested/build",
                    "logs/summary.txt",
                    "logs/app.log/keep.txt",
                },
            )
            # Filtered: scratch.tmp, project.tmp/temp.tmp, nested/node_modules, cache/, nested/cache/,
            # build/, sub/cache/, other/cache/ (matched by cache/), logs/cache/, logs/sub/cache/ (matched by cache/),
            # logs/debug.log, ignored.del/
            self.assertEqual(res.filtered_count, 12)
            # Excluded ignored.del/ directory must not produce a skipped constraint issue
            self.assertEqual(res.skipped_count, 0)
            self.assertEqual(res.issues, [])

            # Relative directory rule logs/cache/ prunes logs/cache/ while keeping other/cache/ and logs/sub/cache/
            rel_dir_set = {f.rel_path for f in res_rel_dir.files}
            self.assertNotIn("logs/cache/skip.bin", rel_dir_set)
            self.assertIn("other/cache/keep.txt", rel_dir_set)
            self.assertIn("logs/sub/cache/keep.txt", rel_dir_set)
            self.assertIn("project.tmp/report.txt", rel_dir_set)
            self.assertNotIn("project.tmp/temp.tmp", rel_dir_set)

            # Per-segment matching: logs/*.log excludes only first-level logs/current.log;
            # *.log matches at any depth and excludes both logs/current.log and logs/year/historic.log.
            self.assertEqual(
                {f.rel_path for f in res_rel_log.files},
                {"logs/year/historic.log", "logs/year/memo.txt"},
            )
            self.assertEqual(res_rel_log.filtered_count, 1)
            self.assertEqual(
                {f.rel_path for f in res_any_log.files},
                {"logs/year/memo.txt"},
            )
            self.assertEqual(res_any_log.filtered_count, 2)

            # Windows case folding and backslash normalization in _matches_filter_pattern
            with mock.patch.object(scanner.os, "name", "nt"):
                self.assertFalse(
                    scanner._matches_filter_pattern(
                        "Project.TMP", ["*.tmp"], rel_posix="Project.TMP", is_dir=True
                    )
                )
                self.assertFalse(
                    scanner._matches_filter_pattern(
                        "Node_Modules", ["node_modules"], rel_posix="Node_Modules", is_dir=True
                    )
                )
                self.assertTrue(
                    scanner._matches_filter_pattern(
                        "Node_Modules", ["node_modules"], rel_posix="Node_Modules", is_dir=False
                    )
                )
                self.assertTrue(
                    scanner._matches_filter_pattern(
                        "Node_Modules", ["node_modules/"], rel_posix="Node_Modules", is_dir=True
                    )
                )
                self.assertFalse(
                    scanner._matches_filter_pattern(
                        "Node_Modules", ["node_modules/"], rel_posix="Node_Modules", is_dir=False
                    )
                )
                self.assertTrue(
                    scanner._matches_filter_pattern(
                        "Cache", [r"Sub\Cache\\"], rel_posix="sub/Cache", is_dir=True
                    )
                )
                self.assertFalse(
                    scanner._matches_filter_pattern(
                        "Cache", [r"Sub\Cache\\"], rel_posix="sub/Cache", is_dir=False
                    )
                )
                self.assertFalse(
                    scanner._matches_filter_pattern(
                        "Build", ["build/", "*.tmp"], rel_posix="Build", is_dir=False
                    )
                )
                self.assertTrue(
                    scanner._matches_filter_pattern(
                        "Build.TMP", ["build/", "*.tmp"], rel_posix="Build.TMP", is_dir=False
                    )
                )
                self.assertTrue(
                    scanner._matches_filter_pattern(
                        "Current.log", [r"Logs\*.LOG"], rel_posix="logs/Current.log", is_dir=False
                    )
                )
                self.assertFalse(
                    scanner._matches_filter_pattern(
                        "App.log", [r"Logs\*.LOG"], rel_posix="logs/App.log", is_dir=True
                    )
                )
                self.assertFalse(
                    scanner._matches_filter_pattern(
                        "Historic.log", [r"Logs\*.LOG"], rel_posix="logs/year/Historic.log", is_dir=False
                    )
                )

    def test_full_verify_propagates_to_nas_plan_and_repairs_corrupted_large_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with start_live_tls_nas(work) as nas:
                auth = nas["admin_login"]()
                pair_doc = nas["admin_post"](
                    "/api/companion/pairings",
                    {"nasUrl": nas["hub_base"], "label": "FullVerifyPC"},
                    auth,
                )
                src = work / "pc-full-verify"
                src.mkdir(parents=True)
                original_bytes = secrets.token_bytes(128 * 1024)
                (src / "archive.bin").write_bytes(original_bytes)

                ctrl = CompanionController(
                    data_dir=work / "comp-full-verify",
                    chunk_size_bytes=32 * 1024,
                    batch_file_limit=10,
                    retry_delays=(0.02,),
                )
                try:
                    snap = ctrl.pair_with_bundle(pair_doc["pairingBundle"], device_name="WinFullVerify")
                    sid = ctrl.authorize_directory(src, label="Archive")["sourceId"]
                    ctrl.refresh_from_nas()
                    jid = nas["admin_post"](
                        "/api/jobs",
                        {
                            "deviceId": snap["deviceId"],
                            "sourceId": sid,
                            "nasTargetPath": "/nas/pool0/u10001/data/FullVerifySync",
                            "schedule": "6h",
                        },
                        auth,
                    )["job"]["id"]

                    res_init = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res_init[0]["phase"], "completed")
                    self.assertEqual(res_init[0]["summary"]["backedUp"], 1)
                    nas_file = nas["pool_mount"] / "u10001" / "data" / "FullVerifySync" / "archive.bin"
                    self.assertEqual(nas_file.read_bytes(), original_bytes)

                    # Simulate silent bitrot on a >64 KiB NAS file with preserved [st_ino, st_mtime_ns, st_ctime_ns].
                    corrupted_bytes = bytes([b ^ 0xFF for b in original_bytes[:4096]]) + original_bytes[4096:]
                    with nas_file.open("r+b") as fh:
                        fh.write(corrupted_bytes)
                    aged_ns = time.time_ns() - 5_000_000_000
                    os.utime(nas_file, ns=(aged_ns, aged_ns))
                    st_after = os.lstat(nas_file)
                    nas["backend"]._manifests[jid]["archive.bin"]["nasStat"] = [
                        int(st_after.st_ino),
                        int(st_after.st_mtime_ns),
                        int(getattr(st_after, "st_ctime_ns", st_after.st_mtime_ns)),
                    ]

                    plan_calls: list[tuple[dict[str, Any], float | None]] = []
                    orig_req = PinnedNasClient._request_json

                    def _spy_request_json(
                        self_c: PinnedNasClient,
                        method: str,
                        subpath: str,
                        *,
                        payload: dict[str, Any] | None = None,
                        include_bearer: bool = True,
                        timeout: float | None = None,
                    ) -> dict[str, Any]:
                        if subpath == "/api/jobs/plan" and payload is not None:
                            plan_calls.append((dict(payload), timeout))
                        return orig_req(
                            self_c,
                            method,
                            subpath,
                            payload=payload,
                            include_bearer=include_bearer,
                            timeout=timeout,
                        )

                    with mock.patch.object(PinnedNasClient, "_request_json", _spy_request_json):
                        res_normal = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res_normal[0]["phase"], "completed")
                    self.assertEqual(res_normal[0]["summary"]["backedUp"], 0)
                    self.assertEqual(res_normal[0]["summary"]["unchanged"], 1)
                    self.assertEqual(len(plan_calls), 1)
                    self.assertNotIn("fullVerify", plan_calls[0][0])
                    self.assertEqual(plan_calls[0][1], 60.0)
                    self.assertEqual(nas_file.read_bytes(), corrupted_bytes)

                    plan_calls.clear()
                    with mock.patch.object(PinnedNasClient, "_request_json", _spy_request_json):
                        res_full = ctrl.run_sync_cycle(target_job_id=jid, full_verify=True, force=True)
                    self.assertEqual(res_full[0]["phase"], "completed")
                    self.assertEqual(res_full[0]["summary"]["backedUp"], 1)
                    self.assertEqual(res_full[0]["summary"]["unchanged"], 0)
                    self.assertEqual(res_full[0]["summary"]["failed"], 0)
                    self.assertEqual(len(plan_calls), 1)
                    self.assertIs(plan_calls[0][0].get("fullVerify"), True)
                    self.assertGreater(plan_calls[0][1] or 0.0, 60.0)
                    self.assertEqual(nas_file.read_bytes(), original_bytes)
                finally:
                    ctrl.close()

    def test_full_verify_old_backend_unexpected_fields_fails_with_upgrade_hint(self) -> None:
        """Old NAS backends reject fullVerify with 400 UNEXPECTED_FIELDS; fail explicitly without silent downgrade."""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with start_live_tls_nas(work) as nas:
                auth = nas["admin_login"]()
                pair_doc = nas["admin_post"](
                    "/api/companion/pairings",
                    {"nasUrl": nas["hub_base"], "label": "OldBackendPC"},
                    auth,
                )
                src = work / "pc-old-backend"
                src.mkdir(parents=True)
                (src / "doc.txt").write_bytes(b"hello-world")

                ctrl = CompanionController(
                    data_dir=work / "comp-old-backend",
                    chunk_size_bytes=32 * 1024,
                    batch_file_limit=10,
                    retry_delays=(0.01,),
                )
                try:
                    snap = ctrl.pair_with_bundle(pair_doc["pairingBundle"], device_name="WinOldBackend")
                    sid = ctrl.authorize_directory(src, label="Docs")["sourceId"]
                    ctrl.refresh_from_nas()
                    jid = nas["admin_post"](
                        "/api/jobs",
                        {
                            "deviceId": snap["deviceId"],
                            "sourceId": sid,
                            "nasTargetPath": "/nas/pool0/u10001/data/OldBackendSync",
                            "schedule": "6h",
                        },
                        auth,
                    )["job"]["id"]

                    plan_payloads: list[dict[str, Any]] = []
                    orig_req = PinnedNasClient._request_json

                    def _old_backend_request_json(
                        self_c: PinnedNasClient,
                        method: str,
                        subpath: str,
                        *,
                        payload: dict[str, Any] | None = None,
                        include_bearer: bool = True,
                        timeout: float | None = None,
                    ) -> dict[str, Any]:
                        if subpath == "/api/jobs/plan" and payload is not None:
                            plan_payloads.append(dict(payload))
                            if "fullVerify" in payload:
                                raise NasApiError(
                                    status=400,
                                    error_code="UNEXPECTED_FIELDS",
                                    message="请求包含未授权字段: fullVerify",
                                )
                        return orig_req(
                            self_c,
                            method,
                            subpath,
                            payload=payload,
                            include_bearer=include_bearer,
                            timeout=timeout,
                        )

                    with mock.patch.object(PinnedNasClient, "_request_json", _old_backend_request_json):
                        res_full = ctrl.run_sync_cycle(target_job_id=jid, full_verify=True, force=True)
                    self.assertEqual(len(res_full), 1)
                    self.assertEqual(res_full[0]["phase"], "failed")
                    self.assertEqual(res_full[0]["errorCode"], "UNEXPECTED_FIELDS")
                    self.assertIn("升级", res_full[0]["error"])
                    self.assertIn("fullVerify", res_full[0]["error"])
                    # Must not silently downgrade and retry without fullVerify.
                    self.assertEqual(len(plan_payloads), 1)
                    self.assertIs(plan_payloads[0].get("fullVerify"), True)

                    # Normal sync remains backward-compatible with older backends (omits fullVerify).
                    plan_payloads.clear()
                    with mock.patch.object(PinnedNasClient, "_request_json", _old_backend_request_json):
                        res_normal = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res_normal[0]["phase"], "completed")
                    self.assertEqual(len(plan_payloads), 1)
                    self.assertNotIn("fullVerify", plan_payloads[0])
                finally:
                    ctrl.close()

if __name__ == "__main__":
    unittest.main()
