"""R5 CloudSync family lifecycle, isolation, and §6 dataVersion/ledger compatibility tests."""

from __future__ import annotations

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
from hub.signing import ensure_signing_key
from scripts.build_catalog import build_plugin_bundle
from tests._helpers import REPO_ROOT, full_catalog_fixture

CLOUDSYNC_PLUGINS = ("115sync", "aliyundrivesync")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _bump_patch(version: str) -> str:
    major, minor, patch = (int(part) for part in version.split("."))
    return f"{major}.{minor}.{patch + 1}"


def _build_current_variant(
    plugin_id: str,
    version: str,
    work_dir: Path,
    signing_key: Path,
    *,
    strip_data_version: bool = False,
) -> tuple[Path, Path]:
    adapter_copy = work_dir / f"cur-{plugin_id}-{version}-{'nov' if strip_data_version else 'v2'}"
    shutil.copytree(REPO_ROOT / "adapters" / plugin_id, adapter_copy)
    spec_path = adapter_copy / "spec.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    spec["version"] = version
    if strip_data_version:
        spec.pop("dataVersion", None)
        spec.pop("minDataVersion", None)
    spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    out_cat = work_dir / f"cat-{plugin_id}-{version}-{'nov' if strip_data_version else 'v2'}"
    entry = build_plugin_bundle(
        adapter_copy,
        out_cat,
        signing_key,
        allow_missing_rclone=True,
        allow_missing_mibee_nvr=True,
        allow_missing_songloft=True,
    )
    return out_cat / entry["bundle"], out_cat / entry["signature"]


def _build_synthetic_legacy_v1_bundle(
    plugin_id: str,
    version: str,
    work_dir: Path,
    signing_key: Path,
) -> tuple[Path, Path]:
    """Build a 100% offline synthetic pre-R5 v1 bundle (`_vendor/hub/services/cloudsync_service.py`)."""
    synth_repo = work_dir / f"legacy-repo-{plugin_id}"
    (synth_repo / "hub" / "services").mkdir(parents=True)
    for meta_file in ("LICENSE", "COPYING.md", "THIRD_PARTY_NOTICES.md", "NOTICE"):
        src_meta = REPO_ROOT / meta_file
        if src_meta.is_file():
            shutil.copy2(src_meta, synth_repo / meta_file)
    (synth_repo / "hub" / "services" / "cloudsync_service.py").write_text(
        '"""Synthetic pre-R5 monolithic cloudsync_service stub."""\n'
        "def run_stub():\n"
        "    return {'legacy': True}\n",
        encoding="utf-8",
    )
    adapter_dir = synth_repo / "adapters" / plugin_id
    shutil.copytree(REPO_ROOT / "adapters" / plugin_id, adapter_dir)
    shutil.rmtree(adapter_dir / "runtime" / f"xmhub_{plugin_id}", ignore_errors=True)
    (adapter_dir / "runtime" / "server.py").write_text(
        "from pathlib import Path\nimport sys\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parent / '_vendor'))\n"
        "import hub.services.cloudsync_service as cs\n"
        "if __name__ == '__main__':\n    print(cs.run_stub())\n",
        encoding="utf-8",
    )
    spec_path = adapter_dir / "spec.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    spec["version"] = version
    spec.pop("dataVersion", None)
    spec.pop("minDataVersion", None)
    spec["runtime"] = {"runtime/server.py": "server.py", "ui": "ui"}
    spec["vendorModules"] = ["hub/services/cloudsync_service.py"]
    spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    out_cat = work_dir / f"legacy-cat-{plugin_id}"
    entry = build_plugin_bundle(
        adapter_dir,
        out_cat,
        signing_key,
        repo_root=synth_repo,
        allow_missing_rclone=True,
        allow_missing_mibee_nvr=True,
        allow_missing_songloft=True,
    )
    return out_cat / entry["bundle"], out_cat / entry["signature"]


def _seed_cloudsync_state(state_dir: Path, plugin_id: str, pool_mount: Path) -> dict[str, Any]:
    """Seed representative CloudSync state, checkpoints, sharded ledger, and incremental journal."""
    data_dir = pool_mount / "u10001" / "data" / "SyncDocs"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "report.txt").write_bytes(b"cloudsync-r5-compat")

    state_dir.mkdir(parents=True, exist_ok=True)
    task_id = f"{plugin_id}-task-compat001"
    acct_id = f"{plugin_id}-acct-1"
    saved_app_id = "115-open-884210" if plugin_id == "115sync" else "aliyun-open-992031"
    state_obj: dict[str, Any] = {
        "savedAppId": saved_app_id,
        "activeAccountId": acct_id,
        "sessionEpoch": 3,
        "accounts": {
            acct_id: {
                "accountId": acct_id,
                "accountName": f"{plugin_id}-tester",
                "appId": saved_app_id,
                "accessToken": "synthetic-access-token",
                "refreshToken": "synthetic-refresh-token",
                "tokenExpiresAt": int(time.time()) + 7200,
                "tasks": [
                    {
                        "id": task_id,
                        "accountId": acct_id,
                        "name": "Compat Sync",
                        "direction": "upload",
                        "nasPath": "/nas/pool0/u10001/data/SyncDocs",
                        "cloudPath": "/Compat",
                        "schedule": "manual",
                        "status": "paused",
                        "progress": 50,
                        "checkpointOffsetBytes": 128,
                        "createdAt": 1700000000,
                        "updatedAt": 1700000100,
                    }
                ],
                "checkpoints": {
                    task_id: {"offsetBytes": 128, "updatedAt": 1700000100},
                },
            }
        },
    }
    state_file = state_dir / "cloudsync-state.json"
    state_file.write_text(json.dumps(state_obj, ensure_ascii=False, indent=2), encoding="utf-8")

    # Seed sharded transfer ledger + incremental journal (dataVersion 2 format).
    ledger_dir = state_dir / "accounts" / acct_id / "upload_state"
    ledger_dir.mkdir(parents=True, exist_ok=True)
    manifest_file = ledger_dir / f"{task_id}__ledger_manifest.json"
    manifest_payload = json.dumps(
        {"version": 2, "direction": "upload", "shardCount": 16, "shards": {"0": 1}},
        ensure_ascii=False,
    ).encode("utf-8")
    manifest_file.write_bytes(manifest_payload)

    shard_file = ledger_dir / f"{task_id}__ledger_s00.json"
    shard_payload = json.dumps(
        {"completedFiles": {"a.bin": {"size": 64, "sha1": "A" * 40}}},
        ensure_ascii=False,
    ).encode("utf-8")
    shard_file.write_bytes(shard_payload)

    journal_file = ledger_dir / f"{task_id}__ledger_journal.jsonl"
    journal_payload = (
        json.dumps({"op": "complete", "rel": "b.bin", "rec": {"size": 64, "sha1": "B" * 40}}) + "\n"
    ).encode("utf-8")
    journal_file.write_bytes(journal_payload)

    return {
        "task_id": task_id,
        "acct_id": acct_id,
        "saved_app_id": saved_app_id,
        "manifest_file": manifest_file,
        "manifest_bytes": manifest_payload,
        "shard_file": shard_file,
        "shard_bytes": shard_payload,
        "journal_file": journal_file,
        "journal_bytes": journal_payload,
    }


def _verify_isolated_server_and_status(
    test_case: unittest.TestCase,
    *,
    plugin_id: str,
    release_root: Path,
    state_dir: Path,
    pool_mount: Path,
    expected_app_id: str,
    expected_acct_id: str,
    expected_task_id: str,
    cwd: Path,
) -> None:
    """Start installed server.py under `python3 -I -B` and verify /healthz + /api/status state readback."""
    port = _free_port()
    proxy_tok = f"r5-compat-tok-{plugin_id}"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(cwd),
        "PORT": str(port),
        "STATIC_DIR": str(release_root / "current" / "ui"),
        "NAS_USER_ID": "u10001",
        "XIAOMI_PROXY_TOKEN": proxy_tok,
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-B",
            str(release_root / "current" / "server.py"),
            "--dev",
            "--state-dir",
            str(state_dir),
            "--pool-mount",
            str(pool_mount),
            "--port",
            str(port),
        ],
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        health_payload: dict[str, Any] | None = None
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=2)
                test_case.fail(f"{plugin_id} exited early ({proc.returncode}): {out}\n{err}")
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.5)
                conn.request("GET", "/healthz")
                resp = conn.getresponse()
                body = resp.read().decode("utf-8", errors="replace")
                conn.close()
                if resp.status == 200:
                    health_payload = json.loads(body)
                    break
            except OSError:
                time.sleep(0.08)
        test_case.assertIsNotNone(health_payload, f"{plugin_id} /healthz timed out")
        assert health_payload is not None
        test_case.assertTrue(health_payload.get("ok"), health_payload)
        test_case.assertEqual(health_payload.get("service"), f"xiaomi-{plugin_id}")

        # Verify /api/status reads back preserved account, appId, tasks, and checkpoints.
        mtls_hdrs = {
            "X-Xiaomi-Proxy-Token": proxy_tok,
            "X-Xiaomi-Client-Verify": "SUCCESS",
            "X-Xiaomi-Client-DN": "CN=nas.u10001.client",
            "X-Xiaomi-Authenticated-User": "u10001",
        }
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
        conn.request("GET", f"/plugin/u10001/{plugin_id}/api/status", headers=mtls_hdrs)
        resp = conn.getresponse()
        status_body = json.loads(resp.read().decode("utf-8"))
        conn.close()
        test_case.assertEqual(resp.status, 200, status_body)
        test_case.assertEqual(status_body.get("savedAppId"), expected_app_id)
        test_case.assertEqual((status_body.get("activeAccount") or {}).get("accountId"), expected_acct_id)
        task_ids = [t.get("id") for t in status_body.get("tasks") or []]
        test_case.assertIn(expected_task_id, task_ids)
        test_case.assertNotIn("synthetic-access-token", json.dumps(status_body))
        test_case.assertNotIn("synthetic-refresh-token", json.dumps(status_body))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()


class CloudSyncR5LifecycleAndCompatTest(unittest.TestCase):
    _catalog_dir: Path
    _pub_key: Path
    _signing_key: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls._catalog_dir, cls._pub_key, cls._signing_key = full_catalog_fixture()

    def _run_matrix_for_plugin(
        self,
        *,
        plugin_id: str,
        work: Path,
        legacy_bundle: Path,
        legacy_sig: Path,
        legacy_version: str,
        signing_key: Path,
        pub_key: Path,
        catalog_dir: Path,
        boot_legacy_runtime: bool = False,
    ) -> None:
        spec = json.loads((REPO_ROOT / "adapters" / plugin_id / "spec.json").read_text(encoding="utf-8"))
        cur_ver = spec["version"]
        next_ver = _bump_patch(cur_ver)
        sibling_id = "aliyundrivesync" if plugin_id == "115sync" else "115sync"

        nas_root = work / f"nas-{plugin_id}"
        pool_mount = work / f"pool-{plugin_id}"
        iso_cwd = work / f"cwd-{plugin_id}"
        iso_cwd.mkdir(parents=True, exist_ok=True)
        installer = HubInstaller(catalog_dir, pub_key, "u10001", nas_root, execute_system=False)

        # 1. Install pre-migration v1 bundle and seed representative CloudSync state + v2 ledger.
        res_v1 = installer.install_artifact(legacy_bundle, legacy_sig, package_id=plugin_id, channel="manual")
        self.assertEqual(res_v1["version"], legacy_version)
        release_root = nas_root / spec["releaseRoot"].lstrip("/")
        self.assertTrue((release_root / "current" / "_vendor" / "hub" / "services" / "cloudsync_service.py").is_file())

        state_dir = nas_root / "data" / "plugin" / "cloudsync" / plugin_id
        seeded = _seed_cloudsync_state(state_dir, plugin_id, pool_mount)
        if boot_legacy_runtime:
            _verify_isolated_server_and_status(
                self,
                plugin_id=plugin_id,
                release_root=release_root,
                state_dir=state_dir,
                pool_mount=pool_mount,
                expected_app_id=seeded["saved_app_id"],
                expected_acct_id=seeded["acct_id"],
                expected_task_id=seeded["task_id"],
                cwd=iso_cwd,
            )

        # 2. In-place upgrade v1 -> R5 v2 (current candidate).
        cur_bundle, cur_sig = _build_current_variant(plugin_id, cur_ver, work / "variants", signing_key)
        res_v2 = installer.install_artifact(cur_bundle, cur_sig, package_id=plugin_id, channel="manual")
        self.assertEqual(res_v2["version"], cur_ver)

        # Confirm R5 bundle layout: old monolith removed, own provider package present, sibling absent.
        cur_dir = release_root / "current"
        self.assertFalse((cur_dir / "_vendor" / "hub" / "services" / "cloudsync_service.py").exists())
        self.assertTrue((cur_dir / "_vendor" / "shared" / "plugin_families" / "cloudsync" / "backend.py").is_file())
        self.assertTrue((cur_dir / f"xmhub_{plugin_id}" / "transfer_adapter.py").is_file())
        self.assertFalse((cur_dir / f"xmhub_{sibling_id}").exists())

        # Confirm `python3 -I -B` loads strictly from installed release directory (zero repo leakage).
        probe = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                (
                    "import sys; from pathlib import Path; "
                    f"cur = Path({str(cur_dir)!r}); "
                    "sys.path.insert(0, str(cur / '_vendor')); sys.path.insert(0, str(cur)); "
                    f"import xmhub_{plugin_id} as ap, shared.plugin_families.cloudsync.backend as cb; "
                    "print(Path(ap.__file__).resolve()); print(Path(cb.__file__).resolve())"
                ),
            ],
            cwd=str(iso_cwd),
            capture_output=True,
            text=True,
            check=True,
        )
        loaded_paths = [Path(line.strip()) for line in probe.stdout.strip().splitlines()]
        for lp in loaded_paths:
            self.assertTrue(lp.is_relative_to(cur_dir.resolve()), f"Leaked import outside bundle: {lp}")

        # Boot R5 server under `python3 -I -B` and verify /healthz + /api/status state readback.
        _verify_isolated_server_and_status(
            self,
            plugin_id=plugin_id,
            release_root=release_root,
            state_dir=state_dir,
            pool_mount=pool_mount,
            expected_app_id=seeded["saved_app_id"],
            expected_acct_id=seeded["acct_id"],
            expected_task_id=seeded["task_id"],
            cwd=iso_cwd,
        )
        self.assertEqual(seeded["manifest_file"].read_bytes(), seeded["manifest_bytes"])
        self.assertEqual(seeded["shard_file"].read_bytes(), seeded["shard_bytes"])
        self.assertEqual(seeded["journal_file"].read_bytes(), seeded["journal_bytes"])

        # 3. Patch upgrade -> volatile-wipe restore_managed -> supported same-dataVersion rollback.
        next_bundle, next_sig = _build_current_variant(plugin_id, next_ver, work / "variants", signing_key)
        res_next = installer.install_artifact(next_bundle, next_sig, package_id=plugin_id, channel="manual")
        self.assertEqual(res_next["version"], next_ver)

        shutil.rmtree(nas_root / "home/u10001/plugin", ignore_errors=True)
        shutil.rmtree(nas_root / "data/plugin/www/u10001", ignore_errors=True)
        restore_res = installer.restore_managed()
        self.assertTrue(restore_res["ok"], restore_res)
        self.assertEqual(restore_res["restored"], [plugin_id])

        res_rb = installer.install_artifact(cur_bundle, cur_sig, package_id=plugin_id, channel="manual")
        self.assertEqual(res_rb["version"], cur_ver)
        self.assertEqual(seeded["journal_file"].read_bytes(), seeded["journal_bytes"])

        # 4. §6 Incompatible downgrade protection: dataVersion 2 -> v1/unversioned rejected.
        downgrade_ver = "0.1.12"
        v1_downgrade_bundle, v1_downgrade_sig = _build_current_variant(
            plugin_id, downgrade_ver, work / "variants", signing_key, strip_data_version=True
        )
        with self.assertRaises(HubError) as ctx_manual:
            installer.install_artifact(v1_downgrade_bundle, v1_downgrade_sig, package_id=plugin_id, channel="manual")
        self.assertEqual(ctx_manual.exception.code, "PLUGIN_DATA_INCOMPATIBLE")

        with self.assertRaises(HubError) as ctx_online:
            installer.install_artifact(v1_downgrade_bundle, v1_downgrade_sig, package_id=plugin_id, channel="online")
        self.assertEqual(ctx_online.exception.code, "PLUGIN_DOWNGRADE")

        # Installed version and ledger must remain completely intact after rejected downgrade.
        installed_rec = json.loads(
            (nas_root / "data/plugin/plugin-hub/state" / f"{plugin_id}.json").read_text(encoding="utf-8")
        )
        self.assertEqual(installed_rec["manifest"]["version"], cur_ver)
        self.assertEqual(seeded["journal_file"].read_bytes(), seeded["journal_bytes"])

        # Explicit developer override succeeds.
        res_force = installer.install_artifact(
            v1_downgrade_bundle,
            v1_downgrade_sig,
            package_id=plugin_id,
            channel="manual",
            developer_mode=True,
            force_data_incompatible=True,
        )
        self.assertEqual(res_force["version"], downgrade_ver)

    def test_r5_cloudsync_offline_lifecycle_and_data_version_matrix(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xmhub-r5-cs-offline-") as tmp:
            work = Path(tmp)
            for pid in CLOUDSYNC_PLUGINS:
                with self.subTest(plugin=pid):
                    leg_bundle, leg_sig = _build_synthetic_legacy_v1_bundle(pid, "0.1.12", work, self._signing_key)
                    self._run_matrix_for_plugin(
                        plugin_id=pid,
                        work=work,
                        legacy_bundle=leg_bundle,
                        legacy_sig=leg_sig,
                        legacy_version="0.1.12",
                        signing_key=self._signing_key,
                        pub_key=self._pub_key,
                        catalog_dir=self._catalog_dir,
                        boot_legacy_runtime=False,
                    )

    @unittest.skipUnless(
        os.environ.get("XMHUB_R5_CLOUDSYNC_LEGACY_TREE"),
        "Set XMHUB_R5_CLOUDSYNC_LEGACY_TREE to an exported frozen main commit tree for real pre-R5 upgrade acceptance.",
    )
    def test_opt_in_frozen_main_r5_cloudsync_upgrade_and_rollback(self) -> None:
        legacy_root = Path(os.environ["XMHUB_R5_CLOUDSYNC_LEGACY_TREE"]).resolve()
        self.assertTrue((legacy_root / "hub" / "services" / "cloudsync_service.py").is_file())
        with tempfile.TemporaryDirectory(prefix="xmhub-r5-cs-frozen-") as tmp:
            work = Path(tmp)
            signing_key = work / "keys" / "signing.pem"
            pub_key = work / "keys" / "public.pem"
            ensure_signing_key(signing_key, pub_key, create=True)
            cat_dir = work / "empty-cat"
            cat_dir.mkdir()
            for pid in CLOUDSYNC_PLUGINS:
                with self.subTest(plugin=pid):
                    leg_spec = json.loads((legacy_root / "adapters" / pid / "spec.json").read_text(encoding="utf-8"))
                    leg_ver = leg_spec["version"]
                    leg_cat = work / f"frozen-cat-{pid}"
                    entry = build_plugin_bundle(
                        legacy_root / "adapters" / pid,
                        leg_cat,
                        signing_key,
                        repo_root=legacy_root,
                        allow_missing_rclone=True,
                        allow_missing_mibee_nvr=True,
                        allow_missing_songloft=True,
                    )
                    self._run_matrix_for_plugin(
                        plugin_id=pid,
                        work=work,
                        legacy_bundle=leg_cat / entry["bundle"],
                        legacy_sig=leg_cat / entry["signature"],
                        legacy_version=leg_ver,
                        signing_key=signing_key,
                        pub_key=pub_key,
                        catalog_dir=cat_dir,
                        boot_legacy_runtime=True,
                    )
