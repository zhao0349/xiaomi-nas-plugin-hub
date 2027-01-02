import copy
import http.cookiejar
import io
import json
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import patch

from hub import diagnostics_v2 as d
from hub import cli
from hub.installer import HubInstaller
from hub.server import HubWebServer
from tests.test_hub_diagnostics import _write_managed_state
from tests._helpers import build_sample_catalog, start_test_server, json_request


def journal_line(message, timestamp=None, priority="6"):
    return json.dumps({"MESSAGE": message, "PRIORITY": priority,
                       "__REALTIME_TIMESTAMP": str(int((timestamp or time.time()) * 1000000))},
                      ensure_ascii=False).encode() + b"\n"


class DiagnosticsV2Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for i, pid in enumerate(("oneapp", "twoapp", "otherapp")):
            _write_managed_state(self.root, plugin_id=pid, name=pid, version="1.0.0",
                                 plugin_num_id=59071+i, port=18871+i,
                                 service=f"xmhub-{pid}.service", nginx=f"{pid}.conf")

    def test_scope_and_filter_pages_no_disk_writes(self):
        options = d.query_options("scope=plugins&pluginIds=oneapp,twoapp&level=error", preview=True)
        calls = []
        def runner(unit, *_):
            calls.append(unit)
            return (journal_line(f"record {unit} {i:04}", priority="3" if i % 2 else "6",
                                 timestamp=1700000000 + i) for i in range(810))
        previous = None
        seen = set()
        for page in range(1, 6):
            filters = dict(options, page=page, cursor=previous)
            with patch.object(d.tempfile, "TemporaryDirectory", side_effect=AssertionError("preview wrote disk")):
                with d.capture_diagnostics(root=self.root, scope="plugins", plugin_ids=options["plugin_ids"],
                        window_minutes=0, journal_chunks=runner, preview_filters=filters) as (report, spool, work):
                    d.page_diagnostics(report, spool, filters)
                    self.assertIsNone(work)
                    self.assertEqual(report["scope"]["pluginIds"], ["oneapp", "twoapp"])
                    self.assertNotIn("host", report)
                    self.assertLessEqual(len(json.dumps(report, ensure_ascii=False, indent=2).encode()), d.PREVIEW_LIMIT)
                    self.assertLessEqual(len(report["logs"]["entries"]), 200)
                    self.assertEqual(report["pagination"]["totalEntries"], 810)
                    for row in report["logs"]["entries"]:
                        self.assertEqual(row["level"], "error")
                        self.assertIn(row["source"], ("oneapp", "twoapp"))
                        self.assertNotIn(row["message"], seen)
                        seen.add(row["message"])
                    next_cursor = report["pagination"]["nextCursor"]
                    previous = d.query_options("scope=plugins&pluginIds=oneapp,twoapp&cursor=" + next_cursor,
                                               preview=True)["cursor"] if next_cursor else None
                    if previous is None:
                        break
        self.assertEqual(len(seen), 810)
        self.assertEqual(set(calls), {"xmhub-oneapp.service", "xmhub-twoapp.service"})

    def test_export_two_formats_same_sorted_capture_and_raw_limit(self):
        calls = []
        rows = {"xmhub-oneapp.service": [journal_line("later", 1700000003),
                                       journal_line("秘密 password=neverexport", 1700000002, "3"),
                                       journal_line("auth stage=renew serviceToken=fixture_never_export ssecurity=fixture_other "
                                                    "sessionToken=fixture_session max_tokens=123 "
                                                    "raw_cookie=a=fixture_first;b=fixture_second", 1700000002.5, "3")],
                "xmhub-twoapp.service": [journal_line("earlier", 1700000001), journal_line("长" * 40000, 1700000004)]}
        def runner(unit, *_):
            calls.append(unit)
            return iter(rows[unit])
        with d.capture_diagnostics(root=self.root, scope="plugins", plugin_ids=["oneapp", "twoapp"],
                                   window_minutes=0, journal_chunks=runner) as (report, spool, work):
            with d.build_zip(report, spool, work) as fh, zipfile.ZipFile(fh) as archive:
                self.assertEqual(set(archive.namelist()), {"diagnostics.txt", "diagnostics.json"})
                result = json.loads(archive.read("diagnostics.json"))
                text = archive.read("diagnostics.txt").decode()
                entries = result["logs"]["entries"]
                self.assertEqual([row["timestamp"] for row in entries], sorted(row["timestamp"] for row in entries))
                for row in entries:
                    self.assertIn(row["message"], text)
                self.assertTrue(entries[-1]["truncated"])
                self.assertLessEqual(len(entries[-1]["message"].encode()), d.MESSAGE_LIMIT)
                self.assertNotIn("neverexport", text)
                self.assertNotIn("fixture_", text)
                self.assertNotIn("fixture_", json.dumps(result))
                self.assertIn("serviceToken=[REDACTED]", text)
                self.assertIn("sessionToken=[REDACTED] max_tokens=123", text)
                self.assertIn("raw_cookie=[REDACTED]", text)
                self.assertEqual(spool.runs, [])
                self.assertEqual(spool.buffer, [])
                self.assertEqual(calls, ["xmhub-oneapp.service", "xmhub-twoapp.service"])
        self.assertFalse(any((self.root / "data/plugin/plugin-hub").glob(".diagnostics-*")))
        with patch.object(d, "RAW_LIMIT", 100):
            with self.assertRaises(d.DiagnosticsError) as cm:
                with d.capture_diagnostics(root=self.root, scope="plugins", plugin_ids=["oneapp", "twoapp"],
                                           window_minutes=0, journal_chunks=runner):
                    self.fail("raw overflow must not deliver partial ZIP")
            self.assertEqual(cm.exception.status, 413)
        self.assertFalse(any((self.root / "data/plugin/plugin-hub").glob(".diagnostics-*")))

    def test_ordered_same_second_and_equal_time_records(self):
        stamp = 1700000000
        def runner(*_):
            return [journal_line("z begin", stamp+0.1), journal_line("z tie", stamp+0.2),
                    journal_line("a tie", stamp+0.2), journal_line("a end", stamp+0.9)]
        with patch.object(d, "RUN_BYTES", 100):
            with d.capture_diagnostics(root=self.root, scope="plugins", plugin_ids=["oneapp"],
                                       window_minutes=0, journal_chunks=runner) as (report, spool, work):
                with d.build_zip(report, spool, work) as fh, zipfile.ZipFile(fh) as archive:
                    result = json.loads(archive.read("diagnostics.json"))
                    self.assertEqual(spool.runs, [])
        self.assertEqual([e["message"] for e in result["logs"]["entries"]], ["z begin", "z tie", "a tie", "a end"])
        self.assertEqual(result["logs"]["entries"][0]["timestamp"], "2023-11-14T22:13:20.100000Z")
        filters = d.query_options("scope=plugins&pluginIds=oneapp&from=2023-11-14T22:13:20Z&to=2023-11-14T22:13:20Z", preview=True)
        with d.capture_diagnostics(root=self.root, scope="plugins", plugin_ids=["oneapp"],
                                   window_minutes=0, journal_chunks=runner, preview_filters=filters) as (report, spool, work):
            rows = d.page_diagnostics(report, spool, filters)["logs"]["entries"]
        self.assertEqual([e["message"] for e in rows], ["a end", "a tie", "z tie", "z begin"])

    def test_raw_budget_actual_64mib_and_signed_start_log(self):
        chunk = b"x" * (64 * 1024)
        budget = d.RawBudget(d.RAW_LIMIT)
        for _ in range(1024):
            budget.consume(chunk)
        self.assertEqual(budget.used, 64 * 1024 * 1024)
        with self.assertRaises(d.DiagnosticsError):
            budget.consume(b"x")
        with patch.object(d, "_journal_chunks", return_value=(line for line in [journal_line("startup password=sentinel", priority="3")])) as runner, patch.object(d, "log_event") as emit:
            d.record_initial_install_failure(None, "oneapp", "xmhub-oneapp.service", 123)
            self.assertEqual(runner.call_args.kwargs["since"], 123)
            self.assertEqual(runner.call_args.kwargs["max_entries"], 12)
            self.assertNotIn("sentinel", str(emit.call_args))
            runner.reset_mock()
            d.record_initial_install_failure(None, "oneapp", "sshd.service", 123)
            runner.assert_not_called()

    def test_overview_no_logs_and_missing_selection(self):
        options = d.query_options("scope=overview", preview=True)
        def fail(*_):
            self.fail("overview or invalid selection must never query")
        with d.capture_diagnostics(root=self.root, scope="overview", plugin_ids=[], window_minutes=0,
                                   journal_chunks=fail, preview_filters=options) as (report, spool, _):
            self.assertFalse(d.page_diagnostics(report, spool, options)["logs"]["enabled"])
        with self.assertRaises(d.DiagnosticsError) as cm:
            with d.capture_diagnostics(root=self.root, scope="plugins", plugin_ids=["oneapp", "unknown"],
                                       window_minutes=0, journal_chunks=fail):
                self.fail("unknown selector")
        self.assertEqual(cm.exception.status, 404)
        for raw in ("scope=plugins", "scope=plugins&pluginIds=oneapp,oneapp",
                    "scope=all&pluginIds=oneapp", "scope=all&scope=overview",
                    "scope=all&includeLogs=0", "scope=all&cursor=garbage"):
            with self.assertRaises(d.DiagnosticsError):
                d.query_options(raw, preview=True)
        with self.assertRaises(d.DiagnosticsError):
            d.query_options("scope=all&keyword=abc", preview=False)

    def test_old_persistent_lines_use_scan_budget_not_selected_budget(self):
        _write_managed_state(self.root, plugin_id="nvr", name="NVR", version="1.0.0",
                             plugin_num_id=59085, port=18885, service="xiaomi-nvr.service", nginx="nvr.conf")
        logs = self.root / "data/plugin/plugin-hub/logs"
        logs.mkdir()
        path = logs / "nvr.log"
        path.write_text(("2000-01-01T00:00:00Z [INFO] [nvr] " + "old" * 300 + "\n") * 3, encoding="utf-8")
        with patch.object(d, "RAW_LIMIT", 1024):
            with d.capture_diagnostics(root=self.root, scope="plugins", plugin_ids=["nvr"], window_minutes=5,
                                       journal_chunks=lambda *_: iter(())) as (report, spool, _):
                self.assertEqual(report["logs"]["rawBytes"], 0)
                self.assertGreater(report["logs"]["scannedPersistentBytes"], 1024)
                self.assertEqual(list(spool.entries()), [])
            with self.assertRaises(d.DiagnosticsError):
                with d.capture_diagnostics(root=self.root, scope="plugins", plugin_ids=["nvr"], window_minutes=0,
                                           journal_chunks=lambda *_: iter(())):
                    self.fail("all retained entries exceed selected raw budget")

    def test_scan_limit_returns_partial_preview_and_zip_without_half_line(self):
        from datetime import datetime, timezone
        _write_managed_state(self.root, plugin_id="nvr", name="NVR", version="1.0.0",
                             plugin_num_id=59085, port=18885, service="xiaomi-nvr.service", nginx="nvr.conf")
        logs = self.root / "data/plugin/plugin-hub/logs"
        logs.mkdir()
        recent = (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                  + " [INFO] [nvr] keep-this-record\n").encode()
        old = b"2000-01-01T00:00:00Z [INFO] [nvr] old\n"
        (logs / "nvr.log.1").write_bytes(recent + old)
        (logs / "nvr.log").write_bytes(old + recent.replace(b"keep-this-record", b"must-not-appear") * 6)
        scan_limit = len(recent) + len(old) * 2 + len(recent) - 4
        filters = d.query_options("scope=plugins&pluginIds=nvr&windowMinutes=5", preview=True)
        common = dict(root=self.root, scope="plugins", plugin_ids=["nvr"], window_minutes=5,
                      journal_chunks=lambda *_: iter(()))
        with patch.object(d, "PERSISTENT_SCAN_LIMIT", scan_limit):
            for preview in (True, False):
                with d.capture_diagnostics(**common, preview_filters=filters if preview else None) as (report, spool, work):
                    if preview:
                        result = d.page_diagnostics(report, spool, filters)
                    else:
                        with d.build_zip(report, spool, work) as fh, zipfile.ZipFile(fh) as archive:
                            result = json.loads(archive.read("diagnostics.json"))
                            self.assertIn("scan_limit", archive.read("diagnostics.txt").decode())
                    self.assertEqual(result["sectionStatus"]["logs"], "degraded")
                    self.assertEqual(result["logs"]["persistentOmittedFiles"], [{"file": "nvr.log", "reason": "scan_limit"}])
                    self.assertEqual(result["logs"]["scannedPersistentBytes"], scan_limit)
                    self.assertEqual(result["logs"]["rawBytes"], len(recent))
                    self.assertEqual([row["message"] for row in result["logs"]["entries"]], ["keep-this-record"])
        # The real selected/export budget remains fail-closed.
        with patch.object(d, "RAW_LIMIT", len(recent) - 1):
            with self.assertRaises(d.DiagnosticsError) as cm:
                with d.capture_diagnostics(**common):
                    self.fail("selected raw budget should still reject")
            self.assertEqual(cm.exception.status, 413)

    def test_preview_compacts_large_metadata_but_preserves_summary_and_zip(self):
        full = {"host": {"architecture": "aarch64"}, "hub": {"version": "1.0.0",
                "marketSources": [{"id": "source", "enabled": True, "url": "x" * 260000}]},
                "preflight": {"ok": True, "summary": {"pass": 1}},
                "plugins": {"installedCount": 2, "packages": [
                    {"id": "oneapp", "managed": True, "installedVersion": "1.0.0", "status": "installed"},
                    {"id": "twoapp", "managed": True, "installedVersion": "1.0.0", "status": "installed"}]},
                "sectionStatus": {"logs": "skipped"}, "truncated": False, "truncationReasons": []}
        def runner(unit, *_):
            return [journal_line("\\" * 65000, 1700000001), journal_line("latest", 1700000002)] if unit == "xmhub-oneapp.service" else []
        options = d.query_options("scope=all&windowMinutes=0", preview=True)
        common = dict(root=self.root, scope="all", plugin_ids=[], window_minutes=0, journal_chunks=runner)
        with patch.object(d.legacy, "collect_diagnostics", side_effect=lambda **_: copy.deepcopy(full)):
            with d.capture_diagnostics(**common, preview_filters=options) as (report, spool, _):
                result = d.page_diagnostics(report, spool, options)
                self.assertLessEqual(len(json.dumps(result, ensure_ascii=False, indent=2).encode()), d.PREVIEW_LIMIT)
                self.assertIn("preview_metadata_compacted", result["truncationReasons"])
                self.assertEqual([pkg["id"] for pkg in result["plugins"]["packages"]], ["oneapp", "twoapp"])
                self.assertEqual(result["hub"]["marketSources"][0]["enabled"], True)
                self.assertEqual(result["pagination"]["totalEntries"], 2)
                self.assertEqual(len(result["logs"]["entries"]), 2)
            with d.capture_diagnostics(**common) as (report, spool, work):
                with d.build_zip(report, spool, work) as fh, zipfile.ZipFile(fh) as archive:
                    result = json.loads(archive.read("diagnostics.json"))
                    self.assertEqual(result["hub"]["marketSources"][0]["url"], full["hub"]["marketSources"][0]["url"])
                    self.assertEqual(len(result["logs"]["entries"]), 2)

    def test_preview_clip_preserves_cursor_and_match_against_full_record(self):
        def row(second, message):
            return {"timestamp": f"2026-12-27T05:00:0{second}Z", "source": "oneapp",
                    "priority": "6", "level": "info", "message": message,
                    "truncated": False, "origin": "journal"}
        records = [row(1, "old match"), row(2, "x" * 2000 + " match"), row(3, "new match")]
        seen, cursor = [], ""
        for page in range(1, 4):
            options = d.query_options(f"scope=all&keyword=match&page={page}&cursor={cursor}", preview=True)
            report = {"logs": {"entries": []}}
            spool = d.PreviewRows(report, options)
            spool.budget = 500
            for record in records:
                spool.add(record)
            result = spool.finish(report)
            seen.extend(result["logs"]["entries"])
            self.assertEqual(result["pagination"]["totalEntries"], 3)
            cursor = result["pagination"]["nextCursor"] or ""
            if not cursor:
                break
        self.assertEqual([row["timestamp"] for row in seen], [row["timestamp"] for row in reversed(records)])
        self.assertTrue(seen[1]["previewTruncated"])
        self.assertIn("仅预览截短", seen[1]["message"])
        self.assertFalse(records[1]["truncated"])
        self.assertNotIn("previewTruncated", records[1])

    def test_export_uses_explicit_boundary_and_anonymous_files(self):
        from shared.plugin_runtime.security import DataPoolSandbox
        pool = self.root / "pool"
        (pool / "u10001/data").mkdir(parents=True)
        sandbox = DataPoolSandbox(pool, "u10001", require_ready=True)
        staging = sandbox.ensure_pool_staging_dir("diagnostics")
        common = dict(root=self.root, scope="plugins", plugin_ids=["oneapp"], window_minutes=0,
                      journal_chunks=lambda *_: [journal_line("event")])
        with d.capture_diagnostics(**common, export_parent=staging, export_boundary=sandbox.pool_mount) as (report, spool, work):
            self.assertEqual(work, staging)
            self.assertEqual(report["options"]["temporaryStorage"], "data_pool")
            with d.build_zip(report, spool, work) as fh, zipfile.ZipFile(fh) as archive:
                self.assertEqual(len(json.loads(archive.read("diagnostics.json"))["logs"]["entries"]), 1)
        self.assertEqual(list(staging.iterdir()), [])
        self.assertEqual(list(sandbox.data_root.iterdir()), [])
        with self.assertRaises(d.DiagnosticsError):
            with d.capture_diagnostics(**common, export_parent=self.root, export_boundary=pool):
                self.fail("export parent must be below its explicit pool boundary")
        # The validated boundary itself may be reached through a system
        # ancestor alias; no symlink below that boundary may be accepted.
        alias = self.root / "alias"
        try:
            alias.symlink_to(self.root, target_is_directory=True)
        except (OSError, NotImplementedError):
            return
        alias_pool = alias / "pool"
        alias_staging = alias_pool / staging.relative_to(pool)
        with d.capture_diagnostics(**common, export_parent=alias_staging, export_boundary=alias_pool):
            pass
        symlink_inside = pool / "escape"
        symlink_inside.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(d.DiagnosticsError):
            with d.capture_diagnostics(**common, export_parent=symlink_inside, export_boundary=pool):
                self.fail("symlinks below the trusted pool boundary must be rejected")


    def test_page_byte_cap_and_actual_levels(self):
        filters = d.query_options("scope=plugins&pluginIds=oneapp&keyword=甲", preview=True)
        def runner(*_):
            return [journal_line("甲" * 35000, 1700000000+i, str(i % 8)) for i in range(12)]
        with d.capture_diagnostics(root=self.root, scope="plugins", plugin_ids=["oneapp"], window_minutes=0,
                                   journal_chunks=runner, preview_filters=filters) as (report, spool, work):
            result = d.page_diagnostics(report, spool, filters)
            self.assertLessEqual(len(json.dumps(result, ensure_ascii=False, indent=2).encode()), d.PREVIEW_LIMIT)
            self.assertTrue(result["pagination"]["hasMore"])
            self.assertTrue(all(row["truncated"] for row in result["logs"]["entries"]))

    def test_capture_waits_briefly_for_cleanup_but_rejects_overlapping_capture(self):
        filters = d.query_options("scope=overview", preview=True)
        kw = dict(root=self.root, scope="overview", plugin_ids=[], window_minutes=60,
                  preview_filters=filters)
        entered = threading.Event()

        def finishing_capture():
            with d._CAPTURE_LOCK:
                entered.set()
                time.sleep(0.03)

        worker = threading.Thread(target=finishing_capture)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            with d.capture_diagnostics(**kw) as (report, _, __):
                self.assertEqual(report["scope"]["kind"], "overview")
            with d._CAPTURE_LOCK:
                with self.assertRaises(d.DiagnosticsError) as cm:
                    with d.capture_diagnostics(**kw):
                        self.fail("concurrent capture must not proceed")
                self.assertEqual((cm.exception.status, cm.exception.code), (409, "DIAGNOSTICS_BUSY"))
        finally:
            worker.join(timeout=1)

    def test_cursor_keeps_contiguous_pages_when_late_short_row_fits(self):
        # Separate sources are visited without a globally chronological order.
        def row(second, source, length):
            return {"timestamp": f"2026-12-27T05:00:0{second}Z", "source": source,
                    "priority": "6", "level": "info", "message": "x" * length,
                    "truncated": False, "origin": "journal"}
        middle, newest, oldest = row(2, "oneapp", 260), row(3, "twoapp", 180), row(1, "otherapp", 1)

        def size(entry):
            pretty = json.dumps(entry, ensure_ascii=False, indent=2)
            return len(pretty.encode("utf-8")) + (pretty.count("\n") + 1) * 6 + 2

        # Newest + middle must not fit; newest + oldest would fit but would
        # advance the cursor past middle and lose it.
        budget = size(middle) + size(oldest)
        self.assertGreater(size(newest) + size(middle), budget)
        self.assertLessEqual(size(newest) + size(oldest), budget)
        cursor = ""
        seen = []
        for page in (1, 2):
            report = {"logs": {"entries": []}}
            filters = d.query_options(f"scope=all&page={page}&cursor={cursor}", preview=True)
            spool = d.PreviewRows(report, filters)
            spool.budget = budget
            for record in (middle, newest, oldest):
                spool.add(record)
            result = spool.finish(report)
            seen.extend(result["logs"]["entries"])
            self.assertEqual(result["pagination"]["hasMore"], page == 1)
            cursor = result["pagination"]["nextCursor"] or ""
        self.assertEqual(seen, [newest, middle, oldest])

    def test_lan_http_zip_and_cli_legacy(self):
        catalog, pub, _ = build_sample_catalog(self.root / "repo", plugin_id="dockerctl")
        installer = HubInstaller(catalog, pub, root=self.root, user_id="u10001", execute_system=False)
        installer.install("dockerctl")
        from hub.deploy import deploy_install
        # The existing helper initializes test owner credentials; separate from actual NAS.
        from tests.test_hub_diagnostics import HubDiagnosticsTest
        HubDiagnosticsTest.setUpClass()
        self.addCleanup(HubDiagnosticsTest.tearDownClass)
        fixture = self.root / "api"
        fixture.mkdir()
        HubDiagnosticsTest()._prepare_nas_with_secrets(fixture, plant_corrupt_lan_auth=False)
        hub = fixture / "data/plugin/plugin-hub"
        api_installer = HubInstaller(hub / "catalog", hub / "trusted-repository-public.pem",
                                     root=fixture, user_id="u10001", execute_system=False)
        srv = HubWebServer(("127.0.0.1", 0), installer=api_installer, trusted_proxy=False)
        start_test_server(srv)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())).open
        status, auth, _ = json_request(opener, base+"/api/auth/login", {"userId": "u10001", "password": "test-password-for-diag-api"})
        self.assertEqual(status, 200)
        headers = {"X-Hub-Session": auth["sessionToken"], "X-CSRF-Token": auth["csrfToken"]}
        status, response, _ = json_request(opener, base+"/api/diagnostics?scope=plugins&pluginIds=dockerctl", headers=headers)
        self.assertEqual(status, 200, response)
        self.assertEqual(response["diagnostics"]["scope"]["pluginIds"], ["dockerctl"])
        status, response, _ = json_request(opener, base+"/api/diagnostics/prepare-download", {"scope": "plugins", "pluginIds": ["dockerctl"]}, headers=headers)
        self.assertEqual(status, 200, response)
        import errno
        import os
        from contextlib import contextmanager

        real_build_zip = d.build_zip
        real_fstat = os.fstat
        unlinked_fds: set[int] = set()

        @contextmanager
        def tracking_build_zip(*args, **kwargs):
            with real_build_zip(*args, **kwargs) as archive:
                unlinked_fds.add(archive.fileno())
                yield archive

        def fuse_cfs_fstat(fd, *args, **kwargs):
            if fd in unlinked_fds:
                raise FileNotFoundError(errno.ENOENT, "No such file or directory")
            return real_fstat(fd, *args, **kwargs)

        with patch("hub.diagnostics_v2.build_zip", tracking_build_zip), patch("os.fstat", fuse_cfs_fstat):
            with opener(urllib.request.Request(base+"/"+response["browserDownloadUrl"], headers=headers), timeout=10) as dl:
                self.assertEqual(dl.headers["Content-Type"], "application/zip")
                with zipfile.ZipFile(io.BytesIO(dl.read())) as archive:
                    parsed = json.loads(archive.read("diagnostics.json"))
                    self.assertEqual(parsed["scope"]["pluginIds"], ["dockerctl"])
                    self.assertEqual(parsed["options"]["temporaryStorage"], "data_pool")
        self.assertTrue(unlinked_fds)
        staging = fixture / "nas/pool0/.xiaomi-plugin-hub-staging/u10001/diagnostics"
        self.assertTrue(staging.is_dir())
        self.assertEqual(list(staging.iterdir()), [])
        self.assertFalse(any((fixture / "nas/pool0/u10001/data").glob(".diagnostics-*")))
        for flags, filename in ((["--scope", "plugins", "--plugin-ids", "dockerctl"], "logs.zip"),
                               (["--plugin-id", "dockerctl"], "legacy.json")):
            self.assertEqual(cli.main(["--root", str(fixture), "--user-id", "u10001", "--no-system",
                                      "diagnostics", *flags, "--output", str(fixture/filename)]), 0)
            self.assertTrue((fixture/filename).is_file())

    def test_preview_filter_pushdown_and_pre_sanitization(self):
        from datetime import datetime, timezone
        _write_managed_state(self.root, plugin_id="nvr", name="NVR", version="1.0.0",
                             plugin_num_id=59085, port=18885, service="xiaomi-nvr.service", nginx="nvr.conf")
        now = int(time.time())
        from_epoch = now - 600
        to_epoch = now - 60
        from_iso = datetime.fromtimestamp(from_epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        to_iso = datetime.fromtimestamp(to_epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        in_range_ts = datetime.fromtimestamp(from_epoch + 120, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        out_range_ts = datetime.fromtimestamp(from_epoch - 120, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        logs_dir = self.root / "data/plugin/plugin-hub/logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "nvr.log").write_text(
            f"{out_range_ts} [ERROR] [nvr] persistent-old-error\n"
            f"{in_range_ts} [INFO] [nvr] persistent-info-skip\n"
            f"{in_range_ts} [ERROR] [nvr] persistent-match-error\n",
            encoding="utf-8",
        )

        calls = []
        def runner(unit, window, capture, deadline, *, since=None, until=None, priority=None):
            calls.append((unit, since, until, priority))
            return [
                journal_line("journal-info-skip", from_epoch + 10, "6"),
                journal_line("journal-old-error-skip", from_epoch - 10, "3"),
                journal_line("journal-after-to-skip", to_epoch + 1.0, "3"),
                journal_line("journal-match-micro", to_epoch + 0.75, "3"),
                journal_line("journal-match-mid", from_epoch + 60, "3"),
            ]

        filters = d.query_options(
            f"scope=plugins&pluginIds=nvr,oneapp,twoapp&windowMinutes=60"
            f"&source=nvr&level=error&from={from_iso}&to={to_iso}",
            preview=True,
        )
        sanitized_inputs = []
        real_sanitize = d.legacy.sanitize_log_message

        def tracking_sanitize(raw, *args, **kwargs):
            sanitized_inputs.append(raw)
            return real_sanitize(raw, *args, **kwargs)

        with patch.object(d.legacy, "sanitize_log_message", side_effect=tracking_sanitize):
            with d.capture_diagnostics(
                root=self.root, scope="plugins", plugin_ids=["nvr", "oneapp", "twoapp"],
                window_minutes=60, journal_chunks=runner, preview_filters=filters,
            ) as (report, spool, _):
                result = d.page_diagnostics(report, spool, filters)

        self.assertEqual([s["id"] for s in result["logs"]["sources"]], ["nvr", "oneapp", "twoapp"])
        self.assertEqual(result["logs"]["unitsQueried"], ["xiaomi-nvr.service"])
        self.assertEqual(calls, [("xiaomi-nvr.service", from_epoch, to_epoch + 1, "3..3")])
        self.assertEqual(
            sanitized_inputs,
            ["journal-match-micro", "journal-match-mid", "persistent-match-error"],
        )
        self.assertEqual(
            [row["message"] for row in result["logs"]["entries"]],
            ["journal-match-micro", "persistent-match-error", "journal-match-mid"],
        )

        # Export path (preview_filters=None) must still query all units without pushdown.
        calls.clear()
        with d.capture_diagnostics(
            root=self.root, scope="plugins", plugin_ids=["nvr", "oneapp", "twoapp"],
            window_minutes=60, journal_chunks=runner,
        ) as (report, spool, work):
            with d.build_zip(report, spool, work) as fh, zipfile.ZipFile(fh) as archive:
                exported = json.loads(archive.read("diagnostics.json"))
        self.assertEqual([c[0] for c in calls], ["xiaomi-nvr.service", "xmhub-oneapp.service", "xmhub-twoapp.service"])
        self.assertTrue(all(c[1:] == (None, None, None) for c in calls))
        self.assertEqual(len(exported["logs"]["entries"]), 18)

    def test_journal_chunks_priority_and_until_flags(self):
        captured_cmds = []

        def fake_output(args, end):
            captured_cmds.append(list(args))
            return iter(())

        with patch.object(d.legacy, "_journal_output_chunks", side_effect=fake_output):
            for level, expected_range in (
                ("critical", "0..2"),
                ("error", "3..3"),
                ("warning", "4..4"),
                ("info", "5..6"),
                ("debug", "7..7"),
            ):
                list(d._journal_chunks(
                    "xmhub-oneapp.service", 60, 1700001000, time.monotonic() + 5,
                    since=1700000100, until=1700000501, priority=d.LEVEL_PRIORITY_RANGE[level],
                ))
                cmd = captured_cmds[-1]
                self.assertIn("--since=@1700000100", cmd)
                self.assertIn("--until=@1700000501", cmd)
                self.assertIn("-p", cmd)
                self.assertEqual(cmd[cmd.index("-p") + 1], expected_range)

            # Omitting priority (used for level=all and level=unknown) must omit -p.
            list(d._journal_chunks("xmhub-oneapp.service", 60, 1700001000, time.monotonic() + 5))
            cmd = captured_cmds[-1]
            self.assertNotIn("-p", cmd)
            self.assertIn("--until=@1700001001", cmd)
            self.assertIn(f"--since=@{1700001000 - 3600}", cmd)

    def test_level_unknown_omits_priority_and_returns_records_without_priority(self):
        seen_kwargs = []

        def runner(unit, window, capture, deadline, *, since=None, until=None, priority=None):
            seen_kwargs.append({"unit": unit, "since": since, "until": until, "priority": priority})
            return [
                journal_line("info-skip", 1700000001, "6"),
                journal_line("error-skip", 1700000002, "3"),
                json.dumps({"MESSAGE": "missing-priority", "__REALTIME_TIMESTAMP": "1700000003000000"}).encode() + b"\n",
                json.dumps({"MESSAGE": "invalid-priority", "PRIORITY": "99", "__REALTIME_TIMESTAMP": "1700000004000000"}).encode() + b"\n",
            ]

        sanitized = []
        real_sanitize = d.legacy.sanitize_log_message

        def tracking_sanitize(raw, *args, **kwargs):
            sanitized.append(raw)
            return real_sanitize(raw, *args, **kwargs)

        filters = d.query_options("scope=plugins&pluginIds=oneapp&level=unknown", preview=True)
        with patch.object(d.legacy, "sanitize_log_message", side_effect=tracking_sanitize):
            with d.capture_diagnostics(
                root=self.root, scope="plugins", plugin_ids=["oneapp"],
                window_minutes=0, journal_chunks=runner, preview_filters=filters,
            ) as (report, spool, _):
                result = d.page_diagnostics(report, spool, filters)

        self.assertEqual(seen_kwargs, [{"unit": "xmhub-oneapp.service", "since": None, "until": None, "priority": None}])
        self.assertEqual(sanitized, ["missing-priority", "invalid-priority"])
        self.assertEqual([row["message"] for row in result["logs"]["entries"]], ["invalid-priority", "missing-priority"])
        self.assertTrue(all(row["level"] == "unknown" for row in result["logs"]["entries"]))

    def test_empty_effective_time_range_short_circuits_collection(self):
        _write_managed_state(self.root, plugin_id="nvr", name="NVR", version="1.0.0",
                             plugin_num_id=59085, port=18885, service="xiaomi-nvr.service", nginx="nvr.conf")
        logs_dir = self.root / "data/plugin/plugin-hub/logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "nvr.log").write_text("2000-01-01T00:00:00Z [ERROR] [nvr] old\n", encoding="utf-8")

        def fail_runner(*_, **__):
            self.fail("empty intersected time range must not query journalctl")

        filters = d.query_options(
            "scope=plugins&pluginIds=nvr,oneapp&windowMinutes=5"
            "&from=2000-01-01T00:00:00Z&to=2000-01-01T00:01:00Z",
            preview=True,
        )
        with d.capture_diagnostics(
            root=self.root, scope="plugins", plugin_ids=["nvr", "oneapp"],
            window_minutes=5, journal_chunks=fail_runner, preview_filters=filters,
        ) as (report, spool, _):
            result = d.page_diagnostics(report, spool, filters)

        self.assertEqual([s["id"] for s in result["logs"]["sources"]], ["nvr", "oneapp"])
        self.assertEqual(result["logs"]["unitsQueried"], [])
        self.assertEqual(result["logs"]["persistentFilesRead"], [])
        self.assertEqual(result["logs"]["scannedPersistentBytes"], 0)
        self.assertEqual(result["logs"]["entries"], [])

    def test_keyword_matches_sanitized_rows_and_cursor_pagination(self):
        base_ts = 1700000000
        from_iso = "2023-11-14T22:13:20Z"
        to_iso = "2023-11-14T22:25:00Z"

        def runner(unit, *_):
            if unit != "xmhub-oneapp.service":
                return []
            rows = [
                journal_line("auth serviceToken=secretneedle123456", base_ts + 1, "3"),
            ]
            for i in range(450):
                rows.append(journal_line(f"noise {i}", base_ts + 2 + i, "6"))
                rows.append(journal_line(f"target-event {i:03}", base_ts + 2 + i, "3"))
            return rows

        # Redacted secret must not be matchable via keyword.
        secret_filters = d.query_options(
            f"scope=plugins&pluginIds=oneapp,twoapp&source=oneapp&level=error"
            f"&from={from_iso}&to={to_iso}&keyword=secretneedle123456",
            preview=True,
        )
        with d.capture_diagnostics(
            root=self.root, scope="plugins", plugin_ids=["oneapp", "twoapp"],
            window_minutes=0, journal_chunks=runner, preview_filters=secret_filters,
        ) as (report, spool, _):
            secret_res = d.page_diagnostics(report, spool, secret_filters)
        self.assertEqual(secret_res["logs"]["entries"], [])

        # Multi-page cursor pagination with all filters combined must be contiguous and duplicate-free.
        base_query = (
            f"scope=plugins&pluginIds=oneapp,twoapp&source=oneapp&level=error"
            f"&from={from_iso}&to={to_iso}&keyword=target-event"
        )
        seen = []
        cursor = ""
        for page in range(1, 5):
            filters = d.query_options(f"{base_query}&page={page}&cursor={cursor}", preview=True)
            with d.capture_diagnostics(
                root=self.root, scope="plugins", plugin_ids=["oneapp", "twoapp"],
                window_minutes=0, journal_chunks=runner, preview_filters=filters,
            ) as (report, spool, _):
                res = d.page_diagnostics(report, spool, filters)
            self.assertEqual(res["pagination"]["totalEntries"], 450)
            seen.extend(row["message"] for row in res["logs"]["entries"])
            cursor = res["pagination"]["nextCursor"] or ""
            if not cursor:
                break
        self.assertEqual(seen, [f"target-event {i:03}" for i in range(449, -1, -1)])

    def test_plugins_scope_batches_service_inspection_into_single_call(self):
        _write_managed_state(self.root, plugin_id="badsvc", name="badsvc", version="1.0.0",
                             plugin_num_id=59079, port=18879, service="sshd.service", nginx="badsvc.conf")
        inspect_calls = []
        real_batch = d.legacy._batch_inspect_services

        def spy_batch(units, execute_system, **kwargs):
            inspect_calls.append((list(units), execute_system))
            return real_batch(units, execute_system, **kwargs)

        filters = d.query_options("scope=plugins&pluginIds=oneapp,twoapp,otherapp,badsvc", preview=True)
        with patch.object(d.legacy, "_batch_inspect_services", side_effect=spy_batch):
            with d.capture_diagnostics(
                root=self.root, scope="plugins", plugin_ids=["oneapp", "twoapp", "otherapp", "badsvc"],
                window_minutes=60, journal_chunks=lambda *_: iter(()), preview_filters=filters,
            ) as (report, spool, _):
                result = d.page_diagnostics(report, spool, filters)

        self.assertEqual(len(inspect_calls), 1)
        self.assertEqual(
            inspect_calls[0][0],
            ["xmhub-oneapp.service", "xmhub-twoapp.service", "xmhub-otherapp.service"],
        )
        by_id = {pkg["id"]: pkg for pkg in result["plugins"]["packages"]}
        self.assertEqual(list(by_id), ["oneapp", "twoapp", "otherapp", "badsvc"])
        self.assertNotIn("allowed", by_id["oneapp"]["serviceStatus"])
        self.assertEqual(by_id["oneapp"]["serviceStatus"]["unit"], "xmhub-oneapp.service")
        self.assertFalse(by_id["badsvc"]["serviceStatus"]["allowed"])

    def test_single_pass_merge_zero_json_loads_in_run_and_delimiter_safe_framing(self):
        records = [
            {"timestamp": "2023-11-14T22:13:20.300000Z", "source": "two\tapp", "origin": "journal",
             "priority": "6", "level": "info", "message": "third", "truncated": False},
            {"timestamp": "2023-11-14T22:13:20.100000Z", "source": "one\napp", "origin": "journal",
             "priority": "3", "level": "error", "message": "first", "truncated": True},
            {"timestamp": "2023-11-14T22:13:20.200000Z", "source": "one\napp", "origin": "journal",
             "priority": "6", "level": "info", "message": "second-a", "truncated": False},
            {"timestamp": "2023-11-14T22:13:20.200000Z", "source": "one\napp", "origin": "journal",
             "priority": "6", "level": "info", "message": "second-b", "truncated": False},
            {"timestamp": "", "source": "two\tapp", "origin": "hub.log",
             "priority": "", "level": "unknown", "message": "no-time", "truncated": False},
        ]
        report = {
            "schemaVersion": 3,
            "generatedAt": "2023-11-14T22:13:25Z",
            "hub": {"version": "1.0.0"},
            "plugins": {"packages": []},
            "scope": {"kind": "all", "pluginIds": []},
            "options": {"windowMinutes": 0, "includeLogs": True},
            "logs": {"enabled": True, "windowMinutes": 0, "entries": [], "sources": []},
            "sectionStatus": {"plugins": "ok", "logs": "ok"},
            "truncated": False,
            "truncationReasons": [],
        }
        work = self.root / "spool-work"
        work.mkdir()
        with patch.object(d, "RUN_BYTES", 180):
            spool = d.SortedRuns(work)
            for rec in records:
                spool.add(rec)
            self.assertGreaterEqual(len(spool.runs), 2)

            in_run = 0
            run_json_loads = 0
            total_json_loads = 0
            entries_calls = 0
            real_run = d.SortedRuns._run
            real_loads = d.json.loads
            real_entries = spool.entries

            def tracked_run(reader):
                nonlocal in_run
                it = real_run(reader)
                while True:
                    in_run += 1
                    try:
                        item = next(it)
                    except StopIteration:
                        return
                    finally:
                        in_run -= 1
                    yield item

            def tracked_loads(*args, **kwargs):
                nonlocal run_json_loads, total_json_loads
                total_json_loads += 1
                if in_run:
                    run_json_loads += 1
                return real_loads(*args, **kwargs)

            def tracked_entries():
                nonlocal entries_calls
                entries_calls += 1
                return real_entries()

            with patch.object(d.SortedRuns, "_run", staticmethod(tracked_run)), \
                 patch.object(d.json, "loads", side_effect=tracked_loads), \
                 patch.object(spool, "entries", side_effect=tracked_entries):
                with d.build_zip(report, spool, work) as fh, zipfile.ZipFile(fh) as archive:
                    parsed = real_loads(archive.read("diagnostics.json"))
                    txt = archive.read("diagnostics.txt").decode("utf-8")

        self.assertEqual(entries_calls, 1)
        self.assertEqual(run_json_loads, 0)
        self.assertEqual(total_json_loads, len(records))
        self.assertEqual(
            [row["message"] for row in parsed["logs"]["entries"]],
            ["no-time", "first", "second-a", "second-b", "third"],
        )
        expected_lines = [
            "时间未知 [unknown] [two\tapp/hub.log] no-time",
            "2023-11-14T22:13:20.100000Z [error] [one\napp/journal] first [单条已截断]",
            "2023-11-14T22:13:20.200000Z [info] [one\napp/journal] second-a",
            "2023-11-14T22:13:20.200000Z [info] [one\napp/journal] second-b",
            "2023-11-14T22:13:20.300000Z [info] [two\tapp/journal] third",
        ]
        expected_txt = json.dumps(report, ensure_ascii=False, indent=2) + "\n\n日志记录（按时间、来源）\n" + "\n".join(expected_lines) + "\n"
        self.assertEqual(txt, expected_txt)
        self.assertEqual(list(work.iterdir()), [])

    def test_concurrent_preview_succeeds_during_zip_send_and_pool_stage(self):
        import http.client
        import re
        from hub import server as hub_server
        from tests.test_hub_diagnostics import HubDiagnosticsTest

        HubDiagnosticsTest.setUpClass()
        self.addCleanup(HubDiagnosticsTest.tearDownClass)
        fixture = self.root / "concurrent-api"
        fixture.mkdir()
        HubDiagnosticsTest()._prepare_nas_with_secrets(fixture, plant_corrupt_lan_auth=False)
        hub = fixture / "data/plugin/plugin-hub"
        api_installer = HubInstaller(hub / "catalog", hub / "trusted-repository-public.pem",
                                     root=fixture, user_id="u10001", execute_system=False)

        # 1) Block inside _send_bytes during LAN ZIP download and verify concurrent preview returns 200.
        lan_srv = HubWebServer(("127.0.0.1", 0), installer=api_installer, trusted_proxy=False)
        start_test_server(lan_srv)
        self.addCleanup(lan_srv.server_close)
        self.addCleanup(lan_srv.shutdown)
        lan_base = f"http://127.0.0.1:{lan_srv.server_address[1]}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())).open
        status, auth, _ = json_request(opener, lan_base + "/api/auth/login",
                                       {"userId": "u10001", "password": "test-password-for-diag-api"})
        self.assertEqual(status, 200)
        lan_headers = {"X-Hub-Session": auth["sessionToken"], "X-CSRF-Token": auth["csrfToken"]}

        send_entered = threading.Event()
        send_release = threading.Event()
        real_send_bytes = hub_server.HubRequestHandler._send_bytes

        def blocking_send_bytes(handler, status_code, payload, content_type, *args, **kwargs):
            if content_type == "application/zip":
                send_entered.set()
                self.assertTrue(send_release.wait(5), "timed out waiting to release _send_bytes")
            return real_send_bytes(handler, status_code, payload, content_type, *args, **kwargs)

        dl_result = {}

        def run_download():
            try:
                req = urllib.request.Request(
                    lan_base + "/api/diagnostics/download?scope=plugins&pluginIds=dockerctl",
                    headers=lan_headers,
                )
                with opener(req, timeout=10) as resp:
                    dl_result["status"] = resp.status
                    dl_result["body"] = resp.read()
            except Exception as exc:  # pragma: no cover - surfaced by assertion below
                dl_result["error"] = exc

        with patch.object(hub_server.HubRequestHandler, "_send_bytes", blocking_send_bytes):
            worker = threading.Thread(target=run_download)
            worker.start()
            try:
                self.assertTrue(send_entered.wait(5), "_send_bytes was not entered")
                preview_status, preview_body, _ = json_request(
                    opener, lan_base + "/api/diagnostics?scope=plugins&pluginIds=dockerctl", headers=lan_headers
                )
                self.assertEqual(preview_status, 200, preview_body)
                self.assertEqual(preview_body["diagnostics"]["scope"]["pluginIds"], ["dockerctl"])
            finally:
                send_release.set()
                worker.join(timeout=10)
        self.assertNotIn("error", dl_result)
        self.assertEqual(dl_result.get("status"), 200)
        with zipfile.ZipFile(io.BytesIO(dl_result["body"])) as archive:
            self.assertEqual(json.loads(archive.read("diagnostics.json"))["scope"]["pluginIds"], ["dockerctl"])

        # 2) Block inside stage_export_file during proxy prepare-download and verify concurrent preview returns 200.
        proxy_pool_mount = self.root / "concurrent-proxy-pool0"
        (proxy_pool_mount / "u10001/data").mkdir(parents=True)
        proxy_srv = HubWebServer(
            ("127.0.0.1", 0),
            installer=api_installer,
            trusted_proxy=True,
            cgi_proxy_token="proxy-secret-token-concurrent",
            pool_mount=proxy_pool_mount,
        )
        start_test_server(proxy_srv)
        self.addCleanup(proxy_srv.server_close)
        self.addCleanup(proxy_srv.shutdown)
        proxy_addr = proxy_srv.server_address
        proxy_hdrs = {
            "X-Xiaomi-Proxy-Token": "proxy-secret-token-concurrent",
            "X-Xiaomi-Authenticated-User": "u10001",
        }
        conn = http.client.HTTPConnection(*proxy_addr, timeout=5)
        try:
            conn.request("GET", "/", headers=proxy_hdrs)
            html = conn.getresponse().read()
        finally:
            conn.close()
        sess_tok = re.search(rb'name="session-token" content="([^"]+)', html)[1].decode()
        csrf_tok = re.search(rb'name="csrf-token" content="([^"]+)', html)[1].decode()
        authed = {**proxy_hdrs, "X-Hub-Session": sess_tok, "X-CSRF-Token": csrf_tok}

        stage_entered = threading.Event()
        stage_release = threading.Event()
        real_stage_export_file = hub_server.stage_export_file

        def blocking_stage_export_file(*args, **kwargs):
            stage_entered.set()
            self.assertTrue(stage_release.wait(5), "timed out waiting to release stage_export_file")
            return real_stage_export_file(*args, **kwargs)

        stage_result = {}

        def run_prepare():
            c = http.client.HTTPConnection(*proxy_addr, timeout=10)
            try:
                body = json.dumps({"scope": "plugins", "pluginIds": ["dockerctl"]}).encode("utf-8")
                c.request(
                    "POST",
                    "/api/diagnostics/prepare-download",
                    body=body,
                    headers={**authed, "Content-Type": "application/json", "Content-Length": str(len(body))},
                )
                resp = c.getresponse()
                stage_result["status"] = resp.status
                stage_result["body"] = json.loads(resp.read())
            except Exception as exc:  # pragma: no cover - surfaced by assertion below
                stage_result["error"] = exc
            finally:
                c.close()

        with patch.object(hub_server, "stage_export_file", blocking_stage_export_file):
            worker = threading.Thread(target=run_prepare)
            worker.start()
            try:
                self.assertTrue(stage_entered.wait(5), "stage_export_file was not entered")
                c2 = http.client.HTTPConnection(*proxy_addr, timeout=5)
                try:
                    c2.request("GET", "/api/diagnostics?scope=plugins&pluginIds=dockerctl", headers=authed)
                    resp2 = c2.getresponse()
                    preview_body2 = json.loads(resp2.read())
                    self.assertEqual(resp2.status, 200, preview_body2)
                    self.assertEqual(preview_body2["diagnostics"]["scope"]["pluginIds"], ["dockerctl"])
                finally:
                    c2.close()
            finally:
                stage_release.set()
                worker.join(timeout=10)
        self.assertNotIn("error", stage_result)
        self.assertEqual(stage_result.get("status"), 200, stage_result.get("body"))
        self.assertTrue(stage_result["body"]["ok"])
