"""Download managed engine lifecycle, container identity, recovery, and notification tests."""

from __future__ import annotations

import base64
import errno
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from collections import namedtuple
from http import HTTPStatus
from pathlib import Path
from typing import Any
from unittest import mock

import hub.services.download_service as dl_mod
from hub.notification_reporter import HubNotificationReporter
from hub.notifications import InternalNotificationServer, NotificationCenter
from hub.security import SecurityBoundaryError, atomic_write_private_bytes, atomic_write_private_json
from hub.services.download_service import (
    MANAGED_CONTAINER_LABEL_KEY,
    MANAGED_PROVIDER_LABEL_KEY,
    MAX_CANCELLED_PENDING_ENTRIES,
    DownloadBackend,
    DownloadHTTPServer,
    MotrixServerRpcDriver,
    QbittorrentWebApiDriver,
    build_default_download_driver,
    run_download_cli,
    validate_engine_image_ref,
    validate_rfc1918_bridge_cidr,
)
from tests._download_fixtures import (
    DownloadTestCase,
    MotrixRpcMock,
    StubDownloadDriver,
    bootstrap_http_tokens as _bootstrap_http_tokens,
    fake_container_command as _fake_container_command,
    http_req as _http_req,
    make_valid_torrent as _make_valid_torrent,
)
from tests._helpers import MockHTTPRequest, MockHTTPResponse, MockHTTPServer, start_test_server

_NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


class DownloadManagedEngineTest(DownloadTestCase):
    def test_engine_image_ref_and_rfc1918_cidr_validators(self) -> None:
        for bad_img in ("", "-bad:latest", "alpine;id", "repo/../evil:1"):
            with self.assertRaises(SecurityBoundaryError):
                validate_engine_image_ref(bad_img)
        self.assertEqual(validate_rfc1918_bridge_cidr("172.17.0.1/16"), "172.17.0.0/16")
        for bad_c in ("8.8.8.0/24", "100.64.0.0/10", "172.17.0.1/32"):
            with self.assertRaises(SecurityBoundaryError):
                validate_rfc1918_bridge_cidr(bad_c)

    def test_managed_engine_lifecycle_credentials_mounts_and_bridge_nat(self) -> None:
        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u10001" / "data"
            dl_sub = data_dir / "movies"
            dl_sub.mkdir(parents=True)
            (dl_sub / "sample.iso").write_bytes(b"0123456789")

            daemon_json, ip_fwd, nat_state = root / "daemon.json", root / "ip_forward", root / "nat.json"
            daemon_json.write_text('{"iptables": false}', encoding="utf-8")
            ip_fwd.write_text("1\n", encoding="utf-8")
            containers: dict[str, dict[str, Any]] = {}
            nat_rules: list[tuple[str, ...]] = []
            cmd_log: list[list[str]] = []
            free_b = [512 * 1024 * 1024]

            def fake_cmd(argv: list[str], _t: float = 10.0) -> tuple[int, str, str]:
                cmd_log.append(list(argv))
                if argv[0] == "/data/docker/docker":
                    sub = argv[1]
                    if sub == "version": return 0, "20.10.17\n", ""
                    reply = _fake_container_command(argv, containers)
                    if reply is not None:
                        return reply
                    if sub == "network": return 0, "172.17.0.0/16\n", ""
                if argv[0] == "/usr/sbin/ip": return 0, "3: docker0 inet 172.17.0.1/16 scope global docker0\n", ""
                if argv[0] == "/usr/sbin/iptables":
                    if argv[1:4] == ["-t", "nat", "-S"]: return 0, "\n".join(["-P POSTROUTING ACCEPT", *("-A POSTROUTING " + " ".join(r) for r in nat_rules)]) + "\n", ""
                    if argv[1:3] == ["-S", "FORWARD"]: return 0, "-P FORWARD ACCEPT\n", ""
                    if argv[1:4] == ["-t", "nat", "-C"]: return (0, "", "") if tuple(argv[5:]) in nat_rules else (1, "", "No")
                    if argv[1:4] == ["-t", "nat", "-A"]: nat_rules.append(tuple(argv[5:])); return 0, "", ""
                    if argv[1:4] == ["-t", "nat", "-D"]: nat_rules.remove(tuple(argv[5:])); return 0, "", ""
                return 0, "", ""

            mx_cfg, qb_cfg, qb_state = root / "mx-cfg", root / "qb-cfg", root / "qb-st"
            mx = self._make_backend(provider_id="motrix", state_dir=root / "mx-st", pool_mount=pool_mount, owner_id="u10001", driver=StubDownloadDriver(), engine_config_dir=mx_cfg, data_partition_probe_path=root, nat_state_file=nat_state, docker_daemon_json=daemon_json, ip_forward_file=ip_fwd, cmd_runner=fake_cmd, disk_usage_fn=lambda _p: DiskUsage(4 * 1024**3, 0, free_b[0]))
            qb = self._make_backend(provider_id="qbittorrent", state_dir=qb_state, pool_mount=pool_mount, owner_id="u10001", driver=StubDownloadDriver(), engine_config_dir=qb_cfg, data_partition_probe_path=root, nat_state_file=nat_state, docker_daemon_json=daemon_json, ip_forward_file=ip_fwd, cmd_runner=fake_cmd, disk_usage_fn=lambda _p: DiskUsage(4 * 1024**3, 0, free_b[0]))
            try:
                with self.subTest("space_gate_and_motrix_qbittorrent_deploy_credentials"):
                    with self.assertRaises(SecurityBoundaryError) as ctx_sp:
                        mx.deploy_managed_engine()
                    self.assertEqual((ctx_sp.exception.code, ctx_sp.exception.status), ("INSUFFICIENT_DATA_SPACE", int(HTTPStatus.INSUFFICIENT_STORAGE)))
                    free_b[0] = 2 * 1024 * 1024 * 1024

                    # The previous engine left private session files in its config mount.
                    session_dir = mx_cfg / "sessions"
                    session_dir.mkdir(parents=True)
                    session = session_dir / "state"
                    session.write_bytes(b"saved task")
                    session.chmod(0o600)
                    with mock.patch.object(dl_mod, "resolve_data_owner_ids", return_value=(10002, 10001)) as owner:
                        self.assertTrue(mx.deploy_managed_engine()["ok"])
                        owner.assert_called_once_with(data_dir)
                    mx_run = [c for c in cmd_log if c[:2] == ["/data/docker/docker", "run"]][0]
                    for flag in ("--read-only", "127.0.0.1:8080:8080", "no-new-privileges:true", "ALL", f"{MANAGED_CONTAINER_LABEL_KEY}=true", f"{MANAGED_PROVIDER_LABEL_KEY}=motrix", f"{dl_mod.MANAGED_IDLE_IO_LABEL_KEY}=v1", f"{mx_cfg.as_posix()}:/data", "10002:10001"):
                        self.assertIn(flag, mx_run)
                    self.assertFalse(any("/bak" in tok for tok in mx_run))
                    self.assertEqual(session.read_bytes(), b"saved task")
                    mx_settings = json.loads((mx_cfg / "settings.json").read_text(encoding="utf-8"))
                    self.assertEqual(mx_settings["engine"]["sessionSaveInterval"], dl_mod.MOTRIX_IDLE_SESSION_SAVE_INTERVAL_SEC)
                    self.assertTrue(mx.get_managed_engine_status()["managedEngine"]["idleIoHardening"]["applied"])
                    if hasattr(os, "geteuid") and os.geteuid() == 0:
                        for entry in (mx_cfg, session_dir, session):
                            self.assertEqual((entry.stat().st_uid, entry.stat().st_gid), (10002, 10001))
                        self.assertEqual(session.stat().st_mode & 0o777, 0o600)

                    cmd_log.clear()
                    with mock.patch.object(dl_mod, "resolve_data_owner_ids", return_value=(10002, 10001)):
                        self.assertTrue(qb.deploy_managed_engine(mirror_prefix="docker.m.daocloud.io")["ok"])
                    qb_run = [c for c in cmd_log if c[:2] == ["/data/docker/docker", "run"]][0]
                    for flag in ("--cap-drop", "CHOWN", "SETUID", "127.0.0.1:18088:18088", f"{data_dir.resolve().as_posix()}:/nas-data", f"{dl_mod.QB_IDLE_SAVE_PATH}:ro,noexec,nosuid,size=1m", f"{dl_mod.MANAGED_IDLE_IO_LABEL_KEY}=v1", "PUID=10002", "PGID=10001", "UMASK=007"):
                        self.assertIn(flag, qb_run)
                    self.assertNotIn("--read-only", qb_run)

                    creds_doc = json.loads((qb_state / "qbittorrent-webui-credentials.json").read_text(encoding="utf-8"))
                    qb_ini = (qb_cfg / "qBittorrent" / "qBittorrent.conf").read_text(encoding="utf-8")
                    self.assertIn(f"Session\\DefaultSavePath={dl_mod.QB_IDLE_SAVE_PATH}", qb_ini)
                    self.assertIn("Session\\SaveStatisticsInterval=0", qb_ini)
                    self.assertIn(f"Downloads\\SavePath={dl_mod.QB_IDLE_SAVE_PATH}", qb_ini)
                    self.assertTrue(qb.get_managed_engine_status()["managedEngine"]["idleIoHardening"]["applied"])
                    pb_line = [ln for ln in qb_ini.splitlines() if ln.startswith("WebUI\\Password_PBKDF2=")][0].split("=", 1)[1].strip().strip('"')
                    salt_b64, dk_b64 = pb_line[len("@ByteArray("):-1].split(":", 1)
                    self.assertEqual(base64.b64encode(hashlib.pbkdf2_hmac("sha512", creds_doc["password"].encode("utf-8"), base64.b64decode(salt_b64), 100000, dklen=64)).decode("ascii"), dk_b64)

                with self.subTest("preserve_container_when_redeploy_cannot_prepare_config"):
                    cname = "xiaomi-hub-qbittorrent"
                    creds_file = qb_state / "qbittorrent-webui-credentials.json"
                    original_creds = creds_file.read_bytes()
                    creds_file.write_bytes(b"{")
                    with mock.patch.object(dl_mod, "resolve_data_owner_ids", return_value=(10003, 10001)):
                        for was_running in (True, False):
                            containers[cname]["State"] = {"Running": was_running, "Status": "running" if was_running else "exited"}
                            cmd_log.clear()
                            with self.assertRaises(SecurityBoundaryError) as failed:
                                qb.deploy_managed_engine()
                            self.assertEqual(failed.exception.code, "CORRUPTED_STATE_JSON")
                            changes = [c[1] for c in cmd_log if c[1] in ("stop", "rm", "run", "start")]
                            self.assertEqual(changes, ["stop", "start"] if was_running else [])
                            self.assertEqual(containers[cname]["State"]["Running"], was_running)
                        creds_file.write_bytes(original_creds)
                        containers[cname]["State"] = {"Running": True, "Status": "running"}
                        cmd_log.clear()
                        self.assertTrue(qb.deploy_managed_engine()["ok"])
                        changes = [c[1] for c in cmd_log if c[1] in ("stop", "rm", "run", "start")]
                        self.assertEqual(changes, ["stop", "run", "rm"])
                        # If the replacement run fails, keep the working engine and
                        # its current state rather than requiring a fresh reinstall.
                        original_runner = qb.cmd_runner
                        old_id = containers[cname]["Id"]
                        def run_failure(argv, timeout):
                            if argv[1] == "run" and not paused:
                                return 1, "", "synthetic start failure"
                            result = original_runner(argv, timeout)
                            if argv[1] == "run":
                                containers[cname]["State"] = {"Running": True, "Status": "paused", "Paused": True}
                            return result
                        for paused in (False, True):
                            with mock.patch.object(qb, "cmd_runner", side_effect=run_failure):
                                with self.assertRaises(SecurityBoundaryError) as failed:
                                    qb.deploy_managed_engine()
                            self.assertEqual(failed.exception.code, "ENGINE_DEPLOY_FAILED")
                            self.assertEqual(containers[cname]["Id"], old_id)
                            self.assertTrue(containers[cname]["State"]["Running"])
                            self.assertFalse(any("-previous-" in n for n in containers))

                with self.subTest("unknown_owner_fail_closed_and_unmanaged_container_protected"):
                    for b_inst in (qb, mx):
                        with mock.patch("hub.services.download_service.os.name", "posix"), mock.patch.object(dl_mod, "resolve_data_owner_ids", return_value=None):
                            with self.assertRaises(SecurityBoundaryError) as ctx_ow:
                                b_inst.deploy_managed_engine()
                            self.assertEqual(ctx_ow.exception.code, "DATA_POOL_OWNER_UNKNOWN")
                    mx.uninstall_managed_engine()
                    self.assertTrue((dl_sub / "sample.iso").is_file())
                    containers["xiaomi-hub-motrix"] = {"State": {"Running": True, "Status": "running"}, "Config": {"Image": "custom:1", "Labels": {}}}
                    with self.assertRaises(SecurityBoundaryError) as ctx_unm:
                        mx.uninstall_managed_engine()
                    self.assertEqual(ctx_unm.exception.code, "CONTAINER_NOT_MANAGED")

                with self.subTest("bridge_nat_preflight_opt_in_and_http_routes"):
                    self.assertTrue(qb.probe_bridge_nat_preflight()["natNeeded"])
                    with self.assertRaises(SecurityBoundaryError) as ctx_nat:
                        qb.set_bridge_nat_enabled(enabled=True, confirm_nat_mutation=False)
                    self.assertEqual(ctx_nat.exception.code, "NAT_CONFIRMATION_REQUIRED")
                    self.assertTrue(qb.set_bridge_nat_enabled(enabled=True, confirm_nat_mutation=True)["bridgeNat"]["masqueradeRuleActive"])
                    for c in cmd_log:
                        if c[0] == "/usr/sbin/iptables" and any(f in c for f in ("-A", "-D", "-P")):
                            self.assertNotIn("FORWARD", c); self.assertNotIn("comment", c)

                    ui_dir = root / "qb-ui"
                    ui_dir.mkdir(parents=True)
                    (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
                    srv = DownloadHTTPServer(("127.0.0.1", 0), backend=qb, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
                    start_test_server(srv)
                    try:
                        base, get_h, post_h = _bootstrap_http_tokens(srv.server_address[1], "qbittorrent")
                        self.assertTrue(_http_req(f"{base}/api/engine/status", get_h)[1]["managedEngine"]["running"])
                        self.assertEqual(_http_req(f"{base}/api/engine/bridge-nat", post_h, {"enabled": True, "confirmNatMutation": False})[0], 400)
                        self.assertEqual(_http_req(f"{base}/api/engine/bridge-nat", post_h, {"enabled": False, "confirmNatMutation": True})[1]["bridgeNat"]["masqueradeRuleActive"], False)
                    finally:
                        srv.shutdown(); srv.server_close()
            finally:
                qb.close(); mx.close()

    def test_managed_engine_identity_and_transaction_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(dl_mod, "resolve_data_owner_ids", return_value=(10001, 10001)):
            root = Path(tmp)
            pool = root / "pool"
            (pool / "u10001/data").mkdir(parents=True)
            containers = {}
            fault = [""]
            cname = "xiaomi-hub-motrix"
            def runner(argv, _timeout):
                if argv[0] != "/data/docker/docker":
                    return 1, "", "not present"
                if argv[1] == "pull" and fault[0] == "swap_name":
                    containers["moved-by-owner"] = containers.pop(cname)
                    containers[cname] = {"State": {"Running": True}, "Config": {"Labels": {}}}
                result = _fake_container_command(argv, containers)
                if argv[1] == "run" and fault[0] == "exited":
                    containers[cname]["State"] = {"Running": False, "Status": "exited"}
                if (argv[1] == "run" and fault[0] in ("restarting", "bad_rollback")
                        or argv[1] == "start" and fault[0] == "bad_rollback"):
                    containers[cname]["State"] = {"Running": True, "Status": "restarting", "Restarting": True, "ExitCode": 1}
                if argv[1] == "run" and fault[0] == "stdout_notice":
                    return result[0], "notice from wrapper\n" + result[1], result[2]
                return result if result is not None else (0, "ok", "")
            backend = self._make_backend(provider_id="motrix", state_dir=root / "state", pool_mount=pool,
                                      driver=StubDownloadDriver(), engine_config_dir=root / "config",
                                      data_partition_probe_path=root, cmd_runner=runner)
            with mock.patch.object(backend, "_probe_data_partition_space", return_value={"available":True, "sufficient":True}):
                fault[0] = "exited"
                with self.assertRaises(SecurityBoundaryError):
                    backend.deploy_managed_engine()
                self.assertFalse(containers)
                self.assertFalse(backend.managed_engine_meta_file.exists())
                fault[0] = "stdout_notice"
                self.assertTrue(backend.deploy_managed_engine()["ok"])
                old_id = containers[cname]["Id"]
                old_meta = backend.managed_engine_meta_file.read_bytes()
                fault[0] = "restarting"
                with self.assertRaises(SecurityBoundaryError) as failed:
                    backend.deploy_managed_engine()
                self.assertEqual(failed.exception.code, "ENGINE_DEPLOY_FAILED")
                self.assertEqual(containers[cname]["Id"], old_id)
                self.assertEqual(backend.managed_engine_meta_file.read_bytes(), old_meta)
                fault[0] = ""
                get_status = backend.get_managed_engine_status
                def late_pause():
                    # A later inspect can read "running" again; the state returned
                    # as the deployment result must itself be fit to commit.
                    with mock.patch.dict(containers[cname]["State"], {"Paused": True}):
                        return get_status()
                def fail_write(path, value):
                    if path == backend.managed_engine_meta_file:
                        path.write_bytes(b'{"partiallyCommitted": true}')
                        raise OSError("simulated metadata commit failure")
                    return write(path, value)
                write = dl_mod._atomic_write_json_0600_fsync
                for trigger, error in ((mock.patch.object(backend, "get_managed_engine_status", side_effect=late_pause), SecurityBoundaryError),
                                       (mock.patch.object(dl_mod, "_atomic_write_json_0600_fsync", side_effect=fail_write), OSError)):
                    with trigger, self.assertRaises(error):
                        backend.deploy_managed_engine()
                    self.assertEqual(set(containers), {cname})
                    self.assertTrue(containers[cname]["State"]["Running"])
                    self.assertEqual(containers[cname]["Id"], old_id)
                    self.assertEqual(backend.managed_engine_meta_file.read_bytes(), old_meta)
                with mock.patch.dict(containers[cname], State={"Running": True, "Status": "paused", "Paused": True}):
                    with self.assertRaises(SecurityBoundaryError) as paused:
                        backend.deploy_managed_engine()
                    self.assertEqual(paused.exception.code, "ENGINE_STATE_CONFLICT")
                    self.assertEqual((containers[cname]["Id"], containers[cname]["State"]["Status"]), (old_id, "paused"))
                fault[0] = "bad_rollback"
                with self.assertRaises(SecurityBoundaryError) as recovery:
                    backend.deploy_managed_engine()
                self.assertEqual(recovery.exception.code, "ENGINE_RECOVERY_REQUIRED")
                self.assertEqual(containers[cname]["Id"], old_id)
                fault[0] = "swap_name"
                with self.assertRaises(SecurityBoundaryError) as conflict:
                    backend.deploy_managed_engine()
                self.assertEqual(conflict.exception.code, "UNMANAGED_CONTAINER_CONFLICT")
                self.assertTrue(containers[cname]["State"]["Running"])
                self.assertEqual(containers[cname]["Config"]["Labels"], {})
                self.assertEqual(containers["moved-by-owner"]["Id"], old_id)

    def test_managed_engine_progress_conflict_active_op_and_restart_recovery(self) -> None:
        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            daemon_json, ip_fwd, nat_state = root / "daemon.json", root / "ip_forward", root / "nat.json"
            daemon_json.write_text('{"iptables": false}', encoding="utf-8")
            ip_fwd.write_text("1\n", encoding="utf-8")

            pull_entered = threading.Event()
            pull_release = threading.Event()
            containers: dict[str, dict[str, Any]] = {}

            def fake_cmd(argv: list[str], _t: float = 10.0) -> tuple[int, str, str]:
                if argv[0] == "/data/docker/docker":
                    sub = argv[1]
                    if sub == "version":
                        return 0, "20.10.17\n", ""
                    reply = _fake_container_command(argv, containers)
                    if reply is not None:
                        return reply
                    if sub == "pull":
                        pull_entered.set()
                        pull_release.wait(timeout=5.0)
                        return 0, "l1: Downloading 5MB/10MB\nl1: Pull complete\n", ""
                return 0, "", ""

            qb_st = root / "qb-st"
            qb = self._make_backend(
                provider_id="qbittorrent",
                state_dir=qb_st,
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=StubDownloadDriver(),
                engine_config_dir=root / "qb-cfg",
                data_partition_probe_path=root,
                nat_state_file=nat_state,
                docker_daemon_json=daemon_json,
                ip_forward_file=ip_fwd,
                cmd_runner=fake_cmd,
                disk_usage_fn=lambda _p: DiskUsage(4 * 1024**3, 0, 2 * 1024**3),
                http_long_op_wait_sec=0.05,
            )
            ui_dir = root / "qb-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
            srv = DownloadHTTPServer(("127.0.0.1", 0), backend=qb, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
            start_test_server(srv)
            try:
                base, get_h, post_h = _bootstrap_http_tokens(srv.server_address[1], "qbittorrent")
                with mock.patch.object(
                    dl_mod,
                    "save_operation_state_snapshot",
                    wraps=dl_mod.save_operation_state_snapshot,
                ) as save_spy:
                    op_id, _ev = qb._create_engine_operation(kind="engine_deploy", target="img:1")
                    self.assertEqual(save_spy.call_count, 1)
                    for step in range(12):
                        qb._update_engine_operation_progress(op_id, stage="拉取镜像", progress_mode="determinate", percent=float(step * 8), detail="tick")
                    self.assertEqual(save_spy.call_count, 1)
                    qb._finish_engine_operation_success(op_id, {"ok": True})
                    self.assertEqual(save_spy.call_count, 2)

                with mock.patch.object(dl_mod, "resolve_data_owner_ids", return_value=(10002, 10001)):
                    st1, b1 = _http_req(f"{base}/api/engine/deploy", post_h, {"image": "lscr.io/linuxserver/qbittorrent:latest", "waitTimeoutSec": 0.05})
                    self.assertTrue(pull_entered.wait(timeout=2.0))
                self.assertEqual((st1, b1["accepted"], b1["operationStatus"]), (202, True, "running"))

                with mock.patch.object(
                    dl_mod,
                    "save_operation_state_snapshot",
                    wraps=dl_mod.save_operation_state_snapshot,
                ) as dl_conflict_spy:
                    st2, b2 = _http_req(f"{base}/api/engine/deploy", post_h, {"image": "lscr.io/linuxserver/qbittorrent:latest", "waitTimeoutSec": 0.05})
                    self.assertEqual(dl_conflict_spy.call_count, 0)
                self.assertEqual((st2, b2["errorCode"], b2["activeOperation"]["operationId"]), (429, "ENGINE_OP_BUSY", b1["operationId"]))
                self.assertFalse(any(o.get("operationStatus") == "failed" for o in qb.list_engine_operations()))

                st_status, b_status = _http_req(f"{base}/api/status?filter=all", get_h)
                self.assertEqual(st_status, 200)
                self.assertTrue(any(o["operationId"] == b1["operationId"] for o in b_status["operations"]))
                pull_release.set()

                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    st_op, b_op = _http_req(f"{base}/api/engine/operations?id={b1['operationId']}", get_h)
                    if st_op == 200 and b_op.get("operationStatus") == "succeeded":
                        break
                    time.sleep(0.02)
                self.assertEqual(b_op.get("operationStatus"), "succeeded")
            finally:
                pull_release.set()
                srv.shutdown()
                srv.server_close()
                qb.close()

            # Startup reconciliation marks prior running records as interrupted
            rec_st = root / "rec-st"
            rec_st.mkdir(parents=True)
            atomic_write_private_json(
                rec_st / "operations-state.json",
                {
                    "version": 1,
                    "operations": [
                        {
                            "operationId": "dl-op-123456abcdef",
                            "kind": "engine_deploy",
                            "target": "img:1",
                            "operationStatus": "running",
                            "stage": "拉取受管引擎镜像",
                            "progressMode": "determinate",
                            "percent": 33.0,
                            "startedAtMs": 1000,
                            "updatedAtMs": 2000,
                        }
                    ],
                },
                mode=0o600,
            )
            qb_rec = self._make_backend(provider_id="qbittorrent", state_dir=rec_st, pool_mount=pool_mount, owner_id="u10001", driver=StubDownloadDriver(), cmd_runner=fake_cmd)
            try:
                ops = qb_rec.list_engine_operations()
                self.assertEqual(len(ops), 1)
                self.assertEqual((ops[0]["operationStatus"], ops[0]["errorCode"], ops[0]["percent"]), ("interrupted", "INTERRUPTED_BY_RESTART", None))
            finally:
                qb_rec.close()

    def test_idle_io_hardening_legacy_detection_and_motrix_settings_preservation(self) -> None:
        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            daemon_json, ip_fwd, nat_state = root / "daemon.json", root / "ip_forward", root / "nat.json"
            daemon_json.write_text('{"iptables": false}', encoding="utf-8")
            ip_fwd.write_text("1\n", encoding="utf-8")

            containers: dict[str, dict[str, Any]] = {
                "xiaomi-hub-qbittorrent": {
                    "State": {"Running": True, "Status": "running"},
                    "Config": {"Image": "lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474", "Labels": {MANAGED_CONTAINER_LABEL_KEY: "true", MANAGED_PROVIDER_LABEL_KEY: "qbittorrent"}},
                    "HostConfig": {"Tmpfs": {}},
                },
                "xiaomi-hub-motrix": {
                    "State": {"Running": True, "Status": "running"},
                    "Config": {"Image": "ghcr.io/agalwood/motrix-server:2.0.0-beta.40", "Labels": {MANAGED_CONTAINER_LABEL_KEY: "true", MANAGED_PROVIDER_LABEL_KEY: "motrix"}},
                    "HostConfig": {"Tmpfs": {"/tmp": "rw,noexec,nosuid,size=64m"}},
                },
            }
            cmd_log: list[list[str]] = []

            def fake_cmd(argv: list[str], _t: float = 10.0) -> tuple[int, str, str]:
                cmd_log.append(list(argv))
                if argv[0] == "/data/docker/docker":
                    sub = argv[1]
                    if sub == "version":
                        return 0, "20.10.17\n", ""
                    reply = _fake_container_command(argv, containers)
                    if reply is not None:
                        return reply
                return 0, "", ""

            qb_cfg, mx_cfg = root / "qb-cfg", root / "mx-cfg"
            (qb_cfg / "qBittorrent").mkdir(parents=True)
            (qb_cfg / "qBittorrent" / "qBittorrent.conf").write_text(
                "[BitTorrent]\nSession\\DefaultSavePath=/nas-data/\nSession\\Port=7309\n\n[LegalNotice]\nAccepted=true\n\n[Preferences]\nDownloads\\SavePath=/nas-data/\n",
                encoding="utf-8",
            )
            mx_cfg.mkdir(parents=True)
            original_mx_settings = {
                "version": 13,
                "engine": {"rpcSecret": "keep-secret", "listenPort": 6881, "sessionSaveInterval": 15, "sqlite3Persistence": True},
                "app": {"defaultSaveDir": "/downloads", "theme": "system"},
                "bridge": {"instanceId": "inst-keep"},
            }
            (mx_cfg / "settings.json").write_text(json.dumps(original_mx_settings), encoding="utf-8")

            qb = self._make_backend(provider_id="qbittorrent", state_dir=root / "qb-st", pool_mount=pool_mount, owner_id="u10001", driver=StubDownloadDriver(), engine_config_dir=qb_cfg, data_partition_probe_path=root, nat_state_file=nat_state, docker_daemon_json=daemon_json, ip_forward_file=ip_fwd, cmd_runner=fake_cmd, disk_usage_fn=lambda _p: DiskUsage(4 * 1024**3, 0, 2 * 1024**3))
            mx = self._make_backend(provider_id="motrix", state_dir=root / "mx-st", pool_mount=pool_mount, owner_id="u10001", driver=StubDownloadDriver(), engine_config_dir=mx_cfg, data_partition_probe_path=root, nat_state_file=nat_state, docker_daemon_json=daemon_json, ip_forward_file=ip_fwd, cmd_runner=fake_cmd, disk_usage_fn=lambda _p: DiskUsage(4 * 1024**3, 0, 2 * 1024**3))
            try:
                # Read-only status detects legacy containers without stopping/recreating them
                cmd_log.clear()
                qb_idle = qb.get_managed_engine_status()["managedEngine"]["idleIoHardening"]
                mx_idle = mx.get_managed_engine_status()["managedEngine"]["idleIoHardening"]
                self.assertEqual((qb_idle["applied"], qb_idle["needsRedeploy"], qb_idle["configSynced"], qb_idle["containerHardened"]), (False, True, False, False))
                self.assertEqual((mx_idle["applied"], mx_idle["needsRedeploy"], mx_idle["configSynced"], mx_idle["containerHardened"]), (False, True, False, False))
                self.assertFalse(any(c[1] in ("stop", "rm", "run") for c in cmd_log if c[0] == "/data/docker/docker"))

                with mock.patch.object(dl_mod, "resolve_data_owner_ids", return_value=(10002, 10001)):
                    # Corrupt settings.json aborts safely and restarts running Motrix container
                    (mx_cfg / "settings.json").write_text("{broken", encoding="utf-8")
                    cmd_log.clear()
                    with self.assertRaises(SecurityBoundaryError) as bad_mx:
                        mx.deploy_managed_engine()
                    self.assertEqual(bad_mx.exception.code, "CORRUPTED_ENGINE_CONFIG")
                    self.assertEqual([c[1] for c in cmd_log if c[0] == "/data/docker/docker" and c[1] in ("stop", "rm", "run", "start")], ["stop", "start"])
                    self.assertTrue(containers["xiaomi-hub-motrix"]["State"]["Running"])

                    # Valid redeploy updates only sessionSaveInterval=3600 and preserves all other Motrix fields
                    (mx_cfg / "settings.json").write_text(json.dumps(original_mx_settings), encoding="utf-8")
                    self.assertTrue(mx.deploy_managed_engine()["ok"])
                    mx_after = json.loads((mx_cfg / "settings.json").read_text(encoding="utf-8"))
                    self.assertEqual(mx_after["engine"]["sessionSaveInterval"], 3600)
                    self.assertEqual(mx_after["engine"]["rpcSecret"], "keep-secret")
                    self.assertEqual(mx_after["engine"]["listenPort"], 6881)
                    self.assertEqual(mx_after["app"]["defaultSaveDir"], "/downloads")
                    self.assertEqual(mx_after["bridge"]["instanceId"], "inst-keep")
                    self.assertTrue(mx.get_managed_engine_status()["managedEngine"]["idleIoHardening"]["applied"])

                    # Redeploy qBittorrent preserves existing Session\Port while applying idle paths & disabling stats interval
                    self.assertTrue(qb.deploy_managed_engine()["ok"])
                    qb_after = (qb_cfg / "qBittorrent" / "qBittorrent.conf").read_text(encoding="utf-8")
                    self.assertIn("Session\\Port=7309", qb_after)
                    self.assertIn(f"Session\\DefaultSavePath={dl_mod.QB_IDLE_SAVE_PATH}", qb_after)
                    self.assertIn("Session\\SaveStatisticsInterval=0", qb_after)
                    self.assertIn(f"Downloads\\SavePath={dl_mod.QB_IDLE_SAVE_PATH}", qb_after)
                    self.assertTrue(qb.get_managed_engine_status()["managedEngine"]["idleIoHardening"]["applied"])
            finally:
                qb.close()
                mx.close()

    def test_backend_notification_reporter_lifecycle_and_restart(self) -> None:
        center = NotificationCenter()
        srv = InternalNotificationServer(("127.0.0.1", 0), center)
        srv.start()
        self.addCleanup(srv.stop)
        port = srv.server_port

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "qb-state"
            state_dir.mkdir(parents=True)
            atomic_write_private_json(
                state_dir / "operations-state.json",
                {
                    "version": 1,
                    "operations": [
                        {
                            "operationId": "dl-op-old-done",
                            "kind": "engine_deploy",
                            "target": "old:1",
                            "title": "部署受管 qBittorrent 引擎",
                            "operationStatus": "succeeded",
                            "stage": "已完成",
                            "progressMode": "determinate",
                            "percent": 100.0,
                            "startedAtMs": 1000,
                            "updatedAtMs": 2000,
                            "finishedAtMs": 2000,
                        },
                        {
                            "operationId": "dl-op-interrupted",
                            "kind": "engine_deploy",
                            "target": "new:1",
                            "title": "部署受管 qBittorrent 引擎",
                            "operationStatus": "running",
                            "stage": "拉取镜像",
                            "progressMode": "indeterminate",
                            "startedAtMs": 3000,
                            "updatedAtMs": 3500,
                        },
                    ],
                },
                mode=0o600,
            )
            rep = HubNotificationReporter(
                "qbittorrent",
                "qBittorrent",
                tcp_address=("127.0.0.1", port),
                progress_min_interval_sec=0.0,
            )
            qb = self._make_backend(
                provider_id="qbittorrent",
                state_dir=state_dir,
                pool_mount=pool_mount,
                driver=StubDownloadDriver(),
                notification_reporter=rep,
                require_pool_ready=False,
            )

            self.assertTrue(rep.flush(timeout=2.0))
            boot = {i["id"]: i for i in center.list_visible()}
            self.assertNotIn("qbittorrent:op:dl-op-old-done", boot)
            self.assertEqual(boot["qbittorrent:op:dl-op-interrupted"]["status"], "interrupted")

            op_id, _ = qb._create_engine_operation(kind="engine_deploy", target="img:latest")
            self.assertTrue(rep.flush(timeout=2.0))
            qb._update_engine_operation_progress(op_id, stage="下载镜像", progress_mode="determinate", percent=60, detail="60%")
            self.assertTrue(rep.flush(timeout=2.0))
            mid = {i["id"]: i for i in center.list_visible()}
            self.assertEqual(mid[f"qbittorrent:op:{op_id}"]["percent"], 60.0)
            qb._finish_engine_operation_success(op_id, {"ok": True})
            self.assertTrue(rep.flush(timeout=2.0))
            done = {i["id"]: i for i in center.list_visible()}
            self.assertEqual(done[f"qbittorrent:op:{op_id}"]["status"], "succeeded")

            fail_op_id, _ = qb._create_engine_operation(kind="engine_deploy", target="bad:img")
            qb._finish_engine_operation_error(fail_op_id, SecurityBoundaryError("PULL_FAILED", "部署失败", 502))
            self.assertTrue(rep.flush(timeout=2.0))
            failed = {i["id"]: i for i in center.list_visible()}
            self.assertEqual(failed[f"qbittorrent:op:{fail_op_id}"]["status"], "failed")

    def test_fixture_isolates_notification_socket_and_close_reaps_backend_threads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            with mock.patch("hub.notification_reporter._send_http_post", return_value=(False, None)) as send_spy:
                isolated = self._make_backend(
                    provider_id="qbittorrent",
                    state_dir=root / "iso-st",
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    driver=StubDownloadDriver(),
                    start_reconciler=True,
                    reconcile_poll_sec=0.05,
                )
                try:
                    op_id, _ = isolated._create_engine_operation(kind="engine_deploy", target="img:iso")
                    isolated._finish_engine_operation_success(op_id, {"ok": True})
                    self.assertIsNone(isolated._notifier._thread)
                    self.assertIsNotNone(isolated._reconciler_thread)
                    self.assertTrue(isolated._reconciler_thread.is_alive())
                finally:
                    isolated.close()
                send_spy.assert_not_called()
                self.assertFalse(isolated._reconciler_thread.is_alive())

                default_backend = DownloadBackend(
                    provider_id="motrix",
                    state_dir=root / "raw-st",
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    driver=StubDownloadDriver(),
                    start_reconciler=True,
                    reconcile_poll_sec=0.05,
                )
                try:
                    default_backend._create_engine_operation(kind="engine_deploy", target="img:raw")
                    self.assertIsNotNone(default_backend._notifier._thread)
                    self.assertTrue(default_backend._notifier._thread.is_alive())
                    self.assertIsNotNone(default_backend._reconciler_thread)
                    self.assertTrue(default_backend._reconciler_thread.is_alive())
                finally:
                    default_backend.close()
                self.assertFalse(default_backend._notifier._thread.is_alive())
                self.assertFalse(default_backend._reconciler_thread.is_alive())


if __name__ == "__main__":
    unittest.main()
