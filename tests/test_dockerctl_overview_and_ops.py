"""Tests for Docker overview caching, singleflight, and async operations."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from hub.security import atomic_write_private_json
from tests._helpers import start_test_server

import copy
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import ExitStack, nullcontext
from pathlib import Path
from typing import Any
from unittest import mock

from adapters.dockerctl.runtime.xmhub_dockerctl import (
    DockerCtlBackend,
    DockerCtlHTTPServer,
    cli_errors,
    compose_audit,
    compose_deploy,
    compose_engine,
    compose_installer,
    compose_parser,
    compose_paths,
    http_server,
    operations,
)
from adapters.dockerctl.runtime.xmhub_dockerctl.cli_errors import (
    HostPrivilegeConfirmationRequired,
    HostPrivilegeStore,
    _sanitized_docker_subprocess_env,
    is_protected_container_name,
)
from adapters.dockerctl.runtime.xmhub_dockerctl.compose_audit import (
    audit_and_rewrite_compose_yaml,
)
from adapters.dockerctl.runtime.xmhub_dockerctl.compose_installer import (
    DEFAULT_COMPOSE_ARM64_SHA256,
    DEFAULT_COMPOSE_ARM64_URL,
    _is_trusted_host_compose_binary,
    normalize_optional_sha256,
    validate_compose_download_url,
    verify_elf64_aarch64_binary,
)
from adapters.dockerctl.runtime.xmhub_dockerctl.compose_parser import (
    parse_compose_document,
)
from adapters.dockerctl.runtime.xmhub_dockerctl.images import (
    _parse_iso_timestamp_ms,
)
from adapters.dockerctl.runtime.xmhub_dockerctl.upgrade_engine import (
    ContainerUpgradeConfirmationRequired,
    DockerEngineApiError,
    DockerEngineClient,
    build_recreate_spec,
    compute_healthcheck_timeout_sec,
)
from hub.notification_reporter import HubNotificationReporter
from hub.operations import (
    DockerPullProgressParser,
    OperationConflictError,
    save_operation_state_snapshot,
)
from hub.security import DataPoolSandbox, SecurityBoundaryError
from tests.helpers.dockerctl_fixtures import (
    DockerCtlTestMixin,
    _approve_host_privilege,
    _bootstrap_http_tokens,
    _host_privilege_cli,
    _http_get_json,
    _http_post_json,
)


class DockerCtlOverviewAndOpsTest(DockerCtlTestMixin, unittest.TestCase):
    def test_async_compose_operations_pull_singleflight_and_overview_lite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            cmp_entered, cmp_release = threading.Event(), threading.Event()
            pull_entered, pull_release = threading.Event(), threading.Event()
            pull_workers: list[threading.Thread] = []
            cmp_mode, pull_mode = ["slow_fail"], ["slow_ok"]
            clock = mock.Mock(return_value=1_800_000_000)
            interrupted_id = "dk-op-001122334455"
            save_operation_state_snapshot(root / "op-st" / "operations-state.json", [{
                "operationId": interrupted_id, "kind": "pull_image", "status": "interrupted", "finishedAtMs": 1,
            }])

            def op_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if "-f" in argv and "up" in argv:
                    if cmp_mode[0] in ("slow_fail", "slow_ok"):
                        cmp_entered.set(); cmp_release.wait(timeout=5.0)
                        if cmp_mode[0] == "slow_fail":
                            return 1, "", "Bind for 0.0.0.0:8080 failed: port is already allocated"
                    return 0, "", ""
                if len(argv) > 1 and argv[1] == "pull":
                    if pull_mode[0] == "slow_ok":
                        pull_workers.append(threading.current_thread())
                        pull_entered.set(); pull_release.wait(timeout=5.0)
                    return 0, "", ""
                if len(argv) > 1 and argv[1] == "images":
                    return 0, json.dumps({"ID": "sha256:" + "9" * 64, "Repository": "alpine", "Tag": "3.20", "Size": "7MB", "CreatedAt": "2026-11-01 00:00:00 +0000 UTC"}) + "\n", ""
                return 0, "", ""

            dk_op = self._make_backend(state_dir=root / "op-st", compose_dir=root / "op-cmp", pool_mount=pool_mount, owner_id="u10001", cmd_runner=op_runner, wall_clock=clock, http_long_op_wait_sec=0.05, native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose")
            ui_dir = root / "op-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
            srv = DockerCtlHTTPServer(("127.0.0.1", 0), backend=dk_op, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
            start_test_server(srv)
            try:
                toks = _bootstrap_http_tokens(srv.server_address[1])
                get_h = {"X-Dockerctl-Session": toks["sess"]}
                post_h = {**get_h, "X-CSRF-Token": toks["csrf"]}

                with self.subTest("async_slow_fail_nonblocking_overview_and_poll"):
                    st_a, acc = _http_post_json(f"{toks['base']}/api/compose/up", {"stackName": "slow-fail", "yaml": "name: slow-fail\nservices:\n  app:\n    image: alpine:3.20\n"}, post_h)
                    self.assertEqual((st_a, acc["operationStatus"]), (202, "running"))
                    self.assertTrue(cmp_entered.wait(timeout=2.0))
                    clock.return_value += 301
                    t0 = time.monotonic()
                    with urllib.request.urlopen(urllib.request.Request(f"{toks['base']}/api/overview", headers=get_h), timeout=2) as r_ov:
                        ov_mid = json.loads(r_ov.read().decode("utf-8"))
                    self.assertLess(time.monotonic() - t0, 1.0)
                    self.assertEqual([op["operationId"] for op in ov_mid["operations"]], [acc["operationId"], interrupted_id])
                    self.assertEqual([u["name"] for u in ov_mid["unconfirmedComposeDeployments"]], ["slow-fail"])
                    cmp_release.set()
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        with urllib.request.urlopen(urllib.request.Request(f"{toks['base']}/api/operations?id={acc['operationId']}", headers=get_h), timeout=2) as rp:
                            op_res = json.loads(rp.read().decode("utf-8"))
                        if op_res["operationStatus"] != "running":
                            break
                        time.sleep(0.02)
                    self.assertEqual((op_res["operationStatus"], op_res["errorCode"]), ("failed", "PORT_CONFLICT"))

                with self.subTest("pull_singleflight_429_and_lightweight_overview_operations"):
                    st_p, _p_acc = _http_post_json(f"{toks['base']}/api/images/pull", {"image": "alpine:3.20"}, post_h)
                    self.assertEqual(st_p, 202)
                    self.assertTrue(pull_entered.wait(timeout=2.0))
                    with self.assertRaises(SecurityBoundaryError) as ctx_pull:
                        dk_op.pull_image(image_ref="jellyfin/jellyfin:10.9.11")
                    self.assertEqual(ctx_pull.exception.code, "PULL_IN_PROGRESS")
                    pull_release.set()
                    pull_workers[0].join(timeout=5)
                    self.assertFalse(pull_workers[0].is_alive())

                    dk_op.http_long_op_wait_sec = 5.0
                    cmp_mode[0] = "fast"
                    with mock.patch.object(compose_deploy, "audit_and_rewrite_compose_yaml", wraps=compose_audit.audit_and_rewrite_compose_yaml) as spy:
                        st_f, f_doc = _http_post_json(f"{toks['base']}/api/compose/up", {"stackName": "lite", "yaml": "name: lite\nservices:\n  app:\n    image: alpine:3.20\n    volumes:\n      - /nas/pool0/u10001/data/Apps/lite:/data\n"}, post_h)
                    self.assertEqual((st_f, spy.call_count, f_doc["stackName"]), (200, 1, "lite"))
                    def read_operations(endpoint: str) -> list[dict]:
                        request = urllib.request.Request(f"{toks['base']}/api/{endpoint}", headers=get_h)
                        with urllib.request.urlopen(request, timeout=2) as response:
                            return json.load(response)["operations"]

                    history = read_operations("operations")
                    clock.return_value += 300
                    self.assertEqual(read_operations("overview"), history)
                    for item in history:
                        self.assertNotIn("result", item)
                        self.assertNotIn("images", item)
                    clock.return_value += 1
                    self.assertEqual([op["operationId"] for op in read_operations("overview")], [interrupted_id])
                    self.assertEqual(read_operations("operations"), history)
            finally:
                cmp_release.set(); pull_release.set(); srv.shutdown(); srv.server_close()

    def test_operation_progress_parser_compose_download_conflict_and_restart_recovery(self) -> None:
        with self.subTest("docker_pull_progress_parser_non_tty_and_byte_streams"):
            non_tty = DockerPullProgressParser()
            assert non_tty.feed_text("latest: Pulling from library/alpine\n", stream="stdout") is None
            s_init = non_tty.feed_text("aaa111: Pulling fs layer\nbbb222: Pulling fs ", stream="stdout")
            assert s_init is not None
            self.assertEqual((s_init["progressMode"], s_init["percent"]), ("indeterminate", None))
            self.assertIn("0/1 层", s_init["detail"])

            s_dl = non_tty.feed_text("layer\naaa111: Verifying Checksum\naaa111: Download complete\n", stream="stdout")
            assert s_dl is not None
            self.assertEqual((s_dl["progressMode"], s_dl["percent"], s_dl["stage"]), ("indeterminate", None, "校验并解压镜像层"))
            self.assertIn("0/2 层", s_dl["detail"])
            self.assertIn("已下载待解压", s_dl["detail"])

            s_one = non_tty.feed_text("aaa111: Pull complete\n", stream="stdout")
            assert s_one is not None
            self.assertEqual((s_one["progressMode"], s_one["percent"], s_one["detail"]), ("determinate", 49.5, "已完成 1/2 层"))

            self.assertIsNone(non_tty.feed_text("bbb222: Pull comp", stream="stdout"))
            self.assertIsNone(non_tty.feed_text("lete", stream="stdout"))
            flushed = non_tty.flush()
            assert flushed is not None
            self.assertEqual((flushed["progressMode"], flushed["percent"], flushed["detail"]), ("determinate", 99.0, "已完成 2/2 层"))

            byte_parser = DockerPullProgressParser()
            s1 = byte_parser.feed_text("aaa111: Downloading [==> ] 25MB/50MB\r\nbbb222: Pulling fs layer\n", stream="stdout")
            assert s1 is not None
            self.assertEqual((s1["progressMode"], s1["stage"]), ("determinate", "下载镜像层"))
            self.assertGreater(float(s1["percent"]), 0.0)
            self.assertIn("0/2 层 ·", s1["detail"])
            self.assertIn("/", s1["detail"])
            s2 = byte_parser.feed_text("aaa111: Pull complete\nbbb222: Extracting [===> ] 5MB/10MB\n", stream="stdout")
            assert s2 is not None
            self.assertEqual(s2["stage"], "下载并解压镜像层")
            self.assertIn("1/2 层 ·", s2["detail"])
            byte_flushed = byte_parser.feed_text("bbb222: Pull complete\n", stream="stdout")
            assert byte_flushed is not None
            self.assertEqual(byte_flushed["percent"], 99.0)
            self.assertIn("2/2 层 ·", byte_flushed["detail"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            st_dir = root / "dk-state"
            cmp_dir = root / "dk-compose"

            with self.subTest("compose_download_progress_determinate_and_indeterminate"):
                class _FakeResp:
                    def __init__(self, chunks: list[bytes], cl: str | None) -> None:
                        self.status = 200
                        self._chunks = list(chunks)
                        self._cl = cl
                    def getheader(self, name: str) -> str | None:
                        return self._cl if name.lower() == "content-length" else None
                    def read(self, _n: int = -1) -> bytes:
                        return self._chunks.pop(0) if self._chunks else b""
                    def close(self) -> None:
                        pass

                current_resp: list[Any] = [_FakeResp([b"abcde", b"fghij"], "10")]

                class _FakeHttpsConn:
                    def __init__(self, *_a: Any, **_k: Any) -> None:
                        pass
                    def request(self, *_a: Any, **_k: Any) -> None:
                        pass
                    def getresponse(self) -> Any:
                        return current_resp[0]
                    def close(self) -> None:
                        pass

                ticks_det: list[tuple[int, int | None]] = []
                ticks_indet: list[tuple[int, int | None]] = []
                with (
                    mock.patch.object(compose_installer.http.client, "HTTPSConnection", _FakeHttpsConn),
                    mock.patch.object(compose_installer.ssl, "create_default_context", return_value=object()),
                    mock.patch.object(
                        compose_installer,
                        "validate_compose_download_url",
                        return_value=("https://93.184.216.34/bin", "93.184.216.34", 443, "/bin", [("93.184.216.34", 443)]),
                    ),
                ):
                    sha_d, n_d, _ = compose_installer.download_compose_binary_to_file(
                        "https://93.184.216.34/bin",
                        root / "tmp-det",
                        progress_cb=lambda done, tot: ticks_det.append((done, tot)),
                    )
                    current_resp[0] = _FakeResp([b"hello world"], None)
                    _, n_i, _ = compose_installer.download_compose_binary_to_file(
                        "https://93.184.216.34/bin",
                        root / "tmp-indet",
                        progress_cb=lambda done, tot: ticks_indet.append((done, tot)),
                    )
                self.assertEqual((n_d, ticks_det[-1]), (10, (10, 10)))
                self.assertEqual(sha_d, hashlib.sha256(b"abcdefghij").hexdigest())
                self.assertEqual((n_i, ticks_indet[-1]), (11, (11, None)))

            release_elf = b"\x7fELF" + bytes([2, 1, 1]) + b"\x00" * 11 + (183).to_bytes(2, "little") + b"\x00" * 64
            release_sha = hashlib.sha256(release_elf).hexdigest()
            with (
                self.subTest("conflict_returns_429_activeOperation_and_no_disk_writes_on_ticks"),
                mock.patch.object(compose_engine, "select_compose_download_sources", return_value=[DEFAULT_COMPOSE_ARM64_URL]),
                mock.patch.object(compose_engine, "DEFAULT_COMPOSE_ARM64_SHA256", release_sha),
            ):
                pull_entered = threading.Event()
                pull_release = threading.Event()
                dl_entered = threading.Event()
                dl_release = threading.Event()

                def runner(argv: list[str], _t: float) -> tuple[int, str, str]:
                    if len(argv) >= 2 and argv[1] == "pull":
                        pull_entered.set()
                        pull_release.wait(timeout=5.0)
                        return 0, "deadbeef: Pulling fs layer\ndeadbeef: Downloading 10MB/10MB\ndeadbeef: Pull complete\n", ""
                    if argv[1:] == ["version"]:
                        return 0, "Docker Compose version v2.40.3\n", ""
                    return 0, "", ""

                def fake_compose_dl(_u: str, dest: Path, _m: int) -> tuple[str, int, str]:
                    dl_entered.set()
                    dl_release.wait(timeout=5.0)
                    dest.write_bytes(release_elf)
                    return release_sha, len(release_elf), "https://example.com/compose"

                dk = self._make_backend(
                    state_dir=st_dir,
                    compose_dir=cmp_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    cmd_runner=runner,
                    http_long_op_wait_sec=0.05,
                    compose_downloader=fake_compose_dl,
                    trusted_compose_sha256s={release_sha},
                )
                with mock.patch.object(
                    operations,
                    "save_operation_state_snapshot",
                    wraps=save_operation_state_snapshot,
                ) as save_spy:
                    op_id, _ev = dk._create_operation(kind="pull_image", target="alpine:3.20")
                    self.assertEqual(save_spy.call_count, 1)
                    for i in range(15):
                        dk._update_operation_progress(op_id, stage="下载镜像层", progress_mode="determinate", percent=float(i * 5), detail="tick")
                    self.assertEqual(save_spy.call_count, 1)
                    dk._finish_operation_success(op_id, {"ok": True})
                    self.assertEqual(save_spy.call_count, 2)

                ui_dir = root / "dk-ui"
                ui_dir.mkdir(parents=True)
                (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
                srv = DockerCtlHTTPServer(("127.0.0.1", 0), backend=dk, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
                start_test_server(srv)
                try:
                    toks = _bootstrap_http_tokens(srv.server_address[1])
                    post_h = {"X-Dockerctl-Session": toks["sess"], "X-CSRF-Token": toks["csrf"]}
                    st1, b1 = _http_post_json(f"{toks['base']}/api/images/pull", {"image": "alpine:3.20"}, post_h)
                    self.assertEqual(st1, 202)
                    self.assertTrue(pull_entered.wait(timeout=2.0))
                    with mock.patch.object(
                        operations,
                        "save_operation_state_snapshot",
                        wraps=save_operation_state_snapshot,
                    ) as conflict_save_spy:
                        st2, b2 = _http_post_json(f"{toks['base']}/api/images/pull", {"image": "nginx:alpine", "waitTimeoutSec": 0.2}, post_h)
                        st2_up, b2_up = _http_post_json(
                            f"{toks['base']}/api/compose/up",
                            {"stackName": "blocked-stack", "yaml": "name: blocked-stack\nservices:\n  app:\n    image: alpine:3.20\n    volumes:\n      - /nas/pool0/u10001/data/Apps/blocked:/data\n", "waitTimeoutSec": 0.05},
                            post_h,
                        )
                        self.assertEqual(conflict_save_spy.call_count, 0)
                    self.assertEqual((st2, b2["errorCode"], b2["activeOperation"]["operationId"]), (429, "PULL_IN_PROGRESS", b1["operationId"]))
                    self.assertEqual((st2_up, b2_up["errorCode"], b2_up["activeOperation"]["operationId"]), (429, "PULL_IN_PROGRESS", b1["operationId"]))
                    self.assertFalse(any(o.get("target") in ("nginx:alpine", "blocked-stack") for o in dk.list_operations()))
                    pull_release.set()

                    st_c1, bc1 = _http_post_json(f"{toks['base']}/api/compose/engine/install", {"sourceMode": "official", "waitTimeoutSec": 0.05}, post_h)
                    self.assertEqual(st_c1, 202)
                    self.assertTrue(dl_entered.wait(timeout=2.0))
                    with mock.patch.object(
                        operations,
                        "save_operation_state_snapshot",
                        wraps=save_operation_state_snapshot,
                    ) as cmp_conflict_spy:
                        st_c2, bc2 = _http_post_json(f"{toks['base']}/api/compose/engine/install", {"sourceMode": "official", "waitTimeoutSec": 0.05}, post_h)
                        self.assertEqual(cmp_conflict_spy.call_count, 0)
                    self.assertEqual((st_c2, bc2["errorCode"], bc2["activeOperation"]["operationId"]), (429, "COMPOSE_ENGINE_BUSY", bc1["operationId"]))
                    self.assertFalse(any(o.get("kind") == "compose_engine_install" and o.get("operationStatus") == "failed" for o in dk.list_operations()))
                    dl_release.set()
                finally:
                    pull_release.set()
                    dl_release.set()
                    srv.shutdown()
                    srv.server_close()

            with self.subTest("startup_reconciliation_marks_running_as_interrupted"):
                rec_dir = root / "dk-reconcile"
                rec_dir.mkdir(parents=True)
                atomic_write_private_json(
                    rec_dir / "operations-state.json",
                    {
                        "version": 1,
                        "operations": [
                            {
                                "operationId": "dk-op-abcdef123456",
                                "kind": "pull_image",
                                "target": "alpine:3.20",
                                "operationStatus": "running",
                                "stage": "下载镜像层",
                                "progressMode": "determinate",
                                "percent": 54.0,
                                "startedAtMs": 1000,
                                "updatedAtMs": 2000,
                            }
                        ],
                    },
                    mode=0o600,
                )
                dk_rec = self._make_backend(state_dir=rec_dir, compose_dir=root / "cmp-rec", pool_mount=pool_mount, owner_id="u10001", cmd_runner=lambda _a, _t: (0, "", ""))
                ops_rec = dk_rec.list_operations()
                self.assertEqual(len(ops_rec), 1)
                self.assertEqual((ops_rec[0]["operationStatus"], ops_rec[0]["errorCode"], ops_rec[0]["percent"]), ("interrupted", "INTERRUPTED_BY_RESTART", None))

            with self.subTest("strip_docker_io_prefix_segment_matching"):
                cases = {
                    "docker.io/library/nginx": "nginx",
                    "docker.io/user/app": "user/app",
                    "docker.io/library": "library",
                    "library/nginx": "nginx",
                    "library/a/b": "library/a/b",
                    "ghcr.io/org/img": "ghcr.io/org/img",
                    "evil-docker.io/library/nginx": "evil-docker.io/library/nginx",
                    "nginx": "nginx",
                }
                for raw_repo, expected in cases.items():
                    self.assertEqual(cli_errors._strip_docker_io_prefix(raw_repo), expected)

    def test_overview_dedupes_container_inspect_and_pending_upgrades_without_engine_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            orig_id = "1" * 64
            new_id = "2" * 64
            miot_id = "9" * 64
            net_id = "a" * 64
            ps_rows = [
                {"ID": miot_id, "Names": "/miot_central", "Image": "registry.mi.com/miot:1.0", "State": "running", "Status": "Up 5d", "Ports": "host"},
                {"ID": orig_id, "Names": "web-upgrade-bak-123456", "Image": "nginx:1.25", "State": "exited", "Status": "Exited (0)", "Ports": ""},
                {"ID": new_id, "Names": "web", "Image": "nginx:1.27", "State": "running", "Status": "Up 1m", "Ports": "0.0.0.0:8080->80/tcp"},
            ]
            recorded: list[list[str]] = []
            rec_lock = threading.Lock()

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                args = argv[1:]
                with rec_lock:
                    recorded.append(args)
                if args[0] == "ps":
                    return 0, "\n".join(json.dumps(r) for r in ps_rows) + "\n", ""
                if args[0] == "stats":
                    return 0, json.dumps({"Name": "web", "CPUPerc": "1.25%", "MemUsage": "32MiB / 3.7GiB"}) + "\n", ""
                if args[:2] == ["container", "inspect"]:
                    details = [
                        {
                            "id": miot_id,
                            "restartPolicy": "always",
                            "labels": {},
                            "image": "sha256:miotimg",
                            "mounts": [{"Type": "volume", "Name": "miot_vol"}],
                            "networks": {"miot_net": {"NetworkID": net_id}},
                            "state": {"Running": True, "Status": "running"},
                        },
                        {
                            "id": orig_id,
                            "restartPolicy": "unless-stopped",
                            "labels": {},
                            "image": "sha256:oldimg",
                            "mounts": [{"Type": "volume", "Name": "web_data"}],
                            "networks": {"bridge": {"NetworkID": "b" * 64}},
                            "state": {"Running": False, "Status": "exited"},
                        },
                        {
                            "id": new_id,
                            "restartPolicy": "unless-stopped",
                            "labels": {"com.docker.compose.project": "web-stack"},
                            "image": "sha256:newimg",
                            "mounts": [{"Type": "volume", "Name": "web_data"}],
                            "networks": {"bridge": {"NetworkID": "b" * 64}},
                            "state": {"Running": True, "Status": "running"},
                        },
                    ]
                    return 0, "\n".join(json.dumps(d) for d in details) + "\n", ""
                if args[0] == "images":
                    return 0, json.dumps({"ID": "sha256:newimg", "Repository": "nginx", "Tag": "1.27", "Size": "40MB", "CreatedAt": "2026-01-01 00:00:00 +0000 UTC"}) + "\n", ""
                if args[:2] == ["volume", "ls"]:
                    return 0, "miot_vol\nweb_data\n", ""
                if args[:2] == ["volume", "inspect"]:
                    return 0, json.dumps([
                        {"Name": "miot_vol", "Driver": "local", "Scope": "local"},
                        {"Name": "web_data", "Driver": "local", "Scope": "local"},
                    ]), ""
                if args[:2] == ["network", "ls"]:
                    return 0, f"{net_id}\n", ""
                if args[:2] == ["network", "inspect"]:
                    return 0, json.dumps([{"Id": net_id, "Name": "miot_net", "Driver": "bridge", "Scope": "local"}]), ""
                return 0, "", ""

            fake_engine = self._build_fake_engine({}, {})
            dk = self._make_backend(
                state_dir=root / "state",
                compose_dir=root / "compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                engine_client=fake_engine,
            )
            dk._save_container_upgrade_tx({
                "transactionId": "dk-upg-abcdef012345",
                "containerName": "web",
                "backupContainerName": "web-upgrade-bak-123456",
                "originalContainerId": orig_id,
                "newContainerId": new_id,
                "originalImage": "nginx:1.25",
                "targetImage": "nginx:1.27",
                "wasRunning": True,
                "stage": "verifying",
            })

            with mock.patch.object(fake_engine, "inspect_container", side_effect=AssertionError("must not call engine.inspect_container")):
                overview = dk.get_overview()

            container_inspects = [c for c in recorded if c[:2] == ["container", "inspect"] or c[0] == "inspect"]
            self.assertEqual(len(container_inspects), 1)
            self.assertEqual(container_inspects[0][:2], ["container", "inspect"])
            self.assertEqual(sum(c[0] == "ps" for c in recorded), 1)

            ctrs = {c["name"]: c for c in overview["containers"]}
            self.assertEqual((ctrs["miot_central"]["protectedSystem"], ctrs["miot_central"]["restartPolicy"]), (True, "always"))
            self.assertEqual((ctrs["web"]["composeProject"], ctrs["web"]["restartPolicy"], ctrs["web"]["cpuPercent"]), ("web-stack", "unless-stopped", 1.25))
            self.assertTrue(overview["images"][0]["inUse"])

            vols = {v["name"]: v for v in overview["volumes"]}
            self.assertTrue(vols["miot_vol"]["protected"])
            self.assertEqual(vols["web_data"]["containers"], ["web", "web-upgrade-bak-123456"])
            self.assertTrue(overview["networks"][0]["protected"])

            pending = overview["pendingContainerUpgrades"]
            self.assertEqual(len(pending), 1)
            self.assertEqual(
                (pending[0]["backupExists"], pending[0]["newContainerExists"], pending[0]["newContainerRunning"], pending[0]["newContainerState"], pending[0]["canRollback"], pending[0]["canFinalize"]),
                (True, True, True, "running", True, True),
            )

    def test_overview_singleflight_coalescing_mutation_invalidation_and_parallel_latency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            ps_started = threading.Event()
            ps_release = threading.Event()
            ps_calls = [0]
            vol_names = ["vol_a"]
            active_probes = [0]
            max_concurrent = [0]
            probe_lock = threading.Lock()
            delay_sec = 0.08
            gate_ps = [True]

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                args = argv[1:]
                if args[0] == "ps":
                    with probe_lock:
                        ps_calls[0] += 1
                    if gate_ps[0]:
                        ps_started.set()
                        ps_release.wait(timeout=5.0)
                    return 0, json.dumps({"ID": "a" * 64, "Names": "app1", "Image": "nginx:1.25", "State": "running", "Status": "Up", "Ports": ""}) + "\n", ""
                if args[0] in ("stats", "images") or args[:2] in (["container", "inspect"], ["volume", "ls"], ["network", "ls"]):
                    with probe_lock:
                        active_probes[0] += 1
                        if active_probes[0] > max_concurrent[0]:
                            max_concurrent[0] = active_probes[0]
                    try:
                        time.sleep(delay_sec)
                    finally:
                        with probe_lock:
                            active_probes[0] -= 1
                if args[0] == "stats":
                    return 0, json.dumps({"Name": "app1", "CPUPerc": "1.0%", "MemUsage": "16MiB / 3.7GiB"}) + "\n", ""
                if args[:2] == ["container", "inspect"]:
                    return 0, json.dumps({"id": "a" * 64, "restartPolicy": "always", "labels": {}, "image": "sha256:img1", "mounts": [], "networks": {}}) + "\n", ""
                if args[0] == "images":
                    return 0, json.dumps({"ID": "sha256:img1", "Repository": "nginx", "Tag": "1.25", "Size": "30MB", "CreatedAt": "2026-01-01 00:00:00 +0000 UTC"}) + "\n", ""
                if args[:2] == ["volume", "ls"]:
                    return 0, "\n".join(vol_names) + "\n", ""
                if args[:2] == ["volume", "inspect"]:
                    return 0, json.dumps([{"Name": n, "Driver": "local", "Scope": "local"} for n in vol_names]), ""
                if args[:2] == ["volume", "create"]:
                    vol_names.append(args[-1])
                    return 0, args[-1], ""
                if args[:2] == ["network", "ls"]:
                    return 0, "b" * 64 + "\n", ""
                if args[:2] == ["network", "inspect"]:
                    return 0, json.dumps([{"Id": "b" * 64, "Name": "bridge", "Driver": "bridge", "Scope": "local"}]), ""
                return 0, "", ""

            dk = self._make_backend(
                state_dir=root / "state",
                compose_dir=root / "compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                native_compose_plugin_finder=lambda: None,
                external_compose_which=lambda: None,
                overview_cache_ttl_sec=2.0,
            )

            # 1. Concurrent get_overview calls coalesce into a single backend probe pass.
            with ThreadPoolExecutor(max_workers=4) as caller_pool:
                futs = [caller_pool.submit(dk.get_overview) for _ in range(4)]
                try:
                    self.assertTrue(ps_started.wait(timeout=5.0))
                    time.sleep(0.03)
                finally:
                    ps_release.set()
                results = [f.result(timeout=5.0) for f in futs]

            self.assertEqual(ps_calls[0], 1)
            for res in results:
                self.assertEqual(res["volumes"][0]["name"], "vol_a")

            # 2. Immediate repeat within TTL hits cache without spawning subprocesses.
            cached_res = dk.get_overview()
            self.assertEqual(ps_calls[0], 1)
            self.assertEqual(cached_res["volumes"][0]["name"], "vol_a")

            # 3. Any mutation invalidates overview cache immediately so next read is fresh.
            gate_ps[0] = False
            dk.create_volume("vol_b")
            ps_before = ps_calls[0]
            t0 = time.monotonic()
            fresh = dk.get_overview()
            elapsed = time.monotonic() - t0
            self.assertEqual(ps_calls[0], ps_before + 1)
            self.assertEqual([v["name"] for v in fresh["volumes"]], ["vol_a", "vol_b"])

            # 4. Simulated latency benchmark: 5 slow branches (5 * 0.08s = 0.40s serial)
            # finish well under serial sum on the bounded 4-thread pool.
            self.assertGreaterEqual(max_concurrent[0], 2)
            self.assertLessEqual(max_concurrent[0], cli_errors.OVERVIEW_PROBE_WORKERS)
            self.assertLess(elapsed, delay_sec * 4.0)

    def test_overview_container_inspect_failure_does_not_retry_within_same_pass(self) -> None:
        cid = "c" * 64
        for case_name, has_volume, inspect_behavior, expected_code in (
            (
                "timeout_with_volume",
                True,
                lambda: (_ for _ in ()).throw(SecurityBoundaryError("PULL_TIMEOUT", "inspect timeout", 504)),
                "PULL_TIMEOUT",
            ),
            (
                "timeout_without_volume",
                False,
                lambda: (_ for _ in ()).throw(SecurityBoundaryError("COMMAND_TIMEOUT", "inspect timeout", 504)),
                None,
            ),
            (
                "nonzero_rc_with_volume",
                True,
                lambda: (1, "", "Cannot connect to the Docker daemon"),
                "DAEMON_UNAVAILABLE",
            ),
            (
                "invalid_json_with_volume",
                True,
                lambda: (0, "{not-valid-json\n", ""),
                "INVALID_DOCKER_INVENTORY",
            ),
        ):
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pool_mount = root / "pool0"
                (pool_mount / "u10001" / "data").mkdir(parents=True)
                inspect_calls: list[tuple[list[str], float]] = []

                def runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
                    args = argv[1:]
                    if args[:1] == ["ps"]:
                        return 0, json.dumps({"ID": cid, "Names": "app1", "Image": "nginx:1.25", "State": "running", "Status": "Up", "Ports": ""}) + "\n", ""
                    if args[:2] == ["container", "inspect"]:
                        inspect_calls.append((args, timeout))
                        return inspect_behavior()
                    if args[:2] == ["volume", "ls"]:
                        return 0, ("vol_a\n" if has_volume else ""), ""
                    if args[:2] == ["volume", "inspect"]:
                        return 0, json.dumps([{"Name": "vol_a", "Driver": "local", "Scope": "local"}]), ""
                    if args[:2] == ["network", "ls"]:
                        return 0, "", ""
                    return 0, "", ""

                dk = self._make_backend(
                    state_dir=root / "state",
                    compose_dir=root / "compose",
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    cmd_runner=runner,
                    native_compose_plugin_finder=lambda: None,
                    external_compose_which=lambda: None,
                    overview_cache_ttl_sec=0.0,
                )

                if expected_code is not None:
                    with self.assertRaises(SecurityBoundaryError) as ctx:
                        dk.get_overview()
                    self.assertEqual(ctx.exception.code, expected_code)
                else:
                    overview = dk.get_overview()
                    self.assertEqual(len(overview["containers"]), 1)
                    self.assertEqual(overview["containers"][0]["restartPolicy"], "no")
                    self.assertEqual(overview["volumes"], [])
                # Must execute container inspect at most once per cold overview refresh.
                self.assertEqual(len(inspect_calls), 1)

if __name__ == "__main__":
    unittest.main()
