"""R5 §6 CloudSync upgrade, supported rollback, incompatible downgrade rejection, and data integrity tests."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from hub.installer import HubError, HubInstaller
from hub.signing import public_key_der_sha256
from scripts.build_catalog import build_plugin_bundle
from shared.plugin_families.cloudsync.backend import CloudSyncBackend
from shared.plugin_families.cloudsync.io_guard import TransferIoGuard
from shared.plugin_runtime.private_io import atomic_write_private_bytes
from tests._helpers import REPO_ROOT, full_catalog_fixture
from tests.helpers.cloudsync_fixtures import StubCloudGateway, _connect_stub

CLOUDSYNC_PLUGINS: tuple[tuple[str, str, str], ...] = (
    ("115sync", "xmhub_115sync", "xmhub_aliyundrivesync"),
    ("aliyundrivesync", "xmhub_aliyundrivesync", "xmhub_115sync"),
)


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _build_cloudsync_variant(
    plugin_id: str,
    version: str,
    work_dir: Path,
    signing_key: Path,
    *,
    strip_data_version: bool = False,
) -> tuple[dict[str, Any], Path, Path]:
    adapter_copy = work_dir / f"adapter-{plugin_id}-{version}"
    shutil.copytree(REPO_ROOT / "adapters" / plugin_id, adapter_copy)
    spec_path = adapter_copy / "spec.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    spec["version"] = version
    if strip_data_version:
        spec.pop("dataVersion", None)
        spec.pop("minDataVersion", None)
    spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    out_cat = work_dir / f"cat-{plugin_id}-{version}"
    entry = build_plugin_bundle(
        adapter_copy,
        out_cat,
        signing_key,
        allow_missing_rclone=True,
        allow_missing_mibee_nvr=True,
        allow_missing_songloft=True,
    )
    return entry, out_cat / entry["bundle"], out_cat / entry["signature"]


def _probe_isolated_healthz(
    current_dir: Path,
    state_dir: Path,
    pool_dir: Path,
    log_dir: Path,
) -> dict[str, Any]:
    port = _free_loopback_port()
    state_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"PYTHONPATH", "PYTHONHOME", "XMHUB_PLUGIN_ID"}
    }
    env.update(
        PYTHONNOUSERSITE="1",
        XMHUB_LOG_DIR=str(log_dir),
        XMHUB_LOG_SETTINGS_FILE=str(state_dir / "log-settings.json"),
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-B",
            str(current_dir / "server.py"),
            "--dev",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--state-dir",
            str(state_dir),
            "--ui-dir",
            str(current_dir / "ui"),
            "--pool-mount",
            str(pool_dir),
            "--user-id",
            "u10001",
        ],
        cwd=str(current_dir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 12.0
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=2)
                raise AssertionError(f"server exited early ({proc.returncode}): {err or out}")
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
            try:
                conn.request("GET", "/healthz", headers={"Host": f"127.0.0.1:{port}"})
                resp = conn.getresponse()
                body = resp.read().decode("utf-8", errors="replace")
                if resp.status == 200:
                    return json.loads(body)
                raise AssertionError(f"/healthz returned {resp.status}: {body}")
            except OSError as exc:
                last_err = exc
                time.sleep(0.15)
            finally:
                conn.close()
        raise AssertionError(f"/healthz timed out (last error: {last_err})")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()


class CloudSyncUpgradeRollbackIntegrityTest(unittest.TestCase):
    _catalog_dir: Path
    _pub_key: Path
    _signing_key: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls._catalog_dir, cls._pub_key, cls._signing_key = full_catalog_fixture()

    def test_overwrite_upgrade_from_pre_journal_0_1_13_preserves_state_ledger_and_user_data(self) -> None:
        for pid, own_pkg, sibling_pkg in CLOUDSYNC_PLUGINS:
            with self.subTest(plugin=pid), tempfile.TemporaryDirectory(prefix=f"cs-up-{pid}-") as tmp:
                work = Path(tmp)
                nas_root = work / "nas"
                pool_mount = nas_root / "nas" / "pool0"
                user_dir = pool_mount / "u10001" / "data" / "Photos"
                user_dir.mkdir(parents=True)
                sample_photo = user_dir / "IMG_0001.JPG"
                sample_bytes = b"SYNTHETIC-USER-PHOTO-PAYLOAD-V1"
                sample_sha1 = hashlib.sha1(sample_bytes).hexdigest().upper()
                sample_photo.write_bytes(sample_bytes)

                installer = HubInstaller(
                    self._catalog_dir,
                    self._pub_key,
                    "u10001",
                    root=nas_root,
                    execute_system=False,
                )
                _, old_bundle, old_sig = _build_cloudsync_variant(
                    pid, "0.1.13", work / "old", self._signing_key, strip_data_version=True
                )
                res_old = installer.install_artifact(old_bundle, old_sig, package_id=pid, channel="manual")
                self.assertEqual(res_old["version"], "0.1.13")

                spec = json.loads((REPO_ROOT / "adapters" / pid / "spec.json").read_text(encoding="utf-8"))
                current_dir = nas_root / spec["releaseRoot"].lstrip("/") / "current"
                # Drop legacy vendored markers to prove atomic runtime replacement removes them.
                legacy_svc = current_dir / "_vendor" / "hub" / "services" / "cloudsync_service.py"
                legacy_sec = current_dir / "_vendor" / "hub" / "security.py"
                legacy_svc.parent.mkdir(parents=True, exist_ok=True)
                legacy_svc.write_text("# legacy monolith marker\n", encoding="utf-8")
                legacy_sec.write_text("# legacy security marker\n", encoding="utf-8")

                state_dir = nas_root / "data" / "backup" / "plugins" / pid / "state"
                gw = StubCloudGateway()
                b_pre = CloudSyncBackend(
                    provider_id=pid,
                    state_dir=state_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    start_workers=False,
                )
                try:
                    acct_id = f"acct-{pid}-01"
                    _connect_stub(
                        b_pre,
                        gw,
                        app_id="115-open-884210" if pid == "115sync" else "aliyun-open-992031",
                        account_id=acct_id,
                    )
                    task = b_pre.create_task(
                        name="Photos-Bidir",
                        direction="bidirectional",
                        nas_path="/nas/pool0/u10001/data/Photos",
                        cloud_path="/NASBackup/Photos",
                        schedule="manual",
                        conflict_policy="conflict_copy",
                    )
                    partials_dir = state_dir / "accounts" / b_pre._account_storage_slug(acct_id) / "partials"
                    partials_dir.mkdir(parents=True, exist_ok=True)
                    v1_ledger = {
                        "direction": "bidirectional",
                        "completedFiles": {
                            "IMG_0001.JPG": {"size": len(sample_bytes), "sha1": sample_sha1},
                        },
                        "partialFiles": [],
                    }
                    atomic_write_private_bytes(
                        partials_dir / f"{task['id']}-__transfer_ledger__.upload-session.json",
                        (json.dumps(v1_ledger) + "\n").encode("utf-8"),
                        mode=0o600,
                    )
                    b_pre.update_worker_progress(
                        worker_epoch=b_pre.current_epoch(),
                        account_id=acct_id,
                        task_id=task["id"],
                        percent=50,
                        offset_bytes=len(sample_bytes),
                    )
                finally:
                    b_pre.close()

                # Overwrite upgrade 0.1.13 -> R5 0.1.14 (dataVersion=2, minDataVersion=1).
                res_up = installer.install(pid)
                self.assertTrue(res_up["ok"])
                self.assertEqual(res_up["version"], "0.1.14")
                self.assertFalse(legacy_svc.exists())
                self.assertFalse(legacy_sec.exists())
                self.assertTrue((current_dir / own_pkg / "__init__.py").is_file())
                self.assertFalse((current_dir / sibling_pkg).exists())
                self.assertTrue((current_dir / "_vendor" / "shared" / "plugin_families" / "cloudsync" / "backend.py").is_file())
                self.assertTrue((current_dir / "_vendor" / "shared" / "plugin_runtime" / "http_server.py").is_file())

                # Isolated python3 -I startup must succeed with upgraded state directory.
                health = _probe_isolated_healthz(current_dir, state_dir, pool_mount, work / "logs")
                self.assertTrue(health.get("ok"), health)

                # Verify state, tasks, conflict policy, ledger v1->v2 replay, and user data integrity.
                b_post = CloudSyncBackend(
                    provider_id=pid,
                    state_dir=state_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    start_workers=False,
                )
                try:
                    status = b_post.get_status()
                    self.assertIsNotNone(status["activeAccount"])
                    self.assertEqual(status["activeAccount"]["accountId"], acct_id)
                    tasks = status["tasks"]
                    self.assertEqual(len(tasks), 1)
                    self.assertEqual(tasks[0]["id"], task["id"])
                    self.assertEqual(tasks[0]["direction"], "bidirectional")
                    self.assertEqual(tasks[0]["conflictPolicy"], "conflict_copy")
                    self.assertEqual(tasks[0]["checkpointOffsetBytes"], len(sample_bytes))

                    guard = TransferIoGuard()
                    fac = lambda k: partials_dir / f"{task['id']}-{k}.upload-session.json"
                    loaded = guard.read_transfer_ledger(upload_state_factory=fac)
                    self.assertEqual(loaded["completedFiles"]["IMG_0001.JPG"]["sha1"], sample_sha1)

                    # Append incremental journal delta under 0.1.14 and verify replay.
                    loaded["completedFiles"]["IMG_0002.JPG"] = {"size": 64, "sha1": sample_sha1}
                    self.assertTrue(guard.save_transfer_ledger(loaded, upload_state_factory=fac))
                    replayed = guard.read_transfer_ledger(upload_state_factory=fac)
                    self.assertIn("IMG_0001.JPG", replayed["completedFiles"])
                    self.assertIn("IMG_0002.JPG", replayed["completedFiles"])
                    self.assertEqual(sample_photo.read_bytes(), sample_bytes)
                finally:
                    b_post.close()

    def test_supported_data_version_2_rollback_and_incompatible_0_1_13_rejection(self) -> None:
        pub_fp = public_key_der_sha256(self._pub_key)
        for pid, _, _ in CLOUDSYNC_PLUGINS:
            with self.subTest(plugin=pid), tempfile.TemporaryDirectory(prefix=f"cs-rb-{pid}-") as tmp:
                work = Path(tmp)
                nas_root = work / "nas"
                pool_mount = nas_root / "nas" / "pool0"
                user_file = pool_mount / "u10001" / "data" / "Docs" / "report.txt"
                user_file.parent.mkdir(parents=True)
                user_payload = b"IMPORTANT-USER-DOCUMENT"
                user_file.write_bytes(user_payload)

                installer = HubInstaller(
                    self._catalog_dir,
                    self._pub_key,
                    "u10001",
                    root=nas_root,
                    execute_system=False,
                )
                entry_13, bundle_13, sig_13 = _build_cloudsync_variant(
                    pid, "0.1.13", work / "v13", self._signing_key, strip_data_version=True
                )
                entry_14, bundle_14, sig_14 = _build_cloudsync_variant(
                    pid, "0.1.14", work / "v14", self._signing_key
                )
                _, bundle_15, sig_15 = _build_cloudsync_variant(
                    pid, "0.1.15", work / "v15", self._signing_key
                )

                # Install 0.1.14 -> upgrade to 0.1.15 (both dataVersion=2, minDataVersion=1).
                self.assertEqual(installer.install_artifact(bundle_14, sig_14, package_id=pid)["version"], "0.1.14")
                state_dir = nas_root / "data" / "backup" / "plugins" / pid / "state"
                partials_dir = state_dir / "accounts" / "acct-demo" / "partials"
                partials_dir.mkdir(parents=True, exist_ok=True)
                fac = lambda k: partials_dir / f"task1-{k}.upload-session.json"
                guard = TransferIoGuard()
                self.assertTrue(
                    guard.save_transfer_ledger(
                        {"direction": "upload", "completedFiles": {"a.bin": {"size": 10}}, "partialFiles": []},
                        upload_state_factory=fac,
                    )
                )

                self.assertEqual(installer.install_artifact(bundle_15, sig_15, package_id=pid)["version"], "0.1.15")
                journal_path = partials_dir / "task1-__ledger_journal__.upload-session.json"
                journal_delta = b'{"ops":[["set","b.bin",{"size":20}]]}\n'
                journal_path.write_bytes(journal_delta)
                checkpoint_path = state_dir / "accounts" / "acct-demo" / "checkpoints.json"
                checkpoint_payload = b'{"task1":{"offsetBytes":30,"percent":75}}'
                checkpoint_path.write_bytes(checkpoint_payload)

                # Online channel always rejects SemVer downgrade.
                with self.assertRaises(HubError) as online_err:
                    installer.install_artifact(bundle_14, sig_14, package_id=pid, channel="online")
                self.assertEqual(online_err.exception.code, "PLUGIN_DOWNGRADE")

                # Supported manual rollback 0.1.15 -> 0.1.14 (same dataVersion=2) preserves journal & data.
                _, compat_14 = installer.evaluate_install_compatibility(entry_14, pub_fp)
                self.assertEqual(compat_14["status"], "compatible_downgrade")
                self.assertEqual(compat_14["storedDataVersion"], 2)
                res_rb = installer.install_artifact(bundle_14, sig_14, package_id=pid, channel="manual")
                self.assertEqual(res_rb["version"], "0.1.14")
                self.assertEqual(journal_path.read_bytes(), journal_delta)
                self.assertEqual(checkpoint_path.read_bytes(), checkpoint_payload)
                self.assertEqual(user_file.read_bytes(), user_payload)
                replayed = guard.read_transfer_ledger(upload_state_factory=fac)
                self.assertEqual(set(replayed["completedFiles"].keys()), {"a.bin", "b.bin"})

                spec = json.loads((REPO_ROOT / "adapters" / pid / "spec.json").read_text(encoding="utf-8"))
                current_dir = nas_root / spec["releaseRoot"].lstrip("/") / "current"
                health = _probe_isolated_healthz(current_dir, state_dir, pool_mount, work / "logs-rb")
                self.assertTrue(health.get("ok"), health)

                # Incompatible rollback 0.1.14 -> pre-journal 0.1.13 MUST be rejected both installed and after retain-data uninstall.
                for keep_installed in (True, False):
                    if not keep_installed:
                        installer.uninstall(pid, clean_mode="none")
                    with self.assertRaises(HubError) as online_13:
                        installer.install_artifact(bundle_13, sig_13, package_id=pid, channel="online")
                    self.assertEqual(
                        online_13.exception.code,
                        "PLUGIN_DOWNGRADE" if keep_installed else "PLUGIN_DATA_INCOMPATIBLE",
                    )

                    _, compat_13 = installer.evaluate_install_compatibility(entry_13, pub_fp)
                    self.assertEqual(compat_13["status"], "incompatible_undeclared_downgrade")
                    self.assertEqual(compat_13["storedDataVersion"], 2)
                    with self.assertRaises(HubError) as manual_13:
                        installer.install_artifact(bundle_13, sig_13, package_id=pid, channel="manual")
                    self.assertEqual(manual_13.exception.code, "PLUGIN_DATA_INCOMPATIBLE")

                    # Rejected downgrade must leave journal, checkpoints, and user files untouched.
                    self.assertEqual(journal_path.read_bytes(), journal_delta)
                    self.assertEqual(checkpoint_path.read_bytes(), checkpoint_payload)
                    self.assertEqual(user_file.read_bytes(), user_payload)

                # Re-installing 0.1.14 after retain-data uninstall succeeds with zero data loss.
                self.assertEqual(installer.install_artifact(bundle_14, sig_14, package_id=pid)["version"], "0.1.14")
                self.assertEqual(
                    set(guard.read_transfer_ledger(upload_state_factory=fac)["completedFiles"].keys()),
                    {"a.bin", "b.bin"},
                )
                self.assertEqual(user_file.read_bytes(), user_payload)


if __name__ == "__main__":
    unittest.main()
