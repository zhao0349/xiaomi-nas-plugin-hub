"""Unit tests for RP05 Docker `/nas` tmpfs fake-empty-DB mount guard."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hub.docker_mount_guard import (
    DOCKER_MOUNT_GUARD_STATE_POSIX,
    check_and_correct_docker_mount,
    count_valid_pool_containers,
    inspect_dockerd_db_mounts,
    parse_fdinfo_mnt_id,
    parse_mountinfo,
    read_docker_mount_guard_status,
    redact_data_root,
    resolve_effective_docker_data_root,
    resolve_path_mount,
)


def _write_fake_proc_dockerd(
    proc_root: Path,
    pid: int,
    *,
    pid_mountinfo: str,
    self_mountinfo: str | None = None,
    fd_targets: dict[str, tuple[str, int]],
) -> dict[Path, str]:
    pid_dir = proc_root / str(pid)
    for sub in ("fd", "fdinfo"):
        sub_path = pid_dir / sub
        if sub_path.exists():
            shutil.rmtree(sub_path)
    (pid_dir / "fd").mkdir(parents=True, exist_ok=True)
    (pid_dir / "fdinfo").mkdir(parents=True, exist_ok=True)
    (pid_dir / "mountinfo").write_text(pid_mountinfo, encoding="utf-8")
    if self_mountinfo is not None:
        (proc_root / "self").mkdir(parents=True, exist_ok=True)
        (proc_root / "self" / "mountinfo").write_text(self_mountinfo, encoding="utf-8")
    link_map: dict[Path, str] = {}
    for fd_name, (target_path, mnt_id) in fd_targets.items():
        fd_entry = pid_dir / "fd" / fd_name
        fd_entry.write_text("", encoding="utf-8")
        link_map[fd_entry] = target_path
        (pid_dir / "fdinfo" / fd_name).write_text(
            f"pos:\t0\nflags:\t0200002\nmnt_id:\t{mnt_id}\nino:\t12345\n",
            encoding="utf-8",
        )
    return link_map


class DockerMountGuardTest(unittest.TestCase):
    def test_parse_mountinfo_fdinfo_and_longest_prefix_match(self) -> None:
        mountinfo_text = "\n".join(
            [
                "22 1 0:21 / / rw,relatime shared:1 - squashfs /dev/root ro",
                "41 22 0:39 / /nas rw,relatime - tmpfs tmpfs rw,size=1024k",
                r"55 41 0:44 / /nas/pool0\040archive rw,relatime - fuse.cfs /dev/sdb1 rw",
                "60 41 0:45 / /nas/pool0 rw,relatime - fuse.cfs /dev/sda1 rw",
            ]
        )
        parsed = parse_mountinfo(mountinfo_text)
        self.assertEqual(parsed[41], ("/nas", "tmpfs"))
        self.assertEqual(parsed[55], ("/nas/pool0 archive", "fuse.cfs"))
        self.assertEqual(parsed[60], ("/nas/pool0", "fuse.cfs"))

        self.assertEqual(resolve_path_mount("/nas/pool0/u10001/docker_data", parsed), ("/nas/pool0", "fuse.cfs"))
        self.assertEqual(resolve_path_mount("/nas/pool1/u10001/docker_data", parsed), ("/nas", "tmpfs"))
        self.assertEqual(resolve_path_mount("/data/docker_data", parsed), ("/", "squashfs"))
        self.assertEqual(parse_fdinfo_mnt_id("pos:\t0\nmnt_id:\t41\n"), 41)
        self.assertEqual(
            redact_data_root("/nas/pool0/u2265209567/docker_data"),
            "/nas/pool0/[REDACTED_USER_PATH]",
        )

    def test_short_circuits_for_inactive_docker_and_builtin_data_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            calls: list[list[str]] = []

            def _inactive_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                calls.append(argv)
                if "is-active" in argv:
                    return 3, "", ""
                return 0, "", ""

            res_inactive = check_and_correct_docker_mount(root=root, cmd_runner=_inactive_runner)
            self.assertEqual(res_inactive["status"], "skipped_docker_inactive")
            self.assertFalse(res_inactive["restartAttempted"])
            self.assertFalse(any("try-restart" in c or c[1:2] == ["info"] for c in calls))

            # Active + enabled docker with built-in /data/docker_data must skip before touching /nas or docker info
            calls.clear()
            daemon_json = root / "tmp/dockerd/daemon.json"
            daemon_json.parent.mkdir(parents=True)
            daemon_json.write_text(json.dumps({"data-root": "/data/docker_data"}), encoding="utf-8")

            def _builtin_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                calls.append(argv)
                if argv[0] == "uci":
                    return 1, "", ""
                if argv[0] in ("systemctl", "/usr/bin/systemctl") and argv[1] in ("is-active", "is-enabled"):
                    return 0, "", ""
                raise AssertionError(f"Unexpected command during builtin skip: {argv}")

            res_builtin = check_and_correct_docker_mount(root=root, cmd_runner=_builtin_runner)
            self.assertEqual(res_builtin["status"], "skipped_builtin_data_root")
            self.assertEqual(res_builtin["dataRootScope"], "builtin")
            self.assertEqual(res_builtin["dataRootSource"], "daemon_json")
            self.assertFalse(res_builtin["restartAttempted"])

    def test_healthy_persistent_db_and_skipped_pool_unmounted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            proc_root = Path(tmp) / "proc"
            root.mkdir()
            data_root = "/nas/pool0/u10001/docker_data"
            base_mount = "\n".join(
                [
                    "22 1 0:21 / / rw - ext4 /dev/root rw",
                    "41 22 0:39 / /nas rw - tmpfs tmpfs rw",
                ]
            )
            full_mount = base_mount + "\n60 41 0:45 / /nas/pool0 rw - fuse.cfs /dev/sda1 rw\n"

            def _runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if argv[0] == "uci":
                    return 0, data_root + "\n", ""
                if argv[1] in ("is-active", "is-enabled"):
                    return 0, "", ""
                if argv[1] == "show":
                    return 0, "4321\n", ""
                raise AssertionError(f"Unexpected command: {argv}")

            # Case 1: DB already opened on /nas/pool0 (mnt_id 60) -> healthy
            link_map_ok = _write_fake_proc_dockerd(
                proc_root,
                4321,
                pid_mountinfo=full_mount,
                self_mountinfo=full_mount,
                fd_targets={
                    "13": (f"{data_root}/volumes/metadata.db", 60),
                    "24": (f"{data_root}/buildkit/cache.db", 60),
                },
            )
            res_ok = check_and_correct_docker_mount(
                root=root,
                cmd_runner=_runner,
                proc_root=proc_root,
                fd_link_reader=lambda p: link_map_ok[p],
            )
            self.assertEqual(res_ok["status"], "healthy")
            self.assertEqual(res_ok["persistentDbNames"], ["cache.db", "metadata.db"])
            self.assertFalse(res_ok["restartAttempted"])

            # Case 2: DB opened on /nas tmpfs (mnt_id 41), AND pool is still NOT mounted in /proc/self/mountinfo
            link_map_wait = _write_fake_proc_dockerd(
                proc_root,
                4321,
                pid_mountinfo=base_mount,
                self_mountinfo=base_mount,
                fd_targets={"13": (f"{data_root}/volumes/metadata.db", 41)},
            )
            res_unmounted = check_and_correct_docker_mount(
                root=root,
                cmd_runner=_runner,
                proc_root=proc_root,
                fd_link_reader=lambda p: link_map_wait[p],
            )
            self.assertEqual(res_unmounted["status"], "skipped_pool_unmounted")
            self.assertFalse(res_unmounted["restartAttempted"])

    def test_five_condition_negative_guards_never_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            proc_root = Path(tmp) / "proc"
            root.mkdir()
            data_root = "/nas/pool0/u10001/docker_data"
            containers_dir = root / "nas/pool0/u10001/docker_data/containers"
            containers_dir.mkdir(parents=True)
            full_mount = "\n".join(
                [
                    "22 1 0:21 / / rw - ext4 /dev/root rw",
                    "41 22 0:39 / /nas rw - tmpfs tmpfs rw",
                    "60 41 0:45 / /nas/pool0 rw - fuse.cfs /dev/sda1 rw",
                ]
            )
            link_map = _write_fake_proc_dockerd(
                proc_root,
                5001,
                pid_mountinfo=full_mount,
                self_mountinfo=full_mount,
                fd_targets={"13": (f"{data_root}/volumes/metadata.db", 41)},
            )
            docker_containers_reported = ["1"]

            def _runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if argv[0] == "uci":
                    return 0, data_root, ""
                if argv[1] in ("is-active", "is-enabled"):
                    return 0, "", ""
                if argv[1] == "show":
                    return 0, "5001", ""
                if argv[1] == "info":
                    return 0, docker_containers_reported[0], ""
                raise AssertionError(f"Should not execute {argv}")

            # 1. docker info reports > 0 -> healthy
            res_nonzero = check_and_correct_docker_mount(
                root=root,
                cmd_runner=_runner,
                proc_root=proc_root,
                fd_link_reader=lambda p: link_map[p],
            )
            self.assertEqual(res_nonzero["status"], "healthy")
            self.assertEqual(res_nonzero["reportedContainers"], 1)

            # 2. docker info reports 0, but containers dir only has invalid/mismatched entry
            docker_containers_reported[0] = "0"
            (containers_dir / "not-a-container-id").mkdir()
            bad_id = "a" * 64
            (containers_dir / bad_id).mkdir()
            (containers_dir / bad_id / "config.v2.json").write_text(
                json.dumps({"ID": "b" * 64}),
                encoding="utf-8",
            )
            self.assertEqual(count_valid_pool_containers(containers_dir), 0)

            res_empty_pool = check_and_correct_docker_mount(
                root=root,
                cmd_runner=_runner,
                proc_root=proc_root,
                fd_link_reader=lambda p: link_map[p],
            )
            self.assertEqual(res_empty_pool["status"], "healthy")
            self.assertEqual(res_empty_pool["poolContainerCount"], 0)

    def test_all_five_conditions_restart_once_replays_nat_and_prevents_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            proc_root = Path(tmp) / "proc"
            root.mkdir()
            data_root = "/nas/pool0/u10001/docker_data"
            cid = "0123456789abcdef" * 4
            cdir = root / "nas/pool0/u10001/docker_data/containers" / cid
            cdir.mkdir(parents=True)
            (cdir / "config.v2.json").write_text(json.dumps({"ID": cid, "Name": "/portainer"}), encoding="utf-8")

            pid_mount = "\n".join(
                [
                    "22 1 0:21 / / rw - ext4 /dev/root rw",
                    "41 22 0:39 / /nas rw - tmpfs tmpfs rw",
                ]
            )
            self_mount = pid_mount + "\n60 41 0:45 / /nas/pool0 rw - fuse.cfs /dev/sda1 rw\n"
            link_map = _write_fake_proc_dockerd(
                proc_root,
                7777,
                pid_mountinfo=pid_mount,
                self_mountinfo=self_mount,
                fd_targets={
                    "13": (f"{data_root}/volumes/metadata.db", 41),
                    "24": (f"{data_root}/buildkit/snapshots.db", 41),
                },
            )

            recorded: list[list[str]] = []
            try_restart_rc = [0]
            stays_active = True

            def _runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                recorded.append(argv)
                if not stays_active and argv[1] == "is-active" and any("try-restart" in c for c in recorded):
                    return 3, "", ""
                if argv[0] == "uci":
                    return 0, data_root, ""
                if argv[1] in ("is-active", "is-enabled"):
                    return 0, "", ""
                if argv[1] == "show":
                    return 0, "7777", ""
                if argv[1] == "info":
                    return 0, "0", ""
                if argv[1] == "try-restart":
                    return try_restart_rc[0], "", "failed" if try_restart_rc[0] else ""
                raise AssertionError(f"Unexpected cmd: {argv}")

            nat_replays: list[bool] = []
            res1 = check_and_correct_docker_mount(
                root=root,
                cmd_runner=_runner,
                bridge_nat_replayer=lambda: nat_replays.append(True),
                proc_root=proc_root,
                fd_link_reader=lambda p: link_map[p],
                sleep_fn=lambda _s: None,
                wall_clock=lambda: 1733800000.0,
            )
            self.assertEqual(res1["status"], "restarted_once")
            self.assertTrue(res1["restartAttempted"])
            self.assertTrue(res1["restartSucceeded"])
            self.assertTrue(res1["bridgeNatReplayed"])
            self.assertEqual(len(nat_replays), 1)
            self.assertEqual([c[1] for c in recorded if len(c) > 1 and c[1] == "try-restart"], ["try-restart"])

            state_file = root / DOCKER_MOUNT_GUARD_STATE_POSIX.lstrip("/")
            raw_state = state_file.read_text(encoding="utf-8")
            self.assertNotIn("u10001", raw_state)
            self.assertIn("/nas/pool0/[REDACTED_USER_PATH]", raw_state)

            # Second invocation on same boot while STILL on tmpfs must NOT issue a second try-restart
            recorded.clear()
            res2 = check_and_correct_docker_mount(
                root=root,
                cmd_runner=_runner,
                bridge_nat_replayer=lambda: nat_replays.append(True),
                proc_root=proc_root,
                fd_link_reader=lambda p: link_map[p],
            )
            self.assertEqual(res2["status"], "already_attempted_still_degraded")
            self.assertTrue(res2["restartAttempted"])
            self.assertEqual([c for c in recorded if "try-restart" in c], [])
            self.assertEqual(len(nat_replays), 1)

            # Reset state file and test try-restart failure path
            state_file.unlink()
            try_restart_rc[0] = 1
            res_fail = check_and_correct_docker_mount(
                root=root,
                cmd_runner=_runner,
                bridge_nat_replayer=lambda: nat_replays.append(True),
                proc_root=proc_root,
                fd_link_reader=lambda p: link_map[p],
            )
            self.assertEqual(res_fail["status"], "restart_failed")
            self.assertTrue(res_fail["restartAttempted"])
            self.assertFalse(res_fail["restartSucceeded"])
            self.assertEqual(len(nat_replays), 1)

            state_file.unlink()
            recorded.clear()
            stays_active = False
            try_restart_rc[0] = 0
            not_active = check_and_correct_docker_mount(
                root=root, cmd_runner=_runner, proc_root=proc_root, fd_link_reader=lambda p: link_map[p],
                sleep_fn=lambda _: None, bridge_nat_replayer=lambda: nat_replays.append(True),
            )
            self.assertEqual(not_active["status"], "restart_failed")
            self.assertFalse(not_active["restartSucceeded"])
            self.assertFalse(not_active["bridgeNatReplayed"])
            self.assertEqual(len(nat_replays), 1)

            state_file.write_text("{", encoding="utf-8")
            recorded.clear()
            self.assertEqual(check_and_correct_docker_mount(root=root, cmd_runner=_runner)["status"], "corrupted")
            self.assertFalse(recorded)
            self.assertEqual(state_file.read_text(), "{")

    def test_read_status_defaults_and_symlink_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            self.assertEqual(read_docker_mount_guard_status(root), {"status": "not_run", "restartAttempted": False})

            state_file = root / DOCKER_MOUNT_GUARD_STATE_POSIX.lstrip("/")
            state_file.parent.mkdir(parents=True)
            real_target = root / "secret.json"
            real_target.write_text('{"status":"healthy"}', encoding="utf-8")
            orig_is_symlink = Path.is_symlink
            with mock.patch.object(
                Path,
                "is_symlink",
                autospec=True,
                side_effect=lambda p: True if p == state_file else orig_is_symlink(p),
            ):
                res = read_docker_mount_guard_status(root)
            self.assertEqual(res["status"], "untrusted_state_file")

            # Symlinked data-root must return skipped_unreadable without touching containers
            proc_root = Path(tmp) / "proc_sym"
            data_root = "/nas/pool0/u10001/docker_data"
            full_mount = "\n".join(
                [
                    "41 1 0:39 / /nas rw - tmpfs tmpfs rw",
                    "60 41 0:45 / /nas/pool0 rw - fuse.cfs /dev/sda1 rw",
                ]
            )
            link_map = _write_fake_proc_dockerd(
                proc_root,
                8888,
                pid_mountinfo=full_mount,
                self_mountinfo=full_mount,
                fd_targets={"13": (f"{data_root}/volumes/metadata.db", 41)},
            )
            data_root_path = root / data_root.lstrip("/")
            data_root_path.parent.mkdir(parents=True, exist_ok=True)

            def _sym_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if argv[0] == "uci":
                    return 0, data_root, ""
                if argv[1] in ("is-active", "is-enabled"):
                    return 0, "", ""
                if argv[1] == "show":
                    return 0, "8888", ""
                if argv[1] == "info":
                    return 0, "0", ""
                raise AssertionError(f"Should not execute {argv}")

            with mock.patch.object(
                Path,
                "is_symlink",
                autospec=True,
                side_effect=lambda p: True if p == data_root_path else orig_is_symlink(p),
            ):
                res_sym = check_and_correct_docker_mount(
                    root=root,
                    cmd_runner=_sym_runner,
                    proc_root=proc_root,
                    fd_link_reader=lambda p: link_map[p],
                )
            self.assertEqual(res_sym["status"], "skipped_unreadable")

    def test_resolve_effective_data_root_and_inspect_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            daemon = root / "tmp/dockerd/daemon.json"
            daemon.parent.mkdir(parents=True)
            daemon.write_text(json.dumps({"data-root": "/nas/pool0/u1/docker_data/"}), encoding="utf-8")
            dr, src = resolve_effective_docker_data_root(root=root)
            self.assertEqual((dr, src), ("/nas/pool0/u1/docker_data", "daemon_json"))

            # POSIX real symlink check in inspect_dockerd_db_mounts when supported
            proc_root = Path(tmp) / "proc"
            fd_dir = proc_root / "99" / "fd"
            fdinfo_dir = proc_root / "99" / "fdinfo"
            fd_dir.mkdir(parents=True)
            fdinfo_dir.mkdir(parents=True)
            (proc_root / "99" / "mountinfo").write_text("41 22 0:39 / /nas rw - tmpfs tmpfs rw\n", encoding="utf-8")
            (fdinfo_dir / "13").write_text("mnt_id:\t41\n", encoding="utf-8")
            if os.name != "nt":
                os.symlink("/nas/pool0/u1/docker_data/volumes/metadata.db (deleted)", fd_dir / "13")
                probe = inspect_dockerd_db_mounts(99, "/nas/pool0/u1/docker_data", proc_root=proc_root)
                self.assertEqual(probe["tmpfsDbNames"], ["metadata.db"])
                self.assertTrue(probe["allMatchedOnNasTmpfs"])


if __name__ == "__main__":
    unittest.main()
