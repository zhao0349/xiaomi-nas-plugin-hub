"""First-party WebDAV zero-trust backend tests."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

from hub.security import (
    DataPoolSandbox,
    SecurityBoundaryError,
    atomic_write_private_json as real_atomic_write_json,
)
from adapters.webdav.runtime.backend.webdav_service import (
    MAX_WEBDAV_SECRETS_JSON_BYTES,
    MAX_WEBDAV_STATE_JSON_BYTES,
    WebdavBackend,
    WebdavHTTPServer,
    _default_rclone_runner,
    _webdav_origin_id,
    normalize_remote_dav_path,
    validate_remote_webdav_url,
)
from tests._helpers import start_test_server


_NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


def _bootstrap_http_tokens(port: int) -> dict[str, str]:
    base = f"http://127.0.0.1:{port}/plugin/u10001/webdav"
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


def _http_req_json(url: str, hdrs: dict[str, str], payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any], str]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers=({"Content-Type": "application/json", **hdrs} if payload is not None else hdrs),
        method="POST" if payload is not None else "GET",
    )
    try:
        with _NO_PROXY_OPEN(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw), raw
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8")
            return exc.code, json.loads(raw), raw
        finally:
            exc.close()


@contextlib.contextmanager
def _patched_public_dns():
    orig_getaddrinfo = socket.getaddrinfo

    def _fake_dns(host: Any, port: Any, *a: Any, **kw: Any) -> Any:
        return (
            orig_getaddrinfo(host, port, *a, **kw)
            if host in ("127.0.0.1", "localhost", "::1")
            else [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))]
        )

    with mock.patch("adapters.webdav.runtime.backend.webdav_service.socket.getaddrinfo", side_effect=_fake_dns):
        yield


class WebdavBackendTest(unittest.TestCase):
    def test_invalid_rotated_token_is_rejected_before_save(self):
        from adapters.webdav.runtime.backend.webdav_cloud import refreshed_account
        with self.assertRaises(SecurityBoundaryError):
            refreshed_account("[remote]\ntoken = invalid-token")
        self.assertEqual(refreshed_account('[remote]\ntoken = {"access_token":"a","refresh_token":"b"}'),
                         {"token":'{"access_token":"a","refresh_token":"b"}'})

    def test_non_object_share_config_does_not_abort_webdav(self):
        from adapters.webdav.runtime.backend.webdav_share import WebdavShare
        from hub.security import DataPoolSandbox
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            sandbox = DataPoolSandbox(work/"pool", "u10001")
            sandbox.data_root.mkdir(parents=True)
            (work/"webdav-share.json").write_text("[]")
            share = WebdavShare(work,sandbox,"/unused")
            self.assertFalse(share.status()["enabled"])
            self.assertTrue(share.status()["error"])

    def test_remote_publish_start_failure_releases_retry_state(self):
        from adapters.webdav.runtime.backend.webdav_remote import WebdavRemote
        with tempfile.TemporaryDirectory() as tmp:
            remote = WebdavRemote(Path(tmp),"/unused",lambda:{"running":True,"port":5006})
            remote._cfg["mode"]="ddns"
            with mock.patch("adapters.webdav.runtime.backend.webdav_remote.threading.Thread.start",side_effect=RuntimeError("unavailable")):
                remote.tick()
            self.assertFalse(remote._publishing)
            self.assertEqual(remote._status,"error")
            self.assertGreater(remote._retry_at,time.monotonic())

    def test_running_share_checks_leaf_renewal_when_host_changes(self):
        from adapters.webdav.runtime.backend.webdav_share import WebdavShare
        with tempfile.TemporaryDirectory() as tmp:
            share=WebdavShare(Path(tmp),DataPoolSandbox(Path(tmp)/"pool","u10001"),"/unused")
            share._config.update(enabled=True,certificateMode="selfSigned",
                                 localTLS={"host":"192.0.2.10","renewAfter":time.time()+3600})
            share._proc=mock.Mock()
            share._proc.poll.return_value=None
            with mock.patch("adapters.webdav.runtime.backend.webdav_share._lan_host",return_value="192.0.2.11"), mock.patch.object(share,"restore") as renew:
                share.tick()
                renew.assert_called_once()

    def test_running_share_rolls_back_when_new_port_fails(self):
        from adapters.webdav.runtime.backend.webdav_share import WebdavShare
        with tempfile.TemporaryDirectory() as tmp:
            work=Path(tmp)
            sandbox=DataPoolSandbox(work/"pool","u10001")
            sandbox.data_root.mkdir(parents=True)
            share=WebdavShare(work,sandbox,"/unused")
            share._config.update(enabled=True,directory="/data/share",username="fixture",password="fixture")
            previous=share._config.copy()
            share._proc=mock.Mock()
            share._proc.poll.return_value=None
            def launch(cfg,*a):
                if cfg["port"]==6000:
                    raise SecurityBoundaryError("WEBDAV_SHARE_START_FAILED","synthetic bind failure",409)
                share._proc=mock.Mock()
                share._proc.poll.return_value=None
            with mock.patch.object(share,"_directory",return_value=sandbox.data_root), mock.patch.object(share,"_prepare_tls",return_value=("cert","key")), mock.patch.object(share,"_launch",side_effect=launch):
                status=share._apply({**previous,"port":6000})
            self.assertTrue(status["running"])
            self.assertEqual(status["port"],previous["port"])
            self.assertIn("恢复原共享",status["error"])

    def test_share_rollback_keeps_old_config_when_old_directory_or_tls_is_unavailable(self):
        from adapters.webdav.runtime.backend.webdav_share import WebdavShare
        for failed_stage in ("directory", "tls"):
            with self.subTest(failed_stage=failed_stage), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                sandbox = DataPoolSandbox(work / "pool", "u10001")
                sandbox.data_root.mkdir(parents=True)
                share = WebdavShare(work, sandbox, "/unused")
                share._config.update(enabled=True, directory="/data/share", username="fixture", password="fixture")
                previous = share._config.copy()
                real_atomic_write_json(share.path, previous)
                share._proc = mock.Mock()
                share._proc.poll.return_value = None
                def directory(cfg):
                    if failed_stage == "directory" and cfg["port"] == previous["port"]:
                        raise OSError(errno.ENOENT, "synthetic old directory unavailable")
                    return sandbox.data_root
                def tls(cfg):
                    if failed_stage == "tls" and cfg["port"] == previous["port"]:
                        raise OSError(errno.EIO, "synthetic old TLS unavailable")
                    return "cert", "key"
                with mock.patch.object(share, "_directory", side_effect=directory), \
                     mock.patch.object(share, "_prepare_tls", side_effect=tls), \
                     mock.patch.object(share, "_launch", side_effect=OSError("synthetic new listener failure")):
                    status = share.configure({"port": 6000})
                self.assertFalse(status["running"])
                self.assertTrue(status["enabled"])
                self.assertEqual(share._config, previous)
                self.assertEqual(json.loads(share.path.read_text()), previous)
                self.assertEqual(WebdavShare(work, sandbox, "/unused")._config, previous)
                self.assertIn("待启动", status["error"])

    def test_cloud_token_refresh_and_single_file_download(self) -> None:
        token = '{"access_token":"first-token","refresh_token":"refresh"}'
        credential = f"[personal]\ntype = onedrive\ndrive_id = my-drive\ndrive_type = personal\ntoken = {token}\n"
        observed = []

        def runner(_binary, args, *, config_path, provider, **kwargs):
            self.assertEqual(provider, "onedrive")
            config = Path(config_path)
            current = config.read_text(encoding="utf-8")
            self.assertNotIn("token", str(args))
            observed.append(args[0])
            if args[0] == "lsjson" and "--stat" not in args:
                config.write_text(current.replace("first-token", "refreshed-token"), encoding="utf-8")
                return 0, json.dumps([{"Name": "电影.mp4", "IsDir": False, "Size": 4}]), ""
            self.assertIn("refreshed-token", current)
            if "--stat" in args:
                return 0, '{"IsDir":false}', ""
            self.assertEqual(args[-2], "remote:电影.mp4")
            self.assertEqual(Path(args[-1]).name, "电影.mp4")
            return 0, "", ""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool"
            (pool / "u10001/data/影视").mkdir(parents=True)
            settings = dict(state_dir=root / "state", pool_mount=pool, rclone_runner=runner, auto_start_scheduler=False)
            with contextlib.closing(WebdavBackend(**settings)) as backend:
                conn = backend.upsert_connection(name="我的云盘", provider="onedrive", credential=credential)
                with self.assertRaises(SecurityBoundaryError):
                    backend.upsert_connection(name="不支持的选项", provider="onedrive",
                                              credential=credential+"token_url = https://example.com")
                entries = backend.list_remote_entries(connection_id=conn["id"])
                self.assertEqual(entries, [{"path":"/电影.mp4", "name":"电影.mp4", "size":4, "isDir":False}])
                self.assertNotIn("token", json.dumps(backend.get_status()))
            with contextlib.closing(WebdavBackend(**settings)) as backend:
                task = backend.create_task(
                    name="下载", connection_id=conn["id"], direction="download", remote_kind="file",
                    remote_path="/电影.mp4", nas_path="/nas/pool0/u10001/data/影视", schedule="manual",
                )
                result = backend._execute_task_sync(task["id"], raise_on_error=True)
                self.assertTrue(result["task"]["serverConfirmedCompleted"])
                self.assertEqual(observed, ["lsjson", "lsjson", "copyto"])

    @unittest.skipUnless(os.name == "posix", "requires POSIX file ownership and permissions")
    def test_download_worker_creates_owner_deletable_files_and_directories(self) -> None:
        import pwd

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.chmod(0o755)
            pool = root / "pool0"
            data = pool / "u10001" / "data"
            data.mkdir(parents=True)
            is_root = os.geteuid() == 0
            uid, gid = (65534, 65534) if is_root else (os.geteuid(), os.getegid())
            owner = pwd.struct_passwd(("u10001", "x", uid, gid, "", "/", "/bin/sh"))
            if is_root:
                os.chown(pool, -1, 65533)
                pool.chmod(0o750)
                os.chown(data.parent, -1, gid)
                os.chown(data, -1, gid)
            data.parent.chmod(0o750)
            data.chmod(0o1770)
            worker = root / "copy-worker"
            worker.write_text(
                "#!/bin/sh\nset -eu\nfor dest do :; done\n"
                'mkdir "$dest/album"\nprintf sample > "$dest/album/photo"\n',
                encoding="utf-8",
            )
            worker.chmod(0o755)
            with (
                mock.patch.object(pwd, "getpwnam", return_value=owner),
                mock.patch.object(os, "getgrouplist", return_value=[gid, 65533]),
                contextlib.closing(WebdavBackend(
                    state_dir=root / "state", pool_mount=pool, rclone_bin=str(worker), auto_start_scheduler=False,
                )) as backend,
            ):
                conn = backend.upsert_connection(name="test", url="https://93.184.216.34/dav")
                task = backend.create_task(
                    name="download", direction="download", connection_id=conn["id"],
                    nas_path="/nas/pool0/u10001/data/Destination", remote_path="/source", schedule="manual",
                )
                result = backend._execute_task_sync(task["id"], raise_on_error=True)
                self.assertTrue(result["task"]["serverConfirmedCompleted"])
            destination = data / "Destination"
            album = destination / "album"
            photo = album / "photo"
            for entry, mode in ((album, 0o770), (photo, 0o660)):
                st = entry.stat()
                self.assertEqual((st.st_uid, st.st_gid, st.st_mode & 0o777), (uid, gid, mode))
            self.assertEqual((destination.stat().st_uid, destination.stat().st_gid), (uid, gid))
            subprocess.run(
                ["rm", "-r", str(destination)], check=True, user=uid, group=gid,
                extra_groups=[gid, 65533] if is_root else None,
            )

    def test_zero_secret_echo_ssrf_nat64_origin_binding_and_rclone_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "Photos").mkdir(parents=True, exist_ok=True)
            rclone_calls: list[list[str]] = []
            copy_entered, copy_release = threading.Event(), threading.Event()

            def fake_rclone(_bin: str, args: list[str], *, dav_url: str, username: str, password: str, timeout_sec: float = 60.0) -> tuple[int, str, str]:
                rclone_calls.append(list(args))
                if args[0] == "lsjson":
                    return 0, json.dumps([{"Name": "Backup", "IsDir": True}, {"Name": "Archive", "IsDir": True}]), ""
                if args[0] == "copy":
                    copy_entered.set()
                    copy_release.wait(timeout=5.0)
                return 0, "", ""

            backend = WebdavBackend(state_dir=root / "wd-state", pool_mount=pool_mount, owner_id="u10001", rclone_runner=fake_rclone)
            ui_dir = root / "wd-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
            srv = WebdavHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
            start_test_server(srv)
            try:
                toks = _bootstrap_http_tokens(srv.server_address[1])
                get_h = {"X-Webdav-Session": toks["sess"]}
                post_h = {**get_h, "X-CSRF-Token": toks["csrf"]}

                with self.subTest("ssrf_nat64_malformed_ipv6_and_dns_rebinding_guards"):
                    for bad_url in (
                        "http://127.0.0.1:8080/dav", "http://[::ffff:127.0.0.1]:18080/dav",
                        "https://[::ffff:0:127.0.0.1]/dav", "http://[2002:7f00:0001::1]/dav",
                        "https://[64:ff9b:1:7f00:0:100:808:808]/dav", "http://[64:ff9b:1::192.168.1.50]/dav",
                        "http://[fe80::1%25eth0]/dav", "http://127.1/dav", "http://2130706433/dav",
                        "http://0177.0.0.1/dav", "http://0x7f000001/dav", "http://169.254.169.254/latest/meta-data",
                        "file:///etc/passwd", "https://user:pass@dav.example.com/files",
                    ):
                        st, _, _ = _http_req_json(f"{toks['base']}/api/connections", post_h, {"name": "Bad", "url": bad_url})
                        self.assertIn(st, (400, 403), bad_url)
                    for bad_v6 in ("https://[::1/share", "http://[::1:99999/share"):
                        for fn in (validate_remote_webdav_url, _webdav_origin_id):
                            with self.assertRaises(SecurityBoundaryError) as ctx_v6:
                                fn(bad_v6)
                            self.assertEqual((ctx_v6.exception.code, ctx_v6.exception.status), ("INVALID_WEBDAV_URL", 400))
                    with mock.patch("adapters.webdav.runtime.backend.webdav_service.socket.getaddrinfo", return_value=[(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:127.0.0.1", 443, 0, 0))]):
                        with self.assertRaises(SecurityBoundaryError):
                            validate_remote_webdav_url("https://rebind.attacker.example/dav", resolve_dns=True)
                    for ok_lan in ("http://192.168.31.200:5005/dav", "http://[fd12:3456:789a::50]/dav"):
                        self.assertEqual(validate_remote_webdav_url(ok_lan, resolve_dns=False), ok_lan)

                st_c, body_c, raw_c = _http_req_json(f"{toks['base']}/api/connections", post_h, {
                    "name": "家庭异地备份盘", "url": "https://dav.family-cloud.example:5006/webdav",
                    "username": "backup_admin", "password": "super-secret-dav-password-2026",
                })
                self.assertEqual((st_c, body_c["connection"]["hasPassword"]), (200, True))
                self.assertNotIn("super-secret-dav-password-2026", raw_c)
                cid = body_c["connection"]["id"]

                with self.subTest("zero_secret_echo_and_origin_bound_credentials"):
                    for diff_url in ("https://attacker-sink.example:5006/webdav", "http://dav.family-cloud.example:5006/webdav", "https://dav.family-cloud.example:8443/webdav"):
                        st_h, body_h, _ = _http_req_json(f"{toks['base']}/api/connections", post_h, {"id": cid, "name": "盘", "url": diff_url, "username": "backup_admin", "password": ""})
                        self.assertEqual((st_h, body_h["errorCode"]), (400, "CREDENTIALS_REENTRY_REQUIRED"))
                    st_s, body_s, _ = _http_req_json(f"{toks['base']}/api/connections", post_h, {"id": cid, "name": "家庭异地备份盘", "url": "https://dav.family-cloud.example:5006/webdav", "username": "backup_admin", "password": ""})
                    self.assertEqual((st_s, body_s["connection"]["hasPassword"]), (200, True))

                real_getaddrinfo = socket.getaddrinfo

                def _stub_remote_dav_dns(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
                    if host == "dav.family-cloud.example":
                        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 5006)))]
                    return real_getaddrinfo(host, port, *args, **kwargs)

                with self.subTest("settings_retired_remote_dirs_and_singleflight_rclone_sync"), \
                        mock.patch("adapters.webdav.runtime.backend.webdav_service.socket.getaddrinfo", side_effect=_stub_remote_dav_dns):
                    st_set, _, _ = _http_req_json(f"{toks['base']}/api/settings", post_h, {"httpsEnabled": True, "readOnlyGuest": True})
                    self.assertEqual(st_set, 404)
                    self.assertNotIn("settings", _http_req_json(f"{toks['base']}/api/status", get_h)[1])
                    self.assertEqual(_http_req_json(f"{toks['base']}/api/directories?target=remote&connectionId={cid}&parent=/", get_h)[1]["directories"], ["/Archive", "/Backup"])
                    _, body_t, _ = _http_req_json(f"{toks['base']}/api/tasks", post_h, {
                        "name": "相册同步", "direction": "upload", "connectionId": cid,
                        "nasPath": "/nas/pool0/u10001/data/Photos", "remotePath": "/Backup", "schedule": "6h",
                    })
                    tid = body_t["task"]["id"]
                    st_run, run_doc, _ = _http_req_json(f"{toks['base']}/api/tasks/action", post_h, {"taskId": tid, "action": "run_now"})
                    self.assertEqual((st_run, run_doc["accepted"], run_doc["task"]["status"], run_doc["task"]["serverConfirmedCompleted"]), (202, True, "running", False))
                    self.assertTrue(copy_entered.wait(timeout=3.0))
                    for act in ("delete", "run_now"):
                        with self.assertRaises(SecurityBoundaryError) as ctx_dup:
                            backend.run_or_delete_task(task_id=tid, action=act)
                        self.assertEqual((ctx_dup.exception.code, ctx_dup.exception.status), ("TASK_ALREADY_RUNNING", 409))
                    copy_release.set()
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        t_list = _http_req_json(f"{toks['base']}/api/tasks", get_h)[1]["tasks"]
                        if t_list and t_list[0]["status"] == "completed":
                            self.assertTrue(t_list[0]["serverConfirmedCompleted"])
                            break
                        time.sleep(0.02)
                    with mock.patch.object(
                        backend.sandbox,
                        "list_directories",
                        side_effect=AssertionError("unexpected disk scan"),
                    ):
                        light_tasks = _http_req_json(f"{toks['base']}/api/tasks", get_h)
                        light_conns = _http_req_json(f"{toks['base']}/api/connections", get_h)
                    self.assertEqual((light_tasks[0], light_tasks[1]["ok"]), (200, True))
                    self.assertEqual(light_tasks[1]["tasks"][0]["id"], tid)
                    self.assertEqual((light_conns[0], light_conns[1]["ok"]), (200, True))
                    self.assertEqual(light_conns[1]["connections"][0]["id"], cid)
                    for cli_args in rclone_calls:
                        self.assertNotIn("super-secret-dav-password-2026", " ".join(cli_args))
                    self.assertEqual(backend.run_or_delete_task(task_id=tid, action="delete")["deletedTaskId"], tid)
            finally:
                copy_release.set(); srv.shutdown(); srv.server_close()

    def test_rclone_stall_watchdog_bounded_flags_and_stop_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_rclone = Path(tmp) / "fake_rclone.py"
            fake_rclone.write_text(
                "import json, os, sys, time\nmode = os.environ.get('FAKE_RCLONE_MODE', 'progress')\n"
                "for i in range(1, 8 if mode == 'progress' else 40):\n"
                "    sys.stderr.write(json.dumps({'stats': {'bytes': i * 4096 if mode == 'progress' else 0}}) + '\\n')\n"
                "    sys.stderr.flush(); time.sleep(0.06)\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            real_popen = subprocess.Popen
            with mock.patch("adapters.webdav.runtime.backend.webdav_service.subprocess.Popen", side_effect=lambda cmd, **kw: real_popen([sys.executable, "-u", str(fake_rclone), *cmd[1:]], **kw)):
                with mock.patch.dict("os.environ", {"FAKE_RCLONE_MODE": "progress"}):
                    self.assertEqual(_default_rclone_runner("rclone", ["copy", "--links=false", "src", "remote:dst"], dav_url="https://dav.example.com/f", username="u", password="", timeout_sec=0.18)[0], 0)
                t0 = time.monotonic()
                with mock.patch.dict("os.environ", {"FAKE_RCLONE_MODE": "stalled"}):
                    rc_s, _, err_s = _default_rclone_runner("rclone", ["copy", "--links=false", "src", "remote:dst"], dav_url="https://dav.example.com/f", username="u", password="", timeout_sec=0.18)
                self.assertEqual(rc_s, 124)
                self.assertIn("stalled without progress", err_s)
                self.assertLess(time.monotonic() - t0, 1.5)

            spawned: list[list[str]] = []
            class _OkProc:
                stdout = None; stderr = None; returncode = 0
                def __init__(self, cmd: list[str], **_kw: Any) -> None:
                    self.args = cmd; spawned.append(list(cmd))
                def __enter__(self) -> "_OkProc": return self
                def __exit__(self, *_e: Any) -> None: pass
                def communicate(self, *_a: Any, **_k: Any) -> tuple[str, str]: return "pw\n", ""
                def poll(self) -> int: return 0
                def wait(self, timeout: float | None = None) -> int: return 0
                def terminate(self) -> None: pass
                def kill(self) -> None: pass

            with mock.patch("adapters.webdav.runtime.backend.webdav_service.subprocess.Popen", side_effect=_OkProc):
                self.assertEqual(_default_rclone_runner("/usr/bin/rclone", ["copy", "--links=false", "/src", "remote:/dst"], dav_url="https://dav.example.com/box", username="u", password="p")[0], 0)
            copy_cmds = [c for c in spawned if "copy" in c]
            self.assertEqual(len(copy_cmds), 1)
            for flag in ("--transfers=2", "--checkers=4", "--buffer-size=4M"):
                self.assertIn(flag, copy_cmds[0])

            stop_ev, active_set, active_lock = threading.Event(), set(), threading.Lock()
            stop_ev.set()
            with mock.patch("adapters.webdav.runtime.backend.webdav_service.subprocess.Popen") as p_spy:
                rc130, _, err130 = _default_rclone_runner("rclone", ["copy", "s", "r:d"], dav_url="https://93.184.216.34/dav", username="", password="", timeout_sec=1.0, stop_event=stop_ev, active_procs=active_set, active_procs_lock=active_lock)
            self.assertEqual((rc130, p_spy.called, active_set), (130, False, set()))
            self.assertIn("aborted", err130)

    def test_periodic_scheduler_auto_run_and_thread_start_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _patched_public_dns():
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            for sub in ("Documents", "Src1", "Src2"):
                (pool_mount / "u10001" / "data" / sub).mkdir(parents=True, exist_ok=True)
            now_sec = [1_795_000_000.0]
            ran_ev = threading.Event()
            exec_log: list[str] = []

            def spy_rclone(_b: str, args: list[str], **_k: Any) -> tuple[int, str, str]:
                if args[0] == "copy":
                    exec_log.append(args[2]); ran_ev.set()
                return 0, "", ""

            with self.subTest("background_scheduler_executes_due_1h_task_and_skips_manual"):
                b_auto = WebdavBackend(state_dir=root / "wd-auto", pool_mount=pool_mount, owner_id="u10001", rclone_runner=spy_rclone, wall_clock=lambda: now_sec[0], auto_start_scheduler=True, scheduler_poll_sec=0.05)
                try:
                    conn = b_auto.upsert_connection(name="定时", url="https://dav.archive.example/files", username="a", password="pw")
                    t_sched = b_auto.create_task(name="Auto1h", direction="upload", connection_id=conn["id"], nas_path="/nas/pool0/u10001/data/Documents", remote_path="/H", schedule="1h")
                    t_man = b_auto.create_task(name="Manual", direction="download", connection_id=conn["id"], nas_path="/nas/pool0/u10001/data/Downloads", remote_path="/M", schedule="manual")
                    time.sleep(0.1)
                    self.assertEqual(exec_log, [])
                    now_sec[0] += 3601.0
                    self.assertTrue(ran_ev.wait(timeout=3.0))
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        by_id = {t["id"]: t for t in b_auto.get_status()["tasks"]}
                        if by_id[t_sched["id"]]["status"] == "completed":
                            break
                        time.sleep(0.02)
                    self.assertEqual((by_id[t_sched["id"]]["status"], by_id[t_man["id"]]["status"]), ("completed", "queued"))
                finally:
                    b_auto.close()

            with self.subTest("due_snapshot_skip_and_thread_start_failure_backoff"):
                exec_log.clear()
                cur_t = [1000.0]
                b_race = WebdavBackend(state_dir=root / "wd-race", pool_mount=pool_mount, owner_id="u10001", rclone_runner=spy_rclone, wall_clock=lambda: cur_t[0], auto_start_scheduler=False)
                try:
                    conn2 = b_race.upsert_connection(name="Vault", url="https://93.184.216.34/dav", username="u", password="p")
                    t2 = b_race.create_task(name="T2", direction="upload", connection_id=conn2["id"], nas_path="/nas/pool0/u10001/data/Src2", remote_path="/Two", schedule="15m")
                    t1 = b_race.create_task(name="T1", direction="upload", connection_id=conn2["id"], nas_path="/nas/pool0/u10001/data/Src1", remote_path="/One", schedule="15m")
                    cur_t[0] = 2000.0
                    entered_t1, release_t1 = threading.Event(), threading.Event()
                    orig_start = b_race._start_task_async
                    def intercept_start(task_id: str, *, raise_on_error: bool, scheduled: bool) -> dict[str, Any] | None:
                        if scheduled and task_id == t1["id"] and not entered_t1.is_set():
                            entered_t1.set(); release_t1.wait(timeout=5.0)
                        return orig_start(task_id, raise_on_error=raise_on_error, scheduled=scheduled)
                    b_race._start_task_async = intercept_start  # type: ignore[method-assign]
                    tick_box: list[list[str]] = []
                    tt = threading.Thread(target=lambda: tick_box.append(b_race.tick_scheduler()), daemon=True)
                    tt.start()
                    self.assertTrue(entered_t1.wait(timeout=3.0))
                    def _wait_settled(task_id: str) -> dict[str, Any]:
                        deadline = time.monotonic() + 3.0
                        while time.monotonic() < deadline:
                            item = next(t for t in b_race.get_status()["tasks"] if t["id"] == task_id)
                            with b_race._lock:
                                settled = task_id not in b_race._running_task_ids and not b_race._worker_threads
                            if item["status"] == "completed" and settled:
                                return item
                            time.sleep(0.02)
                        self.fail(f"Timed out waiting for task {task_id} worker to settle")

                    b_race.run_or_delete_task(task_id=t2["id"], action="run_now")
                    t2_done = _wait_settled(t2["id"])
                    self.assertEqual((t2_done["status"], t2_done["nextRunAt"]), ("completed", 2900))
                    release_t1.set(); tt.join(timeout=3.0)
                    self.assertFalse(tt.is_alive())
                    self.assertEqual(tick_box, [[t1["id"]]])
                    t1_done = _wait_settled(t1["id"])
                    self.assertEqual((t1_done["status"], t1_done["nextRunAt"]), ("completed", 2900))

                    cur_t[0] = 5000.0
                    with mock.patch("adapters.webdav.runtime.backend.webdav_service.threading.Thread.start", autospec=True, side_effect=RuntimeError("no thread")):
                        self.assertEqual(b_race.tick_scheduler(), [])
                    for tid in (t1["id"], t2["id"]):
                        item = next(t for t in b_race.get_status()["tasks"] if t["id"] == tid)
                        self.assertEqual((item["status"], item["nextRunAt"]), ("failed", 5900))
                finally:
                    b_race.close()

    def test_unmounted_pool_and_directory_listing_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _patched_public_dns():
            root = Path(tmp)
            missing_pool = root / "missing-pool0"
            wd_m = WebdavBackend(state_dir=root / "wd-miss", pool_mount=missing_pool, owner_id="u10001", auto_start_scheduler=False)
            try:
                st = wd_m.get_status()
                self.assertEqual((st["poolReady"], st["nasDirectories"], missing_pool.exists()), (False, [], False))
                conn = wd_m.upsert_connection(name="R", url="https://93.184.216.34/dav", username="u", password="p")
                with self.assertRaises(SecurityBoundaryError) as ctx_unm:
                    wd_m.create_task(name="Blocked", direction="download", connection_id=conn["id"], nas_path="/nas/pool0/u10001/data/Photos", remote_path="/Photos")
                self.assertEqual((ctx_unm.exception.code, ctx_unm.exception.status, missing_pool.exists()), ("DATA_POOL_NOT_READY", 503, False))
            finally:
                wd_m.close()

            pool_mount = root / "nas" / "pool0"
            photos_dir = pool_mount / "u10001" / "data" / "Photos"
            photos_dir.mkdir(parents=True)
            sb = DataPoolSandbox(pool_mount=pool_mount, owner_id="u10001")
            sb.ensure_staging_dir("pcbackup")
            for i in range(40):
                (photos_dir / f"album-{i:04d}").mkdir(exist_ok=True)
            capped = sb.list_directories("/nas/pool0/u10001/data/Photos", max_entries=25)
            self.assertEqual(len([d for d in capped if "/album-" in d]), 25)
            self.assertFalse(any(".xiaomi-plugin-hub-staging" in d for d in capped))

    def test_missing_source_and_persist_rollbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _patched_public_dns():
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            docs_dir, keep_dir = data_root / "DocsSource", data_root / "ExistingKeep"
            docs_dir.mkdir(parents=True); keep_dir.mkdir(parents=True)
            now_s, rclone_runs = [1_800_000_000.0], []
            wd = WebdavBackend(
                state_dir=root / "wd-rb", pool_mount=pool_mount, owner_id="u10001",
                rclone_runner=lambda _b, a, **_k: (rclone_runs.append(list(a)) if a and a[0] == "copy" else None, (0, "", ""))[1],
                wall_clock=lambda: now_s[0], auto_start_scheduler=False,
            )
            try:
                conn = wd.upsert_connection(name="PrimaryDAV", url="https://93.184.216.34/dav", username="alice", password="orig-password")
                with self.assertRaises(SecurityBoundaryError) as ctx_src:
                    wd.create_task(name="NoSrc", direction="upload", connection_id=conn["id"], nas_path="/nas/pool0/u10001/data/NoSuchDir", remote_path="/R", schedule="1h")
                self.assertEqual((ctx_src.exception.code, (data_root / "NoSuchDir").exists()), ("SOURCE_DIR_MISSING", False))

                task = wd.create_task(name="DocsSync", direction="upload", connection_id=conn["id"], nas_path="/nas/pool0/u10001/data/DocsSource", remote_path="/Docs", schedule="manual")
                with mock.patch.object(wd, "_persist_locked", side_effect=OSError(errno.ENOSPC, "full")):
                    with self.assertRaises(OSError):
                        wd.run_or_delete_task(task_id=task["id"], action="run_now")
                self.assertEqual((rclone_runs, len(wd._running_task_ids)), ([], 0))

                with mock.patch.object(wd, "_persist_locked", side_effect=OSError(errno.ENOSPC, "full")):
                    with self.assertRaises(OSError):
                        wd.upsert_connection(name="Ghost", url="https://93.184.216.34/g", username="g", password="gp")
                    self.assertEqual([c["id"] for c in wd._state["connections"]], [conn["id"]])
                    with self.assertRaises(OSError):
                        wd.upsert_connection(connection_id=conn["id"], name="Ren", url="https://93.184.216.34:8443/x", username="bob", password="np")
                    self.assertEqual((wd._state["connections"][0]["name"], wd._resolve_connection_secret_locked(wd._state["connections"][0])), ("PrimaryDAV", "orig-password"))
                    with self.assertRaises(OSError):
                        wd.create_task(name="DlFail", direction="download", connection_id=conn["id"], nas_path="/nas/pool0/u10001/data/ExistingKeep/NewChild", remote_path="/R", schedule="manual")
                    self.assertFalse((keep_dir / "NewChild").exists())
                    self.assertTrue(keep_dir.is_dir())
                    with self.assertRaises(OSError):
                        wd.run_or_delete_task(task_id=task["id"], action="delete")
                    self.assertEqual([t["id"] for t in wd._state["tasks"]], [task["id"]])

                t_up = wd.create_task(name="Vanish", direction="upload", connection_id=conn["id"], nas_path="/nas/pool0/u10001/data/DocsSource", remote_path="/R", schedule="1h")
                docs_dir.rename(data_root / "DocsRenamed")
                now_s[0] += 3605.0
                wd.tick_scheduler()
                t_v = next(t for t in wd.get_status()["tasks"] if t["id"] == t_up["id"])
                self.assertEqual((t_v["status"], t_v["serverConfirmedCompleted"], docs_dir.exists()), ("failed", False, False))
                self.assertIn("不存在或已被改名", t_v["lastRunText"])
            finally:
                wd.close()

    def test_two_phase_secret_commit_and_restart_sweep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _patched_public_dns():
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "Photos").mkdir(parents=True)
            st_dir = root / "wd-two-phase"
            wd = WebdavBackend(state_dir=st_dir, pool_mount=pool_mount, owner_id="u10001", auto_start_scheduler=False)
            try:
                def fail_secrets(path: Path, payload: object, mode: int = 0o600) -> None:
                    if Path(path) == wd.secrets_file:
                        raise OSError(errno.ENOSPC, "secrets full")
                    real_atomic_write_json(path, payload, mode=mode)
                def fail_state(path: Path, payload: object, mode: int = 0o600) -> None:
                    if Path(path) == wd.state_file:
                        raise OSError(errno.ENOSPC, "state full")
                    real_atomic_write_json(path, payload, mode=mode)

                with mock.patch("adapters.webdav.runtime.backend.webdav_service.atomic_write_private_json", side_effect=fail_secrets):
                    with self.assertRaises(OSError):
                        wd.upsert_connection(name="P1Fail", url="https://93.184.216.34/dav", username="a", password="pw")
                with mock.patch("adapters.webdav.runtime.backend.webdav_service.atomic_write_private_json", side_effect=fail_state):
                    with self.assertRaises(OSError):
                        wd.upsert_connection(name="P2Fail", url="https://93.184.216.34/dav", username="a", password="pw")

                conn = wd.upsert_connection(name="Stable", url="https://93.184.216.34/dav", username="a", password="orig-pw")
                with mock.patch("adapters.webdav.runtime.backend.webdav_service.atomic_write_private_json", side_effect=fail_state):
                    with self.assertRaises(OSError):
                        wd.upsert_connection(connection_id=conn["id"], name="Stable", url="https://93.184.216.34:8443/d2", username="a", password="new-pw")
            finally:
                wd.close()

            wd2 = WebdavBackend(state_dir=st_dir, pool_mount=pool_mount, owner_id="u10001", auto_start_scheduler=False)
            try:
                self.assertEqual(len(json.loads(wd2.secrets_file.read_text(encoding="utf-8"))), 1)
                self.assertEqual(wd2._resolve_connection_secret_locked(wd2._state["connections"][0]), "orig-pw")
                wd2.upsert_connection(connection_id=conn["id"], name="Stable", url="https://93.184.216.34/dav", username="a", password="rotated-pw")
                self.assertEqual((wd2._resolve_connection_secret_locked(wd2._state["connections"][0]), len(json.loads(wd2.secrets_file.read_text(encoding="utf-8")))), ("rotated-pw", 1))
            finally:
                wd2.close()

    def test_symmetric_state_and_secrets_size_bounds(self) -> None:
        self.assertEqual((MAX_WEBDAV_STATE_JSON_BYTES, MAX_WEBDAV_SECRETS_JSON_BYTES), (16 * 1024 * 1024, 16 * 1024 * 1024))
        with tempfile.TemporaryDirectory() as tmp, _patched_public_dns():
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "Photos").mkdir(parents=True)
            large_dir = root / "wd-large"
            b_big = WebdavBackend(state_dir=large_dir, pool_mount=pool_mount, owner_id="u10001", auto_start_scheduler=False)
            try:
                c_big = b_big.upsert_connection(name="Big", url="https://dav.example.com/r", username="a", password="p" * 1_100_000)
                b_big._state["tasks"] = [{"id": f"pad-{i}", "name": f"p{i}", "direction": "upload", "connectionId": c_big["id"], "nasPath": "/nas/pool0/u10001/data/Photos", "remotePath": "/" + "a" * 2000, "schedule": "manual", "scheduleLabel": "仅手动触发", "nextRunAt": None, "routeSummaryText": "", "status": "queued", "serverConfirmedCompleted": False, "lastRunText": "已保存"} for i in range(520)]
                b_big.create_task(name="final", direction="upload", connection_id=c_big["id"], nas_path="/nas/pool0/u10001/data/Photos", remote_path="/Photos")
                self.assertGreater((large_dir / "webdav-state.json").stat().st_size, 1024 * 1024)
            finally:
                b_big.close()

            tight_dir = root / "wd-tight"
            b_tight = WebdavBackend(state_dir=tight_dir, pool_mount=pool_mount, owner_id="u10001", auto_start_scheduler=False, max_state_bytes=1800, max_secrets_bytes=900)
            try:
                c1 = b_tight.upsert_connection(name="T", url="https://dav.example.com/r", username="a", password="A" * 450)
                before_sec = (tight_dir / "webdav-secrets.json").read_bytes()
                with self.assertRaises(SecurityBoundaryError) as ctx_s:
                    b_tight.upsert_connection(connection_id=c1["id"], name="T", url="https://dav.example.com/r", username="a", password="B" * 450)
                self.assertEqual((ctx_s.exception.code, (tight_dir / "webdav-secrets.json").read_bytes()), ("FILE_TOO_LARGE", before_sec))
                t1 = b_tight.create_task(name="t1", direction="upload", connection_id=c1["id"], nas_path="/nas/pool0/u10001/data/Photos", remote_path="/P1")
                with self.assertRaises(SecurityBoundaryError) as ctx_t:
                    b_tight.create_task(name="overflow-" + "x" * 100, direction="upload", connection_id=c1["id"], nas_path="/nas/pool0/u10001/data/Photos", remote_path="/P2/" + "y" * 200)
                self.assertEqual((ctx_t.exception.code, [t["id"] for t in b_tight.get_status()["tasks"]]), ("FILE_TOO_LARGE", [t1["id"]]))
            finally:
                b_tight.close()

    def test_spaces_route_summary_refresh_and_target_isolation(self) -> None:
        self.assertEqual((normalize_remote_dav_path("/Archive "), normalize_remote_dav_path("/ Photos/Sub ")), ("/Archive ", "/ Photos/Sub "))
        with self.assertRaises(SecurityBoundaryError) as ctx_ws:
            normalize_remote_dav_path("/   ")
        self.assertEqual(ctx_ws.exception.code, "REMOTE_PATH_TRAVERSAL_DENIED")

        with tempfile.TemporaryDirectory() as tmp, _patched_public_dns():
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / " Photos").mkdir(parents=True)
            executed: list[tuple[str, str]] = []
            hold, entered, release = [False], threading.Event(), threading.Event()

            def rclone_fn(_b: str, args: list[str], *, dav_url: str, username: str, password: str, timeout_sec: float = 60.0) -> tuple[int, str, str]:
                if args[0] == "lsjson":
                    if args[-1] == "remote:":
                        return 0, json.dumps([{"Path": " Photos", "Name": " Photos", "IsDir": True}, {"Path": "Archive ", "Name": "Archive ", "IsDir": True}]), ""
                    if args[-1] == "remote: Photos":
                        return 0, json.dumps([{"Path": "Sub ", "Name": "Sub ", "IsDir": True}]), ""
                    return 0, "[]", ""
                if args[0] == "copy":
                    executed.append((dav_url, username))
                    if hold[0]:
                        entered.set(); release.wait(timeout=3.0)
                return 0, "", ""

            b = WebdavBackend(state_dir=root / "wd-iso", pool_mount=pool_mount, owner_id="u10001", rclone_runner=rclone_fn, auto_start_scheduler=False)
            ui_dir = root / "wd-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
            srv = WebdavHTTPServer(("127.0.0.1", 0), backend=b, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
            start_test_server(srv)
            try:
                toks = _bootstrap_http_tokens(srv.server_address[1])
                post_h = {"X-Webdav-Session": toks["sess"], "X-CSRF-Token": toks["csrf"]}
                conn = b.upsert_connection(name="NodeA", url="https://node-a.example/dav", username="alice", password="pw-a")
                with self.subTest("remote_and_nas_boundary_spaces_and_mkdir_guards"):
                    self.assertEqual(b.list_remote_directories(connection_id=conn["id"], parent_path="/"), ["/ Photos", "/Archive "])
                    self.assertEqual(b.list_remote_directories(connection_id=conn["id"], parent_path="/ Photos"), ["/ Photos/Sub "])
                    self.assertEqual(b.create_remote_subdirectory(connection_id=conn["id"], parent_path="/Archive ", name="2026"), "/Archive /2026")
                    for bad_remote in ("2026 ", " Sub", "NUL", "a:b", ".hidden"):
                        with self.assertRaises(SecurityBoundaryError, msg=bad_remote) as ctx_rem:
                            b.create_remote_subdirectory(connection_id=conn["id"], parent_path="/Archive ", name=bad_remote)
                        self.assertEqual((ctx_rem.exception.code, ctx_rem.exception.status), ("INVALID_SUBFOLDER_NAME", 400))
                    st_mk, mk_doc, _ = _http_req_json(f"{toks['base']}/api/directories/mkdir", post_h, {"target": "nas", "parentPath": "/nas/pool0/u10001/data/ Photos", "name": "Sub"})
                    self.assertEqual((st_mk, mk_doc["path"]), (200, "/nas/pool0/u10001/data/ Photos/Sub"))
                    for bad_nas in ("2026 ", " Sub", "NUL", "a:b"):
                        st_bad_mk, bad_mk_doc, _ = _http_req_json(f"{toks['base']}/api/directories/mkdir", post_h, {"target": "nas", "parentPath": "/nas/pool0/u10001/data/ Photos", "name": bad_nas})
                        self.assertEqual((st_bad_mk, bad_mk_doc["errorCode"]), (400, "INVALID_SUBFOLDER_NAME"))
                    st_case, case_doc, _ = _http_req_json(f"{toks['base']}/api/directories/mkdir", post_h, {"target": "nas", "parentPath": "/nas/pool0/u10001/data/ Photos", "name": "sub"})
                    self.assertEqual((st_case, case_doc["errorCode"]), (409, "SUBFOLDER_CASE_CONFLICT"))

                task = b.create_task(name="空间同步", direction="upload", connection_id=conn["id"], nas_path="/nas/pool0/u10001/data/ Photos", remote_path="/Archive ", schedule="manual")
                b._execute_task_sync(task["id"], raise_on_error=True, scheduled=False)
                b.upsert_connection(connection_id=conn["id"], name="NodeA-Disp", url="https://node-a.example/dav", username="alice", password="")
                self.assertEqual(b.get_status()["tasks"][0]["routeSummaryText"], "NAS (/nas/pool0/u10001/data/ Photos) → NodeA-Disp (/Archive )")

                b.upsert_connection(connection_id=conn["id"], name="NodeB", url="https://node-b.example/dav", username="bob", password="pw-b")
                t_b = b.get_status()["tasks"][0]
                self.assertEqual((t_b["status"], t_b["nextTarget"]["url"], t_b["lastExecution"]["connectionName"]), ("queued", "https://node-b.example/dav", "NodeA-Disp"))

                with self.subTest("mid_run_connection_edit_isolates_active_run_target"):
                    hold[0] = True
                    b.run_or_delete_task(task_id=task["id"], action="run_now")
                    self.assertTrue(entered.wait(timeout=3.0))
                    b.upsert_connection(connection_id=conn["id"], name="NodeC", url="https://node-c.example/dav", username="carol", password="pw-c")
                    self.assertEqual(b.get_status()["tasks"][0]["activeRunTarget"]["url"], "https://node-b.example/dav")
                    release.set()
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        t_post = b.get_status()["tasks"][0]
                        if t_post["status"] != "running":
                            break
                        time.sleep(0.02)
                    self.assertEqual((t_post["status"], t_post["nextTarget"]["url"], t_post["lastExecution"]["url"]), ("queued", "https://node-c.example/dav", "https://node-b.example/dav"))
            finally:
                release.set(); srv.shutdown(); srv.server_close(); b.close()

    def test_share_start_reports_exit_or_readiness_timeout_without_process_output(self) -> None:
        from adapters.webdav.runtime.backend import webdav_share as ws

        for rc, reason in ((7, "child_exit"), (None, "probe_timeout")):
            with self.subTest(rc=rc), tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
                sandbox = mock.Mock(default_logical_root="/data", data_root=Path(tmp))
                sandbox.require_existing_host_dir.return_value = ("/data/share", Path(tmp))
                share = ws.WebdavShare(Path(tmp), sandbox, "rclone")
                stack.enter_context(mock.patch.object(share, "_prepare_tls", return_value=("cert", "key")))
                if os.name == "posix":
                    stack.enter_context(mock.patch.object(ws, "resolve_data_owner_identity",
                                                          return_value=(os.getuid(), os.getgid(), [])))
                sock = stack.enter_context(mock.patch.object(ws.socket, "socket"))
                sock.return_value.__enter__.return_value.connect_ex.return_value = 1
                proc = stack.enter_context(mock.patch.object(ws.subprocess, "Popen")).return_value
                proc.poll.return_value = rc
                stack.enter_context(mock.patch.object(ws.time, "monotonic", side_effect=[0, 0, 8]))
                log = stack.enter_context(mock.patch.object(ws, "_log"))
                status = share.configure({"enabled": True, "directory": "/data/share",
                                          "username": "test", "password": "secret-fixture"})
                self.assertFalse(status["running"])
                self.assertIn("HTTPS 共享启动失败", status["error"])
                log.assert_called_once()
                self.assertEqual((log.call_args.kwargs["reason"], log.call_args.kwargs["rc"]), (reason, rc))
                self.assertNotIn("secret-fixture", repr(log.call_args))
                self.assertEqual(proc.terminate.call_count, int(rc is None))

    def test_webdav_remote_verify_share_certificate_enforces_tls_v1_2(self) -> None:
        from adapters.webdav.runtime.backend.webdav_remote import _verify_share_certificate

        fake_ctx = mock.MagicMock()
        fake_ctx.verify_flags = 0
        with (
            mock.patch("adapters.webdav.runtime.backend.webdav_remote.ssl.create_default_context", return_value=fake_ctx),
            mock.patch("adapters.webdav.runtime.backend.webdav_remote.socket.create_connection") as create_conn,
        ):
            sock_obj = mock.MagicMock()
            create_conn.return_value.__enter__.return_value = sock_obj
            _verify_share_certificate({"certificatePem": "PEM", "port": 5006}, "dav.example.com")
        self.assertEqual(fake_ctx.minimum_version, ssl.TLSVersion.TLSv1_2)
        fake_ctx.wrap_socket.assert_called_once_with(sock_obj, server_hostname="dav.example.com")

    def test_webdav_legacy_settings_state_file_ignored_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            state_dir = work / "state"
            pool_mount = work / "pool"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir.mkdir(parents=True)
            (state_dir / "webdav-state.json").write_text(
                json.dumps(
                    {
                        "httpsEnabled": False,
                        "httpsPort": 5006,
                        "readOnlyGuest": True,
                        "connections": [],
                        "tasks": [],
                    }
                ),
                encoding="utf-8",
            )
            wd = WebdavBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            try:
                status = wd.get_status()
                self.assertTrue(status["ok"])
                self.assertNotIn("settings", status)
            finally:
                wd.close()


if __name__ == "__main__":
    unittest.main()
