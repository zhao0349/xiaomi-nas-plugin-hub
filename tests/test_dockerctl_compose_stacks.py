"""Tests for Compose stack deployment, lifecycle, rollback, and host-privilege flow."""

from __future__ import annotations

import errno
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from adapters.dockerctl.runtime.xmhub_dockerctl.cli_errors import HOST_PRIVILEGE_PENDING_TTL_SEC
from adapters.dockerctl.runtime.xmhub_dockerctl.http_server import run_dockerctl_cli
from hub.security import atomic_write_private_json
from tests._helpers import REPO_ROOT, start_test_server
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


class DockerCtlComposeStacksTest(DockerCtlTestMixin, unittest.TestCase):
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
                "import sys, time\nfrom pathlib import Path\nfrom adapters.dockerctl.runtime.xmhub_dockerctl import DockerCtlBackend\n"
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

if __name__ == "__main__":
    unittest.main()
