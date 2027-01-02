"""Tests for single-container in-place upgrade, healthcheck, rollback, and recovery."""

from __future__ import annotations

import secrets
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


class DockerCtlContainerUpgradeTest(DockerCtlTestMixin, unittest.TestCase):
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

if __name__ == "__main__":
    unittest.main()
