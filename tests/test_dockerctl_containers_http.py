"""Tests for Docker containers, storage topology, logs, and notifications."""

from __future__ import annotations

import tracemalloc
from http import HTTPStatus
from adapters.dockerctl.runtime.xmhub_dockerctl.cli_errors import _default_cmd_runner
from hub.notifications import InternalNotificationServer, NotificationCenter
from hub.security import atomic_write_private_json
from tests._helpers import start_test_server
from tests.helpers.dockerctl_fixtures import _NO_PROXY_OPEN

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


class DockerCtlContainersHttpTest(DockerCtlTestMixin, unittest.TestCase):
    def test_storage_topology_http_lifecycle_and_container_ownership(self) -> None:
        core_volume = "7" * 64
        volumes = {name: {"Name": name, "Driver": "local", "Scope": "local", "Mountpoint": "/vol/" + name,
                          "CreatedAt": "2026-01-01T00:00:00Z", "Labels": {"app": "demo,a=b"}}
                   for name in (core_volume, "media")}
        networks = {str(i) * 64: {"Id": str(i) * 64, "Name": name, "Driver": "bridge", "Scope": "local"}
                    for i, name in enumerate(("bridge", "core-net", "media-net", "miot_internal"), start=1)}
        rows = [
            {"ID": "a" * 64, "Names": "/core-alias,/miot_central", "State": "running"},
            {"ID": "b" * 64, "Names": "player", "State": "exited"},
        ]
        calls: list[list[str]] = []

        def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            args = argv[1:]
            calls.append(args)
            if args[0] == "ps":
                return 0, "\n".join(map(json.dumps, rows)), ""
            if args[:2] == ["container", "inspect"]:
                detail = [
                    {"id": rows[0]["ID"], "mounts": [{"Type": "volume", "Name": core_volume}],
                     "networks": {"core-net": {"NetworkID": "2" * 64}}},
                    {"id": rows[1]["ID"], "mounts": [{"Type": "volume", "Name": "media"}],
                     "networks": {"media-net": {"NetworkID": ""}}},
                ]
                return 0, "\n".join(map(json.dumps, detail)), ""
            if args[0] not in ("volume", "network"):
                return 0, "", ""
            objects = volumes if args[0] == "volume" else networks
            if args[1] == "ls":
                refs = [v["Name"] for v in objects.values()] if "--format" in args else list(objects)
                return 0, "\n".join(refs), ""
            if args[1] == "inspect":
                return 0, json.dumps([objects[ref] for ref in args[3:]]), ""
            if args[1] == "create":
                if args[0] == "volume":
                    objects[args[-1]] = {"Name": args[-1], "Driver": "local"}
                    return 0, args[-1], ""
                nid = "e" * 64
                objects[nid] = {"Name": args[-1], "Id": nid, "Driver": "bridge", "Internal": "--internal" in args,
                                "IPAM": {"Config": [{"Subnet": args[args.index("--subnet") + 1],
                                                     "Gateway": args[args.index("--gateway") + 1]}]}}
                return 0, nid, ""
            self.assertEqual(args[1:3], ["rm", "--"])
            del objects[args[-1]]
            return 0, args[-1], ""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backend = self._make_backend(state_dir=root / "state", compose_dir=root / "compose", pool_mount=root, cmd_runner=runner)
            ui = root / "ui"
            ui.mkdir()
            (ui / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
            with DockerCtlHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=ui, trusted_proxy=True) as server:
                start_test_server(server)
                try:
                    tokens = _bootstrap_http_tokens(server.server_port)
                    base = tokens["base"]
                    headers = {"X-Dockerctl-Session": tokens["sess"], "X-CSRF-Token": tokens["csrf"]}

                    def get(path: str) -> dict[str, Any]:
                        with _NO_PROXY_OPEN(urllib.request.Request(base + "/api/" + path, headers=headers), timeout=5) as resp:
                            return json.load(resp)

                    def post(path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
                        return _http_post_json(base + "/api/" + path, body, headers)

                    overview = get("overview")
                    self.assertNotIn("presets", overview)
                    with self.assertRaises(urllib.error.HTTPError) as removed_catalog:
                        get("catalog")
                    with removed_catalog.exception as response:
                        self.assertEqual(response.status, HTTPStatus.NOT_FOUND)
                    self.assertEqual(sum(cmd[0] == "ps" for cmd in calls), 1)
                    self.assertEqual(overview["volumes"], get("volumes")["volumes"])
                    self.assertEqual(overview["networks"], get("networks")["networks"])
                    self.assertEqual(overview["volumes"][0], {
                        "name": core_volume, "driver": "local", "scope": "local", "mountpoint": "/vol/" + core_volume,
                        "createdAt": "2026-01-01T00:00:00Z", "labels": {"app": "demo,a=b"}, "inUse": True,
                        "protected": True, "protectedReason": "原厂容器 miot_central 使用此卷", "containers": ["core-alias"],
                    })
                    no_csrf, _ = _http_post_json(base + "/api/volumes/create", {"name": "scratch"},
                                                  {"X-Dockerctl-Session": headers["X-Dockerctl-Session"]})
                    self.assertEqual(no_csrf, 403)
                    for path, body, expected in (
                        ("volumes/create", {"name": "media"}, (409, "VOLUME_ALREADY_EXISTS")),
                        ("volumes/create", {"name": "--opt"}, (400, "INVALID_VOLUME_NAME")),
                        ("volumes/create", {"name": "foo", "opt": "bind"}, (400, "UNEXPECTED_FIELDS")),
                        ("volumes/remove", {"name": core_volume}, (403, "PROTECTED_VOLUME")),
                        ("volumes/remove", {"name": "media"}, (409, "VOLUME_IN_USE")),
                        ("networks/create", {"name": "media-net"}, (409, "NETWORK_ALREADY_EXISTS")),
                        ("networks/create", {"name": "host"}, (400, "INVALID_NETWORK_NAME")),
                        ("networks/create", {"name": "app", "driver": "macvlan"}, (400, "UNSUPPORTED_NETWORK_DRIVER")),
                        ("networks/create", {"name": "app", "subnet": "::/64"}, (400, "INVALID_NETWORK_SUBNET")),
                        ("networks/create", {"name": "app", "subnet": "10.0.0.0/24", "gateway": "10.0.2.1"}, (400, "INVALID_NETWORK_GATEWAY")),
                        ("networks/remove", {"name": "bridge"}, (403, "PROTECTED_NETWORK")),
                        ("networks/remove", {"id": "2" * 64}, (403, "PROTECTED_NETWORK")),
                        ("networks/remove", {"name": "miot_internal"}, (403, "PROTECTED_NETWORK")),
                        ("networks/remove", {"name": "media-net"}, (409, "NETWORK_IN_USE")),
                    ):
                        with self.subTest(path=path, body=body):
                            status, error = post(path, body)
                            self.assertEqual((status, error["errorCode"]), expected)
                            if status == 409 and expected[1].endswith("_IN_USE"):
                                self.assertIn("player", error["error"])
                    self.assertFalse(any(cmd[1:2] in (["rm"], ["create"]) for cmd in calls))

                    status, created = post("volumes/create", {"name": "scratch"})
                    self.assertEqual((status, created["volume"]["inUse"]), (200, False))
                    self.assertIn(["volume", "create", "--", "scratch"], calls)
                    self.assertIn(created["volume"], get("volumes")["volumes"])
                    self.assertEqual(post("volumes/remove", {"name": "scratch"}), (200, {"ok": True, "removed": "scratch", "volumes": overview["volumes"]}))
                    status, created = post("networks/create", {"name": "scratch", "subnet": "10.9.0.0/24", "gateway": "10.9.0.1", "internal": True})
                    net = created["network"]
                    self.assertEqual((status, net["gateway"], net["subnet"], net["internal"], net["protected"]),
                                     (200, "10.9.0.1", "10.9.0.0/24", True, False))
                    self.assertIn(net, get("networks")["networks"])
                    self.assertIn(["network", "create", "--driver", "bridge", "--subnet", "10.9.0.0/24",
                                   "--gateway", "10.9.0.1", "--internal", "--", "scratch"], calls)
                    self.assertEqual(post("networks/remove", {"id": net["id"]}), (200, {"ok": True, "removed": net["id"], "networks": overview["networks"]}))
                finally:
                    server.shutdown()

    def test_miot_central_protection_restart_confirmation_and_http_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            recorded_cmds: list[list[str]] = []

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                recorded_cmds.append(list(argv))
                verb = argv[1] if len(argv) > 1 else ""
                if verb == "ps":
                    rows = [
                        {
                            "ID": "99aa88bb77cc66dd",
                            "Names": "/sidecar,/miot_central",
                            "Image": "registry.mi.com/nas/miot-central:2.4.1",
                            "State": "running",
                            "Status": "Up 12 days",
                            "Ports": "host",
                        },
                        {
                            "ID": "1122334455667788",
                            "Names": "jellyfin-hw",
                            "Image": "jellyfin/jellyfin:10.9.11",
                            "State": "running",
                            "Status": "Up 2 days",
                            "Ports": "0.0.0.0:8096->8096/tcp",
                        },
                    ]
                    return 0, "\n".join(json.dumps(r) for r in rows) + "\n", ""
                if verb == "stats":
                    rows = [
                        {"Name": "miot_central", "CPUPerc": "0.85%", "MemUsage": "84MiB / 8GiB"},
                        {"Name": "jellyfin-hw", "CPUPerc": "3.20%", "MemUsage": "412MiB / 8GiB"},
                    ]
                    return 0, "\n".join(json.dumps(r) for r in rows) + "\n", ""
                if verb == "container" and len(argv) > 2 and argv[2] == "inspect":
                    return 0, "\n".join([
                        json.dumps({"id": "99aa88bb77cc66dd", "restartPolicy": "always", "labels": {}, "image": "", "mounts": [], "networks": {}}),
                        json.dumps({"id": "1122334455667788", "restartPolicy": "unless-stopped", "labels": {}, "image": "", "mounts": [], "networks": {}}),
                    ]) + "\n", ""
                if verb == "logs":
                    return 0, "Jellyfin server ready on 8096\n", ""
                return 0, "", ""

            dk = self._make_backend(
                state_dir=root / "dk-state",
                compose_dir=root / "dk-compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )
            overview = dk.get_overview()
            miot = next(c for c in overview["containers"] if c["protectedSystem"])
            self.assertEqual((miot["protectedSystem"], miot["restartPolicy"]), (True, "always"))

            with self.subTest("protected_stop_remove_and_restart_policy_blocked"):
                for bad_targets, act in (
                    (["miot_central"], "stop"),
                    (["/miot_central"], "remove"),
                    (["99aa88bb77cc"], "stop"),
                    (["112233445566", "99aa88bb77cc"], "remove"),
                ):
                    with self.assertRaises(SecurityBoundaryError) as ctx_prot:
                        dk.container_action(targets=bad_targets, action=act, confirm_protected_restart=True)
                    self.assertEqual(ctx_prot.exception.code, "PROTECTED_CONTAINER")
                for miot_ref in ("miot_central", "99aa88bb77cc", "99aa88bb77cc66dd", "99aa88"):
                    for pol in ("no", "on-failure", "unless-stopped"):
                        with self.assertRaises(SecurityBoundaryError) as ctx_pol:
                            dk.update_restart_policy(container_id=miot_ref, policy=pol)
                        self.assertEqual(ctx_pol.exception.code, "PROTECTED_CONTAINER")

            with self.subTest("confirm_protected_restart_gate_and_normal_container_actions"):
                for ref_list in (["miot_central"], ["/miot_central"], ["sidecar"], ["99aa88"], ["112233445566", "99aa88bb77cc"]):
                    recorded_cmds.clear()
                    with self.assertRaises(SecurityBoundaryError) as ctx_cf:
                        dk.container_action(targets=ref_list, action="restart")
                    self.assertEqual((ctx_cf.exception.code, ctx_cf.exception.status), ("PROTECTED_CONTAINER_CONFIRM_REQUIRED", int(HTTPStatus.CONFLICT)))
                    self.assertFalse(any(cmd[1] == "restart" for cmd in recorded_cmds))

                self.assertTrue(dk.container_action(targets=["jellyfin-hw"], action="restart")["ok"])
                self.assertTrue(dk.container_action(targets=["112233445566"], action="stop")["ok"])
                self.assertEqual(dk.update_restart_policy(container_id="112233445566", policy="no")["restartPolicy"], "no")

                recorded_cmds.clear()
                self.assertTrue(dk.container_action(targets=["miot_central"], action="restart", confirm_protected_restart=True)["ok"])
                self.assertTrue(any(cmd[:3] == ["/data/docker/docker", "restart", "miot_central"] for cmd in recorded_cmds))

            with self.subTest("http_health_and_container_action_gates"):
                ui_dir = root / "dk-ui"
                ui_dir.mkdir(parents=True)
                (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
                srv = DockerCtlHTTPServer(("127.0.0.1", 0), backend=dk, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
                start_test_server(srv)
                try:
                    toks = _bootstrap_http_tokens(srv.server_address[1])
                    with urllib.request.urlopen(f"{toks['base']}/api/health", timeout=5) as rh:
                        self.assertEqual(rh.status, 200)
                    hdrs = {"X-Dockerctl-Session": toks["sess"], "X-CSRF-Token": toks["csrf"]}
                    for payload, exp_st, exp_code in (
                        ({"id": "miot_central", "action": "stop"}, 403, "PROTECTED_CONTAINER"),
                        ({"id": "miot_central", "action": "restart"}, 409, "PROTECTED_CONTAINER_CONFIRM_REQUIRED"),
                        ({"id": "miot_central", "action": "restart", "confirmProtectedRestart": False}, 409, "PROTECTED_CONTAINER_CONFIRM_REQUIRED"),
                        ({"id": "miot_central", "action": "restart", "confirmProtectedRestart": "yes"}, 400, "INVALID_FIELD_TYPE"),
                        ({"id": "miot_central", "action": "stop", "confirmProtectedRestart": True}, 403, "PROTECTED_CONTAINER"),
                    ):
                        st, body = _http_post_json(f"{toks['base']}/api/containers/action", payload, hdrs)
                        self.assertEqual((st, body.get("errorCode")), (exp_st, exp_code))
                    st_ok, ok_body = _http_post_json(f"{toks['base']}/api/containers/action", {"id": "miot_central", "action": "restart", "confirmProtectedRestart": True}, hdrs)
                    self.assertEqual((st_ok, ok_body["ok"]), (200, True))
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_subprocess_env_scrubber_strips_secrets_and_extra_dirs(self) -> None:
        scrubbed = _sanitized_docker_subprocess_env({
            "PATH": "/usr/bin:/bin",
            "DOCKER_HOST": "unix:///var/run/docker.sock",
            "DOCKER_CLI_PLUGINS_EXTRA_DIRS": "/tmp/evil-plugins",
            "HUB_API_TOKEN": "tok",
            "GATEWAY_PROXY_TOKEN": "gw",
            "HUB_SESSION_SECRET": "sess",
            "WEBDAV_PASSWORD": "pw",
            "DOCKER_AUTH_CONFIG": "{}",
        })
        self.assertEqual((scrubbed["PATH"], scrubbed["DOCKER_HOST"]), ("/usr/bin:/bin", "unix:///var/run/docker.sock"))
        for forbidden in ("DOCKER_CLI_PLUGINS_EXTRA_DIRS", "HUB_API_TOKEN", "GATEWAY_PROXY_TOKEN", "HUB_SESSION_SECRET", "WEBDAV_PASSWORD", "DOCKER_AUTH_CONFIG"):
            self.assertNotIn(forbidden, scrubbed)

    def test_image_timestamp_parsing_and_log_tail_128kib_cap(self) -> None:
        ts_utc = _parse_iso_timestamp_ms("2026-11-02 02:20:30 +0000 UTC")
        for s in ("2026-11-02 10:20:30 +0800 CST", "2026-11-02T02:20:30Z", "2026-11-02T10:20:30+08:00", "2026-11-01 21:20:30 -0500 EST"):
            self.assertEqual(_parse_iso_timestamp_ms(s), ts_utc)
        self.assertEqual(_parse_iso_timestamp_ms("not-a-timestamp"), 0)

        tracemalloc.start()
        try:
            rc, out, err = _default_cmd_runner(
                [sys.executable, "-c", "import sys; sys.stdout.write('A' * (3 * 1024 * 1024 - 8) + 'TAILMARK'); sys.stdout.flush()"],
                10.0, max_stdout_bytes=128 * 1024, max_stderr_bytes=32 * 1024,
            )
            _, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual((rc, err, out.endswith("TAILMARK")), (0, "", True))
        self.assertLessEqual(len(out.encode("utf-8")), 128 * 1024)
        self.assertLess(peak_bytes, 1024 * 1024)

    def test_unmounted_pool_and_stats_timeout_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unmounted_stub = root / "unmounted-pool"
            unmounted_stub.mkdir()
            dk_unm = self._make_backend(
                state_dir=root / "unm-st", compose_dir=root / "unm-cmp", pool_mount=unmounted_stub, owner_id="u10001",
                cmd_runner=lambda _a, _t: (0, "", ""), require_pool_mount=True, mount_checker=lambda _p: False,
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_unm:
                dk_unm.deploy_compose_stack(stack_name="media", yaml_text="name: media\nservices:\n  app:\n    image: alpine:3.20\n    volumes:\n      - /nas/pool0/u10001/data/app:/data\n")
            self.assertEqual((ctx_unm.exception.code, ctx_unm.exception.status, list(unmounted_stub.iterdir())), ("DATA_POOL_NOT_READY", 503, []))

            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            dk_to = self._make_backend(
                state_dir=root / "to-st", compose_dir=root / "to-cmp", pool_mount=pool_mount, owner_id="u10001",
                cmd_runner=lambda cmd, _t: (0, json.dumps({"ID": "abc123456789", "Names": "app1", "Image": "nginx:1.25", "State": "running", "Status": "Up", "Ports": ""}) + "\n", "") if cmd[1] == "ps" else (_ for _ in ()).throw(SecurityBoundaryError("COMMAND_TIMEOUT", "timeout", 504)) if cmd[1] in ("stats", "inspect", "container") else (0, "", ""),
            )
            ctrs = dk_to.list_containers()
            self.assertEqual((len(ctrs), ctrs[0]["restartPolicy"]), (1, "no"))

    def test_container_inspect_format_is_slim_and_within_output_limit(self) -> None:
        fmt = cli_errors._CONTAINER_INSPECT_FORMAT
        self.assertNotIn("{{json .State}}", fmt)
        self.assertNotIn("{{json .Config.Labels}}", fmt)
        for field in (".State.Status", ".State.Running", ".State.Paused", ".State.Restarting", ".State.Dead"):
            self.assertIn(field, fmt)
        for label_key in (
            "com.docker.compose.project",
            "com.xiaomi-nas-plugin-hub.managed",
            "io.xiaomi.pluginhub.managed",
        ):
            self.assertIn(label_key, fmt)

        # Exercise the real run_docker_command subprocess 512 KiB output cap with 30 containers
        # carrying large Health.Log entries and large unrelated labels.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            fake_docker = root / "fake-docker"
            fake_docker.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "args = sys.argv[1:]\n"
                "if args[:1] == ['ps']:\n"
                "    for i in range(30):\n"
                "        print(json.dumps({'ID': f'{i+1:064x}', 'Names': f'svc-{i}', 'Image': 'nginx:1.25', 'State': 'running', 'Status': 'Up 1h', 'Ports': ''}))\n"
                "elif args[:2] == ['container', 'inspect']:\n"
                "    fmt_arg = args[args.index('--format') + 1] if '--format' in args else ''\n"
                "    ids = args[args.index('--') + 1:]\n"
                "    big_log = 'health-output ' * 300\n"
                "    big_label = 'x' * 2048\n"
                "    for idx, cid in enumerate(ids):\n"
                "        if '{{json .State}}' in fmt_arg:\n"
                "            state = {'Status': 'running', 'Running': True, 'Paused': False, 'Restarting': False, 'Dead': False, 'Health': {'Status': 'healthy', 'Log': [{'Output': big_log} for _ in range(5)]}}\n"
                "        else:\n"
                "            state = {'Status': 'running', 'Running': True, 'Paused': False, 'Restarting': False, 'Dead': False}\n"
                "        if '{{json .Config.Labels}}' in fmt_arg:\n"
                "            labels = {'com.docker.compose.project': 'stack', 'huge.label': big_label}\n"
                "        else:\n"
                "            labels = {'com.docker.compose.project': 'stack', 'com.xiaomi-nas-plugin-hub.managed': '', 'io.xiaomi.pluginhub.managed': ''}\n"
                "        print(json.dumps({'id': cid, 'restartPolicy': 'unless-stopped', 'labels': labels, 'image': 'sha256:img1', 'mounts': [], 'networks': {}, 'state': state}))\n"
                "elif args[:1] in (['stats'], ['images']):\n"
                "    pass\n"
                "elif args[:2] in (['volume', 'ls'], ['network', 'ls']):\n"
                "    pass\n",
                encoding="utf-8",
            )
            fake_docker.chmod(0o755)
            dk = self._make_backend(
                docker_bin=str(fake_docker),
                state_dir=root / "state",
                compose_dir=root / "compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                native_compose_plugin_finder=lambda: None,
                external_compose_which=lambda: None,
                overview_cache_ttl_sec=0.0,
            )
            overview = dk.get_overview()
            self.assertEqual(len(overview["containers"]), 30)
            self.assertTrue(all(c["composeProject"] == "stack" for c in overview["containers"]))

    def test_container_logs_timestamps_since_validation_and_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True)
            recorded_cmds: list[list[str]] = []
            log_output = ["line-1\nline-2\n"]

            def runner(cmd: list[str], timeout: float) -> tuple[int, str, str]:
                recorded_cmds.append(list(cmd))
                if len(cmd) >= 2 and cmd[1] == "logs":
                    return 0, log_output[0], ""
                return 0, "", ""

            dk = self._make_backend(
                state_dir=root / "dk-state",
                compose_dir=root / "dk-compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                require_pool_ready=False,
            )

            ui_dir = root / "dk-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            srv = DockerCtlHTTPServer(
                ("127.0.0.1", 0),
                backend=dk,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
            )
            start_test_server(srv)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            toks = _bootstrap_http_tokens(srv.server_address[1])
            hdrs = {"X-Dockerctl-Session": toks["sess"]}

            def _get_json(path: str) -> tuple[int, dict[str, Any]]:
                req = urllib.request.Request(f"{toks['base']}{path}", headers=hdrs, method="GET")
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as err:
                    return err.code, json.loads(err.read().decode("utf-8"))

            with self.subTest("default_request_returns_truncated_false_and_fetched_at"):
                recorded_cmds.clear()
                st, body = _get_json("/api/containers/logs?id=jellyfin-hw&tail=100")
                self.assertEqual(st, 200)
                self.assertEqual(body["ok"], True)
                self.assertEqual(body["containerId"], "jellyfin-hw")
                self.assertEqual(body["logs"], "line-1\nline-2")
                self.assertEqual(body["truncated"], False)
                self.assertRegex(body["fetchedAt"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
                self.assertEqual(recorded_cmds[-1], ["/data/docker/docker", "logs", "--tail", "100", "jellyfin-hw"])

            with self.subTest("timestamps_and_valid_since_passed_to_docker_cli"):
                for since_val in ("2026-12-30T10:15:30Z", "1700000000", "10m"):
                    recorded_cmds.clear()
                    q = urllib.parse.urlencode({"id": "jellyfin-hw", "tail": "200", "timestamps": "1", "since": since_val})
                    st, body = _get_json(f"/api/containers/logs?{q}")
                    self.assertEqual(st, 200)
                    self.assertEqual(body["ok"], True)
                    self.assertEqual(
                        recorded_cmds[-1],
                        ["/data/docker/docker", "logs", "--tail", "200", "--timestamps", "--since", since_val, "jellyfin-hw"],
                    )

                recorded_cmds.clear()
                st, _ = _get_json("/api/containers/logs?id=jellyfin-hw&timestamps=false")
                self.assertEqual(st, 200)
                self.assertNotIn("--timestamps", recorded_cmds[-1])

            with self.subTest("invalid_parameters_and_leading_dashes_rejected_with_400"):
                for bad_query, exp_code in (
                    ("id=jellyfin-hw&tail=abc", "INVALID_TAIL"),
                    ("id=jellyfin-hw&timestamps=yes", "INVALID_TIMESTAMPS"),
                    ("id=jellyfin-hw&timestamps=--follow", "INVALID_TIMESTAMPS"),
                    ("id=jellyfin-hw&since=-10m", "INVALID_SINCE"),
                    ("id=jellyfin-hw&since=--follow", "INVALID_SINCE"),
                    ("id=jellyfin-hw&since=not-a-timestamp", "INVALID_SINCE"),
                    ("id=jellyfin-hw&since=2026-99-99T99:99:99Z", "INVALID_SINCE"),
                ):
                    recorded_cmds.clear()
                    st, body = _get_json(f"/api/containers/logs?{bad_query}")
                    self.assertEqual((st, body.get("errorCode")), (400, exp_code), msg=bad_query)
                    self.assertEqual(recorded_cmds, [], msg=bad_query)

            with self.subTest("truncated_flag_true_when_output_exceeds_65536_chars"):
                log_output[0] = "A" * 70000
                st, body = _get_json("/api/containers/logs?id=jellyfin-hw&tail=500")
                self.assertEqual(st, 200)
                self.assertEqual(body["truncated"], True)
                self.assertEqual(len(body["logs"]), 65536)

    def test_backend_notification_reporter_lifecycle_confirm_remove_and_restart(self) -> None:
        center = NotificationCenter()
        srv = InternalNotificationServer(("127.0.0.1", 0), center)
        srv.start()
        self.addCleanup(srv.stop)
        port = srv.server_port

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            state_dir.mkdir(parents=True)
            compose_dir = root / "compose"
            compose_dir.mkdir(parents=True)

            # Seed one old succeeded op and one active running op to verify only newly interrupted ops report
            atomic_write_private_json(
                state_dir / "operations-state.json",
                {
                    "version": 1,
                    "operations": [
                        {
                            "operationId": "dk-op-old-done",
                            "kind": "pull_image",
                            "target": "old:1",
                            "title": "拉取镜像 old:1",
                            "operationStatus": "succeeded",
                            "stage": "已完成",
                            "progressMode": "determinate",
                            "percent": 100.0,
                            "startedAtMs": 1000,
                            "updatedAtMs": 2000,
                            "finishedAtMs": 2000,
                        },
                        {
                            "operationId": "dk-op-interrupted",
                            "kind": "pull_image",
                            "target": "busybox:latest",
                            "title": "拉取镜像 busybox:latest",
                            "operationStatus": "running",
                            "stage": "下载中",
                            "progressMode": "indeterminate",
                            "startedAtMs": 3000,
                            "updatedAtMs": 3500,
                        },
                    ],
                },
                mode=0o600,
            )

            rep = HubNotificationReporter(
                "dockerctl",
                "Docker 控制台",
                tcp_address=("127.0.0.1", port),
                progress_min_interval_sec=0.0,
            )
            dk = self._make_backend(
                state_dir=state_dir,
                compose_dir=compose_dir,
                pool_mount=pool_mount,
                notification_reporter=rep,
                require_pool_ready=False,
            )

            self.assertTrue(rep.flush(timeout=2.0))
            boot_ids = {i["id"]: i for i in center.list_visible()}
            self.assertNotIn("dockerctl:op:dk-op-old-done", boot_ids)
            self.assertEqual(boot_ids["dockerctl:op:dk-op-interrupted"]["status"], "interrupted")

            # Active -> progress -> succeeded
            op_id, _ = dk._create_operation(kind="pull_image", target="alpine:3.20")
            self.assertTrue(rep.flush(timeout=2.0))
            dk._update_operation_progress(op_id, stage="下载中", progress_mode="determinate", percent=55, detail="55%")
            self.assertTrue(rep.flush(timeout=2.0))
            mid = {i["id"]: i for i in center.list_visible()}
            self.assertEqual(mid[f"dockerctl:op:{op_id}"]["percent"], 55.0)
            dk._finish_operation_success(op_id, {"ok": True})
            self.assertTrue(rep.flush(timeout=2.0))
            done = {i["id"]: i for i in center.list_visible()}
            self.assertEqual(done[f"dockerctl:op:{op_id}"]["status"], "succeeded")

            # Confirmation-required exception removes notification rather than leaving failed alert
            confirm_op_id, _ = dk._create_operation(kind="compose_up", target="stack-a")
            self.assertTrue(rep.flush(timeout=2.0))
            self.assertIn(f"dockerctl:op:{confirm_op_id}", {i["id"] for i in center.list_visible()})
            dk._finish_operation_error(
                confirm_op_id,
                HostPrivilegeConfirmationRequired(
                    "需要确认",
                    findings=[],
                    action_kind="compose_up",
                ),
            )
            self.assertTrue(rep.flush(timeout=2.0))
            self.assertNotIn(f"dockerctl:op:{confirm_op_id}", {i["id"] for i in center.list_visible()})

            # Normal failure reports failed
            fail_op_id, _ = dk._create_operation(kind="pull_image", target="bad:img")
            dk._finish_operation_error(fail_op_id, SecurityBoundaryError("PULL_FAILED", "拉取失败", 502))
            self.assertTrue(rep.flush(timeout=2.0))
            failed_items = {i["id"]: i for i in center.list_visible()}
            self.assertEqual(failed_items[f"dockerctl:op:{fail_op_id}"]["status"], "failed")

if __name__ == "__main__":
    unittest.main()
