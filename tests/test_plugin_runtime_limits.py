"""Regression coverage for normal diagnostic and command-response boundaries."""
from __future__ import annotations

import contextlib
import io
import logging
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from hub import diagnostics, log_utils
from hub.download_bridge import sanitize_export_filename
from hub.notification_reporter import HubNotificationReporter
from hub.security import SecurityBoundaryError
from adapters.dockerctl.runtime.xmhub_dockerctl import (
    cli_errors as dk_cli,
    compose_audit as dk_audit,
    compose_engine as dk_engine,
    compose_installer as dk_installer,
    compose_paths as dk_paths,
    containers as dk_containers,
    http_server as dk_http,
    images as dk_images,
    upgrade as dk_upgrade,
)
from adapters.motrix.runtime import xmhub_motrix as _xmhub_motrix  # noqa: F401
from adapters.qbittorrent.runtime import xmhub_qbittorrent as _xmhub_qbittorrent
from hub.services import cloudsync_service as cloud
from shared.plugin_families import downloader as download
from shared.plugin_families.downloader import managed_engine as download_engine
from shared.plugin_families.downloader.manifest import _verify_engine_manifest_on_disk
from shared.plugin_families.downloader.validation import _container_path_to_host_path, infer_download_task_name
from shared.plugin_runtime.security_io import SecurityBoundaryError as PluginSecurityBoundaryError
from hub.root_approval import RootApprovalStore


class PluginRuntimeLimitsTest(unittest.TestCase):
    def test_event_level_changes_survive_persistent_dedup(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            handler = log_utils.SafePersistentRotatingHandler("hub", root,
                                                               dedup_window_sec=60)
            try:
                for level in (logging.WARNING, logging.ERROR, logging.ERROR):
                    rec = logging.LogRecord("test", level, "", 0, "event=connection", (), None)
                    rec.xmhub_event = "connection"
                    handler.handle(rec)
            finally:
                handler.close()
            text = (root / "hub.log").read_text()
            self.assertIn("[WARNING]", text)
            self.assertIn("[ERROR]", text)
            self.assertIn("suppressed=1", text)

    def test_standard_os_release_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "etc").mkdir()
            (root / "usr/lib").mkdir(parents=True)
            (root / "usr/lib/os-release").write_text('ID=nas\nPRETTY_NAME="NAS OS"\n')
            (root / "etc/os-release").symlink_to("../usr/lib/os-release")
            self.assertEqual(diagnostics._read_os_release_allowlist(root)["ID"], "nas")

    def test_normal_export_filename_byte_limit(self):
        name = sanitize_export_filename("门" * 100 + ".png", default_stem="snapshot", extension=".png")
        self.assertLessEqual(len(name.encode("utf-8")), 245)
        self.assertTrue(name.endswith(".png"))
        self.assertEqual(sanitize_export_filename("CON.png", default_stem="snapshot", extension=".png"), "_CON.png")

    def test_normal_file_identity_preserves_spaces(self):
        root = Path("/example")
        self.assertEqual(_container_path_to_host_path("/downloads/Report.pdf ", root),
                         str(root / "Report.pdf "))

    def test_invalid_wait_parameter_returns_400(self):
        for bad in (True, -1, float("inf"), 10**400):
            with self.subTest(bad=type(bad)), self.assertRaises(SecurityBoundaryError) as ctx:
                dk_http.DockerCtlRequestHandler._opt_nonneg_float({"wait": bad}, "wait")
            self.assertEqual(ctx.exception.code, "INVALID_FIELD_TYPE")
            self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(dk_http.DockerCtlRequestHandler._opt_nonneg_float({"wait": 1}, "wait"), 1)

    def test_structured_stdout_does_not_return_partial_success(self):
        script = 'print("{}\\n"*64, end="")'
        argv = [sys.executable, "-c", script, "--format"]
        with self.assertRaises(SecurityBoundaryError) as ctx:
            dk_cli._default_cmd_runner(argv, max_stdout_bytes=64)
        self.assertEqual(ctx.exception.code, "DOCKER_OUTPUT_TOO_LARGE")
        rc, out, _ = dk_cli._default_cmd_runner([sys.executable, "-c", script], max_stdout_bytes=64)
        self.assertEqual(rc, 0)
        self.assertEqual(len(out), 64)

    def test_incomplete_compose_download_cleaned(self):
        class Resp:
            def __init__(self):
                self.stream = io.BytesIO(b"eight!!!")
            def getheader(self, name):
                return "12"
            def read(self, n):
                return self.stream.read(n)
        @contextlib.contextmanager
        def fake(*args, **kwargs):
            yield Resp(), "https://example.invalid/"
        with tempfile.TemporaryDirectory() as d, patch.object(dk_installer, "_open_compose_response", fake):
            path = Path(d) / "compose.tmp"
            with self.assertRaises(SecurityBoundaryError) as ctx:
                dk_installer.download_compose_binary_to_file("https://example.invalid/", path)
            self.assertEqual(ctx.exception.code, "COMPOSE_DOWNLOAD_FAILED")
            self.assertFalse(path.exists())

    def test_smb_compatible_inferred_filename(self):
        self.assertEqual(infer_download_task_name("https://example.invalid/Report%3A2026.pdf"), "Report_2026.pdf")
        self.assertEqual(infer_download_task_name("https://example.invalid/NUL.pdf"), "_NUL.pdf")

    def test_repeated_manifest_row_not_counted_as_two_files(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "file.bin").write_bytes(b"one")
            row = {"path": "file.bin", "size": 3}
            self.assertEqual(_verify_engine_manifest_on_disk(root, [row]), (3, ["file.bin"]))
            with self.assertRaises(PluginSecurityBoundaryError) as ctx:
                _verify_engine_manifest_on_disk(root, [row, dict(row)])
            self.assertEqual(ctx.exception.code, "ENGINE_MANIFEST_INVALID")

    def test_rollback_engine_limits_after_save_failure(self):
        backend = Mock()
        backend._lock = threading.Lock()
        backend._state = {"downloadLimitMib": 20, "uploadLimitMib": 10}
        backend._persist_locked.side_effect = OSError("temporary disk write failure")
        with self.assertRaises(OSError):
            download.DownloadBackend.update_speed_limits(backend, download_limit_mib=30)
        self.assertEqual(backend._state, {"downloadLimitMib": 20, "uploadLimitMib": 10})
        self.assertEqual([tuple(c.args) for c in backend.driver.apply_speed_limits.call_args_list],
                         [(30, 10), (20, 10)])

    def test_positive_ttl_must_not_round_to_immediate_expiry(self):
        normalizer = object.__new__(RootApprovalStore)
        with self.assertRaises(SecurityBoundaryError):
            normalizer._normalize_ttl_hours(1e-12, now_ms=1000)
        self.assertEqual(normalizer._normalize_ttl_hours(1, now_ms=1000), 3601000)

    def test_budget_trims_oversized_market_lists(self):
        report = {"hub": {"marketSources": [{"name": "Example " + "x"*80} for _ in range(8)]},
                  "truncationReasons": [], "truncated": False}
        diagnostics._enforce_size_budget(report, max_bytes=256)
        self.assertTrue(report["truncated"])
        self.assertLessEqual(diagnostics._utf8_json_bytes(report), 256)

    def test_incomplete_range_never_replaces_destination(self):
        class Resp(io.BytesIO):
            status = 206
            headers = {"Content-Length": "4"}
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            dest = root / "file.bin"
            part = root / "file.part"
            dest.write_bytes(b"existing")
            part.write_bytes(b"prev")
            with patch.object(cloud, "_urlopen_transfer", return_value=Resp(b"data")):
                with self.assertRaises(cloud.CloudProviderError):
                    cloud._stream_download_with_range_and_verify(
                        dl_url="https://example.invalid/file.bin", dl_headers={}, save_root=root,
                        rel_posix="file.bin", dest_file=dest, part_path=part,
                        expected_size=8, expected_sha1_lower="", local_start=4, global_cursor=0,
                        total_bytes=8, timeout_sec=1., progress_callback=lambda *_: True,
                        map_http_error=cloud.RealHttpCloudProviderGateway._map_http_error,
                    )
            self.assertEqual(dest.read_bytes(), b"existing")
            self.assertEqual(part.read_bytes(), b"prev")

    def test_compose_total_download_deadline_is_checked(self):
        class Resp:
            def getheader(self, name):
                return None
            def read(self, n):
                return b"ordinary data"
        @contextlib.contextmanager
        def fake(*args, **kwargs):
            yield Resp(), "https://example.invalid/"
        with tempfile.TemporaryDirectory() as d, patch.object(dk_installer, "_open_compose_response", fake):
            path = Path(d) / "compose.tmp"
            with patch.object(dk_installer.time, "monotonic", side_effect=[0., 0., 2.]):
                with self.assertRaises(SecurityBoundaryError) as ctx:
                    dk_installer.download_compose_binary_to_file("https://example.invalid/", path, total_timeout_sec=1.)
            self.assertEqual(ctx.exception.code, "COMPOSE_DOWNLOAD_TIMEOUT")
            self.assertFalse(path.exists())


    def test_active_cloud_job_defers_stale_partial_cleanup(self):
        backend = Mock()
        backend._stop_event = threading.Event()
        backend._lock = threading.RLock()
        backend._lifecycle_lock = threading.Lock()
        acct = {"accessToken": "synthetic", "tasks": [], "checkpoints": {}}
        backend._state = {"activeAccountId": "a", "accounts": {"a": acct}}
        backend._active_job = (1, "a", "task", 1)
        backend._active_io_handles = {"a": 1}
        backend.wall_clock.return_value = 1.
        backend._reclaim_deferred_partials_locked.return_value = False
        self.assertEqual(cloud.CloudSyncBackend.tick_scheduler(backend), [])
        backend._reclaim_deferred_partials_locked.assert_not_called()
        backend._active_job = None
        backend._active_io_handles = {}
        self.assertEqual(cloud.CloudSyncBackend.tick_scheduler(backend), [])
        backend._reclaim_deferred_partials_locked.assert_called_once()

    def test_legacy_journal_budget_discards_only_the_partial_record(self):
        def chunks(*_):
            yield b"{}\n"
            yield b"0123456789"
        with patch.object(diagnostics, "_journal_output_chunks", chunks), patch.object(diagnostics, "MAX_DIAGNOSTICS_BYTES", 6):
            out = diagnostics._default_log_runner("xiaomi-plugin-hub.service", 1, 1)
        self.assertEqual((out.stdout, out.stderr), ("{}\n", "byte_limit"))

    def test_persistent_tail_exact_line_boundary_and_omission_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "hub.log"
            p.write_bytes(b"old\nnew\n")
            self.assertEqual(diagnostics._read_tail_regular_file(p, max_bytes=4), ("new\n", True))
            self.assertEqual(diagnostics._read_tail_regular_file(p, max_bytes=3), ("", True))
            self.assertEqual(diagnostics._read_tail_regular_file(p, max_bytes=8), ("old\nnew\n", False))

    def test_structured_secret_field_not_rendered_even_as_object(self):
        class ShouldNotRender:
            def __str__(self):
                raise AssertionError("credential value should not be rendered")
        rendered = log_utils.format_kv_message("sync", refreshToken=ShouldNotRender(), token_count=2)
        self.assertIn("refreshToken=[REDACTED]", rendered)
        self.assertIn("token_count=2", rendered)

    def test_compose_nonfinite_value_rejected_as_client_error(self):
        for number in ("NaN", "1e500", "-Infinity"):
            with self.subTest(number=number), self.assertRaises(SecurityBoundaryError) as ctx:
                dk_audit.audit_and_rewrite_compose_yaml('{"services":{"app":{"environment":{"COUNT":'+number+'}}}}', Mock())
            self.assertEqual(ctx.exception.status, 400)

    def test_disappearing_volume_relists_once_not_partial_success(self):
        svc = dk_containers.DockerContainerService(Mock())
        svc._resource_cli = Mock(side_effect=["v1\nv2", SecurityBoundaryError("DOCKER_RESOURCE_DISAPPEARED","gone",409),
                                              "v2", '[{"Name":"v2"}]'])
        self.assertEqual(svc._inspect_resources("volume"), [{"Name":"v2"}])
        self.assertEqual(svc._resource_cli.call_count, 4)
        svc._resource_cli.side_effect = ["v1", SecurityBoundaryError("DAEMON_UNAVAILABLE","offline",503)]
        with self.assertRaises(SecurityBoundaryError) as ctx:
            svc._inspect_resources("volume")
        self.assertEqual(ctx.exception.code, "DAEMON_UNAVAILABLE")

    def test_resume_preflight_reserves_only_remaining_then_reports_local_disk_full(self):
        import errno
        class Resp(io.BytesIO):
            status = 206
            headers = {"Content-Length":"4","Content-Range":"bytes 4-7/8"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = root / "f.part"
            p.write_bytes(b"prev")
            guard = cloud.TransferIoGuard()
            guard.ensure_download_space = Mock(side_effect=OSError(errno.ENOSPC,"full"))
            with patch.object(cloud, "_urlopen_transfer", return_value=Resp(b"more")), self.assertRaises(SecurityBoundaryError) as ctx:
                cloud._stream_download_with_range_and_verify(
                    dl_url="https://example.invalid/f", dl_headers={}, save_root=root, rel_posix="f",
                    dest_file=root/"f", part_path=p, expected_size=8, expected_sha1_lower="", local_start=4,
                    global_cursor=0,total_bytes=8,timeout_sec=1, progress_callback=lambda *_:True,
                    map_http_error=cloud.RealHttpCloudProviderGateway._map_http_error, io_guard=guard)
            guard.ensure_download_space.assert_called_once_with(4)
            self.assertEqual(ctx.exception.code, "INSUFFICIENT_POOL_STORAGE")
            self.assertEqual(p.read_bytes(), b"prev")

    def test_upload_cancels_between_hash_and_part_chunks(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "file"
            p.write_bytes(b"x" * (cloud.TRANSFER_CHUNK_BYTES + 1))
            guard = cloud.TransferIoGuard()
            guard.is_live = Mock(side_effect=[True, False])
            with self.assertRaises(cloud._TransferJobAborted):
                cloud._compute_file_sha1_and_pre128k_upper(p, guard)
            with cloud._BoundedFileSliceReader(p, 0, p.stat().st_size, guard) as reader:
                guard.is_live.side_effect = [True,False]
                self.assertEqual(len(reader.read()), cloud.TRANSFER_CHUNK_BYTES)
                with self.assertRaises(cloud._TransferJobAborted):
                    reader.read()

    def test_scheduler_recovers_from_wall_clock_rollback(self):
        backend = Mock()
        backend._stop_event = threading.Event()
        backend._lock, backend._lifecycle_lock = threading.RLock(), threading.Lock()
        task = {"id":"x", "schedule":"1h", "status":"completed", "nextRunAt":20000}
        backend._state = {"activeAccountId":"a", "accounts":{"a":{"accessToken":"example","tasks":[task]}}}
        backend._active_job, backend._active_io_handles = None, {}
        backend.wall_clock.return_value = 1000
        backend._reclaim_deferred_partials_locked.return_value=False
        self.assertEqual(cloud.CloudSyncBackend.tick_scheduler(backend), [])
        self.assertEqual(task["nextRunAt"], 4600)
        backend._persist_locked.assert_called_once_with()

    def test_late_verification_cannot_replace_new_app_selection(self):
        from tests.test_cloudsync_backend import StubCloudGateway
        import concurrent.futures
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gw = StubCloudGateway()
            backend = cloud.CloudSyncBackend(provider_id="115sync",state_dir=root/"state",pool_mount=root/"pool",
                    owner_id="u10001",gateway=gw,start_workers=False)
            entered, release = threading.Event(), threading.Event()
            original = gw.verify_and_start_device_auth
            def verify(provider, app_id):
                if app_id == "115-open-884210":
                    entered.set()
                    if not release.wait(3):
                        raise AssertionError("test timeout")
                return original(provider, app_id)
            gw.verify_and_start_device_auth = verify
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    older = pool.submit(backend.verify_and_save_app_id, "115-open-884210")
                    self.assertTrue(entered.wait(2))
                    backend.verify_and_save_app_id("115-open-999111")
                    release.set()
                    with self.assertRaises(SecurityBoundaryError) as ctx:
                        older.result(timeout=2)
                    self.assertEqual(ctx.exception.code, "stale_request")
                self.assertEqual(backend.get_status()["savedAppId"], "115-open-999111")
            finally:
                release.set(); backend.close()

    def test_app_verification_distinguishes_temporary_errors(self):
        import urllib.error
        gw = cloud.RealHttpCloudProviderGateway(timeout_sec=1)
        for code,body,reason in ((429,b'{"error":"rate_limited"}',"network_error"),
                                 (503,b'{"error":"invalid_client"}',"network_error"),
                                 (400,b'{"error":"invalid_client"}',"invalid_app_id"),
                                 (400,b'{"error":"temporarily_unavailable"}',"network_error")):
            err = urllib.error.HTTPError("https://example.invalid/",code,"test",{},io.BytesIO(body))
            with self.subTest(code=code, reason=reason), patch.object(cloud, "_urlopen_transfer", side_effect=err), self.assertRaises(cloud.CloudProviderError) as ctx:
                gw.verify_and_start_device_auth("115sync", "sample")
            self.assertEqual(ctx.exception.reason, reason)

    def test_auto_remove_container_cannot_enter_reversible_upgrade(self):
        b = Mock()
        b._validate_container_ref.return_value = "demo"
        b._get_engine_client.return_value.inspect_container.return_value = {
            "Name":"/demo","Id":"abc","HostConfig":{"AutoRemove":True}}
        with self.assertRaises(SecurityBoundaryError) as ctx:
            dk_upgrade.DockerUpgradeService(b)._prepare_container_upgrade(container_id="demo")
        self.assertEqual(ctx.exception.code,"AUTO_REMOVE_CONTAINER_UNSUPPORTED")

    def test_oversize_messages_drop_whole_and_normal_relative_urls_hide_query(self):
        self.assertEqual(diagnostics.sanitize_log_message("x" * (1024*1024+1)), (None, "record_too_large"))
        text = "sync /download/report?part=sample"
        self.assertEqual(diagnostics.sanitize_log_message(text)[0], "sync /download/report?[REDACTED]")
        self.assertNotIn("part=sample", log_utils.redact_secrets(text))

    def test_compose_url_encodes_unicode_without_double_escaping(self):
        _,_,_,target,_ = dk_installer.validate_compose_download_url("https://example.org/构建/one%20two?q=三", resolve_dns=False)
        self.assertEqual(target, "/%E6%9E%84%E5%BB%BA/one%20two?q=%E4%B8%89")

    def test_compose_version_probe_skips_non_executable_candidate(self):
        b = Mock()
        b._native_compose_plugin_finder.return_value = "/usr/lib/compose"
        b._external_compose_which.return_value = "/usr/bin/docker-compose"
        b._trusted_host_compose_verifier.return_value = True
        b.cmd_runner.side_effect = [PermissionError("not executable"), (0,"v2.0.0","")]
        svc = dk_engine.DockerComposeEngineService(b)
        svc._managed_compose_bin_path = Mock(return_value=Path("/opt/managed/compose"))
        svc._is_managed_compose_regular_file = Mock(return_value=False)
        payload,cmd,_ = svc._probe_installed_engines()
        self.assertEqual((payload["source"],cmd),("external_binary",["/usr/bin/docker-compose"]))

    def test_reserved_container_and_busy_image_report_conflicts(self):
        b = Mock()
        b._load_all_container_upgrade_txs.return_value = [{"containerName":"app","originalContainerId":"abcd1234ef",
                                                            "backupContainerName":"app-backup"}]
        c_svc = dk_containers.DockerContainerService(b)
        c_svc._validate_container_ref = Mock(side_effect=lambda x: x)
        for ref in ("app-backup","abcd12","app"):
            with self.subTest(ref=ref), self.assertRaises(SecurityBoundaryError) as ctx:
                c_svc.container_action(targets=[ref],action="remove")
            self.assertEqual(ctx.exception.code,"UPGRADE_RECOVERY_PENDING")
        b.cmd_runner.assert_not_called()
        b.cmd_runner.return_value = (1, "", "conflict: image in use by running container")
        with self.assertRaises(SecurityBoundaryError) as ctx:
            dk_images.DockerImageService(b).remove_image(image_ref="local/demo:1")
        self.assertEqual(ctx.exception.code,"IMAGE_IN_USE")

    def test_redirect_does_not_read_unneeded_body(self):
        from email.message import Message
        import urllib.request
        h = cloud._HttpHttpsOnlyRedirectHandler()
        h.parent = Mock()
        body = Mock()
        request = urllib.request.Request("https://example.org/a")
        request.timeout = 1
        headers = Message()
        headers["Location"] = "https://example.org/b"
        with patch.object(h, "redirect_request", return_value=urllib.request.Request("https://example.org/b")):
            h.http_error_302(request,body,302,"Found",headers)
        body.close.assert_called_once()
        body.read.assert_not_called()

    def test_qb_known_credentials_on_custom_username_and_password_change(self):
        from adapters.qbittorrent.runtime.xmhub_qbittorrent import ini_config as qb_ini
        stored = qb_ini._hash_qbittorrent_pbkdf2("example-before")
        ini = qb_ini._upsert_qbittorrent_ini("",username="owner",password_hash=stored)
        self.assertEqual(qb_ini._parse_qbittorrent_ini_kv(ini)["Preferences"]["WebUI\\Username"],"owner")
        self.assertTrue(qb_ini._qb_password_matches(ini,"example-before"))
        self.assertFalse(qb_ini._qb_password_matches(ini,"example-after"))

    def test_missing_engine_result_is_not_a_transport_error(self):
        d = Mock()
        d.resolve_pending_gid.return_value = "abc"
        d._parse_json_response = _xmhub_qbittorrent.QbittorrentWebApiDriver._parse_json_response
        for raw,missing in ((b"[]",True),(b"",False),(b"{}",False)):
            d._request.return_value=(200,raw)
            self.assertEqual(_xmhub_qbittorrent.QbittorrentWebApiDriver.query_task_completion(d,"abc")["engineMissing"],missing)

    def test_default_engine_paths_come_from_backend(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp); (p/"pool"/"u10001"/"data").mkdir(parents=True)
            for prov in ("motrix","qbittorrent"):
                with contextlib.ExitStack() as stack:
                    rep = HubNotificationReporter(prov, "qBittorrent" if prov == "qbittorrent" else "Motrix", enabled=False)
                    stack.callback(rep.close, timeout=2.0)
                    b = download.DownloadBackend(provider_id=prov,state_dir=p/prov,pool_mount=p/"pool",
                                                 owner_id="u10001",start_reconciler=False,
                                                 notification_reporter=rep)
                    stack.callback(b.close)
                    self.assertEqual(b.driver.host_data_root,b.sandbox.data_root)

    def test_revoking_nat_does_not_report_success_when_rule_remains(self):
        b=Mock()
        b._engine_mutation_lock=threading.Lock(); b.iptables_bin="/example/iptables"
        b._read_nat_persisted_state.return_value={"enabled":True,"docker0Cidr":"172.17.0.0/16"}
        b.cmd_runner.return_value=(0,"","")
        with patch.object(download_engine,"_atomic_write_json_0600_fsync") as save, self.assertRaises(PluginSecurityBoundaryError) as ctx:
            download.DownloadBackend.set_bridge_nat_enabled(b,enabled=False,confirm_nat_mutation=True)
        self.assertEqual(ctx.exception.code,"BRIDGE_NAT_REVOKE_FAILED")
        save.assert_not_called()

    def test_close_retries_pending_local_save_once(self):
        b=Mock(); b._stop_event=threading.Event(); b._wake_event=threading.Event()
        b._lock=threading.RLock(); b._lifecycle_lock=threading.RLock()
        b._worker_thread=b._scheduler_thread=None
        b._state={"accounts":{"a":{"tokenPersistPending":True}}}
        cloud.CloudSyncBackend.close(b)
        b._persist_locked.assert_called_once_with()

    def test_resource_risk_checks_include_same_resolved_path_as_admission(self):
        from hub.security import DataPoolSandbox
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); pool=root/"pool"; (pool/"u10001"/"data").mkdir(parents=True)
            alias=root/"shared"; alias.symlink_to(pool/"u10001",target_is_directory=True)
            paths=set()
            dk_paths._assert_not_protected_host_path(str(alias),DataPoolSandbox(pool_mount=pool,owner_id="u10001"),
                                                   resolved_paths=paths)
            self.assertIn("/nas/pool0/u10001", paths)
            self.assertTrue(any(dk_paths._protected_parent_exposure_note(p) for p in paths))

    def test_partial_orphan_batch_reports_completed_count_and_keeps_files(self):
        b=Mock(); b._lock=threading.RLock(); b.provider_id="motrix"
        b._detect_orphan_engine_tasks_locked.return_value=[{"engineTaskId":"one"},{"engineTaskId":"two"}]
        b.driver.apply_action.side_effect=[None,PluginSecurityBoundaryError("ENGINE_UNAVAILABLE","offline",503)]
        b.driver.query_task_completion.return_value={"files":[]}
        with self.assertRaises(PluginSecurityBoundaryError) as ctx:
            download.DownloadBackend.clear_orphan_tasks(b,delete_temp_files=True)
        self.assertEqual(ctx.exception.code,"ORPHAN_CLEAR_PARTIAL")
        self.assertIn("1 个",ctx.exception.message)
        b._cleanup_orphan_temp_files_locked.assert_not_called()

    def test_refresh_and_qr_expiry_wait_for_lifecycle_transaction(self):
        import concurrent.futures
        from tests.test_cloudsync_backend import StubCloudGateway, _connect_stub
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp); gw=StubCloudGateway()
            b=cloud.CloudSyncBackend(provider_id="115sync",state_dir=p/"st",pool_mount=p/"pool",
                                     owner_id="u10001",gateway=gw,start_workers=False)
            try:
                _connect_stub(b,gw)
                gw.refresh_access_token=Mock(return_value={"accessToken":"new","refreshToken":"fresh"})
                b.start_qr_session()
                with b._lock:
                    pending=b._state["pendingQr"]
                    pending.update(qrSign="fake-sign",expiresAt=0)
                started=[threading.Event(), threading.Event()]
                def refresh():
                    started[0].set()
                    return b._try_refresh_account_token(expected_epoch=b.current_epoch(),account_id="acct-1",
                        app_id="115-open-884210",failed_access_token="tok-1")
                def expire():
                    started[1].set()
                    return b.poll_qr_session()
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    with b._lifecycle_lock:
                        futures=[pool.submit(refresh),pool.submit(expire)]
                        for ev in started:
                            self.assertTrue(ev.wait(2))
                        done,_=concurrent.futures.wait(futures,timeout=.05)
                        self.assertFalse(done)
                        gw.refresh_access_token.assert_not_called()
                        self.assertEqual(pending["qrSign"],"fake-sign")
                    self.assertEqual(futures[0].result(timeout=2),"new")
                    self.assertEqual(futures[1].result(timeout=2)["pollStatus"],"expired")
                self.assertEqual(pending["qrSign"],"")
                self.assertEqual(b._state["accounts"]["acct-1"]["refreshToken"],"fresh")
            finally:
                b.close()
