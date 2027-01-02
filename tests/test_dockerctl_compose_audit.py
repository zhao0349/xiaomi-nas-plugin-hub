"""Tests for Compose YAML parser, .env interpolation, and security auditing."""

from __future__ import annotations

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


class DockerCtlComposeAuditTest(DockerCtlTestMixin, unittest.TestCase):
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
                with self.assertRaises(HostPrivilegeConfirmationRequired) as ctx_409:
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
                    audit_and_rewrite_compose_yaml(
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
                        audit_and_rewrite_compose_yaml(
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
                with self.assertRaises(HostPrivilegeConfirmationRequired) as ctx_parent:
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
                     mock.patch.object(dk._compose_deploy_service, "_verify_compose_volume_ownership", side_effect=check_volume):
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

if __name__ == "__main__":
    unittest.main()
