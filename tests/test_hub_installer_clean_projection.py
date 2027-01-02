"""Hub installer clean-mode tiers, native projection lifecycle, and official-app catalog status tests."""

from __future__ import annotations

import contextlib
import http.cookiejar
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from hub import cli as hub_cli
from hub.installer import (
    HubError,
    HubInstaller,
)
from hub.server import HubWebServer
from tests._helpers import (
    full_catalog_fixture,
    json_request,
    start_test_server,
)


from tests.helpers.hub_core_fixtures import seed_docker_clean_fixtures


class HubInstallerCleanProjectionTest(unittest.TestCase):
    _full_catalog_dir: Path
    _full_pub_key: Path
    _signing_key: Path
    _seed_docker_clean_fixtures = staticmethod(seed_docker_clean_fixtures)

    @classmethod
    def setUpClass(cls) -> None:
        cls._full_catalog_dir, cls._full_pub_key, cls._signing_key = full_catalog_fixture()

    def test_clean_mode_tiers_sentinel_protection_and_symlink_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nas_root = Path(tmp) / "nas-root"
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=nas_root, execute_system=False)

            pool_file = nas_root / "nas/pool0/downloads/movie.mkv"
            docker_vol = nas_root / "data/docker/volumes/myvol/data.txt"
            official_state = nas_root / "data/plugin/baidupan/state/keep.txt"
            for sentinel, txt in ((pool_file, "movie"), (docker_vol, "vol"), (official_state, "official")):
                sentinel.parent.mkdir(parents=True, exist_ok=True)
                sentinel.write_text(txt, encoding="utf-8")

            with self.subTest("uninstall_clean_tiers_dockerctl"):
                inst.install("dockerctl")
                self._seed_docker_clean_fixtures(nas_root)
                self.assertEqual(inst.uninstall("dockerctl")["cleanedPaths"], [])
                self.assertTrue((nas_root / "data/backup/plugins/dockerctl/state/ui.json").is_file())

                inst.install("dockerctl")
                self.assertEqual(inst.uninstall("dockerctl", clean_mode="config")["cleanedPaths"], ["/data/backup/plugins/dockerctl/state"])
                self.assertFalse((nas_root / "data/backup/plugins/dockerctl/state").exists())
                self.assertTrue((nas_root / "data/backup/plugins/dockerctl/compose/app/c.yaml").is_file())
                self.assertTrue((nas_root / "data/plugin/dockerctl/bin/docker-compose").is_file())

                inst.install("dockerctl")
                self._seed_docker_clean_fixtures(nas_root)
                self.assertEqual(
                    inst.uninstall("dockerctl", clean_mode="all")["cleanedPaths"],
                    ["/data/backup/plugins/dockerctl/state", "/data/backup/plugins/dockerctl/compose", "/data/plugin/dockerctl/bin"],
                )
                self.assertFalse((nas_root / "data/plugin/dockerctl/bin").exists())

            recording = nas_root / "nas/pool0/u10001/data/cameras/lobby.mp4"
            recording.parent.mkdir(parents=True)
            recording.write_bytes(b"recorded media")
            for mode in ("none", "config", "all"):
                with self.subTest(nvr_uninstall=mode):
                    inst.install("nvr")
                    unit = (nas_root / "etc/systemd/system/xiaomi-nvr.service").read_text(encoding="utf-8")
                    self.assertIn("--install-state /data/plugin/plugin-hub/state/nvr.json", unit)
                    config = nas_root / "data/backup/plugins/nvr/state/plugin-config.json"
                    config.parent.mkdir(parents=True, exist_ok=True)
                    config.write_text('{"recordingDir":"cameras"}', encoding="utf-8")
                    result = inst.uninstall("nvr", clean_mode=mode)
                    self.assertEqual(result["cleanedPaths"], [] if mode == "none" else ["/data/backup/plugins/nvr/state"])
                    self.assertEqual(config.exists(), mode == "none")
                    self.assertEqual(recording.read_bytes(), b"recorded media")

            with self.subTest("motrix_qbittorrent_and_devicemanager_clean_targets"):
                inst.install("motrix")
                for rel in ("data/backup/plugins/motrix/state/t.json", "data/plugin/motrix/engine-config/aria2.conf"):
                    p = nas_root / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text("x", encoding="utf-8")
                self.assertEqual(inst.uninstall("motrix", clean_mode="all")["cleanedPaths"], ["/data/backup/plugins/motrix/state", "/data/plugin/motrix/engine-config"])
                self.assertEqual(inst._resolve_clean_targets("qbittorrent", "config"), ["/data/backup/plugins/qbittorrent/state", "/data/plugin/qbittorrent/engine-config"])

                inst.install("devicemanager")
                dm_cfg = nas_root / "data/plugin/xiaomi-device-manager/state/config.json"
                dm_cfg.parent.mkdir(parents=True, exist_ok=True)
                dm_cfg.write_text("{}", encoding="utf-8")
                self.assertEqual(inst.uninstall("devicemanager", clean_mode="config")["cleanedPaths"], ["/data/plugin/xiaomi-device-manager/state"])

            self.assertEqual(pool_file.read_text(encoding="utf-8"), "movie")
            self.assertEqual(docker_vol.read_text(encoding="utf-8"), "vol")
            self.assertEqual(official_state.read_text(encoding="utf-8"), "official")

            inst.install("dockerctl")
            self._seed_docker_clean_fixtures(nas_root)
            with self.subTest("clean_install_rollback_restores_backed_up_config"):
                private = nas_root / "data/backup/plugins/dockerctl/state"
                private.chmod(0o700)
                config = private / "ui.json"
                config.chmod(0o600)
                inst_sys = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=nas_root, execute_system=True)
                cmds: list[list[str]] = []
                def _fail_re(cmd: list[str]) -> None:
                    cmds.append(list(cmd))
                    if cmd[:2] == ["systemctl", "restart"]:
                        raise HubError("restart fail")
                with (
                    patch.object(inst_sys, "_unit_query", return_value=False),
                    patch.object(inst_sys, "_run_cmd", side_effect=_fail_re),
                    patch.object(inst_sys, "_run_cmd_best_effort", side_effect=lambda c: cmds.append(list(c))),
                ):
                    with self.assertRaisesRegex(HubError, "restart fail"):
                        inst_sys.install("dockerctl", clean_mode="config")
                self.assertLess(cmds.index(["systemctl", "stop", "xiaomi-dockerctl.service"]), cmds.index(["systemctl", "restart", "xiaomi-dockerctl.service"]))
                self.assertEqual((private / "ui.json").read_text(encoding="utf-8"), '{"theme":"dark"}')
                if os.name == "posix":
                    self.assertEqual(private.stat().st_mode & 0o777, 0o700)
                    self.assertEqual(config.stat().st_mode & 0o777, 0o600)

            with self.subTest("invalid_clean_mode_paths_and_symlink_guards"):
                with self.assertRaisesRegex(HubError, "Invalid cleanMode"):
                    inst.uninstall("dockerctl", clean_mode="bogus")
                for bad in ("rel/p", "/data/plugin/dockerctl/../etc", "/nas/pool0/downloads", "/data/docker/volumes", "/etc/passwd"):
                    with self.assertRaises(HubError):
                        inst._verify_safe_clean_target(bad)
                orig_is_link = Path.is_symlink
                target_st = nas_root / "data/backup/plugins/dockerctl/state"
                with patch.object(Path, "is_symlink", autospec=True, side_effect=lambda s: True if s == target_st else orig_is_link(s)):
                    with self.assertRaisesRegex(HubError, "Refusing symlink in clean target path"):
                        inst.uninstall("dockerctl", clean_mode="config")
                self.assertTrue((target_st / "ui.json").is_file())


    def test_clean_mode_cli_flags_and_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nas_root = Path(tmp) / "nas-root"
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=nas_root, execute_system=False)
            inst.install("dockerctl")
            self._seed_docker_clean_fixtures(nas_root)

            base_argv = ["--catalog-dir", str(self._full_catalog_dir), "--public-key", str(self._full_pub_key), "--user-id", "u10001", "--root", str(nas_root), "--no-system"]
            with self.assertRaises(SystemExit) as cm:
                hub_cli.main([*base_argv, "install", "dockerctl", "--clean-config", "--clean-all"])
            self.assertEqual(cm.exception.code, 2)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(hub_cli.main([*base_argv, "uninstall", "dockerctl", "--clean-all"]), 0)
            self.assertEqual(json.loads(buf.getvalue())["cleanMode"], "all")


    def test_clean_mode_http_api_confirm_gate_and_engine_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            http_root = Path(tmp) / "http-nas"
            installer = HubInstaller(
                self._full_catalog_dir, self._full_pub_key, "u10001", root=http_root, execute_system=False,
                engine_container_checker=lambda pid: (pid == "qbittorrent", "The managed qBittorrent container exists"),
            )
            password = "installer-test-password"
            srv = HubWebServer(("127.0.0.1", 0), installer=installer, trusted_proxy=False)
            srv.lan_auth.reset_password(password)
            start_test_server(srv)
            try:
                base_url = f"http://127.0.0.1:{srv.server_address[1]}"
                opener = http.cookiejar.CookieJar()
                open_fn = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(opener)).open
                _, auth, _ = json_request(open_fn, f"{base_url}/api/auth/login", {"userId": "u10001", "password": password})
                hdrs = {"X-Hub-Session": auth["sessionToken"], "X-CSRF-Token": auth["csrfToken"]}

                st, b, _ = json_request(open_fn, f"{base_url}/api/install", {"id": "dockerctl", "cleanMode": "config"}, headers=hdrs)
                self.assertEqual((st, b.get("errorCode")), (409, "CLEAN_CONFIRM_REQUIRED"))
                st, b, _ = json_request(open_fn, f"{base_url}/api/uninstall", {"id": "dockerctl", "cleanMode": "config", "confirmClean": "yes"}, headers=hdrs)
                self.assertEqual((st, b.get("errorCode")), (400, "INVALID_REQUEST"))

                self._seed_docker_clean_fixtures(http_root)
                st, b, _ = json_request(open_fn, f"{base_url}/api/install", {"id": "dockerctl", "cleanMode": "config", "confirmClean": True}, headers=hdrs)
                self.assertEqual((st, b["ok"], b["cleanMode"]), (200, True, "config"))
                self.assertFalse((http_root / "data/backup/plugins/dockerctl/state").exists())
                self.assertTrue((http_root / "data/backup/plugins/dockerctl/compose/app/c.yaml").is_file())

                self._seed_docker_clean_fixtures(http_root)
                st, b, _ = json_request(open_fn, f"{base_url}/api/uninstall", {"id": "dockerctl", "cleanMode": "all", "confirmClean": True}, headers=hdrs)
                self.assertEqual((st, b["ok"], b["cleanMode"]), (200, True, "all"))
                self.assertFalse((http_root / "data/plugin/dockerctl/bin").exists())

                installer.install("qbittorrent")
                for action in ("install", "uninstall"):
                    with self.subTest(action=action):
                        st, b, _ = json_request(open_fn, f"{base_url}/api/{action}", {"id": "qbittorrent", "cleanMode": "config", "confirmClean": True}, headers=hdrs)
                        self.assertEqual((st, b.get("errorCode")), (409, "ENGINE_CONTAINER_EXISTS"))
            finally:
                srv.shutdown()
                srv.server_close()


    def test_download_clean_config_guards_against_existing_engine_container(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            nas_root = work / "nas-root"
            container_present = [True]
            inst = HubInstaller(
                self._full_catalog_dir,
                self._full_pub_key,
                "u10001",
                root=nas_root,
                execute_system=False,
                engine_container_checker=lambda pid: (
                    container_present[0],
                    f"检测到受管下载引擎容器 xiaomi-hub-{pid} 仍存在，请先卸载容器" if container_present[0] else "",
                ),
            )
            inst.install("qbittorrent")
            qb_state = nas_root / "data/backup/plugins/qbittorrent/state/qbittorrent-webui-credentials.json"
            qb_conf = nas_root / "data/plugin/qbittorrent/engine-config/qBittorrent/qBittorrent.conf"
            for p, content in ((qb_state, '{"password":"pw"}'), (qb_conf, "[Preferences]\n")):
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")

            with self.subTest("install_and_uninstall_refuse_config_clean_while_container_exists"):
                for op in ("install", "uninstall"):
                    with self.assertRaises(HubError) as ctx:
                        getattr(inst, op)("qbittorrent", clean_mode="config")
                    self.assertEqual(ctx.exception.code, "ENGINE_CONTAINER_EXISTS")
                self.assertEqual(qb_state.read_text(encoding="utf-8"), '{"password":"pw"}')
                self.assertEqual(qb_conf.read_text(encoding="utf-8"), "[Preferences]\n")
                self.assertTrue((nas_root / "etc/systemd/system/xiaomi-qbittorrent.service").is_file())

            with self.subTest("default_none_mode_still_succeeds_and_clean_succeeds_after_container_removed"):
                self.assertEqual(inst.install("qbittorrent", clean_mode="none")["ok"], True)
                container_present[0] = False
                res_un = inst.uninstall("qbittorrent", clean_mode="config")
                self.assertEqual(res_un["cleanedPaths"], ["/data/backup/plugins/qbittorrent/state", "/data/plugin/qbittorrent/engine-config"])
                self.assertFalse(qb_conf.exists())

            with self.subTest("execute_system_docker_inspect_ps_volume_and_daemon_down_guards"):
                sys_root = work / "sys-nas"
                inst_sys = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=sys_root, execute_system=True, docker_bin="/data/docker/docker")
                mx_cfg = sys_root / "data/plugin/motrix/engine-config/aria2.conf"
                mx_cfg.parent.mkdir(parents=True, exist_ok=True)
                mx_cfg.write_text("rpc-secret=x\n", encoding="utf-8")

                # 1) docker inspect rc=0 -> ENGINE_CONTAINER_EXISTS
                with patch("hub.installer.subprocess.run", return_value=subprocess.CompletedProcess(["docker"], 0, "[{}]", "")):
                    with self.assertRaises(HubError) as ctx_insp:
                        inst_sys._ensure_clean_targets_not_in_use("motrix", "config")
                    self.assertEqual(ctx_insp.exception.code, "ENGINE_CONTAINER_EXISTS")

                # 2) docker inspect No such, docker ps --filter volume returns container -> ENGINE_CONTAINER_EXISTS
                def _ps_hit(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                    if cmd[1] == "inspect":
                        return subprocess.CompletedProcess(cmd, 1, "", "Error: No such object: xiaomi-hub-motrix")
                    self.assertIn("volume=/data/plugin/motrix/engine-config", cmd)
                    return subprocess.CompletedProcess(cmd, 0, "xiaomi-hub-motrix\n", "")

                with patch("hub.installer.subprocess.run", side_effect=_ps_hit):
                    with self.assertRaises(HubError) as ctx_ps:
                        inst_sys._ensure_clean_targets_not_in_use("motrix", "config")
                    self.assertEqual(ctx_ps.exception.code, "ENGINE_CONTAINER_EXISTS")

                def _descendant_mount(cmd: list[str], **_kw: object):
                    if cmd[1] == "inspect" and cmd[-1] == "xiaomi-hub-motrix":
                        return subprocess.CompletedProcess(cmd, 1, "", "Error: No such object")
                    if cmd[1] == "ps" and "--filter" in cmd:
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    if cmd[1] == "ps":
                        return subprocess.CompletedProcess(cmd, 0, "abc123\n", "")
                    return subprocess.CompletedProcess(cmd, 0, json.dumps([{"Mounts":[{"Source":"/data/plugin/motrix/engine-config/subdir"}]}]), "")
                with patch("hub.installer.subprocess.run", side_effect=_descendant_mount):
                    with self.assertRaises(HubError) as ctx_desc:
                        inst_sys._ensure_clean_targets_not_in_use("motrix", "config")
                    self.assertEqual(ctx_desc.exception.code, "ENGINE_CONTAINER_EXISTS")

                # 3) Docker daemon unavailable with existing engine-config -> fail-closed ENGINE_CONTAINER_CHECK_FAILED
                with patch("hub.installer.subprocess.run", return_value=subprocess.CompletedProcess(["docker"], 1, "", "Cannot connect to the Docker daemon")):
                    with self.assertRaises(HubError) as ctx_df:
                        inst_sys._ensure_clean_targets_not_in_use("motrix", "config")
                    self.assertEqual((ctx_df.exception.code, ctx_df.exception.status_code), ("ENGINE_CONTAINER_CHECK_FAILED", 409))

                # 4) Missing docker binary or FileNotFoundError fail-closed with artifacts, allowed without artifacts
                with patch.object(inst_sys, "_resolve_docker_bin", return_value=None):
                    with self.assertRaises(HubError) as ctx_no_bin:
                        inst_sys._ensure_clean_targets_not_in_use("motrix", "config")
                    self.assertEqual((ctx_no_bin.exception.code, ctx_no_bin.exception.status_code), ("ENGINE_CONTAINER_CHECK_FAILED", 409))
                with patch("hub.installer.subprocess.run", side_effect=FileNotFoundError("docker")):
                    with self.assertRaises(HubError) as ctx_fnf:
                        inst_sys._ensure_clean_targets_not_in_use("motrix", "config")
                    self.assertEqual((ctx_fnf.exception.code, ctx_fnf.exception.status_code), ("ENGINE_CONTAINER_CHECK_FAILED", 409))

                # 5) Second-stage docker ps timeout or non-zero exit code fail-closed with artifacts
                def _ps_timeout(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                    if cmd[1] == "inspect":
                        return subprocess.CompletedProcess(cmd, 1, "", "Error: No such object: xiaomi-hub-motrix")
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=10)

                def _ps_nonzero(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                    if cmd[1] == "inspect":
                        return subprocess.CompletedProcess(cmd, 1, "", "Error: No such object: xiaomi-hub-motrix")
                    return subprocess.CompletedProcess(cmd, 1, "", "permission denied")

                for side_fx in (_ps_timeout, _ps_nonzero):
                    with patch("hub.installer.subprocess.run", side_effect=side_fx):
                        with self.assertRaises(HubError) as ctx_ps2:
                            inst_sys._ensure_clean_targets_not_in_use("motrix", "config")
                        self.assertEqual((ctx_ps2.exception.code, ctx_ps2.exception.status_code), ("ENGINE_CONTAINER_CHECK_FAILED", 409))

                # Without engine-config or managed-engine.json, missing docker/failed ps does not block clean
                inst_clean_empty = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=work / "empty-dl-sys", execute_system=True, docker_bin="/data/docker/docker")
                with patch.object(inst_clean_empty, "_resolve_docker_bin", return_value=None):
                    inst_clean_empty._ensure_clean_targets_not_in_use("motrix", "config")

            with self.subTest("post_stop_recheck_aborts_toctou_container_in_install_and_uninstall"):
                toctou_root = work / "toctou-nas"
                HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=toctou_root, execute_system=False).install("motrix")
                mx_state = toctou_root / "data/backup/plugins/motrix/state/t.json"
                mx_conf = toctou_root / "data/plugin/motrix/engine-config/aria2.conf"
                for p, content in ((mx_state, '{"ok":true}'), (mx_conf, "rpc-secret=x\n")):
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(content, encoding="utf-8")

                for initial_active in (True, False):
                    container_appeared = [False]
                    cmds: list[list[str]] = []
                    active_state = [initial_active]

                    def _spy_cmd(cmd: list[str]) -> None:
                        cmds.append(list(cmd))
                        if cmd == ["systemctl", "stop", "motrix-web-proxy.service"]:
                            active_state[0] = False
                            container_appeared[0] = True

                    def _spy_query(subcmd: str, _unit: str) -> bool:
                        return active_state[0] if subcmd == "is-active" else True

                    inst_toctou = HubInstaller(
                        self._full_catalog_dir,
                        self._full_pub_key,
                        "u10001",
                        root=toctou_root,
                        execute_system=True,
                        engine_container_checker=lambda pid: (
                            container_appeared[0],
                            f"检测到受管下载引擎容器 xiaomi-hub-{pid} 仍存在" if container_appeared[0] else "",
                        ),
                    )
                    with (
                        patch.object(inst_toctou, "_run_cmd", side_effect=_spy_cmd),
                        patch.object(inst_toctou, "_run_cmd_best_effort", side_effect=lambda c: cmds.append(list(c))),
                        patch.object(inst_toctou, "_unit_query", side_effect=_spy_query),
                    ):
                        with self.assertRaises(HubError) as ctx_un:
                            inst_toctou.uninstall("motrix", clean_mode="config")
                    self.assertEqual((ctx_un.exception.code, ctx_un.exception.status_code), ("ENGINE_CONTAINER_EXISTS", 409))
                    self.assertNotIn(["systemctl", "disable", "--now", "motrix-web-proxy.service"], cmds)
                    if initial_active:
                        self.assertIn(["systemctl", "restart", "motrix-web-proxy.service"], cmds)
                    else:
                        self.assertNotIn(["systemctl", "restart", "motrix-web-proxy.service"], cmds)
                    self.assertTrue((toctou_root / "etc/systemd/system/motrix-web-proxy.service").is_file())
                    self.assertEqual(mx_state.read_text(encoding="utf-8"), '{"ok":true}')
                    self.assertEqual(mx_conf.read_text(encoding="utf-8"), "rpc-secret=x\n")

                # install(..., clean_mode="config") post-stop recheck aborts & rolls back service
                install_appeared = [False]
                install_cmds: list[list[str]] = []

                def _spy_install_cmd(cmd: list[str]) -> None:
                    install_cmds.append(list(cmd))
                    if cmd == ["systemctl", "stop", "motrix-web-proxy.service"]:
                        install_appeared[0] = True

                inst_race = HubInstaller(
                    self._full_catalog_dir,
                    self._full_pub_key,
                    "u10001",
                    root=toctou_root,
                    execute_system=True,
                    engine_container_checker=lambda pid: (
                        install_appeared[0],
                        f"检测到受管下载引擎容器 xiaomi-hub-{pid} 仍存在" if install_appeared[0] else "",
                    ),
                )
                with (
                    patch.object(inst_race, "_run_cmd", side_effect=_spy_install_cmd),
                    patch.object(inst_race, "_run_cmd_best_effort", side_effect=lambda c: install_cmds.append(list(c))),
                    patch.object(inst_race, "_unit_query", side_effect=lambda sub, _u: sub == "is-enabled"),
                ):
                    with self.assertRaises(HubError) as ctx_in:
                        inst_race.install("motrix", clean_mode="config")
                self.assertEqual((ctx_in.exception.code, ctx_in.exception.status_code), ("ENGINE_CONTAINER_EXISTS", 409))
                self.assertIn(["systemctl", "restart", "motrix-web-proxy.service"], install_cmds)
                self.assertEqual(mx_state.read_text(encoding="utf-8"), '{"ok":true}')
                self.assertEqual(mx_conf.read_text(encoding="utf-8"), "rpc-secret=x\n")


    def test_native_projection_lifecycle_plugin_info_storage_and_clear_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            nas_root = work / "nas"
            (nas_root / "nas/pool0/u10001/data/huge-cloud").mkdir(parents=True)
            # Large pool file must NEVER be counted in plugin storage breakdown
            (nas_root / "nas/pool0/u10001/data/huge-cloud/movie.bin").write_bytes(b"X" * 5_000_000)

            inst = HubInstaller(
                self._full_catalog_dir,
                self._full_pub_key,
                "u10001",
                root=nas_root,
                execute_system=False,
                container_storage_inspector=lambda pid: (
                    {
                        "present": True,
                        "name": f"xiaomi-hub-{pid}",
                        "state": "running",
                        "status": "Up 2 hours",
                        "sizeText": "18.4MB (virtual 210MB)",
                        "note": "该受管下载引擎容器归属本插件管理",
                    }
                    if pid == "qbittorrent"
                    else None
                ),
            )
            inst.install("dockerctl")
            inst.install("qbittorrent")

            with self.subTest("default_unprojected_toggle_upgrade_restore_and_uninstall"):
                self.assertEqual(json.loads(inst.native_projections_file.read_text(encoding="utf-8")), {})
                dk_pkg = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
                self.assertEqual((dk_pkg["nativeProjected"], dk_pkg["nativeProjectionAvailable"], dk_pkg["nativeProjectionKey"]), (False, True, None))

                with patch.object(inst, "sync_native_projections", side_effect=OSError("write failed")):
                    with self.assertRaises(OSError):
                        inst.set_native_projection("dockerctl", enabled=True)
                self.assertFalse(inst.list_native_projections()["dockerctl"]["nativeProjected"])
                self.assertEqual(json.loads(inst.native_projections_file.read_text(encoding="utf-8")), {})

                res_pin = inst.set_native_projection("dockerctl", enabled=True)
                self.assertEqual((res_pin["nativeProjected"], res_pin["nativeProjectionKey"]), (True, "xmhubdockerctl"))
                proj_doc = json.loads(inst.native_projections_file.read_text(encoding="utf-8"))
                self.assertIn("xmhubdockerctl", proj_doc)
                self.assertEqual(proj_doc["xmhubdockerctl"]["icon"], f"/icon/dockerctl.icon?v={dk_pkg['version']}")

                # Upgrade an already pinned installation that still has the old public key.
                old_descriptor = proj_doc["xmhubdockerctl"]
                old_descriptor["info"]["plugin"] = "xmhub_dockerctl"
                old_descriptor["icon"] = "/icon/dockerctl.icon"
                inst.native_projections_file.write_text(json.dumps({"xmhub_dockerctl": old_descriptor}), encoding="utf-8")
                inst.install("dockerctl", clean_mode="none")
                dk_after_upg = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
                self.assertTrue(dk_after_upg["nativeProjected"])
                upgraded = json.loads(inst.native_projections_file.read_text(encoding="utf-8"))
                self.assertEqual(set(upgraded), {"xmhubdockerctl"})
                self.assertEqual(upgraded["xmhubdockerctl"]["info"]["id"], old_descriptor["info"]["id"])
                self.assertEqual(upgraded["xmhubdockerctl"]["icon"], f"/icon/dockerctl.icon?v={dk_after_upg['version']}")

                # Simulate reboot icon loss and restore_managed regeneration
                icon_file = nas_root / "data/plugin/www/icon/dockerctl.icon"
                icon_file.unlink()
                inst.native_projections_file.write_text("{}", encoding="utf-8")
                self.assertTrue(inst.restore_managed()["ok"])
                self.assertTrue(icon_file.is_file())
                self.assertIn("xmhubdockerctl", json.loads(inst.native_projections_file.read_text(encoding="utf-8")))

                # CLI projection & info
                cli_list = io.StringIO()
                with patch("sys.stdout", cli_list):
                    rc_l = hub_cli.main([
                        "--catalog-dir", str(self._full_catalog_dir),
                        "--public-key", str(self._full_pub_key),
                        "--user-id", "u10001", "--root", str(nas_root), "--no-system",
                        "projection", "list",
                    ])
                self.assertEqual(rc_l, 0)
                self.assertTrue(json.loads(cli_list.getvalue())["projections"]["dockerctl"]["nativeProjected"])
                rc_dis = hub_cli.main([
                    "--catalog-dir", str(self._full_catalog_dir),
                    "--public-key", str(self._full_pub_key),
                    "--user-id", "u10001", "--root", str(nas_root), "--no-system",
                    "projection", "disable", "dockerctl",
                ])
                self.assertEqual(rc_dis, 0)
                self.assertEqual(json.loads(inst.native_projections_file.read_text(encoding="utf-8")), {})

                inst.set_native_projection("dockerctl", enabled=True)
                inst.install("dockerctl", clean_mode="config")
                self.assertEqual(json.loads(inst.native_projections_file.read_text(encoding="utf-8")), {})

                inst.set_native_projection("dockerctl", enabled=True)
                inst.uninstall("dockerctl")
                self.assertEqual(json.loads(inst.native_projections_file.read_text(encoding="utf-8")), {})

            with self.subTest("android_style_storage_breakdown_clear_cache_and_external_isolation"):
                inst.install("dockerctl")
                dk_rel_cache = next((nas_root / "data/plugin/dockerctl/releases").iterdir()) / "runtime/__pycache__"
                dk_rel_cache.mkdir(parents=True, exist_ok=True)
                (dk_rel_cache / "srv.pyc").write_bytes(b"C" * 1234)
                dk_state_dir = nas_root / "data/backup/plugins/dockerctl/state"
                (dk_state_dir / "cache").mkdir(parents=True, exist_ok=True)
                (dk_state_dir / "cache/probe.bin").write_bytes(b"P" * 500)
                active_tmp = dk_state_dir / ".active.tmp"
                active_tmp.write_bytes(b"A" * 150)
                stale_tmp = dk_state_dir / "transient.tmp"
                stale_tmp.write_bytes(b"T" * 200)
                old_ts = time.time() - 7200
                os.utime(stale_tmp, (old_ts, old_ts))
                (dk_state_dir / "settings.json").write_bytes(b"{}" * 50)
                nested_data = dk_state_dir / "profiles/cache"
                nested_data.mkdir(parents=True)
                (nested_data / "saved").write_bytes(b"P" * 42)
                dk_cmp = nas_root / "data/backup/plugins/dockerctl/compose/demo"
                dk_cmp.mkdir(parents=True, exist_ok=True)
                (dk_cmp / "compose.yaml").write_bytes(b"Y" * 300)
                dk_bin = nas_root / "data/plugin/dockerctl/bin"
                dk_bin.mkdir(parents=True, exist_ok=True)
                (dk_bin / "docker-compose").write_bytes(b"B" * 400)

                dk_info = inst.plugin_info("dockerctl")
                self.assertIsNone(dk_info["storage"]["managedContainer"])
                self.assertEqual(dk_info["storage"]["cacheBytes"], 1234 + 500 + 200)
                self.assertNotIn("/data/backup/plugins/dockerctl/state/.active.tmp", dk_info["storage"]["cachePaths"])
                self.assertIn("/data/backup/plugins/dockerctl/state/transient.tmp", dk_info["storage"]["cachePaths"])
                self.assertIn("/data/plugin/dockerctl/bin", dk_info["storage"]["dataPaths"])
                self.assertNotIn("/data/plugin/dockerctl/bin", dk_info["storage"]["appPaths"])
                self.assertEqual(dk_info["storage"]["dataBytes"], 100 + 150 + 300 + 400 + 42)
                self.assertGreater(dk_info["storage"]["appBytes"], 0)
                self.assertLess(dk_info["storage"]["totalBytes"], 5_000_000)

                cleared = inst.clear_plugin_cache("dockerctl")
                self.assertEqual((cleared["ok"], cleared["freedBytes"]), (True, 1934))
                self.assertIn("/data/backup/plugins/dockerctl/state/transient.tmp", cleared["removedPaths"])
                self.assertNotIn("/data/backup/plugins/dockerctl/state/.active.tmp", cleared["removedPaths"])
                self.assertTrue(active_tmp.is_file())
                self.assertFalse(stale_tmp.exists())
                self.assertEqual(cleared["plugin"]["storage"]["cacheBytes"], 0)
                self.assertTrue((dk_state_dir / "settings.json").is_file())
                self.assertTrue((dk_cmp / "compose.yaml").is_file())
                self.assertTrue((dk_bin / "docker-compose").is_file())
                self.assertTrue((inst.ui_cache_dir / "dockerctl/index.html").is_file())

                os.utime(active_tmp, (old_ts, old_ts))
                self.assertEqual(inst.plugin_info("dockerctl")["storage"]["cacheBytes"], 150)
                cleared_aged = inst.clear_plugin_cache("dockerctl")
                self.assertEqual((cleared_aged["ok"], cleared_aged["freedBytes"]), (True, 150))
                self.assertIn("/data/backup/plugins/dockerctl/state/.active.tmp", cleared_aged["removedPaths"])
                self.assertFalse(active_tmp.exists())

                raced_tmp = dk_state_dir / "raced.tmp"
                raced_tmp.write_bytes(b"R" * 90)
                os.utime(raced_tmp, (old_ts, old_ts))
                orig_verify_clean = inst._verify_safe_clean_target

                def _refresh_before_delete(posix_p: str) -> Path:
                    verified = orig_verify_clean(posix_p)
                    if posix_p.endswith("/raced.tmp"):
                        os.utime(verified, None)
                    return verified

                with patch.object(inst, "_verify_safe_clean_target", side_effect=_refresh_before_delete):
                    cleared_raced = inst.clear_plugin_cache("dockerctl")
                self.assertEqual((cleared_raced["ok"], cleared_raced["freedBytes"], cleared_raced["removedPaths"]), (True, 0, []))
                self.assertTrue(raced_tmp.is_file())

                engine_data = nas_root / "data/plugin/qbittorrent/engine-config/__pycache__"
                engine_data.mkdir(parents=True)
                saved = engine_data / "saved"
                saved.write_bytes(b"keep")
                qb_info = inst.plugin_info("qbittorrent")
                self.assertTrue(qb_info["storage"]["managedContainer"]["present"])
                self.assertEqual(qb_info["storage"]["managedContainer"]["name"], "xiaomi-hub-qbittorrent")
                self.assertEqual(inst.clear_plugin_cache("qbittorrent")["freedBytes"], 0)
                self.assertEqual(saved.read_bytes(), b"keep")

                with (
                    patch.object(inst, "_container_storage_inspector", None),
                    patch.object(inst, "execute_system", True),
                    patch.object(inst, "_resolve_docker_bin", return_value="docker"),
                    patch("hub.installer.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "")) as ps,
                ):
                    self.assertFalse(inst._inspect_managed_container_storage("qbittorrent")["present"])
                    args = ps.call_args.args[0]
                    filters = {args[i + 1] for i, arg in enumerate(args) if arg == "--filter"}
                    self.assertEqual(filters, {
                        "name=^/xiaomi-hub-qbittorrent$",
                        "label=com.xiaomi-nas-plugin-hub.managed=true",
                        "label=com.xiaomi-nas-plugin-hub.provider=qbittorrent",
                    })

                # External plugin read-only behavior
                reg_doc = inst.registry.load()
                reg_doc["webdav"] = {"status": "running", "info": {"plugin": "webdav", "name": "External WebDAV", "version": "0.1.0"}}
                inst.registry.registry_path.write_text(json.dumps(reg_doc), encoding="utf-8")
                wd_info = inst.plugin_info("webdav")
                self.assertEqual((wd_info["status"], wd_info["managed"], wd_info["storage"], wd_info["canClearCache"]), ("external", False, None, False))
                with self.assertRaises(HubError) as ctx_ext:
                    inst.clear_plugin_cache("webdav")
                self.assertEqual(ctx_ext.exception.code, "PLUGIN_NOT_MANAGED")
                with self.assertRaises(HubError) as ctx_proj:
                    inst.set_native_projection("webdav", enabled=True)
                self.assertEqual(ctx_proj.exception.code, "PLUGIN_NOT_INSTALLED")

            with self.subTest("entry_missing_projection_consistency"):
                self.assertFalse(inst.community_only)
                inst.registry.remove_plugin("dockerctl")
                dk_em = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
                self.assertEqual(dk_em["status"], "entry_missing")
                self.assertIsNone(dk_em["entryUrl"])
                self.assertTrue(dk_em["nativeProjectionAvailable"])
                self.assertTrue(inst.list_native_projections()["dockerctl"]["supported"])

                res_em = inst.set_native_projection("dockerctl", enabled=True)
                self.assertEqual((res_em["ok"], res_em["nativeProjected"], res_em["nativeProjectionKey"]), (True, True, "xmhubdockerctl"))
                dk_em_after = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
                self.assertEqual(
                    (dk_em_after["status"], dk_em_after["entryUrl"], dk_em_after["nativeProjectionAvailable"], dk_em_after["nativeProjected"], dk_em_after["nativeProjectionKey"]),
                    ("entry_missing", None, True, True, "xmhubdockerctl"),
                )
                dk_info_em = inst.plugin_info("dockerctl")
                self.assertEqual(
                    (dk_info_em["status"], dk_info_em["nativeProjectionAvailable"], dk_info_em["nativeProjected"], dk_info_em["nativeProjectionKey"]),
                    ("entry_missing", True, True, "xmhubdockerctl"),
                )
                self.assertIn("xmhubdockerctl", json.loads(inst.native_projections_file.read_text(encoding="utf-8")))


    def test_catalog_status_official_apps_monitoring_and_uninstalled_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            nas_root = work / "nas-official"
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps(
                    {
                        "xunlei": {"status": "running", "install": True, "enable": False, "info": {"id": 1001, "name": "迅雷下载", "version": "3.18.2", "system": True}},
                        "baidupan": {"status": "stopped", "install": True, "enable": True, "info": {"id": 1002, "name": "百度网盘", "version": "2.4.0", "system": False}},
                        "photo_sync": {"status": "", "install": True, "info": {"id": 1003, "name": "相册助手"}},
                        "disabled_tool": {"status": "disabled", "install": True, "enable": False, "info": {"id": 1004, "name": "已停用组件"}},
                        "opt_false": {"status": "running", "install": False, "info": {"id": 1005, "name": "未装布尔"}},
                        "opt_zero": {"status": "stopped", "install": 0, "info": {"id": 1006, "name": "未装数字"}},
                        "opt_status_uninst": {"status": "uninstalled", "info": {"id": 1007, "name": "已卸载状态"}},
                        "opt_status_not": {"status": "not_installed", "info": {"id": 1008, "name": "未安装状态"}},
                        "opt_status_offline": {"status": "uninstall_offline", "info": {"id": 1009, "name": "离线卸载"}},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, user_id="u10001", root=nas_root, execute_system=False)
            official = {item["id"]: item for item in inst.catalog_status()["officialApps"]}
            self.assertEqual(set(official.keys()), {"xunlei", "baidupan", "photo_sync", "disabled_tool"})
            self.assertEqual((official["xunlei"]["healthy"], official["xunlei"]["status"], official["xunlei"]["version"], official["xunlei"]["system"]), (True, "running", "3.18.2", True))
            self.assertEqual((official["baidupan"]["healthy"], official["baidupan"]["status"], official["baidupan"]["system"]), (False, "stopped", False))
            self.assertEqual((official["photo_sync"]["healthy"], official["photo_sync"]["status"], official["photo_sync"]["system"]), (False, "unknown", False))
            self.assertEqual((official["disabled_tool"]["healthy"], official["disabled_tool"]["status"], official["disabled_tool"]["system"]), (False, "disabled", False))



if __name__ == "__main__":
    unittest.main()
