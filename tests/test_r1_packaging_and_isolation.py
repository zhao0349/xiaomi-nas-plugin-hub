"""R1 contract tests: unified ownership, packaging mapping, and 11-plugin isolated lifecycle/startup."""

from __future__ import annotations

import ast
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
from hub.manifest import LEGACY_V16_MANIFEST_FALLBACKS, resolve_manifest_lifecycle
from hub.signing import ensure_signing_key, sign_detached
from scripts import build_bootstrap, build_catalog, check_refactor_gate, verify_release
from scripts.build_catalog import (
    ALL_PLUGIN_IDS,
    PLUGIN_FAMILY_MEMBERS,
    build_plugin_bundle,
    plugin_backend_package_name,
    validate_vendor_module_path,
)
from tests._helpers import REPO_ROOT, full_catalog_fixture

# Keep legacy vendorModules ownership assertions tied to the registered families.
FAMILY_SHARED_HUB_SERVICES: dict[str, str] = {
    "hub/services/cloudsync_service.py": "cloudsync",
    "hub/services/download_service.py": "downloader",
    "hub/services/xiaomi_auth.py": "xiaomi_account",
}

UNIX_HTTP_PLUGINS = frozenset({"micloudbackup", "songloft"})


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _bump_patch_version(version: str) -> str:
    major, minor, patch = (int(part) for part in version.split("."))
    return f"{major}.{minor}.{patch + 1}"


def _build_adapter_variant(
    plugin_id: str,
    version: str,
    work_dir: Path,
    signing_key: Path,
    *,
    strip_data_version: bool = False,
) -> tuple[Path, Path]:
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
    bundle_file = out_cat / entry["bundle"]
    sig_file = out_cat / entry["signature"]
    return bundle_file, sig_file


def _collect_transitive_hub_imports(plugin_id: str, spec: dict[str, Any], py_files: set[str]) -> set[str]:
    roots = sorted(p for p in py_files if p.startswith(f"adapters/{plugin_id}/runtime/"))
    if spec.get("entry") == {"type": "unix-http"}:
        roots.append("plugin_sdk/runtime.py")

    def _direct_hub_imports(rel_path: str) -> set[str]:
        tree = ast.parse((REPO_ROOT / rel_path).read_text(encoding="utf-8"), filename=rel_path)
        deps: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("hub."):
                        parts = alias.name.split(".")
                        idx = 3 if parts[1] == "services" and len(parts) >= 3 else 2
                        deps.add("/".join(parts[:idx]) + ".py")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if node.level > 0 and rel_path.startswith("hub/"):
                    pkg = rel_path[:-3].split("/")[:-1]
                    up = node.level - 1
                    base = pkg[: max(0, len(pkg) - up)] if up > 0 else pkg
                    mod = ".".join(base + ([mod] if mod else []))
                if mod == "hub":
                    for alias in node.names:
                        deps.add(f"hub/{alias.name}.py")
                elif mod == "hub.services":
                    for alias in node.names:
                        deps.add(f"hub/services/{alias.name}.py")
                elif mod.startswith("hub."):
                    parts = mod.split(".")
                    if parts[1] == "services" and len(parts) >= 3:
                        deps.add(f"hub/services/{parts[2]}.py")
                    else:
                        deps.add(f"hub/{parts[1]}.py")
        return {d for d in deps if d in py_files and d != rel_path}

    visited = set(roots)
    queue = list(roots)
    used_hub: set[str] = set()
    while queue:
        cur = queue.pop(0)
        for dep in _direct_hub_imports(cur):
            if dep.startswith("hub/"):
                used_hub.add(dep)
            if dep not in visited:
                visited.add(dep)
                queue.append(dep)
    return used_hub


def _unix_http_get(socket_path: Path, path: str, timeout: float = 2.0) -> tuple[int, str]:
    conn = http.client.HTTPConnection("localhost", timeout=timeout)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    sock.connect(str(socket_path))
    conn.sock = sock
    try:
        conn.request("GET", path, headers={"Host": "localhost"})
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        return resp.status, body
    finally:
        conn.close()


def _tcp_http_get(port: int, path: str, timeout: float = 2.0) -> tuple[int, str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Host": f"127.0.0.1:{port}"})
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        return resp.status, body
    finally:
        conn.close()


def _make_synthetic_adapter_tree(root: Path, plugin_id: str, numeric_id: int, port: int, *, vendor_modules: list[str], runtime_map: dict[str, str], files: dict[str, str]) -> Path:
    adapter = root / "adapters" / plugin_id
    (adapter / "ui").mkdir(parents=True, exist_ok=True)
    (adapter / "ui" / "index.html").write_text("<h1>ok</h1>\n", encoding="utf-8")
    icon_bytes = (REPO_ROOT / "adapters" / "devicemanager" / "assets" / "devicemanager.png").read_bytes()
    (adapter / "assets").mkdir(parents=True, exist_ok=True)
    (adapter / "assets" / f"{plugin_id}.png").write_bytes(icon_bytes)
    service_name = f"xiaomi-{plugin_id}.service"
    nginx_name = f"xiaomi-{plugin_id}.conf"
    (adapter / service_name).write_text("[Service]\n", encoding="utf-8")
    (adapter / nginx_name).write_text("# conf\n", encoding="utf-8")
    for rel, content in files.items():
        target = adapter / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    spec = {
        "id": plugin_id,
        "name": f"Synth {plugin_id}",
        "version": "1.0.0",
        "category": "backup",
        "summary": "Synthetic packaging contract fixture",
        "pluginId": numeric_id,
        "port": port,
        "releaseRoot": f"/data/plugin/{plugin_id}",
        "uiKey": plugin_id,
        "iconSource": f"assets/{plugin_id}.png",
        "iconName": f"{plugin_id}.icon",
        "runtime": runtime_map,
        "vendorModules": vendor_modules,
        "ui": "ui",
        "serviceTemplate": service_name,
        "service": service_name,
        "nginxTemplate": nginx_name,
        "nginx": nginx_name,
        "healthPath": "/healthz",
        "firstPartySocketBridge": True,
        "verification": {"requireVendoredSecurity": False},
        "registry": {
            "icon": f"/icon/{plugin_id}.icon",
            "frontend": {"title": plugin_id, "type": "url", "sortid": numeric_id},
            "info": {"tags": ["test"], "publisher": "community"},
        },
    }
    (adapter / "spec.json").write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    return adapter


class R1OwnershipAndPackagingContractTest(unittest.TestCase):
    def test_single_ownership_registry_and_unique_backend_package_names(self) -> None:
        self.assertEqual(PLUGIN_FAMILY_MEMBERS, check_refactor_gate.PLUGIN_FAMILY_MEMBERS)
        adapter_ids = {p.parent.name for p in (REPO_ROOT / "adapters").glob("*/spec.json")}
        self.assertEqual(len(adapter_ids), 11)
        self.assertEqual(set(ALL_PLUGIN_IDS), adapter_ids)
        self.assertEqual(set(check_refactor_gate.VITE_BUILT_PLUGINS), adapter_ids)
        self.assertEqual(set(LEGACY_V16_MANIFEST_FALLBACKS.keys()), adapter_ids)

        pkgs = [plugin_backend_package_name(pid) for pid in ALL_PLUGIN_IDS]
        self.assertEqual(len(set(pkgs)), len(ALL_PLUGIN_IDS))
        self.assertEqual(plugin_backend_package_name("115sync"), "xmhub_115sync")
        self.assertEqual(plugin_backend_package_name("abc-def"), "xmhub_abc_def")
        for bad_id in ("", "A", "ab", "bad_id", "-lead", "../escape"):
            with self.subTest(bad_id=bad_id), self.assertRaises(RuntimeError):
                plugin_backend_package_name(bad_id)

        mapped = check_refactor_gate._module_paths(
            [f"adapters/{pid}/runtime/{plugin_backend_package_name(pid)}/worker.py" for pid in ALL_PLUGIN_IDS]
            + ["adapters/abc-def/runtime/xmhub_abc_def/worker.py"]
        )
        for pid in (*ALL_PLUGIN_IDS, "abc-def"):
            pkg = plugin_backend_package_name(pid)
            self.assertEqual(mapped[f"{pkg}.worker"], f"adapters/{pid}/runtime/{pkg}/worker.py")

    def test_eleven_plugins_vendor_modules_match_exact_transitive_imports_and_family_boundaries(self) -> None:
        py_files = {
            p.relative_to(REPO_ROOT).as_posix()
            for root_name in ("hub", "adapters", "plugin_sdk")
            for p in (REPO_ROOT / root_name).rglob("*.py")
        }
        for pid in ALL_PLUGIN_IDS:
            spec = json.loads((REPO_ROOT / "adapters" / pid / "spec.json").read_text(encoding="utf-8"))
            declared = set(spec.get("vendorModules", []))
            used = _collect_transitive_hub_imports(pid, spec, py_files)
            with self.subTest(plugin=pid):
                self.assertEqual(sorted(declared - used), [], f"{pid} has unused vendorModules")
                self.assertEqual(sorted(used - declared), [], f"{pid} is missing transitive vendorModules")
                for mod in declared:
                    family = FAMILY_SHARED_HUB_SERVICES.get(mod)
                    if family is not None:
                        self.assertIn(pid, PLUGIN_FAMILY_MEMBERS[family], f"{pid} must not vendor {mod}")

    def test_synthetic_shared_runtime_family_unique_package_and_fail_closed_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            synth_repo = work / "repo"
            for name in ("LICENSE", "COPYING.md"):
                target = synth_repo / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("public license\n", encoding="utf-8")
            (synth_repo / "shared" / "plugin_runtime").mkdir(parents=True)
            (synth_repo / "shared" / "plugin_runtime" / "sample_util.py").write_text("VALUE = 7\n", encoding="utf-8")
            (synth_repo / "shared" / "plugin_families" / "cloudsync").mkdir(parents=True)
            (synth_repo / "shared" / "plugin_families" / "cloudsync" / "sample_engine.py").write_text("ENGINE = 'cs'\n", encoding="utf-8")
            (synth_repo / "shared" / "plugin_families" / "unknown").mkdir(parents=True)
            (synth_repo / "shared" / "plugin_families" / "unknown" / "evil.py").write_text("BAD = 1\n", encoding="utf-8")
            (synth_repo / "shared" / "__init__.py").write_text("", encoding="utf-8")
            (synth_repo / "shared" / "plugin_families" / "__init__.py").write_text("", encoding="utf-8")

            adapter_115 = _make_synthetic_adapter_tree(
                synth_repo,
                "115sync",
                12115,
                19115,
                vendor_modules=[
                    "shared/plugin_runtime/sample_util.py",
                    "shared/plugin_families/cloudsync/sample_engine.py",
                ],
                runtime_map={"runtime/server.py": "server.py", "runtime/xmhub_115sync": "xmhub_115sync", "ui": "ui"},
                files={
                    "runtime/xmhub_115sync/__init__.py": "",
                    "runtime/xmhub_115sync/worker.py": "TAG = 'ok-115'\n",
                    "runtime/server.py": (
                        "import sys\nfrom pathlib import Path\n"
                        "rt = Path(__file__).resolve().parent\n"
                        "sys.path.insert(0, str(rt / '_vendor'))\n"
                        "from shared.plugin_runtime.sample_util import VALUE\n"
                        "from shared.plugin_families.cloudsync.sample_engine import ENGINE\n"
                        "from xmhub_115sync.worker import TAG\n"
                        "assert (VALUE, ENGINE, TAG) == (7, 'cs', 'ok-115')\n"
                    ),
                },
            )
            adapter_docker = _make_synthetic_adapter_tree(
                synth_repo,
                "dockerctl",
                12097,
                19097,
                vendor_modules=[],
                runtime_map={"runtime/server.py": "server.py", "runtime/xmhub_dockerctl": "xmhub_dockerctl", "ui": "ui"},
                files={
                    "runtime/xmhub_dockerctl/__init__.py": "",
                    "runtime/xmhub_dockerctl/worker.py": "NAME = 'self-contained'\n",
                    "runtime/server.py": "from xmhub_dockerctl.worker import NAME\nassert NAME == 'self-contained'\n",
                },
            )
            key = work / "keys" / "signing.pem"
            cat_dir = work / "catalog"
            pub = cat_dir / "repository-public.pem"
            fp = ensure_signing_key(key, pub, create=True)
            (cat_dir / "repository-public.sha256").write_text(fp + "\n", encoding="ascii")
            pkgs = [
                build_plugin_bundle(adapter_115, cat_dir, key, repo_root=synth_repo),
                build_plugin_bundle(adapter_docker, cat_dir, key, repo_root=synth_repo),
            ]
            # Verify isolated python -I smoke runs BOTH for _vendor/shared and zero-_vendor self-contained bundles.
            from hub.manifest import catalog_document
            from hub.signing import sha256_digest

            cat_doc = catalog_document(pkgs, 1762420000)
            (cat_dir / "catalog.json").write_text(json.dumps(cat_doc, indent=2) + "\n", encoding="utf-8")
            sign_detached(cat_dir / "catalog.json", key, cat_dir / "catalog.json.sig")
            sums = [
                f"{sha256_digest(p)}  {p.relative_to(cat_dir).as_posix()}\n"
                for p in sorted(cat_dir.rglob("*"))
                if p.is_file() and p.name != "SHA256SUMS.txt"
            ]
            (cat_dir / "SHA256SUMS.txt").write_text("".join(sums), encoding="ascii")
            report = verify_release.verify_release_catalog(cat_dir, repo_root=synth_repo)
            self.assertCountEqual(report["verifiedPackages"], ["115sync", "dockerctl"])

            # Fail-closed vendorModules boundaries.
            for pid, bad_mod in (
                ("dockerctl", "shared/plugin_families/cloudsync/sample_engine.py"),
                ("115sync", "shared/plugin_families/unknown/evil.py"),
                ("115sync", "shared/__init__.py"),
                ("115sync", "shared/plugin_families/__init__.py"),
                ("115sync", "adapters/dockerctl/runtime/server.py"),
            ):
                with self.subTest(pid=pid, bad_mod=bad_mod), self.assertRaises(RuntimeError):
                    validate_vendor_module_path(pid, bad_mod, repo_root=synth_repo)

            # Fail-closed spec.runtime test-leak and wrong-package guards.
            bad_cases = (
                ("test_file", {"runtime/xmhub_115sync/test_leak.py": ""}),
                ("tests_dir", {"runtime/xmhub_115sync/tests/helper.py": ""}),
                ("foreign_pkg", {"runtime/xmhub_motrix/worker.py": ""}),
            )
            for label, extra in bad_cases:
                with self.subTest(bad_runtime=label):
                    bad_adapter = _make_synthetic_adapter_tree(
                        work / f"bad-{label}",
                        "115sync",
                        12116,
                        19116,
                        vendor_modules=[],
                        runtime_map={"runtime/server.py": "server.py", "runtime/xmhub_115sync": "xmhub_115sync", "ui": "ui"}
                        if label != "foreign_pkg"
                        else {"runtime/server.py": "server.py", "runtime/xmhub_motrix": "xmhub_motrix", "ui": "ui"},
                        files={"runtime/server.py": "", "runtime/xmhub_115sync/__init__.py": "", **extra},
                    )
                    with self.assertRaises(RuntimeError):
                        build_plugin_bundle(bad_adapter, work / f"bad-cat-{label}", key, repo_root=synth_repo)

    def test_build_bootstrap_excludes_hub_services_and_shared_plugin_families(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            src_tar = work / "src.tar"
            key = work / "keys" / "signing.pem"
            pub = work / "keys" / "public.pem"
            fp = ensure_signing_key(key, pub, create=True)
            entries = {
                "hub/VERSION": b"1.6.1\n",
                "hub/official-release-key.sha256": b"",
                "hub/app.py": b"OK = 1\n",
                "hub/services/leak.py": b"BAD = 1\n",
                "shared/plugin_families/cloudsync/leak.py": b"BAD = 2\n",
                "shared/plugin_runtime/ok.py": b"OK = 2\n",
            }
            with tarfile.open(src_tar, "w") as tf:
                for name, data in entries.items():
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
            cat = work / "catalog"
            cat.mkdir()
            (cat / "catalog.json").write_text("{}\n", encoding="utf-8")
            out_archive = work / "xmhub-bootstrap.tar.gz"
            build_bootstrap.build_archive(src_tar, cat, out_archive, fp)
            with tarfile.open(out_archive, "r:gz") as tf:
                names = set(tf.getnames())
            self.assertIn("hub/app.py", names)
            self.assertIn("shared/plugin_runtime/ok.py", names)
            self.assertFalse(any(n == "hub/services" or n.startswith("hub/services/") for n in names))
            self.assertFalse(
                any(n == "shared/plugin_families" or n.startswith("shared/plugin_families/") for n in names)
            )


class R1ElevenPluginsIsolationAndCompatibilityTest(unittest.TestCase):
    _catalog_dir: Path
    _pub_key: Path
    _signing_key: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls._catalog_dir, cls._pub_key, cls._signing_key = full_catalog_fixture()

    def _marker_dirs(self, pid: str, spec: dict[str, Any]) -> list[str]:
        manifest = {
            "id": pid,
            "paths": {"releaseRoot": spec["releaseRoot"], "uiKey": spec["uiKey"], "iconName": spec["iconName"]},
            "lifecycle": spec.get("lifecycle"),
        }
        lc = resolve_manifest_lifecycle(manifest, plugin_id=pid)
        dirs = list(lc["cleanTargets"]["config"]) + list(lc["cleanTargets"]["all"])
        if pid in UNIX_HTTP_PLUGINS:
            dirs.append(f"/data/backup/plugins/{pid}/data")
        return dirs

    def test_all_eleven_plugins_independent_install_redeploy_repair_uninstall_and_rollback(self) -> None:
        report = verify_release.verify_release_catalog(
            self._catalog_dir,
            repo_root=REPO_ROOT,
            allow_missing_rclone=True,
            allow_missing_mibee_nvr=True,
            allow_missing_songloft=True,
        )
        self.assertCountEqual(report["verifiedPackages"], ALL_PLUGIN_IDS)
        with tempfile.TemporaryDirectory(prefix="xmhub-r1-lc-") as tmp:
            work = Path(tmp)
            for pid in ALL_PLUGIN_IDS:
                spec = json.loads((REPO_ROOT / "adapters" / pid / "spec.json").read_text(encoding="utf-8"))
                cur_ver = spec["version"]
                next_ver = _bump_patch_version(cur_ver)
                nas_root = work / f"nas-{pid}"
                installer = HubInstaller(
                    self._catalog_dir,
                    self._pub_key,
                    "u10001",
                    nas_root,
                    execute_system=False,
                )
                with self.subTest(plugin=pid):
                    # 1. Independent fresh install with zero sibling plugins.
                    res1 = installer.install(pid)
                    self.assertEqual(res1["version"], cur_ver)
                    release_root = nas_root / spec["releaseRoot"].lstrip("/")
                    entry_rel = "sdk_http.py" if pid in UNIX_HTTP_PLUGINS else "server.py"
                    self.assertTrue((release_root / "current" / entry_rel).is_file())
                    self.assertTrue((release_root / "current" / "ui" / "index.html").is_file())
                    self.assertTrue((release_root / "gateway-proxy-token").is_file())
                    if spec.get("firstPartySocketBridge"):
                        self.assertTrue((release_root / "native-access.json").is_file())
                    installed_states = list((nas_root / "data/plugin/plugin-hub/state").glob("*.json"))
                    self.assertEqual([p.stem for p in installed_states], [pid])

                    # Seed synthetic persistent state/data markers.
                    marker_payloads: dict[Path, bytes] = {}
                    for d_posix in self._marker_dirs(pid, spec):
                        marker = nas_root / d_posix.lstrip("/") / "r1-preserve-marker.json"
                        marker.parent.mkdir(parents=True, exist_ok=True)
                        payload = json.dumps({"plugin": pid, "dir": d_posix}).encode("utf-8")
                        marker.write_bytes(payload)
                        marker_payloads[marker] = payload

                    # 2. Overwrite upgrade / redeploy (same signing key, next patch version).
                    up_bundle, up_sig = _build_adapter_variant(pid, next_ver, work / "variants", self._signing_key)
                    res2 = installer.install_artifact(up_bundle, up_sig, package_id=pid, channel="manual")
                    self.assertEqual(res2["version"], next_ver)
                    self.assertTrue((release_root / "current" / entry_rel).is_file())
                    for marker, expected in marker_payloads.items():
                        self.assertEqual(marker.read_bytes(), expected)

                    # 3. Volatile-wipe repair recovery.
                    shutil.rmtree(nas_root / "home/u10001/plugin", ignore_errors=True)
                    shutil.rmtree(nas_root / "data/plugin/www/u10001", ignore_errors=True)
                    restore_res = installer.restore_managed()
                    self.assertTrue(restore_res["ok"], restore_res)
                    self.assertEqual(restore_res["restored"], [pid])
                    self.assertTrue((nas_root / f"data/plugin/www/u10001/{spec['uiKey']}/index.html").is_file())
                    for marker, expected in marker_payloads.items():
                        self.assertEqual(marker.read_bytes(), expected)

                    # 4. Default uninstall preserves data + reinstall of the active version restores runtime.
                    installer.uninstall(pid, clean_mode="none")
                    for marker, expected in marker_payloads.items():
                        self.assertEqual(marker.read_bytes(), expected)
                    res_re = installer.install_artifact(up_bundle, up_sig, package_id=pid, channel="manual")
                    self.assertEqual(res_re["version"], next_ver)

                    # 5. Synthetic downgrade checks the installer policy only. Released payloads need a separate read-back test.
                    old_bundle, old_sig = _build_adapter_variant(
                        pid, "0.0.1", work / "variants", self._signing_key, strip_data_version=True
                    )
                    with self.assertRaises(HubError) as ctx:
                        installer.install_artifact(old_bundle, old_sig, package_id=pid, channel="manual")
                    self.assertEqual(ctx.exception.code, "PLUGIN_DATA_INCOMPATIBLE")
                    res_rb = installer.install_artifact(
                        old_bundle,
                        old_sig,
                        package_id=pid,
                        channel="manual",
                        developer_mode=True,
                        force_data_incompatible=True,
                    )
                    self.assertEqual(res_rb["version"], "0.0.1")
                    for marker, expected in marker_payloads.items():
                        self.assertEqual(marker.read_bytes(), expected)

    def test_all_eleven_plugins_isolated_startup_healthz(self) -> None:
        # Use /tmp on POSIX so AF_UNIX sun_path stays well under 108 bytes.
        tmp_base = "/tmp" if os.name == "posix" else None
        with tempfile.TemporaryDirectory(prefix="xm-r1-", dir=tmp_base) as tmp:
            work = Path(tmp)
            for pid in ALL_PLUGIN_IDS:
                spec = json.loads((REPO_ROOT / "adapters" / pid / "spec.json").read_text(encoding="utf-8"))
                nas_root = work / pid
                installer = HubInstaller(
                    self._catalog_dir,
                    self._pub_key,
                    "u10001",
                    nas_root,
                    execute_system=False,
                )
                installer.install(pid)
                release_root = nas_root / spec["releaseRoot"].lstrip("/")
                current = release_root / "current"
                state_dir = work / f"st-{pid}"
                state_dir.mkdir(parents=True, exist_ok=True)
                (state_dir / "engine").mkdir(exist_ok=True)
                pool_dir = work / f"pl-{pid}"
                (pool_dir / "u10001" / "data").mkdir(parents=True, exist_ok=True)
                log_dir = work / f"lg-{pid}"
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
                repo_str = str(REPO_ROOT.resolve())

                with self.subTest(plugin=pid):
                    if pid in UNIX_HTTP_PLUGINS and os.name != "posix":
                        # Windows lacks AF_UNIX UnixServer; verify isolated import from installed current/.
                        smoke = (
                            "import importlib.util, os, sys; "
                            "rt, rr = os.path.realpath(sys.argv[1]), os.path.realpath(sys.argv[2]); "
                            "sys.path[:] = [os.path.join(rt, 'backend'), rt] + ["
                            "p for p in sys.path if p and not os.path.realpath(p).startswith(rr)"
                            "]; "
                            "sp = importlib.util.spec_from_file_location('r1_app', os.path.join(rt, 'backend/app.py')); "
                            "m = importlib.util.module_from_spec(sp); sp.loader.exec_module(m); "
                            "bad = [n for n, mod in sys.modules.items() if getattr(mod, '__file__', None) and os.path.realpath(str(mod.__file__)).startswith(rr)]; "
                            "assert not bad, bad"
                        )
                        proc = subprocess.run(
                            [sys.executable, "-I", "-B", "-c", smoke, str(current), repo_str],
                            cwd=str(current),
                            env=env,
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
                        continue

                    if pid == "nvr" and os.name != "posix":
                        # NVR main() always binds an AF_UNIX gateway socket; verify isolated import on Windows.
                        smoke = (
                            "import importlib.util, os, sys; "
                            "rt, rr = os.path.realpath(sys.argv[1]), os.path.realpath(sys.argv[2]); "
                            "sys.path[:] = [rt] + ["
                            "p for p in sys.path if p and not os.path.realpath(p).startswith(rr)"
                            "]; "
                            "sp = importlib.util.spec_from_file_location('r1_srv', os.path.join(rt, 'server.py')); "
                            "m = importlib.util.module_from_spec(sp); sp.loader.exec_module(m); "
                            "bad = [n for n, mod in sys.modules.items() if getattr(mod, '__file__', None) and os.path.realpath(str(mod.__file__)).startswith(rr)]; "
                            "assert not bad, bad"
                        )
                        proc = subprocess.run(
                            [sys.executable, "-I", "-B", "-c", smoke, str(current), repo_str],
                            cwd=str(current),
                            env=env,
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
                        continue

                    if pid in UNIX_HTTP_PLUGINS:
                        sock_path = work / f"{pid}.sock"
                        env.update(
                            XMHUB_PLUGIN_ID=pid,
                            XMHUB_PLUGIN_ROOT=str(release_root),
                            XMHUB_STATE_DIR=str(state_dir),
                            XMHUB_PLUGIN_SOCKET=str(sock_path),
                            XMHUB_POOL_MOUNT=str(pool_dir),
                            XMHUB_REQUIRE_POOL_MOUNT="0",
                            NAS_USER_ID="u10001",
                        )
                        if pid == "songloft":
                            # Songloft Engine hardcodes /data/backup/plugins/songloft/state (pending R6 cleanup).
                            # Redirect only state_dir/child_dir inside the isolated test runner to avoid touching /data.
                            boot = (
                                "import os, pathlib, runpy, sys\n"
                                "rt, st = sys.argv[1], pathlib.Path(sys.argv[2])\n"
                                "sys.path.insert(0, os.path.join(rt, 'backend'))\n"
                                "import engine\n"
                                "orig = engine.Engine.__init__\n"
                                "def patched(self, *a, **kw):\n"
                                "    orig(self, *a, **kw)\n"
                                "    self.state_dir = st\n"
                                "    self.child_dir = st / 'engine'\n"
                                "engine.Engine.__init__ = patched\n"
                                "runpy.run_path(os.path.join(rt, 'sdk_http.py'), run_name='__main__')\n"
                            )
                            cmd = [sys.executable, "-I", "-B", "-c", boot, str(current), str(state_dir)]
                        else:
                            cmd = [sys.executable, "-I", "-B", str(current / "sdk_http.py")]
                        probe = lambda: _unix_http_get(sock_path, "/healthz")
                    elif pid == "nvr":
                        port = _free_loopback_port()
                        sock_path = work / "nvr.sock"
                        install_state = nas_root / "data/plugin/plugin-hub/state/nvr.json"
                        cmd = [
                            sys.executable, "-I", "-B", str(current / "server.py"),
                            "--host", "127.0.0.1", "--port", str(port),
                            "--unix-socket", str(sock_path),
                            "--socket-group", str(os.getgid()),
                            "--state-dir", str(state_dir),
                            "--ui-dir", str(current / "ui"),
                            "--pool-mount", str(pool_dir),
                            "--user-id", "u10001",
                            "--native-access-file", str(release_root / "native-access.json"),
                            "--proxy-token-file", str(release_root / "gateway-proxy-token"),
                            "--install-state", str(install_state),
                        ]
                        probe = lambda p=port: _tcp_http_get(p, "/healthz")
                    else:
                        port = _free_loopback_port()
                        cmd = [
                            sys.executable, "-I", "-B", str(current / "server.py"),
                            "--dev",
                            "--host", "127.0.0.1", "--port", str(port),
                            "--state-dir", str(state_dir),
                            "--ui-dir", str(current / "ui"),
                            "--pool-mount", str(pool_dir),
                            "--user-id", "u10001",
                        ]
                        if pid == "dockerctl":
                            cmd.extend(["--compose-dir", str(state_dir / "compose"), "--compose-bin-dir", str(state_dir / "bin")])
                        elif pid in ("motrix", "qbittorrent"):
                            cmd.extend([
                                "--engine-config-dir", str(state_dir / "engine-config"),
                                "--nat-state-file", str(state_dir / "nat.json"),
                                "--data-partition-probe", str(state_dir),
                            ])
                        probe = lambda p=port: _tcp_http_get(p, "/healthz")

                    proc = subprocess.Popen(
                        cmd,
                        cwd=str(current),
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    try:
                        deadline = time.monotonic() + 12.0
                        last_err: Exception | None = None
                        status = 0
                        body = ""
                        while time.monotonic() < deadline:
                            if proc.poll() is not None:
                                out, err = proc.communicate(timeout=2)
                                self.fail(f"{pid} exited early ({proc.returncode}): {err or out}")
                            try:
                                status, body = probe()
                                break
                            except OSError as exc:
                                last_err = exc
                                time.sleep(0.15)
                        else:
                            self.fail(f"{pid} did not answer /healthz within 12s (last error: {last_err})")
                        self.assertEqual(status, 200, f"{pid} /healthz returned {status}: {body}")
                        payload = json.loads(body)
                        self.assertIsInstance(payload, dict)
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


if __name__ == "__main__":
    unittest.main()
