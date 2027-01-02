"""Hub installer snapshot copy/replace ownership and install/uninstall rollback recovery tests."""

from __future__ import annotations

import errno
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import hub.installer as installer_mod
from hub.installer import (
    HubError,
    HubInstaller,
    _link_or_copy_dir,
)
from hub.manifest import validate_manifest
from hub.signing import (
    SignatureError,
)
from tests._helpers import (
    build_sample_catalog,
    full_catalog_fixture,
)


class HubInstallerRollbackTest(unittest.TestCase):
    _full_catalog_dir: Path
    _full_pub_key: Path
    _signing_key: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls._full_catalog_dir, cls._full_pub_key, cls._signing_key = full_catalog_fixture()

    def test_adapter_install_rollback_aborts_on_stop_failure(self) -> None:
        for pid, service_name in (
            ("dockerctl", "xiaomi-dockerctl.service"),
            ("pcbackup", "xiaomi-pcbackup.service"),
            ("motrix", "motrix-web-proxy.service"),
        ):
            with self.subTest(plugin=pid), tempfile.TemporaryDirectory() as tmp:
                nas_root = Path(tmp) / "nas"
                inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, user_id="u10001", root=nas_root, execute_system=False)
                unit_path = nas_root / "etc/systemd/system" / service_name

                def _fail_nginx(cmd: list[str]) -> None:
                    if cmd == ["nginx", "-t"]:
                        raise HubError("nginx fail")

                with patch.object(inst, "_run_cmd", side_effect=_fail_nginx):
                    with self.assertRaises(HubError):
                        inst.install(pid)
                self.assertFalse(unit_path.exists())

                events: list[str] = []
                orig_rm = installer_mod._remove_path
                state_target = inst.state_dir / f"{pid}.json"
                orig_atomic = installer_mod.atomic_write_json

                def _spy_cmd(cmd: list[str], svc: str = service_name) -> None:
                    if cmd == ["systemctl", "restart", svc]:
                        events.append("start")
                    elif cmd == ["systemctl", "stop", svc]:
                        self.assertTrue(unit_path.exists())
                        events.append("stop")

                def _fail_state(p: Path, payload: Any, mode: int = 0o644) -> None:
                    if p == state_target:
                        events.append("state_fail")
                        raise OSError("ENOSPC")
                    orig_atomic(p, payload, mode=mode)

                with (
                    patch.object(inst, "_run_cmd", side_effect=_spy_cmd),
                    patch.object(inst, "_unit_query", return_value=False),
                    patch("hub.installer._remove_path", side_effect=lambda t: (events.append("rm_unit") if t == unit_path else None, orig_rm(t))[1]),
                    patch("hub.installer.atomic_write_json", side_effect=_fail_state),
                ):
                    with self.assertRaises(HubError):
                        inst.install(pid)
                self.assertEqual(events[:4], ["start", "state_fail", "stop", "rm_unit"])
                self.assertFalse(unit_path.exists())

                def _fail_stop(cmd: list[str], svc: str = service_name) -> None:
                    if cmd == ["systemctl", "stop", svc]:
                        raise HubError("stop timed out")

                with (
                    patch.object(inst, "_run_cmd", side_effect=_fail_stop),
                    patch("hub.installer.atomic_write_json", side_effect=_fail_state),
                ):
                    with self.assertRaisesRegex(HubError, "rollback was aborted"):
                        inst.install(pid)
                self.assertTrue(unit_path.is_file())


    @unittest.skipUnless(os.name == "posix", "POSIX snapshot ownership")
    def test_snapshot_copy_preserves_foreign_ownership_only_for_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "state", Path(tmp) / "copy"
            src.mkdir(mode=0o700)
            (src / "config").write_bytes(b"private")
            (src / "config").chmod(0o2600)
            (src / "link").symlink_to("../missing")
            uid, gid = os.geteuid() + 1, os.getegid() + 1
            lstat = Path.lstat
            def foreign_source(path):
                st = lstat(path)
                if path == src or src in path.parents:
                    return os.stat_result((*st[:4], uid, gid, *st[6:]))
                return st
            with (patch.object(Path, "lstat", foreign_source),
                  patch.object(os, "chown") as chown,
                  patch.object(os, "geteuid", return_value=0) as euid):
                installer_mod._replace_tree_or_file(src, dst, snapshot=True)
                self.assertCountEqual(
                    [(call.args[0].name, *call.args[1:], call.kwargs) for call in chown.call_args_list],
                    [(name, uid, gid, {"follow_symlinks": False}) for name in ("new", "config", "link")],
                )
                self.assertEqual((dst / "config").stat().st_mode & 0o7777, 0o2600)
                self.assertEqual(os.readlink(dst / "link"), "../missing")
                chown.reset_mock()
                installer_mod._replace_tree_or_file(src, dst)
                euid.return_value = 1000
                installer_mod._replace_tree_or_file(src, dst, snapshot=True)
                chown.assert_not_called()


    def test_snapshot_replace_retains_existing_target_on_copy_or_rename_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, dst = root / "source", root / "live"
            for path in (src, dst):
                path.mkdir()
            (src / "data").write_bytes(b"new")
            (dst / "data").write_bytes(b"old")
            def partial_copy(_src, new, **kwargs):
                new.mkdir()
                (new / "truncated").write_bytes(b"x")
                raise OSError(errno.ENOSPC, "full")
            replace = os.replace
            def fail_rename(source, target):
                if target == dst and Path(source).name == "new":
                    raise OSError(errno.EIO, "rename failed")
                return replace(source, target)
            for failure in (patch.object(installer_mod, "_copy_tree_or_file", side_effect=partial_copy),
                            patch.object(os, "replace", side_effect=fail_rename)):
                with failure, self.assertRaises(OSError):
                    installer_mod._replace_tree_or_file(src, dst, snapshot=True)
                self.assertEqual((dst / "data").read_bytes(), b"old")
                self.assertFalse((dst / "truncated").exists())
                self.assertEqual(list(root.glob(".hub-copy-*")), [])
            if os.name == "posix":
                src_link = root / "src-link"
                src_link.symlink_to(src, target_is_directory=True)
                with patch.object(Path, "symlink_to", side_effect=OSError("links unsupported")), self.assertRaises(OSError):
                    installer_mod._replace_tree_or_file(src_link, dst)
                self.assertEqual((dst / "data").read_bytes(), b"old")
            if hasattr(os, "mkfifo"):
                os.mkfifo(src / "pipe")
                with patch.object(os, "geteuid", return_value=0), self.assertRaisesRegex(HubError, "special file"):
                    installer_mod._replace_tree_or_file(src, dst, snapshot=True)
                self.assertEqual((dst / "data").read_bytes(), b"old")


    @unittest.skipUnless(os.name == "posix" and os.geteuid() == 0, "requires POSIX root")
    def test_root_clean_rollback_restores_foreign_owner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=root, execute_system=False)
            inst.install("dockerctl")
            self._seed_docker_clean_fixtures(root)
            state = root / "data/backup/plugins/dockerctl/state"
            config = state / "ui.json"
            state.chmod(0o700)
            config.chmod(0o600)
            try:
                for p in (state, config):
                    os.chown(p, 65534, 65534)
            except OSError as exc:
                if exc.errno not in (errno.EINVAL, errno.EPERM):
                    raise
                self.skipTest("fixture needs a mapped non-root owner and CAP_CHOWN")
            def fail_after_cleanup(cmd):
                if cmd == ["nginx", "-t"]:
                    self.assertFalse(state.exists())
                    raise HubError("fixture rollback")
            with patch.object(inst, "_run_cmd", side_effect=fail_after_cleanup):
                with self.assertRaisesRegex(HubError, "fixture rollback"):
                    inst.install("dockerctl", clean_mode="config")
            for p, mode in ((state, 0o700), (config, 0o600)):
                st = p.stat()
                self.assertEqual((st.st_uid, st.st_gid, st.st_mode & 0o777), (65534, 65534, mode))
            self.assertEqual(config.read_text(encoding="utf-8"), '{"theme":"dark"}')


    def test_rollback_copy_failure_preserves_original_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nas_root = Path(tmp) / "nas"
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, user_id="u10001", root=nas_root, execute_system=False)
            inst.install("dockerctl")
            old_unit = nas_root / "etc/systemd/system/xiaomi-dockerctl.service"
            old_bytes = old_unit.read_bytes()
            orig_replace = installer_mod._replace_tree_or_file
            def fail_restore(src, dst, **kwargs):
                if dst == old_unit and "backups" in src.parts:
                    raise OSError("ENOSPC while restoring")
                return orig_replace(src, dst, **kwargs)
            with patch.object(inst, "_run_cmd", side_effect=lambda cmd: (_ for _ in ()).throw(HubError("nginx fail")) if cmd == ["nginx", "-t"] else None), patch("hub.installer._replace_tree_or_file", side_effect=fail_restore):
                with self.assertRaises((HubError, OSError)):
                    inst.install("dockerctl")
            retained = list((inst.hub_root / "backups").glob("*/service"))
            self.assertTrue(retained)
            self.assertEqual(retained[-1].read_bytes(), old_bytes)


    def test_partial_rollback_restores_registry_and_restarts_only_usable_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            v1, key, _ = build_sample_catalog(work / "v1")
            v2, _, _ = build_sample_catalog(work / "v2", version="0.2.0", signing_key=work / "v1/keys/test-signing.pem")
            for fail_key in ("icon", "current"):
                with self.subTest(fail_key=fail_key):
                    nas = work / fail_key
                    old = HubInstaller(v1, key, "u10001", root=nas, execute_system=False)
                    old.install("demoapp")
                    original = old.registry.load()["demoapp"]
                    inst = HubInstaller(v2, key, "u10001", root=nas, execute_system=True)
                    replace = installer_mod._replace_tree_or_file
                    def fail_restore(src, dst, **kwargs):
                        if src.name == fail_key and src.parent.parent == inst.hub_root / "backups":
                            raise OSError("fixture restore error")
                        return replace(src, dst, **kwargs)
                    with (patch.object(inst, "_run_cmd") as cmd,
                          patch.object(inst, "_unit_query", return_value=False),
                          patch.object(inst, "_wait_health"),
                          patch.object(inst, "_write_retained_record", side_effect=OSError("fixture install error")),
                          patch.object(installer_mod, "_replace_tree_or_file", side_effect=fail_restore)):
                        with self.assertRaises(HubError) as failed:
                            inst.install("demoapp")
                    self.assertEqual(failed.exception.code, "ROLLBACK_INCOMPLETE")
                    self.assertIn("fixture install error", str(failed.exception))
                    self.assertIn("fixture restore error", str(failed.exception))
                    self.assertEqual(inst.registry.load()["demoapp"], original)
                    self.assertEqual(json.loads((inst.state_dir / "demoapp.json").read_bytes())["manifest"]["version"], "0.1.0")
                    current = nas / "data/plugin/demoapp/current"
                    self.assertTrue((current / "server.py").is_file())
                    self.assertIn("0.2.0" if fail_key == "current" else "0.1.0", (current / "server.py").read_text())
                    self.assertEqual(sum(c.args[0] == ["systemctl", "restart", "xiaomi-demoapp.service"]
                                         for c in cmd.call_args_list), 1 if fail_key == "current" else 2)
                    saved = list((inst.hub_root / "backups").glob("*/state"))
                    self.assertEqual(len(saved), 1)
                    self.assertIn(str(saved[0].parent), str(failed.exception))


    def test_cleanup_error_does_not_undo_committed_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            v1, key, _ = build_sample_catalog(work / "v1")
            v2, _, _ = build_sample_catalog(work / "v2", version="0.2.0", signing_key=work / "v1/keys/test-signing.pem")
            nas = work / "nas"
            HubInstaller(v1, key, "u10001", root=nas, execute_system=False).install("demoapp")
            inst = HubInstaller(v2, key, "u10001", root=nas, execute_system=False)
            iterdir = Path.iterdir
            def fail_prune(path):
                if path == inst.hub_root / "releases":
                    raise OSError("cannot list superseded Hub releases")
                return iterdir(path)
            with patch.object(Path, "iterdir", fail_prune):
                self.assertTrue(inst.install("demoapp")["ok"])
            self.assertIn("0.2.0", (nas / "data/plugin/demoapp/current/server.py").read_text())
            self.assertEqual(inst.registry.load()["demoapp"]["info"]["version"], "0.2.0")
            self.assertEqual(json.loads((inst.state_dir / "demoapp.json").read_bytes())["manifest"]["version"], "0.2.0")


    def test_manifest_validation_atomic_link_swap_and_fresh_rollback_disables_restore(self) -> None:
        with self.assertRaises(SignatureError):
            validate_manifest({
                "schemaVersion": 1, "id": "demo", "name": "Demo", "version": "1.0.0", "pluginId": 1001, "port": 18888,
                "paths": {"releaseRoot": "/data/plugin/demo", "uiKey": "demo", "iconName": "demo.icon"},
                "service": "xiaomi-demo.service", "nginx": "xiaomi-demo.conf", "healthPath": "/healthz",
                "requirements": "runtime/../outside.txt", "registry": {},
            })

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with self.subTest("atomic_link_or_copy_dir_cleans_temp_slots"):
                slot = work / "slot/current"
                ta, tb = work / "a", work / "b"
                ta.mkdir(); tb.mkdir()
                _link_or_copy_dir(ta, slot)
                _link_or_copy_dir(tb, slot)
                self.assertEqual([p.name for p in slot.parent.iterdir()], ["current"])

            with self.subTest("fresh_install_rollback_disables_newly_enabled_restore_unit"):
                fresh_root = work / "fresh-root"
                (fresh_root / "etc/systemd/system").mkdir(parents=True)
                (fresh_root / "etc/systemd/system/xiaomi-plugin-hub-restore.service").write_text("[Unit]\n", encoding="utf-8")
                inst_rb = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=fresh_root, execute_system=True)
                cmds: list[list[str]] = []
                def _fail_restart(cmd: list[str]) -> None:
                    cmds.append(list(cmd))
                    if cmd[:2] == ["systemctl", "restart"]:
                        raise HubError("restart fail")
                with (
                    patch.object(inst_rb, "_unit_query", return_value=False),
                    patch.object(inst_rb, "_run_cmd", side_effect=_fail_restart),
                    patch.object(inst_rb, "_run_cmd_best_effort", side_effect=lambda c: cmds.append(list(c))),
                ):
                    with self.assertRaises(HubError):
                        inst_rb.install("devicemanager")
                self.assertIn(["systemctl", "disable", "xiaomi-plugin-hub-restore.service"], cmds)



if __name__ == "__main__":
    unittest.main()
