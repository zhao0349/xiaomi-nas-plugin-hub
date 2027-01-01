"""First-party dockerctl zero-trust backend tests."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from http import HTTPStatus
from pathlib import Path
from typing import Any
from unittest import mock

from hub.notification_reporter import HubNotificationReporter
from hub.notifications import InternalNotificationServer, NotificationCenter
from hub.operations import DockerPullProgressParser
from hub.security import DataPoolSandbox, SecurityBoundaryError, atomic_write_private_json
from hub.services import dockerctl_service
from hub.services.docker_container_upgrade import (
    DockerEngineApiError,
    DockerEngineClient,
    build_recreate_spec,
    compute_healthcheck_timeout_sec,
)
from hub.services.dockerctl_service import (
    DEFAULT_COMPOSE_ARM64_SHA256,
    DEFAULT_COMPOSE_ARM64_URL,
    DEFAULT_COMPOSE_VERSION,
    HOST_PRIVILEGE_PENDING_TTL_SEC,
    TRUSTED_COMPOSE_ARM64_SHA256S,
    TRUSTED_EXTERNAL_COMPOSE_DIRS,
    DockerCtlBackend,
    DockerCtlHTTPServer,
    HostPrivilegeStore,
    _default_cmd_runner,
    _is_trusted_host_compose_binary,
    _parse_iso_timestamp_ms,
    _sanitized_docker_subprocess_env,
    audit_and_rewrite_compose_yaml,
    normalize_optional_sha256,
    run_dockerctl_cli,
    validate_compose_download_url,
    verify_elf64_aarch64_binary,
)
from tests._helpers import REPO_ROOT, start_test_server


_NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


def _bootstrap_http_tokens(port: int) -> dict[str, str]:
    base = f"http://127.0.0.1:{port}/plugin/u10001/dockerctl"
    idx_req = urllib.request.Request(
        f"{base}/index.html",
        headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.pc"},
    )
    with _NO_PROXY_OPEN(idx_req, timeout=5) as r_idx:
        html = r_idx.read().decode("utf-8")
    return {
        "base": base,
        "csrf": html.split('name="csrf" content="')[1].split('"')[0],
        "sess": html.split('name="sess" content="')[1].split('"')[0],
    }


def _http_get_json(url: str, hdrs: dict[str, str]) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, headers=dict(hdrs), method="GET")
    try:
        with _NO_PROXY_OPEN(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        finally:
            exc.close()


def _http_post_json(url: str, payload: dict[str, Any], hdrs: dict[str, str]) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **hdrs},
        method="POST",
    )
    try:
        with _NO_PROXY_OPEN(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        finally:
            exc.close()


def _approve_host_privilege(store: HostPrivilegeStore, *, ttl_hours: int | None = None) -> dict[str, Any]:
    pending = store.request_cli()
    return store.approve_cli(pending["pendingCode"], ttl_hours=ttl_hours)


def _host_privilege_cli(state_dir: Path, *args: str, uid: int = 0) -> tuple[int, dict[str, Any]]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        rc = run_dockerctl_cli(["host-privilege", "--state-dir", str(state_dir), *args], _euid_getter=lambda: uid)
    return rc, json.loads((stderr if rc else stdout).getvalue())


class DockerCtlBackendTest(unittest.TestCase):
    def _make_backend(self, **kwargs: Any) -> DockerCtlBackend:
        # Only the dedicated notification test supplies an active reporter.
        reporter = kwargs.get("notification_reporter")
        if reporter is None:
            reporter = HubNotificationReporter("dockerctl", "Docker 控制台", enabled=False)
            kwargs["notification_reporter"] = reporter
        self.addCleanup(reporter.close, 2.0)
        backend = DockerCtlBackend(**kwargs)
        self.addCleanup(backend.close)
        return backend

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

    def test_compose_dollar_escape_differential_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            data_root.mkdir(parents=True)
            sb = DataPoolSandbox(pool_mount=pool_mount, owner_id="u10001", require_ready=True)
            legit_dollar = 'services:\n  app:\n    image: nginx:alpine\n    volumes:\n      - "/nas/pool0/u10001/data/budget$$2026:/data:ro"\n'
            out_dollar = json.loads(audit_and_rewrite_compose_yaml(legit_dollar, sb, stack_name="s-ok", create_host_dirs=True))
            self.assertTrue((data_root / "budget$2026").is_dir())
            self.assertFalse((data_root / "budget$$2026").exists())
            mount = out_dollar["services"]["app"]["volumes"][0]
            self.assertTrue(mount["source"].endswith("/budget$$2026"))
            self.assertEqual((mount["target"], mount["read_only"], mount["bind"]["create_host_path"]), ("/data", True, False))
            file = data_root / "settings.txt"
            file.write_text("regular bind source")
            file_mounts = json.dumps({"services": {"app": {"image": "alpine", "volumes": ["/nas/pool0/u10001/data/settings.txt:/settings:ro"]}}})
            file_doc = json.loads(audit_and_rewrite_compose_yaml(file_mounts, sb))
            self.assertEqual(file_doc["services"]["app"]["volumes"][0]["source"], str(file))
            self.assertEqual(file.read_text(), "regular bind source")

            try:
                (data_root / "escape$link").symlink_to("/etc")
                can_symlink = True
            except OSError:
                can_symlink = False
            if can_symlink:
                for esc_yml in (
                    'services:\n  app:\n    image: nginx:alpine\n    volumes:\n      - "/nas/pool0/u10001/data/escape$$link:/host_etc:rw"\n',
                    'services:\n  app:\n    image: nginx:alpine\n    volumes:\n      - type: bind\n        source: "/nas/pool0/u10001/data/escape$$link"\n        target: /host_etc\n',
                    'services:\n  app:\n    image: nginx:alpine\n    volumes:\n      - mv:/host_etc\nvolumes:\n  mv:\n    driver: local\n    driver_opts:\n      type: none\n      o: bind\n      device: "/nas/pool0/u10001/data/escape$$link"\n',
                ):
                    with self.assertRaises(SecurityBoundaryError) as ctx_esc:
                        audit_and_rewrite_compose_yaml(esc_yml, sb, stack_name="s-esc", create_host_dirs=True)
                    self.assertEqual(ctx_esc.exception.code, "SYSTEM_MOUNT_DENIED")

    def test_compose_ast_sandbox_volumes_and_structured_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            simulated_err: dict[str, str] = {}
            existing_volumes: dict[str, dict[str, object]] = {}

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                verb = "compose" if ("-f" in argv and "up" in argv) else argv[1]
                if verb in simulated_err:
                    return 1, "", simulated_err[verb]
                if verb == "volume" and len(argv) >= 5 and argv[2] == "inspect":
                    vid = argv[-1]
                    if vid in existing_volumes:
                        return 0, json.dumps(existing_volumes[vid]) + "\n", ""
                    return 1, "", f"Error response from daemon: get {vid}: no such volume"
                return 0, "", ""

            dk = self._make_backend(
                state_dir=root / "dk-state",
                compose_dir=root / "dk-compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )

            with self.subTest("ast_rejects_unsafe_compose_constructs"):
                unsafe_yamls = [
                    ("PRIVILEGED_CONTAINER_DENIED", "services:\n  app:\n    image: alpine\n    privileged: true\n"),
                    ("PRIVILEGED_CONTAINER_DENIED", '{"services":{"app":{"image":"alpine","privileged":true,"volumes":["/etc:/host-etc"]}}}'),
                    ("SYSTEM_MOUNT_DENIED", '{"services":{"app":{"image":"alpine","volumes":["/etc:/host-etc"]}}}'),
                    ("SYSTEM_MOUNT_DENIED", "services:\n  app:\n    image: alpine\n    volumes:\n      - type: bind\n        source: /etc\n        target: /host-etc\n"),
                    ("UNSUPPORTED_COMPOSE_SYNTAX", "services:\n  app: {image: alpine, privileged: true}\n"),
                    ("UNSUPPORTED_COMPOSE_SYNTAX", "services:\n  app:\n    image: &a alpine\n"),
                    ("UNSUPPORTED_COMPOSE_FIELD", "services:\n  app:\n    image: alpine\n    env_file: /etc/shadow\n"),
                    ("HOST_NAMESPACE_DENIED", "services:\n  app:\n    image: alpine\n    network_mode: host\n"),
                    ("DANGEROUS_CAPABILITY_DENIED", "services:\n  app:\n    image: alpine\n    cap_add:\n      - SYS_ADMIN\n"),
                    ("DANGEROUS_CAPABILITY_DENIED", "services:\n  app:\n    image: alpine\n    cap_add:\n      - CAP_NET_ADMIN\n"),
                    ("DANGEROUS_CAPABILITY_DENIED", '{"services":{"app":{"image":"alpine","cap_add":["${PR30_MISSING:-SYS_ADMIN}"]}}}'),
                    ("COMPOSE_INTERPOLATION_DENIED", "services:\n  app:\n    image: alpine\n    cap_add:\n      - $PR30_MISSING\n"),
                    ("SECURITY_OPT_DOWNGRADE_DENIED", "services:\n  app:\n    image: alpine\n    security_opt:\n      - '${OPT:-seccomp:unconfined}'\n"),
                    ("SYSTEM_MOUNT_DENIED", "services:\n  app:\n    image: alpine\n    volumes:\n      - '/nas/pool0/u10001/data/${ESCAPE:-../../../etc}:/data'\n"),
                    ("COMPOSE_INTERPOLATION_DENIED", "services:\n  app:\n    image: alpine\n    environment:\n      - GATEWAY_PROXY_TOKEN\n"),
                    ("COMPOSE_INTERPOLATION_DENIED", "services:\n  app:\n    image: alpine\n    environment:\n      GATEWAY_PROXY_TOKEN: null\n"),
                    ("COMPOSE_INTERPOLATION_DENIED", "services:\n  app:\n    image: alpine\n    environment:\n      HUB_SESSION_SECRET:\n"),
                    ("INVALID_COMPOSE_YAML", "services:\n  app:\n    image: alpine\n    environment:\n      - '1BAD_KEY=value'\n"),
                    ("SECURITY_OPT_DOWNGRADE_DENIED", "services:\n  app:\n    image: alpine\n    security_opt:\n      - systempaths=unconfined\n"),
                    ("SYSTEM_MOUNT_DENIED", "services:\n  app:\n    image: alpine\n    volumes:\n      - /var/run/docker.sock:/var/run/docker.sock\n"),
                    ("EXTERNAL_VOLUME_DENIED", "services:\n  app:\n    image: alpine\n    volumes:\n      - extdata:/data\nvolumes:\n  extdata:\n    external: true\n"),
                    ("EXTERNAL_VOLUME_DENIED", "services:\n  app:\n    image: alpine\n    volumes:\n      - extdata:/data\nvolumes:\n  extdata:\n    name: miot_central_data\n"),
                    ("INVALID_STACK_NAME", "name: other-project\nservices:\n  app:\n    image: alpine\n"),
                ]
                for expected_code, bad_yaml in unsafe_yamls:
                    with self.assertRaises(SecurityBoundaryError, msg=expected_code) as ctx_yml:
                        dk.deploy_compose_stack(stack_name="bad-stack", yaml_text=bad_yaml)
                    self.assertEqual(ctx_yml.exception.code, expected_code)

            with self.subTest("safe_capabilities_and_literal_env_pass"):
                safe_env_yaml = (
                    "services:\n  app:\n    image: alpine:3.20\n"
                    "    cap_add:\n      - NET_BIND_SERVICE\n      - CAP_CHOWN\n"
                    "    environment:\n      TZ: Asia/Shanghai\n      EMPTY_VAL: ''\n      WORKERS: 4\n      DEBUG: false\n      PRICE: $$100\n"
                )
                self.assertTrue(dk.deploy_compose_stack(stack_name="safe-cap-stack", yaml_text=safe_env_yaml)["ok"])

            with self.subTest("named_volume_ownership_and_port_pull_error_classification"):
                named_vol_yaml = "services:\n  app:\n    image: vaultwarden/server:1.32.0\n    volumes:\n      - appdata:/data\nvolumes:\n  appdata:\n"
                existing_volumes["xmhub_vault-stack_appdata"] = {"Name": "xmhub_vault-stack_appdata", "Labels": {"com.docker.compose.project": "foreign-project"}, "Options": {}}
                with self.assertRaises(SecurityBoundaryError) as ctx_unowned:
                    dk.deploy_compose_stack(stack_name="vault-stack", yaml_text=named_vol_yaml)
                self.assertEqual(ctx_unowned.exception.code, "UNOWNED_DOCKER_VOLUME")

                existing_volumes.clear()
                self.assertTrue(dk.deploy_compose_stack(stack_name="vault-stack", yaml_text=named_vol_yaml)["ok"])
                saved_vault = json.loads((root / "dk-compose" / "vault-stack" / "compose.yaml").read_text(encoding="utf-8"))
                self.assertEqual(saved_vault["volumes"]["appdata"]["name"], "xmhub_vault-stack_appdata")
                existing_volumes["xmhub_vault-stack_appdata"] = {"Name": "xmhub_vault-stack_appdata", "Labels": saved_vault["volumes"]["appdata"]["labels"], "Options": {}}
                self.assertTrue(dk.deploy_compose_stack(stack_name="vault-stack", yaml_text=named_vol_yaml)["ok"])

                simulated_err["compose"] = "Error starting userland proxy: listen tcp4 0.0.0.0:8096: bind: address already in use"
                with self.assertRaises(SecurityBoundaryError) as ctx_port:
                    dk.deploy_compose_stack(stack_name="vault-stack", yaml_text=named_vol_yaml)
                self.assertEqual(ctx_port.exception.code, "PORT_CONFLICT")
                simulated_err["pull"] = "Get https://ghcr.io/v2/: net/http: TLS handshake timeout"
                with self.assertRaises(SecurityBoundaryError) as ctx_to:
                    dk.pull_image(image_ref="ghcr.io/immich-app/immich-server:release")
                self.assertEqual(ctx_to.exception.code, "PULL_TIMEOUT")

    def test_compose_per_stack_serialization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            first_up_entered, release_first_up = threading.Event(), threading.Event()
            executed_images: list[str] = []
            rec_lock = threading.Lock()

            def serial_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if "-f" in argv and "up" in argv:
                    if not first_up_entered.is_set():
                        first_up_entered.set()
                        release_first_up.wait(timeout=5.0)
                    doc = json.loads(Path(argv[argv.index("-f") + 1]).read_text(encoding="utf-8"))
                    with rec_lock:
                        executed_images.append(str(doc["services"]["app"]["image"]))
                return 0, "", ""

            dk_s = self._make_backend(state_dir=root / "s-st", compose_dir=root / "s-cmp", pool_mount=pool_mount, owner_id="u10001", cmd_runner=serial_runner, native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose")
            errs: list[Exception] = []
            t1 = threading.Thread(target=lambda: self._capture_deploy(dk_s, "edge", "name: edge\nservices:\n  app:\n    image: alpine:3.20\n", errs))
            t2 = threading.Thread(target=lambda: self._capture_deploy(dk_s, "edge", "name: edge\nservices:\n  app:\n    image: alpine:3.21\n", errs))
            t1.start()
            try:
                self.assertTrue(first_up_entered.wait(timeout=3.0))
                t2.start()
                time.sleep(0.08)
            finally:
                release_first_up.set()
                t1.join(timeout=5.0)
                if t2.ident is not None:
                    t2.join(timeout=5.0)
            self.assertEqual((errs, executed_images), ([], ["alpine:3.20", "alpine:3.21"]))

    def test_compose_candidate_commit_and_enospc_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            mode = ["ok"]
            entered_new, release_new = threading.Event(), threading.Event()
            invoked_files: list[Path] = []
            cmp_dir = root / "rb-cmp"

            def rb_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if "-f" in argv and "up" in argv:
                    invoked_files.append(Path(argv[argv.index("-f") + 1]))
                    if mode[0] == "fail_rc":
                        return 1, "", "Bind for 0.0.0.0:8080 failed: port is already allocated"
                    if mode[0] == "raise":
                        raise RuntimeError("docker cli exploded")
                    if mode[0] == "gate_fail":
                        entered_new.set(); release_new.wait(timeout=4.0)
                        return 1, "", "compose startup error"
                return 0, "", ""

            dk = self._make_backend(state_dir=root / "rb-st", compose_dir=cmp_dir, pool_mount=pool_mount, owner_id="u10001", cmd_runner=rb_runner, native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose")
            y1 = "name: media\nservices:\n  app:\n    image: alpine:3.20\n"
            y2 = "name: media\nservices:\n  app:\n    image: alpine:3.21\n"
            y3 = "name: media\nservices:\n  app:\n    image: alpine:3.22\n"
            dk.deploy_compose_stack(stack_name="media", yaml_text=y1)
            v1_bytes = (cmp_dir / "media" / "compose.yaml").read_bytes()

            mode[0] = "fail_rc"
            with self.assertRaises(SecurityBoundaryError) as ctx_p:
                dk.deploy_compose_stack(stack_name="media", yaml_text=y2)
            self.assertEqual((ctx_p.exception.code, (cmp_dir / "media" / "compose.yaml").read_bytes()), ("PORT_CONFLICT", v1_bytes))

            mode[0] = "raise"
            with self.assertRaises(RuntimeError):
                dk.deploy_compose_stack(stack_name="media", yaml_text=y2)
            self.assertEqual((cmp_dir / "media" / "compose.yaml").read_bytes(), v1_bytes)

            mode[0] = "gate_fail"
            th = threading.Thread(target=lambda: self._capture_deploy(dk, "brand-new", "name: brand-new\nservices:\n  app:\n    image: alpine:3.20\n"))
            th.start()
            try:
                self.assertTrue(entered_new.wait(timeout=3.0))
                self.assertEqual([s["name"] for s in dk.list_compose_stacks()], ["media"])
            finally:
                release_new.set()
                th.join(timeout=4.0)
            self.assertFalse((cmp_dir / "brand-new").exists())

            mode[0] = "ok"
            real_replace = os.replace
            def fail_commit(src: Any, dst: Any) -> None:
                if Path(dst).name == "compose.yaml":
                    raise OSError(errno.ENOSPC, "disk full")
                real_replace(src, dst)

            with mock.patch("os.replace", side_effect=fail_commit):
                with self.assertRaises(SecurityBoundaryError) as ctx_cf1:
                    dk.deploy_compose_stack(stack_name="fresh-fail", yaml_text="name: fresh-fail\nservices:\n  app:\n    image: alpine:3.20\n")
            self.assertEqual((ctx_cf1.exception.code, [(u["name"], u["kind"]) for u in dk.list_unconfirmed_compose_deployments()]), ("COMPOSE_COMMIT_FAILED", [("fresh-fail", "create")]))
            cand_b = (cmp_dir / "fresh-fail" / "compose.candidate.yaml").read_bytes()

            mode[0] = "fail_rc"
            with self.assertRaises(SecurityBoundaryError) as ctx_rf:
                dk.deploy_compose_stack(stack_name="fresh-fail", yaml_text="name: fresh-fail\nservices:\n  app:\n    image: alpine:3.21\n")
            self.assertEqual((ctx_rf.exception.code, invoked_files[-1].name.startswith(".compose.attempt."), invoked_files[-1].exists(), (cmp_dir / "fresh-fail" / "compose.candidate.yaml").read_bytes()), ("PORT_CONFLICT", True, False, cand_b))

            mode[0] = "ok"
            dk.deploy_compose_stack(stack_name="fresh-fail", yaml_text="name: fresh-fail\nservices:\n  app:\n    image: alpine:3.21\n")
            self.assertEqual(dk.list_unconfirmed_compose_deployments(), [])

            with mock.patch("os.replace", side_effect=fail_commit):
                with self.assertRaises(SecurityBoundaryError):
                    dk.deploy_compose_stack(stack_name="media", yaml_text=y2)
            self.assertEqual(json.loads((cmp_dir / "media" / "compose.yaml").read_text(encoding="utf-8"))["services"]["app"]["image"], "alpine:3.20")
            self.assertEqual(json.loads((cmp_dir / "media" / "compose.candidate.yaml").read_text(encoding="utf-8"))["services"]["app"]["image"], "alpine:3.21")
            self.assertTrue(any(s.get("pendingUpdate") for s in dk.list_compose_stacks()))
            dk.deploy_compose_stack(stack_name="media", yaml_text=y3)
            self.assertEqual(dk.list_unconfirmed_compose_deployments(), [])

    def test_compose_child_kill_mid_up_unconfirmed_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            kill_cmp, kill_st = root / "kill-cmp", root / "kill-st"
            y1 = "name: media\nservices:\n  app:\n    image: alpine:3.20\n"
            y2 = "name: media\nservices:\n  app:\n    image: alpine:3.21\n"
            dk_k1 = self._make_backend(state_dir=kill_st, compose_dir=kill_cmp, pool_mount=pool_mount, owner_id="u10001", cmd_runner=lambda _a, _t: (0, "", ""), native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose")
            dk_k1.deploy_compose_stack(stack_name="media", yaml_text=y1)
            kv1_bytes = (kill_cmp / "media" / "compose.yaml").read_bytes()
            worker_code = (
                "import sys, time\nfrom pathlib import Path\nfrom hub.services.dockerctl_service import DockerCtlBackend\n"
                "from hub.notification_reporter import HubNotificationReporter\n"
                "ready = Path(sys.argv[1])\n"
                "def hang(argv, _t):\n"
                "    if '-f' in argv and 'up' in argv:\n"
                "        ready.write_text(argv[argv.index('-f') + 1], encoding='utf-8'); time.sleep(30)\n"
                "    return 0, '', ''\n"
                "reporter = HubNotificationReporter('dockerctl', 'Docker 控制台', enabled=False)\n"
                "backend = DockerCtlBackend(state_dir=Path(sys.argv[2]), compose_dir=Path(sys.argv[3]), pool_mount=Path(sys.argv[4]), owner_id='u10001', cmd_runner=hang, native_compose_plugin_finder=lambda: '/usr/libexec/docker/cli-plugins/docker-compose', notification_reporter=reporter)\n"
                "try:\n"
                "    backend.deploy_compose_stack(stack_name=sys.argv[5], yaml_text=sys.argv[6])\n"
                "finally:\n"
                "    backend.close(); reporter.close()\n"
            )
            for flag_name, sname, syml in (("up.flag", "media", y2), ("new.flag", "fresh", "name: fresh\nservices:\n  web:\n    image: nginx:1.27\n")):
                flag_f = root / flag_name
                proc = subprocess.Popen([sys.executable, "-c", worker_code, str(flag_f), str(kill_st), str(kill_cmp), str(pool_mount), sname, syml], cwd=str(REPO_ROOT))
                try:
                    deadline = time.monotonic() + 5.0
                    while not flag_f.is_file() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(flag_f.is_file())
                    proc.kill()
                    proc.wait(timeout=5.0)
                finally:
                    if proc.poll() is None:
                        proc.kill(); proc.wait(timeout=5.0)

            dk_k2 = self._make_backend(state_dir=kill_st, compose_dir=kill_cmp, pool_mount=pool_mount, owner_id="u10001", cmd_runner=lambda _a, _t: (0, "", ""), native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose")
            self.assertEqual((kill_cmp / "media" / "compose.yaml").read_bytes(), kv1_bytes)
            self.assertEqual([(u["name"], u["kind"]) for u in dk_k2.list_unconfirmed_compose_deployments()], [("fresh", "create"), ("media", "update")])
            dk_k2.deploy_compose_stack(stack_name="media", yaml_text=y2)
            self.assertFalse((kill_cmp / "media" / "compose.candidate.yaml").exists())

    @staticmethod
    def _capture_deploy(dk: DockerCtlBackend, name: str, yml: str, errs: list[Exception] | None = None) -> None:
        try:
            dk.deploy_compose_stack(stack_name=name, yaml_text=yml)
        except Exception as exc:
            if errs is not None:
                errs.append(exc)

    def test_compose_download_url_sha256_and_host_binary_validators(self) -> None:
        self.assertEqual(TRUSTED_COMPOSE_ARM64_SHA256S, frozenset({DEFAULT_COMPOSE_ARM64_SHA256}))
        with self.subTest("ssrf_and_sha256_normalization"):
            for bad_url in (
                "", "http://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-aarch64",
                "file:///etc/passwd", "https://user:pass@github.com/file", "https://localhost/docker-compose",
                "https://127.0.0.1/docker-compose", "https://169.254.169.254/latest/meta-data",
                "https://10.0.0.5/docker-compose", "https://[::ffff:127.0.0.1]/docker-compose", "https://nas.local/docker-compose",
            ):
                with self.assertRaises(SecurityBoundaryError, msg=bad_url):
                    validate_compose_download_url(bad_url, resolve_dns=False)
            with self.assertRaises(SecurityBoundaryError) as ctx_dns:
                validate_compose_download_url("https://mirror.example.com/compose", resolve_dns=True, dns_resolver=lambda h, p, *_: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.50", p))])
            self.assertEqual(ctx_dns.exception.code, "SSRF_DOWNLOAD_DENIED")
            clean_u, host, port, _req_p, pinned = validate_compose_download_url(DEFAULT_COMPOSE_ARM64_URL, resolve_dns=True, dns_resolver=lambda h, p, *_: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("140.82.112.4", p))])
            self.assertEqual((clean_u, host, port, len(pinned)), (DEFAULT_COMPOSE_ARM64_URL, "github.com", 443, 1))
            self.assertEqual(normalize_optional_sha256(f"sha256:{DEFAULT_COMPOSE_ARM64_SHA256.upper()}"), DEFAULT_COMPOSE_ARM64_SHA256)
            self.assertIsNone(normalize_optional_sha256("   "))
            with self.assertRaises(SecurityBoundaryError) as ctx_sha:
                normalize_optional_sha256("not-a-valid-sha256")
            self.assertEqual(ctx_sha.exception.code, "INVALID_SHA256")

        with self.subTest("host_binary_ownership_and_symlink_chain_validation"):
            def mk_stat(mode: int, uid: int = 0) -> os.stat_result:
                return os.stat_result((mode, 1, 1, 1, uid, 0, 128, 0, 0, 0))

            fake_fs: dict[str, tuple[str, os.stat_result]] = {
                "/": ("/", mk_stat(stat.S_IFDIR | 0o755, 0)),
                "/usr": ("/usr", mk_stat(stat.S_IFDIR | 0o755, 0)),
                "/usr/bin": ("/usr/bin", mk_stat(stat.S_IFDIR | 0o755, 0)),
                "/usr/bin/docker-compose": ("/usr/bin/docker-compose", mk_stat(stat.S_IFREG | 0o755, 0)),
                "/bin": ("/usr/bin", mk_stat(stat.S_IFLNK | 0o777, 0)),
                "/bin/docker-compose": ("/usr/bin/docker-compose", mk_stat(stat.S_IFLNK | 0o777, 0)),
                "/tmp": ("/tmp", mk_stat(stat.S_IFDIR | 0o1777, 0)),
                "/tmp/evil": ("/tmp/evil", mk_stat(stat.S_IFREG | 0o755, 0)),
                "/usr/bin/sym": ("/tmp/evil", mk_stat(stat.S_IFLNK | 0o777, 0)),
                "/usr/bin/nonroot": ("/usr/bin/nonroot", mk_stat(stat.S_IFREG | 0o755, 1000)),
                "/usr/bin/writable": ("/usr/bin/writable", mk_stat(stat.S_IFREG | 0o775, 0)),
                "/usr/bin/suid": ("/usr/bin/suid", mk_stat(stat.S_IFREG | 0o4755, 0)),
            }
            with (
                mock.patch("hub.services.dockerctl_service.os.lstat", side_effect=lambda p, *_: fake_fs[str(p).replace("\\", "/")][1]),
                mock.patch("hub.services.dockerctl_service.os.path.realpath", side_effect=lambda p, *_: fake_fs.get(str(p).replace("\\", "/"), (str(p), None))[0]),
                mock.patch("hub.services.dockerctl_service.os.access", return_value=True),
            ):
                self.assertTrue(_is_trusted_host_compose_binary("/usr/bin/docker-compose", TRUSTED_EXTERNAL_COMPOSE_DIRS, enforce_posix_ownership=True))
                self.assertTrue(_is_trusted_host_compose_binary("/bin/docker-compose", TRUSTED_EXTERNAL_COMPOSE_DIRS, enforce_posix_ownership=True))
                for bad_p in ("/tmp/evil", "/usr/bin/sym", "/usr/bin/nonroot", "/usr/bin/writable", "/usr/bin/suid", "rel/compose"):
                    self.assertFalse(_is_trusted_host_compose_binary(bad_p, TRUSTED_EXTERNAL_COMPOSE_DIRS, enforce_posix_ownership=True))
                self.assertFalse(_is_trusted_host_compose_binary("/usr/bin/docker-compose", TRUSTED_EXTERNAL_COMPOSE_DIRS, exclude_dir=Path("/usr/bin"), enforce_posix_ownership=True))

    def test_compose_probe_races_arm64_prefixes_and_retains_slow_source(self) -> None:
        official, mirror = DEFAULT_COMPOSE_ARM64_URL, dockerctl_service.DEFAULT_COMPOSE_DAOCLOUD_URL
        size = dockerctl_service.COMPOSE_PROBE_BYTES
        header = bytearray(64)
        header[:7] = b"\x7fELF\x02\x01\x01"
        header[18:20] = (183).to_bytes(2, "little")
        sample = bytes(header).ljust(size, b"\0")
        slow_started = threading.Event()
        release_slow = threading.Event()
        slow_finished = threading.Event()
        stream = io.BytesIO(sample)
        response = mock.Mock(status=206, read=stream.read, read1=stream.read1)
        response.getheader.side_effect = {"Content-Range": f"bytes 0-{size - 1}/{size * 2}", "Content-Length": str(size)}.get
        ranges = {}

        def open_response(url, timeout_sec, dns_resolver, *, byte_range="", cancelled=None):
            ranges[url] = byte_range
            if url == official:
                slow_started.set()
                release_slow.wait(timeout=3)
                slow_finished.set()
                raise TimeoutError()
            if not slow_started.wait(timeout=2):
                raise AssertionError("The mirror probe must overlap the official probe")
            return nullcontext((response, url))

        with mock.patch.object(dockerctl_service, "_open_compose_response", side_effect=open_response):
            try:
                self.assertEqual(dockerctl_service.select_compose_download_sources(), [mirror, official])
                self.assertFalse(slow_finished.is_set())
            finally:
                release_slow.set()
                self.assertTrue(slow_finished.wait(timeout=2))
        self.assertEqual(ranges, {url: f"bytes=0-{size - 1}" for url in (official, mirror)})
        self.assertEqual(stream.tell(), size)

        for body, status, content_range, valid in (
            (sample * 2, 200, None, True),
            (b"<html>mirror unavailable</html>", 200, None, False),
            (sample, 206, f"bytes 1-{size}/{size * 2}", False),
        ):
            with self.subTest(status=status, content_range=content_range, valid=valid):
                stream = io.BytesIO(body)
                response = mock.Mock(status=status, read=stream.read, read1=stream.read1)
                response.getheader.side_effect = {"Content-Range": content_range, "Content-Length": str(len(body))}.get
                with mock.patch.object(dockerctl_service, "_open_compose_response", return_value=nullcontext((response, mirror))):
                    args = (mirror, time.monotonic() + 3, threading.Event(), mock.Mock(), socket.getaddrinfo)
                    if valid:
                        dockerctl_service._probe_compose_download_source(*args)
                        self.assertEqual(stream.tell(), size)
                    else:
                        with self.assertRaises(SecurityBoundaryError):
                            dockerctl_service._probe_compose_download_source(*args)

    def test_compose_engine_install_verify_tamper_and_http_lifecycle(self) -> None:
        def make_elf(ei_class: int = 2, ei_data: int = 1, e_machine: int = 183) -> bytes:
            hdr = bytearray(64)
            hdr[0:4], hdr[4], hdr[5] = b"\x7fELF", ei_class, ei_data
            hdr[18:20] = int(e_machine).to_bytes(2, "little" if ei_data == 1 else "big")
            return bytes(hdr)

        arm64_elf, x86_elf = make_elf(2, 1, 183), make_elf(2, 1, 62)
        arm64_sha, x86_sha = hashlib.sha256(arm64_elf).hexdigest(), hashlib.sha256(x86_elf).hexdigest()

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(dockerctl_service, "DEFAULT_COMPOSE_ARM64_SHA256", arm64_sha),
            mock.patch.object(dockerctl_service, "select_compose_download_sources", return_value=[DEFAULT_COMPOSE_ARM64_URL]) as select_sources,
        ):
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data" / "app").mkdir(parents=True)
            compose_bin_dir, compose_dir = root / "plugin-bin", root / "dk-compose"

            native_path: list[str | None] = [None]
            native_ok, ext_path, smoke_rc = [False], [None], [0]
            recorded_cmds: list[list[str]] = []
            dl_calls = [0]
            dl_payload: list[tuple[bytes, str | None]] = [(arm64_elf, None)]

            def fake_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                recorded_cmds.append(list(argv))
                if argv == ["/usr/libexec/docker/cli-plugins/docker-compose", "version"]:
                    return (0, "Docker Compose version v2.29.7\n", "") if native_ok[0] else (125, "", "not found")
                if len(argv) == 2 and argv[1] == "version":
                    return (smoke_rc[0], "", "exec error") if smoke_rc[0] else (0, f"Docker Compose version {DEFAULT_COMPOSE_VERSION}\n", "")
                return 0, "", ""

            def fake_dl(url: str, dest_tmp: Path, max_bytes: int) -> tuple[str, int, str]:
                dl_calls[0] += 1
                payload, override = dl_payload[0]
                dest_tmp.write_bytes(payload)
                return override or hashlib.sha256(payload).hexdigest(), len(payload), url

            dk = self._make_backend(
                state_dir=root / "dk-st", compose_dir=compose_dir, compose_bin_dir=compose_bin_dir, pool_mount=pool_mount, owner_id="u10001",
                cmd_runner=fake_runner, external_compose_which=lambda: ext_path[0], compose_downloader=fake_dl, http_long_op_wait_sec=5.0,
                trusted_compose_sha256s={arm64_sha}, native_compose_plugin_finder=lambda: native_path[0],
                trusted_host_compose_verifier=lambda p, _d, **_: str(p) in {"/data/docker/docker", "/usr/bin/docker-compose", "/usr/libexec/docker/cli-plugins/docker-compose"},
            )
            valid_yaml = "services:\n  app:\n    image: alpine:3.20\n    volumes:\n      - /nas/pool0/u10001/data/app:/app:ro\n"

            with self.subTest("native_finder_bypasses_docker_config_and_missing_engine_fails_closed"):
                self.assertEqual(self._make_backend(state_dir=root / "dk0", compose_dir=compose_dir, compose_bin_dir=compose_bin_dir, pool_mount=pool_mount, owner_id="u10001")._trusted_compose_sha256s, TRUSTED_COMPOSE_ARM64_SHA256S)
                with mock.patch.dict("os.environ", {"HOME": "/tmp/evil-home", "DOCKER_CONFIG": "/tmp/custom-dcfg"}, clear=False):
                    self.assertEqual(dk._default_find_trusted_native_compose_plugin(), "/usr/libexec/docker/cli-plugins/docker-compose")
                self.assertEqual((dk.detect_compose_engine()["available"], recorded_cmds), (False, []))
                with self.assertRaises(SecurityBoundaryError) as ctx_miss:
                    dk.deploy_compose_stack(stack_name="demo", yaml_text=valid_yaml)
                self.assertEqual(ctx_miss.exception.code, "COMPOSE_ENGINE_MISSING")

            with self.subTest("sha256_untrusted_digest_elf_arch_and_smoke_gates"):
                for pay, exp_c in (((x86_elf, None), "COMPOSE_SHA256_MISMATCH"), ((x86_elf, arm64_sha), "COMPOSE_SHA256_MISMATCH")):
                    dl_payload[0] = pay
                    with self.assertRaises(SecurityBoundaryError) as ctx_e:
                        dk.install_compose_engine(source_mode="official")
                    self.assertEqual(ctx_e.exception.code, exp_c)
                with self.assertRaises(SecurityBoundaryError) as ctx_ut:
                    dk.install_compose_engine(source_mode="custom", custom_url="https://releases.example.com/c", expected_sha256=x86_sha)
                self.assertEqual((ctx_ut.exception.code, dl_calls[0]), ("COMPOSE_UNTRUSTED_DIGEST", 2))
                with self.assertRaises(SecurityBoundaryError) as ctx_ut_op:
                    dk.start_compose_engine_install_operation(source_mode="custom", custom_url="https://releases.example.com/c", expected_sha256=x86_sha, wait_timeout_sec=1.0)
                self.assertEqual(ctx_ut_op.exception.code, "COMPOSE_UNTRUSTED_DIGEST")

                dk_x86 = self._make_backend(state_dir=root / "dk-x86", compose_dir=compose_dir, compose_bin_dir=compose_bin_dir, pool_mount=pool_mount, owner_id="u10001", cmd_runner=fake_runner, compose_downloader=fake_dl, trusted_compose_sha256s={x86_sha})
                dl_payload[0] = (x86_elf, None)
                with self.assertRaises(SecurityBoundaryError) as ctx_arch:
                    dk_x86.install_compose_engine(source_mode="custom", custom_url="https://releases.example.com/c", expected_sha256=x86_sha)
                self.assertEqual(ctx_arch.exception.code, "COMPOSE_BINARY_INVALID_ARCH")
                bad_f = root / "sh.bin"; bad_f.write_bytes(b"#!/bin/sh\n")
                with self.assertRaises(SecurityBoundaryError):
                    verify_elf64_aarch64_binary(bad_f)

                dl_payload[0] = (arm64_elf, None)
                smoke_rc[0] = 126
                with self.assertRaises(SecurityBoundaryError) as ctx_smk:
                    dk.install_compose_engine(source_mode="official")
                self.assertEqual(ctx_smk.exception.code, "COMPOSE_ENGINE_SMOKE_FAILED")

            with self.subTest("selected_mirror_and_official_fallback"):
                mirror = dockerctl_service.DEFAULT_COMPOSE_DAOCLOUD_URL
                select_sources.return_value = [mirror, DEFAULT_COMPOSE_ARM64_URL]
                smoke_rc[0] = 0
                dl_payload[0] = (arm64_elf, None)
                for first_result in ("ok", "interrupted", "wrong_digest"):
                    with self.subTest(first_result=first_result):
                        def download(url: str, dest: Path, limit: int) -> tuple[str, int, str]:
                            if url == mirror and first_result != "ok":
                                dest.write_bytes(b"incomplete")
                                if first_result == "interrupted":
                                    raise SecurityBoundaryError("COMPOSE_DOWNLOAD_FAILED", "transfer interrupted", 502)
                                return hashlib.sha256(b"incomplete").hexdigest(), 10, url
                            return fake_dl(url, dest, limit)

                        with mock.patch.object(dk, "_compose_downloader", side_effect=download) as downloader:
                            result = dk.install_compose_engine(source_mode="official")
                        expected_urls = [mirror] if first_result == "ok" else [mirror, DEFAULT_COMPOSE_ARM64_URL]
                        self.assertEqual([call.args[0] for call in downloader.call_args_list], expected_urls)
                        self.assertEqual(result["sha256"], arm64_sha)
                        self.assertEqual(json.loads(dk.compose_meta_file.read_bytes())["url"], expected_urls[-1])
                        self.assertEqual((compose_bin_dir / "docker-compose").read_bytes(), arm64_elf)
                select_sources.return_value = [DEFAULT_COMPOSE_ARM64_URL]

            with self.subTest("explicit_url_never_uses_built_in_sources"):
                custom_url = "https://mirror.example.com/custom-compose"
                select_sources.reset_mock()
                failure = SecurityBoundaryError("COMPOSE_DOWNLOAD_FAILED", "transfer interrupted", 502)
                with mock.patch.object(dk, "_compose_downloader", side_effect=failure) as downloader:
                    with self.assertRaises(SecurityBoundaryError):
                        dk.install_compose_engine(custom_url=custom_url)
                select_sources.assert_not_called()
                self.assertEqual([call.args[0] for call in downloader.call_args_list], [custom_url])
                self.assertEqual((compose_bin_dir / "docker-compose").read_bytes(), arm64_elf)

            with self.subTest("install_native_direct_exec_tamper_block_and_external_binary"):
                smoke_rc[0] = 0
                dl_payload[0] = (arm64_elf, None)
                inst_r = dk.install_compose_engine(source_mode="official")
                self.assertEqual((inst_r["composeEngine"]["source"], inst_r["composeEngine"]["managedTrusted"]), ("managed_binary", True))
                managed_bin = compose_bin_dir / "docker-compose"
                if os.name == "posix":
                    self.assertEqual(managed_bin.stat().st_mode & 0o777, 0o755)
                recorded_cmds.clear()
                dk.deploy_compose_stack(stack_name="demo", yaml_text=valid_yaml)
                self.assertEqual([c[0] for c in recorded_cmds if "-p" in c and "up" in c], [str(managed_bin)])

                native_path[0], native_ok[0] = "/usr/libexec/docker/cli-plugins/docker-compose", True
                recorded_cmds.clear()
                nat_det = dk.detect_compose_engine()
                self.assertEqual((nat_det["source"], nat_det["binaryPath"]), ("native_plugin", "/usr/libexec/docker/cli-plugins/docker-compose"))
                dk.deploy_compose_stack(stack_name="demo-native", yaml_text=valid_yaml)
                self.assertEqual([c[0] for c in recorded_cmds if "-p" in c and "up" in c], ["/usr/libexec/docker/cli-plugins/docker-compose"])
                self.assertFalse(any(c[:2] == ["/data/docker/docker", "compose"] for c in recorded_cmds))
                native_path[0], native_ok[0] = None, False

                managed_bin.write_bytes(b"#!/bin/sh\ntampered\n")
                recorded_cmds.clear()
                self.assertFalse(dk.detect_compose_engine()["managedTrusted"])
                with self.assertRaises(SecurityBoundaryError) as ctx_tamp:
                    dk.deploy_compose_stack(stack_name="demo", yaml_text=valid_yaml)
                self.assertEqual((ctx_tamp.exception.code, recorded_cmds), ("COMPOSE_ENGINE_UNTRUSTED", []))
                self.assertTrue(dk.uninstall_compose_engine()["removed"])

                ext_path[0] = "/tmp/docker-compose"
                self.assertEqual(dk.detect_compose_engine()["source"], "missing")
                ext_path[0] = "/usr/bin/docker-compose"
                self.assertEqual(dk.detect_compose_engine()["source"], "external_binary")
                ext_path[0] = None

            with self.subTest("http_compose_engine_install_and_uninstall"):
                ui_dir = root / "dk-ui"
                ui_dir.mkdir(parents=True)
                (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
                srv = DockerCtlHTTPServer(("127.0.0.1", 0), backend=dk, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
                start_test_server(srv)
                try:
                    toks = _bootstrap_http_tokens(srv.server_address[1])
                    hdrs = {"X-Dockerctl-Session": toks["sess"], "X-CSRF-Token": toks["csrf"]}
                    self.assertEqual(_http_post_json(f"{toks['base']}/api/compose/engine/install", {"sourceMode": "custom", "url": "https://mirror.example.com/c", "sha256": x86_sha, "waitTimeoutSec": 5}, hdrs), (403, {"ok": False, "errorCode": "COMPOSE_UNTRUSTED_DIGEST", "error": mock.ANY}))
                    st_i, b_i = _http_post_json(f"{toks['base']}/api/compose/engine/install", {"sourceMode": "custom", "url": "https://mirror.example.com/c", "sha256": arm64_sha, "waitTimeoutSec": 5}, hdrs)
                    self.assertEqual((st_i, b_i["composeEngine"]["source"]), (200, "managed_binary"))
                    st_u, b_u = _http_post_json(f"{toks['base']}/api/compose/engine/uninstall", {}, hdrs)
                    self.assertEqual((st_u, b_u["composeEngine"]["source"]), (200, "missing"))
                finally:
                    srv.shutdown()
                    srv.server_close()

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
            dockerctl_service.save_operation_state_snapshot(root / "op-st" / "operations-state.json", [{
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
                    with mock.patch.object(dockerctl_service, "audit_and_rewrite_compose_yaml", wraps=dockerctl_service.audit_and_rewrite_compose_yaml) as spy:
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

    def test_host_privilege_cli_state_and_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            st_dir = Path(tmp)
            now_sec = [time.time()]
            store = HostPrivilegeStore(st_dir, wall_clock=lambda: now_sec[0], euid_getter=lambda: 0)
            hp_file = st_dir / "host-privilege.json"
            hp_file.write_text("{corrupt-json", encoding="utf-8")
            self.assertEqual(store.get_status()["state"], "DISABLED")
            atomic_write_private_json(hp_file, {
                "state": "ENABLED", "enabledVia": "ssh_enable", "enabledAtMs": int(now_sec[0] * 1000), "expiresAtMs": None,
            })
            self.assertFalse(store.is_enabled())
            if os.name == "posix":
                _approve_host_privilege(store)
                hp_file.chmod(0o644)
                self.assertFalse(store.is_enabled())
            hp_file.unlink()
            try:
                hp_file.symlink_to(st_dir / "outside.json")
            except OSError:
                pass
            else:
                self.assertEqual(store.get_status()["state"], "DISABLED")
                hp_file.unlink()

            with self.assertRaises(SystemExit) as invalid_action, redirect_stderr(io.StringIO()):
                run_dockerctl_cli(["host-privilege", "--state-dir", str(st_dir), "enable"], _euid_getter=lambda: 0)
            self.assertNotEqual(invalid_action.exception.code, 0)
            rc, denied = _host_privilege_cli(st_dir, "request", uid=1000)
            self.assertEqual((rc, denied["errorCode"], store.get_status()["state"]), (1, "ROOT_REQUIRED", "DISABLED"))

            rc, result = _host_privilege_cli(st_dir, "request")
            self.assertEqual(rc, 0)
            pending = result["hostPrivilege"]
            code = pending["pendingCode"]
            self.assertRegex(code, r"^[A-Z0-9]{8}$")
            self.assertEqual((pending["state"], pending["pendingRemainingSec"]), ("PENDING", 600))
            self.assertIn(f"host-privilege approve --code {code}", pending["sshApproveCommand"])
            self.assertIn("host-privilege request", pending["sshRequestCommand"])
            self.assertNotIn("sshEnableCommand", pending)

            for uid, attempted_code, error in ((1000, code, "ROOT_REQUIRED"), (0, "WRONGCODE", "HOST_PRIVILEGE_CODE_MISMATCH")):
                rc, denied = _host_privilege_cli(st_dir, "approve", "--code", attempted_code, uid=uid)
                self.assertEqual((rc, denied["errorCode"]), (1, error))
            rc, result = _host_privilege_cli(st_dir, "approve", "--code", code.lower())
            self.assertEqual((rc, result["hostPrivilege"]["state"], result["hostPrivilege"]["enabledVia"]), (0, "ENABLED", "ssh_approve"))
            rc, denied = _host_privilege_cli(st_dir, "approve", "--code", code)
            self.assertEqual((rc, denied["errorCode"]), (1, "HOST_PRIVILEGE_NOT_PENDING"))
            store.revoke_cli()

            pending = store.request_cli()
            now_sec[0] += HOST_PRIVILEGE_PENDING_TTL_SEC
            self.assertEqual(store.get_status()["state"], "DISABLED")
            with self.assertRaises(SecurityBoundaryError) as ctx_exp:
                store.approve_cli(pending["pendingCode"])
            self.assertEqual(ctx_exp.exception.code, "HOST_PRIVILEGE_NOT_PENDING")
            grant = _approve_host_privilege(store, ttl_hours=2)
            self.assertEqual((grant["state"], grant["enabledVia"]), ("ENABLED", "ssh_approve"))
            now_sec[0] += 7200
            self.assertFalse(store.is_enabled())

            pending_code = store.request_cli()["pendingCode"]
            start_approve = threading.Barrier(2)

            def approve_once(client: HostPrivilegeStore) -> str:
                start_approve.wait(timeout=5)
                try:
                    return client.approve_cli(pending_code)["state"]
                except SecurityBoundaryError as exc:
                    return exc.code

            peer = HostPrivilegeStore(st_dir, wall_clock=lambda: now_sec[0], euid_getter=lambda: 0)
            with ThreadPoolExecutor(max_workers=2) as workers:
                outcomes = list(workers.map(approve_once, (store, peer)))
            self.assertCountEqual(outcomes, ["ENABLED", "HOST_PRIVILEGE_NOT_PENDING"])

    def test_host_privilege_http_challenge_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            st_dir = root / "dk-state"
            now_sec = [time.time()]
            monotonic_sec = [0.0]
            dk = self._make_backend(
                state_dir=st_dir, compose_dir=root / "dk-compose", pool_mount=root, owner_id="u10001",
                cmd_runner=lambda _a, _t: (0, "", ""), wall_clock=lambda: now_sec[0],
                monotonic_clock=lambda: monotonic_sec[0], host_privilege_euid_getter=lambda: 0,
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )
            ui_dir = root / "dk-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
            srv = DockerCtlHTTPServer(("127.0.0.1", 0), backend=dk, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
            start_test_server(srv)
            try:
                toks = _bootstrap_http_tokens(srv.server_address[1])
                get_h = {"X-Dockerctl-Session": toks["sess"]}
                post_h = {**get_h, "X-CSRF-Token": toks["csrf"]}

                base = f"{toks['base']}/api/host-privilege"
                with _NO_PROXY_OPEN(urllib.request.Request(base, headers=get_h), timeout=5) as resp:
                    self.assertEqual(json.load(resp)["hostPrivilege"]["state"], "DISABLED")

                def post(path: str, body: dict[str, Any], status: int = 200) -> dict[str, Any]:
                    actual, result = _http_post_json(f"{base}/{path}", body, post_h)
                    self.assertEqual(actual, status, (path, result))
                    return result

                def conflict(path: str, body: dict[str, Any], error: str) -> None:
                    self.assertEqual(post(path, body, 409)["errorCode"], "HOST_PRIVILEGE_" + error)

                def init(kind: str) -> dict[str, Any]:
                    challenge = post(kind + "/init", {})["challenge"]
                    issued = int(now_sec[0] * 1000)
                    self.assertEqual(challenge["kind"], kind)
                    self.assertEqual((challenge["issuedAtMs"], challenge["expiresAtMs"]), (issued, issued + 300_000))
                    self.assertEqual((challenge["ttlSec"], challenge["minDelaySec"]), (300, 3 if kind == "request" else 1))
                    self.assertEqual(uuid.UUID(challenge["challengeId"]).version, 4)
                    self.assertRegex(challenge["nonce"], r"^[0-9a-f]{64}$")
                    return {field: challenge[field] for field in ("challengeId", "nonce", "issuedAtMs")}

                for path in ("approve", "enable"):
                    post(path, {}, 404)
                self.assertEqual(_http_post_json(base + "/request/init", {}, get_h)[0], 403)
                post("request/init", {"unexpected": 1}, 400)
                conflict("request", {}, "CHALLENGE_INVALID")
                conflict("revoke/init", {}, "NOT_ENABLED")

                ticket = init("request")
                monotonic_sec[0] += 3
                conflict("request", ticket, "CONFIRMATION_REQUIRED")
                self.assertEqual(dk.get_host_privilege_status()["state"], "DISABLED")
                for _ in range(2):
                    self.assertEqual(post("request/confirm", {**ticket, "confirmed": True}), {"ok": True, "confirmed": True})
                self.assertEqual(post("request", ticket)["hostPrivilege"]["state"], "PENDING")
                conflict("request", ticket, "CHALLENGE_INVALID")
                conflict("request/init", {}, "ALREADY_PENDING")
                conflict("revoke/init", {}, "NOT_ENABLED")
                for _ in range(2):
                    self.assertEqual(post("pending/cancel", {})["hostPrivilege"]["state"], "DISABLED")

                for path, field, value in (
                    ("request", "challengeId", "other-id"), ("request", "issuedAtMs", False),
                    ("request/confirm", "nonce", None), ("request/confirm", "confirmed", False),
                    ("request/confirm", "confirmed", 1), ("request", "issuedAtMs", str(int(now_sec[0] * 1000))),
                    ("request", "issuedAtMs", float(int(now_sec[0] * 1000))),
                ):
                    with self.subTest(path=path, field=field, value=value):
                        ticket = init("request")
                        body = {**ticket, "confirmed": True} if path == "request/confirm" else ticket
                        conflict(path, {**body, field: value}, "CHALLENGE_INVALID")
                        conflict("request/confirm", {**ticket, "confirmed": True}, "CHALLENGE_INVALID")

                for expired_clock, path in ((monotonic_sec, "request/confirm"), (now_sec, "request")):
                    ticket = init("request")
                    expired_clock[0] += 300
                    body = {**ticket, "confirmed": True} if path == "request/confirm" else ticket
                    conflict(path, body, "CHALLENGE_EXPIRED")
                    conflict("request", ticket, "CHALLENGE_INVALID")

                expired = init("request")
                monotonic_sec[0] += 300
                self.assertEqual(post("request/cancel", expired), {"ok": True, "cancelled": True})

                old, current = init("request"), init("request")
                self.assertNotEqual(old["challengeId"], current["challengeId"])
                self.assertNotEqual(old["nonce"], current["nonce"])
                conflict("request/cancel", old, "CHALLENGE_INVALID")
                conflict("request", current, "CHALLENGE_INVALID")
                ticket = init("request")
                for _ in range(2):
                    self.assertEqual(post("request/cancel", ticket), {"ok": True, "cancelled": True})
                conflict("request", ticket, "CHALLENGE_INVALID")

                ticket = init("request")
                post("request/confirm", {**ticket, "confirmed": True})
                monotonic_sec[0] += 2.5
                conflict("request", ticket, "COUNTDOWN_NOT_ELAPSED")
                self.assertEqual(dk.get_host_privilege_status()["state"], "DISABLED")
                monotonic_sec[0] += 0.5
                pending = post("request", ticket)["hostPrivilege"]
                self.assertEqual((pending["state"], pending["pendingRemainingSec"]), ("PENDING", 600))
                self.assertIn("host-privilege approve --code " + pending["pendingCode"], pending["sshApproveCommand"])
                rc, _ = _host_privilege_cli(st_dir, "approve", "--code", pending["pendingCode"])
                self.assertEqual(rc, 0)
                with _NO_PROXY_OPEN(urllib.request.Request(f"{toks['base']}/api/overview", headers=get_h), timeout=5) as resp:
                    status = json.load(resp)["hostPrivilege"]
                self.assertEqual((status["state"], status["enabled"], status["pendingCode"]), ("ENABLED", True, ""))

                conflict("request/init", {}, "ALREADY_ENABLED")
                conflict("pending/cancel", {}, "ENABLED_REQUIRES_REVOKE")
                conflict("revoke", {}, "CHALLENGE_INVALID")
                ticket = init("revoke")
                conflict("request/confirm", {**ticket, "confirmed": True}, "CHALLENGE_INVALID")
                conflict("revoke", ticket, "CHALLENGE_INVALID")
                ticket = init("revoke")
                conflict("revoke", {**ticket, "nonce": "wrong"}, "CHALLENGE_INVALID")
                conflict("revoke", ticket, "CHALLENGE_INVALID")
                ticket = init("revoke")
                self.assertEqual(post("revoke/cancel", ticket), {"ok": True, "cancelled": True})
                conflict("revoke", ticket, "CHALLENGE_INVALID")
                ticket = init("revoke")
                monotonic_sec[0] += 0.5
                conflict("revoke", ticket, "COUNTDOWN_NOT_ELAPSED")
                self.assertTrue(dk.is_host_privilege_enabled())
                monotonic_sec[0] += 0.5
                self.assertEqual(post("revoke", ticket)["hostPrivilege"]["state"], "DISABLED")
                conflict("revoke", ticket, "CHALLENGE_INVALID")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_unified_compose_auditor_host_privilege_and_permanent_red_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            bak_root = pool_mount / "u10001" / "bak"
            data_root.mkdir(parents=True)
            bak_root.mkdir(parents=True)
            recorded_cmds: list[list[str]] = []
            existing_volumes: dict[str, dict[str, Any]] = {}

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                recorded_cmds.append(list(argv))
                if argv[1:3] == ["ps", "-a"]:
                    return 0, json.dumps({"ID": "ab" * 32, "Names": "miot_central,system-alias"}), ""
                if len(argv) >= 5 and argv[1:4] == ["volume", "inspect", "--format"]:
                    vid = argv[-1]
                    if vid in existing_volumes:
                        return 0, json.dumps(existing_volumes[vid]) + "\n", ""
                    return 1, "", f"no such volume: {vid}"
                return 0, "", ""

            st_dir = root / "dk-st"
            cmp_dir = root / "dk-cmp"
            out_of_sandbox_posix = "/opt/xmhub-nonexistent-host-bind"
            dk = self._make_backend(
                state_dir=st_dir,
                compose_dir=cmp_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                http_long_op_wait_sec=5.0,
                host_privilege_euid_getter=lambda: 0,
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )

            priv_yaml = (
                "name: host-app\n"
                "services:\n"
                "  portainer:\n"
                "    image: portainer/portainer-ce:latest\n"
                "    privileged: true\n"
                "    network_mode: host\n"
                "    hostname: nas-node\n"
                "    shm_size: 256m\n"
                "    cap_add:\n"
                "      - NET_ADMIN\n"
                "    security_opt:\n"
                "      - seccomp=unconfined\n"
                "    sysctls:\n"
                "      net.ipv4.ip_forward: '1'\n"
                "    devices:\n"
                "      - /dev/dri:/dev/dri\n"
                "    volumes_from:\n"
                "      - helper-sidecar\n"
                "    volumes:\n"
                "      - /var/run/docker.sock:/var/run/docker.sock\n"
                f"      - {out_of_sandbox_posix}:/host-custom:rw,rslave\n"
                "      - /nas/pool0/u10001/data/Apps/portainer:/data\n"
                "      - ext_shared:/ext\n"
                "    networks:\n"
                "      - lan_net\n"
                "volumes:\n"
                "  ext_shared:\n"
                "    external: true\n"
                "networks:\n"
                "  lan_net:\n"
                "    driver: macvlan\n"
                "    driver_opts:\n"
                "      parent: eth0\n"
            )

            with self.subTest("disabled_rejects_and_enabled_requires_confirm_without_side_effects"):
                with self.assertRaises(SecurityBoundaryError) as ctx_dis:
                    dk.start_compose_deploy_operation(stack_name="host-app", yaml_text=priv_yaml)
                self.assertEqual(ctx_dis.exception.status, 403)
                self.assertFalse((cmp_dir / "host-app").exists())

                _approve_host_privilege(dk.host_privilege)
                # Normal Compose under ENABLED deploys with ZERO extra confirmation (including dot-prefixed bind mount like .config)
                normal_yaml = "name: plain-ok\nservices:\n  web:\n    image: nginx:1.27\n    volumes:\n      - /nas/pool0/u10001/data/plain/.config:/etc/nginx/conf.d:ro\n"
                st_norm, norm_res = dk.start_compose_deploy_operation(stack_name="plain-ok", yaml_text=normal_yaml)
                self.assertEqual((st_norm, norm_res["stackName"]), (200, "plain-ok"))
                self.assertTrue((data_root / "plain" / ".config").is_dir())

                recorded_cmds.clear()
                ops_before = len(dk.list_operations())
                with self.assertRaises(dockerctl_service.HostPrivilegeConfirmationRequired) as ctx_409:
                    dk.start_compose_deploy_operation(stack_name="host-app", yaml_text=priv_yaml)
                cats = {f["category"] for f in ctx_409.exception.findings}
                self.assertEqual(
                    (ctx_409.exception.code, ctx_409.exception.status, cats),
                    (
                        "HOST_PRIVILEGE_CONFIRM_REQUIRED",
                        409,
                        {"privileged", "host_namespace", "host_devices", "kernel_capabilities_and_security", "host_bind_mounts", "external_resources"},
                    ),
                )
                # First 409 must leave ZERO side effects
                self.assertFalse((cmp_dir / "host-app").exists())
                self.assertFalse((data_root / "Apps" / "portainer").exists())
                self.assertEqual((len(dk.list_operations()), recorded_cmds), (ops_before, []))

                # Confirm deploy via HTTP returns full 409 on unconfirmed and 200 on confirmHostPrivilege=True
                ui_dir = root / "dk-ui"
                ui_dir.mkdir(parents=True)
                (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
                srv = DockerCtlHTTPServer(("127.0.0.1", 0), backend=dk, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
                start_test_server(srv)
                try:
                    toks = _bootstrap_http_tokens(srv.server_address[1])
                    hdrs = {"X-Dockerctl-Session": toks["sess"], "X-CSRF-Token": toks["csrf"]}
                    st409, body409 = _http_post_json(f"{toks['base']}/api/compose/up", {"stackName": "host-app", "yaml": priv_yaml}, hdrs)
                    self.assertEqual((st409, body409["errorCode"], body409["actionKind"]), (409, "HOST_PRIVILEGE_CONFIRM_REQUIRED", "compose_up"))
                    self.assertIn("miot_central", body409["warning"])

                    with mock.patch.object(dk.sandbox, "ensure_host_dir", wraps=dk.sandbox.ensure_host_dir) as spy_mkdir:
                        st200, body200 = _http_post_json(f"{toks['base']}/api/compose/up", {"stackName": "host-app", "yaml": priv_yaml, "confirmHostPrivilege": True}, hdrs)
                    self.assertEqual((st200, body200["stackName"]), (200, "host-app"))
                    ensured_dirs = [c.args[0] for c in spy_mkdir.call_args_list]
                    self.assertEqual(ensured_dirs, ["/nas/pool0/u10001/data/Apps/portainer"])
                finally:
                    srv.shutdown()
                    srv.server_close()

                # Out-of-sandbox paths are NEVER auto-mkdir'd; data pool path WAS created; AST preserved privileged features & locked create_host_path=False
                self.assertTrue((data_root / "Apps" / "portainer").is_dir())
                deployed_doc = json.loads((cmp_dir / "host-app" / "compose.yaml").read_text(encoding="utf-8"))
                self.assertTrue(deployed_doc["services"]["portainer"]["privileged"])
                self.assertEqual(deployed_doc["services"]["portainer"]["network_mode"], "host")
                self.assertEqual(deployed_doc["volumes"]["ext_shared"], {"external": True})
                portainer_vols = deployed_doc["services"]["portainer"]["volumes"]
                self.assertIn(
                    {"type": "bind", "source": "/var/run/docker.sock", "target": "/var/run/docker.sock", "bind": {"create_host_path": False}},
                    portainer_vols,
                )
                self.assertIn(
                    {"type": "bind", "source": out_of_sandbox_posix, "target": "/host-custom", "read_only": False, "bind": {"propagation": "rslave", "create_host_path": False}},
                    portainer_vols,
                )

                # Short/long bind syntax preserves selinux & consistency while locking create_host_path=False and rejecting nocopy/create_host_path=True
                bind_opt_findings: list[dict[str, Any]] = []
                rewritten_bind = json.loads(
                    dockerctl_service.audit_and_rewrite_compose_yaml(
                        "services:\n"
                        "  app:\n"
                        "    image: alpine:3.20\n"
                        "    volumes:\n"
                        f"      - {out_of_sandbox_posix}/short:/short:ro,z,delegated\n"
                        "      - type: bind\n"
                        f"        source: {out_of_sandbox_posix}/long\n"
                        "        target: /long\n"
                        "        consistency: cached\n"
                        "        bind:\n"
                        "          selinux: Z\n"
                        "          propagation: private\n",
                        dk.sandbox,
                        stack_name="bind-opts",
                        create_host_dirs=False,
                        allow_host_privilege=True,
                        out_host_privilege_findings=bind_opt_findings,
                    )
                )
                self.assertEqual(
                    rewritten_bind["services"]["app"]["volumes"],
                    [
                        {
                            "type": "bind",
                            "source": f"{out_of_sandbox_posix}/short",
                            "target": "/short",
                            "read_only": True,
                            "consistency": "delegated",
                            "bind": {"selinux": "z", "create_host_path": False},
                        },
                        {
                            "type": "bind",
                            "source": f"{out_of_sandbox_posix}/long",
                            "target": "/long",
                            "consistency": "cached",
                            "bind": {"propagation": "private", "selinux": "Z", "create_host_path": False},
                        },
                    ],
                )
                for bad_bind_yml in (
                    f"services:\n  app:\n    image: alpine:3.20\n    volumes:\n      - {out_of_sandbox_posix}:/bad:nocopy\n",
                    f"services:\n  app:\n    image: alpine:3.20\n    volumes:\n      - type: bind\n        source: {out_of_sandbox_posix}\n        target: /bad\n        bind:\n          create_host_path: true\n",
                    f"services:\n  app:\n    image: alpine:3.20\n    volumes:\n      - type: bind\n        source: {out_of_sandbox_posix}\n        target: /bad\n        bind:\n          selinux: invalid\n",
                    f"services:\n  app:\n    image: alpine:3.20\n    volumes:\n      - type: bind\n        source: {out_of_sandbox_posix}\n        target: /bad\n        consistency: invalid\n",
                ):
                    with self.assertRaises(SecurityBoundaryError) as ctx_bad_bind:
                        dockerctl_service.audit_and_rewrite_compose_yaml(
                            bad_bind_yml,
                            dk.sandbox,
                            stack_name="bad-bind",
                            create_host_dirs=False,
                            allow_host_privilege=True,
                        )
                    self.assertEqual(ctx_bad_bind.exception.code, "INVALID_VOLUME_SPEC")

            with self.subTest("permanent_hard_red_lines_remain_blocked_even_under_enabled"):
                try:
                    (data_root / "sym-docker").symlink_to("/data/docker")
                    (data_root / "sym-bak").symlink_to(bak_root)
                    has_sym = True
                except OSError:
                    has_sym = False

                red_cases: list[tuple[str, str]] = [
                    ("INVALID_COMPOSE_YAML", "services:\n  app:\n    image: alpine:3.20\n    privileged: typo\n"),
                    ("PROTECTED_CONTAINER", "services:\n  app:\n    image: alpine:3.20\n    pid: container:system-alias\n"),
                    ("PROTECTED_CONTAINER", "services:\n  app:\n    image: alpine:3.20\n    volumes_from:\n      - container:abababababab:ro\n"),
                    ("PROTECTED_CONTAINER", "services:\n  app:\n    image: alpine:3.20\n    container_name: miot_central\n"),
                    ("PROTECTED_CONTAINER", "services:\n  app:\n    image: alpine:3.20\n    network_mode: container:miot_central\n"),
                    ("PROTECTED_CONTAINER", "services:\n  app:\n    image: alpine:3.20\n    volumes_from:\n      - container:miot_central:ro\n"),
                    ("PROTECTED_HOST_PATH_DENIED", "services:\n  app:\n    image: alpine:3.20\n    volumes:\n      - /data/docker:/host-docker:ro\n"),
                    ("PROTECTED_HOST_PATH_DENIED", "services:\n  app:\n    image: alpine:3.20\n    volumes:\n      - //data/docker/containers:/c\n"),
                    ("PROTECTED_HOST_PATH_DENIED", "services:\n  app:\n    image: alpine:3.20\n    volumes:\n      - /nas/pool0/u10001/bak:/bak\n"),
                    ("PROTECTED_HOST_PATH_DENIED", "services:\n  app:\n    image: alpine:3.20\n    volumes:\n      - /nas/pool0/10001/bak/sub:/bak\n"),
                    ("PROTECTED_HOST_PATH_DENIED", "services:\n  app:\n    image: alpine:3.20\n    volumes:\n      - /nas/pool0/u10001/data/../bak:/bak\n"),
                    ("PROTECTED_HOST_PATH_DENIED", "services:\n  app:\n    image: alpine:3.20\n    volumes:\n      - vbak:/d\nvolumes:\n  vbak:\n    driver_opts:\n      type: none\n      o: bind\n      device: /nas/pool0/u10001/bak\n"),
                    ("COMPOSE_INTERPOLATION_DENIED", "services:\n  app:\n    image: alpine:3.20\n    environment:\n      - '${HOST_SECRET}'\n"),
                    ("UNSUPPORTED_COMPOSE_FIELD", "services:\n  app:\n    image: alpine:3.20\n    build: .\n"),
                ]
                if has_sym:
                    red_cases.extend([
                        ("PROTECTED_HOST_PATH_DENIED", "services:\n  app:\n    image: alpine:3.20\n    volumes:\n      - /nas/pool0/u10001/data/sym-docker:/d\n"),
                        ("PROTECTED_HOST_PATH_DENIED", "services:\n  app:\n    image: alpine:3.20\n    volumes:\n      - /nas/pool0/u10001/data/sym-bak:/b\n"),
                    ])
                for exp_code, bad_yml in red_cases:
                    with self.assertRaises(SecurityBoundaryError, msg=bad_yml) as ctx_red:
                        dk.deploy_compose_stack(stack_name="red-line", yaml_text=bad_yml, confirm_host_privilege=True)
                    self.assertEqual(ctx_red.exception.code, exp_code)

            with self.subTest("enabled_preserves_plain_volume_ownership_and_parent_dir_warnings"):
                findings: list[dict[str, Any]] = []
                pending_dirs: list[str] = []
                path = "/nas/pool0/u10001/data/preexisting"
                mounts = [
                    f"{path}:/a:Z",
                    {"type": "bind", "source": path + "-manual", "target": "/b",
                     "bind": {"propagation": "rshared", "create_host_path": False}},
                ]
                audit_and_rewrite_compose_yaml(
                    json.dumps({"services": {"app": {"image": "alpine", "volumes": mounts}}}),
                    dk.sandbox, allow_host_privilege=True, create_host_dirs=False,
                    out_pending_dirs=pending_dirs, out_host_privilege_findings=findings,
                )
                self.assertEqual(pending_dirs, [path])
                self.assertEqual(findings[0]["items"], [f"app: {path} -> /a:Z", f"app: {path}-manual -> /b:rshared"])
                existing_volumes["xmhub_plain-vol_appdata"] = {
                    "Labels": {"io.xiaomi.pluginhub.managed": "true", "io.xiaomi.pluginhub.stack": "other-stack", "io.xiaomi.pluginhub.owner": "u10001"},
                    "Options": {},
                }
                plain_vol_yaml = (
                    "name: plain-vol\n"
                    "services:\n"
                    "  app:\n"
                    "    image: alpine:3.20\n"
                    "    volumes:\n"
                    "      - appdata:/data\n"
                    "volumes:\n"
                    "  appdata:\n"
                )
                with self.assertRaises(SecurityBoundaryError) as ctx_unowned_en:
                    dk.deploy_compose_stack(stack_name="plain-vol", yaml_text=plain_vol_yaml)
                self.assertEqual(ctx_unowned_en.exception.code, "UNOWNED_DOCKER_VOLUME")

                volume = existing_volumes["xmhub_plain-vol_appdata"]
                volume["Labels"]["io.xiaomi.pluginhub.stack"] = "plain-vol"
                volume["Driver"] = "other-driver"
                with self.assertRaises(SecurityBoundaryError) as ctx_driver:
                    dk.deploy_compose_stack(stack_name="plain-vol", yaml_text=plain_vol_yaml)
                self.assertEqual(ctx_driver.exception.code, "SYSTEM_MOUNT_DENIED")

                existing_volumes["ext_bak_vol"] = {"Labels": {}, "Options": {"device": "/nas/pool0/u10001/bak"}}
                ext_bak_yaml = (
                    "name: ext-bak\n"
                    "services:\n"
                    "  app:\n"
                    "    image: alpine:3.20\n"
                    "    volumes:\n"
                    "      - ext_bak_vol:/ext\n"
                    "volumes:\n"
                    "  ext_bak_vol:\n"
                    "    external: true\n"
                )
                with self.assertRaises(SecurityBoundaryError) as ctx_ext_bak:
                    dk.deploy_compose_stack(stack_name="ext-bak", yaml_text=ext_bak_yaml, confirm_host_privilege=True)
                self.assertEqual(ctx_ext_bak.exception.code, "PROTECTED_HOST_PATH_DENIED")

                parent_yaml = (
                    "name: parent-warn\n"
                    "services:\n"
                    "  app:\n"
                    "    image: alpine:3.20\n"
                    "    volumes:\n"
                    "      - /data:/host-data:ro\n"
                    "      - /nas/pool0/u10001:/host-owner:ro\n"
                )
                with self.assertRaises(dockerctl_service.HostPrivilegeConfirmationRequired) as ctx_parent:
                    dk.deploy_compose_stack(stack_name="parent-warn", yaml_text=parent_yaml)
                hb_finding = next(f for f in ctx_parent.exception.findings if f["category"] == "host_bind_mounts")
                self.assertTrue(hb_finding["highRisk"])
                joined_hb = "\n".join(hb_finding["items"])
                self.assertIn("包含受保护路径 /data/docker", joined_hb)
                self.assertIn("包含受保护路径 /nas/pool0/*/bak", joined_hb)

            with self.subTest("ordinary_looking_plan_rechecks_live_volume_ownership_after_revoke"):
                enabled = [True]
                orig_probe = dk._probe_compose_engine
                def revoke_after_probe():
                    result = orig_probe()
                    enabled[0] = False
                    return result
                def check_volume(_stack, _doc, *, allow_host_privilege=False):
                    if not allow_host_privilege:
                        raise SecurityBoundaryError("UNOWNED_DOCKER_VOLUME", "synthetic changed ownership", 403)
                with mock.patch.object(dk, "is_host_privilege_enabled", side_effect=lambda: enabled[0]), \
                     mock.patch.object(dk, "_probe_compose_engine", side_effect=revoke_after_probe), \
                     mock.patch.object(dk, "_verify_compose_volume_ownership", side_effect=check_volume):
                    with self.assertRaises(SecurityBoundaryError) as lost:
                        dk.deploy_compose_stack(stack_name="ordinary", yaml_text="services:\n  app:\n    image: alpine:3.20")
                    self.assertEqual(lost.exception.code, "UNOWNED_DOCKER_VOLUME")

            with self.subTest("queued_host_privilege_deploy_aborts_if_revoked_before_execution"):
                queued_yaml = "name: queued-priv\nservices:\n  app:\n    image: alpine:3.20\n    privileged: true\n"
                recorded_cmds.clear()
                # Hold stack lock while queuing async operation, revoke BEFORE worker enters lock
                with dk._get_stack_lock("queued-priv"):
                    st_q, q_acc = dk.start_compose_deploy_operation(
                        stack_name="queued-priv",
                        yaml_text=queued_yaml,
                        confirm_host_privilege=True,
                        wait_timeout_sec=0.0,
                    )
                    self.assertEqual((st_q, q_acc["operationStatus"]), (202, "running"))
                    dk.host_privilege.revoke_cli()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    op_view = dk.get_operation(q_acc["operationId"])
                    if op_view["operationStatus"] != "running":
                        break
                    time.sleep(0.02)
                self.assertEqual((op_view["operationStatus"], op_view["errorCode"], op_view["errorStatus"]), ("failed", "PRIVILEGED_CONTAINER_DENIED", 403))
                self.assertFalse(any("-f" in c and "up" in c for c in recorded_cmds))
                self.assertFalse((cmp_dir / "queued-priv").exists())

    def test_custom_compose_engine_three_tier_digest_and_revocation(self) -> None:
        hdr_off = bytearray(64)
        hdr_off[0:4], hdr_off[4], hdr_off[5], hdr_off[18:20] = b"\x7fELF", 2, 1, (183).to_bytes(2, "little")
        off_elf = bytes(hdr_off)
        off_sha = hashlib.sha256(off_elf).hexdigest()

        hdr_cust = bytearray(hdr_off)
        hdr_cust[63] = 0x42
        cust_elf = bytes(hdr_cust)
        cust_sha = hashlib.sha256(cust_elf).hexdigest()

        hdr_cust2 = bytearray(hdr_cust)
        hdr_cust2[62] = 0x99
        cust_elf_2 = bytes(hdr_cust2)
        cust_sha_2 = hashlib.sha256(cust_elf_2).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            st_dir, cmp_dir, bin_dir = root / "dk-st", root / "dk-cmp", root / "dk-bin"
            dl_calls = [0]
            dl_bytes = [cust_elf]
            smoke_calls: list[list[str]] = []
            deploy_cmds: list[list[str]] = []

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if len(argv) == 2 and argv[1] == "version":
                    smoke_calls.append(list(argv))
                    return 0, "Docker Compose version v2.41.0-custom\n", ""
                if "-f" in argv and "up" in argv:
                    deploy_cmds.append(list(argv))
                return 0, "", ""

            def fake_dl(url: str, dest_tmp: Path, _max_bytes: int) -> tuple[str, int, str]:
                dl_calls[0] += 1
                data = dl_bytes[0]
                dest_tmp.write_bytes(data)
                return hashlib.sha256(data).hexdigest(), len(data), url

            dk = self._make_backend(
                state_dir=st_dir,
                compose_dir=cmp_dir,
                compose_bin_dir=bin_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                compose_downloader=fake_dl,
                http_long_op_wait_sec=5.0,
                trusted_compose_sha256s={off_sha},
                host_privilege_euid_getter=lambda: 0,
                native_compose_plugin_finder=lambda: None,
                external_compose_which=lambda: None,
            )
            cust_url = "https://mirror.example.com/docker-compose-custom"
            normal_yaml = "services:\n  app:\n    image: alpine:3.20\n"

            # Tier 1: official trusted digest via custom mirror works in DISABLED with zero confirmation
            dl_bytes[0] = off_elf
            r_t1 = dk.install_compose_engine(source_mode="custom", custom_url=cust_url, expected_sha256="")
            self.assertEqual((r_t1["digestTrustSource"], r_t1["composeEngine"]["managedDigestTrustSource"]), ("official_trusted", "official_trusted"))
            dk.uninstall_compose_engine()

            # Tier 2: user-provided non-official sha256 -> DISABLED=403 (0 dl, 0 smoke), ENABLED=409 (0 dl, 0 smoke), confirmed=OK
            dl_bytes[0] = cust_elf
            smoke_calls.clear(); dl_calls[0] = 0
            with self.assertRaises(SecurityBoundaryError) as ctx_d2:
                dk.install_compose_engine(source_mode="custom", custom_url=cust_url, expected_sha256=cust_sha)
            self.assertEqual((ctx_d2.exception.code, dl_calls[0], smoke_calls), ("COMPOSE_UNTRUSTED_DIGEST", 0, []))

            _approve_host_privilege(dk.host_privilege)
            with self.assertRaises(dockerctl_service.HostPrivilegeConfirmationRequired) as ctx_c2:
                dk.install_compose_engine(source_mode="custom", custom_url=cust_url, expected_sha256=cust_sha)
            self.assertEqual((ctx_c2.exception.extra["digestTrustSource"], dl_calls[0], smoke_calls), ("host_privileged_user_sha256", 0, []))

            r_t2 = dk.install_compose_engine(source_mode="custom", custom_url=cust_url, expected_sha256=cust_sha, confirm_host_privilege=True)
            self.assertEqual((r_t2["digestTrustSource"], r_t2["composeEngine"]["managedRequiresHostPrivilege"]), ("host_privileged_user_sha256", True))
            dk.uninstall_compose_engine()

            # Tier 3: omitted sha256 with non-official binary -> DISABLED=400 without smoke; ENABLED unconfirmed=409 without smoke (+async poll); confirmed=OK
            dk.host_privilege.revoke_cli()
            smoke_calls.clear()
            with self.assertRaises(SecurityBoundaryError) as ctx_d3:
                dk.install_compose_engine(source_mode="custom", custom_url=cust_url, expected_sha256="")
            self.assertEqual((ctx_d3.exception.code, smoke_calls), ("COMPOSE_SHA256_MISMATCH", []))

            _approve_host_privilege(dk.host_privilege)
            with self.assertRaises(dockerctl_service.HostPrivilegeConfirmationRequired) as ctx_c3:
                dk.install_compose_engine(source_mode="custom", custom_url=cust_url, expected_sha256="")
            self.assertEqual(
                (ctx_c3.exception.extra["digestTrustSource"], ctx_c3.exception.extra["actualSha256"], smoke_calls),
                ("host_privileged_recorded_sha256", cust_sha, []),
            )
            with (
                mock.patch.object(dockerctl_service, "select_compose_download_sources", return_value=[DEFAULT_COMPOSE_ARM64_URL]),
                self.assertRaises(SecurityBoundaryError) as wrong_official,
            ):
                dk.install_compose_engine(source_mode="official")
            self.assertEqual((wrong_official.exception.code, smoke_calls), ("COMPOSE_SHA256_MISMATCH", []))

            # Observe the published failure and retry before the original worker can exit.
            request_accepted = threading.Event()
            failure_published = threading.Event()
            retry_finished = threading.Event()
            finish_error = dk._finish_operation_error

            def pause_after_publication(*args, **kwargs):
                request_accepted.wait()
                finish_error(*args, **kwargs)
                failure_published.set()
                retry_finished.wait()

            try:
                with mock.patch.object(dk, "_finish_operation_error", pause_after_publication):
                    st_async, acc_async = dk.start_compose_engine_install_operation(
                        source_mode="custom", custom_url=cust_url, expected_sha256="", wait_timeout_sec=0.0,
                    )
                    request_accepted.set()
                    self.assertEqual(st_async, 202)
                    self.assertTrue(failure_published.wait(timeout=3.0))

                op_async = dk.get_operation(acc_async["operationId"])
                self.assertEqual((op_async["operationStatus"], op_async["errorCode"], op_async["actualSha256"], op_async["digestTrustSource"], smoke_calls), ("failed", "HOST_PRIVILEGE_CONFIRM_REQUIRED", cust_sha, "host_privileged_recorded_sha256", []))
                with self.assertRaises(dockerctl_service.HostPrivilegeConfirmationRequired) as ctx_no_bind:
                    dk.install_compose_engine(source_mode="custom", custom_url=cust_url, expected_sha256="", confirm_host_privilege=True)
            finally:
                request_accepted.set()
                retry_finished.set()
            self.assertEqual((ctx_no_bind.exception.status, ctx_no_bind.exception.extra["actualSha256"], smoke_calls), (409, cust_sha, []))

            dl_bytes[0] = cust_elf_2
            with self.assertRaises(dockerctl_service.HostPrivilegeConfirmationRequired) as ctx_toctou:
                dk.install_compose_engine(source_mode="custom", custom_url=cust_url, expected_sha256="", confirm_host_privilege=True, confirmed_sha256=cust_sha)
            self.assertEqual(
                (
                    ctx_toctou.exception.status,
                    ctx_toctou.exception.extra["digestTrustSource"],
                    ctx_toctou.exception.extra["actualSha256"],
                    ctx_toctou.exception.extra["previousConfirmedSha256"],
                    smoke_calls,
                ),
                (409, "host_privileged_recorded_sha256", cust_sha_2, cust_sha, []),
            )

            # Matching confirmedSha256 via HTTP succeeds and locks recorded SHA-256
            dl_bytes[0] = cust_elf
            ui_dir = root / "dk-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
            srv = DockerCtlHTTPServer(("127.0.0.1", 0), backend=dk, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
            start_test_server(srv)
            try:
                toks = _bootstrap_http_tokens(srv.server_address[1])
                hdrs = {"X-Dockerctl-Session": toks["sess"], "X-CSRF-Token": toks["csrf"]}
                st_rec, b_rec = _http_post_json(
                    f"{toks['base']}/api/compose/engine/install",
                    {"sourceMode": "custom", "url": cust_url, "sha256": "", "confirmedSha256": cust_sha, "confirmHostPrivilege": True, "waitTimeoutSec": 5},
                    hdrs,
                )
                self.assertEqual((st_rec, b_rec["digestTrustSource"], b_rec["sha256"], b_rec["composeEngine"]["available"]), (200, "host_privileged_recorded_sha256", cust_sha, True))
            finally:
                srv.shutdown()
                srv.server_close()

            # A normal stack still requires a live grant when its selected engine is non-official.
            def revoke_during_probe(argv: list[str], timeout: float) -> tuple[int, str, str]:
                if argv[1:] == ["version"]:
                    dk.host_privilege.revoke_cli()
                return runner(argv, timeout)

            with mock.patch.object(dk, "cmd_runner", side_effect=revoke_during_probe):
                with self.assertRaises(SecurityBoundaryError) as during_probe:
                    dk.deploy_compose_stack(stack_name="revoked-mid-probe", yaml_text=normal_yaml)
            self.assertEqual((during_probe.exception.code, deploy_cmds), ("COMPOSE_ENGINE_UNTRUSTED", []))
            self.assertFalse((cmp_dir / "revoked-mid-probe").exists())

            # Revoked binary remains on disk and is excluded from subsequent probes.
            smoke_calls.clear(); deploy_cmds.clear()
            det_rev = dk.detect_compose_engine()
            self.assertEqual(
                (det_rev["managedInstalled"], det_rev["managedTrusted"], det_rev["managedRequiresHostPrivilege"], det_rev["managedDigestTrustSource"], smoke_calls),
                (True, False, True, "host_privileged_recorded_sha256", []),
            )
            self.assertTrue((bin_dir / "docker-compose").is_file())
            with self.assertRaises(SecurityBoundaryError) as ctx_block:
                dk.deploy_compose_stack(stack_name="blocked-rev", yaml_text=normal_yaml)
            self.assertEqual((ctx_block.exception.code, deploy_cmds), ("COMPOSE_ENGINE_UNTRUSTED", []))

            # Re-enabling restores non-official binary execution, but tampering on disk is rejected without updating metadata
            _approve_host_privilege(dk.host_privilege)
            self.assertTrue(dk.deploy_compose_stack(stack_name="restored-ok", yaml_text=normal_yaml)["ok"])
            (bin_dir / "docker-compose").write_bytes(b"#!/bin/sh\necho pwned\n")
            meta_before = dk.compose_meta_file.read_text(encoding="utf-8")
            det_tamper = dk.detect_compose_engine()
            self.assertEqual((det_tamper["managedTrusted"], det_tamper["managedDigestTrustSource"], dk.compose_meta_file.read_text(encoding="utf-8")), (False, "untrusted", meta_before))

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
                    mock.patch.object(dockerctl_service.http.client, "HTTPSConnection", _FakeHttpsConn),
                    mock.patch.object(dockerctl_service.ssl, "create_default_context", return_value=object()),
                    mock.patch.object(
                        dockerctl_service,
                        "validate_compose_download_url",
                        return_value=("https://93.184.216.34/bin", "93.184.216.34", 443, "/bin", [("93.184.216.34", 443)]),
                    ),
                ):
                    sha_d, n_d, _ = dockerctl_service.download_compose_binary_to_file(
                        "https://93.184.216.34/bin",
                        root / "tmp-det",
                        progress_cb=lambda done, tot: ticks_det.append((done, tot)),
                    )
                    current_resp[0] = _FakeResp([b"hello world"], None)
                    _, n_i, _ = dockerctl_service.download_compose_binary_to_file(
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
                mock.patch.object(dockerctl_service, "select_compose_download_sources", return_value=[DEFAULT_COMPOSE_ARM64_URL]),
                mock.patch.object(dockerctl_service, "DEFAULT_COMPOSE_ARM64_SHA256", release_sha),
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
                    dockerctl_service,
                    "save_operation_state_snapshot",
                    wraps=dockerctl_service.save_operation_state_snapshot,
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
                        dockerctl_service,
                        "save_operation_state_snapshot",
                        wraps=dockerctl_service.save_operation_state_snapshot,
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
                        dockerctl_service,
                        "save_operation_state_snapshot",
                        wraps=dockerctl_service.save_operation_state_snapshot,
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
                    self.assertEqual(dockerctl_service._strip_docker_io_prefix(raw_repo), expected)

    @staticmethod
    def _build_fake_engine(
        containers: dict[str, dict[str, Any]],
        images: dict[str, dict[str, Any]],
        *,
        health_sequence: list[dict[str, Any]] | None = None,
        fail_create_with: DockerEngineApiError | None = None,
        fail_connect_with: DockerEngineApiError | None = None,
    ) -> Any:
        import copy as _copy

        class _FakeEngine(DockerEngineClient):
            def __init__(self) -> None:
                super().__init__(socket_path="/fake/docker.sock")
                self.containers: dict[str, dict[str, Any]] = {
                    cid: _copy.deepcopy(data) for cid, data in containers.items()
                }
                self.images: dict[str, dict[str, Any]] = {
                    ref: _copy.deepcopy(data) for ref, data in images.items()
                }
                self.calls: list[tuple[str, Any]] = []
                self.health_sequence = list(health_sequence or [])
                self.fail_create_with = fail_create_with
                self.fail_connect_with = fail_connect_with
                self._seq = 0

            def _find_container(self, ref: str) -> dict[str, Any]:
                cleaned = ref.strip().lstrip("/")
                if cleaned in self.containers:
                    return self.containers[cleaned]
                for cid, data in self.containers.items():
                    name = str(data.get("Name") or "").lstrip("/")
                    if cleaned == name or cid.startswith(cleaned):
                        return data
                raise DockerEngineApiError(404, f"No such container: {ref}", f"/containers/{ref}/json")

            def inspect_container(self, ref: str) -> dict[str, Any]:
                c = self._find_container(ref)
                if (
                    self.health_sequence
                    and c.get("_created_for_upgrade")
                    and (c.get("State") or {}).get("Running")
                ):
                    nxt = _copy.deepcopy(self.health_sequence.pop(0))
                    if "RestartCount" in nxt:
                        c["RestartCount"] = nxt.pop("RestartCount")
                    c["State"] = nxt
                self.calls.append(("inspect_container", ref))
                return _copy.deepcopy(c)

            def inspect_image(self, ref: str) -> dict[str, Any]:
                self.calls.append(("inspect_image", ref))
                if ref in self.images:
                    return _copy.deepcopy(self.images[ref])
                for img in self.images.values():
                    if img.get("Id") == ref:
                        return _copy.deepcopy(img)
                raise DockerEngineApiError(404, f"No such image: {ref}", f"/images/{ref}/json")

            def stop_container(self, cid: str, timeout_sec: int = 15) -> None:
                self.calls.append(("stop_container", cid))
                c = self._find_container(cid)
                c.setdefault("State", {})["Running"] = False
                c["State"]["Status"] = "exited"

            def rename_container(self, cid: str, new_name: str) -> None:
                self.calls.append(("rename_container", (cid, new_name)))
                c = self._find_container(cid)
                clean_new = new_name.strip().lstrip("/")
                for other_id, other in self.containers.items():
                    if other_id != c["Id"] and str(other.get("Name") or "").lstrip("/") == clean_new:
                        raise DockerEngineApiError(409, f"Conflict. The container name \"/{clean_new}\" is already in use", "/containers/rename")
                c["Name"] = f"/{clean_new}"

            def create_container(self, name: str, body: dict[str, Any]) -> str:
                self.calls.append(("create_container", (name, _copy.deepcopy(body))))
                if self.fail_create_with is not None:
                    raise self.fail_create_with
                clean_name = name.strip().lstrip("/")
                for other in self.containers.values():
                    if str(other.get("Name") or "").lstrip("/") == clean_name:
                        raise DockerEngineApiError(409, f"Conflict. The container name \"/{clean_name}\" is already in use", "/containers/create")
                self._seq += 1
                new_id = f"{self._seq:064x}"
                img_data = self.images.get(body["Image"])
                img_id = (img_data or {}).get("Id", "sha256:newdefault")
                img_cfg = _copy.deepcopy((img_data or {}).get("Config") or {})
                merged_cfg = {**img_cfg, **{k: v for k, v in body.items() if k not in ("HostConfig", "NetworkingConfig")}}
                if "Labels" in body or "Labels" in img_cfg:
                    merged_cfg["Labels"] = {**(img_cfg.get("Labels") or {}), **(body.get("Labels") or {})}
                if "Healthcheck" in body:
                    merged_cfg["Healthcheck"] = _copy.deepcopy(body["Healthcheck"])
                networks: dict[str, Any] = {}
                endpoints = ((body.get("NetworkingConfig") or {}).get("EndpointsConfig") or {})
                for net_name, ep_cfg in endpoints.items():
                    networks[net_name] = {**_copy.deepcopy(ep_cfg), "NetworkID": f"net-{net_name}"}
                self.containers[new_id] = {
                    "Id": new_id,
                    "Name": f"/{clean_name}",
                    "Image": img_id,
                    "RestartCount": 0,
                    "Config": merged_cfg,
                    "HostConfig": _copy.deepcopy(body.get("HostConfig") or {}),
                    "NetworkSettings": {"Networks": networks},
                    "State": {"Running": False, "Status": "created", "Restarting": False, "Dead": False, "OOMKilled": False, "ExitCode": 0},
                    "_created_for_upgrade": True,
                }
                return new_id

            def connect_network(self, network: str, container_id: str, endpoint_config: dict[str, Any]) -> None:
                self.calls.append(("connect_network", (network, container_id, _copy.deepcopy(endpoint_config))))
                if self.fail_connect_with is not None:
                    raise self.fail_connect_with
                c = self._find_container(container_id)
                c.setdefault("NetworkSettings", {}).setdefault("Networks", {})[network] = {
                    **_copy.deepcopy(endpoint_config),
                    "NetworkID": f"net-{network}",
                }

            def start_container(self, cid: str) -> None:
                self.calls.append(("start_container", cid))
                c = self._find_container(cid)
                has_hc = bool(((c.get("Config") or {}).get("Healthcheck") or {}).get("Test"))
                state: dict[str, Any] = {
                    "Running": True,
                    "Status": "running",
                    "Restarting": False,
                    "Dead": False,
                    "OOMKilled": False,
                    "RestartCount": 0,
                    "ExitCode": 0,
                }
                if has_hc:
                    state["Health"] = {"Status": "starting"}
                c["State"] = state

            def remove_container(self, cid: str, *, force: bool = True) -> None:
                self.calls.append(("remove_container", (cid, force, "v=0")))
                c = self._find_container(cid)
                self.containers.pop(c["Id"], None)

        return _FakeEngine()

    def test_container_upgrade_guards_and_list_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            containers_seed = {
                "a" * 64: {
                    "Id": "a" * 64,
                    "Name": "/miot_central",
                    "Image": "sha256:miot1",
                    "Config": {"Image": "registry.mi.com/miot:1", "Labels": {}},
                    "HostConfig": {"NetworkMode": "bridge", "RestartPolicy": {"Name": "always"}},
                    "State": {"Running": True, "Status": "running"},
                },
                "b" * 64: {
                    "Id": "b" * 64,
                    "Name": "/xiaomi-hub-qbittorrent",
                    "Image": "sha256:qb1",
                    "Config": {"Image": "lscr.io/linuxserver/qbittorrent:5.0", "Labels": {"com.xiaomi-nas-plugin-hub.managed": "true"}},
                    "HostConfig": {"NetworkMode": "bridge", "RestartPolicy": {"Name": "unless-stopped"}},
                    "State": {"Running": True, "Status": "running"},
                },
                "c" * 64: {
                    "Id": "c" * 64,
                    "Name": "/legacy-managed",
                    "Image": "sha256:leg1",
                    "Config": {"Image": "busybox:latest", "Labels": {"io.xiaomi.pluginhub.managed": "true"}},
                    "HostConfig": {"NetworkMode": "bridge", "RestartPolicy": {"Name": "no"}},
                    "State": {"Running": False, "Status": "exited"},
                },
                "d" * 64: {
                    "Id": "d" * 64,
                    "Name": "/compose-app",
                    "Image": "sha256:cmp1",
                    "Config": {"Image": "nginx:alpine", "Labels": {"com.docker.compose.project": "media-stack"}},
                    "HostConfig": {"NetworkMode": "bridge", "RestartPolicy": {"Name": "unless-stopped"}},
                    "State": {"Running": True, "Status": "running"},
                },
                "e" * 64: {
                    "Id": "e" * 64,
                    "Name": "/portainer",
                    "Image": "sha256:port1",
                    "Config": {"Hostname": "eeeeeeeeeeee", "Image": "portainer/portainer-ce:lts", "Labels": {}},
                    "HostConfig": {"NetworkMode": "default", "Binds": ["/var/run/docker.sock:/var/run/docker.sock"], "RestartPolicy": {"Name": "always"}},
                    "State": {"Running": True, "Status": "running"},
                },
                "f" * 64: {
                    "Id": "f" * 64,
                    "Name": "/app-upgrade-bak-123456",
                    "Image": "sha256:old1",
                    "Config": {"Image": "alpine:3.19", "Labels": {}},
                    "HostConfig": {"NetworkMode": "bridge", "RestartPolicy": {"Name": "no"}},
                    "State": {"Running": False, "Status": "exited"},
                },
            }
            containers_seed["c" * 64]["State"] = {"Running": True, "Status": "paused"}
            fake_engine = self._build_fake_engine(containers_seed, {})

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                args = argv[1:]
                if args[0] == "ps":
                    rows = [
                        {"ID": cid, "Names": c["Name"].lstrip("/"), "Image": c["Config"]["Image"], "State": c["State"]["Status"], "Status": "Up", "Ports": ""}
                        for cid, c in containers_seed.items()
                    ]
                    return 0, "\n".join(json.dumps(r) for r in rows), ""
                if args[0] == "stats":
                    return 0, "", ""
                if args[:2] == ["container", "inspect"]:
                    lines = [
                        json.dumps({"id": "a" * 64, "restartPolicy": "always", "labels": {}, "image": "", "mounts": [], "networks": {}}),
                        json.dumps({"id": "b" * 64, "restartPolicy": "unless-stopped", "labels": {"com.xiaomi-nas-plugin-hub.managed": "true"}, "image": "", "mounts": [], "networks": {}}),
                        json.dumps({"id": "c" * 64, "restartPolicy": "no", "labels": {"io.xiaomi.pluginhub.managed": "true"}, "image": "", "mounts": [], "networks": {}}),
                        json.dumps({"id": "d" * 64, "restartPolicy": "unless-stopped", "labels": {"com.docker.compose.project": "media-stack"}, "image": "", "mounts": [], "networks": {}}),
                        json.dumps({"id": "e" * 64, "restartPolicy": "always", "labels": {}, "image": "", "mounts": [], "networks": {}}),
                        json.dumps({"id": "f" * 64, "restartPolicy": "no", "labels": {}, "image": "", "mounts": [], "networks": {}}),
                    ]
                    return 0, "\n".join(lines) + "\n", ""
                return 0, "", ""

            dk = self._make_backend(
                state_dir=root / "state",
                compose_dir=root / "compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                engine_client=fake_engine,
            )
            listed = {c["name"]: c for c in dk.list_containers()}
            self.assertEqual(listed["legacy-managed"]["state"], "paused")
            self.assertEqual((listed["miot_central"]["upgradeSupported"], listed["miot_central"]["composeProject"]), (False, ""))
            self.assertEqual((listed["xiaomi-hub-qbittorrent"]["managedByHub"], listed["xiaomi-hub-qbittorrent"]["upgradeSupported"]), (True, False))
            self.assertEqual((listed["legacy-managed"]["managedByHub"], listed["legacy-managed"]["upgradeSupported"]), (True, False))
            self.assertEqual((listed["compose-app"]["composeProject"], listed["compose-app"]["upgradeSupported"]), ("media-stack", False))
            self.assertEqual((listed["portainer"]["composeProject"], listed["portainer"]["upgradeSupported"]), ("", True))
            self.assertEqual(listed["app-upgrade-bak-123456"]["upgradeSupported"], False)

            for ref, expected_code, expected_status in (
                ("miot_central", "PROTECTED_CONTAINER", 403),
                ("aaaaaaaaaaaa", "PROTECTED_CONTAINER", 403),
                ("xiaomi-hub-qbittorrent", "MANAGED_PLUGIN_CONTAINER", 403),
                ("legacy-managed", "MANAGED_PLUGIN_CONTAINER", 403),
                ("compose-app", "COMPOSE_CONTAINER_UNSUPPORTED", 409),
                ("app-upgrade-bak-123456", "UPGRADE_BACKUP_CONTAINER", 409),
            ):
                with self.assertRaises(SecurityBoundaryError) as ctx_err:
                    dk.start_container_upgrade_operation(container_id=ref)
                self.assertEqual((ctx_err.exception.code, ctx_err.exception.status), (expected_code, expected_status))

    def test_container_upgrade_up_to_date_and_high_risk_no_ssh_via_http(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            old_portainer_id = "e" * 64
            portainer_seed = {
                old_portainer_id: {
                    "Id": old_portainer_id,
                    "Name": "/portainer",
                    "Image": "sha256:portold",
                    "Config": {
                        "Hostname": "eeeeeeeeeeee",
                        "Image": "portainer/portainer-ce:lts",
                        "Entrypoint": ["/portainer"],
                        "Env": ["OLD_DEFAULT=1", "CUSTOM_PORTAINER=keep"],
                        "ExposedPorts": {"9000/tcp": {}, "9443/tcp": {}},
                        "Volumes": {"/data": {}},
                        "Labels": {"io.portainer.server": "true", "user.custom": "yes"},
                    },
                    "HostConfig": {
                        "NetworkMode": "default",
                        "Binds": ["portainer_data:/data", "/var/run/docker.sock:/var/run/docker.sock"],
                        "PortBindings": {"9443/tcp": [{"HostIp": "", "HostPort": "9443"}]},
                        "RestartPolicy": {"Name": "always"},
                    },
                    "NetworkSettings": {"Networks": {"bridge": {"NetworkID": "n1", "IPAddress": "172.17.0.3"}}},
                    "State": {"Running": True, "Status": "running"},
                }
            }
            images_seed = {
                "sha256:portold": {
                    "Id": "sha256:portold",
                    "Config": {
                        "Entrypoint": ["/portainer"],
                        "Env": ["OLD_DEFAULT=1"],
                        "ExposedPorts": {"9000/tcp": {}, "9443/tcp": {}},
                        "Volumes": {"/data": {}},
                        "Labels": {"io.portainer.server": "true"},
                    },
                },
                "portainer/portainer-ce:lts": {
                    "Id": "sha256:portold",
                    "Config": {"Entrypoint": ["/portainer"]},
                },
                "portainer/portainer-ce:2.21.5": {
                    "Id": "sha256:portnew",
                    "Config": {
                        "Entrypoint": ["/portainer"],
                        "Env": ["NEW_DEFAULT=2"],
                        "ExposedPorts": {"9000/tcp": {}, "9443/tcp": {}},
                        "Labels": {"io.portainer.server": "true", "org.opencontainers.image.version": "2.21.5"},
                    },
                },
            }
            fake_engine = self._build_fake_engine(portainer_seed, images_seed)
            fake_mono = [0.0]

            def fake_sleep(dt: float) -> None:
                fake_mono[0] += dt

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                args = argv[1:]
                if args[0] == "pull":
                    return 0, f"Status: Downloaded newer image for {args[1]}\n", ""
                if args[0] == "ps":
                    rows = [
                        {"ID": cid, "Names": c["Name"].lstrip("/"), "Image": c["Config"]["Image"], "State": c["State"]["Status"], "Status": "Up", "Ports": ""}
                        for cid, c in fake_engine.containers.items()
                    ]
                    return 0, "\n".join(json.dumps(r) for r in rows), ""
                if args[0] == "stats":
                    return 0, "", ""
                if args[:2] == ["container", "inspect"]:
                    return 0, "\n".join(
                        json.dumps({"id": cid, "restartPolicy": "always", "labels": {}, "image": "", "mounts": [], "networks": {}})
                        for cid in fake_engine.containers
                    ), ""
                return 0, "", ""

            dk = self._make_backend(
                state_dir=root / "state",
                compose_dir=root / "compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                engine_client=fake_engine,
                monotonic_clock=lambda: fake_mono[0],
                sleep_fn=fake_sleep,
                upgrade_poll_interval_sec=5.0,
                no_healthcheck_stability_sec=15.0,
            )
            self.assertFalse(dk.is_host_privilege_enabled())

            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
            with DockerCtlHTTPServer(("127.0.0.1", 0), backend=dk, ui_dir=ui_dir, trusted_proxy=True) as srv:
                start_test_server(srv)
                try:
                    toks = _bootstrap_http_tokens(srv.server_port)
                    hdrs = {"X-Dockerctl-Session": toks["sess"], "X-CSRF-Token": toks["csrf"]}

                    # High-risk container returns 409 requiring UI confirmation (without requiring root SSH host-privilege).
                    st_409, b_409 = _http_post_json(f"{toks['base']}/api/containers/upgrade", {"id": "portainer"}, hdrs)
                    self.assertEqual((st_409, b_409["errorCode"]), (409, "UPGRADE_HIGH_RISK_CONFIRM_REQUIRED"))
                    self.assertTrue(any(f["category"] == "host_bind_mounts" for f in b_409["findings"]))
                    self.assertIn("回滚", b_409["volumeWarning"])

                    # Same digest -> upToDate no-op with zero container downtime.
                    st_noop, b_noop = _http_post_json(
                        f"{toks['base']}/api/containers/upgrade",
                        {"id": "portainer", "confirmHighRiskUpgrade": True},
                        hdrs,
                    )
                    self.assertEqual((st_noop, b_noop["upToDate"], b_noop["recreated"]), (200, True, False))
                    self.assertFalse(any(c[0] in ("stop_container", "rename_container", "create_container") for c in fake_engine.calls))

                    # New tag -> full recreate without host-privilege enabled, omits auto Hostname, retains old image & deletes backup (v=0).
                    st_up, b_up = _http_post_json(
                        f"{toks['base']}/api/containers/upgrade",
                        {"id": "portainer", "targetImage": "portainer/portainer-ce:2.21.5", "confirmHighRiskUpgrade": True},
                        hdrs,
                    )
                    self.assertEqual((st_up, b_up["recreated"], b_up["oldImageRetained"]), (200, True, True))
                    self.assertEqual(b_up["healthVerificationMode"], "running_stability_15s")
                    self.assertIn("15 秒稳定运行", b_up["healthVerificationSummary"])
                    new_c = fake_engine.inspect_container("portainer")
                    self.assertNotIn("Hostname", {k: v for k, v in (new_c["Config"] or {}).items() if v == "eeeeeeeeeeee"})
                    self.assertEqual(
                        new_c["Config"]["Labels"],
                        {"io.portainer.server": "true", "user.custom": "yes", "org.opencontainers.image.version": "2.21.5"},
                    )
                    self.assertEqual(new_c["Config"]["Env"], ["CUSTOM_PORTAINER=keep"])
                    self.assertNotIn(old_portainer_id, fake_engine.containers)
                    self.assertEqual(dk.list_pending_container_upgrades(), [])
                    self.assertIn("sha256:portold", {img["Id"] for img in fake_engine.images.values()})
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_recreate_spec_healthcheck_rollback_and_stopped_container(self) -> None:
        # 1. Pure build_recreate_spec checks: multi-network, host network, anonymous volume preservation
        multi_old = {
            "Id": "1234567890abcdef" * 4,
            "Name": "/svc",
            "Image": "sha256:old",
            "Config": {
                "Hostname": "1234567890ab",
                "Image": "app:v1",
                "Env": ["IMG=1", "USER_VAR=abc"],
                "ExposedPorts": {"80/tcp": {}, "8080/tcp": {}},
                "Labels": {"img.lbl": "1", "custom.lbl": "keep"},
            },
            "HostConfig": {
                "NetworkMode": "net_a",
                "Binds": ["/nas/pool0/u10001/cfg:/cfg"],
                "PortBindings": {"8080/tcp": [{"HostPort": "8080"}]},
            },
            "Mounts": [
                {"Type": "volume", "Name": "anon_vol_123", "Destination": "/var/cache/app", "RW": True},
                {"Type": "bind", "Source": "/nas/pool0/u10001/cfg", "Destination": "/cfg", "RW": True},
            ],
            "NetworkSettings": {
                "Networks": {
                    "net_a": {"IPAddress": "172.20.0.2", "Aliases": ["1234567890ab", "svc-alias"], "IPAMConfig": {"IPv4Address": "172.20.0.10"}},
                    "net_b": {"EndpointID": "ep2", "Aliases": ["1234567890ab", "b-alias"], "IPAMConfig": {}},
                }
            },
        }
        multi_img = {
            "Id": "sha256:old",
            "Config": {"Env": ["IMG=1"], "ExposedPorts": {"80/tcp": {}}, "Labels": {"img.lbl": "1"}},
        }
        body, extras = build_recreate_spec(multi_old, multi_img, "app:v2")
        self.assertNotIn("Hostname", body)
        self.assertEqual(body["Env"], ["USER_VAR=abc"])
        self.assertEqual(body["Labels"], {"custom.lbl": "keep"})
        self.assertEqual(set(body["ExposedPorts"].keys()), {"8080/tcp"})
        self.assertIn("anon_vol_123:/var/cache/app", body["HostConfig"]["Binds"])
        self.assertEqual(
            body["NetworkingConfig"],
            {"EndpointsConfig": {"net_a": {"Aliases": ["svc-alias"], "IPAMConfig": {"IPv4Address": "172.20.0.10"}}}},
        )
        self.assertEqual(extras, [("net_b", {"Aliases": ["b-alias"]})])

        host_old = {
            "Id": "f" * 64,
            "Config": {"Hostname": "my-host", "MacAddress": "02:00:00:00:00:01"},
            "HostConfig": {"NetworkMode": "host"},
            "NetworkSettings": {"Networks": {"host": {}}},
        }
        host_body, host_extras = build_recreate_spec(host_old, None, "app:v2")
        self.assertNotIn("Hostname", host_body)
        self.assertNotIn("MacAddress", host_body)
        self.assertNotIn("NetworkingConfig", host_body)
        self.assertEqual(host_extras, [])

        # compute_healthcheck_timeout_sec bounds [60, 600]
        self.assertEqual(compute_healthcheck_timeout_sec({"Config": {}}), (False, 15.0))
        self.assertEqual(
            compute_healthcheck_timeout_sec({"Config": {"Healthcheck": {"Test": ["CMD", "true"], "Interval": 5_000_000_000, "Retries": 2}}}),
            (True, 60.0),
        )
        self.assertEqual(
            compute_healthcheck_timeout_sec({"Config": {"Healthcheck": {"Test": ["CMD", "true"], "StartPeriod": 300_000_000_000, "Interval": 200_000_000_000, "Retries": 3}}}),
            (True, 600.0),
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)

            # 2. HEALTHCHECK passing + HEALTHCHECK unhealthy rollback + stopped container recreate
            def make_backend_and_engine(seq: list[dict[str, Any]], *, running: bool = True, hc: dict[str, Any] | None = None):
                cid = "a" * 64
                c_seed = {
                    cid: {
                        "Id": cid,
                        "Name": "/web",
                        "Image": "sha256:v1",
                        "Config": {"Image": "nginx:1.26", "Labels": {}, **({"Healthcheck": hc} if hc else {})},
                        "HostConfig": {"NetworkMode": "bridge", "RestartPolicy": {"Name": "unless-stopped"}},
                        "NetworkSettings": {"Networks": {"bridge": {}}},
                        "State": {"Running": running, "Status": "running" if running else "exited"},
                    }
                }
                i_seed = {
                    "sha256:v1": {"Id": "sha256:v1", "Config": {}},
                    "nginx:1.27": {"Id": "sha256:v2", "Config": {**({"Healthcheck": hc} if hc else {})}},
                }
                eng = self._build_fake_engine(c_seed, i_seed, health_sequence=seq)
                clock = [0.0]
                bk = self._make_backend(
                    state_dir=root / f"st-{len(seq)}-{running}-{secrets.token_hex(3)}",
                    compose_dir=root / f"cmp-{secrets.token_hex(3)}",
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    cmd_runner=lambda argv, _t: (0, "ok\n", "") if argv[1] == "pull" else (0, "", ""),
                    engine_client=eng,
                    monotonic_clock=lambda: clock[0],
                    sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + dt),
                    upgrade_poll_interval_sec=5.0,
                    no_healthcheck_stability_sec=15.0,
                )
                return bk, eng, cid

            hc_spec = {"Test": ["CMD", "curl", "-f", "http://localhost"], "Interval": 10_000_000_000, "Retries": 3}

            # 2a. HEALTHCHECK healthy -> success
            bk_ok, eng_ok, cid_ok = make_backend_and_engine(
                [
                    {"Running": True, "Status": "running", "RestartCount": 0, "Health": {"Status": "starting"}},
                    {"Running": True, "Status": "running", "RestartCount": 0, "Health": {"Status": "healthy"}},
                ],
                hc=hc_spec,
            )
            res_ok = bk_ok.upgrade_container(container_id="web", target_image="nginx:1.27")
            self.assertEqual((res_ok["healthVerificationMode"], res_ok["recreated"]), ("healthcheck", True))
            self.assertNotIn(cid_ok, eng_ok.containers)

            # 2b. HEALTHCHECK unhealthy -> automatic rollback
            bk_bad, eng_bad, cid_bad = make_backend_and_engine(
                [
                    {"Running": True, "Status": "running", "RestartCount": 0, "Health": {"Status": "unhealthy"}},
                ],
                hc=hc_spec,
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_rb:
                bk_bad.upgrade_container(container_id="web", target_image="nginx:1.27")
            self.assertEqual((ctx_rb.exception.code, ctx_rb.exception.status), ("CONTAINER_UPGRADE_ROLLED_BACK", 502))
            self.assertIn(cid_bad, eng_bad.containers)
            self.assertEqual(eng_bad.containers[cid_bad]["Name"], "/web")
            self.assertTrue(eng_bad.containers[cid_bad]["State"]["Running"])
            self.assertEqual(bk_bad.list_pending_container_upgrades(), [])

            # 2c. No HEALTHCHECK crashes during 15s window -> automatic rollback
            bk_crash, eng_crash, cid_crash = make_backend_and_engine(
                [
                    {"Running": True, "Status": "running", "RestartCount": 0},
                    {"Running": False, "Status": "exited", "RestartCount": 1, "ExitCode": 1},
                ],
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_cr:
                bk_crash.upgrade_container(container_id="web", target_image="nginx:1.27")
            self.assertEqual(ctx_cr.exception.code, "CONTAINER_UPGRADE_ROLLED_BACK")
            self.assertEqual(eng_crash.containers[cid_crash]["Name"], "/web")

            # 2c-bis. Silent crash-loop staying Running=True with top-level RestartCount=1 -> automatic rollback
            bk_loop, eng_loop, cid_loop = make_backend_and_engine(
                [
                    {"Running": True, "Status": "running", "RestartCount": 0},
                    {"Running": True, "Status": "running", "RestartCount": 1},
                ],
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_loop:
                bk_loop.upgrade_container(container_id="web", target_image="nginx:1.27")
            self.assertEqual(ctx_loop.exception.code, "CONTAINER_UPGRADE_ROLLED_BACK")
            self.assertEqual(eng_loop.containers[cid_loop]["Name"], "/web")

            # Recreating a paused original as a running container would resume it
            # without the owner's consent. Leave the old instance untouched.
            bk, eng, old = make_backend_and_engine([])
            eng.containers[old]["State"] = {"Running": True, "Status": "paused", "Paused": True}
            with self.assertRaises(SecurityBoundaryError):
                bk.upgrade_container(container_id="web", target_image="nginx:1.27")
            self.assertEqual(list(eng.containers), [old])
            self.assertEqual((eng.containers[old]["Name"], eng.containers[old]["State"]["Status"]),
                             ("/web", "paused"))

            # 2d. Stopped container recreated in stopped state without start_container
            bk_stop, eng_stop, cid_stop = make_backend_and_engine([], running=False)
            res_stop = bk_stop.upgrade_container(container_id="web", target_image="nginx:1.27")
            self.assertEqual(res_stop["healthVerificationMode"], "stopped_recreated")
            self.assertFalse(any(call[0] == "start_container" for call in eng_stop.calls))
            self.assertNotIn(cid_stop, eng_stop.containers)
            # A concurrent start after create must not commit a stopped→running upgrade.
            bk, eng, old = make_backend_and_engine([], running=False)
            create = eng.create_container
            def create_then_start(name, body):
                cid = create(name, body)
                eng.start_container(cid)
                return cid
            with mock.patch.object(eng, "create_container", side_effect=create_then_start):
                with self.assertRaises(SecurityBoundaryError) as changed:
                    bk.upgrade_container(container_id="web", target_image="nginx:1.27")
            self.assertEqual(changed.exception.code, "CONTAINER_UPGRADE_ROLLED_BACK")
            self.assertEqual(list(eng.containers), [old])
            self.assertEqual((eng.containers[old]["Name"], eng.containers[old]["State"]["Running"]),
                             ("/web", False))
            # Docker applied "stop" but the success response was lost: retain the
            # transaction instead of claiming the old running state is intact.
            bk_lost, eng_lost, cid_lost = make_backend_and_engine([], running=True)
            stop = eng_lost.stop_container
            def lost_response(cid, timeout_sec=15):
                stop(cid, timeout_sec)
                raise TimeoutError("synthetic lost response")
            eng_lost.stop_container = lost_response
            with self.assertRaises(SecurityBoundaryError) as lost:
                bk_lost.upgrade_container(container_id="web", target_image="nginx:1.27")
            self.assertEqual(lost.exception.code, "CONTAINER_UPGRADE_RECOVERY_REQUIRED")
            self.assertEqual(bk_lost._load_all_container_upgrade_txs()[0]["originalContainerId"], cid_lost)

            # A rename can take effect before the response is lost. A partial
            # transaction flag cannot prove the old name is still in place.
            bk, eng, old = make_backend_and_engine([], running=True)
            rename = eng.rename_container
            def rename_then_timeout(cid, name):
                rename(cid, name)
                if name != "web":
                    raise SecurityBoundaryError("DAEMON_TIMEOUT", "synthetic timeout", 504)
            with mock.patch.object(eng, "rename_container", side_effect=rename_then_timeout):
                with self.assertRaises(SecurityBoundaryError) as rolled_back:
                    bk.upgrade_container(container_id="web", target_image="nginx:1.27")
            self.assertEqual(rolled_back.exception.code, "CONTAINER_UPGRADE_ROLLED_BACK")
            self.assertEqual((eng.containers[old]["Name"], eng.containers[old]["State"]["Running"]),
                             ("/web", True))
            self.assertEqual(bk.list_pending_container_upgrades(), [])

    def test_container_upgrade_interrupted_recovery_and_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            st_dir = root / "state"
            tx_dir = st_dir / "container-upgrades"
            tx_dir.mkdir(parents=True, exist_ok=True)
            orig_id = "1" * 64
            new_id = "2" * 64
            tx_id = "dk-upg-abcdef012345"
            atomic_write_private_json(
                tx_dir / f"{tx_id}.json",
                {
                    "transactionId": tx_id,
                    "operationId": "dk-op-999999abcdef",
                    "containerName": "jellyfin",
                    "backupContainerName": "jellyfin-upgrade-bak-111111",
                    "originalContainerId": orig_id,
                    "newContainerId": new_id,
                    "originalImage": "jellyfin/jellyfin:10.9",
                    "targetImage": "jellyfin/jellyfin:10.10",
                    "wasRunning": True,
                    "stoppedOld": True,
                    "renamedOld": True,
                    "stage": "verifying",
                    "updatedAtMs": 1000,
                    "lastError": "",
                },
                mode=0o600,
            )

            def make_recover_engine():
                return self._build_fake_engine(
                    {
                        orig_id: {
                            "Id": orig_id,
                            "Name": "/jellyfin-upgrade-bak-111111",
                            "Image": "sha256:oldj",
                            "Config": {"Image": "jellyfin/jellyfin:10.9", "Labels": {}},
                            "HostConfig": {"NetworkMode": "bridge", "RestartPolicy": {"Name": "unless-stopped"}},
                            "State": {"Running": False, "Status": "exited"},
                        },
                        new_id: {
                            "Id": new_id,
                            "Name": "/jellyfin",
                            "Image": "sha256:newj",
                            "Config": {"Image": "jellyfin/jellyfin:10.10", "Labels": {}},
                            "HostConfig": {"NetworkMode": "bridge", "RestartPolicy": {"Name": "unless-stopped"}},
                            "State": {"Running": True, "Status": "running"},
                        },
                    },
                    {},
                )

            eng1 = make_recover_engine()
            dk = self._make_backend(
                state_dir=st_dir,
                compose_dir=root / "compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=lambda _a, _t: (0, "", ""),
                engine_client=eng1,
            )
            overview = dk.get_overview()
            self.assertEqual(len(overview["pendingContainerUpgrades"]), 1)
            item = overview["pendingContainerUpgrades"][0]
            self.assertEqual((item["transactionId"], item["canRollback"], item["canFinalize"]), (tx_id, True, True))
            # Never auto-rolled back on startup!
            self.assertIn(new_id, eng1.containers)

            with self.assertRaises(SecurityBoundaryError) as ctx_pend:
                dk.start_container_upgrade_operation(container_id="jellyfin")
            self.assertEqual((ctx_pend.exception.code, ctx_pend.exception.status), ("UPGRADE_PENDING_RECOVERY", 409))

            # The dashboard submits IDs, not just names. Neither side of the
            # pending upgrade can be touched, even as part of a batch.
            unrelated_id = new_id[:11] + "f" * 53
            with mock.patch.object(dk, "cmd_runner", return_value=(0, "", "")) as runner:
                for action in ("stop", "remove"):
                    for target in (orig_id, orig_id[:12], new_id, new_id[:12]):
                        with self.subTest(action=action, target=target):
                            runner.reset_mock()
                            with self.assertRaises(SecurityBoundaryError) as pending:
                                dk.container_action(targets=[unrelated_id[:12], target], action=action)
                            self.assertEqual((pending.exception.code, pending.exception.status),
                                             ("UPGRADE_RECOVERY_PENDING", 409))
                            runner.assert_not_called()
                for target in (unrelated_id, unrelated_id[:12]):
                    self.assertTrue(dk.container_action(targets=[target], action="stop")["ok"])
                    runner.assert_any_call([dk.docker_bin, "stop", target], 30.0)

            # A deleted replacement may be followed by a new independent container
            # with the same displayed name; it must not be removed by recovery.
            foreign_id = "3" * 64
            foreign = dict(eng1.containers.pop(new_id), Id=foreign_id)
            eng1.containers[foreign_id] = foreign
            with self.assertRaises(SecurityBoundaryError) as conflict:
                dk.recover_container_upgrade(transaction_id=tx_id, action="rollback")
            self.assertEqual(conflict.exception.code, "RECOVERY_CONTAINER_CONFLICT")
            self.assertIn(foreign_id, eng1.containers)
            self.assertTrue((tx_dir / f"{tx_id}.json").exists())
            eng1.containers[new_id] = dict(eng1.containers.pop(foreign_id), Id=new_id)
            # Hold rollback inside the fake engine: a simultaneous finalize
            # must not delete the backup the first request is about to restore.
            entered, resume = threading.Event(), threading.Event()
            stop = eng1.stop_container
            def paused_stop(cid, timeout_sec):
                entered.set()
                self.assertTrue(resume.wait(5))
                return stop(cid, timeout_sec)
            with mock.patch.object(eng1, "stop_container", side_effect=paused_stop), ThreadPoolExecutor(1) as pool:
                first = pool.submit(dk.recover_container_upgrade, transaction_id=tx_id, action="rollback")
                try:
                    self.assertTrue(entered.wait(5))
                    with self.assertRaises(SecurityBoundaryError) as busy:
                        dk.recover_container_upgrade(transaction_id=tx_id, action="finalize")
                    self.assertEqual(busy.exception.status, 409)
                    self.assertIn(orig_id, eng1.containers)
                finally:
                    resume.set()
                rec_rb = first.result(timeout=5)
            self.assertEqual((rec_rb["action"], rec_rb["pendingContainerUpgrades"]), ("rollback", []))
            self.assertNotIn(new_id, eng1.containers)
            self.assertEqual(eng1.containers[orig_id]["Name"], "/jellyfin")
            self.assertTrue(eng1.containers[orig_id]["State"]["Running"])

            # Now test finalize action
            tx_id2 = "dk-upg-112233445566"
            atomic_write_private_json(
                tx_dir / f"{tx_id2}.json",
                {
                    "transactionId": tx_id2,
                    "operationId": "dk-op-112233abcdef",
                    "containerName": "jellyfin",
                    "backupContainerName": "jellyfin-upgrade-bak-111111",
                    "originalContainerId": orig_id,
                    "newContainerId": new_id,
                    "originalImage": "jellyfin/jellyfin:10.9",
                    "targetImage": "jellyfin/jellyfin:10.10",
                    "wasRunning": True,
                    "stage": "verifying",
                    "updatedAtMs": 2000,
                },
                mode=0o600,
            )
            eng2 = make_recover_engine()
            dk._engine_client = eng2
            # Only a 404 proves that a container is absent. A failed query is
            # retryable and cannot consume the transaction or remove a container.
            inspect = eng2.inspect_container
            def inspect_timeout(ref):
                if ref == orig_id:
                    raise SecurityBoundaryError("DAEMON_TIMEOUT", "synthetic timeout", 504)
                return inspect(ref)
            with mock.patch.object(eng2, "inspect_container", side_effect=inspect_timeout):
                with self.assertRaises(SecurityBoundaryError) as timeout:
                    dk.recover_container_upgrade(transaction_id=tx_id2, action="finalize")
                self.assertEqual(timeout.exception.code, "DAEMON_TIMEOUT")
                self.assertTrue((tx_dir / f"{tx_id2}.json").is_file())
                self.assertEqual(set(eng2.containers), {orig_id, new_id})
            # The displayed running state may already be stale when the owner clicks.
            new_state = eng2.containers[new_id]["State"]
            new_state.update(Running=True, Status="paused", Paused=True)
            with self.assertRaises(SecurityBoundaryError) as changed:
                dk.recover_container_upgrade(transaction_id=tx_id2, action="finalize")
            self.assertEqual(changed.exception.status, 409)
            self.assertEqual(set(eng2.containers), {orig_id, new_id})
            row, = dk.get_overview()["pendingContainerUpgrades"]
            self.assertEqual((row["newContainerState"], row["newContainerRunning"]), ("paused", False))
            new_state.update(Status="restarting", Paused=False, Restarting=True)
            with self.assertRaises(SecurityBoundaryError):
                dk.recover_container_upgrade(transaction_id=tx_id2, action="finalize", confirmed_state="paused")
            row, = dk.list_pending_container_upgrades()
            self.assertEqual((row["newContainerState"], row["canFinalize"]), ("restarting", True))
            # Docker 20.10 may already mark a container dead while removing it.
            # A stale confirmation for "dead" cannot authorize loss of the backup.
            new_state.update(Running=False, Status="removing", Restarting=False, Dead=True)
            row, = dk.list_pending_container_upgrades()
            self.assertEqual((row["newContainerState"], row["canFinalize"]), ("removing", False))
            with self.assertRaises(SecurityBoundaryError) as removing:
                dk.recover_container_upgrade(transaction_id=tx_id2, action="finalize", confirmed_state="dead")
            self.assertEqual((removing.exception.code, removing.exception.status), ("RECOVERY_STATE_CHANGED", 409))
            self.assertEqual(set(eng2.containers), {orig_id, new_id})
            self.assertTrue((tx_dir / f"{tx_id2}.json").is_file())
            new_state.update(Running=True, Status="restarting", Restarting=True, Dead=False)
            rec_fin = dk.recover_container_upgrade(transaction_id=tx_id2, action="finalize",
                                                   confirmed_state="restarting")
            self.assertEqual((rec_fin["action"], rec_fin["pendingContainerUpgrades"]), ("finalize", []))
            self.assertNotIn(orig_id, eng2.containers)
            self.assertEqual(eng2.containers[new_id]["Name"], "/jellyfin")
            self.assertTrue(eng2.containers[new_id]["State"]["Running"])

            # 3. Verify 429 PULL_IN_PROGRESS mutual exclusion when semaphore is held
            self.assertTrue(dk._pull_semaphore.acquire(timeout=0.01))
            try:
                with self.assertRaises(dockerctl_service.OperationConflictError) as ctx_busy:
                    dk.start_container_upgrade_operation(container_id="jellyfin")
                self.assertEqual((ctx_busy.exception.code, ctx_busy.exception.status), ("PULL_IN_PROGRESS", 429))
            finally:
                dk._pull_semaphore.release()

    def test_rollback_keeps_transaction_until_old_container_is_running_normally(self) -> None:
        for status, flag in (("restarting", "Restarting"), ("paused", "Paused"), ("running", "Dead")):
            with self.subTest(status=status, flag=flag), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                old, tx_id = "1" * 64, "dk-upg-111111111111"
                eng = self._build_fake_engine({
                    old: {"Id": old, "Name": "/web-backup",
                          "State": {"Running": True, "Status": status, flag: True}},
                }, {})
                dk = self._make_backend(state_dir=root / "state", compose_dir=root / "compose",
                                      pool_mount=root, owner_id="u10001", engine_client=eng,
                                      cmd_runner=lambda _args, _timeout: (0, "", ""))
                dk._save_container_upgrade_tx({"transactionId": tx_id, "containerName": "web",
                    "backupContainerName": "web-backup", "originalContainerId": old, "wasRunning": True})
                with self.assertRaises(SecurityBoundaryError) as failed:
                    dk.recover_container_upgrade(transaction_id=tx_id, action="rollback")
                self.assertEqual(failed.exception.code, "RECOVER_ROLLBACK_FAILED")
                self.assertTrue(dk._container_upgrade_tx_path(tx_id).is_file())
                self.assertEqual(eng.containers[old]["Name"], "/web")

                eng.containers[old]["State"] = {"Running": True, "Status": "running"}
                self.assertTrue(dk.recover_container_upgrade(transaction_id=tx_id, action="rollback")["ok"])
                self.assertFalse(dk._container_upgrade_tx_path(tx_id).exists())

    def test_pending_upgrade_inspect_failure_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            one, two = "dk-upg-111111111111", "dk-upg-222222222222"
            a, b, c = (digit * 64 for digit in "123")
            eng = self._build_fake_engine({
                a: {"Id": a, "Name": "/one", "State": {"Running": False, "Status": "exited"}},
                c: {"Id": c, "Name": "/two", "State": {"Running": True}},
            }, {})
            dk = self._make_backend(state_dir=root / "state", compose_dir=root / "compose",
                                  pool_mount=root, owner_id="u10001", engine_client=eng,
                                  cmd_runner=lambda _args, _timeout: (0, "", ""))
            for tx_id, name, orig_id, new_id in [(one, "one", a, ""), (two, "two", b, c)]:
                dk._save_container_upgrade_tx({"transactionId": tx_id, "containerName": name,
                                                "originalContainerId": orig_id, "newContainerId": new_id})
            inspect = eng.inspect_container
            def temporary_error(ref):
                if ref == b:
                    raise DockerEngineApiError(500, "temporarily unavailable", "/containers/inspect")
                return inspect(ref)
            with mock.patch.object(eng, "inspect_container", side_effect=temporary_error):
                rows = dk.get_overview()["pendingContainerUpgrades"]
                self.assertEqual([(r["transactionId"], r["canRollback"], r["canFinalize"]) for r in rows],
                                 [(one, True, False), (two, False, False)])
                self.assertTrue(rows[1]["inspectUnknown"])

                # A separate inspection fails after rollback; the committed action is still a success.
                with mock.patch.object(dk, "list_containers",
                                       side_effect=SecurityBoundaryError("DAEMON_TIMEOUT", "", 504)):
                    result = dk.recover_container_upgrade(transaction_id=one, action="rollback")
                self.assertTrue(result["ok"])
                self.assertNotIn("containers", result)  # unavailable is not an empty inventory
                self.assertEqual(result["pendingContainerUpgrades"], rows[1:])
                self.assertFalse(dk._container_upgrade_tx_path(one).exists())
                with self.assertRaises(SecurityBoundaryError):
                    dk.recover_container_upgrade(transaction_id=two, action="finalize")
                self.assertTrue(dk._container_upgrade_tx_path(two).is_file())
                self.assertIn(c, eng.containers)
            # A subsequent refresh gets a genuine 404 for the backup, not unknown.
            row, = dk.list_pending_container_upgrades()
            self.assertFalse(row["inspectUnknown"])
            self.assertFalse(row["backupExists"])
            self.assertTrue(row["canFinalize"])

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
                dockerctl_service.HostPrivilegeConfirmationRequired(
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

    def test_compose_scoped_env_resolution_and_host_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount=pool_mount, owner_id="u10001")

            # 1. Valid ${VAR} and ${VAR:-default} resolve strictly from stack env_vars before AST audit
            src_yaml = (
                "# Community template comment\n"
                "services:\n"
                "  app:\n"
                "    image: alpine:${APP_TAG:-3.20}\n"
                "    ports:\n"
                "      - '${APP_PORT}:80'\n"
                "    volumes:\n"
                "      - /nas/pool0/u10001/data/${APP_DIR}:/data\n"
                "    environment:\n"
                "      TZ: ${TZ}\n"
                "      PUID: '${PUID:-1000}'\n"
                "      DB_PASS: '${DB_PASS}'\n"
                "      PRICE: '$$99'\n"
            )
            env_map = {
                "APP_PORT": "8095",
                "APP_DIR": "Apps/demo-app",
                "TZ": "Asia/Shanghai",
                "DB_PASS": "s3cr$t!pass",
            }
            canonical = audit_and_rewrite_compose_yaml(
                src_yaml,
                sandbox,
                stack_name="demo-app",
                create_host_dirs=False,
                env_vars=env_map,
            )
            parsed = json.loads(canonical)
            svc = parsed["services"]["app"]
            self.assertEqual(svc["image"], "alpine:3.20")
            self.assertEqual(svc["ports"], ["8095:80"])
            self.assertEqual(svc["environment"]["TZ"], "Asia/Shanghai")
            self.assertEqual(svc["environment"]["PUID"], "1000")
            # Literal $ inside resolved env value and $$ in YAML must be escaped as $$ in canonical compose.yaml
            self.assertEqual(svc["environment"]["DB_PASS"], "s3cr$$t!pass")
            self.assertEqual(svc["environment"]["PRICE"], "$$99")

            # 2. Host process os.environ must NEVER leak into Compose variable resolution
            with mock.patch.dict(os.environ, {"HOST_ONLY_SECRET": "leaked_secret_val"}, clear=False):
                with self.assertRaises(SecurityBoundaryError) as ctx_undef:
                    audit_and_rewrite_compose_yaml(
                        "services:\n  app:\n    image: alpine:3.20\n    environment:\n      SECRET: '${HOST_ONLY_SECRET}'\n",
                        sandbox,
                        stack_name="demo-app",
                        create_host_dirs=False,
                        env_vars={"TZ": "UTC"},
                    )
                self.assertEqual(ctx_undef.exception.code, "COMPOSE_INTERPOLATION_DENIED")

            # 3. Security violations introduced AFTER variable expansion are rejected by AST auditor
            with self.assertRaises(SecurityBoundaryError) as ctx_bak:
                audit_and_rewrite_compose_yaml(
                    "services:\n  app:\n    image: alpine:3.20\n    volumes:\n      - '${TARGET_HOST_PATH}:/data'\n",
                    sandbox,
                    stack_name="demo-app",
                    create_host_dirs=False,
                    env_vars={"TARGET_HOST_PATH": "/nas/pool0/u10001/bak"},
                )
            self.assertEqual(ctx_bak.exception.code, "PROTECTED_HOST_PATH_DENIED")

            with self.assertRaises(SecurityBoundaryError) as ctx_cap:
                audit_and_rewrite_compose_yaml(
                    "services:\n  app:\n    image: alpine:3.20\n    cap_add:\n      - '${CAP_NAME}'\n",
                    sandbox,
                    stack_name="demo-app",
                    create_host_dirs=False,
                    env_vars={"CAP_NAME": "SYS_ADMIN"},
                )
            self.assertEqual(ctx_cap.exception.code, "DANGEROUS_CAPABILITY_DENIED")

            # 4. External env_file remains rejected
            with self.assertRaises(SecurityBoundaryError) as ctx_ef:
                audit_and_rewrite_compose_yaml(
                    "services:\n  app:\n    image: alpine:3.20\n    env_file:\n      - /etc/environment\n",
                    sandbox,
                    stack_name="demo-app",
                    create_host_dirs=False,
                    env_vars={},
                )
            self.assertEqual(ctx_ef.exception.code, "UNSUPPORTED_COMPOSE_FIELD")

    def test_compose_stack_lifecycle_read_action_pull_down_and_source_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            compose_dir = root / "compose"
            state_dir = root / "state"
            recorded_cmds: list[list[str]] = []
            container_state = {"running": True, "present": True}

            def fake_runner(cmd: list[str], timeout: float) -> tuple[int, str, str]:
                recorded_cmds.append(list(cmd))
                exe = Path(cmd[0]).name if cmd else ""
                if exe == "docker" and len(cmd) > 1 and cmd[1] == "compose" and "version" in cmd:
                    return 0, "Docker Compose version v2.40.3\n", ""
                if exe == "docker" and len(cmd) > 1 and cmd[1] == "ps":
                    if not container_state["present"]:
                        return 0, "", ""
                    st = "running" if container_state["running"] else "exited"
                    row = json.dumps({
                        "ID": "aaa111222333444",
                        "Names": "media-app-1",
                        "Image": "alpine:3.20",
                        "State": st,
                        "Status": "Up 10 minutes" if container_state["running"] else "Exited (0) 1 minute ago",
                        "Ports": "0.0.0.0:8096->80/tcp",
                    })
                    return 0, row + "\n", ""
                if exe == "docker" and len(cmd) > 1 and cmd[1] == "stats":
                    return 0, "", ""
                if exe == "docker" and len(cmd) > 2 and cmd[1] == "container" and cmd[2] == "inspect":
                    return (
                        0,
                        json.dumps({
                            "id": "aaa111222333444",
                            "restartPolicy": "unless-stopped",
                            "labels": {"com.docker.compose.project": "media-app"},
                            "image": "sha256:abc",
                            "mounts": [],
                            "networks": {},
                            "state": {
                                "Status": "running" if container_state["running"] else "exited",
                                "Running": container_state["running"],
                            },
                        })
                        + "\n",
                        "",
                    )
                if exe == "docker" and len(cmd) > 1 and cmd[1] == "inspect":
                    return 0, "aaa111222333444|unless-stopped|media-app|false|false|sha256:abc\n", ""
                if "compose" in cmd:
                    if "stop" in cmd:
                        container_state["running"] = False
                    elif "start" in cmd or "restart" in cmd or "up" in cmd:
                        container_state["present"] = True
                        container_state["running"] = True
                    elif "down" in cmd:
                        container_state["present"] = False
                        container_state["running"] = False
                    return 0, "ok\n", ""
                return 0, "", ""

            dk = self._make_backend(
                state_dir=state_dir,
                compose_dir=compose_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=fake_runner,
                http_long_op_wait_sec=2.0,
            )
            dk._probe_compose_engine = lambda *, force=False: (  # type: ignore[method-assign]
                {"available": True, "source": "native_plugin", "version": "v2.40.3"},
                ["docker", "compose"],
                "",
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
            base = toks["base"]
            hdrs = {"X-Dockerctl-Session": toks["sess"], "X-CSRF-Token": toks["csrf"]}
            get_hdrs = {"X-Dockerctl-Session": toks["sess"]}

            def _get_json(url: str) -> tuple[int, dict[str, Any]]:
                req = urllib.request.Request(url, headers=get_hdrs)
                try:
                    with urllib.request.urlopen(req, timeout=5.0) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as err:
                    return err.code, json.loads(err.read().decode("utf-8"))

            # 1. Deploy stack with user-authored YAML + scoped .env (including secret)
            source_yaml = (
                "# Media stack template\n"
                "services:\n"
                "  app:\n"
                "    image: alpine:${TAG:-3.20}\n"
                "    ports:\n"
                "      - '${PORT}:80'\n"
                "    environment:\n"
                "      TZ: ${TZ}\n"
                "      API_TOKEN: ${API_TOKEN}\n"
            )
            st_up, body_up = _http_post_json(
                f"{base}/api/compose/up",
                {
                    "stackName": "media-app",
                    "yaml": source_yaml,
                    "env": {"PORT": "8096", "TZ": "Asia/Shanghai", "API_TOKEN": "tok-super-secret"},
                    "waitTimeoutSec": 2.0,
                },
                hdrs,
            )
            self.assertEqual(st_up, 200, body_up)
            self.assertTrue(body_up["ok"])

            # Verify private 0600 files on disk
            stack_dir = compose_dir / "media-app"
            self.assertTrue((stack_dir / "compose.source.yaml").is_file())
            self.assertTrue((stack_dir / ".env").is_file())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE((stack_dir / ".env").stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE((stack_dir / "compose.source.yaml").stat().st_mode), 0o600)

            # 2. Enriched /api/overview includes status, counts, and linked containers
            st_ov, ov = _get_json(f"{base}/api/overview")
            self.assertEqual(st_ov, 200)
            stack_entry = next(s for s in ov["composeStacks"] if s["name"] == "media-app")
            self.assertEqual(stack_entry["status"], "running")
            self.assertEqual(stack_entry["serviceCount"], 1)
            self.assertEqual(stack_entry["runningCount"], 1)
            self.assertEqual(stack_entry["totalCount"], 1)
            self.assertTrue(stack_entry["hasEnv"])
            self.assertEqual(stack_entry["envCount"], 3)
            self.assertEqual(stack_entry["containers"][0]["name"], "media-app-1")

            # 3. GET /api/compose/stack preserves source YAML and masks secrets by default
            st_get, detail = _get_json(f"{base}/api/compose/stack?name=media-app")
            self.assertEqual(st_get, 200)
            self.assertTrue(detail["hasSourceYaml"])
            self.assertIn("# Media stack template", detail["yaml"])
            self.assertIn("${API_TOKEN}", detail["yaml"])
            env_by_key = {e["key"]: e for e in detail["env"]}
            self.assertEqual(env_by_key["TZ"]["value"], "Asia/Shanghai")
            self.assertFalse(env_by_key["TZ"]["masked"])
            self.assertTrue(env_by_key["API_TOKEN"]["secret"])
            self.assertTrue(env_by_key["API_TOKEN"]["masked"])
            self.assertEqual(env_by_key["API_TOKEN"]["value"], "")

            # Explicit reveal=1 returns actual secret
            st_rev, detail_rev = _get_json(f"{base}/api/compose/stack?name=media-app&reveal=1")
            self.assertEqual(st_rev, 200)
            env_rev = {e["key"]: e for e in detail_rev["env"]}
            self.assertEqual(env_rev["API_TOKEN"]["value"], "tok-super-secret")
            self.assertFalse(env_rev["API_TOKEN"]["masked"])

            # Updating with keepExisting preserves masked secret without revealing
            st_keep, _ = _http_post_json(
                f"{base}/api/compose/up",
                {
                    "stackName": "media-app",
                    "yaml": source_yaml,
                    "env": [
                        {"key": "PORT", "value": "8097"},
                        {"key": "TZ", "value": "UTC"},
                        {"key": "API_TOKEN", "value": "", "keepExisting": True},
                    ],
                    "waitTimeoutSec": 2.0,
                },
                hdrs,
            )
            self.assertEqual(st_keep, 200)
            _, detail_after = _get_json(f"{base}/api/compose/stack?name=media-app&reveal=1")
            env_after = {e["key"]: e for e in detail_after["env"]}
            self.assertEqual(env_after["API_TOKEN"]["value"], "tok-super-secret")
            self.assertEqual(env_after["PORT"]["value"], "8097")

            # 4. POST /api/compose/action (stop / start / restart)
            st_stop, body_stop = _http_post_json(f"{base}/api/compose/action", {"stackName": "media-app", "action": "stop"}, hdrs)
            self.assertEqual(st_stop, 200)
            self.assertEqual(body_stop["action"], "stop")
            self.assertEqual(body_stop["composeStacks"][0]["status"], "stopped")

            st_start, body_start = _http_post_json(f"{base}/api/compose/action", {"stackName": "media-app", "action": "start"}, hdrs)
            self.assertEqual(st_start, 200)
            self.assertEqual(body_start["composeStacks"][0]["status"], "running")

            st_bad_act, body_bad_act = _http_post_json(f"{base}/api/compose/action", {"stackName": "media-app", "action": "rm"}, hdrs)
            self.assertEqual(st_bad_act, 400)
            self.assertEqual(body_bad_act["errorCode"], "INVALID_COMPOSE_ACTION")

            # 5. POST /api/compose/pull runs pull then up -d with operation tracking
            recorded_cmds.clear()
            st_pull, body_pull = _http_post_json(
                f"{base}/api/compose/pull",
                {"stackName": "media-app", "waitTimeoutSec": 2.0},
                hdrs,
            )
            self.assertEqual(st_pull, 200, body_pull)
            self.assertEqual(body_pull["operationStatus"], "succeeded")
            compose_subcmds = [c[-1] if c[-1] in ("pull", "up", "-d") else c for c in recorded_cmds if "compose" in c]
            self.assertTrue(any("pull" in c for c in recorded_cmds if "compose" in c))
            self.assertTrue(any("up" in c and "-d" in c for c in recorded_cmds if "compose" in c))
            self.assertTrue(compose_subcmds)

            # 6. POST /api/compose/down never passes --volumes or -v; supports removeConfig=False and True
            recorded_cmds.clear()
            st_down1, body_down1 = _http_post_json(
                f"{base}/api/compose/down",
                {"stackName": "media-app", "removeConfig": False, "waitTimeoutSec": 2.0},
                hdrs,
            )
            self.assertEqual(st_down1, 200, body_down1)
            self.assertFalse(body_down1["removedConfig"])
            down_cmds = [c for c in recorded_cmds if "down" in c]
            self.assertEqual(len(down_cmds), 1)
            self.assertNotIn("--volumes", down_cmds[0])
            self.assertNotIn("-v", down_cmds[0])
            self.assertTrue((stack_dir / "compose.yaml").is_file())

            st_down2, body_down2 = _http_post_json(
                f"{base}/api/compose/down",
                {"stackName": "media-app", "removeConfig": True, "waitTimeoutSec": 2.0},
                hdrs,
            )
            self.assertEqual(st_down2, 200, body_down2)
            self.assertTrue(body_down2["removedConfig"])
            self.assertFalse(stack_dir.exists())
            self.assertEqual(body_down2["composeStacks"], [])

            st_404, body_404 = _get_json(f"{base}/api/compose/stack?name=media-app")
            self.assertEqual(st_404, 404)
            self.assertEqual(body_404["errorCode"], "COMPOSE_STACK_NOT_FOUND")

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

    def test_compose_engine_stat_keyed_cache_and_security_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            bin_dir = root / "bin"
            bin_dir.mkdir(mode=0o755)
            managed_bin = bin_dir / "docker-compose"
            payload_bytes = b"\x7fELF" + b"\x00" * 64
            managed_bin.write_bytes(payload_bytes)
            managed_bin.chmod(0o755)
            payload_sha = hashlib.sha256(payload_bytes).hexdigest()

            mono = [100.0]
            version_calls = [0]

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if argv[0] == str(managed_bin) and argv[1:] == ["version"]:
                    version_calls[0] += 1
                    return 0, "Docker Compose version v2.40.3\n", ""
                return 0, "", ""

            dk = self._make_backend(
                state_dir=root / "state",
                compose_dir=root / "compose",
                compose_bin_dir=bin_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                monotonic_clock=lambda: mono[0],
                trusted_compose_sha256s=[payload_sha],
                native_compose_plugin_finder=lambda: None,
                external_compose_which=lambda: None,
                host_privilege_euid_getter=lambda: 0,
                overview_cache_ttl_sec=0.0,
                compose_probe_cache_ttl_sec=30.0,
            )

            with mock.patch.object(
                dockerctl_service,
                "_sha256_regular_file",
                wraps=dockerctl_service._sha256_regular_file,
            ) as hash_spy:
                ov1 = dk.get_overview()
                ov2 = dk.get_overview()
                self.assertTrue(ov1["composeEngine"]["available"])
                self.assertEqual(ov1["composeEngine"]["source"], "managed_binary")
                self.assertEqual(ov2["composeEngine"], ov1["composeEngine"])
                self.assertEqual(hash_spy.call_count, 1)
                self.assertEqual(version_calls[0], 1)

                # Toggling host privilege immediately invalidates the stat-keyed cache.
                _approve_host_privilege(dk.host_privilege)
                dk.detect_compose_engine()
                self.assertEqual(hash_spy.call_count, 2)
                self.assertEqual(version_calls[0], 2)

                # Changing file permission bits immediately bypasses cache and rejects insecure mode.
                if os.name == "posix":
                    managed_bin.chmod(0o777)
                    bad_perm = dk.detect_compose_engine()
                    self.assertFalse(bad_perm["managedTrusted"])
                    self.assertFalse(bad_perm["available"])
                    managed_bin.chmod(0o755)
                    restored = dk.detect_compose_engine()
                    self.assertTrue(restored["managedTrusted"])
                    self.assertEqual(hash_spy.call_count, 3)

                # Mutating file content triggers immediate re-verification and rejects tampered binary.
                managed_bin.write_bytes(b"\x7fELF" + b"\x01" * 65)
                tampered = dk.detect_compose_engine()
                self.assertFalse(tampered["managedTrusted"])
                self.assertFalse(tampered["available"])
                self.assertEqual(hash_spy.call_count, 4)

                # Restore trusted binary, verify once, then advance monotonic clock past TTL.
                managed_bin.write_bytes(payload_bytes)
                managed_bin.chmod(0o755)
                self.assertTrue(dk.detect_compose_engine()["managedTrusted"])
                self.assertEqual(hash_spy.call_count, 5)
                mono[0] += 31.0
                self.assertTrue(dk.detect_compose_engine()["managedTrusted"])
                self.assertEqual(hash_spy.call_count, 6)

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
            self.assertLessEqual(max_concurrent[0], dockerctl_service.OVERVIEW_PROBE_WORKERS)
            self.assertLess(elapsed, delay_sec * 4.0)

    def test_container_inspect_format_is_slim_and_within_output_limit(self) -> None:
        fmt = dockerctl_service._CONTAINER_INSPECT_FORMAT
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

    def test_compose_engine_manual_refresh_bypasses_cache_and_backfills(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            bin_dir = root / "bin"
            bin_dir.mkdir(parents=True)
            managed_bin = bin_dir / "docker-compose"
            payload_bytes = b"\x7fELF" + b"\x00" * 64
            managed_bin.write_bytes(payload_bytes)
            managed_bin.chmod(0o755)
            payload_sha = hashlib.sha256(payload_bytes).hexdigest()

            mono = [100.0]
            cli_healthy = [False]
            version_calls = [0]

            def runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
                if argv == [str(managed_bin), "version"]:
                    version_calls[0] += 1
                    if not cli_healthy[0]:
                        return 1, "", "transient cli failure"
                    return 0, "Docker Compose version v2.40.3\n", ""
                return 0, "", ""

            dk = self._make_backend(
                state_dir=root / "state",
                compose_dir=root / "compose",
                compose_bin_dir=bin_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                monotonic_clock=lambda: mono[0],
                trusted_compose_sha256s=[payload_sha],
                native_compose_plugin_finder=lambda: None,
                external_compose_which=lambda: None,
                host_privilege_euid_getter=lambda: 0,
                compose_probe_cache_ttl_sec=30.0,
            )

            ui_dir = root / "dk-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            srv = DockerCtlHTTPServer(("127.0.0.1", 0), backend=dk, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
            start_test_server(srv)
            try:
                toks = _bootstrap_http_tokens(srv.server_address[1])
                hdrs = {"X-Dockerctl-Session": toks["sess"]}

                # t=0: overview probes Compose while CLI transiently fails (populates 1.5s overview cache).
                st_ov0, b_ov0 = _http_get_json(f"{toks['base']}/api/overview", hdrs)
                self.assertEqual(st_ov0, 200)
                self.assertFalse(b_ov0["composeEngine"]["available"])
                self.assertEqual(version_calls[0], 1)

                # CLI recovers while binary file identity remains unchanged.
                cli_healthy[0] = True
                mono[0] = 101.0

                # Default GET /api/compose/engine still reuses the 30s cache.
                st_cached, b_cached = _http_get_json(f"{toks['base']}/api/compose/engine", hdrs)
                self.assertEqual(st_cached, 200)
                self.assertFalse(b_cached["composeEngine"]["available"])
                self.assertEqual(version_calls[0], 1)

                # Manual re-detect (?refresh=1) bypasses cache, succeeds immediately, backfills compose cache,
                # and invalidates the outer overview cache.
                st_ref, b_ref = _http_get_json(f"{toks['base']}/api/compose/engine?refresh=1", hdrs)
                self.assertEqual(st_ref, 200)
                self.assertTrue(b_ref["composeEngine"]["available"])
                self.assertEqual(b_ref["composeEngine"]["source"], "managed_binary")
                self.assertEqual(b_ref["composeEngine"]["version"], "v2.40.3")
                self.assertEqual(version_calls[0], 2)

                # t=1.25 (still within the default 1.5s overview TTL from t=0):
                # GET /api/overview must reflect available=True without re-probing Compose version.
                mono[0] = 101.25
                st_ov1, b_ov1 = _http_get_json(f"{toks['base']}/api/overview", hdrs)
                self.assertEqual(st_ov1, 200)
                self.assertTrue(b_ov1["composeEngine"]["available"])
                self.assertEqual(b_ov1["composeEngine"]["source"], "managed_binary")
                self.assertEqual(version_calls[0], 2)

                # t=2 (still within 30s Compose TTL): subsequent normal reads continue hitting the backfilled cache.
                mono[0] = 102.0
                st_norm, b_norm = _http_get_json(f"{toks['base']}/api/compose/engine", hdrs)
                self.assertEqual(st_norm, 200)
                self.assertTrue(b_norm["composeEngine"]["available"])
                self.assertEqual(version_calls[0], 2)
            finally:
                srv.shutdown()
                srv.server_close()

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

    def test_list_containers_parses_cpu_and_memory_limits(self) -> None:
        ps_row = json.dumps(
            {
                "ID": "aaa111222333",
                "Names": "jellyfin-hw",
                "Image": "jellyfin/jellyfin:10.9.11",
                "State": "running",
                "Status": "Up 2 hours",
                "Ports": "0.0.0.0:8096->8096/tcp",
            }
        )
        inspect_row = json.dumps(
            {
                "id": "aaa111222333",
                "name": "/jellyfin-hw",
                "restartPolicy": "unless-stopped",
                "labels": {},
                "nanoCpus": 2_500_000_000,
                "memory": 1_073_741_824,
            }
        )
        stats_row = json.dumps({"Name": "jellyfin-hw", "CPUPerc": "12.5%", "MemUsage": "320MiB / 1GiB"})

        def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            if argv[1:3] == ["ps", "-a"]:
                return 0, ps_row + "\n", ""
            if "inspect" in argv:
                return 0, inspect_row + "\n", ""
            if argv[1] == "stats":
                return 0, stats_row + "\n", ""
            return 0, "", ""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dk = DockerCtlBackend(
                state_dir=root / "st",
                compose_dir=root / "cmp",
                compose_bin_dir=root / "bin",
                pool_mount=root / "nas" / "pool0",
                owner_id="u10001",
                cmd_runner=runner,
            )
            items = dk.list_containers()
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["cpuLimitCores"], 2.5)
            self.assertEqual(items[0]["memoryLimitBytes"], 1_073_741_824)

    def test_update_container_resources_and_guards(self) -> None:
        recorded_cmds: list[list[str]] = []

        def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            recorded_cmds.append(list(argv))
            if "inspect" in argv and "{{.Name}}" in argv:
                target = argv[-1]
                return 0, f"/{target}\n", ""
            if argv[1:3] == ["ps", "-a"]:
                return 0, "", ""
            if argv[1] == "stats":
                return 0, "", ""
            return 0, "", ""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dk = DockerCtlBackend(
                state_dir=root / "st",
                compose_dir=root / "cmp",
                compose_bin_dir=root / "bin",
                pool_mount=root / "nas" / "pool0",
                owner_id="u10001",
                cmd_runner=runner,
            )

            # Protected container miot_central blocked with 403
            with self.assertRaises(SecurityBoundaryError) as ctx_prot:
                dk.update_container_resources(
                    container_id="miot_central", cpu_limit_cores=2, memory_limit_bytes=512 * 1024 * 1024
                )
            self.assertEqual((ctx_prot.exception.status, ctx_prot.exception.code), (403, "PROTECTED_CONTAINER"))

            # Invalid bounds rejected with 400
            for bad_cpu, bad_mem in (
                (-1, 0),
                (0.01, 0),
                (256, 0),
                (0, 8 * 1024 * 1024),
                (0, 2 * 1024**4),
            ):
                with self.assertRaises(SecurityBoundaryError) as ctx_bad:
                    dk.update_container_resources(
                        container_id="jellyfin-hw", cpu_limit_cores=bad_cpu, memory_limit_bytes=bad_mem
                    )
                self.assertEqual((ctx_bad.exception.status, ctx_bad.exception.code), (400, "INVALID_RESOURCE_LIMIT"))

            # Valid live update calls fixed-arg docker update --cpus --memory --memory-swap
            recorded_cmds.clear()
            res = dk.update_container_resources(
                container_id="jellyfin-hw", cpu_limit_cores=1.5, memory_limit_bytes=512 * 1024 * 1024
            )
            self.assertEqual(res["cpuLimitCores"], 1.5)
            self.assertEqual(res["memoryLimitBytes"], 512 * 1024 * 1024)
            update_cmds = [c for c in recorded_cmds if len(c) > 2 and c[1] == "update"]
            self.assertEqual(len(update_cmds), 1)
            self.assertEqual(
                update_cmds[0],
                [
                    "/data/docker/docker",
                    "update",
                    "--cpus=1.5",
                    f"--memory={512 * 1024 * 1024}",
                    f"--memory-swap={512 * 1024 * 1024}",
                    "jellyfin-hw",
                ],
            )

            # Clear limits with 0
            recorded_cmds.clear()
            res_clear = dk.update_container_resources(
                container_id="jellyfin-hw", cpu_limit_cores=0, memory_limit_bytes=0
            )
            self.assertEqual((res_clear["cpuLimitCores"], res_clear["memoryLimitBytes"]), (0, 0))
            clear_cmds = [c for c in recorded_cmds if len(c) > 2 and c[1] == "update"]
            self.assertEqual(
                clear_cmds[0],
                [
                    "/data/docker/docker",
                    "update",
                    "--cpus=0",
                    "--memory=0",
                    "--memory-swap=0",
                    "jellyfin-hw",
                ],
            )

    def test_create_standalone_container_and_isolation_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_dir = pool_mount / "u10001" / "data" / "app"
            data_dir.mkdir(parents=True)
            logical_data_dir = "/nas/pool0/u10001/data/app"
            fake_engine = self._build_fake_engine(
                containers={},
                images={"nginx:alpine": {"Id": "sha256:nginx1", "Config": {"Env": []}}},
            )

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if argv[1:3] == ["ps", "-a"] or argv[1] == "stats":
                    return 0, "", ""
                return 0, "", ""

            dk = DockerCtlBackend(
                state_dir=root / "st",
                compose_dir=root / "cmp",
                compose_bin_dir=root / "bin",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                engine_client=fake_engine,
                host_privilege_euid_getter=lambda: 0,
            )

            # Protected container name blocked
            with self.assertRaises(SecurityBoundaryError) as ctx_miot:
                dk.create_standalone_container(name="miot_central", image="nginx:alpine")
            self.assertEqual((ctx_miot.exception.status, ctx_miot.exception.code), (403, "PROTECTED_CONTAINER"))

            # Protected host paths blocked even in ENABLED host privilege mode
            _approve_host_privilege(dk.host_privilege)
            for bad_src in ("/data/docker/volumes", "/nas/pool0/u10001/bak/secret"):
                with self.assertRaises(SecurityBoundaryError) as ctx_path:
                    dk.create_standalone_container(
                        name="bad-mount-app",
                        image="nginx:alpine",
                        mounts=[{"type": "bind", "source": bad_src, "target": "/data"}],
                        confirm_host_privilege=True,
                    )
                self.assertEqual(
                    (ctx_path.exception.status, ctx_path.exception.code),
                    (403, "PROTECTED_HOST_PATH_DENIED"),
                )

            # Revoke to normal mode: privileged, host network, devices, out-of-pool bind all blocked
            dk.host_privilege.revoke_cli()
            for kwargs, expected_code in (
                ({"name": "p1", "image": "nginx:alpine", "privileged": True}, "PRIVILEGED_CONTAINER_DENIED"),
                ({"name": "p2", "image": "nginx:alpine", "network": "host"}, "HOST_NETWORK_DENIED"),
                ({"name": "p3", "image": "nginx:alpine", "devices": ["/dev/dri:/dev/dri"]}, "DEVICE_PASSTHROUGH_DENIED"),
                (
                    {
                        "name": "p4",
                        "image": "nginx:alpine",
                        "mounts": [{"type": "bind", "source": "/etc/hosts", "target": "/mnt/hosts"}],
                    },
                    "SYSTEM_MOUNT_DENIED",
                ),
            ):
                with self.assertRaises(SecurityBoundaryError) as ctx_norm:
                    dk.create_standalone_container(**kwargs)
                self.assertEqual((ctx_norm.exception.status, ctx_norm.exception.code), (403, expected_code))

            # Normal create with allowed data pool mount, ports, env, and limits succeeds
            created = dk.create_standalone_container(
                name="web-demo",
                image="nginx:alpine",
                restart_policy="unless-stopped",
                network="bridge",
                ports=[{"hostPort": 8088, "containerPort": 80, "protocol": "tcp"}],
                mounts=[{"type": "bind", "source": logical_data_dir, "target": "/usr/share/nginx/html", "readOnly": True}],
                env=[{"key": "TZ", "value": "Asia/Shanghai"}],
                cpu_limit_cores=1.5,
                memory_limit_bytes=256 * 1024 * 1024,
                start=True,
            )
            self.assertEqual(created["name"], "web-demo")
            self.assertTrue(created["started"])
            create_calls = [arg for op, arg in fake_engine.calls if op == "create_container"]
            self.assertEqual(len(create_calls), 1)
            _, create_body = create_calls[0]
            self.assertEqual(create_body["HostConfig"]["NanoCpus"], 1_500_000_000)
            self.assertEqual(create_body["HostConfig"]["Memory"], 256 * 1024 * 1024)
            self.assertEqual(
                create_body["HostConfig"]["Mounts"],
                [
                    {
                        "Type": "bind",
                        "Source": str(data_dir),
                        "Target": "/usr/share/nginx/html",
                        "ReadOnly": True,
                        "BindOptions": {"CreateMountpoint": False},
                    }
                ],
            )

            # In ENABLED host privilege mode, privileged create first returns 409 then succeeds with confirm_host_privilege=True
            _approve_host_privilege(dk.host_privilege)
            with self.assertRaises(dockerctl_service.HostPrivilegeConfirmationRequired) as ctx_hp:
                dk.create_standalone_container(name="priv-demo", image="nginx:alpine", privileged=True)
            self.assertEqual(ctx_hp.exception.action_kind, "container_create")

            priv_ok = dk.create_standalone_container(
                name="priv-demo", image="nginx:alpine", privileged=True, confirm_host_privilege=True
            )
            self.assertEqual(priv_ok["name"], "priv-demo")

            # Start failure after creation removes newly created container (v=0)
            orig_start = fake_engine.start_container

            def fail_start(cid: str) -> None:
                raise DockerEngineApiError(500, "port already allocated", f"/containers/{cid}/start")

            fake_engine.start_container = fail_start
            try:
                with self.assertRaises(SecurityBoundaryError) as ctx_start_fail:
                    dk.create_standalone_container(name="start-fail-demo", image="nginx:alpine", start=True)
                self.assertEqual(ctx_start_fail.exception.code, "CONTAINER_START_FAILED")
                remove_calls = [arg for op, arg in fake_engine.calls if op == "remove_container"]
                self.assertEqual(len(remove_calls), 1)
            finally:
                fake_engine.start_container = orig_start

    def test_get_container_config_export_and_scope_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_engine = self._build_fake_engine(
                containers={
                    "cid-standalone": {
                        "Id": "cid-standalone",
                        "Name": "/my-nginx",
                        "Image": "sha256:img1",
                        "Config": {
                            "Image": "nginx:alpine",
                            "Env": ["TZ=Asia/Shanghai"],
                            "Labels": {},
                            "Hostname": "ephemeral-host-123",
                        },
                        "HostConfig": {
                            "RestartPolicy": {"Name": "unless-stopped"},
                            "NetworkMode": "bridge",
                            "PortBindings": {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8080"}]},
                            "Binds": ["/nas/pool0/u10001/data/web:/usr/share/nginx/html:ro"],
                            "NanoCpus": 2_000_000_000,
                            "Memory": 512 * 1024 * 1024,
                            "Privileged": False,
                            "Devices": [],
                        },
                        "NetworkSettings": {"Networks": {"bridge": {"IPAddress": "172.17.0.2"}}},
                        "State": {"Running": True, "Status": "running"},
                    },
                    "cid-miot": {
                        "Id": "cid-miot",
                        "Name": "/miot_central",
                        "Config": {"Image": "miot:1", "Labels": {}},
                        "HostConfig": {},
                        "State": {"Running": True},
                    },
                    "cid-hub": {
                        "Id": "cid-hub",
                        "Name": "/plugin-managed",
                        "Config": {"Image": "hub:1", "Labels": {"com.xiaomi-nas-plugin-hub.managed": "true"}},
                        "HostConfig": {},
                        "State": {"Running": True},
                    },
                    "cid-compose": {
                        "Id": "cid-compose",
                        "Name": "/stack-web",
                        "Config": {"Image": "nginx:alpine", "Labels": {"com.docker.compose.project": "media"}},
                        "HostConfig": {},
                        "State": {"Running": True},
                    },
                },
                images={},
            )
            dk = DockerCtlBackend(
                state_dir=root / "st",
                compose_dir=root / "cmp",
                compose_bin_dir=root / "bin",
                pool_mount=root / "nas" / "pool0",
                owner_id="u10001",
                engine_client=fake_engine,
            )

            # Scope guards
            for cid, exp_status, exp_code in (
                ("cid-miot", 403, "PROTECTED_CONTAINER"),
                ("cid-hub", 403, "MANAGED_PLUGIN_CONTAINER"),
                ("cid-compose", 409, "COMPOSE_CONTAINER_UNSUPPORTED"),
            ):
                with self.assertRaises(SecurityBoundaryError) as ctx:
                    dk.get_container_config(container_id=cid)
                self.assertEqual((ctx.exception.status, ctx.exception.code), (exp_status, exp_code))

            # Standalone export excludes runtime IDs / IP / daemon metadata
            exported = dk.get_container_config(container_id="cid-standalone")
            self.assertEqual(exported["containerName"], "my-nginx")
            cfg = exported["config"]
            self.assertEqual(cfg["kind"], "dockerctl.container-config")
            self.assertEqual(cfg["name"], "my-nginx")
            self.assertEqual(cfg["image"], "nginx:alpine")
            self.assertEqual(cfg["cpuLimitCores"], 2.0)
            self.assertEqual(cfg["memoryLimitBytes"], 512 * 1024 * 1024)
            self.assertEqual(cfg["ports"], [{"hostPort": 8080, "containerPort": 80, "protocol": "tcp"}])
            self.assertEqual(
                cfg["mounts"],
                [{"type": "bind", "source": "/nas/pool0/u10001/data/web", "target": "/usr/share/nginx/html", "readOnly": True}],
            )
            self.assertNotIn("Id", cfg)
            self.assertNotIn("Hostname", cfg)
            self.assertNotIn("NetworkSettings", cfg)

    def test_recreate_standalone_container_success_and_v0_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_dir = pool_mount / "u10001" / "data" / "app"
            data_dir.mkdir(parents=True)

            base_containers = {
                "cid-orig": {
                    "Id": "cid-orig",
                    "Name": "/my-app",
                    "Image": "sha256:app1",
                    "Config": {"Image": "nginx:1.25", "Env": ["A=1"], "Labels": {}},
                    "HostConfig": {
                        "RestartPolicy": {"Name": "unless-stopped"},
                        "NetworkMode": "bridge",
                        "NanoCpus": 1_000_000_000,
                        "Memory": 256 * 1024 * 1024,
                    },
                    "NetworkSettings": {"Networks": {"bridge": {}}},
                    "State": {"Running": True, "Status": "running"},
                    "RestartCount": 0,
                },
                "cid-compose": {
                    "Id": "cid-compose",
                    "Name": "/stack-app",
                    "Config": {"Image": "nginx:1.25", "Labels": {"com.docker.compose.project": "demo"}},
                    "HostConfig": {},
                    "State": {"Running": True},
                },
            }

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if argv[1:3] == ["ps", "-a"] or argv[1] == "stats":
                    return 0, "", ""
                return 0, "", ""

            # 1) Happy-path recreate + scope guard
            engine_ok = self._build_fake_engine(
                containers=base_containers,
                images={"nginx:1.27": {"Id": "sha256:app2", "Config": {}}},
            )
            dk_ok = DockerCtlBackend(
                state_dir=root / "st1",
                compose_dir=root / "cmp1",
                compose_bin_dir=root / "bin1",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                engine_client=engine_ok,
                no_healthcheck_stability_sec=0.01,
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_comp:
                dk_ok.recreate_standalone_container(container_id="cid-compose", image="nginx:1.27")
            self.assertEqual((ctx_comp.exception.status, ctx_comp.exception.code), (409, "COMPOSE_CONTAINER_UNSUPPORTED"))

            res_ok = dk_ok.recreate_standalone_container(
                container_id="cid-orig",
                image="nginx:1.27",
                restart_policy="always",
                cpu_limit_cores=2,
                memory_limit_bytes=512 * 1024 * 1024,
                mounts=[{"type": "bind", "source": "/nas/pool0/u10001/data/app", "target": "/data"}],
            )
            self.assertEqual(res_ok["containerName"], "my-app")
            self.assertEqual(res_ok["oldContainerId"], "cid-orig")
            self.assertTrue(res_ok["recreated"])
            self.assertNotIn("cid-orig", engine_ok.containers)

            # 2) Rollback on start/stability failure restores backup container and removes failed new container with v=0
            engine_fail = self._build_fake_engine(
                containers=base_containers,
                images={"nginx:broken": {"Id": "sha256:broken", "Config": {}}},
                health_sequence=[{"Running": False, "Status": "exited", "ExitCode": 1}],
            )
            dk_fail = DockerCtlBackend(
                state_dir=root / "st2",
                compose_dir=root / "cmp2",
                compose_bin_dir=root / "bin2",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                engine_client=engine_fail,
                no_healthcheck_stability_sec=0.05,
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_rb:
                dk_fail.recreate_standalone_container(container_id="cid-orig", image="nginx:broken")
            self.assertEqual((ctx_rb.exception.status, ctx_rb.exception.code), (502, "CONTAINER_RECREATE_ROLLED_BACK"))
            # Original container restored with original name and running state
            self.assertIn("cid-orig", engine_fail.containers)
            self.assertEqual(engine_fail.containers["cid-orig"]["Name"], "/my-app")
            self.assertTrue(engine_fail.containers["cid-orig"]["State"]["Running"])


if __name__ == "__main__":
    unittest.main()
