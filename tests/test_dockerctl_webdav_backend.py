"""Verification for first-party dockerctl and webdav zero-trust backends."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from typing import Any
from unittest import mock
import urllib.error
import urllib.request
from pathlib import Path

from hub.security import SecurityBoundaryError
from hub.services.dockerctl_service import DockerCtlBackend, DockerCtlHTTPServer
from hub.services.webdav_service import (
    WebdavBackend,
    WebdavHTTPServer,
    _webdav_origin_id,
    validate_remote_webdav_url,
)


class DockerCtlAndWebdavBackendTest(unittest.TestCase):
    def test_dockerctl_miot_central_protection_compose_sandbox_and_error_enums(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            now_sec = [1_794_000_000.0]
            simulated_err: dict[str, str] = {}
            existing_volumes: dict[str, dict[str, object]] = {}

            def fake_docker_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                verb = argv[1]
                if verb == "ps":
                    rows = [
                        {
                            "ID": "99aa88bb77cc66dd",
                            "Names": "miot_central",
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
                if verb == "inspect":
                    return (
                        0,
                        "99aa88bb77cc66dd|always\n1122334455667788|unless-stopped\n",
                        "",
                    )
                if verb == "images":
                    imgs = [
                        {
                            "ID": "sha256:aaaa111122223333",
                            "Repository": "jellyfin/jellyfin",
                            "Tag": "10.9.11",
                            "Size": "1.06GB",
                            "CreatedAt": "2026-11-05 10:00:00 +0000 UTC",
                        },
                        {
                            "ID": "sha256:bbbb444455556666",
                            "Repository": "vaultwarden/server",
                            "Tag": "1.32.0",
                            "Size": "210MB",
                            "CreatedAt": "2026-11-01 08:00:00 +0000 UTC",
                        },
                    ]
                    return 0, "\n".join(json.dumps(i) for i in imgs) + "\n", ""
                if verb in simulated_err:
                    return 1, "", simulated_err[verb]
                if verb == "logs":
                    return 0, "Jellyfin server ready on 8096\n", ""
                if verb == "volume" and len(argv) >= 5 and argv[2] == "inspect":
                    vol_id = argv[-1]
                    if vol_id in existing_volumes:
                        return 0, json.dumps(existing_volumes[vol_id]) + "\n", ""
                    return 1, "", f"Error response from daemon: get {vol_id}: no such volume"
                return 0, "ok\n", ""

            backend = DockerCtlBackend(
                state_dir=root / "dk-state",
                compose_dir=root / "dk-compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=fake_docker_runner,
                wall_clock=lambda: now_sec[0],
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )

            overview = backend.get_overview()
            miot = next(c for c in overview["containers"] if c["name"] == "miot_central")
            self.assertTrue(miot["protectedSystem"])
            self.assertEqual(miot["restartPolicy"], "always")

            # 1. Hard block stop/remove on `miot_central` by name, by container ID, AND inside batch!
            for bad_targets, act in (
                (["miot_central"], "stop"),
                (["/miot_central"], "remove"),
                (["99aa88bb77cc"], "stop"),
                (["112233445566", "99aa88bb77cc"], "remove"),
            ):
                with self.assertRaises(SecurityBoundaryError) as ctx_prot:
                    backend.container_action(targets=bad_targets, action=act)
                self.assertEqual(ctx_prot.exception.code, "PROTECTED_CONTAINER")

            # Block disabling/downgrading restart policy on `miot_central` by name, short ID, full ID, or prefix!
            for miot_ref in ("miot_central", "99aa88bb77cc", "99aa88bb77cc66dd", "99aa88"):
                for pol in ("no", "on-failure", "unless-stopped"):
                    with self.assertRaises(SecurityBoundaryError) as ctx_pol:
                        backend.update_restart_policy(container_id=miot_ref, policy=pol)
                    self.assertEqual(ctx_pol.exception.code, "PROTECTED_CONTAINER")

            # Normal user container stop & restart policy change succeed
            res_stop = backend.container_action(targets=["112233445566"], action="stop")
            self.assertTrue(res_stop["ok"])
            res_pol = backend.update_restart_policy(container_id="112233445566", policy="no")
            self.assertEqual(res_pol["restartPolicy"], "no")

            # 2. Image pull records `pulledAtMs` and sorts `pulled_desc` vs `pulled_asc` vs `created_desc`
            now_sec[0] = 1_794_500_000.0
            backend.pull_image(image_ref="vaultwarden/server:1.32.0")
            imgs_pulled_desc = backend.list_images("pulled_desc")
            self.assertEqual(imgs_pulled_desc[0]["repository"], "vaultwarden/server")
            imgs_created_desc = backend.list_images("created_desc")
            self.assertEqual(imgs_created_desc[0]["repository"], "jellyfin/jellyfin")

            # 3. Compose AST security gate: block privileged, host network, docker.sock, /etc, JSON/flow/anchors/env_file
            unsafe_yamls = [
                ("PRIVILEGED_CONTAINER_DENIED", "services:\n  app:\n    image: alpine\n    privileged: true\n"),
                (
                    "PRIVILEGED_CONTAINER_DENIED",
                    '{"services":{"app":{"image":"alpine","privileged":true,"volumes":["/etc:/host-etc"]}}}',
                ),
                (
                    "SYSTEM_MOUNT_DENIED",
                    '{"services":{"app":{"image":"alpine","volumes":["/etc:/host-etc"]}}}',
                ),
                (
                    "SYSTEM_MOUNT_DENIED",
                    "services:\n  app:\n    image: alpine\n    volumes:\n      - type: bind\n        source: /etc\n        target: /host-etc\n",
                ),
                (
                    "UNSUPPORTED_COMPOSE_SYNTAX",
                    "services:\n  app: {image: alpine, privileged: true}\n",
                ),
                (
                    "UNSUPPORTED_COMPOSE_SYNTAX",
                    "services:\n  app:\n    image: &a alpine\n",
                ),
                (
                    "UNSUPPORTED_COMPOSE_FIELD",
                    "services:\n  app:\n    image: alpine\n    env_file: /etc/shadow\n",
                ),
                ("HOST_NAMESPACE_DENIED", "services:\n  app:\n    image: alpine\n    network_mode: host\n"),
                ("DANGEROUS_CAPABILITY_DENIED", "services:\n  app:\n    image: alpine\n    cap_add:\n      - SYS_ADMIN\n"),
                ("DANGEROUS_CAPABILITY_DENIED", "services:\n  app:\n    image: alpine\n    cap_add:\n      - SYS_TIME\n"),
                ("DANGEROUS_CAPABILITY_DENIED", "services:\n  app:\n    image: alpine\n    cap_add:\n      - sys_nice\n"),
                ("DANGEROUS_CAPABILITY_DENIED", "services:\n  app:\n    image: alpine\n    cap_add:\n      - CAP_NET_ADMIN\n"),
                (
                    "COMPOSE_INTERPOLATION_DENIED",
                    '{"services":{"app":{"image":"alpine","cap_add":["${PR30_MISSING:-SYS_ADMIN}"]}}}',
                ),
                (
                    "COMPOSE_INTERPOLATION_DENIED",
                    "services:\n  app:\n    image: alpine\n    cap_add:\n      - $PR30_MISSING\n",
                ),
                (
                    "COMPOSE_INTERPOLATION_DENIED",
                    "services:\n  app:\n    image: alpine\n    security_opt:\n      - '${OPT:-seccomp:unconfined}'\n",
                ),
                (
                    "COMPOSE_INTERPOLATION_DENIED",
                    "services:\n  app:\n    image: alpine\n    volumes:\n      - '/nas/pool0/u10001/data/${ESCAPE:-../../../etc}:/data'\n",
                ),
                (
                    "SECURITY_OPT_DOWNGRADE_DENIED",
                    "services:\n  app:\n    image: alpine\n    security_opt:\n      - systempaths=unconfined\n",
                ),
                ("SYSTEM_MOUNT_DENIED", "services:\n  app:\n    image: alpine\n    volumes:\n      - /var/run/docker.sock:/var/run/docker.sock\n"),
                ("SYSTEM_MOUNT_DENIED", "services:\n  app:\n    image: alpine\n    volumes:\n      - /etc:/host-etc:ro\n"),
                (
                    "EXTERNAL_VOLUME_DENIED",
                    "services:\n  app:\n    image: alpine\n    volumes:\n      - extdata:/data\nvolumes:\n  extdata:\n    external: true\n",
                ),
                (
                    "EXTERNAL_VOLUME_DENIED",
                    "services:\n  app:\n    image: alpine\n    volumes:\n      - extdata:/data\nvolumes:\n  extdata:\n    name: miot_central_data\n",
                ),
                (
                    "INVALID_STACK_NAME",
                    "name: other-project\nservices:\n  app:\n    image: alpine\n",
                ),
            ]
            for expected_code, bad_yaml in unsafe_yamls:
                with self.assertRaises(SecurityBoundaryError) as ctx_yml:
                    backend.deploy_compose_stack(stack_name="bad-stack", yaml_text=bad_yaml)
                self.assertEqual(ctx_yml.exception.code, expected_code)

            # Allowlisted minimal capabilities (e.g. NET_BIND_SERVICE, CHOWN) succeed
            ok_cap_res = backend.deploy_compose_stack(
                stack_name="safe-cap-stack",
                yaml_text=(
                    "services:\n"
                    "  app:\n"
                    "    image: alpine:3.20\n"
                    "    cap_add:\n"
                    "      - NET_BIND_SERVICE\n"
                    "      - CAP_CHOWN\n"
                ),
            )
            self.assertTrue(ok_cap_res["ok"])

            # Pre-existing unowned Docker volume with matching name MUST be rejected
            named_vol_yaml = (
                "services:\n"
                "  app:\n"
                "    image: vaultwarden/server:1.32.0\n"
                "    volumes:\n"
                "      - appdata:/data\n"
                "volumes:\n"
                "  appdata:\n"
            )
            existing_volumes["xmhub_vault-stack_appdata"] = {
                "Name": "xmhub_vault-stack_appdata",
                "Labels": {"com.docker.compose.project": "foreign-project"},
                "Options": {},
            }
            with self.assertRaises(SecurityBoundaryError) as ctx_unowned:
                backend.deploy_compose_stack(stack_name="vault-stack", yaml_text=named_vol_yaml)
            self.assertEqual(ctx_unowned.exception.code, "UNOWNED_DOCKER_VOLUME")

            # Non-existent volume deploys cleanly with scoped name + ownership labels, and re-deploy succeeds when owned
            existing_volumes.clear()
            dep_vol_res = backend.deploy_compose_stack(stack_name="vault-stack", yaml_text=named_vol_yaml)
            self.assertTrue(dep_vol_res["ok"])
            saved_vault = json.loads((root / "dk-compose" / "vault-stack" / "compose.yaml").read_text(encoding="utf-8"))
            self.assertEqual(saved_vault["volumes"]["appdata"]["name"], "xmhub_vault-stack_appdata")
            self.assertEqual(saved_vault["volumes"]["appdata"]["labels"]["io.xiaomi.pluginhub.stack"], "vault-stack")
            existing_volumes["xmhub_vault-stack_appdata"] = {
                "Name": "xmhub_vault-stack_appdata",
                "Labels": saved_vault["volumes"]["appdata"]["labels"],
                "Options": {},
            }
            self.assertTrue(backend.deploy_compose_stack(stack_name="vault-stack", yaml_text=named_vol_yaml)["ok"])

            valid_yaml = (
                "name: media-stack\n"
                "services:\n"
                "  jellyfin:\n"
                "    image: jellyfin/jellyfin:10.9.11\n"
                "    restart: unless-stopped\n"
                "    volumes:\n"
                "      - /nas/pool0/u10001/data/Docker/jellyfin/config:/config\n"
                "      - type: bind\n"
                "        source: /nas/pool0/u10001/data/MediaLibrary\n"
                "        target: /media\n"
                "        read_only: true\n"
            )
            dep_res = backend.deploy_compose_stack(stack_name="media-stack", yaml_text=valid_yaml)
            self.assertTrue(dep_res["ok"])
            saved_compose = (root / "dk-compose" / "media-stack" / "compose.yaml").read_text(encoding="utf-8")
            parsed_saved = json.loads(saved_compose)
            self.assertEqual(parsed_saved["services"]["jellyfin"]["image"], "jellyfin/jellyfin:10.9.11")
            self.assertIn((pool_mount / "u10001" / "data" / "Docker" / "jellyfin" / "config").resolve().as_posix(), saved_compose)

            # 4. Structured error reason enums (PORT_CONFLICT, PULL_TIMEOUT, MOUNT_PERMISSION_DENIED)
            simulated_err["compose"] = "Error starting userland proxy: listen tcp4 0.0.0.0:8096: bind: address already in use"
            with self.assertRaises(SecurityBoundaryError) as ctx_port:
                backend.deploy_compose_stack(stack_name="media-stack", yaml_text=valid_yaml)
            self.assertEqual(ctx_port.exception.code, "PORT_CONFLICT")

            simulated_err["pull"] = "Error response from daemon: Get https://ghcr.io/v2/: net/http: TLS handshake timeout"
            with self.assertRaises(SecurityBoundaryError) as ctx_to:
                backend.pull_image(image_ref="ghcr.io/immich-app/immich-server:release")
            self.assertEqual(ctx_to.exception.code, "PULL_TIMEOUT")

            # 5. HTTP server integration check
            ui_dir = root / "dk-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            srv = DockerCtlHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
            )
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}/plugin/u10001/dockerctl"
                with urllib.request.urlopen(f"{base}/api/health", timeout=5) as rh:
                    self.assertEqual(rh.status, 200)
                idx_req = urllib.request.Request(
                    f"{base}/index.html",
                    headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.pc"},
                )
                with urllib.request.urlopen(idx_req, timeout=5) as r_idx:
                    html = r_idx.read().decode("utf-8")
                csrf = html.split('name="csrf" content="')[1].split('"')[0]
                sess_tok = html.split('name="sess" content="')[1].split('"')[0]
                stop_miot = urllib.request.Request(
                    f"{base}/api/containers/action",
                    data=json.dumps({"id": "miot_central", "action": "stop"}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-Dockerctl-Session": sess_tok,
                        "X-CSRF-Token": csrf,
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_http_prot:
                    urllib.request.urlopen(stop_miot, timeout=5)
                self.assertEqual(ctx_http_prot.exception.code, 403)
                err_payload = json.loads(ctx_http_prot.exception.read().decode("utf-8"))
                ctx_http_prot.exception.close()
                self.assertEqual(err_payload["errorCode"], "PROTECTED_CONTAINER")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_webdav_zero_secret_echo_ssrf_guard_sandbox_and_rclone_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            rclone_calls: list[tuple[list[str], str, str, str]] = []
            copy_entered = threading.Event()
            copy_release = threading.Event()

            def fake_rclone_runner(
                _bin: str,
                args: list[str],
                *,
                dav_url: str,
                username: str,
                password: str,
                timeout_sec: float = 60.0,
            ) -> tuple[int, str, str]:
                rclone_calls.append((args, dav_url, username, password))
                if args[0] == "lsjson":
                    return (
                        0,
                        json.dumps(
                            [
                                {"Name": "Backup", "IsDir": True},
                                {"Name": "Archive", "IsDir": True},
                            ]
                        ),
                        "",
                    )
                if args[0] == "copy":
                    copy_entered.set()
                    copy_release.wait(timeout=5.0)
                return 0, "", ""

            backend = WebdavBackend(
                state_dir=root / "wd-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                rclone_runner=fake_rclone_runner,
            )
            ui_dir = root / "wd-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            srv = WebdavHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
            )
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}/plugin/u10001/webdav"
                idx_req = urllib.request.Request(
                    f"{base}/index.html",
                    headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.pc"},
                )
                with urllib.request.urlopen(idx_req, timeout=5) as r_idx:
                    html = r_idx.read().decode("utf-8")
                csrf = html.split('name="csrf" content="')[1].split('"')[0]
                sess_tok = html.split('name="sess" content="')[1].split('"')[0]
                hdrs = {
                    "Content-Type": "application/json",
                    "X-Webdav-Session": sess_tok,
                    "X-CSRF-Token": csrf,
                }

                # 1. SSRF guard blocks loopback, cloud metadata 169.254.169.254, and file:// scheme
                for bad_url in (
                    "http://127.0.0.1:8080/dav",
                    "http://[::ffff:127.0.0.1]:18080/dav",
                    "http://[::ffff:169.254.169.254]/latest/meta-data",
                    "http://[2002:7f00:0001::1]/dav",
                    "http://[fe80::1%25eth0]/dav",
                    "http://127.1/dav",
                    "http://2130706433/dav",
                    "http://0177.0.0.1/dav",
                    "http://0x7f000001/dav",
                    "http://169.254.169.254/latest/meta-data",
                    "file:///etc/passwd",
                    "https://user:pass@dav.example.com/files",
                ):
                    bad_conn_req = urllib.request.Request(
                        f"{base}/api/connections",
                        data=json.dumps({"name": "Bad", "url": bad_url}).encode("utf-8"),
                        headers=hdrs,
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_ssrf:
                        urllib.request.urlopen(bad_conn_req, timeout=5)
                    self.assertIn(ctx_ssrf.exception.code, (400, 403))
                    ctx_ssrf.exception.close()

                # DNS AAAA resolving to ::ffff:127.0.0.1 is ALSO blocked on resolve_dns=True!
                from hub.services.webdav_service import validate_remote_webdav_url
                import socket as _sock
                with unittest.mock.patch(
                    "hub.services.webdav_service.socket.getaddrinfo",
                    return_value=[(_sock.AF_INET6, _sock.SOCK_STREAM, 6, "", ("::ffff:127.0.0.1", 443, 0, 0))],
                ):
                    with self.assertRaises(SecurityBoundaryError):
                        validate_remote_webdav_url("https://rebind.attacker.example/dav", resolve_dns=True)
                # Legitimate LAN private IPv4 WebDAV server remains permitted
                self.assertEqual(
                    validate_remote_webdav_url("http://192.168.31.200:5005/dav"),
                    "http://192.168.31.200:5005/dav",
                )

                # 2. Valid connection stores password in 0600 file and NEVER echoes password in status/list!
                conn_req = urllib.request.Request(
                    f"{base}/api/connections",
                    data=json.dumps(
                        {
                            "name": "家庭异地备份盘",
                            "url": "https://dav.family-cloud.example:5006/webdav",
                            "username": "backup_admin",
                            "password": "super-secret-dav-password-2026",
                        }
                    ).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(conn_req, timeout=5) as r_conn:
                    conn_body = r_conn.read().decode("utf-8")
                    conn_obj = json.loads(conn_body)["connection"]
                self.assertNotIn("super-secret-dav-password-2026", conn_body)
                self.assertTrue(conn_obj["hasPassword"])
                cid = conn_obj["id"]

                # 2b. Origin-bound credential protection: changing host/scheme/port with blank password MUST fail
                # and MUST NEVER leak the saved secret to a different site!
                for changed_origin_url in (
                    "https://attacker-sink.example:5006/webdav",
                    "http://dav.family-cloud.example:5006/webdav",
                    "https://dav.family-cloud.example:8443/webdav",
                ):
                    hijack_req = urllib.request.Request(
                        f"{base}/api/connections",
                        data=json.dumps(
                            {
                                "id": cid,
                                "name": "家庭异地备份盘",
                                "url": changed_origin_url,
                                "username": "backup_admin",
                                "password": "",
                            }
                        ).encode("utf-8"),
                        headers=hdrs,
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_hijack:
                        urllib.request.urlopen(hijack_req, timeout=5)
                    self.assertEqual(ctx_hijack.exception.code, 400)
                    hijack_err = json.loads(ctx_hijack.exception.read().decode("utf-8"))
                    ctx_hijack.exception.close()
                    self.assertEqual(hijack_err["errorCode"], "CREDENTIALS_REENTRY_REQUIRED")

                # Same-origin subpath edit keeps origin-bound secret intact
                same_origin_req = urllib.request.Request(
                    f"{base}/api/connections",
                    data=json.dumps(
                        {
                            "id": cid,
                            "name": "家庭异地备份盘",
                            "url": "https://dav.family-cloud.example:5006/webdav",
                            "username": "backup_admin",
                            "password": "",
                        }
                    ).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(same_origin_req, timeout=5) as r_same:
                    same_obj = json.loads(r_same.read().decode("utf-8"))["connection"]
                self.assertTrue(same_obj["hasPassword"])

                # 3. Settings toggle (HTTPS 5006 + readOnlyGuest)
                set_req = urllib.request.Request(
                    f"{base}/api/settings",
                    data=json.dumps({"httpsEnabled": True, "readOnlyGuest": True}).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(set_req, timeout=5) as r_set:
                    settings = json.loads(r_set.read().decode("utf-8"))["settings"]
                self.assertTrue(settings["readOnlyGuest"])

                # 4. Remote directory listing + task creation + run_now via rclone without password in args!
                rem_dirs_req = urllib.request.Request(
                    f"{base}/api/directories?target=remote&connectionId={cid}&parent=/",
                    headers={"X-Webdav-Session": sess_tok},
                )
                with urllib.request.urlopen(rem_dirs_req, timeout=5) as r_rd:
                    rem_dirs = json.loads(r_rd.read().decode("utf-8"))["directories"]
                self.assertEqual(rem_dirs, ["/Archive", "/Backup"])

                (pool_mount / "u10001" / "data" / "Photos").mkdir(parents=True, exist_ok=True)
                task_req = urllib.request.Request(
                    f"{base}/api/tasks",
                    data=json.dumps(
                        {
                            "name": "家庭相册异地备份",
                            "direction": "upload",
                            "connectionId": cid,
                            "nasPath": "/nas/pool0/u10001/data/Photos",
                            "remotePath": "/Backup",
                            "schedule": "6h",
                        }
                    ).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(task_req, timeout=5) as r_t:
                    task_obj = json.loads(r_t.read().decode("utf-8"))["task"]
                self.assertIn("NAS (/nas/pool0/u10001/data/Photos) → 家庭异地备份盘 (/Backup)", task_obj["routeSummaryText"])

                run_req = urllib.request.Request(
                    f"{base}/api/tasks/action",
                    data=json.dumps({"taskId": task_obj["id"], "action": "run_now"}).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(run_req, timeout=5) as r_run:
                    self.assertEqual(r_run.status, 202)
                    run_payload = json.loads(r_run.read().decode("utf-8"))
                self.assertTrue(run_payload["accepted"])
                self.assertEqual(run_payload["task"]["status"], "running")
                self.assertFalse(run_payload["task"]["serverConfirmedCompleted"])
                self.assertTrue(copy_entered.wait(timeout=3.0))

                # Persisted state on disk and live `/api/tasks` MUST show `running` while rclone executes!
                persisted_mid = json.loads((root / "wd-state" / "webdav-state.json").read_text(encoding="utf-8"))
                self.assertEqual(persisted_mid["tasks"][0]["status"], "running")
                with self.assertRaises(SecurityBoundaryError) as ctx_del_running:
                    backend.run_or_delete_task(task_id=task_obj["id"], action="delete")
                self.assertEqual(ctx_del_running.exception.code, "TASK_ALREADY_RUNNING")
                self.assertEqual(ctx_del_running.exception.status, 409)
                with self.assertRaises(SecurityBoundaryError) as ctx_dup_run:
                    backend.run_or_delete_task(task_id=task_obj["id"], action="run_now")
                self.assertEqual(ctx_dup_run.exception.code, "TASK_ALREADY_RUNNING")
                self.assertEqual(ctx_dup_run.exception.status, 409)

                # Release background copy and verify transition to `completed`
                copy_release.set()
                import time as _time
                deadline = _time.monotonic() + 3.0
                final_task: dict[str, object] | None = None
                while _time.monotonic() < deadline:
                    tasks_req = urllib.request.Request(
                        f"{base}/api/tasks",
                        headers={"X-Webdav-Session": sess_tok},
                    )
                    with urllib.request.urlopen(tasks_req, timeout=5) as r_tasks:
                        t_list = json.loads(r_tasks.read().decode("utf-8"))["tasks"]
                    if t_list and t_list[0]["status"] == "completed":
                        final_task = t_list[0]
                        break
                    _time.sleep(0.03)
                self.assertIsNotNone(final_task)
                assert final_task is not None
                self.assertTrue(final_task["serverConfirmedCompleted"])
                self.assertEqual(final_task["status"], "completed")
                # Password passed via env/kwarg, NEVER inside rclone CLI args!
                for cli_args, _, _, _ in rclone_calls:
                    self.assertNotIn("super-secret-dav-password-2026", " ".join(cli_args))
                self.assertEqual(
                    backend.run_or_delete_task(task_id=task_obj["id"], action="delete")["deletedTaskId"],
                    task_obj["id"],
                )
            finally:
                srv.shutdown()
                srv.server_close()

    def test_webdav_periodic_scheduler_executes_due_tasks_without_manual_run_now(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            now_sec = [1_795_000_000.0]
            copy_invocations: list[tuple[list[str], str]] = []
            ran_event = threading.Event()

            def fake_rclone_runner(
                _bin: str,
                args: list[str],
                *,
                dav_url: str,
                username: str,
                password: str,
                timeout_sec: float = 60.0,
            ) -> tuple[int, str, str]:
                if args[0] == "copy":
                    copy_invocations.append((args, dav_url))
                    ran_event.set()
                return 0, "", ""

            backend = WebdavBackend(
                state_dir=root / "wd-sched-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                rclone_runner=fake_rclone_runner,
                wall_clock=lambda: now_sec[0],
                auto_start_scheduler=True,
                scheduler_poll_sec=0.05,
            )
            try:
                conn = backend.upsert_connection(
                    name="定时归档远端",
                    url="https://dav.archive-node.example/files",
                    username="archiver",
                    password="sched-secret-password",
                )
                (pool_mount / "u10001" / "data" / "Documents").mkdir(parents=True, exist_ok=True)
                sched_task = backend.create_task(
                    name="每小时自动归档",
                    direction="upload",
                    connection_id=conn["id"],
                    nas_path="/nas/pool0/u10001/data/Documents",
                    remote_path="/Hourly",
                    schedule="1h",
                )
                self.assertEqual(sched_task["nextRunAt"], 1_795_003_600)
                manual_task = backend.create_task(
                    name="仅手动同步",
                    direction="download",
                    connection_id=conn["id"],
                    nas_path="/nas/pool0/u10001/data/Downloads",
                    remote_path="/Manual",
                    schedule="manual",
                )
                self.assertIsNone(manual_task["nextRunAt"])

                # Before interval elapses, background scheduler does not run copy
                time.sleep(0.12)
                self.assertEqual(len(copy_invocations), 0)

                # Advance wall clock by 1h; background scheduler loop automatically runs `sched_task` without `run_now`!
                now_sec[0] += 3601.0
                self.assertTrue(ran_event.wait(timeout=3.0))
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    st = backend.get_status()
                    t_map = {t["id"]: t for t in st["tasks"]}
                    if t_map[sched_task["id"]]["status"] == "completed":
                        break
                    time.sleep(0.03)
                st_after = backend.get_status()
                tasks_by_id = {t["id"]: t for t in st_after["tasks"]}
                self.assertEqual(tasks_by_id[sched_task["id"]]["status"], "completed")
                self.assertTrue(tasks_by_id[sched_task["id"]]["serverConfirmedCompleted"])
                self.assertEqual(tasks_by_id[sched_task["id"]]["nextRunAt"], 1_795_003_601 + 3600)
                # Manual task stays queued untouched
                self.assertEqual(tasks_by_id[manual_task["id"]]["status"], "queued")
                self.assertEqual(len(copy_invocations), 1)
            finally:
                backend.close()

    def test_webdav_rclone_runner_progress_stall_watchdog_without_fixed_wall_cap(self) -> None:
        import subprocess as _sp
        import sys as _sys
        import time as _time
        from hub.services.webdav_service import _default_rclone_runner

        with tempfile.TemporaryDirectory() as tmp:
            fake_script = Path(tmp) / "fake_rclone.py"
            fake_script.write_text(
                "import json, os, sys, time\n"
                "mode = os.environ.get('FAKE_RCLONE_MODE', 'progress')\n"
                "if mode == 'progress':\n"
                "    for i in range(1, 8):\n"
                "        sys.stderr.write(json.dumps({'stats': {'bytes': i * 4096}}) + '\\n')\n"
                "        sys.stderr.flush()\n"
                "        time.sleep(0.06)\n"
                "    sys.exit(0)\n"
                "for _ in range(40):\n"
                "    sys.stderr.write(json.dumps({'stats': {'bytes': 0}}) + '\\n')\n"
                "    sys.stderr.flush()\n"
                "    time.sleep(0.06)\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            real_popen = _sp.Popen

            def _wrapped_popen(cmd: list[str], **kwargs: object) -> object:
                return real_popen([_sys.executable, "-u", str(fake_script), *cmd[1:]], **kwargs)  # type: ignore[arg-type]

            with unittest.mock.patch("hub.services.webdav_service.subprocess.Popen", side_effect=_wrapped_popen):
                # 1. Steady byte progress survives well beyond `timeout_sec` (0.42s > 2x 0.18s stall window)!
                with unittest.mock.patch.dict("os.environ", {"FAKE_RCLONE_MODE": "progress"}):
                    rc_ok, _, _ = _default_rclone_runner(
                        "rclone",
                        ["copy", "--links=false", "src", "remote:dst"],
                        dav_url="https://dav.example.com/files",
                        username="u",
                        password="",
                        timeout_sec=0.18,
                    )
                self.assertEqual(rc_ok, 0)

                # 2. Zero-progress heartbeats trigger stall watchdog termination (`rc == 124`) promptly!
                t0 = _time.monotonic()
                with unittest.mock.patch.dict("os.environ", {"FAKE_RCLONE_MODE": "stalled"}):
                    rc_stall, _, err_stall = _default_rclone_runner(
                        "rclone",
                        ["copy", "--links=false", "src", "remote:dst"],
                        dav_url="https://dav.example.com/files",
                        username="u",
                        password="",
                        timeout_sec=0.18,
                    )
                elapsed = _time.monotonic() - t0
                self.assertEqual(rc_stall, 124)
                self.assertIn("stalled without progress", err_stall)
                self.assertLess(elapsed, 1.5)

    def test_unmounted_pool_fails_closed_across_webdav_download_cloudsync_and_dockerctl(self) -> None:
        from hub.services.cloudsync_service import CloudSyncBackend
        from hub.services.download_service import DownloadBackend, MotrixServerRpcDriver

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_pool = root / "missing-pool0"

            # 1. Read-only status queries MUST NOT create `missing_pool` or any subdirectory on disk
            wd = WebdavBackend(
                state_dir=root / "wd-state",
                pool_mount=missing_pool,
                owner_id="u10001",
                auto_start_scheduler=False,
            )
            try:
                wd_status = wd.get_status()
                self.assertFalse(wd_status["poolReady"])
                self.assertEqual(wd_status["nasDirectories"], [])
                self.assertFalse(missing_pool.exists())
                conn = wd.upsert_connection(
                    name="测试远端",
                    url="https://93.184.216.34/dav",
                    username="u",
                    password="p",
                )
                with self.assertRaises(SecurityBoundaryError) as ctx_wd:
                    wd.create_task(
                        name="未挂载写入拦截",
                        direction="download",
                        connection_id=conn["id"],
                        nas_path="/nas/pool0/u10001/data/Photos",
                        remote_path="/Photos",
                        schedule="manual",
                    )
                self.assertEqual(ctx_wd.exception.code, "DATA_POOL_NOT_READY")
                self.assertEqual(ctx_wd.exception.status, 503)
                self.assertFalse(missing_pool.exists())
            finally:
                wd.close()

            # 2. DownloadBackend status stays read-only; create_task fails closed on unmounted stub
            unmounted_stub = root / "unmounted-pool0"
            unmounted_stub.mkdir()
            dl = DownloadBackend(
                provider_id="motrix",
                state_dir=root / "dl-state",
                pool_mount=unmounted_stub,
                owner_id="u10001",
                driver=MotrixServerRpcDriver(api_url="http://127.0.0.1:1", timeout_sec=0.2),
                require_pool_mount=True,
                mount_checker=lambda _p: False,
            )
            dl_st = dl.get_status()
            self.assertFalse(dl_st["poolReady"])
            self.assertEqual(list(unmounted_stub.iterdir()), [])
            with self.assertRaises(SecurityBoundaryError) as ctx_dl:
                dl.create_task(
                    source_uri="https://93.184.216.34/file.iso",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
            self.assertEqual(ctx_dl.exception.code, "DATA_POOL_NOT_READY")
            self.assertEqual(ctx_dl.exception.status, 503)
            self.assertEqual(list(unmounted_stub.iterdir()), [])

            # 3. CloudSyncBackend rejects task creation when pool is unmounted without writing to stub
            cs = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-state",
                pool_mount=unmounted_stub,
                owner_id="u10001",
                start_workers=False,
                require_pool_mount=True,
                mount_checker=lambda _p: False,
            )
            self.assertFalse(cs.get_status()["poolReady"])
            with self.assertRaises(SecurityBoundaryError) as ctx_cs:
                cs.create_task(
                    name="未挂载云同步",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/Photos",
                    cloud_path="/Photos",
                    schedule="manual",
                )
            self.assertEqual(ctx_cs.exception.code, "DATA_POOL_NOT_READY")
            self.assertEqual(ctx_cs.exception.status, 503)
            self.assertEqual(list(unmounted_stub.iterdir()), [])

            # 4. DockerCtlBackend rejects Compose bind mount creation when pool is unmounted
            dk = DockerCtlBackend(
                state_dir=root / "dk-state",
                compose_dir=root / "dk-compose",
                pool_mount=unmounted_stub,
                owner_id="u10001",
                cmd_runner=lambda _argv, _t: (0, "", ""),
                require_pool_mount=True,
                mount_checker=lambda _p: False,
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_dk:
                dk.deploy_compose_stack(
                    stack_name="media-stack",
                    yaml_text=(
                        "name: media-stack\n"
                        "services:\n"
                        "  app:\n"
                        "    image: alpine:3.20\n"
                        "    volumes:\n"
                        "      - /nas/pool0/u10001/data/app:/data\n"
                    ),
                )
            self.assertEqual(ctx_dk.exception.code, "DATA_POOL_NOT_READY")
            self.assertEqual(ctx_dk.exception.status, 503)
            self.assertEqual(list(unmounted_stub.iterdir()), [])

    def test_concurrent_deploy_compose_stack_serializes_same_stack_without_overwriting_mid_run(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)

            first_up_entered = threading.Event()
            release_first_up = threading.Event()
            executed_images: list[str] = []
            rec_lock = threading.Lock()

            def recording_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if len(argv) >= 5 and argv[1] == "compose" and argv[2] == "-f":
                    is_first = not first_up_entered.is_set()
                    if is_first:
                        first_up_entered.set()
                        release_first_up.wait(timeout=5.0)
                    doc = json.loads(Path(argv[3]).read_text(encoding="utf-8"))
                    img = str(doc["services"]["app"]["image"])
                    with rec_lock:
                        executed_images.append(img)
                return 0, "", ""

            dk = DockerCtlBackend(
                state_dir=root / "dk-serial-state",
                compose_dir=root / "dk-serial-compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=recording_runner,
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )

            yaml_320 = "name: edge-proxy\nservices:\n  app:\n    image: alpine:3.20\n"
            yaml_321 = "name: edge-proxy\nservices:\n  app:\n    image: alpine:3.21\n"
            errors: list[Exception] = []

            def run_deploy(yml: str) -> None:
                try:
                    dk.deploy_compose_stack(stack_name="edge-proxy", yaml_text=yml)
                except Exception as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=run_deploy, args=(yaml_320,))
            t2 = threading.Thread(target=run_deploy, args=(yaml_321,))
            t1.start()
            self.assertTrue(first_up_entered.wait(timeout=3.0))
            t2.start()
            # Give t2 time to attempt acquiring the per-stack lock while t1's `docker compose up` is in-flight
            time.sleep(0.08)
            release_first_up.set()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

            self.assertEqual(errors, [])
            # First `docker compose up` MUST read `alpine:3.20` (NOT overwritten mid-flight by t2's `3.21`!),
            # and second `docker compose up` reads `alpine:3.21` matching the final file on disk!
            self.assertEqual(executed_images, ["alpine:3.20", "alpine:3.21"])
            final_doc = json.loads((root / "dk-serial-compose" / "edge-proxy" / "compose.yaml").read_text(encoding="utf-8"))
            self.assertEqual(final_doc["services"]["app"]["image"], "alpine:3.21")

    def test_webdav_upload_rejects_missing_or_renamed_nas_source_without_creating_empty_dir(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "hub.services.webdav_service.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
        ):
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            docs_dir = pool_mount / "u10001" / "data" / "DocsSource"
            docs_dir.mkdir(parents=True)
            (docs_dir / "ledger.xlsx").write_bytes(b"important-sheet")

            now_sec = [1_800_000_000.0]
            rclone_calls: list[list[str]] = []

            def fake_rclone(bin_path: str, args: list[str], **kwargs: Any) -> tuple[int, str, str]:
                if args and args[0] == "copy":
                    rclone_calls.append(list(args))
                return 0, "", ""

            backend = WebdavBackend(
                state_dir=root / "wd-missing-src-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                rclone_runner=fake_rclone,
                wall_clock=lambda: now_sec[0],
                auto_start_scheduler=False,
            )
            conn = backend.upsert_connection(
                name="异地备份端",
                url="https://dav.backup-remote.example/files",
                username="archiver",
                password="secret-password",
            )

            with self.assertRaises(SecurityBoundaryError) as ctx_missing:
                backend.create_task(
                    name="不存在的上传源",
                    direction="upload",
                    connection_id=conn["id"],
                    nas_path="/nas/pool0/u10001/data/NoSuchFolder",
                    remote_path="/Remote",
                    schedule="1h",
                )
            self.assertEqual(ctx_missing.exception.code, "SOURCE_DIR_MISSING")
            self.assertFalse((pool_mount / "u10001" / "data" / "NoSuchFolder").exists())

            task = backend.create_task(
                name="文档上传",
                direction="upload",
                connection_id=conn["id"],
                nas_path="/nas/pool0/u10001/data/DocsSource",
                remote_path="/RemoteDocs",
                schedule="1h",
            )
            # Rename `DocsSource` away before scheduled execution
            docs_dir.rename(pool_mount / "u10001" / "data" / "DocsRenamed")
            now_sec[0] += 3605.0
            backend.tick_scheduler()

            t_after = backend.get_status()["tasks"][0]
            self.assertEqual(t_after["status"], "failed")
            self.assertFalse(t_after["serverConfirmedCompleted"])
            self.assertIn("不存在或已被改名", t_after["lastRunText"])
            self.assertFalse(docs_dir.exists())
            self.assertEqual(rclone_calls, [])

    def test_webdav_start_persist_failure_rolls_back_running_state_allowing_retry_and_delete(self) -> None:
        import errno

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            src_dir = pool_mount / "u10001" / "data" / "SyncDocs"
            src_dir.mkdir(parents=True)
            (src_dir / "doc.txt").write_bytes(b"hello")

            rclone_calls: list[list[str]] = []

            def fake_rclone(bin_p: str, args: list[str], **_kw: Any) -> tuple[int, str, str]:
                if args and args[0] == "copy":
                    rclone_calls.append(args)
                return 0, "", ""

            backend = WebdavBackend(
                state_dir=root / "webdav-enospc-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                rclone_runner=fake_rclone,
                auto_start_scheduler=False,
            )
            with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
                conn = backend.upsert_connection(
                    name="CloudDAV",
                    url="https://93.184.216.34/dav",
                    username="alice",
                    password="secret-password",
                )
                task = backend.create_task(
                    name="文档备份",
                    direction="upload",
                    connection_id=conn["id"],
                    nas_path="/nas/pool0/u10001/data/SyncDocs",
                    remote_path="/Backup",
                    schedule="manual",
                )

                # Simulate disk full (`ENOSPC`) when persisting the `running` start state:
                with mock.patch.object(
                    backend, "_persist_locked", side_effect=OSError(errno.ENOSPC, "No space left on device")
                ):
                    with self.assertRaises(OSError):
                        backend.run_or_delete_task(task_id=task["id"], action="run_now")

                self.assertEqual(rclone_calls, [])
                self.assertEqual(len(backend._running_task_ids), 0)
                self.assertNotEqual(backend.get_status()["tasks"][0]["status"], "running")

                # Once disk space recovers, retrying `run_now` and subsequently `delete` MUST succeed without `TASK_ALREADY_RUNNING`!
                res = backend.run_or_delete_task(task_id=task["id"], action="run_now")
                self.assertTrue(res["accepted"])
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if backend.get_status()["tasks"][0]["status"] == "completed":
                        break
                    time.sleep(0.02)
                self.assertEqual(backend.get_status()["tasks"][0]["status"], "completed")
                self.assertEqual(len(rclone_calls), 1)
                backend.run_or_delete_task(task_id=task["id"], action="delete")
                self.assertEqual(backend.get_status()["tasks"], [])
            backend.close()

    def test_webdav_scheduled_worker_start_failure_advances_next_run_and_persist_failure_resets_status(self) -> None:
        import errno

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "hub.services.webdav_service.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
        ):
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            docs_a = pool_mount / "u10001" / "data" / "DocsA"
            docs_b = pool_mount / "u10001" / "data" / "DocsB"
            docs_a.mkdir(parents=True)
            docs_b.mkdir(parents=True)
            (docs_a / "a.txt").write_bytes(b"a")
            (docs_b / "b.txt").write_bytes(b"b")

            now_sec = [1_800_000_000.0]
            rclone_calls: list[list[str]] = []

            def fake_rclone(bin_p: str, args: list[str], **_kw: Any) -> tuple[int, str, str]:
                if args and args[0] == "copy":
                    rclone_calls.append(list(args))
                return 0, "", ""

            backend = WebdavBackend(
                state_dir=root / "wd-sched-edge-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                rclone_runner=fake_rclone,
                wall_clock=lambda: now_sec[0],
                auto_start_scheduler=False,
            )
            try:
                conn = backend.upsert_connection(
                    name="EdgeDAV",
                    url="https://93.184.216.34/dav",
                    username="alice",
                    password="secret-password",
                )
                task_a = backend.create_task(
                    name="任务A",
                    direction="upload",
                    connection_id=conn["id"],
                    nas_path="/nas/pool0/u10001/data/DocsA",
                    remote_path="/A",
                    schedule="1h",
                )
                task_b = backend.create_task(
                    name="任务B",
                    direction="upload",
                    connection_id=conn["id"],
                    nas_path="/nas/pool0/u10001/data/DocsB",
                    remote_path="/B",
                    schedule="1h",
                )

                # 1. `worker.start()` failure during scheduled tick MUST advance `nextRunAt` to avoid spin-looping!
                now_sec[0] += 3605.0
                start_attempts = [0]

                def fail_thread_start(self_thread: threading.Thread) -> None:
                    start_attempts[0] += 1
                    raise RuntimeError("can't start new thread")

                with mock.patch("hub.services.webdav_service.threading.Thread.start", autospec=True, side_effect=fail_thread_start):
                    triggered = backend.tick_scheduler()
                self.assertEqual(triggered, [])
                self.assertEqual(start_attempts[0], 2)
                for tid in (task_a["id"], task_b["id"]):
                    t_item = next(t for t in backend.get_status()["tasks"] if t["id"] == tid)
                    self.assertEqual(t_item["status"], "failed")
                    self.assertFalse(t_item["serverConfirmedCompleted"])
                    self.assertEqual(t_item["nextRunAt"], int(now_sec[0]) + 3600)
                self.assertEqual(backend._running_task_ids, set())

                # Next tick immediately afterwards (before 3600s elapses) MUST NOT spin-retry!
                now_sec[0] += 5.0
                with mock.patch("hub.services.webdav_service.threading.Thread.start", autospec=True, side_effect=fail_thread_start):
                    backend.tick_scheduler()
                self.assertEqual(start_attempts[0], 2)

                # 2. Scheduled preflight failure + transient `_persist_locked()` OSError on task B MUST NOT block task A!
                now_sec[0] += 3605.0
                docs_b.rename(pool_mount / "u10001" / "data" / "DocsBMissing")
                orig_persist = backend._persist_locked
                persist_count = [0]

                def fail_first_persist() -> None:
                    persist_count[0] += 1
                    if persist_count[0] == 1:
                        raise OSError(errno.ENOSPC, "transient disk full")
                    orig_persist()

                with mock.patch.object(backend, "_persist_locked", side_effect=fail_first_persist):
                    triggered2 = backend.tick_scheduler()
                self.assertEqual(triggered2, [task_a["id"]])
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    ta = next(t for t in backend.get_status()["tasks"] if t["id"] == task_a["id"])
                    if ta["status"] == "completed":
                        break
                    time.sleep(0.02)
                self.assertEqual(
                    next(t for t in backend.get_status()["tasks"] if t["id"] == task_a["id"])["status"],
                    "completed",
                )
                self.assertEqual(len(rclone_calls), 1)

                # 3. `_finish_prepared_task` (`rc == 0`) with `raise_on_error=True` and persist OSError MUST NOT leave `completed`!
                finish_calls = [0]

                def fail_finish_persist() -> None:
                    finish_calls[0] += 1
                    if finish_calls[0] == 1:
                        orig_persist()
                        return
                    raise OSError(errno.ENOSPC, "disk full on finish")

                with mock.patch.object(backend, "_persist_locked", side_effect=fail_finish_persist):
                    with self.assertRaises(OSError):
                        backend._execute_task_sync(task_a["id"], raise_on_error=True, scheduled=False)
                ta_after = next(t for t in backend.get_status()["tasks"] if t["id"] == task_a["id"])
                self.assertEqual(ta_after["status"], "failed")
                self.assertFalse(ta_after["serverConfirmedCompleted"])
                self.assertEqual(backend._running_task_ids, set())
            finally:
                backend.close()

    def test_webdav_persist_failure_rollbacks_settings_connections_secrets_and_tasks(self) -> None:
        import errno

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "hub.services.webdav_service.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
        ):
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            docs_dir = pool_mount / "u10001" / "data" / "Docs"
            docs_dir.mkdir(parents=True)

            backend = WebdavBackend(
                state_dir=root / "wd-rollback-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                auto_start_scheduler=False,
            )
            try:
                conn = backend.upsert_connection(
                    name="PrimaryDAV",
                    url="https://93.184.216.34/dav",
                    username="alice",
                    password="orig-password",
                )
                task = backend.create_task(
                    name="DocsSync",
                    direction="upload",
                    connection_id=conn["id"],
                    nas_path="/nas/pool0/u10001/data/Docs",
                    remote_path="/Docs",
                    schedule="manual",
                )

                with mock.patch.object(backend, "_persist_locked", side_effect=OSError(errno.ENOSPC, "disk full")):
                    # 1. `update_settings` rollback
                    with self.assertRaises(OSError):
                        backend.update_settings(https_enabled=False, read_only_guest=True)
                    st1 = backend.get_status()["settings"]
                    self.assertTrue(st1["httpsEnabled"])
                    self.assertFalse(st1["readOnlyGuest"])

                    # 2. `upsert_connection` (create new) rollback (both state & secrets)
                    with self.assertRaises(OSError):
                        backend.upsert_connection(
                            name="GhostDAV",
                            url="https://93.184.216.34/ghost",
                            username="ghost",
                            password="ghost-password",
                        )
                    self.assertEqual([c["id"] for c in backend._state["connections"]], [conn["id"]])
                    self.assertEqual(list(backend._secrets.keys()), [conn["id"]])

                    # 3. `upsert_connection` (update existing URL/origin & password) rollback
                    with self.assertRaises(OSError):
                        backend.upsert_connection(
                            connection_id=conn["id"],
                            name="RenamedDAV",
                            url="https://93.184.216.34:8443/newdav",
                            username="bob",
                            password="new-password",
                        )
                    conn_mem = backend._state["connections"][0]
                    self.assertEqual(conn_mem["name"], "PrimaryDAV")
                    self.assertEqual(conn_mem["url"], "https://93.184.216.34/dav")
                    self.assertEqual(conn_mem["username"], "alice")
                    self.assertEqual(backend._resolve_connection_secret_locked(conn_mem), "orig-password")

                    # 4. `create_task` rollback
                    with self.assertRaises(OSError):
                        backend.create_task(
                            name="PhantomTask",
                            direction="upload",
                            connection_id=conn["id"],
                            nas_path="/nas/pool0/u10001/data/Docs",
                            remote_path="/Phantom",
                            schedule="manual",
                        )
                    self.assertEqual([t["id"] for t in backend._state["tasks"]], [task["id"]])

                    # 5. `run_or_delete_task(action="delete")` rollback
                    with self.assertRaises(OSError):
                        backend.run_or_delete_task(task_id=task["id"], action="delete")
                    self.assertEqual([t["id"] for t in backend._state["tasks"]], [task["id"]])

                # Delete task so `delete_connection` can be tested under persist failure
                backend.run_or_delete_task(task_id=task["id"], action="delete")
                with mock.patch.object(backend, "_persist_locked", side_effect=OSError(errno.ENOSPC, "disk full")):
                    with self.assertRaises(OSError):
                        backend.delete_connection(connection_id=conn["id"])
                    self.assertEqual([c["id"] for c in backend._state["connections"]], [conn["id"]])
                    self.assertEqual(
                        backend._resolve_connection_secret_locked(backend._state["connections"][0]),
                        "orig-password",
                    )

                # Once disk space recovers, deleting connection succeeds cleanly
                backend.delete_connection(connection_id=conn["id"])
                self.assertEqual(backend._state["connections"], [])
                self.assertEqual(backend._secrets, {})
            finally:
                backend.close()

    def test_webdav_two_phase_secret_commit_prevents_passwordless_or_corrupt_connection_on_restart(self) -> None:
        import errno
        from unittest import mock
        from hub.security import atomic_write_private_json as real_atomic_write_json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "Docs").mkdir(parents=True)
            state_dir = root / "wd-two-phase-state"

            backend = WebdavBackend(
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                auto_start_scheduler=False,
            )
            try:
                # 1. Create fails when writing secrets_file -> state_file NOT touched -> restart sees 0 connections!
                def fail_on_secrets(path: Path, payload: object, mode: int = 0o600) -> None:
                    if Path(path) == backend.secrets_file:
                        raise OSError(errno.ENOSPC, "secrets disk full")
                    real_atomic_write_json(path, payload, mode=mode)

                with mock.patch("hub.services.webdav_service.atomic_write_private_json", side_effect=fail_on_secrets):
                    with self.assertRaises(OSError):
                        backend.upsert_connection(
                            name="HalfWrittenDAV",
                            url="https://93.184.216.34/dav",
                            username="alice",
                            password="secret-password",
                        )
                self.assertEqual(backend.get_status()["connections"], [])

                restarted1 = WebdavBackend(
                    state_dir=state_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    auto_start_scheduler=False,
                )
                try:
                    self.assertEqual(restarted1.get_status()["connections"], [])
                    self.assertEqual(restarted1._secrets, {})
                finally:
                    restarted1.close()

                # 2. Create succeeds on Phase 1 (secrets_file) then fails on Phase 2 (state_file)
                def fail_on_state(path: Path, payload: object, mode: int = 0o600) -> None:
                    if Path(path) == backend.state_file:
                        raise OSError(errno.ENOSPC, "state disk full")
                    real_atomic_write_json(path, payload, mode=mode)

                with mock.patch("hub.services.webdav_service.atomic_write_private_json", side_effect=fail_on_state):
                    with self.assertRaises(OSError):
                        backend.upsert_connection(
                            name="Phase2FailDAV",
                            url="https://93.184.216.34/dav",
                            username="alice",
                            password="secret-password",
                        )
                self.assertEqual(backend.get_status()["connections"], [])

                restarted2 = WebdavBackend(
                    state_dir=state_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    auto_start_scheduler=False,
                )
                try:
                    self.assertEqual(restarted2.get_status()["connections"], [])
                    self.assertEqual(restarted2._secrets, {})
                    self.assertEqual(json.loads(restarted2.secrets_file.read_text(encoding="utf-8")), {})
                finally:
                    restarted2.close()

                # 3. Create valid connection, then fail Phase 2 while updating password/URL -> old secret intact!
                conn = backend.upsert_connection(
                    name="StableDAV",
                    url="https://93.184.216.34/dav",
                    username="alice",
                    password="orig-password",
                )
                with mock.patch("hub.services.webdav_service.atomic_write_private_json", side_effect=fail_on_state):
                    with self.assertRaises(OSError):
                        backend.upsert_connection(
                            connection_id=conn["id"],
                            name="StableDAV",
                            url="https://93.184.216.34:8443/dav2",
                            username="alice",
                            password="candidate-new-password",
                        )
                self.assertEqual(
                    backend._resolve_connection_secret_locked(backend._state["connections"][0]),
                    "orig-password",
                )

                backend.close()
                restarted3 = WebdavBackend(
                    state_dir=state_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    auto_start_scheduler=False,
                )
                try:
                    conns3 = restarted3.get_status()["connections"]
                    self.assertEqual(len(conns3), 1)
                    self.assertTrue(conns3[0]["hasPassword"])
                    self.assertEqual(conns3[0]["url"], "https://93.184.216.34/dav")
                    self.assertEqual(
                        restarted3._resolve_connection_secret_locked(restarted3._state["connections"][0]),
                        "orig-password",
                    )
                    # Uncommitted candidate secret was swept on startup -> only 1 active secretRef remains
                    self.assertEqual(len(json.loads(restarted3.secrets_file.read_text(encoding="utf-8"))), 1)

                    # 4. Successful password rotation updates secretRef and prunes superseded secretRef
                    restarted3.upsert_connection(
                        connection_id=conn["id"],
                        name="StableDAV",
                        url="https://93.184.216.34/dav",
                        username="alice",
                        password="rotated-password",
                    )
                    self.assertEqual(
                        restarted3._resolve_connection_secret_locked(restarted3._state["connections"][0]),
                        "rotated-password",
                    )
                    self.assertEqual(len(json.loads(restarted3.secrets_file.read_text(encoding="utf-8"))), 1)
                finally:
                    restarted3.close()
            finally:
                backend.close()

    def test_compose_deploy_failure_restores_prior_definition_and_hides_uncommitted_new_stack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            compose_dir = root / "dk-rollback-compose"

            mode = ["ok"]
            entered_new = threading.Event()
            release_new = threading.Event()

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if len(argv) >= 5 and argv[1] == "compose":
                    if mode[0] == "fail_rc":
                        return 1, "", "Bind for 0.0.0.0:8080 failed: port is already allocated"
                    if mode[0] == "raise":
                        raise RuntimeError("docker cli exploded")
                    if mode[0] == "gate_then_fail":
                        entered_new.set()
                        release_new.wait(timeout=4.0)
                        return 1, "", "compose startup error"
                return 0, "", ""

            dk = DockerCtlBackend(
                state_dir=root / "dk-rollback-state",
                compose_dir=compose_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )

            yaml_v1 = "name: media-stack\nservices:\n  app:\n    image: alpine:3.20\n"
            yaml_v2 = "name: media-stack\nservices:\n  app:\n    image: alpine:3.21\n"
            dk.deploy_compose_stack(stack_name="media-stack", yaml_text=yaml_v1)
            compose_v1_path = compose_dir / "media-stack" / "compose.yaml"
            v1_bytes = compose_v1_path.read_bytes()
            self.assertEqual([s["name"] for s in dk.list_compose_stacks()], ["media-stack"])

            # 1. Existing stack update failure (`rc != 0`) restores v1 bytes verbatim
            mode[0] = "fail_rc"
            with self.assertRaises(SecurityBoundaryError) as ctx_fail:
                dk.deploy_compose_stack(stack_name="media-stack", yaml_text=yaml_v2)
            self.assertEqual(ctx_fail.exception.code, "PORT_CONFLICT")
            self.assertEqual(compose_v1_path.read_bytes(), v1_bytes)
            self.assertEqual([s["name"] for s in dk.list_compose_stacks()], ["media-stack"])

            # 2. Existing stack update failure via exception also restores v1 bytes verbatim
            mode[0] = "raise"
            with self.assertRaises(RuntimeError):
                dk.deploy_compose_stack(stack_name="media-stack", yaml_text=yaml_v2)
            self.assertEqual(compose_v1_path.read_bytes(), v1_bytes)

            # 3. First-time deploy of `brand-new-stack` stays hidden while in-flight and cleans up on failure
            mode[0] = "gate_then_fail"
            new_yaml = "name: brand-new-stack\nservices:\n  web:\n    image: nginx:1.27\n"
            deploy_err: list[Exception] = []

            def run_new() -> None:
                try:
                    dk.deploy_compose_stack(stack_name="brand-new-stack", yaml_text=new_yaml)
                except Exception as exc:
                    deploy_err.append(exc)

            th = threading.Thread(target=run_new)
            th.start()
            try:
                self.assertTrue(entered_new.wait(timeout=3.0))
                self.assertEqual([s["name"] for s in dk.list_compose_stacks()], ["media-stack"])
            finally:
                release_new.set()
                th.join(timeout=4.0)

            self.assertEqual(len(deploy_err), 1)
            self.assertFalse((compose_dir / "brand-new-stack").exists())
            self.assertEqual([s["name"] for s in dk.list_compose_stacks()], ["media-stack"])

            # 4. Subsequent clean deploy commits `brand-new-stack` and removes `.uncommitted`
            mode[0] = "ok"
            dk.deploy_compose_stack(stack_name="brand-new-stack", yaml_text=new_yaml)
            self.assertFalse((compose_dir / "brand-new-stack" / ".uncommitted").exists())
            self.assertEqual(
                [s["name"] for s in dk.list_compose_stacks()],
                ["brand-new-stack", "media-stack"],
            )

    def test_docker_image_timestamp_parsing_preserves_timezone_offsets_and_sorts_accurately(self) -> None:
        from hub.services.dockerctl_service import _parse_iso_timestamp_ms

        ts_cst = _parse_iso_timestamp_ms("2026-11-02 10:20:30 +0800 CST")
        ts_utc = _parse_iso_timestamp_ms("2026-11-02 02:20:30 +0000 UTC")
        ts_iso_z = _parse_iso_timestamp_ms("2026-11-02T02:20:30Z")
        ts_iso_off = _parse_iso_timestamp_ms("2026-11-02T10:20:30+08:00")
        ts_est = _parse_iso_timestamp_ms("2026-11-01 21:20:30 -0500 EST")
        self.assertGreater(ts_cst, 0)
        self.assertEqual(ts_cst, ts_utc)
        self.assertEqual(ts_cst, ts_iso_z)
        self.assertEqual(ts_cst, ts_iso_off)
        self.assertEqual(ts_cst, ts_est)
        self.assertEqual(_parse_iso_timestamp_ms("2026-11-02 10:20:30.5 +0800 CST"), ts_utc + 500)
        self.assertEqual(_parse_iso_timestamp_ms("2026-11-02T02:20:30.123456789Z"), ts_utc + 123)
        self.assertEqual(_parse_iso_timestamp_ms("not-a-timestamp"), 0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)

            def fake_docker(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if len(argv) >= 2 and argv[1] == "ps":
                    return 0, "", ""
                if len(argv) >= 2 and argv[1] == "images":
                    lines = [
                        json.dumps(
                            {
                                "ID": "sha256:aaaa111122223333",
                                "Repository": "app/cst-earlier",
                                "Tag": "1.0",
                                "Size": "12MB",
                                "CreatedAt": "2026-11-02 10:20:30 +0800 CST",
                                "CreatedSince": "40 minutes ago",
                            }
                        ),
                        json.dumps(
                            {
                                "ID": "sha256:bbbb111122223333",
                                "Repository": "app/utc-later",
                                "Tag": "1.0",
                                "Size": "15MB",
                                "CreatedAt": "2026-11-02 03:00:00 +0000 UTC",
                                "CreatedSince": "10 minutes ago",
                            }
                        ),
                    ]
                    return 0, "\n".join(lines) + "\n", ""
                return 0, "", ""

            dk = DockerCtlBackend(
                state_dir=root / "dk-tz-state",
                compose_dir=root / "dk-tz-compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=fake_docker,
            )
            imgs_pulled = dk.list_images(sort_order="pulled_desc")
            self.assertEqual([i["repository"] for i in imgs_pulled], ["app/utc-later", "app/cst-earlier"])
            self.assertEqual(imgs_pulled[1]["pulledAtLabel"], "2026-11-02 02:20 UTC")
            imgs_created = dk.list_images(sort_order="created_desc")
            self.assertEqual([i["repository"] for i in imgs_created], ["app/utc-later", "app/cst-earlier"])

    def test_self_audit_dockerctl_yaml_driver_opts_image_meta_prefix_and_webdav_fixes(self) -> None:
        from hub.services.dockerctl_service import (
            audit_and_rewrite_compose_yaml,
            parse_compose_document,
        )
        from hub.services.webdav_service import _default_rclone_runner, validate_remote_webdav_url

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "Media").mkdir(parents=True)
            (pool_mount / "u10001" / "data" / "Docs").mkdir(parents=True)

            # 1. YAML inline empty value followed by sibling key at same column parses empty key as None
            parsed_yaml = parse_compose_document(
                "services:\n"
                "  app:\n"
                "    image: nginx:latest\n"
                "    volumes:\n"
                "      - type: bind\n"
                "        empty_opt:\n"
                "        source: /nas/pool0/u10001/data/Media\n"
                "        target: /media\n"
            )
            vol_item = parsed_yaml["services"]["app"]["volumes"][0]
            self.assertIsNone(vol_item["empty_opt"])
            self.assertEqual(vol_item["source"], "/nas/pool0/u10001/data/Media")

            # 2. driver_opts validation, non-str image/restart, and existing Docker volume Options check
            dk_cmd_mode = ["normal"]
            vol_inspect_opts: dict[str, Any] = {}

            def audit_docker(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                verb = argv[1]
                if verb == "ps":
                    rows = [
                        {"ID": "99aa88bb77cc66dd", "Names": "miot_central", "Image": "mi/central:1", "State": "running", "Status": "Up", "Ports": ""},
                        {"ID": "1122334455667788", "Names": "99aa", "Image": "docker.io/library/nginx:latest", "State": "restarting", "Status": "Restarting", "Ports": ""},
                    ]
                    return 0, "\n".join(json.dumps(r) for r in rows) + "\n", ""
                if verb == "volume" and len(argv) >= 3 and argv[2] == "inspect":
                    return 0, json.dumps([{
                        "Name": argv[-1],
                        "Labels": {
                            "io.xiaomi.pluginhub.managed": "true",
                            "io.xiaomi.pluginhub.stack": "safe-stack",
                            "io.xiaomi.pluginhub.owner": "u10001",
                        },
                        "Options": vol_inspect_opts,
                    }]), ""
                if verb == "inspect":
                    return 0, "99aa88bb77cc66dd always\n1122334455667788 unless-stopped\n", ""
                if verb == "images":
                    if dk_cmd_mode[0] == "after_rmi":
                        return 0, "", ""
                    return 0, json.dumps({
                        "ID": "sha256:abcd1234567890ef",
                        "Repository": "nginx",
                        "Tag": "latest",
                        "Size": "45MB",
                        "CreatedAt": "2026-11-02 02:20:30 +0000 UTC",
                        "CreatedSince": "1 hour ago",
                    }) + "\n", ""
                if verb == "pull":
                    return 0, "Pulled", ""
                if verb == "rmi":
                    dk_cmd_mode[0] = "after_rmi"
                    return 0, "Untagged", ""
                return 0, "", ""

            dk = DockerCtlBackend(
                state_dir=root / "dk-audit-state",
                compose_dir=root / "dk-audit-compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=audit_docker,
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )

            # Compose driver_opts: reject bad type / dangerous o / missing device; accept safe bind
            for bad_yaml in (
                '{"services":{"app":{"image":"nginx:latest"}},"volumes":{"v":{"driver_opts":{"type":"nfs","device":"/nas/pool0/u10001/data/Media"}}}}',
                '{"services":{"app":{"image":"nginx:latest"}},"volumes":{"v":{"driver_opts":{"type":"none","o":"bind,exec","device":"/nas/pool0/u10001/data/Media"}}}}',
                '{"services":{"app":{"image":"nginx:latest"}},"volumes":{"v":{"driver_opts":{"type":"none","o":"bind"}}}}',
                '{"services":{"app":{"image":123}}}',
                '{"services":{"app":{"image":"nginx:latest","restart":123}}}',
            ):
                with self.assertRaises(SecurityBoundaryError):
                    audit_and_rewrite_compose_yaml(bad_yaml, dk.sandbox, stack_name="safe-stack", create_host_dirs=False)

            good_compose = audit_and_rewrite_compose_yaml(
                '{"services":{"app":{"image":"nginx:latest"}},"volumes":{"v":{"driver_opts":{"type":"none","o":"bind,ro","device":"/nas/pool0/u10001/data/Media"}}}}',
                dk.sandbox,
                stack_name="safe-stack",
                create_host_dirs=False,
            )
            self.assertIn('"o": "bind,ro"', good_compose)

            # Existing Docker volume with dangerous Options fails ownership/option verification
            vol_inspect_opts.update({"type": "ext4", "device": "/nas/pool0/u10001/data/Media"})
            with self.assertRaises(SecurityBoundaryError) as ctx_vol:
                dk.deploy_compose_stack(
                    stack_name="safe-stack",
                    yaml_text='{"services":{"app":{"image":"nginx:latest","volumes":["v:/data"]}},"volumes":{"v":{}}}',
                )
            self.assertEqual(ctx_vol.exception.code, "SYSTEM_MOUNT_DENIED")

            # 3. list_images normalizes docker.io/library/ prefix for inUse, avoids bloating meta, and remove_image prunes
            imgs_before = dk.list_images()
            self.assertTrue(imgs_before[0]["inUse"])
            self.assertFalse(dk.image_meta_file.exists())

            dk.pull_image(image_ref="nginx:latest")
            self.assertIn("sha256:abcd1234567890ef", dk._pulled_at_map)
            dk._pulled_at_map["stale/removed:1.0"] = 12345
            dk.remove_image(image_ref="nginx:latest")
            self.assertEqual(dk._pulled_at_map, {})

            # 4. _is_protected_ref_target distinguishes exact non-protected name "99aa" from protected prefix "99aa88"
            self.assertFalse(dk._targets_include_protected_container(["99aa"]))
            self.assertTrue(dk._targets_include_protected_container(["99aa88"]))

            # 5. DockerCtlRequestHandler rejects invalid tail and non-string action/ids
            dk_ui = root / "dk-ui"
            dk_ui.mkdir()
            (dk_ui / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
            dk_srv = DockerCtlHTTPServer(
                ("127.0.0.1", 0),
                backend=dk,
                ui_dir=dk_ui,
                user_id="u10001",
                trusted_proxy=True,
            )
            t_dk = threading.Thread(target=dk_srv.serve_forever, daemon=True)
            t_dk.start()
            try:
                dk_base = f"http://127.0.0.1:{dk_srv.server_address[1]}/plugin/u10001/dockerctl"
                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{dk_base}/index.html",
                        headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.dk"},
                    ),
                    timeout=5,
                ) as r_idx:
                    dk_html = r_idx.read().decode("utf-8")
                dk_csrf, dk_sess = dk_html.replace("<html>", "").replace("</html>", "").split(" ", 1)

                with self.assertRaises(urllib.error.HTTPError) as ctx_tail:
                    urllib.request.urlopen(
                        urllib.request.Request(
                            f"{dk_base}/api/containers/logs?id=99aa&tail=notanint",
                            headers={"X-Dockerctl-Session": dk_sess},
                        ),
                        timeout=5,
                    )
                self.assertEqual(ctx_tail.exception.code, 400)
                self.assertEqual(json.loads(ctx_tail.exception.read().decode("utf-8"))["errorCode"], "INVALID_TAIL")
                ctx_tail.exception.close()

                with self.assertRaises(urllib.error.HTTPError) as ctx_ids:
                    urllib.request.urlopen(
                        urllib.request.Request(
                            f"{dk_base}/api/containers/action",
                            data=json.dumps({"ids": [123], "action": "restart"}).encode("utf-8"),
                            headers={
                                "Content-Type": "application/json",
                                "X-Dockerctl-Session": dk_sess,
                                "X-CSRF-Token": dk_csrf,
                            },
                            method="POST",
                        ),
                        timeout=5,
                    )
                self.assertEqual(ctx_ids.exception.code, 400)
                self.assertEqual(json.loads(ctx_ids.exception.read().decode("utf-8"))["errorCode"], "INVALID_FIELD_TYPE")
                ctx_ids.exception.close()
            finally:
                dk_srv.shutdown()
                dk_srv.server_close()

            # 6. WebDAV: out-of-range/invalid port, missing rclone binary, "15m" schedule & failed-task nextRunAt, invalid target
            for bad_url in ("https://93.184.216.34:99999/dav", "https://93.184.216.34:abc/dav"):
                with self.assertRaises(SecurityBoundaryError) as ctx_u:
                    validate_remote_webdav_url(bad_url)
                self.assertEqual(ctx_u.exception.code, "INVALID_WEBDAV_URL")

            rc_miss, _, _ = _default_rclone_runner(
                str(root / "nonexistent-rclone-bin"),
                ["version"],
                dav_url="https://93.184.216.34/dav",
                username="u",
                password="",
                timeout_sec=2.0,
            )
            self.assertEqual(rc_miss, 127)

            now_wd = [1_800_000_000.0]

            def failing_rclone(*_args: Any, **_kwargs: Any) -> tuple[int, str, str]:
                return 1, "", "simulated failure"

            wd = WebdavBackend(
                state_dir=root / "wd-audit-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                rclone_runner=failing_rclone,
                wall_clock=lambda: now_wd[0],
                auto_start_scheduler=False,
            )
            try:
                with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
                    conn = wd.upsert_connection(name="DAV15", url="https://93.184.216.34/dav", username="u", password="p")
                    wd_task = wd.create_task(
                        name="15m任务",
                        direction="upload",
                        connection_id=conn["id"],
                        nas_path="/nas/pool0/u10001/data/Docs",
                        remote_path="/Docs",
                        schedule="15m",
                    )
                    self.assertEqual(wd_task["nextRunAt"], int(now_wd[0]) + 900)
                    now_wd[0] += 905.0
                    wd.run_or_delete_task(task_id=wd_task["id"], action="run_now")
                    deadline = time.monotonic() + 3.0
                    t_after: dict[str, Any] = {}
                    while time.monotonic() < deadline:
                        t_after = next(t for t in wd.get_status()["tasks"] if t["id"] == wd_task["id"])
                        if t_after["status"] == "failed":
                            break
                        time.sleep(0.02)
                    self.assertEqual(t_after["status"], "failed")
                    self.assertEqual(t_after["nextRunAt"], int(now_wd[0]) + 900)

                wd_ui = root / "wd-ui"
                wd_ui.mkdir()
                (wd_ui / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
                wd_srv = WebdavHTTPServer(
                    ("127.0.0.1", 0),
                    backend=wd,
                    ui_dir=wd_ui,
                    user_id="u10001",
                    trusted_proxy=True,
                )
                t_wd = threading.Thread(target=wd_srv.serve_forever, daemon=True)
                t_wd.start()
                try:
                    wd_base = f"http://127.0.0.1:{wd_srv.server_address[1]}/plugin/u10001/webdav"
                    with urllib.request.urlopen(
                        urllib.request.Request(
                            f"{wd_base}/index.html",
                            headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.wd"},
                        ),
                        timeout=5,
                    ) as r_wd:
                        wd_html = r_wd.read().decode("utf-8")
                    wd_csrf, wd_sess = wd_html.replace("<html>", "").replace("</html>", "").split(" ", 1)
                    with self.assertRaises(urllib.error.HTTPError) as ctx_tgt:
                        urllib.request.urlopen(
                            urllib.request.Request(
                                f"{wd_base}/api/directories?target=bogus",
                                headers={"X-Webdav-Session": wd_sess},
                            ),
                            timeout=5,
                        )
                    self.assertEqual(ctx_tgt.exception.code, 400)
                    self.assertEqual(json.loads(ctx_tgt.exception.read().decode("utf-8"))["errorCode"], "INVALID_TARGET")
                    ctx_tgt.exception.close()

                    with self.assertRaises(urllib.error.HTTPError) as ctx_post_tgt:
                        urllib.request.urlopen(
                            urllib.request.Request(
                                f"{wd_base}/api/directories/mkdir",
                                data=json.dumps({"target": "bogus", "name": "NewDir"}).encode("utf-8"),
                                headers={
                                    "Content-Type": "application/json",
                                    "X-Webdav-Session": wd_sess,
                                    "X-CSRF-Token": wd_csrf,
                                },
                                method="POST",
                            ),
                            timeout=5,
                        )
                    self.assertEqual(ctx_post_tgt.exception.code, 400)
                    self.assertEqual(json.loads(ctx_post_tgt.exception.read().decode("utf-8"))["errorCode"], "INVALID_TARGET")
                    ctx_post_tgt.exception.close()
                finally:
                    wd_srv.shutdown()
                    wd_srv.server_close()
            finally:
                wd.close()

    def test_webdav_malformed_ipv6_url_raises_invalid_webdav_url(self) -> None:
        for bad_url in ("https://[::1/share", "http://[::1:99999/share"):
            with self.assertRaises(SecurityBoundaryError) as ctx_val:
                validate_remote_webdav_url(bad_url)
            self.assertEqual(ctx_val.exception.code, "INVALID_WEBDAV_URL")
            self.assertEqual(ctx_val.exception.status, 400)
            with self.assertRaises(SecurityBoundaryError) as ctx_orig:
                _webdav_origin_id(bad_url)
            self.assertEqual(ctx_orig.exception.code, "INVALID_WEBDAV_URL")

    def test_compose_update_preserves_committed_yaml_and_tracks_unconfirmed_candidate_across_process_kill(
        self,
    ) -> None:
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "dk-kill-state"
            compose_dir = root / "dk-kill-compose"

            def ok_runner(_argv: list[str], _timeout: float) -> tuple[int, str, str]:
                return 0, "", ""

            dk1 = DockerCtlBackend(
                state_dir=state_dir,
                compose_dir=compose_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=ok_runner,
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )
            yaml_v1 = "name: media-stack\nservices:\n  app:\n    image: alpine:3.20\n"
            yaml_v2 = "name: media-stack\nservices:\n  app:\n    image: alpine:3.21\n"
            dk1.deploy_compose_stack(stack_name="media-stack", yaml_text=yaml_v1)
            v1_bytes = (compose_dir / "media-stack" / "compose.yaml").read_bytes()
            self.assertEqual(dk1.list_unconfirmed_compose_deployments(), [])

            # Launch a child Python process that enters `compose up` for v2 and signals ready, then kill it mid-flight
            ready_flag = root / "up-entered.flag"
            worker_script = (
                "import sys, time\n"
                "from pathlib import Path\n"
                "from hub.services.dockerctl_service import DockerCtlBackend\n"
                "ready = Path(sys.argv[1])\n"
                "def hang_runner(argv, _timeout):\n"
                "    if len(argv) >= 5 and argv[1] == 'compose' and argv[2] == '-f':\n"
                "        ready.write_text(argv[3], encoding='utf-8')\n"
                "        time.sleep(30)\n"
                "    return 0, '', ''\n"
                "dk = DockerCtlBackend(state_dir=Path(sys.argv[2]), compose_dir=Path(sys.argv[3]), "
                "pool_mount=Path(sys.argv[4]), owner_id='u10001', cmd_runner=hang_runner, "
                "native_compose_plugin_finder=lambda: '/usr/libexec/docker/cli-plugins/docker-compose')\n"
                "dk.deploy_compose_stack(stack_name=sys.argv[5], yaml_text=sys.argv[6])\n"
            )
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    worker_script,
                    str(ready_flag),
                    str(state_dir),
                    str(compose_dir),
                    str(pool_mount),
                    "media-stack",
                    yaml_v2,
                ],
                cwd=str(Path(__file__).resolve().parents[1]),
            )
            try:
                deadline = time.monotonic() + 5.0
                while not ready_flag.is_file() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(ready_flag.is_file(), "child process did not enter compose up")
                invoked_file = Path(ready_flag.read_text(encoding="utf-8"))
                self.assertEqual(invoked_file.name, "compose.candidate.yaml")
                proc.kill()
                proc.wait(timeout=5.0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)

            # Committed v1 compose.yaml must be untouched on disk; unconfirmed v2 update must be visible on restart
            self.assertEqual((compose_dir / "media-stack" / "compose.yaml").read_bytes(), v1_bytes)
            self.assertTrue((compose_dir / "media-stack" / "compose.candidate.yaml").is_file())
            dk2 = DockerCtlBackend(
                state_dir=state_dir,
                compose_dir=compose_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=ok_runner,
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )
            stacks_after_kill = dk2.list_compose_stacks()
            self.assertEqual(len(stacks_after_kill), 1)
            self.assertEqual(stacks_after_kill[0]["name"], "media-stack")
            self.assertTrue(stacks_after_kill[0].get("pendingUpdate"))
            unconfirmed = dk2.list_unconfirmed_compose_deployments()
            self.assertEqual(len(unconfirmed), 1)
            self.assertEqual(unconfirmed[0]["name"], "media-stack")
            self.assertEqual(unconfirmed[0]["kind"], "update")
            ov = dk2.get_overview()
            self.assertEqual(ov["unconfirmedComposeDeployments"], unconfirmed)

            # Also verify a killed first-time deploy stays excluded from committed stacks and is flagged as kind='create'
            ready_new_flag = root / "up-new-entered.flag"
            new_yaml = "name: fresh-stack\nservices:\n  web:\n    image: nginx:1.27\n"
            proc_new = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    worker_script,
                    str(ready_new_flag),
                    str(state_dir),
                    str(compose_dir),
                    str(pool_mount),
                    "fresh-stack",
                    new_yaml,
                ],
                cwd=str(Path(__file__).resolve().parents[1]),
            )
            try:
                deadline = time.monotonic() + 5.0
                while not ready_new_flag.is_file() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(ready_new_flag.is_file(), "child process did not enter compose up for new stack")
                proc_new.kill()
                proc_new.wait(timeout=5.0)
            finally:
                if proc_new.poll() is None:
                    proc_new.kill()
                    proc_new.wait(timeout=5.0)

            self.assertEqual([s["name"] for s in dk2.list_compose_stacks()], ["media-stack"])
            unconfirmed2 = dk2.list_unconfirmed_compose_deployments()
            self.assertEqual(
                [(u["name"], u["kind"]) for u in unconfirmed2],
                [("fresh-stack", "create"), ("media-stack", "update")],
            )

            # Clean retry commits v2 and removes candidate marker
            dk2.deploy_compose_stack(stack_name="media-stack", yaml_text=yaml_v2)
            self.assertEqual(
                json.loads((compose_dir / "media-stack" / "compose.yaml").read_text(encoding="utf-8"))["services"]["app"]["image"],
                "alpine:3.21",
            )
            self.assertFalse((compose_dir / "media-stack" / "compose.candidate.yaml").exists())
            self.assertEqual([s["name"] for s in dk2.list_compose_stacks()], ["media-stack"])
            self.assertFalse(dk2.list_compose_stacks()[0].get("pendingUpdate"))
            self.assertEqual(
                [(u["name"], u["kind"]) for u in dk2.list_unconfirmed_compose_deployments()],
                [("fresh-stack", "create")],
            )

    def test_webdav_remote_directory_listing_and_task_preserve_valid_spaces(self) -> None:
        from unittest import mock
        from hub.services.webdav_service import normalize_remote_dav_path

        self.assertEqual(normalize_remote_dav_path("/Archive "), "/Archive ")
        self.assertEqual(normalize_remote_dav_path("/ Photos/Sub "), "/ Photos/Sub ")
        with self.assertRaises(SecurityBoundaryError) as ctx_ws:
            normalize_remote_dav_path("/   ")
        self.assertEqual(ctx_ws.exception.code, "REMOTE_PATH_TRAVERSAL_DENIED")

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "hub.services.webdav_service.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
        ):
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "Photos").mkdir(parents=True)
            rclone_calls: list[list[str]] = []

            def fake_rclone(
                _bin: str,
                args: list[str],
                *,
                dav_url: str,
                username: str,
                password: str,
                timeout_sec: float = 60.0,
            ) -> tuple[int, str, str]:
                rclone_calls.append(list(args))
                if args[0] == "lsjson":
                    target_spec = args[-1]
                    if target_spec == "remote:":
                        return (
                            0,
                            json.dumps(
                                [
                                    {"Path": " Photos", "Name": " Photos", "IsDir": True},
                                    {"Path": "Photos", "Name": "Photos", "IsDir": True},
                                    {"Path": "Archive ", "Name": "Archive ", "IsDir": True},
                                    {"Path": "readme.txt", "Name": "readme.txt", "IsDir": False},
                                ]
                            ),
                            "",
                        )
                    if target_spec == "remote: Photos":
                        return (
                            0,
                            json.dumps([{"Path": "Sub ", "Name": "Sub ", "IsDir": True}]),
                            "",
                        )
                    return 0, "[]", ""
                return 0, "", ""

            backend = WebdavBackend(
                state_dir=root / "wd-spaces-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                rclone_runner=fake_rclone,
            )
            try:
                conn = backend.upsert_connection(
                    connection_id=None,
                    name="空间盘",
                    url="https://dav.example.com/root",
                    username="u1",
                    password="pw1",
                )
                listed = backend.list_remote_directories(connection_id=conn["id"], parent_path="/")
                self.assertEqual(listed, ["/ Photos", "/Archive ", "/Photos"])
                self.assertEqual(rclone_calls[0][0:4], ["lsjson", "--dirs-only", "--no-modtime", "--no-mimetype"])

                sub_listed = backend.list_remote_directories(connection_id=conn["id"], parent_path="/ Photos")
                self.assertEqual(sub_listed, ["/ Photos/Sub "])

                created_sub = backend.create_remote_subdirectory(
                    connection_id=conn["id"],
                    parent_path="/Archive ",
                    name="2026 ",
                )
                self.assertEqual(created_sub, "/Archive /2026 ")
                self.assertEqual(rclone_calls[-1], ["mkdir", "remote:Archive /2026 "])

                task = backend.create_task(
                    name="尾部空格路径同步",
                    direction="upload",
                    connection_id=conn["id"],
                    nas_path="/nas/pool0/u10001/data/Photos",
                    remote_path="/Archive ",
                    schedule="manual",
                )
                self.assertEqual(task["remotePath"], "/Archive ")
                self.assertEqual(
                    task["routeSummaryText"],
                    "NAS (/nas/pool0/u10001/data/Photos) → 空间盘 (/Archive )",
                )

                backend.run_or_delete_task(task_id=task["id"], action="run_now")
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    st = backend.get_status()
                    if st["tasks"][0]["status"] == "completed":
                        break
                    time.sleep(0.02)
                self.assertEqual(backend.get_status()["tasks"][0]["status"], "completed")
                copy_calls = [c for c in rclone_calls if c[0] == "copy"]
                self.assertEqual(len(copy_calls), 1)
                self.assertEqual(copy_calls[0][-1], "remote:Archive ")
            finally:
                backend.close()

    def test_webdav_connection_update_refreshes_existing_task_route_summary_and_rolls_back_on_persist_fail(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "hub.services.webdav_service.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
        ):
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "Photos").mkdir(parents=True)
            (pool_mount / "u10001" / "data" / "Docs").mkdir(parents=True)
            state_dir = root / "wd-summary-refresh"
            executed_urls: list[str] = []

            def fake_rclone(
                _bin: str,
                args: list[str],
                *,
                dav_url: str,
                username: str,
                password: str,
                timeout_sec: float = 60.0,
            ) -> tuple[int, str, str]:
                if args[0] == "copy":
                    executed_urls.append(dav_url)
                return 0, "", ""

            backend = WebdavBackend(
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                rclone_runner=fake_rclone,
                auto_start_scheduler=False,
            )
            try:
                conn = backend.upsert_connection(
                    name="Personal",
                    url="https://dav.personal.example/webdav",
                    username="alice",
                    password="pw-personal",
                )
                up_task = backend.create_task(
                    name="Upload Photos",
                    direction="upload",
                    connection_id=conn["id"],
                    nas_path="/nas/pool0/u10001/data/Photos",
                    remote_path="/Backup/Photos",
                    schedule="manual",
                )
                down_task = backend.create_task(
                    name="Download Docs",
                    direction="download",
                    connection_id=conn["id"],
                    nas_path="/nas/pool0/u10001/data/Docs",
                    remote_path="/Docs",
                    schedule="manual",
                )
                self.assertEqual(
                    up_task["routeSummaryText"],
                    "NAS (/nas/pool0/u10001/data/Photos) → Personal (/Backup/Photos)",
                )
                self.assertEqual(
                    down_task["routeSummaryText"],
                    "Personal (/Docs) → NAS (/nas/pool0/u10001/data/Docs)",
                )

                # Failed persist while renaming MUST roll back stored & returned routeSummaryText
                with mock.patch.object(backend, "_persist_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        backend.upsert_connection(
                            connection_id=conn["id"],
                            name="Family",
                            url="https://dav.family.example/webdav",
                            username="family_user",
                            password="pw-family",
                        )
                st_rollback = backend.get_status()
                self.assertEqual(st_rollback["connections"][0]["name"], "Personal")
                by_id_rb = {t["id"]: t for t in st_rollback["tasks"]}
                self.assertEqual(
                    by_id_rb[up_task["id"]]["routeSummaryText"],
                    "NAS (/nas/pool0/u10001/data/Photos) → Personal (/Backup/Photos)",
                )
                self.assertEqual(
                    by_id_rb[down_task["id"]]["routeSummaryText"],
                    "Personal (/Docs) → NAS (/nas/pool0/u10001/data/Docs)",
                )

                # Successful connection update refreshes routeSummaryText everywhere (status, disk, run_now)
                updated_conn = backend.upsert_connection(
                    connection_id=conn["id"],
                    name="Family",
                    url="https://dav.family.example/webdav",
                    username="family_user",
                    password="pw-family",
                )
                self.assertEqual(updated_conn["name"], "Family")
                st_updated = backend.get_status()
                by_id_up = {t["id"]: t for t in st_updated["tasks"]}
                self.assertEqual(
                    by_id_up[up_task["id"]]["routeSummaryText"],
                    "NAS (/nas/pool0/u10001/data/Photos) → Family (/Backup/Photos)",
                )
                self.assertEqual(
                    by_id_up[down_task["id"]]["routeSummaryText"],
                    "Family (/Docs) → NAS (/nas/pool0/u10001/data/Docs)",
                )

                run_res = backend.run_or_delete_task(task_id=up_task["id"], action="run_now")
                self.assertEqual(
                    run_res["task"]["routeSummaryText"],
                    "NAS (/nas/pool0/u10001/data/Photos) → Family (/Backup/Photos)",
                )
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    st_now = backend.get_status()
                    t_now = next(t for t in st_now["tasks"] if t["id"] == up_task["id"])
                    if t_now["status"] == "completed":
                        break
                    time.sleep(0.02)
                self.assertEqual(executed_urls, ["https://dav.family.example/webdav"])
            finally:
                backend.close()

            # Simulate legacy state JSON on disk with stale routeSummaryText -> dynamic view still shows Family!
            disk_state = json.loads((state_dir / "webdav-state.json").read_text(encoding="utf-8"))
            for t in disk_state["tasks"]:
                t["routeSummaryText"] = t["routeSummaryText"].replace("Family", "Personal")
            (state_dir / "webdav-state.json").write_text(
                json.dumps(disk_state, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            backend2 = WebdavBackend(
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                auto_start_scheduler=False,
            )
            try:
                by_id_restarted = {t["id"]: t for t in backend2.get_status()["tasks"]}
                self.assertEqual(
                    by_id_restarted[up_task["id"]]["routeSummaryText"],
                    "NAS (/nas/pool0/u10001/data/Photos) → Family (/Backup/Photos)",
                )
                self.assertEqual(
                    by_id_restarted[down_task["id"]]["routeSummaryText"],
                    "Family (/Docs) → NAS (/nas/pool0/u10001/data/Docs)",
                )
            finally:
                backend2.close()

    def test_webdav_enforces_symmetric_read_write_size_bounds_including_two_phase_staged_secrets(self) -> None:
        from unittest import mock
        from hub.services.webdav_service import (
            MAX_WEBDAV_SECRETS_JSON_BYTES,
            MAX_WEBDAV_STATE_JSON_BYTES,
        )

        self.assertEqual(MAX_WEBDAV_STATE_JSON_BYTES, 16 * 1024 * 1024)
        self.assertEqual(MAX_WEBDAV_SECRETS_JSON_BYTES, 16 * 1024 * 1024)

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "hub.services.webdav_service.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
        ):
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "Photos").mkdir(parents=True)

            # 1. Default 16 MiB bounds allow persisting & restarting with >1 MiB state and >1 MiB secrets
            state_dir_1m = root / "wd-over-1mib"
            b_large = WebdavBackend(
                state_dir=state_dir_1m,
                pool_mount=pool_mount,
                owner_id="u10001",
                auto_start_scheduler=False,
            )
            try:
                # Write ~1.1 MiB of secrets across connections and >1 MiB state with many tasks
                big_pw = "p" * (1_100_000)
                conn = b_large.upsert_connection(
                    name="BigSecretConn",
                    url="https://dav.example.com/root",
                    username="alice",
                    password=big_pw,
                )
                # Populate >1 MiB state directly via tasks list and trigger a clean create_task persist
                long_rem = "/" + ("a" * 2000)
                b_large._state["tasks"] = [
                    {
                        "id": f"webdav-task-pad-{i}",
                        "name": f"pad-{i}",
                        "direction": "upload",
                        "connectionId": conn["id"],
                        "nasPath": "/nas/pool0/u10001/data/Photos",
                        "remotePath": long_rem,
                        "schedule": "manual",
                        "scheduleLabel": "仅手动触发",
                        "nextRunAt": None,
                        "routeSummaryText": "",
                        "status": "queued",
                        "serverConfirmedCompleted": False,
                        "lastRunText": "已保存",
                    }
                    for i in range(520)
                ]
                b_large.create_task(
                    name="final-task",
                    direction="upload",
                    connection_id=conn["id"],
                    nas_path="/nas/pool0/u10001/data/Photos",
                    remote_path="/Photos",
                    schedule="manual",
                )
                self.assertGreater((state_dir_1m / "webdav-state.json").stat().st_size, 1024 * 1024)
                self.assertGreater((state_dir_1m / "webdav-secrets.json").stat().st_size, 1024 * 1024)
            finally:
                b_large.close()

            b_reloaded = WebdavBackend(
                state_dir=state_dir_1m,
                pool_mount=pool_mount,
                owner_id="u10001",
                auto_start_scheduler=False,
            )
            try:
                self.assertEqual(len(b_reloaded.get_status()["tasks"]), 521)
                self.assertEqual(
                    b_reloaded._resolve_connection_secret_locked(b_reloaded._state["connections"][0]),
                    big_pw,
                )
            finally:
                b_reloaded.close()

            # 2. Tight limits enforce pre-write FILE_TOO_LARGE on state AND on two-phase staged_secrets
            state_dir_tight = root / "wd-tight-bounds"
            b_tight = WebdavBackend(
                state_dir=state_dir_tight,
                pool_mount=pool_mount,
                owner_id="u10001",
                auto_start_scheduler=False,
                max_state_bytes=1800,
                max_secrets_bytes=900,
            )
            try:
                c1 = b_tight.upsert_connection(
                    name="TightConn",
                    url="https://dav.example.com/root",
                    username="alice",
                    password="A" * 450,
                )
                # Rotating to a 450-char password fits alone (<900 B) yet two-phase staged_secrets
                # (old secretRef + new secretRef) exceeds 900 B -> rejected BEFORE touching disk!
                before_secrets_raw = (state_dir_tight / "webdav-secrets.json").read_bytes()
                before_state_raw = (state_dir_tight / "webdav-state.json").read_bytes()
                with self.assertRaises(SecurityBoundaryError) as ctx_staged:
                    b_tight.upsert_connection(
                        connection_id=c1["id"],
                        name="TightConn",
                        url="https://dav.example.com/root",
                        username="alice",
                        password="B" * 450,
                    )
                self.assertEqual(ctx_staged.exception.code, "FILE_TOO_LARGE")
                self.assertEqual((state_dir_tight / "webdav-secrets.json").read_bytes(), before_secrets_raw)
                self.assertEqual((state_dir_tight / "webdav-state.json").read_bytes(), before_state_raw)
                self.assertEqual(
                    b_tight._resolve_connection_secret_locked(b_tight._state["connections"][0]),
                    "A" * 450,
                )

                # Adding tasks beyond max_state_bytes rejects with FILE_TOO_LARGE & rolls back in-memory
                t1 = b_tight.create_task(
                    name="task-one",
                    direction="upload",
                    connection_id=c1["id"],
                    nas_path="/nas/pool0/u10001/data/Photos",
                    remote_path="/P1",
                    schedule="manual",
                )
                with self.assertRaises(SecurityBoundaryError) as ctx_state_full:
                    b_tight.create_task(
                        name="task-overflow-" + ("x" * 100),
                        direction="upload",
                        connection_id=c1["id"],
                        nas_path="/nas/pool0/u10001/data/Photos",
                        remote_path="/P2/" + ("y" * 200),
                        schedule="manual",
                    )
                self.assertEqual(ctx_state_full.exception.code, "FILE_TOO_LARGE")
                self.assertEqual([t["id"] for t in b_tight.get_status()["tasks"]], [t1["id"]])
            finally:
                b_tight.close()

            # Restart with exact same tight bounds succeeds without FILE_TOO_LARGE
            b_tight_restart = WebdavBackend(
                state_dir=state_dir_tight,
                pool_mount=pool_mount,
                owner_id="u10001",
                auto_start_scheduler=False,
                max_state_bytes=1800,
                max_secrets_bytes=900,
            )
            try:
                self.assertEqual([t["id"] for t in b_tight_restart.get_status()["tasks"]], [t1["id"]])
                self.assertEqual(
                    b_tight_restart._resolve_connection_secret_locked(b_tight_restart._state["connections"][0]),
                    "A" * 450,
                )
            finally:
                b_tight_restart.close()

    def test_webdav_connection_target_change_separates_completed_or_inflight_target_from_next_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "hub.services.webdav_service.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
        ):
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "Photos").mkdir(parents=True)
            state_dir = root / "wd-target-isolation"

            executed_runs: list[tuple[str, str]] = []
            inflight_entered = threading.Event()
            inflight_release = threading.Event()
            hold_next_run = [False]

            def fake_rclone(
                _bin: str,
                args: list[str],
                *,
                dav_url: str,
                username: str,
                password: str,
                timeout_sec: float = 60.0,
            ) -> tuple[int, str, str]:
                if args[0] == "copy":
                    executed_runs.append((dav_url, username))
                    if hold_next_run[0]:
                        inflight_entered.set()
                        inflight_release.wait(timeout=3.0)
                return 0, "", ""

            backend = WebdavBackend(
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                rclone_runner=fake_rclone,
                auto_start_scheduler=False,
            )
            try:
                conn = backend.upsert_connection(
                    name="NodeA",
                    url="https://node-a.example/dav",
                    username="alice",
                    password="pw-a",
                )
                task = backend.create_task(
                    name="相册异地备份",
                    direction="upload",
                    connection_id=conn["id"],
                    nas_path="/nas/pool0/u10001/data/Photos",
                    remote_path="/Backup",
                    schedule="manual",
                )

                # 1. Run and complete against NodeA
                res_a = backend._execute_task_sync(task["id"], raise_on_error=True, scheduled=False)
                assert res_a is not None
                self.assertEqual(executed_runs, [("https://node-a.example/dav", "alice")])
                self.assertEqual(res_a["task"]["status"], "completed")
                self.assertTrue(res_a["task"]["serverConfirmedCompleted"])
                self.assertEqual(res_a["task"]["lastExecution"]["url"], "https://node-a.example/dav")
                self.assertEqual(res_a["task"]["lastExecution"]["connectionName"], "NodeA")

                # 2. Pure display-name rename updates routeSummaryText live while keeping completed state
                backend.upsert_connection(
                    connection_id=conn["id"],
                    name="NodeA-Display",
                    url="https://node-a.example/dav",
                    username="alice",
                    password="",
                )
                t_renamed = backend.get_status()["tasks"][0]
                self.assertEqual(t_renamed["status"], "completed")
                self.assertTrue(t_renamed["serverConfirmedCompleted"])
                self.assertEqual(
                    t_renamed["routeSummaryText"],
                    "NAS (/nas/pool0/u10001/data/Photos) → NodeA-Display (/Backup)",
                )

                # 3. Changing endpoint URL/account to NodeB resets next target to queued while attributing A's run to A
                backend.upsert_connection(
                    connection_id=conn["id"],
                    name="NodeB",
                    url="https://node-b.example/dav",
                    username="bob",
                    password="pw-b",
                )
                t_after_b = backend.get_status()["tasks"][0]
                self.assertEqual(t_after_b["status"], "queued")
                self.assertFalse(t_after_b["serverConfirmedCompleted"])
                self.assertEqual(
                    t_after_b["routeSummaryText"],
                    "NAS (/nas/pool0/u10001/data/Photos) → NodeB (/Backup)",
                )
                self.assertEqual(t_after_b["nextTarget"]["url"], "https://node-b.example/dav")
                self.assertEqual(t_after_b["nextTarget"]["username"], "bob")
                self.assertEqual(t_after_b["lastExecution"]["connectionName"], "NodeA-Display")
                self.assertEqual(t_after_b["lastExecution"]["url"], "https://node-a.example/dav")
                self.assertEqual(t_after_b["lastExecution"]["status"], "completed")
                self.assertTrue(t_after_b["lastExecution"]["serverConfirmedCompleted"])
                self.assertEqual(
                    t_after_b["lastExecution"]["routeSummaryText"],
                    "NAS (/nas/pool0/u10001/data/Photos) → NodeA-Display (/Backup)",
                )
                self.assertEqual(len(executed_runs), 1)
            finally:
                backend.close()

            # Restart preserves separated queued nextTarget (NodeB) vs completed lastExecution (NodeA-Display)
            backend_restarted = WebdavBackend(
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                rclone_runner=fake_rclone,
                auto_start_scheduler=False,
            )
            try:
                t_restarted = backend_restarted.get_status()["tasks"][0]
                self.assertEqual(t_restarted["status"], "queued")
                self.assertFalse(t_restarted["serverConfirmedCompleted"])
                self.assertEqual(t_restarted["nextTarget"]["url"], "https://node-b.example/dav")
                self.assertEqual(t_restarted["lastExecution"]["url"], "https://node-a.example/dav")
                self.assertTrue(t_restarted["lastExecution"]["serverConfirmedCompleted"])

                # 4. Mid-run connection change: starts on NodeB, edited to NodeC while running
                hold_next_run[0] = True
                run_resp = backend_restarted.run_or_delete_task(task_id=t_restarted["id"], action="run_now")
                self.assertEqual(run_resp["task"]["activeRunTarget"]["url"], "https://node-b.example/dav")
                self.assertTrue(inflight_entered.wait(timeout=3.0))

                backend_restarted.upsert_connection(
                    connection_id=conn["id"],
                    name="NodeC",
                    url="https://node-c.example/dav",
                    username="carol",
                    password="pw-c",
                )
                # While still running against NodeB, routeSummaryText & activeRunTarget stay on NodeB while nextTarget is NodeC
                t_mid = backend_restarted.get_status()["tasks"][0]
                self.assertEqual(t_mid["status"], "running")
                self.assertEqual(
                    t_mid["routeSummaryText"],
                    "NAS (/nas/pool0/u10001/data/Photos) → NodeB (/Backup)",
                )
                self.assertEqual(t_mid["activeRunTarget"]["url"], "https://node-b.example/dav")
                self.assertEqual(t_mid["nextTarget"]["url"], "https://node-c.example/dav")

                inflight_release.set()
                deadline = time.monotonic() + 3.0
                t_post = t_mid
                while time.monotonic() < deadline:
                    t_post = backend_restarted.get_status()["tasks"][0]
                    if t_post["status"] != "running":
                        break
                    time.sleep(0.02)

                # Once NodeB run finishes, NodeC must stay queued/unconfirmed while lastExecution records NodeB completed!
                self.assertEqual(t_post["status"], "queued")
                self.assertFalse(t_post["serverConfirmedCompleted"])
                self.assertIsNone(t_post.get("activeRunTarget"))
                self.assertEqual(
                    t_post["routeSummaryText"],
                    "NAS (/nas/pool0/u10001/data/Photos) → NodeC (/Backup)",
                )
                self.assertEqual(t_post["lastExecution"]["connectionName"], "NodeB")
                self.assertEqual(t_post["lastExecution"]["url"], "https://node-b.example/dav")
                self.assertEqual(t_post["lastExecution"]["username"], "bob")
                self.assertTrue(t_post["lastExecution"]["serverConfirmedCompleted"])
                self.assertEqual(executed_runs[-1], ("https://node-b.example/dav", "bob"))

                # 5. Subsequent run executes against NodeC and marks NodeC completed (plus mid-run display rename stays live)
                inflight_entered.clear()
                inflight_release.clear()
                backend_restarted.run_or_delete_task(task_id=t_restarted["id"], action="run_now")
                self.assertTrue(inflight_entered.wait(timeout=3.0))
                backend_restarted.upsert_connection(
                    connection_id=conn["id"],
                    name="NodeC-LiveRename",
                    url="https://node-c.example/dav",
                    username="carol",
                    password="",
                )
                self.assertEqual(
                    backend_restarted.get_status()["tasks"][0]["routeSummaryText"],
                    "NAS (/nas/pool0/u10001/data/Photos) → NodeC-LiveRename (/Backup)",
                )
                inflight_release.set()
                deadline = time.monotonic() + 3.0
                t_c = backend_restarted.get_status()["tasks"][0]
                while time.monotonic() < deadline:
                    t_c = backend_restarted.get_status()["tasks"][0]
                    if t_c["status"] == "completed":
                        break
                    time.sleep(0.02)
                self.assertEqual(t_c["status"], "completed")
                self.assertTrue(t_c["serverConfirmedCompleted"])
                self.assertEqual(t_c["lastExecution"]["url"], "https://node-c.example/dav")
                self.assertEqual(t_c["lastExecution"]["connectionName"], "NodeC-LiveRename")
                self.assertEqual(executed_runs[-1], ("https://node-c.example/dav", "carol"))
            finally:
                inflight_release.set()
                backend_restarted.close()

    def test_compose_commit_replace_failure_after_up_preserves_candidate_and_unconfirmed_markers(self) -> None:
        import errno
        import os

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            compose_dir = root / "dk-commit-fail-compose"

            def ok_runner(_argv: list[str], _timeout: float) -> tuple[int, str, str]:
                return 0, "", ""

            dk = DockerCtlBackend(
                state_dir=root / "dk-commit-fail-state",
                compose_dir=compose_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=ok_runner,
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )

            # 1. First-time deploy: `compose up` succeeds (`rc=0`), final `os.replace` fails -> MUST preserve candidate & `.uncommitted` & bind dir!
            new_yaml = (
                "name: fresh-commit-fail\n"
                "services:\n"
                "  app:\n"
                "    image: alpine:3.20\n"
                "    volumes:\n"
                "      - /nas/pool0/u10001/data/FreshAppData:/data:rw\n"
            )
            real_os_replace = os.replace

            def fail_compose_commit_replace(src: Any, dst: Any) -> None:
                if Path(dst).name == "compose.yaml":
                    raise OSError(errno.ENOSPC, "disk full")
                real_os_replace(src, dst)

            with mock.patch("os.replace", side_effect=fail_compose_commit_replace):
                with self.assertRaises(SecurityBoundaryError) as ctx_create_fail:
                    dk.deploy_compose_stack(stack_name="fresh-commit-fail", yaml_text=new_yaml)
            self.assertEqual(ctx_create_fail.exception.code, "COMPOSE_COMMIT_FAILED")
            self.assertEqual(ctx_create_fail.exception.status, 500)
            self.assertEqual(dk.list_compose_stacks(), [])
            unconfirmed = dk.list_unconfirmed_compose_deployments()
            self.assertEqual([(u["name"], u["kind"]) for u in unconfirmed], [("fresh-commit-fail", "create")])
            self.assertTrue((compose_dir / "fresh-commit-fail" / "compose.candidate.yaml").is_file())
            self.assertTrue((compose_dir / "fresh-commit-fail" / ".uncommitted").is_file())
            self.assertTrue((pool_mount / "u10001" / "data" / "FreshAppData").is_dir())

            # Retry commit cleanly promotes `fresh-commit-fail`
            dk.deploy_compose_stack(stack_name="fresh-commit-fail", yaml_text=new_yaml)
            self.assertEqual([s["name"] for s in dk.list_compose_stacks()], ["fresh-commit-fail"])
            self.assertEqual(dk.list_unconfirmed_compose_deployments(), [])

            # 2. Existing stack update: `compose up` succeeds for v2, final `os.replace` fails -> keeps v1 AND keeps v2 candidate + pendingUpdate!
            yaml_v2 = (
                "name: fresh-commit-fail\n"
                "services:\n"
                "  app:\n"
                "    image: alpine:3.21\n"
                "    volumes:\n"
                "      - /nas/pool0/u10001/data/FreshAppData:/data:rw\n"
            )
            with mock.patch("os.replace", side_effect=fail_compose_commit_replace):
                with self.assertRaises(SecurityBoundaryError) as ctx_upd_fail:
                    dk.deploy_compose_stack(stack_name="fresh-commit-fail", yaml_text=yaml_v2)
            self.assertEqual(ctx_upd_fail.exception.code, "COMPOSE_COMMIT_FAILED")
            committed_doc = json.loads((compose_dir / "fresh-commit-fail" / "compose.yaml").read_text(encoding="utf-8"))
            candidate_doc = json.loads((compose_dir / "fresh-commit-fail" / "compose.candidate.yaml").read_text(encoding="utf-8"))
            self.assertEqual(committed_doc["services"]["app"]["image"], "alpine:3.20")
            self.assertEqual(candidate_doc["services"]["app"]["image"], "alpine:3.21")
            stacks_upd = dk.list_compose_stacks()
            self.assertEqual(len(stacks_upd), 1)
            self.assertTrue(stacks_upd[0].get("pendingUpdate"))
            self.assertEqual(
                [(u["name"], u["kind"]) for u in dk.list_unconfirmed_compose_deployments()],
                [("fresh-commit-fail", "update")],
            )

    def test_webdav_nas_path_and_http_mkdir_preserve_boundary_spaces(self) -> None:
        import os
        import urllib.parse
        import urllib.request
        from hub.services.webdav_service import WebdavHTTPServer

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            data_root.mkdir(parents=True)
            (data_root / " Photos").mkdir()

            backend = WebdavBackend(
                state_dir=root / "wd-nas-space-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                auto_start_scheduler=False,
            )
            try:
                conn = backend.upsert_connection(
                    name="Vault",
                    url="https://93.184.216.34/dav",
                    username="alice",
                    password="pw",
                )
                t_lead = backend.create_task(
                    name="WebDAV前导空格",
                    direction="upload",
                    connection_id=conn["id"],
                    nas_path="/nas/pool0/u10001/data/ Photos",
                    remote_path="/VaultPhotos",
                    schedule="manual",
                )
                self.assertEqual(t_lead["nasPath"], "/nas/pool0/u10001/data/ Photos")

                ui_dir = root / "wd-ui-space"
                ui_dir.mkdir()
                (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
                srv = WebdavHTTPServer(
                    ("127.0.0.1", 0),
                    backend=backend,
                    ui_dir=ui_dir,
                    user_id="u10001",
                    dev=False,
                    trusted_proxy=True,
                    proxy_token="wd-proxy-tok",
                )
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                try:
                    port = srv.server_address[1]
                    mtls_hdrs = {
                        "X-Xiaomi-Proxy-Token": "wd-proxy-tok",
                        "X-Xiaomi-Client-Verify": "SUCCESS",
                        "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                        "X-Xiaomi-Authenticated-User": "u10001",
                    }
                    with urllib.request.urlopen(
                        urllib.request.Request(f"http://127.0.0.1:{port}/plugin/10001/webdav/index.html", headers=mtls_hdrs),
                        timeout=5,
                    ) as resp_idx:
                        csrf_tok, sess_tok = resp_idx.read().decode("utf-8").replace("<html>", "").replace("</html>", "").split(" ", 1)
                    api_hdrs = {
                        **mtls_hdrs,
                        "Content-Type": "application/json",
                        "X-Webdav-Session": sess_tok,
                        "X-CSRF-Token": csrf_tok,
                    }
                    mk_req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/plugin/10001/webdav/api/directories/mkdir",
                        data=json.dumps(
                            {
                                "target": "nas",
                                "parentPath": "/nas/pool0/u10001/data/ Photos",
                                "name": " Sub",
                            }
                        ).encode("utf-8"),
                        headers=api_hdrs,
                        method="POST",
                    )
                    with urllib.request.urlopen(mk_req, timeout=5) as r_mk:
                        mk_body = json.loads(r_mk.read().decode("utf-8"))
                    self.assertEqual(mk_body["path"], "/nas/pool0/u10001/data/ Photos/ Sub")
                    self.assertIn("/nas/pool0/u10001/data/ Photos/ Sub", mk_body["directories"])

                    if os.name != "nt":
                        (data_root / "Archive").mkdir()
                        (data_root / "Archive ").mkdir()
                        t_trail = backend.create_task(
                            name="WebDAV尾随空格",
                            direction="upload",
                            connection_id=conn["id"],
                            nas_path="/nas/pool0/u10001/data/Archive ",
                            remote_path="/Archive",
                            schedule="manual",
                        )
                        self.assertEqual(t_trail["nasPath"], "/nas/pool0/u10001/data/Archive ")
                        self.assertEqual(
                            t_trail["routeSummaryText"],
                            "NAS (/nas/pool0/u10001/data/Archive ) → Vault (/Archive)",
                        )
                        mk_trail_req = urllib.request.Request(
                            f"http://127.0.0.1:{port}/plugin/10001/webdav/api/directories/mkdir",
                            data=json.dumps(
                                {
                                    "target": "nas",
                                    "parentPath": "/nas/pool0/u10001/data/Archive ",
                                    "name": "2026 ",
                                }
                            ).encode("utf-8"),
                            headers=api_hdrs,
                            method="POST",
                        )
                        with urllib.request.urlopen(mk_trail_req, timeout=5) as r_mkt:
                            mkt_body = json.loads(r_mkt.read().decode("utf-8"))
                        self.assertEqual(mkt_body["path"], "/nas/pool0/u10001/data/Archive /2026 ")
                        self.assertIn("/nas/pool0/u10001/data/Archive /2026 ", mkt_body["directories"])
                        self.assertFalse((data_root / "Archive" / "2026 ").exists())

                        q_parent = urllib.parse.quote("/nas/pool0/u10001/data/Archive ", safe="")
                        with urllib.request.urlopen(
                            urllib.request.Request(
                                f"http://127.0.0.1:{port}/plugin/10001/webdav/api/directories?target=nas&parent={q_parent}",
                                headers=api_hdrs,
                            ),
                            timeout=5,
                        ) as r_ls:
                            ls_body = json.loads(r_ls.read().decode("utf-8"))
                        self.assertEqual(
                            ls_body["directories"],
                            ["/nas/pool0/u10001/data/Archive ", "/nas/pool0/u10001/data/Archive /2026 "],
                        )
                finally:
                    srv.shutdown()
                    srv.server_close()
            finally:
                backend.close()

    def test_round3_dockerctl_multi_names_bind_rollback_and_webdav_ssrf_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            data_root.mkdir(parents=True)
            (data_root / " SpacedVol").mkdir()

            docker_calls: list[list[str]] = []

            def fake_docker_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                docker_calls.append(list(argv))
                if argv[1:3] == ["ps", "-a"]:
                    rows = [
                        json.dumps(
                            {
                                "ID": "aaa111bbb222333444",
                                "Names": "/sidecar,/miot_central",
                                "Image": "docker.io/library/alpine:latest",
                                "State": "running",
                                "Status": "Up 1h",
                                "Ports": "",
                            }
                        ),
                        json.dumps(
                            {
                                "ID": "ccc111ddd222333444",
                                "Names": "/user-app",
                                "Image": "myorg/app@sha256:" + "a" * 64,
                                "State": "running",
                                "Status": "Up 2m",
                                "Ports": "",
                            }
                        ),
                    ]
                    return 0, "\n".join(rows) + "\n", ""
                if argv[1] == "stats":
                    return 0, json.dumps({"Name": "miot_central", "CPUPerc": "1.5%", "MemUsage": "32MiB / 1GiB"}) + "\n", ""
                if argv[1] == "inspect":
                    return 0, json.dumps([{"Id": "aaa111bbb222333444", "HostConfig": {"RestartPolicy": {"Name": "always"}}}]), ""
                if argv[1] == "images":
                    imgs = [
                        {"ID": "sha256:" + "1" * 64, "Repository": "alpine", "Tag": "latest", "Size": "7MB", "CreatedAt": "2026-11-01 00:00:00 +0000 UTC"},
                        {"ID": "sha256:" + "a" * 64, "Repository": "myorg/app", "Tag": "<none>", "Size": "12MB", "CreatedAt": "2026-11-01 00:00:00 +0000 UTC"},
                    ]
                    return 0, "\n".join(json.dumps(x) for x in imgs) + "\n", ""
                return 0, "", ""

            dk = DockerCtlBackend(
                state_dir=root / "dk-r3-state",
                compose_dir=root / "dk-r3-compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=fake_docker_runner,
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )

            # 1. Comma-separated `Names` protects `miot_central` under any alias & matches stats
            ctrs = dk.list_containers()
            miot = next(c for c in ctrs if c["id"] == "aaa111bbb222")
            self.assertTrue(miot["protectedSystem"])
            self.assertEqual(miot["cpuPercent"], 1.5)
            for ref in ("sidecar", "miot_central", "aaa111bbb222"):
                with self.assertRaises(SecurityBoundaryError) as ctx_prot:
                    dk.container_action(targets=[ref], action="stop")
                self.assertEqual(ctx_prot.exception.code, "PROTECTED_CONTAINER")

            # 2. Image metadata normalization (`docker.io/library/` & non-hex prefix safety)
            imgs = dk.list_images()
            self.assertTrue(all(img["inUse"] for img in imgs))
            dk.wall_clock = lambda: 2000.0  # type: ignore[method-assign]
            pulled_res = dk.pull_image(image_ref="docker.io/library/alpine")
            self.assertEqual(pulled_res["pulledImage"], "alpine:latest")
            self.assertEqual(dk._pulled_at_map["sha256:" + "1" * 64], 2_000_000)

            dk._pulled_at_map["sha256:" + "a" * 64] = 67890
            dk.remove_image(image_ref="other/repo")
            self.assertEqual(dk._pulled_at_map.get("sha256:" + "a" * 64), 67890)
            dk.remove_image(image_ref="aaaa")
            self.assertNotIn("sha256:" + "a" * 64, dk._pulled_at_map)

            # 3. Compose bind-dir boundary space preserved, DEL control char rejected, and bind dirs rolled back on mkdir fail
            vol_yaml = (
                "name: r3-space\n"
                "services:\n"
                "  app:\n"
                "    image: alpine:latest\n"
                "    volumes:\n"
                "      - \"/nas/pool0/u10001/data/ SpacedVol:/data:rw\"\n"
            )
            dk.deploy_compose_stack(stack_name="r3-space", yaml_text=vol_yaml)
            written_compose = json.loads((root / "dk-r3-compose" / "r3-space" / "compose.yaml").read_text(encoding="utf-8"))
            self.assertTrue(written_compose["services"]["app"]["volumes"][0].endswith("/ SpacedVol:/data:rw"))

            bad_del_yaml = (
                "name: r3-del\n"
                "services:\n"
                "  app:\n"
                "    image: alpine:latest\n"
                "    volumes:\n"
                "      - \"/nas/pool0/u10001/data/Bad\x7fVol:/data:rw\"\n"
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_vdel:
                dk.deploy_compose_stack(stack_name="r3-del", yaml_text=bad_del_yaml)
            self.assertEqual(ctx_vdel.exception.code, "INVALID_VOLUME_SPEC")

            rollback_yaml = (
                "name: r3-rb\n"
                "services:\n"
                "  app:\n"
                "    image: alpine:latest\n"
                "    volumes:\n"
                "      - /nas/pool0/u10001/data/NewRollbackDir/Sub:/data:rw\n"
            )
            with mock.patch("hub.services.dockerctl_service.ensure_private_dir", side_effect=OSError("mkdir fail")):
                with self.assertRaises(OSError):
                    dk.deploy_compose_stack(stack_name="r3-rb", yaml_text=rollback_yaml)
            self.assertFalse((data_root / "NewRollbackDir").exists())

            # 4. WebDAV SSRF (`*.localhost`, `ip6-loopback`, `0.0.0.0/8`, `::/96`, Teredo), DEL control chars, & interval backoff
            from hub.services.webdav_service import normalize_remote_dav_path, validate_remote_webdav_url

            for bad_url in (
                "https://sub.localhost/dav",
                "https://ip6-loopback/dav",
                "http://0.1.2.3/dav",
                "http://[::ffff:0.1.2.3]/dav",
                "http://[::127.0.0.1]/dav",
                "http://[64:ff9b:1::7f00:1]/dav",
                "http://[64:ff9b:1::a9fe:a9fe]/dav",
                "http://[2001:0000:7f00:0001:0000:0000:aabb:ccdd]/dav",
                "https://93.184.216.34/dav\x7fbad",
            ):
                with self.assertRaises(SecurityBoundaryError):
                    validate_remote_webdav_url(bad_url)
            self.assertEqual(validate_remote_webdav_url("http://192.168.31.200:5005/dav"), "http://192.168.31.200:5005/dav")
            with self.assertRaises(SecurityBoundaryError):
                normalize_remote_dav_path("/bad\x7fpath")

            wd = WebdavBackend(
                state_dir=root / "wd-r3-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                rclone_runner=lambda *_a, **_kw: (0, "", ""),
                auto_start_scheduler=False,
            )
            try:
                with mock.patch("hub.services.webdav_service.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
                    for bad_kw in (
                        {"name": "bad\x7f", "url": "https://93.184.216.34/dav", "username": "u", "password": "p"},
                        {"name": "ok", "url": "https://93.184.216.34/dav", "username": "u\x7f", "password": "p"},
                        {"name": "ok", "url": "https://93.184.216.34/dav", "username": "u", "password": "p\x7f"},
                    ):
                        with self.assertRaises(SecurityBoundaryError):
                            wd.upsert_connection(**bad_kw)
                    conn = wd.upsert_connection(name="OK", url="https://93.184.216.34/dav", username="u", password="p")
                with self.assertRaises(SecurityBoundaryError):
                    wd.create_task(
                        name="bad\x7ftask",
                        direction="download",
                        connection_id=conn["id"],
                        nas_path="/nas/pool0/u10001/data",
                        remote_path="/Remote",
                    )
                wd.wall_clock = lambda: 1000.0  # type: ignore[method-assign]
                sched_task = wd.create_task(
                    name="PersistFailBackoff",
                    direction="download",
                    connection_id=conn["id"],
                    nas_path="/nas/pool0/u10001/data",
                    remote_path="/Remote",
                    schedule="1h",
                )
                wd.wall_clock = lambda: 4600.0  # type: ignore[method-assign]
                prepared = wd._prepare_task_run(sched_task["id"], scheduled=True, raise_on_error=False)
                self.assertIsNotNone(prepared)
                assert prepared is not None
                _, host_nas_dir, remote_spec, direction, dav_url, user, pw = prepared
                with mock.patch.object(wd, "_persist_locked", side_effect=OSError("disk full")):
                    wd._finish_prepared_task(
                        task_id=sched_task["id"],
                        host_nas_dir=host_nas_dir,
                        remote_spec=remote_spec,
                        direction=direction,
                        dav_url=dav_url,
                        user=user,
                        pw=pw,
                        raise_on_error=False,
                        scheduled=True,
                    )
                raw_sched = wd._state["tasks"][0]
                self.assertEqual(raw_sched["status"], "failed")
                self.assertEqual(raw_sched["nextRunAt"], 4600 + 3600)
            finally:
                wd.close()

    def test_compose_retry_failure_preserves_prior_unconfirmed_candidate_for_create_and_update(self) -> None:
        import errno
        import os
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "dk-state"
            compose_dir = root / "dk-compose"

            runner_mode = ["ok"]
            invoked_compose_files: list[Path] = []

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if len(argv) >= 5 and argv[1] == "compose" and argv[2] == "-f":
                    invoked_compose_files.append(Path(argv[3]))
                    if runner_mode[0] == "fail":
                        return 1, "", "Error response from daemon: pull access denied"
                return 0, "", ""

            dk = DockerCtlBackend(
                state_dir=state_dir,
                compose_dir=compose_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )

            real_os_replace = os.replace

            def fail_compose_commit_replace(src: Any, dst: Any) -> None:
                if Path(dst).name == "compose.yaml":
                    raise OSError(errno.ENOSPC, "disk full")
                real_os_replace(src, dst)

            # 1. Fresh deploy: compose up succeeds, local commit fails -> candidate & .uncommitted exist
            yaml_fresh_v1 = (
                "name: retry-fresh\n"
                "services:\n"
                "  app:\n"
                "    image: alpine:3.20\n"
                "    volumes:\n"
                "      - /nas/pool0/u10001/data/RetryFresh:/data:rw\n"
            )
            yaml_fresh_v2 = (
                "name: retry-fresh\n"
                "services:\n"
                "  app:\n"
                "    image: alpine:3.21\n"
                "    volumes:\n"
                "      - /nas/pool0/u10001/data/RetryFresh:/data:rw\n"
            )
            with mock.patch("os.replace", side_effect=fail_compose_commit_replace):
                with self.assertRaises(SecurityBoundaryError) as ctx_1:
                    dk.deploy_compose_stack(stack_name="retry-fresh", yaml_text=yaml_fresh_v1)
            self.assertEqual(ctx_1.exception.code, "COMPOSE_COMMIT_FAILED")
            fresh_dir = compose_dir / "retry-fresh"
            prior_candidate_bytes = (fresh_dir / "compose.candidate.yaml").read_bytes()
            self.assertEqual(
                [(u["name"], u["kind"]) for u in dk.list_unconfirmed_compose_deployments()],
                [("retry-fresh", "create")],
            )

            # Retry with failing docker compose up: prior candidate, .uncommitted, and unconfirmed entry MUST stay intact
            runner_mode[0] = "fail"
            with self.assertRaises(SecurityBoundaryError) as ctx_retry_fail:
                dk.deploy_compose_stack(stack_name="retry-fresh", yaml_text=yaml_fresh_v2)
            self.assertEqual(ctx_retry_fail.exception.code, "COMPOSE_DEPLOY_FAILED")
            self.assertTrue(invoked_compose_files[-1].name.startswith(".compose.attempt."))
            self.assertFalse(invoked_compose_files[-1].exists())
            self.assertEqual((fresh_dir / "compose.candidate.yaml").read_bytes(), prior_candidate_bytes)
            self.assertTrue((fresh_dir / ".uncommitted").is_file())
            self.assertTrue((pool_mount / "u10001" / "data" / "RetryFresh").is_dir())
            self.assertEqual(dk.list_compose_stacks(), [])
            self.assertEqual(
                [(u["name"], u["kind"]) for u in dk.list_unconfirmed_compose_deployments()],
                [("retry-fresh", "create")],
            )

            # Clean retry commits cleanly and removes candidate/attempt markers
            runner_mode[0] = "ok"
            dk.deploy_compose_stack(stack_name="retry-fresh", yaml_text=yaml_fresh_v2)
            self.assertEqual([s["name"] for s in dk.list_compose_stacks()], ["retry-fresh"])
            self.assertEqual(dk.list_unconfirmed_compose_deployments(), [])
            self.assertFalse((fresh_dir / "compose.candidate.yaml").exists())
            self.assertFalse(list(fresh_dir.glob(".compose.attempt.*.yaml")))

            # 2. Existing stack update: v2 committed -> v3 up succeeds, local commit fails -> v4 retry fails
            yaml_upd_v3 = (
                "name: retry-fresh\n"
                "services:\n"
                "  app:\n"
                "    image: alpine:3.22\n"
                "    volumes:\n"
                "      - /nas/pool0/u10001/data/RetryFresh:/data:rw\n"
            )
            yaml_upd_v4 = (
                "name: retry-fresh\n"
                "services:\n"
                "  app:\n"
                "    image: alpine:3.23\n"
                "    volumes:\n"
                "      - /nas/pool0/u10001/data/RetryFresh:/data:rw\n"
            )
            with mock.patch("os.replace", side_effect=fail_compose_commit_replace):
                with self.assertRaises(SecurityBoundaryError) as ctx_upd_1:
                    dk.deploy_compose_stack(stack_name="retry-fresh", yaml_text=yaml_upd_v3)
            self.assertEqual(ctx_upd_1.exception.code, "COMPOSE_COMMIT_FAILED")
            v2_committed_bytes = (fresh_dir / "compose.yaml").read_bytes()
            v3_candidate_bytes = (fresh_dir / "compose.candidate.yaml").read_bytes()
            self.assertEqual(json.loads(v2_committed_bytes.decode("utf-8"))["services"]["app"]["image"], "alpine:3.21")
            self.assertEqual(json.loads(v3_candidate_bytes.decode("utf-8"))["services"]["app"]["image"], "alpine:3.22")

            runner_mode[0] = "fail"
            with self.assertRaises(SecurityBoundaryError) as ctx_upd_retry_fail:
                dk.deploy_compose_stack(stack_name="retry-fresh", yaml_text=yaml_upd_v4)
            self.assertEqual(ctx_upd_retry_fail.exception.code, "COMPOSE_DEPLOY_FAILED")
            self.assertEqual((fresh_dir / "compose.yaml").read_bytes(), v2_committed_bytes)
            self.assertEqual((fresh_dir / "compose.candidate.yaml").read_bytes(), v3_candidate_bytes)
            stacks = dk.list_compose_stacks()
            self.assertEqual(len(stacks), 1)
            self.assertTrue(stacks[0].get("pendingUpdate"))
            self.assertEqual(
                [(u["name"], u["kind"]) for u in dk.list_unconfirmed_compose_deployments()],
                [("retry-fresh", "update")],
            )

            # Subsequent clean recovery commits v4 and clears pendingUpdate
            runner_mode[0] = "ok"
            dk.deploy_compose_stack(stack_name="retry-fresh", yaml_text=yaml_upd_v4)
            self.assertEqual(
                json.loads((fresh_dir / "compose.yaml").read_text(encoding="utf-8"))["services"]["app"]["image"],
                "alpine:3.23",
            )
            self.assertFalse((fresh_dir / "compose.candidate.yaml").exists())
            self.assertFalse(dk.list_compose_stacks()[0].get("pendingUpdate"))
            self.assertEqual(dk.list_unconfirmed_compose_deployments(), [])

    def test_webdav_scheduler_skips_task_already_completed_manually_after_due_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "Src1").mkdir(parents=True)
            (pool_mount / "u10001" / "data" / "Src2").mkdir(parents=True)

            exec_log: list[str] = []
            exec_lock = threading.Lock()

            def runner(
                _rclone_bin: str,
                argv: list[str],
                *,
                dav_url: str,
                username: str,
                password: str,
                timeout_sec: float,
            ) -> tuple[int, str, str]:
                with exec_lock:
                    exec_log.append(argv[2])
                return 0, "", ""

            cur_now = [1000.0]
            wd = WebdavBackend(
                state_dir=root / "wd-sched-race",
                pool_mount=pool_mount,
                owner_id="u10001",
                rclone_runner=runner,
                wall_clock=lambda: cur_now[0],
                auto_start_scheduler=False,
            )
            try:
                with mock.patch(
                    "hub.services.webdav_service.socket.getaddrinfo",
                    return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
                ):
                    conn = wd.upsert_connection(
                        name="Vault",
                        url="https://93.184.216.34/dav",
                        username="u",
                        password="p",
                    )
                    # create_task inserts at index 0 -> create t2 first so due_ids == [t1, t2]
                    t2 = wd.create_task(
                        name="TaskTwo",
                        direction="upload",
                        connection_id=conn["id"],
                        nas_path="/nas/pool0/u10001/data/Src2",
                        remote_path="/Two",
                        schedule="15m",
                    )
                    t1 = wd.create_task(
                        name="TaskOne",
                        direction="upload",
                        connection_id=conn["id"],
                        nas_path="/nas/pool0/u10001/data/Src1",
                        remote_path="/One",
                        schedule="15m",
                    )
                    # Make both tasks due at t=2000
                    cur_now[0] = 2000.0

                    entered_t1 = threading.Event()
                    release_t1 = threading.Event()
                    orig_start = wd._start_task_async

                    def intercepted_start(task_id: str, *, raise_on_error: bool, scheduled: bool) -> dict[str, Any] | None:
                        if scheduled and task_id == t1["id"] and not entered_t1.is_set():
                            entered_t1.set()
                            release_t1.wait(timeout=5.0)
                        return orig_start(task_id, raise_on_error=raise_on_error, scheduled=scheduled)

                    wd._start_task_async = intercepted_start  # type: ignore[method-assign]
                    tick_box: list[list[str]] = []
                    t_tick = threading.Thread(target=lambda: tick_box.append(wd.tick_scheduler()), daemon=True)
                    t_tick.start()
                    self.assertTrue(entered_t1.wait(timeout=5.0))

                    # While tick_scheduler holds due_ids=[t1, t2], user manually runs t2 and it completes
                    wd.run_or_delete_task(task_id=t2["id"], action="run_now")
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        st_t2 = next(t for t in wd.get_status()["tasks"] if t["id"] == t2["id"])
                        if st_t2["status"] == "completed":
                            break
                        time.sleep(0.02)
                    self.assertEqual(
                        next(t for t in wd.get_status()["tasks"] if t["id"] == t2["id"])["status"],
                        "completed",
                    )
                    t2_raw = next(t for t in wd._state["tasks"] if t["id"] == t2["id"])
                    self.assertEqual(t2_raw["nextRunAt"], 2000 + 900)

                    # Release scheduler: t1 should run, stale scheduled t2 must be skipped
                    release_t1.set()
                    t_tick.join(timeout=5.0)
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        st_t1 = next(t for t in wd.get_status()["tasks"] if t["id"] == t1["id"])
                        if st_t1["status"] == "completed":
                            break
                        time.sleep(0.02)

                    self.assertEqual(tick_box, [[t1["id"]]])
                    src1_runs = [s for s in exec_log if s.endswith("Src1")]
                    src2_runs = [s for s in exec_log if s.endswith("Src2")]
                    self.assertEqual(len(src1_runs), 1)
                    self.assertEqual(len(src2_runs), 1)

                    # Manual immediate run on t2 remains unaffected even while nextRunAt is in the future
                    wd.run_or_delete_task(task_id=t2["id"], action="run_now")
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        with exec_lock:
                            if len([s for s in exec_log if s.endswith("Src2")]) >= 2:
                                break
                        time.sleep(0.02)
                    with exec_lock:
                        self.assertEqual(len([s for s in exec_log if s.endswith("Src2")]), 2)
            finally:
                wd.close()

    def test_dockerctl_long_operations_nonblocking_stack_reads_and_operation_id_polling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)

            compose_gate_entered = threading.Event()
            compose_gate_release = threading.Event()
            pull_gate_entered = threading.Event()
            pull_gate_release = threading.Event()
            compose_mode = ["ok"]
            pull_mode = ["ok"]

            def controlled_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if len(argv) >= 5 and argv[1] == "compose" and argv[2] == "-f":
                    if compose_mode[0] in ("slow_fail", "slow_ok"):
                        compose_gate_entered.set()
                        compose_gate_release.wait(timeout=5.0)
                        if compose_mode[0] == "slow_fail":
                            return 1, "", "Bind for 0.0.0.0:8080 failed: port is already allocated"
                    return 0, "", ""
                if argv[1:3] == ["pull", "alpine:3.20"]:
                    if pull_mode[0] == "slow_ok":
                        pull_gate_entered.set()
                        pull_gate_release.wait(timeout=5.0)
                    return 0, "", ""
                if argv[1] == "ps":
                    return 0, "", ""
                if argv[1] == "stats":
                    return 0, "", ""
                if argv[1] == "images":
                    if pull_mode[0] == "pulled":
                        return (
                            0,
                            json.dumps(
                                {
                                    "ID": "sha256:" + "9" * 64,
                                    "Repository": "alpine",
                                    "Tag": "3.20",
                                    "Size": "7MB",
                                    "CreatedAt": "2026-11-01 00:00:00 +0000 UTC",
                                }
                            )
                            + "\n",
                            "",
                        )
                    return 0, "", ""
                return 0, "", ""

            dk = DockerCtlBackend(
                state_dir=root / "dk-op-state",
                compose_dir=root / "dk-op-compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=controlled_runner,
                http_long_op_wait_sec=0.05,
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )
            ui_dir = root / "dk-op-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
            srv = DockerCtlHTTPServer(
                ("127.0.0.1", 0),
                backend=dk,
                ui_dir=ui_dir,
                user_id="u10001",
                dev=False,
                trusted_proxy=True,
                proxy_token="dk-op-proxy",
            )
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                port = srv.server_address[1]
                mtls_hdrs = {
                    "X-Xiaomi-Proxy-Token": "dk-op-proxy",
                    "X-Xiaomi-Client-Verify": "SUCCESS",
                    "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                    "X-Xiaomi-Authenticated-User": "u10001",
                }
                with urllib.request.urlopen(
                    urllib.request.Request(f"http://127.0.0.1:{port}/plugin/10001/dockerctl/index.html", headers=mtls_hdrs),
                    timeout=5,
                ) as resp_idx:
                    csrf_tok, sess_tok = resp_idx.read().decode("utf-8").replace("<html>", "").replace("</html>", "").split(" ", 1)
                api_hdrs = {
                    **mtls_hdrs,
                    "Content-Type": "application/json",
                    "X-Dockerctl-Session": sess_tok,
                    "X-CSRF-Token": csrf_tok,
                }

                # 1. Slow compose deploy that exceeds HTTP wait window -> 202 running -> poll shows running -> release fail -> poll shows failed
                compose_mode[0] = "slow_fail"
                compose_gate_entered.clear()
                compose_gate_release.clear()
                req_fail = urllib.request.Request(
                    f"http://127.0.0.1:{port}/plugin/10001/dockerctl/api/compose/up",
                    data=json.dumps(
                        {
                            "stackName": "slow-fail",
                            "yaml": "name: slow-fail\nservices:\n  app:\n    image: alpine:3.20\n",
                        }
                    ).encode("utf-8"),
                    headers=api_hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(req_fail, timeout=5) as r_accept:
                    self.assertEqual(r_accept.status, 202)
                    acc_doc = json.loads(r_accept.read().decode("utf-8"))
                self.assertTrue(acc_doc["ok"])
                self.assertTrue(acc_doc["accepted"])
                self.assertEqual(acc_doc["operationStatus"], "running")
                op_fail_id = acc_doc["operationId"]
                self.assertTrue(compose_gate_entered.wait(timeout=2.0))

                # Stack list & overview MUST NOT block on slow Docker command while compose_up is in flight
                t0 = time.monotonic()
                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"http://127.0.0.1:{port}/plugin/10001/dockerctl/api/overview",
                        headers=mtls_hdrs | {"X-Dockerctl-Session": sess_tok},
                    ),
                    timeout=2,
                ) as r_ov:
                    ov_mid = json.loads(r_ov.read().decode("utf-8"))
                self.assertLess(time.monotonic() - t0, 1.0)
                self.assertEqual(ov_mid["composeStacks"], [])
                self.assertEqual([u["name"] for u in ov_mid["unconfirmedComposeDeployments"]], ["slow-fail"])

                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"http://127.0.0.1:{port}/plugin/10001/dockerctl/api/operations?id={op_fail_id}",
                        headers=mtls_hdrs | {"X-Dockerctl-Session": sess_tok},
                    ),
                    timeout=2,
                ) as r_run:
                    op_running = json.loads(r_run.read().decode("utf-8"))
                self.assertEqual(op_running["operationStatus"], "running")

                # Release executor to fail -> owner sees explicit failed status + PORT_CONFLICT
                compose_gate_release.set()
                deadline = time.monotonic() + 3.0
                op_failed: dict[str, Any] = {}
                while time.monotonic() < deadline:
                    with urllib.request.urlopen(
                        urllib.request.Request(
                            f"http://127.0.0.1:{port}/plugin/10001/dockerctl/api/operations?id={op_fail_id}",
                            headers=mtls_hdrs | {"X-Dockerctl-Session": sess_tok},
                        ),
                        timeout=2,
                    ) as r_poll:
                        op_failed = json.loads(r_poll.read().decode("utf-8"))
                    if op_failed["operationStatus"] != "running":
                        break
                    time.sleep(0.02)
                self.assertEqual(op_failed["operationStatus"], "failed")
                self.assertEqual(op_failed["errorCode"], "PORT_CONFLICT")
                self.assertEqual(op_failed["errorStatus"], 409)

                # 2. Slow compose deploy that succeeds after 202 Accepted -> poll transitions running -> succeeded
                compose_mode[0] = "slow_ok"
                compose_gate_entered.clear()
                compose_gate_release.clear()
                req_ok = urllib.request.Request(
                    f"http://127.0.0.1:{port}/plugin/10001/dockerctl/api/compose/up",
                    data=json.dumps(
                        {
                            "stackName": "slow-ok",
                            "yaml": "name: slow-ok\nservices:\n  app:\n    image: alpine:3.20\n",
                        }
                    ).encode("utf-8"),
                    headers=api_hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(req_ok, timeout=5) as r_accept_ok:
                    self.assertEqual(r_accept_ok.status, 202)
                    acc_ok_doc = json.loads(r_accept_ok.read().decode("utf-8"))
                op_ok_id = acc_ok_doc["operationId"]
                self.assertTrue(compose_gate_entered.wait(timeout=2.0))
                compose_gate_release.set()

                deadline = time.monotonic() + 3.0
                op_done: dict[str, Any] = {}
                while time.monotonic() < deadline:
                    with urllib.request.urlopen(
                        urllib.request.Request(
                            f"http://127.0.0.1:{port}/plugin/10001/dockerctl/api/operations?id={op_ok_id}",
                            headers=mtls_hdrs | {"X-Dockerctl-Session": sess_tok},
                        ),
                        timeout=2,
                    ) as r_poll:
                        op_done = json.loads(r_poll.read().decode("utf-8"))
                    if op_done["operationStatus"] != "running":
                        break
                    time.sleep(0.02)
                self.assertEqual(op_done["operationStatus"], "succeeded")
                self.assertEqual(op_done["result"]["stackName"], "slow-ok")
                self.assertEqual([s["name"] for s in dk.list_compose_stacks()], ["slow-ok"])

                # 3. Slow pull_image -> 202 running -> poll shows running -> release -> succeeded
                pull_mode[0] = "slow_ok"
                pull_gate_entered.clear()
                pull_gate_release.clear()
                req_pull = urllib.request.Request(
                    f"http://127.0.0.1:{port}/plugin/10001/dockerctl/api/images/pull",
                    data=json.dumps({"image": "alpine:3.20"}).encode("utf-8"),
                    headers=api_hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(req_pull, timeout=5) as r_pull_acc:
                    self.assertEqual(r_pull_acc.status, 202)
                    pull_acc_doc = json.loads(r_pull_acc.read().decode("utf-8"))
                op_pull_id = pull_acc_doc["operationId"]
                self.assertTrue(pull_gate_entered.wait(timeout=2.0))
                pull_mode[0] = "pulled"
                pull_gate_release.set()

                deadline = time.monotonic() + 3.0
                op_pull_done: dict[str, Any] = {}
                while time.monotonic() < deadline:
                    with urllib.request.urlopen(
                        urllib.request.Request(
                            f"http://127.0.0.1:{port}/plugin/10001/dockerctl/api/operations?id={op_pull_id}",
                            headers=mtls_hdrs | {"X-Dockerctl-Session": sess_tok},
                        ),
                        timeout=2,
                    ) as r_poll:
                        op_pull_done = json.loads(r_poll.read().decode("utf-8"))
                    if op_pull_done["operationStatus"] != "running":
                        break
                    time.sleep(0.02)
                self.assertEqual(op_pull_done["operationStatus"], "succeeded")
                self.assertEqual(op_pull_done["result"]["pulledImage"], "alpine:3.20")

                # 4. Fast compose deploy completes synchronously within HTTP wait window -> 200 OK
                compose_mode[0] = "fast"
                req_fast = urllib.request.Request(
                    f"http://127.0.0.1:{port}/plugin/10001/dockerctl/api/compose/up",
                    data=json.dumps(
                        {
                            "stackName": "fast-stack",
                            "yaml": "name: fast-stack\nservices:\n  app:\n    image: alpine:3.20\n",
                        }
                    ).encode("utf-8"),
                    headers=api_hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(req_fast, timeout=5) as r_fast:
                    self.assertEqual(r_fast.status, 200)
                    fast_doc = json.loads(r_fast.read().decode("utf-8"))
                self.assertTrue(fast_doc["ok"])
                self.assertEqual(fast_doc["operationStatus"], "succeeded")
                self.assertEqual(fast_doc["stackName"], "fast-stack")
                self.assertIn("composeStacks", fast_doc)
            finally:
                compose_gate_release.set()
                pull_gate_release.set()
                srv.shutdown()
                srv.server_close()

    def test_dockerctl_overview_lightweight_operation_history_and_single_yaml_audit(self) -> None:
        from hub.services import dockerctl_service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)

            sample_images = [
                {
                    "ID": f"sha256:{idx:064x}",
                    "Repository": f"repo/img-{idx}",
                    "Tag": "latest",
                    "Size": "12MB",
                    "CreatedAt": "2026-11-01 00:00:00 +0000 UTC",
                }
                for idx in range(5)
            ]

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if argv[1] == "images":
                    return 0, "\n".join(json.dumps(item) for item in sample_images) + "\n", ""
                return 0, "", ""

            dk = DockerCtlBackend(
                state_dir=root / "dk-lite-state",
                compose_dir=root / "dk-lite-compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                http_long_op_wait_sec=5.0,
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )
            ui_dir = root / "dk-lite-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
            srv = DockerCtlHTTPServer(
                ("127.0.0.1", 0),
                backend=dk,
                ui_dir=ui_dir,
                user_id="u10001",
                dev=False,
                trusted_proxy=True,
                proxy_token="dk-lite-proxy",
            )
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                port = srv.server_address[1]
                hdrs = {
                    "X-Xiaomi-Proxy-Token": "dk-lite-proxy",
                    "X-Xiaomi-Client-Verify": "SUCCESS",
                    "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                    "X-Xiaomi-Authenticated-User": "u10001",
                }
                with urllib.request.urlopen(
                    urllib.request.Request(f"http://127.0.0.1:{port}/plugin/10001/dockerctl/index.html", headers=hdrs),
                    timeout=5,
                ) as r_idx:
                    csrf_tok, sess_tok = r_idx.read().decode("utf-8").replace("<html>", "").replace("</html>", "").split(" ", 1)
                post_hdrs = {
                    **hdrs,
                    "Content-Type": "application/json",
                    "X-Dockerctl-Session": sess_tok,
                    "X-CSRF-Token": csrf_tok,
                }
                get_hdrs = hdrs | {"X-Dockerctl-Session": sess_tok}

                # Complete two consecutive image pulls synchronously
                pulled_ops: list[str] = []
                for ref in ("alpine:3.20", "busybox:1.36"):
                    req_pull = urllib.request.Request(
                        f"http://127.0.0.1:{port}/plugin/10001/dockerctl/api/images/pull",
                        data=json.dumps({"image": ref}).encode("utf-8"),
                        headers=post_hdrs,
                        method="POST",
                    )
                    with urllib.request.urlopen(req_pull, timeout=5) as r_pull:
                        self.assertEqual(r_pull.status, 200)
                        pull_doc = json.loads(r_pull.read().decode("utf-8"))
                    self.assertEqual(pull_doc["pulledImage"], ref)
                    self.assertEqual(len(pull_doc["images"]), 5)
                    pulled_ops.append(pull_doc["operationId"])

                # Compose deploy via start_compose_deploy_operation audits YAML exactly once
                with mock.patch.object(
                    dockerctl_service,
                    "audit_and_rewrite_compose_yaml",
                    wraps=dockerctl_service.audit_and_rewrite_compose_yaml,
                ) as audit_spy:
                    req_up = urllib.request.Request(
                        f"http://127.0.0.1:{port}/plugin/10001/dockerctl/api/compose/up",
                        data=json.dumps(
                            {
                                "stackName": "lite-stack",
                                "yaml": "name: lite-stack\nservices:\n  app:\n    image: alpine:3.20\n    volumes:\n      - /nas/pool0/u10001/data/Apps/lite:/data\n",
                            }
                        ).encode("utf-8"),
                        headers=post_hdrs,
                        method="POST",
                    )
                    with urllib.request.urlopen(req_up, timeout=5) as r_up:
                        self.assertEqual(r_up.status, 200)
                        up_doc = json.loads(r_up.read().decode("utf-8"))
                self.assertEqual(audit_spy.call_count, 1)
                self.assertEqual(up_doc["stackName"], "lite-stack")
                self.assertEqual([s["name"] for s in up_doc["composeStacks"]], ["lite-stack"])
                compose_op_id = up_doc["operationId"]

                # GET /api/overview contains exactly ONE top-level images list and lightweight operation summaries
                with urllib.request.urlopen(
                    urllib.request.Request(f"http://127.0.0.1:{port}/plugin/10001/dockerctl/api/overview", headers=get_hdrs),
                    timeout=5,
                ) as r_ov:
                    ov = json.loads(r_ov.read().decode("utf-8"))
                self.assertEqual(len(ov["images"]), 5)
                self.assertEqual([s["name"] for s in ov["composeStacks"]], ["lite-stack"])
                self.assertEqual(len(ov["operations"]), 3)
                for op_item in ov["operations"]:
                    self.assertEqual(
                        set(op_item.keys()),
                        {"operationId", "kind", "target", "operationStatus", "startedAtMs", "finishedAtMs"},
                    )
                    self.assertNotIn("result", op_item)
                    self.assertNotIn("images", op_item)
                    self.assertNotIn("composeStacks", op_item)

                # GET /api/operations (list) matches lightweight summaries
                with urllib.request.urlopen(
                    urllib.request.Request(f"http://127.0.0.1:{port}/plugin/10001/dockerctl/api/operations", headers=get_hdrs),
                    timeout=5,
                ) as r_ops:
                    ops_doc = json.loads(r_ops.read().decode("utf-8"))
                self.assertEqual(ops_doc["operations"], ov["operations"])

                # Both pull operations and the compose operation remain queryable by ID with compact result
                for op_id, expected_ref in zip(pulled_ops, ("alpine:3.20", "busybox:1.36"), strict=True):
                    with urllib.request.urlopen(
                        urllib.request.Request(
                            f"http://127.0.0.1:{port}/plugin/10001/dockerctl/api/operations?id={op_id}",
                            headers=get_hdrs,
                        ),
                        timeout=5,
                    ) as r_one:
                        one = json.loads(r_one.read().decode("utf-8"))
                    self.assertEqual(one["operationStatus"], "succeeded")
                    self.assertEqual(one["result"]["pulledImage"], expected_ref)
                    self.assertNotIn("images", one["result"])
                    self.assertNotIn("composeStacks", one["result"])

                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"http://127.0.0.1:{port}/plugin/10001/dockerctl/api/operations?id={compose_op_id}",
                        headers=get_hdrs,
                    ),
                    timeout=5,
                ) as r_cmp:
                    cmp_doc = json.loads(r_cmp.read().decode("utf-8"))
                self.assertEqual(cmp_doc["operationStatus"], "succeeded")
                self.assertEqual(cmp_doc["result"]["stackName"], "lite-stack")
                self.assertNotIn("images", cmp_doc["result"])
                self.assertNotIn("composeStacks", cmp_doc["result"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_webdav_download_create_task_rolls_back_created_nas_dirs_on_persist_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "hub.services.webdav_service.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
        ):
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            preexisting = data_root / "ExistingKeep"
            preexisting.mkdir(parents=True)

            backend = WebdavBackend(
                state_dir=root / "wd-dl-rollback-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                auto_start_scheduler=False,
            )
            try:
                conn = backend.upsert_connection(
                    name="Vault",
                    url="https://93.184.216.34/dav",
                    username="alice",
                    password="pw",
                )

                # 1. Persist failure on new nested NAS path removes newly created empty dirs
                nested_target = data_root / "RollbackNew" / "Nested"
                with mock.patch.object(backend, "_persist_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        backend.create_task(
                            name="落盘失败下载",
                            direction="download",
                            connection_id=conn["id"],
                            nas_path="/nas/pool0/u10001/data/RollbackNew/Nested",
                            remote_path="/Remote",
                            schedule="manual",
                        )
                self.assertFalse(nested_target.exists())
                self.assertFalse((data_root / "RollbackNew").exists())
                self.assertEqual(backend.get_status()["tasks"], [])

                # 2. Persist failure when target dir already existed preserves existing dir, only removes newly created child
                child_under_existing = preexisting / "NewChild"
                with mock.patch.object(backend, "_persist_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        backend.create_task(
                            name="已有目录子级失败",
                            direction="download",
                            connection_id=conn["id"],
                            nas_path="/nas/pool0/u10001/data/ExistingKeep/NewChild",
                            remote_path="/Remote",
                            schedule="manual",
                        )
                self.assertFalse(child_under_existing.exists())
                self.assertTrue(preexisting.is_dir())
                self.assertEqual(backend.get_status()["tasks"], [])
            finally:
                backend.close()

    def test_round1_batch2_dockerctl_yaml_eviction_limit_and_webdav_hardening(self) -> None:
        import subprocess as _sp
        import sys as _sys
        from hub.native_entry import ROUTE_MAX_BODY_BYTES
        from hub.services import dockerctl_service, webdav_service
        from hub.services.dockerctl_service import (
            DockerCtlBackend,
            DockerCtlHTTPServer,
            DockerCtlRequestHandler,
            MAX_RETAINED_OPERATIONS,
            audit_and_rewrite_compose_yaml,
            parse_compose_document,
        )
        from hub.services.webdav_service import WebdavBackend, WebdavHTTPServer, _default_rclone_runner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data" / "AppData").mkdir(parents=True)
            sandbox_stub = DockerCtlBackend(
                state_dir=root / "dk-state",
                compose_dir=root / "dk-compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=lambda cmd, t: (0, "", ""),
                http_long_op_wait_sec=5.0,
                native_compose_plugin_finder=lambda: "/usr/libexec/docker/cli-plugins/docker-compose",
            )

            # 1. YAML key quote validation & unescaping
            doc_escaped = parse_compose_document(
                'services:\n'
                '  web:\n'
                '    image: alpine:latest\n'
                '    labels:\n'
                '      "com.example\\"key": "v1"\n'
                "      'it''s': 'ok'\n"
            )
            self.assertEqual(doc_escaped["services"]["web"]["labels"]['com.example"key'], "v1")
            self.assertEqual(doc_escaped["services"]["web"]["labels"]["it's"], "ok")
            for bad_yaml in (
                'services:\n  web:\n    image: alpine:latest\n    labels:\n      "": "v"\n',
                'services:\n  web:\n    image: alpine:latest\n    labels:\n      \'a\' \'b\': "v"\n',
                'services:\n  web:\n    image: alpine:latest\n    labels:\n      \'foo": "v"\n',
            ):
                with self.assertRaises(SecurityBoundaryError):
                    parse_compose_document(bad_yaml)

            # 2. Strict boolean read_only, tmpfs read_only preservation, service tmpfs & networks driver validation
            rewritten = json.loads(
                audit_and_rewrite_compose_yaml(
                    "services:\n"
                    "  app:\n"
                    "    image: nginx:alpine\n"
                    '    read_only: "false"\n'
                    "    tmpfs:\n"
                    "      - /run\n"
                    "      - /tmp:size=32m,nosuid\n"
                    "    volumes:\n"
                    "      - type: tmpfs\n"
                    "        target: /cache\n"
                    "        read_only: true\n"
                    "      - type: bind\n"
                    "        source: /nas/pool0/u10001/data/AppData\n"
                    "        target: /data\n"
                    '        read_only: "false"\n'
                    "networks:\n"
                    "  appnet:\n"
                    "    driver: bridge\n",
                    sandbox_stub.sandbox,
                    stack_name="goodstack",
                    create_host_dirs=False,
                )
            )
            svc_out = rewritten["services"]["app"]
            self.assertIs(svc_out["read_only"], False)
            self.assertEqual(svc_out["tmpfs"], ["/run", "/tmp:size=32m,nosuid"])
            self.assertEqual(svc_out["volumes"][0], {"type": "tmpfs", "target": "/cache", "read_only": True})
            self.assertIs(svc_out["volumes"][1]["read_only"], False)

            for bad_compose in (
                "services:\n  app:\n    image: nginx:alpine\n    read_only: bogus\n",
                "services:\n  app:\n    image: nginx:alpine\n    volumes:\n      - type: tmpfs\n        source: /etc\n        target: /tmp\n",
                "services:\n  app:\n    image: nginx:alpine\n    tmpfs: relative/path\n",
                "services:\n  app:\n    image: nginx:alpine\n    tmpfs: /tmp:suid\n",
                "services:\n  app:\n    image: nginx:alpine\nnetworks:\n  lan:\n    driver: macvlan\n",
                "services:\n  app:\n    image: nginx:alpine\nnetworks:\n  lan:\n    driver: bridge\n    driver_opts:\n      parent: eth0\n",
            ):
                with self.assertRaises(SecurityBoundaryError):
                    audit_and_rewrite_compose_yaml(
                        bad_compose,
                        sandbox_stub.sandbox,
                        stack_name="badstack",
                        create_host_dirs=False,
                    )

            # 3. _run_tracked_operation eviction safety & no _exception retention
            gate = threading.Event()
            worker_started = threading.Event()

            def slow_runner(op_id: str) -> dict[str, Any]:
                worker_started.set()
                gate.wait(timeout=2.0)
                return {"ok": True, "opId": op_id}

            box_res: list[tuple[int, dict[str, Any]]] = []
            box_err: list[Exception] = []

            def run_slow() -> None:
                try:
                    box_res.append(
                        sandbox_stub._run_tracked_operation(
                            kind="pull",
                            target="alpine:latest",
                            wait_timeout_sec=5.0,
                            runner_fn=slow_runner,
                        )
                    )
                except Exception as exc:
                    box_err.append(exc)

            t_slow = threading.Thread(target=run_slow, daemon=True)
            t_slow.start()
            self.assertTrue(worker_started.wait(timeout=2.0))
            for idx in range(MAX_RETAINED_OPERATIONS + 5):
                sandbox_stub._run_tracked_operation(
                    kind="pull",
                    target=f"busybox:{idx}",
                    wait_timeout_sec=1.0,
                    runner_fn=lambda oid, i=idx: {"ok": True, "idx": i},
                )
            gate.set()
            t_slow.join(timeout=3.0)
            self.assertEqual(box_err, [])
            self.assertEqual(len(box_res), 1)
            self.assertEqual(box_res[0][0], 200)

            with mock.patch.object(sandbox_stub, "_operations", sandbox_stub._operations):
                with self.assertRaises(SecurityBoundaryError):
                    sandbox_stub._run_tracked_operation(
                        kind="pull",
                        target="fail:latest",
                        wait_timeout_sec=1.0,
                        runner_fn=lambda _oid: (_ for _ in ()).throw(SecurityBoundaryError("FAIL_TEST", "err", 400)),
                    )
                for rec in sandbox_stub._operations.values():
                    self.assertNotIn("_exception", rec)

            # 4. DockerCtl body limits (256 KiB) & health_only server_close isolation
            self.assertEqual(DockerCtlRequestHandler.max_json_body_bytes, 256 * 1024)
            self.assertEqual(ROUTE_MAX_BODY_BYTES[("dockerctl", "/api/compose/up")], 256 * 1024)

            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
            with mock.patch.object(sandbox_stub, "close", wraps=sandbox_stub.close) as close_spy:
                health_dk = DockerCtlHTTPServer(
                    ("127.0.0.1", 0),
                    backend=sandbox_stub,
                    ui_dir=ui_dir,
                    user_id="u10001",
                    dev=False,
                    trusted_proxy=False,
                    health_only=True,
                )
                health_dk.server_close()
                close_spy.assert_not_called()

            # Verify >128KiB JSON envelope carrying <128KiB YAML succeeds via HTTP on /api/compose/up
            dk_http = DockerCtlHTTPServer(
                ("127.0.0.1", 0),
                backend=sandbox_stub,
                ui_dir=ui_dir,
                user_id="u10001",
                dev=False,
                trusted_proxy=True,
                cgi_proxy_token="dk-cgi-token-secret-2026",
                require_account_header=True,
            )
            dt = threading.Thread(target=dk_http.serve_forever, daemon=True)
            dt.start()
            try:
                base_dk = f"http://127.0.0.1:{dk_http.server_address[1]}/plugin/10001/dockerctl"
                dk_hdr_get = {
                    "X-Xiaomi-Authenticated-User": "u10001",
                    "X-Xiaomi-Proxy-Token": "dk-cgi-token-secret-2026",
                }
                with urllib.request.urlopen(urllib.request.Request(f"{base_dk}/index.html", headers=dk_hdr_get), timeout=5) as r_dk_idx:
                    dk_html = r_dk_idx.read().decode("utf-8")
                    dk_cookie = r_dk_idx.headers.get("Set-Cookie", "").split(";", 1)[0]
                dk_csrf, dk_sess = dk_html.replace("<html>", "").replace("</html>", "").split()
                big_comment = "# a\n"
                large_yaml = (
                    "services:\n  app:\n    image: alpine:latest\n"
                    + (big_comment * 27000)
                )
                self.assertLess(len(large_yaml), 128 * 1024)
                envelope = json.dumps({"stackName": "bigyaml", "yaml": large_yaml}).encode("utf-8")
                self.assertGreater(len(envelope), 128 * 1024)
                self.assertLess(len(envelope), 256 * 1024)
                req_big = urllib.request.Request(
                    f"{base_dk}/api/compose/up",
                    data=envelope,
                    headers={
                        **dk_hdr_get,
                        "Cookie": dk_cookie,
                        "X-Dockerctl-Session": dk_sess,
                        "X-CSRF-Token": dk_csrf,
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req_big, timeout=5) as r_big:
                    self.assertEqual(r_big.status, 200)
                    self.assertTrue(json.loads(r_big.read().decode("utf-8"))["ok"])
            finally:
                dk_http.shutdown()
                dk_http.server_close()

            # 5. optional_native_access env fallback in dockerctl and webdav CLI
            missing_na = root / "missing-native-access.json"
            for mod, cls_name, runner in (
                (
                    dockerctl_service,
                    "DockerCtlHTTPServer",
                    lambda: dockerctl_service.run_dockerctl_cli(
                        [
                            "--host", "127.0.0.1", "--port", "0", "--unix-socket", "",
                            "--user-id", "u10001", "--ui-dir", str(ui_dir),
                            "--state-dir", str(root / "dk-cli-st"), "--compose-dir", str(root / "dk-cli-cmp"),
                            "--pool-mount", str(pool_mount),
                        ]
                    ),
                ),
                (
                    webdav_service,
                    "WebdavHTTPServer",
                    lambda: webdav_service.run_webdav_cli(
                        [
                            "--host", "127.0.0.1", "--port", "0", "--unix-socket", "",
                            "--user-id", "u10001", "--ui-dir", str(ui_dir),
                            "--state-dir", str(root / "wd-cli-st"),
                            "--pool-mount", str(pool_mount),
                        ]
                    ),
                ),
            ):
                captured_srv: list[Any] = []

                class _CaptureSrv(getattr(mod, cls_name)):
                    def serve_forever(self, poll_interval: float = 0.5) -> None:
                        captured_srv.append(self)
                        raise KeyboardInterrupt

                with (
                    mock.patch.dict("os.environ", {"NATIVE_ACCESS_FILE": str(missing_na)}, clear=False),
                    mock.patch.object(mod, cls_name, _CaptureSrv),
                ):
                    self.assertEqual(runner(), 0)
                self.assertEqual(len(captured_srv), 1)
                self.assertFalse(captured_srv[0].require_account_header)
                captured_srv[0].server_close()

            # 6. WebDAV username >128 rejection, delete destructive risk weight, lock-protected mkdir, and close() killing Popen
            fake_rclone = root / "fake_rclone_abort.py"
            fake_rclone.write_text(
                "import sys, time\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            real_popen = _sp.Popen
            spawned_procs: list[Any] = []

            def _sleep_popen(cmd, **kw):
                assert cmd[0] == "fake-rclone"
                p = real_popen([_sys.executable, str(fake_rclone)], **kw)
                spawned_procs.append(p)
                return p

            wd = WebdavBackend(
                state_dir=root / "wd-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                rclone_bin="fake-rclone",
                rclone_runner=_default_rclone_runner,
                auto_start_scheduler=False,
                stall_timeout_sec=30.0,
            )
            try:
                with self.assertRaises(SecurityBoundaryError) as ctx_user:
                    wd.upsert_connection(
                        name="TooLongUser",
                        url="https://93.184.216.34/dav",
                        username="u" * 129,
                        password="",
                    )
                self.assertEqual(ctx_user.exception.code, "INVALID_CREDENTIALS")

                conn_ok = wd.upsert_connection(
                    name="ValidNode",
                    url="https://93.184.216.34/dav",
                    username="alice",
                    password="",
                )
                task_run = wd.create_task(
                    name="AbortOnClose",
                    direction="upload",
                    connection_id=conn_ok["id"],
                    nas_path="/nas/pool0/u10001/data/AppData",
                    remote_path="/Remote",
                    schedule="manual",
                )

                wd_srv = WebdavHTTPServer(
                    ("127.0.0.1", 0),
                    backend=wd,
                    ui_dir=ui_dir,
                    user_id="u10001",
                    dev=False,
                    trusted_proxy=True,
                    cgi_proxy_token="wd-cgi-token-secret-2026",
                    require_account_header=True,
                )
                wt = threading.Thread(target=wd_srv.serve_forever, daemon=True)
                wt.start()
                try:
                    base_wd = f"http://127.0.0.1:{wd_srv.server_address[1]}/plugin/10001/webdav"
                    hdr_get = {
                        "X-Xiaomi-Authenticated-User": "u10001",
                        "X-Xiaomi-Proxy-Token": "wd-cgi-token-secret-2026",
                    }
                    with urllib.request.urlopen(urllib.request.Request(f"{base_wd}/index.html", headers=hdr_get), timeout=5) as r_idx:
                        html = r_idx.read().decode("utf-8")
                        cookie_val = r_idx.headers.get("Set-Cookie", "").split(";", 1)[0]
                    csrf_tok, sess_tok = html.replace("<html>", "").replace("</html>", "").split()
                    hdr_post = {
                        **hdr_get,
                        "Cookie": cookie_val,
                        "X-Webdav-Session": sess_tok,
                        "X-CSRF-Token": csrf_tok,
                        "Content-Type": "application/json",
                    }
                    task_del = wd.create_task(
                        name="ToDelete",
                        direction="upload",
                        connection_id=conn_ok["id"],
                        nas_path="/nas/pool0/u10001/data/AppData",
                        remote_path="/Remote",
                        schedule="manual",
                    )
                    req_del = urllib.request.Request(
                        f"{base_wd}/api/tasks/action",
                        data=json.dumps({"taskId": task_del["id"], "action": "delete"}).encode("utf-8"),
                        headers=hdr_post,
                        method="POST",
                    )
                    with urllib.request.urlopen(req_del, timeout=5) as r_del:
                        self.assertTrue(json.loads(r_del.read().decode("utf-8"))["ok"])

                    with mock.patch("hub.services.webdav_service.subprocess.Popen", side_effect=_sleep_popen):
                        res_start = wd.run_or_delete_task(task_id=task_run["id"], action="run_now")
                        self.assertTrue(res_start["accepted"])
                        deadline = time.monotonic() + 3.0
                        while not spawned_procs and time.monotonic() < deadline:
                            time.sleep(0.02)
                        self.assertEqual(len(spawned_procs), 1)
                        wd.close()
                        self.assertIsNotNone(spawned_procs[0].poll())
                        reloaded_tasks = {t["id"]: t for t in wd.get_status()["tasks"]}
                        self.assertEqual(reloaded_tasks[task_run["id"]]["status"], "queued")
                finally:
                    wd_srv.shutdown()
                    wd_srv.server_close()
            finally:
                wd.close()
            sandbox_stub.close()

    def test_round2_audit_dockerctl_and_webdav_hardening(self) -> None:
        import os
        import subprocess
        from unittest import mock
        from hub.security import DataPoolSandbox
        from hub.services import dockerctl_service as dk_mod
        from hub.services import webdav_service as wd_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            (data_root / "AppData").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount=pool_mount, owner_id="u10001", require_ready=True)

            # 1. DockerCtl logging driver & options audit
            safe_logging_yaml = (
                "services:\n"
                "  app:\n"
                "    image: nginx:1.25\n"
                "    ports:\n"
                "    - \"8080:80\"\n"
                "    restart: unless-stopped\n"
                "    logging:\n"
                "      driver: json-file\n"
                "      options:\n"
                "        max-size: \"10m\"\n"
                "        max-file: 3\n"
                "        compress: true\n"
            )
            rewritten = json.loads(dk_mod.audit_and_rewrite_compose_yaml(safe_logging_yaml, sandbox))
            self.assertEqual(rewritten["services"]["app"]["ports"], ["8080:80"])
            self.assertEqual(rewritten["services"]["app"]["restart"], "unless-stopped")
            self.assertEqual(rewritten["services"]["app"]["logging"]["driver"], "json-file")
            self.assertEqual(rewritten["services"]["app"]["logging"]["options"]["max-file"], "3")
            self.assertEqual(rewritten["services"]["app"]["logging"]["options"]["compress"], "true")

            for bad_log_yaml in (
                "services:\n  app:\n    image: nginx:1.25\n    logging:\n      driver: syslog\n      options:\n        syslog-address: tcp://127.0.0.1:9302\n",
                "services:\n  app:\n    image: nginx:1.25\n    logging:\n      driver: json-file\n      options:\n        tag: bad\n",
                "services:\n  app:\n    image: nginx:1.25\n    logging:\n      driver: none\n      options:\n        max-size: 10m\n",
            ):
                with self.assertRaises(SecurityBoundaryError):
                    dk_mod.audit_and_rewrite_compose_yaml(bad_log_yaml, sandbox)

            # 2. DockerCtl unescaped single quotes in YAML scalar rejected
            with self.assertRaises(SecurityBoundaryError) as ctx_sq:
                dk_mod.parse_compose_document("services:\n  app:\n    image: 'a' 'b'\n")
            self.assertEqual(ctx_sq.exception.code, "UNSUPPORTED_COMPOSE_SYNTAX")

            # 3. DockerCtl list_containers survives PULL_TIMEOUT on stats & inspect; library/ prefix & concurrent pull meta preserved
            pull_seen = {"flag": False}

            def mock_docker_runner(cmd: list[str], _timeout: float) -> tuple[int, str, str]:
                if cmd[1] == "ps":
                    return (
                        0,
                        json.dumps({"ID": "abc1234567890000", "Names": "web1", "Image": "library/nginx:1.25", "State": "running", "Status": "Up", "Ports": ""})
                        + "\n",
                        "",
                    )
                if cmd[1] == "stats":
                    raise SecurityBoundaryError("PULL_TIMEOUT", "stats timed out", 504)
                if cmd[1] == "inspect":
                    raise SecurityBoundaryError("PULL_TIMEOUT", "inspect timed out", 504)
                if cmd[1] == "images":
                    # Simulate concurrent pull_image finishing while `docker images` was executing
                    dk._pulled_at_map["redis:7"] = 1_900_000_000_000
                    pull_seen["flag"] = True
                    return (
                        0,
                        json.dumps({"ID": "sha256:1111222233334444", "Repository": "nginx", "Tag": "1.25", "Size": "180MB", "CreatedAt": "2026-11-01 00:00:00 +0000 UTC"})
                        + "\n",
                        "",
                    )
                return 0, "", ""

            dk = DockerCtlBackend(
                state_dir=root / "dk-r2-st",
                compose_dir=root / "dk-r2-cmp",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=mock_docker_runner,
                require_pool_ready=True,
            )
            dk._pulled_at_map["nginx:1.25"] = 1_850_000_000_000
            dk._pulled_at_map["stale-old:1.0"] = 1_700_000_000_000
            ctrs = dk.list_containers()
            self.assertEqual(len(ctrs), 1)
            self.assertEqual(ctrs[0]["restartPolicy"], "no")
            imgs = dk.list_images("pulled_desc", containers_snapshot=ctrs, prune_missing_meta=True)
            self.assertTrue(pull_seen["flag"])
            self.assertTrue(imgs[0]["inUse"])
            self.assertEqual(imgs[0]["pulledAtMs"], 1_850_000_000_000)
            self.assertNotIn("stale-old:1.0", dk._pulled_at_map)
            self.assertIn("redis:7", dk._pulled_at_map)
            dk.close()

            # 4. WebDAV _default_rclone_runner strips RCLONE_CONFIG* / RCLONE_WEBDAV_*, passes --config devnull, and catches TimeoutExpired on proc.wait
            captured_run: dict[str, Any] = {}

            class _DummyProc:
                stdout = None
                stderr = None
                returncode = 124

                def __init__(self, cmd: list[str], **kw: Any) -> None:
                    captured_run["cmd"] = list(cmd)
                    captured_run["env"] = dict(kw.get("env") or {})
                    self._polled = 0

                def poll(self) -> int | None:
                    return None if self._polled == 0 else 124

                def terminate(self) -> None:
                    pass

                def kill(self) -> None:
                    self._polled = 1

                def wait(self, timeout: float | None = None) -> int:
                    raise subprocess.TimeoutExpired(cmd="rclone", timeout=timeout or 5.0)

            with (
                mock.patch.dict(
                    "os.environ",
                    {
                        "RCLONE_CONFIG": "/etc/secret/rclone.conf",
                        "RCLONE_CONFIG_REMOTE_PASS": "leaked",
                        "RCLONE_WEBDAV_USER": "leaked-user",
                    },
                    clear=False,
                ),
                mock.patch("hub.services.webdav_service.subprocess.Popen", side_effect=lambda cmd, **kw: _DummyProc(cmd, **kw)),
            ):
                active_set: set[Any] = set()
                active_lock = threading.Lock()
                rc_hang, _, err_hang = wd_mod._default_rclone_runner(
                    "rclone",
                    ["copy", "src", "remote:dst"],
                    dav_url="https://93.184.216.34/dav",
                    username="",
                    password="",
                    timeout_sec=0.05,
                    active_procs=active_set,
                    active_procs_lock=active_lock,
                )
            self.assertEqual(rc_hang, 124)
            self.assertIn("stalled without progress", err_hang)
            self.assertEqual(active_set, set())
            self.assertEqual(captured_run["cmd"][1:3], ["--config", os.devnull])
            self.assertEqual(captured_run["env"].get("RCLONE_CONFIG"), os.devnull)
            self.assertNotIn("RCLONE_CONFIG_REMOTE_PASS", captured_run["env"])
            self.assertNotIn("RCLONE_WEBDAV_USER", captured_run["env"])

            # 5. WebDAV transient DATA_POOL_NOT_READY on 24h scheduled task uses bounded <=60s retry instead of 86400s
            mounted_flag = [True]
            now_t = [1_800_000_000.0]
            wd2 = WebdavBackend(
                state_dir=root / "wd-r2-st",
                pool_mount=pool_mount,
                owner_id="u10001",
                rclone_runner=lambda *_a, **_kw: (0, "", ""),
                wall_clock=lambda: now_t[0],
                require_pool_ready=True,
                require_pool_mount=True,
                mount_checker=lambda _p: mounted_flag[0],
                auto_start_scheduler=False,
            )
            try:
                with mock.patch("hub.services.webdav_service.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
                    conn2 = wd2.upsert_connection(name="DAV24", url="https://93.184.216.34/dav", username="u", password="p")
                    t24 = wd2.create_task(
                        name="24h池恢复重试",
                        direction="upload",
                        connection_id=conn2["id"],
                        nas_path="/nas/pool0/u10001/data/AppData",
                        remote_path="/AppData",
                        schedule="24h",
                    )
                    mounted_flag[0] = False
                    now_t[0] += 86405.0
                    prep = wd2._prepare_task_run(t24["id"], raise_on_error=False, scheduled=True)
                    self.assertIsNone(prep)
                    t24_view = next(t for t in wd2.get_status()["tasks"] if t["id"] == t24["id"])
                    self.assertEqual(t24_view["status"], "queued")
                    self.assertEqual(t24_view["nextRunAt"], int(now_t[0]) + 60)

                # _start_task_async calls worker.start() while holding self._lock (closed cleanly via close())
                mounted_flag[0] = True
                start_locks: list[bool] = []
                real_start = threading.Thread.start

                def spy_start(th_self: threading.Thread) -> None:
                    if th_self.name.startswith("webdav-task-"):
                        start_locks.append(wd2._lock._is_owned())  # type: ignore[attr-defined]
                    real_start(th_self)

                with (
                    mock.patch("hub.services.webdav_service.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]),
                    mock.patch.object(threading.Thread, "start", spy_start),
                ):
                    wd2.run_or_delete_task(task_id=t24["id"], action="run_now")
                self.assertEqual(start_locks, [True])
            finally:
                wd2.close()

            # 6. CLI deferred PLUG_PORT / PORT & whitespace UNIX_SOCKET for dockerctl and webdav
            ui_dir = root / "r2-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html></html>", encoding="utf-8")
            with (
                mock.patch.dict("os.environ", {"PORT": "bad", "PLUG_PORT": "bad", "UNIX_SOCKET": "   "}, clear=False),
                mock.patch("os.path.ismount", return_value=True),
                mock.patch("socketserver.TCPServer.serve_forever", side_effect=KeyboardInterrupt),
            ):
                self.assertEqual(
                    dk_mod.run_dockerctl_cli([
                        "--host", "127.0.0.1", "--port", "0", "--user-id", "u10001",
                        "--state-dir", str(root / "dk-cli-st"), "--compose-dir", str(root / "dk-cli-cmp"),
                        "--ui-dir", str(ui_dir), "--pool-mount", str(pool_mount),
                    ]),
                    0,
                )
                self.assertEqual(
                    wd_mod.run_webdav_cli([
                        "--host", "127.0.0.1", "--port", "0", "--user-id", "u10001",
                        "--state-dir", str(root / "wd-cli-st"),
                        "--ui-dir", str(ui_dir), "--pool-mount", str(pool_mount),
                    ]),
                    0,
                )

    def test_dockerctl_survives_command_timeout_and_webdav_rclone_shutdown_lock(self) -> None:
        from hub.security import SecurityBoundaryError
        from hub.services import dockerctl_service as dk_mod
        from hub.services import webdav_service as wd_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)

            def cmd_runner(cmd: list[str], _timeout: float) -> tuple[int, str, str]:
                if cmd[1] == "ps":
                    return (
                        0,
                        json.dumps({"ID": "abc123456789", "Names": "app1", "Image": "nginx:1.25", "State": "running", "Status": "Up", "Ports": ""}) + "\n",
                        "",
                    )
                if cmd[1] in ("stats", "inspect"):
                    raise SecurityBoundaryError("COMMAND_TIMEOUT", "command timed out", 504)
                return 0, "", ""

            dk = dk_mod.DockerCtlBackend(
                state_dir=root / "dk-cmd-st",
                compose_dir=root / "dk-cmd-cmp",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=cmd_runner,
                require_pool_ready=True,
            )
            try:
                ctrs = dk.list_containers()
                self.assertEqual(len(ctrs), 1)
                self.assertEqual(ctrs[0]["restartPolicy"], "no")
            finally:
                dk.close()

            # WebDAV _default_rclone_runner checks stop_event under active_procs_lock before Popen
            stop_ev = threading.Event()
            active_set: set[Any] = set()
            active_lock = threading.Lock()
            stop_ev.set()
            with mock.patch("hub.services.webdav_service.subprocess.Popen") as popen_spy:
                rc, _, err = wd_mod._default_rclone_runner(
                    "rclone",
                    ["copy", "src", "remote:dst"],
                    dav_url="https://93.184.216.34/dav",
                    username="",
                    password="",
                    timeout_sec=1.0,
                    stop_event=stop_ev,
                    active_procs=active_set,
                    active_procs_lock=active_lock,
                )
            self.assertEqual(rc, 130)
            self.assertIn("aborted", err)
            popen_spy.assert_not_called()
            self.assertEqual(active_set, set())

            # When stop_event triggers process termination before poll loop enters, rc still normalizes to 130
            stop_ev2 = threading.Event()
            active_set2: set[Any] = set()

            class _KilledBeforePollProc:
                stdout = None
                stderr = None
                returncode = -15

                def poll(self) -> int:
                    stop_ev2.set()
                    return self.returncode

            with mock.patch("hub.services.webdav_service.subprocess.Popen", return_value=_KilledBeforePollProc()):
                rc2, _, err2 = wd_mod._default_rclone_runner(
                    "rclone",
                    ["copy", "src", "remote:dst"],
                    dav_url="https://93.184.216.34/dav",
                    username="",
                    password="",
                    timeout_sec=1.0,
                    stop_event=stop_ev2,
                    active_procs=active_set2,
                    active_procs_lock=active_lock,
                )
            self.assertEqual(rc2, 130)
            self.assertIn("aborted", err2)
            self.assertEqual(active_set2, set())

    def test_round1_audit_webdav_idna_backslash_and_dockerctl_thread_start_cleanup(self) -> None:
        from unittest import mock
        from hub.security import SecurityBoundaryError
        from hub.services import dockerctl_service as dk_mod
        from hub.services import webdav_service as wd_mod

        # 1. WebDAV rejects backslashes & malformed IDN labels, normalizes IDNA origin
        with self.assertRaises(SecurityBoundaryError):
            wd_mod.validate_remote_webdav_url("https://93.184.216.34\\@127.0.0.1/dav")
        self.assertEqual(
            wd_mod._webdav_origin_id("https://xn--bcher-kva.example/dav"),
            "https://xn--bcher-kva.example:443",
        )

        # 2. DockerCtl _run_tracked_operation discards thread from _op_threads if th.start() raises
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            dk = dk_mod.DockerCtlBackend(
                state_dir=root / "dk-start-st",
                compose_dir=root / "dk-start-cmp",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=lambda _c, _t: (0, "", ""),
                require_pool_ready=True,
            )
            try:
                with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("thread cap reached")):
                    with self.assertRaises(RuntimeError):
                        dk._run_tracked_operation(
                            kind="pull",
                            target="nginx:1.25",
                            wait_timeout_sec=1.0,
                            runner_fn=lambda _op: {"ok": True},
                        )
                self.assertEqual(dk._op_threads, set())
                ops = dk.list_operations()
                self.assertEqual(len(ops), 1)
                self.assertEqual(ops[0]["operationStatus"], "failed")
            finally:
                dk.close()

    def test_round3_webdav_data_root_rollback_and_cli_shutdown_order(self) -> None:
        import os
        import socket
        from hub.services import dockerctl_service as dk_mod
        from hub.services import webdav_service as wd_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Fresh pool_mount without u10001/data yet: WebDAV download rollback stops at data_root
            fresh_pool = root / "fresh-pool0"
            fresh_pool.mkdir()
            wd = wd_mod.WebdavBackend(
                state_dir=root / "wd-r3-st",
                pool_mount=fresh_pool,
                owner_id="u10001",
                auto_start_scheduler=False,
            )
            try:
                with mock.patch(
                    "hub.services.webdav_service.socket.getaddrinfo",
                    return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
                ):
                    conn = wd.upsert_connection(
                        name="Vault",
                        url="https://93.184.216.34/dav",
                        username="alice",
                        password="pw",
                    )
                    with mock.patch.object(wd, "_persist_locked", side_effect=OSError("disk full")):
                        with self.assertRaises(OSError):
                            wd.create_task(
                                name="FreshPoolRollback",
                                direction="download",
                                connection_id=conn["id"],
                                nas_path="/nas/pool0/u10001/data/LeafDir/Sub",
                                remote_path="/Remote",
                                schedule="manual",
                            )
                self.assertTrue((fresh_pool / "u10001" / "data").is_dir())
                self.assertFalse((fresh_pool / "u10001" / "data" / "LeafDir").exists())
            finally:
                wd.close()

            # 2. run_webdav_cli & run_dockerctl_cli close HTTP servers BEFORE backend.close()
            #    and still call backend.close() when HTTP server construction raises
            ui_dir = root / "cli-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html></html>", encoding="utf-8")
            pool_ok = root / "cli-pool0"
            (pool_ok / "u10001" / "data").mkdir(parents=True)

            for mod, srv_attr, cli_runner, extra_args in (
                (
                    wd_mod,
                    "WebdavHTTPServer",
                    wd_mod.run_webdav_cli,
                    ["--state-dir", str(root / "wd-cli-r3")],
                ),
                (
                    dk_mod,
                    "DockerCtlHTTPServer",
                    dk_mod.run_dockerctl_cli,
                    ["--state-dir", str(root / "dk-cli-r3"), "--compose-dir", str(root / "dk-cmp-r3")],
                ),
            ):
                events: list[str] = []
                backend_cls_name = "WebdavBackend" if mod is wd_mod else "DockerCtlBackend"
                real_backend_cls = getattr(mod, backend_cls_name)

                class _OrderBackend(real_backend_cls):  # type: ignore[valid-type, misc]
                    def close(self) -> None:
                        events.append("backend.close")
                        super().close()

                class _OrderSrv:
                    def __init__(self, _addr: Any, *, backend: Any, health_only: bool = False, **_kw: Any) -> None:
                        self.backend = backend
                        self.health_only = health_only
                        events.append("health.init" if health_only else "srv.init")

                    def serve_forever(self) -> None:
                        events.append("health.serve" if self.health_only else "srv.serve")

                    def shutdown(self) -> None:
                        events.append("health.shutdown" if self.health_only else "srv.shutdown")

                    def server_close(self) -> None:
                        events.append("health.close" if self.health_only else "srv.close")
                        if not self.health_only:
                            self.backend.close()

                # 2a. Dev TCP mode
                events.clear()
                with (
                    mock.patch.object(mod, backend_cls_name, _OrderBackend),
                    mock.patch.object(mod, srv_attr, _OrderSrv),
                ):
                    rc = cli_runner([
                        "--host", "127.0.0.1", "--port", "0", "--dev", "--user-id", "u10001",
                        "--ui-dir", str(ui_dir), "--pool-mount", str(pool_ok), *extra_args,
                    ])
                self.assertEqual(rc, 0)
                self.assertLess(events.index("srv.close"), events.index("backend.close"))

                # 2b. Production Unix-socket + health_srv mode (when AF_UNIX is available)
                if hasattr(socket, "AF_UNIX"):
                    events.clear()
                    with (
                        mock.patch.dict("os.environ", {"NATIVE_ACCESS_FILE": str(root / "missing-na.json")}, clear=False),
                        mock.patch("os.path.ismount", return_value=True),
                        mock.patch.object(mod, backend_cls_name, _OrderBackend),
                        mock.patch.object(mod, srv_attr, _OrderSrv),
                    ):
                        rc_u = cli_runner([
                            "--host", "127.0.0.1", "--port", "0",
                            "--unix-socket", str(root / f"{srv_attr}.sock"),
                            "--user-id", "u10001", "--ui-dir", str(ui_dir), "--pool-mount", str(pool_ok), *extra_args,
                        ])
                    self.assertEqual(rc_u, 0)
                    self.assertLess(events.index("srv.close"), events.index("health.close"))
                    self.assertLess(events.index("health.shutdown"), events.index("health.close"))
                    self.assertLess(events.index("srv.close"), events.index("backend.close"))

                # 2c. Server bind failure still closes backend cleanly
                events.clear()

                class _FailSrv:
                    def __init__(self, *_a: Any, **_kw: Any) -> None:
                        raise OSError("bind failed")

                with (
                    mock.patch.object(mod, backend_cls_name, _OrderBackend),
                    mock.patch.object(mod, srv_attr, _FailSrv),
                ):
                    with self.assertRaises(OSError):
                        cli_runner([
                            "--host", "127.0.0.1", "--port", "0", "--dev", "--user-id", "u10001",
                            "--ui-dir", str(ui_dir), "--pool-mount", str(pool_ok), *extra_args,
                        ])
                self.assertEqual(events, ["backend.close"])


    def test_gemini_r2_ssrf_ipv4_translated_nat64_and_compose_dollar_escape(self) -> None:
        from hub.security import DataPoolSandbox
        from hub.services.cloudsync_service import _validate_provider_transfer_url, CloudProviderError
        from hub.services.dockerctl_service import audit_and_rewrite_compose_yaml
        from hub.services.download_service import validate_download_source_uri
        from hub.services.webdav_service import validate_remote_webdav_url

        # 1. WebDAV SSRF: block RFC 2765 IPv4-translated (::ffff:0:0:0/96) and ambiguous RFC 8215 NAT64 (64:ff9b:1::/48)
        for bad_url in (
            "https://[::ffff:0:127.0.0.1]/dav",
            "https://[::ffff:0:169.254.169.254]/latest/meta-data/",
            "http://[::ffff:0:0.1.2.3]/dav",
            "https://[64:ff9b:1:7f00:0:100:808:808]/dav",
            "https://[64:ff9b:1:a9fe:a9:fe00:808:808]/dav",
            "https://[64:ff9b:1:7f00:0::]/dav",
            "https://[64:ff9b:1:7f:0:1:808:808]/dav",
            "https://[64:ff9b:1:a9:fe:a9fe:808:808]/dav",
            "https://[64:ff9b:1:0:7f:0:108:808]/dav",
            "https://[64:ff9b:1:0:a9:fea9:fe08:808]/dav",
            "https://[64:ff9b:1::102:300:0]/dav",
            "https://[64:ff9b:1:7f01:0:0:808:808]/dav",
            "https://[64:ff9b:1:a9fe:0:0:808:808]/dav",
            "https://[64:ff9b:1:007f:0:0:808:808]/dav",
            "https://[64:ff9b:1::108:808]/dav",
            "http://[64:ff9b:1::192.168.1.50]/dav",
            "http://[64:ff9b:1:cafe::192.168.1.50]/dav",
        ):
            with self.assertRaises(SecurityBoundaryError, msg=bad_url):
                validate_remote_webdav_url(bad_url, resolve_dns=False)
            with self.assertRaises(SecurityBoundaryError, msg=f"dl:{bad_url}"):
                validate_download_source_uri(bad_url, resolve_dns=False)
            with self.assertRaises(CloudProviderError, msg=f"cs:{bad_url}"):
                _validate_provider_transfer_url(bad_url, resolve_dns=False)

        # Legitimate LAN IPv4 / IPv6 ULA addresses remain permitted for WebDAV
        for ok_url in (
            "http://192.168.31.200:5005/dav",
            "http://[fd12:3456:789a::50]/dav",
        ):
            self.assertEqual(validate_remote_webdav_url(ok_url, resolve_dns=False), ok_url)

        # 2. Docker Compose $$ differential-parsing bypass on bind mounts & volume driver_opts.device
        with tempfile.TemporaryDirectory() as td:
            pool = Path(td) / "pool0"
            data_root = pool / "u10001" / "data"
            data_root.mkdir(parents=True)
            (data_root / "escape$link").symlink_to("/etc")
            sb = DataPoolSandbox(pool_mount=pool, owner_id="u10001", require_ready=True)

            short_escape = """
services:
  app:
    image: nginx:alpine
    volumes:
      - "/nas/pool0/u10001/data/escape$$link:/host_etc:rw"
"""
            with self.assertRaises(SecurityBoundaryError) as ctx1:
                audit_and_rewrite_compose_yaml(short_escape, sb, stack_name="s1", create_host_dirs=True)
            self.assertEqual(ctx1.exception.code, "SYSTEM_MOUNT_DENIED")
            self.assertFalse((data_root / "escape$$link").exists())

            long_escape = """
services:
  app:
    image: nginx:alpine
    volumes:
      - type: bind
        source: "/nas/pool0/u10001/data/escape$$link"
        target: /host_etc
"""
            with self.assertRaises(SecurityBoundaryError) as ctx2:
                audit_and_rewrite_compose_yaml(long_escape, sb, stack_name="s2", create_host_dirs=True)
            self.assertEqual(ctx2.exception.code, "SYSTEM_MOUNT_DENIED")

            drv_escape = """
services:
  app:
    image: nginx:alpine
    volumes:
      - myvol:/host_etc
volumes:
  myvol:
    driver: local
    driver_opts:
      type: none
      o: bind
      device: "/nas/pool0/u10001/data/escape$$link"
"""
            with self.assertRaises(SecurityBoundaryError) as ctx3:
                audit_and_rewrite_compose_yaml(drv_escape, sb, stack_name="s3", create_host_dirs=True)
            self.assertEqual(ctx3.exception.code, "SYSTEM_MOUNT_DENIED")

            # Legitimate literal-$ directory is validated/created as single-$ and emitted as $$ for Compose
            legit_yaml = """
services:
  app:
    image: nginx:alpine
    volumes:
      - "/nas/pool0/u10001/data/budget$$2026:/data:ro"
"""
            out_json = json.loads(
                audit_and_rewrite_compose_yaml(legit_yaml, sb, stack_name="s4", create_host_dirs=True)
            )
            self.assertTrue((data_root / "budget$2026").is_dir())
            self.assertFalse((data_root / "budget$$2026").exists())
            self.assertTrue(out_json["services"]["app"]["volumes"][0].endswith("/budget$$2026:/data:ro"))


    def test_compose_environment_blocks_host_env_inheritance_and_sanitizes_subprocess_env(self) -> None:
        from hub.security import DataPoolSandbox
        from hub.services.dockerctl_service import (
            _sanitized_docker_subprocess_env,
            audit_and_rewrite_compose_yaml,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            sb = DataPoolSandbox(pool, owner_id="u10001", require_mount=False)

            # 1. Valueless list entry inherits host env in Docker Compose -> must be denied
            valueless_list_yaml = """
services:
  app:
    image: nginx:alpine
    environment:
      - GATEWAY_PROXY_TOKEN
"""
            with self.assertRaises(SecurityBoundaryError) as ctx1:
                audit_and_rewrite_compose_yaml(valueless_list_yaml, sb, stack_name="env1", create_host_dirs=False)
            self.assertEqual(ctx1.exception.code, "COMPOSE_INTERPOLATION_DENIED")

            # 2. Mapping entry with null value inherits host env in Docker Compose -> must be denied
            null_map_yaml = """
services:
  app:
    image: nginx:alpine
    environment:
      GATEWAY_PROXY_TOKEN: null
      TZ: Asia/Shanghai
"""
            with self.assertRaises(SecurityBoundaryError) as ctx2:
                audit_and_rewrite_compose_yaml(null_map_yaml, sb, stack_name="env2", create_host_dirs=False)
            self.assertEqual(ctx2.exception.code, "COMPOSE_INTERPOLATION_DENIED")

            # 3. YAML implicit empty mapping value (parsed as None) -> must also be denied
            empty_map_yaml = """
services:
  app:
    image: nginx:alpine
    environment:
      HUB_SESSION_SECRET:
"""
            with self.assertRaises(SecurityBoundaryError) as ctx3:
                audit_and_rewrite_compose_yaml(empty_map_yaml, sb, stack_name="env3", create_host_dirs=False)
            self.assertEqual(ctx3.exception.code, "COMPOSE_INTERPOLATION_DENIED")

            # 4. Malformed key name or non-scalar value -> INVALID_COMPOSE_YAML
            bad_key_yaml = """
services:
  app:
    image: nginx:alpine
    environment:
      - "1BAD_KEY=value"
"""
            with self.assertRaises(SecurityBoundaryError) as ctx4:
                audit_and_rewrite_compose_yaml(bad_key_yaml, sb, stack_name="env4", create_host_dirs=False)
            self.assertEqual(ctx4.exception.code, "INVALID_COMPOSE_YAML")

            # 5. Explicit literal values (including empty string, int, bool, escaped $$) are allowed
            valid_list_yaml = """
services:
  app:
    image: nginx:alpine
    environment:
      - TZ=Asia/Shanghai
      - EMPTY_VAL=
      - PRICE=$$100
"""
            out_list = json.loads(
                audit_and_rewrite_compose_yaml(valid_list_yaml, sb, stack_name="env5", create_host_dirs=False)
            )
            self.assertEqual(
                out_list["services"]["app"]["environment"],
                ["TZ=Asia/Shanghai", "EMPTY_VAL=", "PRICE=$$100"],
            )

            valid_map_yaml = """
services:
  app:
    image: nginx:alpine
    environment:
      TZ: Asia/Shanghai
      EMPTY_VAL: ""
      WORKERS: 4
      DEBUG: false
"""
            out_map = json.loads(
                audit_and_rewrite_compose_yaml(valid_map_yaml, sb, stack_name="env6", create_host_dirs=False)
            )
            self.assertEqual(
                out_map["services"]["app"]["environment"],
                {"TZ": "Asia/Shanghai", "EMPTY_VAL": "", "WORKERS": 4, "DEBUG": False},
            )

            # 6. Defense-in-depth: subprocess env scrubber strips secret/token/auth variables
            scrubbed = _sanitized_docker_subprocess_env(
                {
                    "PATH": "/usr/bin:/bin",
                    "HOME": "/root",
                    "DOCKER_HOST": "unix:///var/run/docker.sock",
                    "GATEWAY_PROXY_TOKEN": "super-secret-token",
                    "HUB_SESSION_SECRET": "session-secret",
                    "WEBDAV_PASSWORD": "pw",
                    "MY_API_KEY": "key",
                    "COOKIE_JAR": "sid=1",
                    "DOCKER_AUTH_CONFIG": "{}",
                }
            )
            self.assertEqual(scrubbed["PATH"], "/usr/bin:/bin")
            self.assertEqual(scrubbed["DOCKER_HOST"], "unix:///var/run/docker.sock")
            for forbidden in (
                "GATEWAY_PROXY_TOKEN",
                "HUB_SESSION_SECRET",
                "WEBDAV_PASSWORD",
                "MY_API_KEY",
                "COOKIE_JAR",
                "DOCKER_AUTH_CONFIG",
            ):
                self.assertNotIn(forbidden, scrubbed)



    def test_hw03_compose_engine_detection_managed_install_ssrf_elf_and_uninstall(self) -> None:
        from http import HTTPStatus
        import hashlib
        import os
        import socket
        from hub.services.dockerctl_service import (
            DEFAULT_COMPOSE_ARM64_SHA256,
            DEFAULT_COMPOSE_ARM64_URL,
            DEFAULT_COMPOSE_VERSION,
            TRUSTED_COMPOSE_ARM64_SHA256S,
            normalize_optional_sha256,
            validate_compose_download_url,
            verify_elf64_aarch64_binary,
        )

        self.assertEqual(TRUSTED_COMPOSE_ARM64_SHA256S, frozenset({DEFAULT_COMPOSE_ARM64_SHA256}))

        def make_elf(ei_class: int = 2, ei_data: int = 1, e_machine: int = 183) -> bytes:
            hdr = bytearray(64)
            hdr[0:4] = b"\x7fELF"
            hdr[4] = ei_class
            hdr[5] = ei_data
            hdr[18:20] = int(e_machine).to_bytes(2, "little" if ei_data == 1 else "big")
            return bytes(hdr)

        valid_arm64_elf = make_elf(2, 1, 183)
        valid_arm64_sha = hashlib.sha256(valid_arm64_elf).hexdigest()
        x86_64_elf = make_elf(2, 1, 62)

        for bad_url in (
            "",
            "http://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-aarch64",
            "file:///etc/passwd",
            "https://user:pass@github.com/file",
            "https://localhost/docker-compose",
            "https://127.0.0.1/docker-compose",
            "https://169.254.169.254/latest/meta-data",
            "https://10.0.0.5/docker-compose",
            "https://[::ffff:127.0.0.1]/docker-compose",
            "https://nas.local/docker-compose",
        ):
            with self.assertRaises(SecurityBoundaryError):
                validate_compose_download_url(bad_url, resolve_dns=False)

        def fake_private_dns(host: str, port: int, *_args: Any) -> list[Any]:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.50", port))]

        with self.assertRaises(SecurityBoundaryError) as ctx_dns:
            validate_compose_download_url(
                "https://mirror.example.com/docker-compose",
                resolve_dns=True,
                dns_resolver=fake_private_dns,
            )
        self.assertEqual(ctx_dns.exception.code, "SSRF_DOWNLOAD_DENIED")

        def fake_public_dns(host: str, port: int, *_args: Any) -> list[Any]:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("140.82.112.4", port))]

        clean_u, host, port, req_path, pinned = validate_compose_download_url(
            DEFAULT_COMPOSE_ARM64_URL,
            resolve_dns=True,
            dns_resolver=fake_public_dns,
        )
        self.assertEqual(clean_u, DEFAULT_COMPOSE_ARM64_URL)
        self.assertEqual(host, "github.com")
        self.assertEqual(port, 443)
        self.assertTrue(req_path.startswith("/docker/compose/releases/download/v2.40.3/"))
        self.assertEqual(len(pinned), 1)

        self.assertEqual(
            normalize_optional_sha256(f"sha256:{DEFAULT_COMPOSE_ARM64_SHA256.upper()}"),
            DEFAULT_COMPOSE_ARM64_SHA256,
        )
        self.assertIsNone(normalize_optional_sha256("   "))
        with self.assertRaises(SecurityBoundaryError) as ctx_sha:
            normalize_optional_sha256("not-a-valid-sha256")
        self.assertEqual(ctx_sha.exception.code, "INVALID_SHA256")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data" / "app").mkdir(parents=True)
            compose_bin_dir = root / "plugin-dockerctl-bin"
            compose_dir = root / "dk-compose"

            native_plugin_path: list[str | None] = [None]
            native_available = [False]
            external_bin_path: list[str | None] = [None]
            smoke_rc = [0]
            recorded_cmds: list[list[str]] = []
            download_calls = [0]
            download_payload: list[tuple[bytes, str | None]] = [(valid_arm64_elf, None)]

            def fake_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                recorded_cmds.append(list(argv))
                if argv[:3] == ["/data/docker/docker", "compose", "version"]:
                    if native_available[0]:
                        return 0, "Docker Compose version v2.29.7\n", ""
                    return 125, "", "docker: 'compose' is not a docker command.\n"
                if len(argv) == 2 and argv[1] == "version":
                    if smoke_rc[0] != 0:
                        return smoke_rc[0], "", "exec format error"
                    return 0, f"Docker Compose version {DEFAULT_COMPOSE_VERSION}\n", ""
                if argv[1:2] == ["ps"] or argv[1:2] == ["stats"] or argv[1:2] == ["images"]:
                    return 0, "", ""
                if len(argv) >= 2 and argv[1] == "volume":
                    return 1, "", "no such volume"
                return 0, "ok\n", ""

            def fake_downloader(url: str, dest_tmp: Path, max_bytes: int) -> tuple[str, int, str]:
                download_calls[0] += 1
                self.assertEqual(dest_tmp.parent.resolve(), compose_bin_dir.resolve())
                payload, override_sha = download_payload[0]
                self.assertLessEqual(len(payload), max_bytes)
                dest_tmp.write_bytes(payload)
                actual_sha = override_sha or hashlib.sha256(payload).hexdigest()
                return actual_sha, len(payload), url

            default_dk = DockerCtlBackend(
                state_dir=root / "dk-default-state",
                compose_dir=compose_dir,
                compose_bin_dir=compose_bin_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=fake_runner,
            )
            self.assertEqual(default_dk._trusted_compose_sha256s, TRUSTED_COMPOSE_ARM64_SHA256S)

            dk = DockerCtlBackend(
                state_dir=root / "dk-state",
                compose_dir=compose_dir,
                compose_bin_dir=compose_bin_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=fake_runner,
                external_compose_which=lambda: external_bin_path[0],
                compose_downloader=fake_downloader,
                http_long_op_wait_sec=5.0,
                trusted_compose_sha256s={valid_arm64_sha},
                native_compose_plugin_finder=lambda: native_plugin_path[0],
                trusted_host_compose_verifier=lambda p, _dirs, **_kw: p == "/usr/bin/docker-compose",
            )

            eng = dk.detect_compose_engine()
            self.assertFalse(eng["available"])
            self.assertEqual(eng["source"], "missing")
            self.assertFalse(eng["managedInstalled"])
            self.assertFalse(eng["managedTrusted"])
            self.assertEqual(eng["managedUntrustedReason"], "")
            self.assertEqual(eng["defaultRelease"]["version"], DEFAULT_COMPOSE_VERSION)
            self.assertEqual(eng["defaultRelease"]["sha256"], DEFAULT_COMPOSE_ARM64_SHA256)
            # Without a trusted native plugin on host, `docker compose version` MUST NOT be executed
            self.assertEqual(recorded_cmds, [])

            valid_yaml = (
                "services:\n"
                "  app:\n"
                "    image: alpine:3.20\n"
                "    volumes:\n"
                "      - /nas/pool0/u10001/data/app:/app:ro\n"
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_miss:
                dk.deploy_compose_stack(stack_name="demo-stack", yaml_text=valid_yaml)
            self.assertEqual(ctx_miss.exception.code, "COMPOSE_ENGINE_MISSING")
            self.assertEqual(ctx_miss.exception.status, int(HTTPStatus.CONFLICT))

            with self.assertRaises(SecurityBoundaryError) as ctx_uninst:
                dk.uninstall_compose_engine()
            self.assertEqual(ctx_uninst.exception.code, "COMPOSE_ENGINE_NOT_MANAGED")

            # Official install with mismatched binary bytes is rejected before ELF/smoke/install
            download_payload[0] = (x86_64_elf, None)
            with self.assertRaises(SecurityBoundaryError) as ctx_bad_sha:
                dk.install_compose_engine(source_mode="official")
            self.assertEqual(ctx_bad_sha.exception.code, "COMPOSE_SHA256_MISMATCH")
            self.assertEqual(list(compose_bin_dir.glob(".docker-compose.download.*")), [])
            self.assertFalse((compose_bin_dir / "docker-compose").exists())
            self.assertEqual(recorded_cmds, [])

            # Downloader returning a spoofed digest for mismatched disk bytes is also rejected before ELF/smoke
            download_payload[0] = (x86_64_elf, valid_arm64_sha)
            with self.assertRaises(SecurityBoundaryError) as ctx_spoof_sha:
                dk.install_compose_engine(source_mode="official")
            self.assertEqual(ctx_spoof_sha.exception.code, "COMPOSE_SHA256_MISMATCH")
            self.assertEqual(recorded_cmds, [])

            # Custom HTTPS mirror with non-pinned sha256 MUST fail BEFORE any download happens
            x86_sha = hashlib.sha256(x86_64_elf).hexdigest()
            calls_before = download_calls[0]
            with self.assertRaises(SecurityBoundaryError) as ctx_untrusted_sha:
                dk.install_compose_engine(
                    source_mode="custom",
                    custom_url="https://releases.example.com/compose-x86_64",
                    expected_sha256=x86_sha,
                )
            self.assertEqual(ctx_untrusted_sha.exception.code, "COMPOSE_UNTRUSTED_DIGEST")
            self.assertEqual(ctx_untrusted_sha.exception.status, int(HTTPStatus.FORBIDDEN))
            self.assertEqual(download_calls[0], calls_before)
            with self.assertRaises(SecurityBoundaryError) as ctx_untrusted_op:
                dk.start_compose_engine_install_operation(
                    source_mode="custom",
                    custom_url="https://releases.example.com/compose-x86_64",
                    expected_sha256=x86_sha,
                    wait_timeout_sec=1.0,
                )
            self.assertEqual(ctx_untrusted_op.exception.code, "COMPOSE_UNTRUSTED_DIGEST")
            self.assertEqual(download_calls[0], calls_before)

            # Custom HTTPS mirror with omitted expected_sha256 still enforces pinned digest BEFORE ELF/smoke
            download_payload[0] = (x86_64_elf, None)
            with self.assertRaises(SecurityBoundaryError) as ctx_custom_mismatch:
                dk.install_compose_engine(
                    source_mode="custom",
                    custom_url="https://releases.example.com/compose-x86_64",
                )
            self.assertEqual(ctx_custom_mismatch.exception.code, "COMPOSE_SHA256_MISMATCH")
            self.assertEqual(list(compose_bin_dir.glob(".docker-compose.download.*")), [])
            self.assertEqual(recorded_cmds, [])

            # Architecture gate rejects x86_64 ELF even if digest were trusted
            dk_arch = DockerCtlBackend(
                state_dir=root / "dk-arch-state",
                compose_dir=compose_dir,
                compose_bin_dir=compose_bin_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=fake_runner,
                compose_downloader=fake_downloader,
                trusted_compose_sha256s={x86_sha},
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_arch:
                dk_arch.install_compose_engine(
                    source_mode="custom",
                    custom_url="https://releases.example.com/compose-x86_64",
                    expected_sha256=x86_sha,
                )
            self.assertEqual(ctx_arch.exception.code, "COMPOSE_BINARY_INVALID_ARCH")
            self.assertEqual(list(compose_bin_dir.glob(".docker-compose.download.*")), [])

            bad_file = root / "not-elf.bin"
            bad_file.write_bytes(b"#!/bin/sh\necho hi\n")
            with self.assertRaises(SecurityBoundaryError) as ctx_non_elf:
                verify_elf64_aarch64_binary(bad_file)
            self.assertEqual(ctx_non_elf.exception.code, "COMPOSE_BINARY_INVALID_ARCH")

            download_payload[0] = (valid_arm64_elf, None)
            smoke_rc[0] = 126
            with self.assertRaises(SecurityBoundaryError) as ctx_smoke:
                dk.install_compose_engine(source_mode="official")
            self.assertEqual(ctx_smoke.exception.code, "COMPOSE_ENGINE_SMOKE_FAILED")
            self.assertFalse((compose_bin_dir / "docker-compose").exists())
            self.assertEqual(list(compose_bin_dir.glob(".docker-compose.download.*")), [])

            smoke_rc[0] = 0
            # Custom HTTPS mirror with omitted expected_sha256 serving the pinned ARM64 binary succeeds
            mirror_res = dk.install_compose_engine(
                source_mode="custom",
                custom_url="https://mirror.example.com/docker-compose-aarch64",
            )
            self.assertTrue(mirror_res["ok"])
            self.assertTrue(mirror_res["composeEngine"]["managedTrusted"])

            install_res = dk.install_compose_engine(source_mode="official")
            self.assertTrue(install_res["ok"])
            self.assertEqual(install_res["composeEngine"]["source"], "managed_binary")
            self.assertTrue(install_res["composeEngine"]["available"])
            self.assertTrue(install_res["composeEngine"]["managedInstalled"])
            self.assertTrue(install_res["composeEngine"]["managedTrusted"])
            self.assertEqual(install_res["composeEngine"]["managedUntrustedReason"], "")
            self.assertEqual(install_res["composeEngine"]["version"], DEFAULT_COMPOSE_VERSION)
            managed_bin = compose_bin_dir / "docker-compose"
            self.assertTrue(managed_bin.is_file() and not managed_bin.is_symlink())
            if os.name == "posix":
                self.assertEqual(managed_bin.stat().st_mode & 0o777, 0o755)
            self.assertTrue(dk.compose_meta_file.is_file())

            recorded_cmds.clear()
            dep_res = dk.deploy_compose_stack(stack_name="demo-stack", yaml_text=valid_yaml)
            self.assertTrue(dep_res["ok"])
            compose_up_cmds = [c for c in recorded_cmds if "-p" in c and "up" in c]
            self.assertEqual(len(compose_up_cmds), 1)
            self.assertEqual(compose_up_cmds[0][0], str(managed_bin))
            self.assertEqual(compose_up_cmds[0][1], "-f")
            stack_yaml_file = compose_dir / "demo-stack" / "compose.yaml"
            self.assertTrue(stack_yaml_file.is_file())

            # Native plugin is only probed & preferred when verified by native_compose_plugin_finder
            native_plugin_path[0] = "/usr/libexec/docker/cli-plugins/docker-compose"
            native_available[0] = True
            eng_native = dk.detect_compose_engine()
            self.assertEqual(eng_native["source"], "native_plugin")
            self.assertTrue(eng_native["managedInstalled"])
            self.assertTrue(eng_native["managedTrusted"])
            native_available[0] = False
            native_plugin_path[0] = None

            # Tampering with installed managed binary on disk: MUST NOT execute `version`, blocks deploy, allows uninstall
            managed_bin.write_bytes(b"#!/bin/sh\necho tampered\n")
            recorded_cmds.clear()
            eng_tampered = dk.detect_compose_engine()
            self.assertEqual(recorded_cmds, [])
            self.assertFalse(eng_tampered["available"])
            self.assertEqual(eng_tampered["source"], "missing")
            self.assertTrue(eng_tampered["managedInstalled"])
            self.assertFalse(eng_tampered["managedTrusted"])
            self.assertTrue(eng_tampered["canUninstallManaged"])
            self.assertNotEqual(eng_tampered["managedUntrustedReason"], "")
            with self.assertRaises(SecurityBoundaryError) as ctx_untrusted_dep:
                dk.deploy_compose_stack(stack_name="demo-stack", yaml_text=valid_yaml)
            self.assertEqual(ctx_untrusted_dep.exception.code, "COMPOSE_ENGINE_UNTRUSTED")
            self.assertEqual(ctx_untrusted_dep.exception.status, int(HTTPStatus.FORBIDDEN))
            self.assertEqual(recorded_cmds, [])

            uninst_res = dk.uninstall_compose_engine()
            self.assertTrue(uninst_res["ok"])
            self.assertTrue(uninst_res["removed"])
            self.assertFalse(managed_bin.exists())
            self.assertFalse(dk.compose_meta_file.exists())
            self.assertTrue(stack_yaml_file.is_file())

            # External binary MUST pass trusted host verifier; untrusted paths (e.g. /tmp) are never executed
            recorded_cmds.clear()
            external_bin_path[0] = "/tmp/docker-compose"
            eng_ext_untrusted = dk.detect_compose_engine()
            self.assertFalse(eng_ext_untrusted["available"])
            self.assertEqual(eng_ext_untrusted["source"], "missing")
            self.assertEqual(recorded_cmds, [])

            external_bin_path[0] = "/usr/bin/docker-compose"
            eng_ext = dk.detect_compose_engine()
            self.assertTrue(eng_ext["available"])
            self.assertEqual(eng_ext["source"], "external_binary")
            self.assertEqual(eng_ext["binaryPath"], "/usr/bin/docker-compose")
            self.assertFalse(eng_ext["managedInstalled"])
            with self.assertRaises(SecurityBoundaryError) as ctx_ext_uninst:
                dk.uninstall_compose_engine()
            self.assertEqual(ctx_ext_uninst.exception.code, "COMPOSE_ENGINE_NOT_MANAGED")
            external_bin_path[0] = None

            evil_target = root / "evil-target"
            evil_target.write_bytes(valid_arm64_elf)
            managed_bin.symlink_to(evil_target)
            with self.assertRaises(SecurityBoundaryError) as ctx_sym_i:
                dk.install_compose_engine(source_mode="official")
            self.assertEqual(ctx_sym_i.exception.code, "SYMLINK_FORBIDDEN")
            with self.assertRaises(SecurityBoundaryError) as ctx_sym_u:
                dk.uninstall_compose_engine()
            self.assertEqual(ctx_sym_u.exception.code, "SYMLINK_FORBIDDEN")
            managed_bin.unlink()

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
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}/plugin/u10001/dockerctl"
                idx_req = urllib.request.Request(
                    f"{base}/index.html",
                    headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.pc"},
                )
                with urllib.request.urlopen(idx_req, timeout=5) as r_idx:
                    html = r_idx.read().decode("utf-8")
                csrf = html.split('name="csrf" content="')[1].split('"')[0]
                sess_tok = html.split('name="sess" content="')[1].split('"')[0]
                hdrs = {
                    "X-CSRF-Token": csrf,
                    "X-Dockerctl-Session": sess_tok,
                    "Content-Type": "application/json",
                }
                req = urllib.request.Request(f"{base}/api/compose/engine", headers={"X-Dockerctl-Session": sess_tok})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    eng_body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(eng_body["ok"])
                self.assertEqual(eng_body["composeEngine"]["source"], "missing")

                # HTTP install with non-pinned sha256 returns 403 COMPOSE_UNTRUSTED_DIGEST
                req_bad_inst = urllib.request.Request(
                    f"{base}/api/compose/engine/install",
                    data=json.dumps({
                        "sourceMode": "custom",
                        "url": "https://mirror.example.com/docker-compose-aarch64",
                        "sha256": x86_sha,
                        "waitTimeoutSec": 5,
                    }).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_http_untrusted:
                    urllib.request.urlopen(req_bad_inst, timeout=5)
                self.assertEqual(ctx_http_untrusted.exception.code, 403)
                bad_inst_err = json.loads(ctx_http_untrusted.exception.read().decode("utf-8"))
                ctx_http_untrusted.exception.close()
                self.assertEqual(bad_inst_err["errorCode"], "COMPOSE_UNTRUSTED_DIGEST")

                download_payload[0] = (valid_arm64_elf, None)
                req_inst = urllib.request.Request(
                    f"{base}/api/compose/engine/install",
                    data=json.dumps({
                        "sourceMode": "custom",
                        "url": "https://mirror.example.com/docker-compose-aarch64",
                        "sha256": valid_arm64_sha,
                        "waitTimeoutSec": 5,
                    }).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(req_inst, timeout=5) as resp:
                    inst_body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(inst_body["ok"])
                self.assertEqual(inst_body["composeEngine"]["source"], "managed_binary")
                self.assertTrue(inst_body["composeEngine"]["managedTrusted"])

                req_un = urllib.request.Request(
                    f"{base}/api/compose/engine/uninstall",
                    data=b"{}",
                    headers=hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(req_un, timeout=5) as resp:
                    un_body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(un_body["ok"])
                self.assertEqual(un_body["composeEngine"]["source"], "missing")
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=3.0)

    def test_p0_dockerctl_host_binary_trust_shadowing_and_env_sanitization(self) -> None:
        import os
        import stat
        from http import HTTPStatus
        from hub.services.dockerctl_service import (
            TRUSTED_EXTERNAL_COMPOSE_DIRS,
            TRUSTED_NATIVE_COMPOSE_PLUGIN_DIRS,
            DockerCtlBackend,
            _is_trusted_host_compose_binary,
            _sanitized_docker_subprocess_env,
        )

        # 1. Subprocess environment strips DOCKER_CLI_PLUGINS_EXTRA_DIRS as well as credentials
        env = _sanitized_docker_subprocess_env(
            {
                "PATH": "/usr/local/bin:/usr/bin",
                "DOCKER_CLI_PLUGINS_EXTRA_DIRS": "/tmp/evil-plugins",
                "HUB_API_TOKEN": "secret-token",
            }
        )
        self.assertEqual(env["PATH"], "/usr/local/bin:/usr/bin")
        self.assertNotIn("DOCKER_CLI_PLUGINS_EXTRA_DIRS", env)
        self.assertNotIn("HUB_API_TOKEN", env)

        # 2. _is_trusted_host_compose_binary validates root-owned chain, usr-merge, symlinks & permissions
        def mk_stat(mode: int, uid: int = 0) -> os.stat_result:
            return os.stat_result((mode, 1, 1, 1, uid, 0, 128, 0, 0, 0))

        fake_fs: dict[str, tuple[str, os.stat_result]] = {
            "/": ("/", mk_stat(stat.S_IFDIR | 0o755, 0)),
            "/usr": ("/usr", mk_stat(stat.S_IFDIR | 0o755, 0)),
            "/usr/bin": ("/usr/bin", mk_stat(stat.S_IFDIR | 0o755, 0)),
            "/usr/bin/docker-compose": ("/usr/bin/docker-compose", mk_stat(stat.S_IFREG | 0o755, 0)),
            "/bin": ("/usr/bin", mk_stat(stat.S_IFLNK | 0o777, 0)),
            "/bin/docker-compose": ("/usr/bin/docker-compose", mk_stat(stat.S_IFLNK | 0o777, 0)),
            "/data": ("/data", mk_stat(stat.S_IFDIR | 0o755, 0)),
            "/data/docker": ("/data/docker", mk_stat(stat.S_IFDIR | 0o755, 0)),
            "/data/docker/docker": ("/data/docker/docker", mk_stat(stat.S_IFREG | 0o755, 0)),
            "/usr/libexec": ("/usr/libexec", mk_stat(stat.S_IFDIR | 0o755, 0)),
            "/usr/libexec/docker": ("/usr/libexec/docker", mk_stat(stat.S_IFDIR | 0o755, 0)),
            "/usr/libexec/docker/cli-plugins": ("/usr/libexec/docker/cli-plugins", mk_stat(stat.S_IFDIR | 0o755, 0)),
            "/usr/libexec/docker/cli-plugins/docker-compose": (
                "/usr/libexec/docker/cli-plugins/docker-compose",
                mk_stat(stat.S_IFREG | 0o755, 0),
            ),
            # Bad cases:
            "/tmp": ("/tmp", mk_stat(stat.S_IFDIR | 0o1777, 0)),
            "/tmp/evil-compose": ("/tmp/evil-compose", mk_stat(stat.S_IFREG | 0o755, 0)),
            "/usr/bin/symlink-escape": ("/tmp/evil-compose", mk_stat(stat.S_IFLNK | 0o777, 0)),
            "/usr/bin/nonroot-bin": ("/usr/bin/nonroot-bin", mk_stat(stat.S_IFREG | 0o755, 1000)),
            "/usr/bin/writable-bin": ("/usr/bin/writable-bin", mk_stat(stat.S_IFREG | 0o775, 0)),
            "/usr/bin/setuid-bin": ("/usr/bin/setuid-bin", mk_stat(stat.S_IFREG | 0o4755, 0)),
            "/usr/local": ("/usr/local", mk_stat(stat.S_IFDIR | 0o775, 0)),
            "/usr/local/bin": ("/usr/local/bin", mk_stat(stat.S_IFDIR | 0o755, 0)),
            "/usr/local/bin/docker-compose": ("/usr/local/bin/docker-compose", mk_stat(stat.S_IFREG | 0o755, 0)),
        }

        def fake_lstat(p: Any, *_a: Any, **_kw: Any) -> os.stat_result:
            key = str(p).replace("\\", "/")
            if key in fake_fs:
                return fake_fs[key][1]
            raise FileNotFoundError(key)

        def fake_realpath(p: Any, *_a: Any, **_kw: Any) -> str:
            key = str(p).replace("\\", "/")
            if key in fake_fs:
                return fake_fs[key][0]
            return key

        with (
            mock.patch("hub.services.dockerctl_service.os.lstat", side_effect=fake_lstat),
            mock.patch("hub.services.dockerctl_service.os.path.realpath", side_effect=fake_realpath),
            mock.patch("hub.services.dockerctl_service.os.access", return_value=True),
        ):
            self.assertTrue(
                _is_trusted_host_compose_binary(
                    "/usr/bin/docker-compose",
                    TRUSTED_EXTERNAL_COMPOSE_DIRS,
                    enforce_posix_ownership=True,
                )
            )
            self.assertTrue(
                _is_trusted_host_compose_binary(
                    "/bin/docker-compose",
                    TRUSTED_EXTERNAL_COMPOSE_DIRS,
                    enforce_posix_ownership=True,
                )
            )
            self.assertFalse(
                _is_trusted_host_compose_binary(
                    "/tmp/evil-compose",
                    TRUSTED_EXTERNAL_COMPOSE_DIRS,
                    enforce_posix_ownership=True,
                )
            )
            self.assertFalse(
                _is_trusted_host_compose_binary(
                    "/usr/bin/symlink-escape",
                    TRUSTED_EXTERNAL_COMPOSE_DIRS,
                    enforce_posix_ownership=True,
                )
            )
            self.assertFalse(
                _is_trusted_host_compose_binary(
                    "/usr/bin/nonroot-bin",
                    TRUSTED_EXTERNAL_COMPOSE_DIRS,
                    enforce_posix_ownership=True,
                )
            )
            self.assertFalse(
                _is_trusted_host_compose_binary(
                    "/usr/bin/writable-bin",
                    TRUSTED_EXTERNAL_COMPOSE_DIRS,
                    enforce_posix_ownership=True,
                )
            )
            self.assertFalse(
                _is_trusted_host_compose_binary(
                    "/usr/bin/setuid-bin",
                    TRUSTED_EXTERNAL_COMPOSE_DIRS,
                    enforce_posix_ownership=True,
                )
            )
            self.assertFalse(
                _is_trusted_host_compose_binary(
                    "/usr/local/bin/docker-compose",
                    TRUSTED_EXTERNAL_COMPOSE_DIRS,
                    enforce_posix_ownership=True,
                )
            )
            self.assertFalse(
                _is_trusted_host_compose_binary(
                    "/usr/bin/docker-compose",
                    TRUSTED_EXTERNAL_COMPOSE_DIRS,
                    exclude_dir=Path("/usr/bin"),
                    enforce_posix_ownership=True,
                )
            )
            self.assertFalse(
                _is_trusted_host_compose_binary(
                    "relative/docker-compose",
                    TRUSTED_EXTERNAL_COMPOSE_DIRS,
                    enforce_posix_ownership=True,
                )
            )

        # 3. _default_find_trusted_native_compose_plugin rejects user-level Docker CLI plugin shadowing
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            trusted_files = {
                "/data/docker/docker",
                "/usr/libexec/docker/cli-plugins/docker-compose",
            }
            shadow_paths: set[str] = set()
            dk = DockerCtlBackend(
                state_dir=root / "dk-state",
                compose_dir=root / "dk-compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=lambda _argv, _t: (0, "", ""),
                trusted_host_compose_verifier=lambda p, _dirs, **_kw: str(p) in trusted_files,
            )
            with (
                mock.patch.dict(
                    "os.environ",
                    {"HOME": "/home/nasuser", "DOCKER_CONFIG": "/tmp/custom-docker-cfg"},
                    clear=False,
                ),
                mock.patch("hub.services.dockerctl_service.os.path.lexists", side_effect=lambda p: str(p) in shadow_paths),
            ):
                self.assertEqual(
                    dk._default_find_trusted_native_compose_plugin(),
                    "/usr/libexec/docker/cli-plugins/docker-compose",
                )
                shadow_paths.add("/home/nasuser/.docker/cli-plugins/docker-compose")
                self.assertIsNone(dk._default_find_trusted_native_compose_plugin())

                shadow_paths.clear()
                shadow_paths.add("/tmp/custom-docker-cfg/cli-plugins/docker-compose")
                self.assertIsNone(dk._default_find_trusted_native_compose_plugin())

                shadow_paths.clear()
                shadow_paths.add("/root/.docker/cli-plugins/docker-compose")
                self.assertIsNone(dk._default_find_trusted_native_compose_plugin())

    def test_p0_miot_central_restart_requires_explicit_confirmation(self) -> None:
        from http import HTTPStatus

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            recorded_cmds: list[list[str]] = []

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                recorded_cmds.append(list(argv))
                verb = argv[1]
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
                return 0, "", ""

            dk = DockerCtlBackend(
                state_dir=root / "dk-state",
                compose_dir=root / "dk-compose",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
            )

            # 1. Restarting miot_central without explicit confirmation fails 409 across all identifier forms
            for bad_targets in (
                ["miot_central"],
                ["/miot_central"],
                ["sidecar"],
                ["99aa88bb77cc"],
                ["99aa88bb77cc66dd"],
                ["99aa88"],
                ["112233445566", "99aa88bb77cc"],
            ):
                recorded_cmds.clear()
                with self.assertRaises(SecurityBoundaryError) as ctx_confirm:
                    dk.container_action(targets=bad_targets, action="restart")
                self.assertEqual(ctx_confirm.exception.code, "PROTECTED_CONTAINER_CONFIRM_REQUIRED")
                self.assertEqual(ctx_confirm.exception.status, int(HTTPStatus.CONFLICT))
                self.assertFalse(any(cmd[1] == "restart" for cmd in recorded_cmds))

            # 2. Normal container restart works without confirm_protected_restart
            recorded_cmds.clear()
            res_norm = dk.container_action(targets=["jellyfin-hw"], action="restart")
            self.assertTrue(res_norm["ok"])
            self.assertTrue(any(cmd[:3] == ["/data/docker/docker", "restart", "jellyfin-hw"] for cmd in recorded_cmds))

            # 3. Protected container restart succeeds ONLY when confirm_protected_restart=True
            recorded_cmds.clear()
            res_conf = dk.container_action(
                targets=["miot_central"],
                action="restart",
                confirm_protected_restart=True,
            )
            self.assertTrue(res_conf["ok"])
            self.assertTrue(any(cmd[:3] == ["/data/docker/docker", "restart", "miot_central"] for cmd in recorded_cmds))

            # 4. stop/remove remain forbidden even with confirm_protected_restart=True
            for forbidden_act in ("stop", "remove"):
                with self.assertRaises(SecurityBoundaryError) as ctx_forbid:
                    dk.container_action(
                        targets=["miot_central"],
                        action=forbidden_act,
                        confirm_protected_restart=True,
                    )
                self.assertEqual(ctx_forbid.exception.code, "PROTECTED_CONTAINER")

            # 5. HTTP POST /api/containers/action validation & confirmation enforcement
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
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}/plugin/u10001/dockerctl"
                idx_req = urllib.request.Request(
                    f"{base}/index.html",
                    headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.pc"},
                )
                with urllib.request.urlopen(idx_req, timeout=5) as r_idx:
                    html = r_idx.read().decode("utf-8")
                csrf = html.split('name="csrf" content="')[1].split('"')[0]
                sess_tok = html.split('name="sess" content="')[1].split('"')[0]
                hdrs = {
                    "X-CSRF-Token": csrf,
                    "X-Dockerctl-Session": sess_tok,
                    "Content-Type": "application/json",
                }

                for payload, expected_status, expected_code in (
                    ({"id": "miot_central", "action": "restart"}, 409, "PROTECTED_CONTAINER_CONFIRM_REQUIRED"),
                    ({"id": "miot_central", "action": "restart", "confirmProtectedRestart": False}, 409, "PROTECTED_CONTAINER_CONFIRM_REQUIRED"),
                    ({"id": "miot_central", "action": "restart", "confirmProtectedRestart": "yes"}, 400, "INVALID_FIELD_TYPE"),
                    ({"id": "miot_central", "action": "stop", "confirmProtectedRestart": True}, 403, "PROTECTED_CONTAINER"),
                ):
                    req = urllib.request.Request(
                        f"{base}/api/containers/action",
                        data=json.dumps(payload).encode("utf-8"),
                        headers=hdrs,
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_http:
                        urllib.request.urlopen(req, timeout=5)
                    self.assertEqual(ctx_http.exception.code, expected_status)
                    err_body = json.loads(ctx_http.exception.read().decode("utf-8"))
                    ctx_http.exception.close()
                    self.assertEqual(err_body["errorCode"], expected_code)

                req_ok = urllib.request.Request(
                    f"{base}/api/containers/action",
                    data=json.dumps(
                        {"id": "miot_central", "action": "restart", "confirmProtectedRestart": True}
                    ).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(req_ok, timeout=5) as resp_ok:
                    self.assertEqual(resp_ok.status, 200)
                    ok_body = json.loads(resp_ok.read().decode("utf-8"))
                self.assertTrue(ok_body["ok"])
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=3.0)


if __name__ == "__main__":
    unittest.main()
