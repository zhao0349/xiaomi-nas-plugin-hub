"""Tests for single-container upgrade interrupted recovery and rollback transaction safety."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from hub.security import atomic_write_private_json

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


class DockerCtlUpgradeRecoveryTest(DockerCtlTestMixin, unittest.TestCase):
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
                with self.assertRaises(OperationConflictError) as ctx_busy:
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

if __name__ == "__main__":
    unittest.main()
