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
                                       journal_line("秘密 password=neverexport", 1700000002, "3")],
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
        with opener(urllib.request.Request(base+"/"+response["browserDownloadUrl"], headers=headers), timeout=10) as dl:
            self.assertEqual(dl.headers["Content-Type"], "application/zip")
            with zipfile.ZipFile(io.BytesIO(dl.read())) as archive:
                self.assertEqual(json.loads(archive.read("diagnostics.json"))["scope"]["pluginIds"], ["dockerctl"])
        for flags, filename in ((["--scope", "plugins", "--plugin-ids", "dockerctl"], "logs.zip"),
                               (["--plugin-id", "dockerctl"], "legacy.json")):
            self.assertEqual(cli.main(["--root", str(fixture), "--user-id", "u10001", "--no-system",
                                      "diagnostics", *flags, "--output", str(fixture/filename)]), 0)
            self.assertTrue((fixture/filename).is_file())
