"""Security, sanitization, size-budget, enrichment, and parity tests for hub.diagnostics."""

from __future__ import annotations

import base64
import hashlib
import http.client
import http.cookiejar
import http.server
import json
import os
import re
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hub import cli as hub_cli
from hub import deploy as deploy_mod
from hub import diagnostics as diag_mod
from hub import download_bridge as dl_bridge_mod
from hub.developer_mode import DeveloperModeStore
from hub.installer import HubInstaller
from hub.server import HubWebServer
from hub.signing import ensure_signing_key, sign_detached
from hub.version import HUB_VERSION
from tests._helpers import build_sample_catalog, json_request, snapshot_tree, start_test_server


from tests.helpers.diagnostics_fixtures import (
    HubDiagnosticsTestBase,
    _AfUnixHealthHandler,
    _jlog,
    _make_signed_third_party_source,
    _write_managed_state,
)


class HubDiagnosticsLogsTest(HubDiagnosticsTestBase):
    def test_journal_fetch_lookahead_counts_raw_rows_before_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for full, limit_name in ((False, "MAX_LOG_FETCH_ENTRIES_PER_UNIT"), (True, "MAX_FULL_LOG_FETCH_ENTRIES_PER_UNIT")):
                for count in (2, 3):
                    rows = [_jlog("first"), _jlog("Cookie: private-sentinel"), _jlog("last")][-count:]
                    def fake_journal(cmd, _end):
                        self.assertEqual(cmd[cmd.index("-n") + 1], "3")
                        yield "\n".join(reversed(rows) if "--reverse" in cmd else rows).encode()
                    with patch.object(diag_mod, limit_name, 2), patch.object(diag_mod, "_journal_output_chunks", fake_journal):
                        report = diag_mod._finish_diagnostics(
                            {"sectionStatus": {}}, root, "2026-01-01T00:00:00Z",
                            ["xmhub-quicknote.service"], include_logs=True, window_minutes=60,
                            full_logs=full, eff_execute=True, log_runner=None, plugin_id="quicknote",
                        )
                    self.assertEqual(report["truncated"], count == 3)
                    self.assertEqual("per_unit_fetch_limit_reached" in report["truncationReasons"], count == 3)
                    self.assertEqual([e["message"] for e in report["logs"]["entries"]], ["last"])
                    self.assertEqual(report["logs"]["droppedUnsafeCount"], 1)

            # A Unicode line separator within a valid JSON MESSAGE must not be counted
            # as an extra row or cause one of the two actual entries to be dropped.
            raw = "\n".join([_jlog("first"), _jlog("second\u2028message")]) + "\n"
            with patch.object(diag_mod, "MAX_LOG_FETCH_ENTRIES_PER_UNIT", 2):
                report = diag_mod._finish_diagnostics(
                    {"sectionStatus": {}}, root, "2026-01-01T00:00:00Z", ["xmhub-quicknote.service"],
                    include_logs=True, window_minutes=60, full_logs=False, eff_execute=False,
                    log_runner=lambda *_: SimpleNamespace(returncode=0, stdout=raw), plugin_id="quicknote",
                )
            self.assertFalse(report["truncated"])
            self.assertEqual([e["message"] for e in report["logs"]["entries"]], ["first", "second message"])

    def test_default_log_byte_budget_keeps_latest_complete_rows_in_time_order(self) -> None:
        rows = [(_jlog(msg) + "\n").encode() for msg in ("oldest", "最近一次正常记录", "故障")]

        def fake_journal(cmd, _end):
            for row in reversed(rows) if "--reverse" in cmd else rows:
                yield row[:7]
                yield row[7:]

        total = sum(map(len, rows))
        for limit, expected, reason in (
            (total, rows, ""),
            (total - 1, rows[1:], "byte_limit"),
            (len(rows[-1]) - 1, [], "byte_limit"),
        ):
            with self.subTest(limit=limit), patch.object(diag_mod, "_journal_output_chunks", fake_journal), \
                    patch.object(diag_mod, "MAX_DIAGNOSTICS_BYTES", limit):
                proc = diag_mod._default_log_runner("xiaomi-plugin-hub.service", 60, 1.0)
                self.assertEqual(proc.stdout.encode(), b"".join(expected))
                self.assertEqual(proc.stderr, reason)

    def test_default_log_runner_flags_and_boot_restore_window(self) -> None:
        recorded_cmds: list[list[str]] = []

        def _fake_chunks(cmd, _end):
            recorded_cmds.append(list(cmd))
            yield b""

        with patch.object(diag_mod, "_journal_output_chunks", side_effect=_fake_chunks):
            diag_mod._default_log_runner("xiaomi-plugin-hub.service", 120, 2.0)
            diag_mod._default_log_runner("xiaomi-plugin-hub-restore.service", 120, 2.0)
            diag_mod._default_log_runner(diag_mod.BOOT_RESTORE_SYSLOG_TARGET, 120, 2.0)
            diag_mod._default_log_runner("xmhub-songloft.service", 120, 2.0)

        self.assertIn("--since=-120m", recorded_cmds[0])
        self.assertFalse(any(arg.startswith("--priority") for arg in recorded_cmds[0]))
        self.assertIn("-b", recorded_cmds[1])
        self.assertIn("--unit=xiaomi-plugin-hub-restore.service", recorded_cmds[1])
        self.assertNotIn("--since=-120m", recorded_cmds[1])
        self.assertIn("-b", recorded_cmds[2])
        self.assertIn("--identifier=xiaomi-plugin-hub-restore", recorded_cmds[2])
        self.assertIn("--unit=xmhub-songloft.service", recorded_cmds[3])
        self.assertIn("--since=-120m", recorded_cmds[3])

        with self.assertRaises(ValueError):
            diag_mod._default_log_runner("sshd.service", 60, 2.0)
        with self.assertRaises(ValueError):
            diag_mod._default_log_runner("nginx.service", 60, 2.0)

    def test_oversized_logs_timeout_permission_and_corrupted_components_degrade_within_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            self._prepare_nas_with_secrets(root)
            # Corrupt native-projections.json and remove trusted anchor to test partial degradation
            (root / "data/plugin/plugin-hub/native-projections.json").write_text("{broken", encoding="utf-8")
            (root / "data/plugin/plugin-hub/trusted-repository-public.pem").unlink()

            call_idx = 0

            def _mixed_runner(unit: str, _win: int, _to: float):
                nonlocal call_idx
                call_idx += 1
                if call_idx == 1:
                    raise subprocess.TimeoutExpired(cmd=["journalctl", unit], timeout=2.5)
                if call_idx == 2:
                    raise PermissionError("journald denied")
                huge_msg = "E" * 400
                return SimpleNamespace(
                    returncode=0,
                    stdout="\n".join(_jlog(f"unit={unit} idx={i} {huge_msg}") for i in range(60)),
                    stderr="",
                )

            with patch.object(diag_mod, "MAX_DIAGNOSTICS_BYTES", 8192):
                report = diag_mod.collect_diagnostics(
                    root=root,
                    catalog_dir=root / "data/plugin/plugin-hub/catalog",
                    public_key=root / "data/plugin/plugin-hub/trusted-repository-public.pem",
                    user_id="u10001",
                    include_logs=True,
                    log_runner=_mixed_runner,
                )
            encoded = (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            self.assertLessEqual(len(encoded), 8192)
            self.assertTrue(report["truncated"])
            self.assertEqual(report["sectionStatus"]["hub"], "degraded")
            self.assertEqual(report["sectionStatus"]["plugins"], "degraded")
            self.assertEqual(report["sectionStatus"]["logs"], "degraded")
            self.assertEqual(report["plugins"]["packages"][0]["id"], "dockerctl")
            self.assertEqual(
                {o["reason"] for o in report["logs"]["omittedUnits"]},
                {"timeout", "permission_denied"},
            )

    def test_persistent_logs_collection_redaction_symlinks_and_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            self._prepare_nas_with_secrets(root, plant_corrupt_lan_auth=False)
            # Deployment normally exits after these lifecycle events. The
            # in-process fixture must flush the batched logger before testing
            # the persisted log reader (and before planting its crafted files).
            for service_id in ("hub-deploy", "hub"):
                for handler in deploy_mod.log_utils.get_service_logger(service_id).handlers:
                    handler.flush()
            hub_base = root / "data/plugin/plugin-hub"
            logs_dir = hub_base / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)

            # Create chronological .log.1 and .log plus unsafe lines that emit-time redaction would miss if hand-edited
            (logs_dir / "hub.log.1").write_text(
                "2026-12-10T01:00:00Z [INFO] [hub] event=service_started version=1.0.0\n",
                encoding="utf-8",
            )
            (logs_dir / "hub.log").write_text(
                "\n".join(
                    [
                        "2026-12-10T02:00:00Z [ERROR] [hub] event=fail path=/nas/pool0/u10001/data/private-tax.pdf",
                        "2026-12-10T02:01:00Z [WARNING] [hub] rtsps://owner:CamPass@camera.invalid/stream1",
                        "2026-12-10T02:02:00Z [WARNING] [hub] Cookie: xiaomi_plugin_hub_session=LEAK_COOKIE",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            # Non-allowlisted file must never be read
            (logs_dir / "random.log").write_text("SHOULD_NOT_BE_READ\n", encoding="utf-8")
            # Symlinked allowlisted log must be refused cleanly
            if hasattr(os, "symlink"):
                outside = work / "outside-secret.txt"
                outside.write_text("OUTSIDE_SECRET_LINE\n", encoding="utf-8")
                (logs_dir / "dockerctl.log").symlink_to(outside)

            # Off by default -> persistent fields remain empty
            off_report = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                include_logs=False,
            )
            self.assertEqual(off_report["logs"]["persistentFilesRead"], [])
            self.assertEqual(off_report["logs"]["persistentEntries"], [])
            self.assertEqual(off_report["logs"]["persistentOmittedFiles"], [])

            on_report = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                include_logs=True,
                log_runner=lambda *_a: SimpleNamespace(returncode=0, stdout="", stderr=""),
            )
            self.assertEqual(on_report["logs"]["persistentFilesRead"], ["hub.log.1", "hub.log", "hub-deploy.log"])
            hub_entries = [e for e in on_report["logs"]["persistentEntries"] if e["service"] == "hub"]
            self.assertEqual(
                [e["file"] for e in hub_entries],
                ["hub.log.1", "hub.log"],
            )
            self.assertIn("/nas/pool0/[REDACTED_USER_PATH]", hub_entries[1]["message"])
            self.assertGreaterEqual(on_report["logs"]["droppedUnsafeCount"], 2)
            serialized = json.dumps(on_report, ensure_ascii=False)
            for forbidden in ("private-tax.pdf", "CamPass", "LEAK_COOKIE", "SHOULD_NOT_BE_READ", "OUTSIDE_SECRET_LINE"):
                self.assertNotIn(forbidden, serialized)
            if hasattr(os, "symlink"):
                self.assertEqual(on_report["sectionStatus"]["logs"], "degraded")
                self.assertIn({"file": "dockerctl.log", "reason": "unsafe_symlink"}, on_report["logs"]["persistentOmittedFiles"])

            # Budget check: oversized persistentEntries are trimmed within MAX_DIAGNOSTICS_BYTES
            (logs_dir / "webdav.log").write_text(
                "\n".join(f"2026-12-10T02:{i % 60:02d}:00Z [WARNING] [webdav] idx={i} " + ("X" * 200) for i in range(40))
                + "\n",
                encoding="utf-8",
            )
            with patch.object(diag_mod, "MAX_DIAGNOSTICS_BYTES", 8192):
                budget_report = diag_mod.collect_diagnostics(
                    root=root,
                    catalog_dir=hub_base / "catalog",
                    public_key=hub_base / "trusted-repository-public.pem",
                    user_id="u10001",
                    include_logs=True,
                    log_runner=lambda *_a: SimpleNamespace(returncode=0, stdout="", stderr=""),
                )
            encoded = (json.dumps(budget_report, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            self.assertLessEqual(len(encoded), 8192)
            self.assertTrue(budget_report["truncated"])

    def test_pool_hotplug_presence_and_docker_mount_guard_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            self._prepare_nas_with_secrets(root, plant_corrupt_lan_auth=False)
            hub_base = root / "data/plugin/plugin-hub"
            hotplug = root / "etc/syshotplug/pool/50.xiaomi-plugin-hub"
            hotplug.parent.mkdir(parents=True, exist_ok=True)
            hotplug.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

            guard_state = root / "run/xiaomi-plugin-hub-docker-mount-guard.json"
            guard_state.parent.mkdir(parents=True, exist_ok=True)
            guard_state.write_text(
                json.dumps(
                    {
                        "status": "restart_failed",
                        "dataRootScope": "nas_pool",
                        "dataRootSource": "uci",
                        "dataRootDisplay": "/nas/pool0/u10001/docker_data",
                        "reportedContainers": 0,
                        "poolContainerCount": 2,
                        "tmpfsDbNames": ["metadata.db"],
                        "persistentDbNames": [],
                        "restartAttempted": True,
                        "restartSucceeded": False,
                        "bridgeNatReplayed": False,
                        "checkedAt": 1733800000,
                        "detail": "failed on /nas/pool0/u10001/docker_data",
                    }
                ),
                encoding="utf-8",
            )
            report = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                include_logs=False,
            )
            self.assertTrue(report["hub"]["filesPresence"]["poolHotplugHook"])
            self.assertEqual(report["sectionStatus"]["hub"], "degraded")
            guard = report["hub"]["dockerMountGuard"]
            self.assertEqual(guard["status"], "restart_failed")
            self.assertTrue(guard["restartAttempted"])
            self.assertEqual(guard["dataRootDisplay"], "/nas/pool0/[REDACTED_USER_PATH]")
            self.assertNotIn("u10001", json.dumps(guard, ensure_ascii=False))

            # Symlinked hotplug hook must be reported False
            orig_is_symlink = Path.is_symlink
            with patch.object(
                Path,
                "is_symlink",
                autospec=True,
                side_effect=lambda p: True if p == hotplug else orig_is_symlink(p),
            ):
                sym_report = diag_mod.collect_diagnostics(
                    root=root,
                    catalog_dir=hub_base / "catalog",
                    public_key=hub_base / "trusted-repository-public.pem",
                    user_id="u10001",
                    include_logs=False,
                )
            self.assertFalse(sym_report["hub"]["filesPresence"]["poolHotplugHook"])

            # Missing hotplug hook must also report False
            hotplug.unlink()
            missing_report = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                include_logs=False,
            )
            self.assertFalse(missing_report["hub"]["filesPresence"]["poolHotplugHook"])

    def test_dynamic_log_waterfilling_and_full_logs_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            self._prepare_nas_with_secrets(root, plant_corrupt_lan_auth=False)
            hub_base = root / "data/plugin/plugin-hub"
            logs_dir = hub_base / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            _write_managed_state(
                root,
                plugin_id="nvr",
                name="摄像头录像",
                version="0.1.1",
                plugin_num_id=11005,
                port=18124,
                service="xiaomi-nvr.service",
                nginx="xiaomi-nvr.conf",
                first_party_bridge=True,
                native_projected=True,
                signer_fp=self._fp,
            )

            # 1) Total < 512 KiB: heavy unit (>40 journald lines) + heavy persistent (>25 lines)
            # must be exported 100% alongside quiet units with zero truncation.
            (logs_dir / "nvr.log").write_text(
                "\n".join(f"2026-12-10T01:{i % 60:02d}:00Z [WARNING] [nvr] persist_idx={i}" for i in range(45))
                + "\n",
                encoding="utf-8",
            )
            (logs_dir / "hub.log").write_text(
                "2026-12-10T01:00:00Z [INFO] [hub] event=quiet_boot\n",
                encoding="utf-8",
            )

            def _under_budget_runner(unit: str, _win: int, _to: float):
                if unit == "xiaomi-nvr.service":
                    return SimpleNamespace(
                        returncode=0,
                        stdout="\n".join(_jlog(f"nvr_line={i}") for i in range(85)),
                        stderr="",
                    )
                if unit == "xiaomi-plugin-hub.service":
                    return SimpleNamespace(returncode=0, stdout=_jlog("hub_quiet"), stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            under_report = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                include_logs=True,
                log_runner=_under_budget_runner,
            )
            self.assertFalse(under_report["truncated"])
            self.assertEqual(
                len([e for e in under_report["logs"]["entries"] if e["unit"] == "xiaomi-nvr.service"]),
                85,
            )
            self.assertEqual(
                len([e for e in under_report["logs"]["persistentEntries"] if e["service"] == "nvr"]),
                45,
            )

            # 2) Tight budget: quiet units preserved 100%, heavy unit gets all remaining surplus,
            # keeping newest entries.
            def _skewed_runner(unit: str, _win: int, _to: float):
                if unit == "xiaomi-nvr.service":
                    return SimpleNamespace(
                        returncode=0,
                        stdout="\n".join(_jlog(f"heavy_{i:03d} " + ("H" * 180)) for i in range(60)),
                        stderr="",
                    )
                if unit in ("xiaomi-plugin-hub.service", "xiaomi-dockerctl.service"):
                    return SimpleNamespace(returncode=0, stdout=_jlog(f"quiet_{unit}"), stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with patch.object(diag_mod, "MAX_DIAGNOSTICS_BYTES", 20480):
                skewed_report = diag_mod.collect_diagnostics(
                    root=root,
                    catalog_dir=hub_base / "catalog",
                    public_key=hub_base / "trusted-repository-public.pem",
                    user_id="u10001",
                    include_logs=True,
                    log_runner=_skewed_runner,
                )
            self.assertLessEqual(
                len((json.dumps(skewed_report, ensure_ascii=False, indent=2) + "\n").encode("utf-8")),
                20480,
            )
            self.assertTrue(skewed_report["truncated"])
            self.assertIn("log_budget_dynamic_trimmed", skewed_report["truncationReasons"])
            hub_j = [e for e in skewed_report["logs"]["entries"] if e["unit"] == "xiaomi-plugin-hub.service"]
            dk_j = [e for e in skewed_report["logs"]["entries"] if e["unit"] == "xiaomi-dockerctl.service"]
            nvr_j = [e for e in skewed_report["logs"]["entries"] if e["unit"] == "xiaomi-nvr.service"]
            self.assertEqual(len(hub_j), 1)
            self.assertEqual(len(dk_j), 1)
            self.assertGreater(len(nvr_j), 10)
            self.assertLess(len(nvr_j), 60)
            self.assertIn("heavy_059", nvr_j[-1]["message"])

            # 3) Multiple heavy units each receive a guaranteed minimum byte floor, and
            # 70%/30% pool budgets spill over in both directions.
            def _two_heavy_runner(unit: str, _win: int, _to: float):
                if unit in ("xiaomi-nvr.service", "xiaomi-dockerctl.service"):
                    return SimpleNamespace(
                        returncode=0,
                        stdout="\n".join(_jlog(f"{unit}_{i:03d} " + ("M" * 150)) for i in range(45)),
                        stderr="",
                    )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with patch.object(diag_mod, "MAX_DIAGNOSTICS_BYTES", 20480):
                multi_report = diag_mod.collect_diagnostics(
                    root=root,
                    catalog_dir=hub_base / "catalog",
                    public_key=hub_base / "trusted-repository-public.pem",
                    user_id="u10001",
                    include_logs=True,
                    log_runner=_two_heavy_runner,
                )
            nvr_cnt = len([e for e in multi_report["logs"]["entries"] if e["unit"] == "xiaomi-nvr.service"])
            dk_cnt = len([e for e in multi_report["logs"]["entries"] if e["unit"] == "xiaomi-dockerctl.service"])
            self.assertGreaterEqual(nvr_cnt, 8)
            self.assertGreaterEqual(dk_cnt, 8)
            self.assertLessEqual(abs(nvr_cnt - dk_cnt), 2)
            self.assertLess(nvr_cnt, 45)
            self.assertLess(dk_cnt, 45)

            # 3b) Bidirectional 70%/30% spillover between journald and persistentEntries:
            saved_logs = {p.name: p.read_text(encoding="utf-8") for p in logs_dir.iterdir() if p.is_file()}
            try:
                # Persistent -> Journald spillover when persistent logs are absent
                for p in list(logs_dir.iterdir()):
                    if p.is_file():
                        p.unlink()
                with patch.object(diag_mod, "MAX_DIAGNOSTICS_BYTES", 18432):
                    j_spill = diag_mod.collect_diagnostics(
                        root=root,
                        catalog_dir=hub_base / "catalog",
                        public_key=hub_base / "trusted-repository-public.pem",
                        user_id="u10001",
                        include_logs=True,
                        log_runner=_skewed_runner,
                    )
                self.assertEqual(j_spill["logs"]["persistentEntries"], [])
                j_base = json.loads(json.dumps(j_spill))
                j_base["logs"]["entries"] = []
                j_base["logs"]["persistentEntries"] = []
                j_budget = 18432 - diag_mod._utf8_json_bytes(j_base)
                j_used = sum(diag_mod._indented_entry_bytes(it) for it in j_spill["logs"]["entries"])
                self.assertGreater(j_used, int(j_budget * diag_mod.JOURNAL_LOG_BASE_RATIO))

                # Journald -> Persistent spillover when journald entries are absent
                (logs_dir / "nvr.log").write_text(
                    "\n".join(
                        f"2026-12-10T01:{i % 60:02d}:00Z [WARNING] [nvr] p_heavy_{i:03d} " + ("P" * 160)
                        for i in range(50)
                    )
                    + "\n",
                    encoding="utf-8",
                )
                with patch.object(diag_mod, "MAX_DIAGNOSTICS_BYTES", 18432):
                    p_spill = diag_mod.collect_diagnostics(
                        root=root,
                        catalog_dir=hub_base / "catalog",
                        public_key=hub_base / "trusted-repository-public.pem",
                        user_id="u10001",
                        include_logs=True,
                        log_runner=lambda *_a: SimpleNamespace(returncode=0, stdout="", stderr=""),
                    )
                self.assertEqual(p_spill["logs"]["entries"], [])
                self.assertTrue(p_spill["truncated"])
                self.assertLess(len(p_spill["logs"]["persistentEntries"]), 50)
                self.assertIn("p_heavy_049", p_spill["logs"]["persistentEntries"][-1]["message"])
                p_base = json.loads(json.dumps(p_spill))
                p_base["logs"]["entries"] = []
                p_base["logs"]["persistentEntries"] = []
                p_budget = 18432 - diag_mod._utf8_json_bytes(p_base)
                p_used = sum(diag_mod._indented_entry_bytes(it) for it in p_spill["logs"]["persistentEntries"])
                p_base_cap = p_budget - int(p_budget * diag_mod.JOURNAL_LOG_BASE_RATIO)
                self.assertGreater(p_used, p_base_cap)
            finally:
                for p in list(logs_dir.iterdir()):
                    if p.is_file():
                        p.unlink()
                for fname, content in saved_logs.items():
                    (logs_dir / fname).write_text(content, encoding="utf-8")

            # 4) full_logs=True exports beyond 512 KiB while still redacting secrets/pool paths,
            # and honors MAX_FULL_DIAGNOSTICS_BYTES OOM safety cap.
            big_lines = [
                _jlog(f"full_idx={i:04d} " + ("L" * 220) + f" /nas/pool0/u10001/data/secret-{i}.txt")
                for i in range(1800)
            ]
            big_lines.append(_jlog("rtsp://admin:CamSecret@10.0.0.5/stream1"))
            big_stdout = "\n".join(big_lines)
            full_report = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                include_logs=True,
                full_logs=True,
                log_runner=lambda u, *_a: SimpleNamespace(
                    returncode=0,
                    stdout=big_stdout if u == "xiaomi-nvr.service" else "",
                    stderr="",
                ),
            )
            full_encoded = (json.dumps(full_report, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            self.assertGreater(len(full_encoded), diag_mod.MAX_DIAGNOSTICS_BYTES)
            self.assertTrue(full_report["options"]["fullLogs"])
            self.assertEqual(full_report["options"]["maxBytes"], diag_mod.MAX_FULL_DIAGNOSTICS_BYTES)
            self.assertFalse(full_report["truncated"])
            self.assertEqual(
                len([e for e in full_report["logs"]["entries"] if e["unit"] == "xiaomi-nvr.service"]),
                1800,
            )
            self.assertNotIn("secret-1799.txt", full_encoded.decode("utf-8"))
            self.assertNotIn("CamSecret", full_encoded.decode("utf-8"))

            with patch.object(diag_mod, "MAX_FULL_DIAGNOSTICS_BYTES", 14336):
                oom_capped = diag_mod.collect_diagnostics(
                    root=root,
                    catalog_dir=hub_base / "catalog",
                    public_key=hub_base / "trusted-repository-public.pem",
                    user_id="u10001",
                    include_logs=True,
                    full_logs=True,
                    log_runner=lambda u, *_a: SimpleNamespace(
                        returncode=0,
                        stdout=big_stdout if u == "xiaomi-nvr.service" else "",
                        stderr="",
                    ),
                )
            self.assertLessEqual(
                len((json.dumps(oom_capped, ensure_ascii=False, indent=2) + "\n").encode("utf-8")),
                14336,
            )
            self.assertIn("full_log_budget_16mib_trimmed", oom_capped["truncationReasons"])


if __name__ == "__main__":
    unittest.main()
