"""R5 first-consumer (shared/plugin_runtime) frozen-main to candidate lifecycle & import tests.

Verifies qbittorrent and motrix across real pre-migration bundles built directly from
frozen `main` source code (`_vendor/hub/services/download_service.py` + unallowlisted
`hub/{download_labels,security,operations}.py`, no `_vendor/shared/` or `xmhub_*`) to
post-migration candidate bundles built from `HEAD` (`_vendor/shared/plugin_runtime/*`,
`_vendor/shared/plugin_families/downloader/*`, `xmhub_<plugin>`, allowlisted `hub/*`):
  1. Fresh install of frozen-`main` bundle + persisted state seeding (`{pid}-state.json`,
     `nat.json`, `engine-config/`) + isolated `python3 -I -B` legacy import & `/api/status` check.
  2. Ordinary overwrite upgrade (same-version redeploy and patch-bump upgrade) with atomic
     replacement, zero stale legacy `_vendor` residue, and byte-for-byte state preservation.
  3. Isolated `python3 -I -B` import boundary checks and live `/healthz` + `/api/status`
     persisted state read-back for both frozen-`main` and candidate runtimes.
  4. Volatile-wipe recovery via `HubInstaller.restore_managed()`.
  5. Rollback to frozen-`main` bundle: same-version ordinary rollback succeeds; cross-version
     downgrade preserves `PLUGIN_DATA_INCOMPATIBLE` / `PLUGIN_DOWNGRADE` protections and only
     proceeds under explicit `developer_mode` + `force_data_incompatible`.

Scope boundary (offline simulation vs actual host deployment):
  - Verified here (offline simulation): real `build_plugin_bundle` packaging of frozen `main`
    and `HEAD` sources, real `HubInstaller` (`execute_system=False`) against an isolated
    `nas_root`, `restore_managed()` recovery, `python3 -I -B` isolated module resolution, and
    real loopback HTTP `/healthz` + `/api/status` read-back under `--dev`.
  - Not verified here (actual NAS host deployment): RP05 `systemd` unit activation/restart,
    `nginx` Unix-socket proxy wiring, real Docker container lifecycle, root `iptables` NAT,
    or `install.sh` Hub host self-upgrade.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from hub.installer import HubError, HubInstaller
from hub.manifest import resolve_manifest_lifecycle
from scripts.build_catalog import build_plugin_bundle
from tests._helpers import REPO_ROOT, full_catalog_fixture

R5_DOWNLOADER_IDS = ("qbittorrent", "motrix")

LEGACY_UNALLOWLISTED_HUB_MODULES = (
    "hub/download_labels.py",
    "hub/security.py",
    "hub/operations.py",
    "hub/services/download_service.py",
)

ALLOWLISTED_HUB_MODULES = (
    "hub/log_utils.py",
    "hub/http_delivery.py",
    "hub/notification_reporter.py",
)

SHARED_PLUGIN_RUNTIME_MODULES = (
    "shared.plugin_runtime.download_labels",
    "shared.plugin_runtime.operations",
    "shared.plugin_runtime.sandbox",
    "shared.plugin_runtime.security_io",
    "shared.plugin_runtime.zero_trust_auth",
    "shared.plugin_runtime.zero_trust_handler",
    "shared.plugin_runtime.zero_trust_server",
)

FROZEN_MAIN_EXPORT_PATHS = (
    "LICENSE",
    "COPYING.md",
    "adapters/qbittorrent",
    "adapters/motrix",
    *ALLOWLISTED_HUB_MODULES,
    *LEGACY_UNALLOWLISTED_HUB_MODULES,
)


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _bump_patch(version: str) -> str:
    major, minor, patch = (int(part) for part in version.split("."))
    return f"{major}.{minor}.{patch + 1}"


def _http_get_json(port: int, path: str, timeout: float = 2.0) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Host": f"127.0.0.1:{port}"})
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(raw) if raw else {}
    finally:
        conn.close()


def _isolated_env(state_dir: Path, log_dir: Path) -> dict[str, str]:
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
    return env


def _git_has_frozen_main_sources(ref: str) -> bool:
    """Return True if `ref` resolves to a pre-R5 commit with legacy downloader sources."""
    verify = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", f"{ref}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if verify.returncode != 0:
        return False
    required = {
        "hub/services/download_service.py",
        "adapters/qbittorrent/spec.json",
        "adapters/qbittorrent/runtime/server.py",
        "adapters/motrix/spec.json",
        "adapters/motrix/runtime/server.py",
    }
    post_r5 = {
        "shared/plugin_runtime/security_io.py",
        "adapters/qbittorrent/runtime/xmhub_qbittorrent/driver.py",
        "adapters/motrix/runtime/xmhub_motrix/driver.py",
    }
    probe = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-tree", "-r", "--name-only", ref, "--", *required, *post_r5],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        return False
    present = {line.strip() for line in probe.stdout.splitlines() if line.strip()}
    return required.issubset(present) and present.isdisjoint(post_r5)


def _resolve_frozen_main_ref() -> str:
    """Resolve the frozen `main` commit containing real pre-R5 downloader sources."""
    candidates: list[str] = []
    override = os.environ.get("XMHUB_FROZEN_MAIN_REF", "").strip()
    if override:
        candidates.append(override)
    candidates.extend(["origin/main", "main"])
    for ref in candidates:
        if _git_has_frozen_main_sources(ref):
            return ref

    # Shallow CI checkouts (e.g. actions/checkout fetch-depth: 1) lack origin/main locally;
    # perform a read-only single-commit fetch of origin main into FETCH_HEAD.
    for fetch_args in (
        ["fetch", "--no-tags", "--depth=1", "--filter=blob:none", "origin", "refs/heads/main"],
        ["fetch", "--no-tags", "--depth=1", "origin", "refs/heads/main"],
    ):
        fetch = subprocess.run(
            ["git", "-C", str(REPO_ROOT), *fetch_args],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if fetch.returncode != 0:
            continue
        sha = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "FETCH_HEAD^{commit}"],
            capture_output=True,
            text=True,
            check=False,
        )
        commit_sha = sha.stdout.strip() if sha.returncode == 0 else ""
        if commit_sha and _git_has_frozen_main_sources(commit_sha):
            return commit_sha

    raise RuntimeError(
        "Unable to resolve frozen `main` commit with real pre-R5 downloader sources "
        "(checked XMHUB_FROZEN_MAIN_REF, origin/main, main, and shallow fetch of origin/main)."
    )


def _export_frozen_main_tree(ref: str, dest: Path) -> Path:
    """Export real frozen `main` downloader and vendored Hub files into `dest` via git archive."""
    dest.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "archive", "--format=tar", ref, "--", *FROZEN_MAIN_EXPORT_PATHS],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace")
        raise RuntimeError(f"git archive failed for frozen main ref {ref!r}: {err}")
    dest_resolved = dest.resolve()
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as archive:
        for member in archive.getmembers():
            if not (member.isfile() or member.isdir()):
                continue
            target = (dest_resolved / member.name).resolve()
            if not target.is_relative_to(dest_resolved):
                raise RuntimeError(f"Unexpected archive entry outside destination: {member.name!r}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            extracted = archive.extractfile(member)
            if extracted is None:
                continue
            with extracted:
                target.write_bytes(extracted.read())
    return dest


def _build_frozen_main_bundle(
    plugin_id: str,
    frozen_repo: Path,
    work_dir: Path,
    signing_key: Path,
) -> tuple[Path, Path, str]:
    """Build a signed pre-R5 bundle directly from exported frozen `main` source files."""
    adapter_dir = frozen_repo / "adapters" / plugin_id
    spec = json.loads((adapter_dir / "spec.json").read_text(encoding="utf-8"))
    version = str(spec["version"])
    out_cat = work_dir / f"frozen-main-cat-{plugin_id}-{version}"
    entry = build_plugin_bundle(
        adapter_dir,
        out_cat,
        signing_key,
        repo_root=frozen_repo,
        allow_missing_rclone=True,
        allow_missing_mibee_nvr=True,
        allow_missing_songloft=True,
    )
    return out_cat / entry["bundle"], out_cat / entry["signature"], version


def _build_candidate_bundle(
    plugin_id: str,
    version: str,
    work_dir: Path,
    signing_key: Path,
) -> tuple[Path, Path]:
    """Build a signed post-R5 candidate bundle directly from current HEAD sources."""
    adapter_copy = work_dir / f"cand-adapter-{plugin_id}-{version}"
    shutil.copytree(REPO_ROOT / "adapters" / plugin_id, adapter_copy)
    spec_path = adapter_copy / "spec.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    spec["version"] = version
    spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    out_cat = work_dir / f"cand-cat-{plugin_id}-{version}"
    entry = build_plugin_bundle(
        adapter_copy,
        out_cat,
        signing_key,
        repo_root=REPO_ROOT,
        allow_missing_rclone=True,
        allow_missing_mibee_nvr=True,
        allow_missing_songloft=True,
    )
    return out_cat / entry["bundle"], out_cat / entry["signature"]


class R5DownloaderMigrationLifecycleTest(unittest.TestCase):
    _catalog_dir: Path
    _pub_key: Path
    _signing_key: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls._catalog_dir, cls._pub_key, cls._signing_key = full_catalog_fixture()

    def _seed_persisted_state(self, plugin_id: str, nas_root: Path, spec: dict[str, Any]) -> dict[Path, bytes]:
        manifest = {
            "id": plugin_id,
            "paths": {"releaseRoot": spec["releaseRoot"], "uiKey": spec["uiKey"], "iconName": spec["iconName"]},
            "lifecycle": spec.get("lifecycle"),
        }
        lc = resolve_manifest_lifecycle(manifest, plugin_id=plugin_id)
        config_dirs = list(lc["cleanTargets"]["config"])
        self.assertGreaterEqual(len(config_dirs), 2)

        state_dir = nas_root / f"data/backup/plugins/{plugin_id}/state"
        engine_dir = nas_root / f"data/plugin/{plugin_id}/engine-config"
        state_dir.mkdir(parents=True, exist_ok=True)
        engine_dir.mkdir(parents=True, exist_ok=True)

        state_payload = {
            "downloadLimitMib": 42,
            "uploadLimitMib": 13,
            "speedSchedule": {
                "enabled": False,
                "rules": [],
            },
            "tasks": [],
            "cancelledPending": [],
            "pendingFileCleanup": [],
        }
        state_file = state_dir / f"{plugin_id}-state.json"
        nat_file = state_dir / "nat.json"
        engine_cfg = engine_dir / ("qBittorrent.conf" if plugin_id == "qbittorrent" else "settings.json")

        files = {
            state_file: (json.dumps(state_payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"),
            nat_file: b'{"enabled":false,"cidr":""}\n',
            engine_cfg: (
                b"[Preferences]\nWebUI\\Port=18080\n"
                if plugin_id == "qbittorrent"
                else b'{"rpc-listen-port":16800}\n'
            ),
        }
        for path, data in files.items():
            path.write_bytes(data)
        return files

    def _assert_layout_legacy(self, plugin_id: str, current: Path, frozen_repo: Path) -> None:
        self.assertTrue((current / "server.py").is_file())
        self.assertEqual(
            (current / "server.py").read_bytes(),
            (frozen_repo / "adapters" / plugin_id / "runtime" / "server.py").read_bytes(),
        )
        for mod_rel in (*ALLOWLISTED_HUB_MODULES, *LEGACY_UNALLOWLISTED_HUB_MODULES):
            vendored = current / "_vendor" / mod_rel
            self.assertTrue(vendored.is_file(), f"missing legacy {mod_rel}")
            self.assertEqual(vendored.read_bytes(), (frozen_repo / mod_rel).read_bytes())
        self.assertFalse((current / "_vendor" / "shared").exists(), "legacy layout must not contain _vendor/shared")
        self.assertFalse((current / f"xmhub_{plugin_id}").exists(), f"legacy layout must not contain xmhub_{plugin_id}")

    def _assert_legacy_isolated_imports(self, plugin_id: str, current: Path, state_dir: Path, log_dir: Path) -> None:
        probe = (
            "import importlib, importlib.util, os, sys\n"
            "rt, rr, pid = os.path.realpath(sys.argv[1]), os.path.realpath(sys.argv[2]), sys.argv[3]\n"
            "sp = importlib.util.spec_from_file_location('r5_legacy_server', os.path.join(rt, 'server.py'))\n"
            "mod = importlib.util.module_from_spec(sp)\n"
            "sp.loader.exec_module(mod)\n"
            "req_hub = [\n"
            "  'hub.services.download_service',\n"
            "  'hub.download_labels',\n"
            "  'hub.security',\n"
            "  'hub.operations',\n"
            "  'hub.log_utils',\n"
            "  'hub.http_delivery',\n"
            "  'hub.notification_reporter',\n"
            "]\n"
            "for name in req_hub:\n"
            "  m = importlib.import_module(name)\n"
            "  f = os.path.realpath(str(m.__file__))\n"
            "  assert f.startswith(os.path.join(rt, '_vendor', 'hub') + os.sep), (name, f)\n"
            "for absent in ('shared.plugin_runtime.security_io', f'xmhub_{pid}.driver'):\n"
            "  try:\n"
            "    importlib.import_module(absent)\n"
            "  except ModuleNotFoundError:\n"
            "    pass\n"
            "  else:\n"
            "    raise AssertionError(f'post-R5 module unexpectedly importable in legacy runtime: {absent}')\n"
            "leaks = [\n"
            "  (n, getattr(m, '__file__', None))\n"
            "  for n, m in sys.modules.items()\n"
            "  if getattr(m, '__file__', None) and os.path.realpath(str(m.__file__)).startswith(rr + os.sep)\n"
            "]\n"
            "assert not leaks, f'repo-root import leak: {leaks}'\n"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", probe, str(current), str(REPO_ROOT.resolve()), plugin_id],
            cwd=str(current),
            env=_isolated_env(state_dir, log_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def _assert_layout_candidate(self, plugin_id: str, current: Path) -> None:
        self.assertTrue((current / "server.py").is_file())
        self.assertTrue((current / f"xmhub_{plugin_id}" / "driver.py").is_file())
        self.assertTrue((current / "_vendor" / "shared" / "plugin_runtime" / "security_io.py").is_file())
        self.assertTrue((current / "_vendor" / "shared" / "plugin_families" / "downloader" / "backend.py").is_file())
        for mod_rel in ALLOWLISTED_HUB_MODULES:
            self.assertTrue((current / "_vendor" / mod_rel).is_file(), f"missing allowlisted {mod_rel}")
        for mod_rel in LEGACY_UNALLOWLISTED_HUB_MODULES:
            self.assertFalse(
                (current / "_vendor" / mod_rel).exists(),
                f"stale legacy vendor file remained after upgrade: {mod_rel}",
            )

    def _assert_candidate_isolated_imports(self, plugin_id: str, current: Path, state_dir: Path, log_dir: Path) -> None:
        probe = (
            "import importlib, importlib.util, os, sys\n"
            "rt, rr, pid = os.path.realpath(sys.argv[1]), os.path.realpath(sys.argv[2]), sys.argv[3]\n"
            "sp = importlib.util.spec_from_file_location('r5_server', os.path.join(rt, 'server.py'))\n"
            "mod = importlib.util.module_from_spec(sp)\n"
            "sp.loader.exec_module(mod)\n"
            "req_shared = [\n"
            "  'shared.plugin_runtime.download_labels',\n"
            "  'shared.plugin_runtime.operations',\n"
            "  'shared.plugin_runtime.sandbox',\n"
            "  'shared.plugin_runtime.security_io',\n"
            "  'shared.plugin_runtime.zero_trust_auth',\n"
            "  'shared.plugin_runtime.zero_trust_handler',\n"
            "  'shared.plugin_runtime.zero_trust_server',\n"
            "  'shared.plugin_families.downloader.backend',\n"
            "  'shared.plugin_families.downloader.http_server',\n"
            "]\n"
            "for name in req_shared:\n"
            "  m = importlib.import_module(name)\n"
            "  f = os.path.realpath(str(m.__file__))\n"
            "  assert f.startswith(os.path.join(rt, '_vendor', 'shared') + os.sep), (name, f)\n"
            "drv = importlib.import_module(f'xmhub_{pid}.driver')\n"
            "df = os.path.realpath(str(drv.__file__))\n"
            "assert df.startswith(os.path.join(rt, f'xmhub_{pid}') + os.sep), df\n"
            "for forbidden in ('hub.security', 'hub.operations', 'hub.download_labels', 'hub.services.download_service'):\n"
            "  try:\n"
            "    importlib.import_module(forbidden)\n"
            "  except ModuleNotFoundError:\n"
            "    pass\n"
            "  else:\n"
            "    raise AssertionError(f'unallowlisted module unexpectedly importable: {forbidden}')\n"
            "leaks = [\n"
            "  (n, getattr(m, '__file__', None))\n"
            "  for n, m in sys.modules.items()\n"
            "  if getattr(m, '__file__', None) and os.path.realpath(str(m.__file__)).startswith(rr + os.sep)\n"
            "]\n"
            "assert not leaks, f'repo-root import leak: {leaks}'\n"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", probe, str(current), str(REPO_ROOT.resolve()), plugin_id],
            cwd=str(current),
            env=_isolated_env(state_dir, log_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def _assert_isolated_runtime_health_and_state(
        self,
        plugin_id: str,
        current: Path,
        state_dir: Path,
        engine_dir: Path,
        pool_dir: Path,
        log_dir: Path,
        *,
        expect_limits: tuple[int, int] | None = None,
    ) -> None:
        (pool_dir / "u10001" / "data").mkdir(parents=True, exist_ok=True)
        log_dir.mkdir(parents=True, exist_ok=True)
        port = _free_loopback_port()
        cmd = [
            sys.executable, "-I", "-B", str(current / "server.py"),
            "--dev",
            "--host", "127.0.0.1", "--port", str(port),
            "--state-dir", str(state_dir),
            "--ui-dir", str(current / "ui"),
            "--pool-mount", str(pool_dir),
            "--user-id", "u10001",
            "--engine-config-dir", str(engine_dir),
            "--nat-state-file", str(state_dir / "nat.json"),
            "--data-partition-probe", str(state_dir),
        ]
        proc = subprocess.Popen(
            cmd,
            cwd=str(current),
            env=_isolated_env(state_dir, log_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 12.0
            last_err: Exception | None = None
            status = 0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=2)
                    self.fail(f"{plugin_id} exited early ({proc.returncode}): {err or out}")
                try:
                    status, _ = _http_get_json(port, "/healthz")
                    break
                except OSError as exc:
                    last_err = exc
                    time.sleep(0.1)
            else:
                self.fail(f"{plugin_id} did not answer /healthz within 12s (last error: {last_err})")
            self.assertEqual(status, 200)

            if expect_limits is not None:
                st_code, st_payload = _http_get_json(port, "/api/status")
                self.assertEqual(st_code, 200, st_payload)
                self.assertEqual(st_payload.get("providerId"), plugin_id, st_payload)
                limits = st_payload.get("speedLimits") or {}
                self.assertEqual(limits.get("downloadLimitMib"), expect_limits[0], st_payload)
                self.assertEqual(limits.get("uploadLimitMib"), expect_limits[1], st_payload)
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

    def test_pre_to_post_migration_install_upgrade_restore_rollback_and_isolated_imports(self) -> None:
        frozen_ref = _resolve_frozen_main_ref()
        with tempfile.TemporaryDirectory(prefix="xmhub-r5-mig-") as tmp:
            work = Path(tmp)
            frozen_repo = _export_frozen_main_tree(frozen_ref, work / "frozen-main-repo")
            for pid in R5_DOWNLOADER_IDS:
                spec = json.loads((REPO_ROOT / "adapters" / pid / "spec.json").read_text(encoding="utf-8"))
                cur_ver = spec["version"]
                next_ver = _bump_patch(cur_ver)
                nas_root = work / f"nas-{pid}"
                pool_dir = work / f"pool-{pid}"
                log_dir = work / f"logs-{pid}"
                release_root = nas_root / spec["releaseRoot"].lstrip("/")
                current = release_root / "current"
                state_dir = nas_root / f"data/backup/plugins/{pid}/state"
                engine_dir = nas_root / f"data/plugin/{pid}/engine-config"

                installer = HubInstaller(
                    self._catalog_dir,
                    self._pub_key,
                    "u10001",
                    nas_root,
                    execute_system=False,
                )

                pre_bundle, pre_sig, pre_ver = _build_frozen_main_bundle(
                    pid, frozen_repo, work / "bundles", self._signing_key
                )
                self.assertEqual(pre_ver, cur_ver)
                cand_same_bundle, cand_same_sig = _build_candidate_bundle(pid, cur_ver, work / "bundles", self._signing_key)
                cand_next_bundle, cand_next_sig = _build_candidate_bundle(pid, next_ver, work / "bundles", self._signing_key)

                with self.subTest(plugin=pid, frozen_ref=frozen_ref):
                    # 1. Fresh install of real frozen-main bundle + realistic persisted state.
                    res_pre = installer.install_artifact(pre_bundle, pre_sig, package_id=pid, channel="manual")
                    self.assertEqual(res_pre["version"], pre_ver)
                    self._assert_layout_legacy(pid, current, frozen_repo)
                    persisted = self._seed_persisted_state(pid, nas_root, spec)
                    self._assert_legacy_isolated_imports(pid, current, state_dir, log_dir)
                    self._assert_isolated_runtime_health_and_state(
                        pid, current, state_dir, engine_dir, pool_dir, log_dir, expect_limits=(42, 13),
                    )

                    # 2. Ordinary same-version overwrite upgrade (frozen main -> post-migration candidate).
                    res_same = installer.install_artifact(cand_same_bundle, cand_same_sig, package_id=pid, channel="manual")
                    self.assertEqual(res_same["version"], cur_ver)
                    self._assert_layout_candidate(pid, current)
                    for path, expected in persisted.items():
                        self.assertEqual(path.read_bytes(), expected)
                    self._assert_candidate_isolated_imports(pid, current, state_dir, log_dir)
                    self._assert_isolated_runtime_health_and_state(
                        pid, current, state_dir, engine_dir, pool_dir, log_dir, expect_limits=(42, 13),
                    )

                    # 3. Ordinary same-version rollback (post-migration candidate -> frozen main).
                    res_rb_same = installer.install_artifact(pre_bundle, pre_sig, package_id=pid, channel="manual")
                    self.assertEqual(res_rb_same["version"], pre_ver)
                    self._assert_layout_legacy(pid, current, frozen_repo)
                    for path, expected in persisted.items():
                        self.assertEqual(path.read_bytes(), expected)
                    self._assert_legacy_isolated_imports(pid, current, state_dir, log_dir)
                    self._assert_isolated_runtime_health_and_state(
                        pid, current, state_dir, engine_dir, pool_dir, log_dir, expect_limits=(42, 13),
                    )

                    # 4. Ordinary patch-bump overwrite upgrade (frozen main -> post-migration candidate next_ver).
                    res_next = installer.install_artifact(cand_next_bundle, cand_next_sig, package_id=pid, channel="manual")
                    self.assertEqual(res_next["version"], next_ver)
                    self._assert_layout_candidate(pid, current)
                    for path, expected in persisted.items():
                        self.assertEqual(path.read_bytes(), expected)
                    self._assert_candidate_isolated_imports(pid, current, state_dir, log_dir)
                    self._assert_isolated_runtime_health_and_state(
                        pid, current, state_dir, engine_dir, pool_dir, log_dir, expect_limits=(42, 13),
                    )

                    # 5. Volatile-wipe recovery preserves runtime layout, persisted state, imports, and /api/status.
                    shutil.rmtree(nas_root / "home/u10001/plugin", ignore_errors=True)
                    shutil.rmtree(nas_root / "data/plugin/www/u10001", ignore_errors=True)
                    restore_res = installer.restore_managed()
                    self.assertTrue(restore_res["ok"], restore_res)
                    self.assertEqual(restore_res["restored"], [pid])
                    self.assertTrue((nas_root / f"data/plugin/www/u10001/{spec['uiKey']}/index.html").is_file())
                    self._assert_layout_candidate(pid, current)
                    for path, expected in persisted.items():
                        self.assertEqual(path.read_bytes(), expected)
                    self._assert_candidate_isolated_imports(pid, current, state_dir, log_dir)
                    self._assert_isolated_runtime_health_and_state(
                        pid, current, state_dir, engine_dir, pool_dir, log_dir, expect_limits=(42, 13),
                    )

                    # 6. Cross-version downgrade (next_ver -> frozen main cur_ver) preserves existing protections.
                    with self.assertRaises(HubError) as ctx_manual:
                        installer.install_artifact(pre_bundle, pre_sig, package_id=pid, channel="manual")
                    self.assertEqual(ctx_manual.exception.code, "PLUGIN_DATA_INCOMPATIBLE")

                    with self.assertRaises(HubError) as ctx_online:
                        installer.install_artifact(pre_bundle, pre_sig, package_id=pid, channel="online")
                    self.assertEqual(ctx_online.exception.code, "PLUGIN_DOWNGRADE")

                    # Active post-migration candidate must remain intact and healthy after rejected downgrade.
                    self._assert_layout_candidate(pid, current)
                    self._assert_candidate_isolated_imports(pid, current, state_dir, log_dir)

                    # Explicit developer_mode + force_data_incompatible rollback succeeds and cleans new layout.
                    res_rb_force = installer.install_artifact(
                        pre_bundle,
                        pre_sig,
                        package_id=pid,
                        channel="manual",
                        developer_mode=True,
                        force_data_incompatible=True,
                    )
                    self.assertEqual(res_rb_force["version"], pre_ver)
                    self._assert_layout_legacy(pid, current, frozen_repo)
                    for path, expected in persisted.items():
                        self.assertEqual(path.read_bytes(), expected)
                    self._assert_legacy_isolated_imports(pid, current, state_dir, log_dir)
                    self._assert_isolated_runtime_health_and_state(
                        pid, current, state_dir, engine_dir, pool_dir, log_dir, expect_limits=(42, 13),
                    )


if __name__ == "__main__":
    unittest.main()
