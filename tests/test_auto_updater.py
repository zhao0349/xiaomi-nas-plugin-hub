"""Tests for smart idle auto-update engine, release/catalog policy flags, and plugin /healthz contract."""

from __future__ import annotations

from contextlib import closing
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hub import auto_updater as auto_mod
from hub import diagnostics as diag_mod
from hub import distribution as dist_mod
from hub import stable_release, updater
from hub.auto_updater import AutoUpdater, HostLoadSampler, IdleProfile, probe_plugin_healthz
from hub.deploy import deploy_install
from hub.installer import HubError, HubInstaller
from hub.manifest import load_verified_catalog, validate_manifest
from shared.plugin_runtime.notification_reporter import HubNotificationReporter
from shared.plugin_runtime.operations import HubOperationCoordinator
from shared.plugin_runtime.security import ZeroTrustPluginHTTPServer, ZeroTrustPluginRequestHandler
from hub.server import HubRequestHandler, HubWebServer
from hub.services.cloudsync_service import CloudSyncBackend
from hub.services.dockerctl_service import DockerCtlBackend
from hub.services.download_service import DownloadBackend
from hub.services.nvr_service import NvrHTTPServer
from hub.services.pcbackup_service import PcBackupBackend, PcBackupHTTPServer
from hub.services.webdav_service import WebdavBackend
from hub.signing import ensure_signing_key, pack_deterministic_zip, sha256_digest, sign_detached
from hub.version import HUB_VERSION, parse_version
from plugin_sdk import runtime as sdk_runtime
from scripts import prepare_catalog_branch, publish_signed_release
from scripts.build_bootstrap import BOOTSTRAP_PATHS, build_archive
from tests._helpers import (
    FakeClock,
    REPO_ROOT,
    UnixHTTPHandler,
    build_sample_catalog,
    json_request,
    start_test_server,
)


def _load_dm_module():
    path = REPO_ROOT / "adapters" / "devicemanager" / "runtime" / "server.py"
    import importlib.util

    spec = importlib.util.spec_from_file_location("test_dm_auto_update_mod", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["test_dm_auto_update_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


def _sample_icon_bytes() -> bytes:
    return (REPO_ROOT / "adapters/devicemanager/assets/devicemanager.png").read_bytes()


def _build_plugin_release(
    work: Path,
    key_path: Path,
    *,
    plugin_id: str,
    name: str,
    version: str,
    numeric_id: int,
    port: int,
    data_version: int | None = None,
    min_data_version: int | None = None,
    min_hub_version: str | None = None,
    auto_update: bool | None = None,
    suppress_update: bool | None = None,
    extension: dict | None = None,
    include_signer_pem: Path | None = None,
) -> tuple[Path, dict, bytes]:
    src = work / f"src-{plugin_id}-{version}"
    (src / "runtime").mkdir(parents=True, exist_ok=True)
    (src / "ui").mkdir(parents=True, exist_ok=True)
    (src / "config").mkdir(parents=True, exist_ok=True)
    (src / "runtime" / "server.py").write_text(f"# {plugin_id} {version}\n", encoding="utf-8")
    (src / "ui" / "index.html").write_text(f"<h1>{name} {version}</h1>\n", encoding="utf-8")
    icon_bytes = _sample_icon_bytes()
    (src / "icon").write_bytes(icon_bytes)
    service_name = f"xiaomi-{plugin_id}.service"
    nginx_name = f"xiaomi-{plugin_id}.conf"
    (src / "config" / service_name).write_text("[Service]\nEnvironment=NAS_USER=__NAS_USER_ID__\n", encoding="utf-8")
    (src / "config" / nginx_name).write_text("# user=__NAS_USER_ID__ uid=__NAS_UID__\n", encoding="utf-8")

    manifest: dict = {
        "schemaVersion": 1,
        "id": plugin_id,
        "name": name,
        "version": version,
        "summary": f"{name} v{version}",
        "category": "files",
        "pluginId": numeric_id,
        "port": port,
        "paths": {"releaseRoot": f"/data/plugin/{plugin_id}", "uiKey": plugin_id, "iconName": f"{plugin_id}.icon"},
        "service": service_name,
        "nginx": nginx_name,
        "healthPath": "/healthz",
        "registry": {
            "icon": f"/icon/{plugin_id}.icon",
            "frontend": {"title": name, "type": "url", "sortid": numeric_id},
            "info": {"tags": ["tool"], "publisher": "community"},
        },
    }
    if data_version is not None:
        manifest["dataVersion"] = data_version
    if min_data_version is not None:
        manifest["minDataVersion"] = min_data_version
    if min_hub_version is not None or extension is not None:
        manifest["entry"] = {"type": "unix-http"}
        manifest["extension"] = extension or {
            "author": "Tester",
            "source": "https://example.com/" + plugin_id,
            "license": "MIT",
            "minHubVersion": min_hub_version or HUB_VERSION,
            "architecture": "any",
        }
    if auto_update is not None:
        manifest["autoUpdate"] = auto_update
    if suppress_update is not None:
        manifest["suppressUpdate"] = suppress_update
    validate_manifest(manifest)
    (src / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    bundles_dir = work / "built-bundles"
    bundles_dir.mkdir(parents=True, exist_ok=True)
    bundle_zip = bundles_dir / f"{plugin_id}-{version}.bundle.zip"
    bundle_sig = bundles_dir / f"{plugin_id}-{version}.bundle.zip.sig"
    pack_deterministic_zip(src, bundle_zip)
    sign_detached(bundle_zip, key_path, bundle_sig)

    mihub_name = f"{plugin_id}-{version}.mihub"
    mihub_path = bundles_dir / mihub_name
    with zipfile.ZipFile(mihub_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(bundle_zip, "package.zip")
        zf.write(bundle_sig, "package.sig")
        if include_signer_pem is not None:
            zf.write(include_signer_pem, "signer.pem")

    tag = f"plugin-{plugin_id}-v{version}"
    entry = prepare_catalog_branch.package_entry(
        manifest,
        tag=tag,
        asset_size=mihub_path.stat().st_size,
        bundle_sha256=sha256_digest(bundle_zip),
        icon_sha256=hashlib.sha256(icon_bytes).hexdigest(),
        channel="stable",
    )
    return mihub_path, entry, icon_bytes


def _write_signed_repo_catalog(
    catalog_dir: Path,
    key_path: Path,
    pub_key: Path,
    packages: list[dict],
    icons: dict[str, bytes],
    *,
    bundles_dir: Path | None = None,
    generated_at: int = 1762420000,
) -> None:
    catalog_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(pub_key, catalog_dir / "repository-public.pem")
    icons_dir = catalog_dir / "icons"
    icons_dir.mkdir(parents=True, exist_ok=True)
    for pid, raw in icons.items():
        (icons_dir / f"{pid}.png").write_bytes(raw)
    if bundles_dir is not None and bundles_dir.is_dir():
        dest_bundles = catalog_dir / "bundles"
        dest_bundles.mkdir(parents=True, exist_ok=True)
        for p in bundles_dir.iterdir():
            if p.name.endswith(".bundle.zip") or p.name.endswith(".bundle.zip.sig"):
                shutil.copyfile(p, dest_bundles / p.name)
    doc = {
        "schemaVersion": 1,
        "name": "测试软件源",
        "generatedAt": generated_at,
        "packages": packages,
    }
    cat_file = catalog_dir / "catalog.json"
    cat_file.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sign_detached(cat_file, key_path, catalog_dir / "catalog.json.sig")


class HubReleasePolicyTests(unittest.TestCase):
    def test_stable_release_policy_flags_and_backward_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / updater.ARCHIVE_NAME
            archive.write_bytes(b"bootstrap-archive")

            default_bytes = stable_release.build_stable_release("1.4.0", archive)
            default_doc = stable_release.parse_stable_release(default_bytes)
            self.assertEqual(set(default_doc.keys()), stable_release.FIELDS)
            self.assertTrue(stable_release.is_auto_update_allowed(default_doc))
            self.assertFalse(stable_release.is_update_suppressed(default_doc))

            no_auto_doc = stable_release.parse_stable_release(
                stable_release.build_stable_release("1.4.0", archive, auto_update=False)
            )
            self.assertIs(no_auto_doc["autoUpdate"], False)
            self.assertNotIn("suppressUpdate", no_auto_doc)
            self.assertFalse(stable_release.is_auto_update_allowed(no_auto_doc))
            self.assertFalse(stable_release.is_update_suppressed(no_auto_doc))

            suppressed_doc = stable_release.parse_stable_release(
                stable_release.build_stable_release("1.4.0", archive, auto_update=True, suppress_update=True)
            )
            self.assertIs(suppressed_doc["suppressUpdate"], True)
            self.assertNotIn("autoUpdate", suppressed_doc)
            self.assertTrue(stable_release.is_update_suppressed(suppressed_doc))
            # Suppression overrides autoUpdate even if autoUpdate is omitted/True.
            self.assertFalse(stable_release.is_auto_update_allowed(suppressed_doc))

            for bad in ({"autoUpdate": "false"}, {"autoUpdate": 1}, {"suppressUpdate": "true"}, {"suppressUpdate": 0}):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    stable_release.parse_stable_release(json.dumps({**default_doc, **bad}).encode("utf-8"))

    @unittest.skipUnless(os.name == "posix", "deploy.sh runs in /bin/sh")
    def test_hub_updater_respects_auto_update_false_and_suppress_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            key = work / "keys" / "signing.pem"
            catalog, public_key, fingerprint = build_sample_catalog(work / "repository", signing_key=key)
            user_id = "u10001"
            deploy_install(
                user_id=user_id,
                catalog_dir=catalog,
                trusted_public_key=public_key,
                root=root,
                initial_password_reader=lambda: "isolated-auto-update-pass",
            )
            hub_root = root / "data/plugin/plugin-hub"
            installer = HubInstaller(
                root=root,
                user_id=user_id,
                public_key=hub_root / "trusted-repository-public.pem",
                catalog_dir=hub_root / "catalog",
                execute_system=False,
            )
            manager = updater.HubUpdater(installer)
            current = hub_root / "current"
            marker = current / "hub/VERSION"
            major, minor, patch_ver = parse_version(HUB_VERSION)
            next_ver = f"{major}.{minor}.{patch_ver + 1}"

            candidate = work / "candidate"
            shutil.copytree(current, candidate)
            (candidate / "hub/VERSION").write_text(next_ver + "\n", encoding="ascii")
            source_tar = work / "source.tar"
            with tarfile.open(source_tar, "w") as tar:
                for name in BOOTSTRAP_PATHS:
                    path = candidate / name
                    tar.add(path if path.exists() else REPO_ROOT / name, arcname=name)
            package = work / updater.ARCHIVE_NAME
            signature = work / updater.SIGNATURE_NAME
            build_archive(source_tar, hub_root / "catalog", package, fingerprint)
            sign_detached(package, key, signature)

            pointer = work / stable_release.MANIFEST_NAME
            pointer_sig = work / stable_release.SIGNATURE_NAME

            def advertise(*, auto_update: bool = True, suppress_update: bool = False) -> None:
                pointer.write_bytes(
                    stable_release.build_stable_release(
                        next_ver,
                        package,
                        auto_update=auto_update,
                        suppress_update=suppress_update,
                    )
                )
                sign_detached(pointer, key, pointer_sig)

            def open_fixture(url: str):
                files = {}
                for repo, base in updater.STABLE_CHANNELS.items():
                    files[f"{base}/{pointer.name}"] = pointer
                    files[f"{base}/{pointer_sig.name}"] = pointer_sig
                    tag = f"v{next_ver}"
                    files[updater._asset_url(tag, package.name, repo)] = package
                    files[updater._asset_url(tag, signature.name, repo)] = signature
                if url not in files:
                    raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
                return files[url].open("rb")

            # Case 1: autoUpdate: false blocks trigger="auto" fail-closed, while manual check/install still works.
            advertise(auto_update=False, suppress_update=False)
            with patch.object(updater, "_open_url", side_effect=open_fixture), \
                    patch.object(manager, "_start_update_service"):
                inspected = manager.inspect_release()
                self.assertIsNotNone(inspected)
                self.assertTrue(inspected["hasUpdate"])
                self.assertFalse(inspected["autoUpdateAllowed"])
                self.assertFalse(inspected["suppressed"])

                auto_state = manager.install_from_auto(next_ver, inspected["digest"])
                self.assertNotIn("trigger", auto_state)
                self.assertFalse(updater.run_update(root, user_id))
                self.assertEqual(manager.status()["status"], "failed")
                self.assertIn("关闭自动更新", manager.status()["message"])
                self.assertEqual(marker.read_text(encoding="ascii").strip(), HUB_VERSION)

                checked = manager.check()
                self.assertEqual(checked["status"], "available")
                self.assertEqual(checked["latestVersion"], next_ver)

            # Case 2: suppressUpdate: true hides release from check() and blocks run_update even if staged earlier.
            with patch.object(updater, "_open_url", side_effect=open_fixture), \
                    patch.object(manager, "_start_update_service"):
                # Stage install before suppression takes effect.
                manager.install(next_ver)
                advertise(auto_update=True, suppress_update=True)
                self.assertFalse(updater.run_update(root, user_id))
                self.assertEqual(manager.status()["status"], "failed")
                self.assertIn("暂停在线推送", manager.status()["message"])
                self.assertEqual(marker.read_text(encoding="ascii").strip(), HUB_VERSION)

                # Reset status and check manually: suppressed version must report up_to_date.
                updater.atomic_write_private_json(manager._state_file, {"status": "idle"})
                self.assertEqual(manager.check()["status"], "up_to_date")
                with self.assertRaises(updater.HubUpdateError) as ctx:
                    manager.install(next_ver)
                self.assertEqual(ctx.exception.code, "UPDATE_CHECK_REQUIRED")

    def test_stable_release_mirror_race_prefers_suppressed_same_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            priv, pub = work / "k.key", work / "k.pub"
            ensure_signing_key(priv, pub, create=True)
            archive = work / updater.ARCHIVE_NAME
            archive.write_bytes(b"mirror-race-archive")

            cnb_manifest = work / "cnb.json"
            cnb_sig = work / "cnb.json.sig"
            cnb_manifest.write_bytes(stable_release.build_stable_release("99.0.0", archive))
            sign_detached(cnb_manifest, priv, cnb_sig)

            github_manifest = work / "github.json"
            github_sig = work / "github.json.sig"
            github_manifest.write_bytes(stable_release.build_stable_release("99.0.0", archive, suppress_update=True))
            sign_detached(github_manifest, priv, github_sig)

            gh_base = updater.STABLE_CHANNELS[updater.REPOSITORY_URL]
            cnb_base = updater.STABLE_CHANNELS[updater.CNB_URL]
            payloads = {
                f"{cnb_base}/{stable_release.MANIFEST_NAME}": cnb_manifest.read_bytes(),
                f"{cnb_base}/{stable_release.SIGNATURE_NAME}": cnb_sig.read_bytes(),
                f"{gh_base}/{stable_release.MANIFEST_NAME}": github_manifest.read_bytes(),
                f"{gh_base}/{stable_release.SIGNATURE_NAME}": github_sig.read_bytes(),
            }

            def open_mirror(url: str):
                if url.startswith(gh_base):
                    time.sleep(0.05)
                return io.BytesIO(payloads[url])

            with patch.object(updater, "_open_url", side_effect=open_mirror):
                picked, source, _digest = updater._stable_release(pub, github_mirrors=[])
            self.assertEqual(source, updater.REPOSITORY_URL)
            self.assertTrue(stable_release.is_update_suppressed(picked))

    @unittest.skipUnless(shutil.which("git") is not None, "git executable required")
    def test_publish_signed_release_allows_policy_resign_for_same_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            priv, pub = work / "release.key", work / "release.pub"
            ensure_signing_key(priv, pub, create=True)
            bare = work / "origin.git"
            subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
            repo = work / "worktree"
            subprocess.run(["git", "clone", str(bare), str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
            (repo / "README.md").write_text("seed\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "seed"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "push", "origin", "HEAD"], cwd=repo, check=True, capture_output=True)

            stage1 = work / "stage1"
            stage1.mkdir()
            archive1 = stage1 / publish_signed_release.BOOTSTRAP
            archive1.write_bytes(b"identical-hub-bootstrap-archive")
            publish_signed_release.prepare_stable_files(stage1, "1.9.0", priv, auto_update=True, suppress_update=False)
            verified1 = publish_signed_release.verify_stable_files(
                "1.9.0", archive1, stage1 / stable_release.MANIFEST_NAME, stage1 / stable_release.SIGNATURE_NAME, pub
            )
            self.assertNotIn("suppressUpdate", verified1)

            old_cwd = Path.cwd()
            os.chdir(repo)
            try:
                with patch.object(publish_signed_release, "newest_public_hub", return_value=None):
                    publish_signed_release.promote_stable(stage1, pub, "owner/repo")

                # Re-sign the exact same version & archive bytes with suppressUpdate=True.
                stage2 = work / "stage2"
                stage2.mkdir()
                archive2 = stage2 / publish_signed_release.BOOTSTRAP
                archive2.write_bytes(b"identical-hub-bootstrap-archive")
                publish_signed_release.prepare_stable_files(stage2, "1.9.0", priv, auto_update=False, suppress_update=True)
                verified2 = publish_signed_release.verify_stable_files(
                    "1.9.0", archive2, stage2 / stable_release.MANIFEST_NAME, stage2 / stable_release.SIGNATURE_NAME, pub
                )
                self.assertIs(verified2["suppressUpdate"], True)
                publish_signed_release.promote_stable(stage2, pub, "owner/repo")

                head = publish_signed_release.branch_head(publish_signed_release.STABLE_REF)
                self.assertIsNotNone(head)
                read_dir = work / "readback"
                read_dir.mkdir()
                current_doc, sig_valid = publish_signed_release.read_stable(head, pub, read_dir)
                self.assertTrue(sig_valid)
                self.assertIs(current_doc["suppressUpdate"], True)

                # Changing archive bytes for the same version must still be rejected.
                stage3 = work / "stage3"
                stage3.mkdir()
                (stage3 / publish_signed_release.BOOTSTRAP).write_bytes(b"tampered-bootstrap-archive")
                publish_signed_release.prepare_stable_files(stage3, "1.9.0", priv, suppress_update=True)
                with self.assertRaisesRegex(ValueError, "Refusing to change"):
                    publish_signed_release.promote_stable(stage3, pub, "owner/repo")
            finally:
                os.chdir(old_cwd)


class PluginCatalogPolicyTests(unittest.TestCase):
    def test_manifest_validation_and_prepare_catalog_branch_policy_resign(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            priv, pub = work / "k.pem", work / "k.pub"
            ensure_signing_key(priv, pub, create=True)
            mihub1, entry1, _ = _build_plugin_release(
                work,
                priv,
                plugin_id="alpha",
                name="Alpha",
                version="1.0.0",
                numeric_id=12101,
                port=19101,
                auto_update=False,
            )
            cat1 = work / "cat1"
            prepare_catalog_branch.make_candidate(
                current=None,
                entry=entry1,
                asset=mihub1,
                tag=entry1["releaseTag"],
                public_key=pub,
                signing_key=priv,
                output=cat1,
            )
            loaded1 = load_verified_catalog(cat1, pub)
            self.assertIs(loaded1["packages"][0]["autoUpdate"], False)

            # Policy-only update at the same version (flipping suppressUpdate=True without rebuilding package).
            entry2 = {**entry1, "suppressUpdate": True}
            entry2.pop("autoUpdate", None)
            cat2 = work / "cat2"
            prepare_catalog_branch.make_candidate(
                current=cat1,
                entry=entry2,
                asset=mihub1,
                tag=entry2["releaseTag"],
                public_key=pub,
                signing_key=priv,
                output=cat2,
            )
            prepare_catalog_branch.verify_candidate(
                current=cat1,
                candidate=cat2,
                asset=mihub1,
                tag=entry2["releaseTag"],
                public_key=pub,
            )
            loaded2 = load_verified_catalog(cat2, pub)
            self.assertIs(loaded2["packages"][0]["suppressUpdate"], True)

            # Mutating sha256 on same version must still fail.
            with self.assertRaisesRegex(ValueError, "newer version"):
                prepare_catalog_branch._with_plugin(loaded2, {**entry2, "sha256": "0" * 64})

            # Non-boolean manifest policy fields fail validation.
            bad_cat = work / "bad-cat"
            _write_signed_repo_catalog(
                bad_cat, priv, pub, [{**entry1, "suppressUpdate": "yes"}], {"alpha": _sample_icon_bytes()}
            )
            with self.assertRaises(Exception):
                load_verified_catalog(bad_cat, pub)

    def test_catalog_status_and_install_online_suppress_update_and_manual_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            priv, pub = work / "k.pem", work / "k.pub"
            ensure_signing_key(priv, pub, create=True)

            # Install alpha, beta, gamma via local catalog, then uninstall gamma while keeping residual data.
            mihub_a1, entry_a1, icon_a = _build_plugin_release(
                work, priv, plugin_id="alpha", name="Alpha", version="1.0.0", numeric_id=12101, port=19101
            )
            _m_b1, entry_b1, icon_b = _build_plugin_release(
                work, priv, plugin_id="beta", name="Beta", version="1.0.0", numeric_id=12102, port=19102
            )
            _m_g1, entry_g1, icon_g = _build_plugin_release(
                work, priv, plugin_id="gamma", name="Gamma", version="1.0.0", numeric_id=12103, port=19103
            )
            local_cat = work / "local-catalog"
            _write_signed_repo_catalog(
                local_cat,
                priv,
                pub,
                [entry_a1, entry_b1, entry_g1],
                {"alpha": icon_a, "beta": icon_b, "gamma": icon_g},
                bundles_dir=work / "built-bundles",
            )
            installer = HubInstaller(local_cat, pub, "u10001", root=root, execute_system=False)
            installer.install("alpha")
            installer.install("beta")
            installer.install("gamma")
            # Mark beta as manually bound to test sourceIssue preservation.
            beta_state_file = installer.state_dir / "beta.json"
            beta_state = json.loads(beta_state_file.read_text(encoding="utf-8"))
            beta_state["sourceId"] = "manual"
            beta_state_file.write_text(json.dumps(beta_state), encoding="utf-8")

            # Leave residual config data under gamma's real config target before uninstalling cleanly.
            gamma_cfg_dir = installer._host(installer._resolve_clean_targets("gamma", "config")[0])
            gamma_cfg_dir.mkdir(parents=True, exist_ok=True)
            (gamma_cfg_dir / "cfg.json").write_text('{"k":1}\n', encoding="utf-8")
            installer.uninstall("gamma", clean_mode="none")

            # Publish new online catalog where alpha=1.1.0, beta=1.1.0, gamma=1.1.0 are ALL suppressUpdate=True.
            mihub_a2, entry_a2, _ = _build_plugin_release(
                work, priv, plugin_id="alpha", name="Alpha", version="1.1.0", numeric_id=12101, port=19101, suppress_update=True
            )
            _m_b2, entry_b2, _ = _build_plugin_release(
                work, priv, plugin_id="beta", name="Beta", version="1.1.0", numeric_id=12102, port=19102, suppress_update=True
            )
            _m_g2, entry_g2, _ = _build_plugin_release(
                work, priv, plugin_id="gamma", name="Gamma", version="1.1.0", numeric_id=12103, port=19103, suppress_update=True
            )
            online_cat_dir = work / "online-catalog"
            _write_signed_repo_catalog(
                online_cat_dir,
                priv,
                pub,
                [entry_a2, entry_b2, entry_g2],
                {"alpha": icon_a, "beta": icon_b, "gamma": icon_g},
                generated_at=1762420500,
            )
            verified_online = load_verified_catalog(online_cat_dir, pub)
            status = installer.catalog_status(verified_catalog=verified_online)
            by_id = {p["id"]: p for p in status["packages"]}

            # Installed alpha bound to official stays installed on 1.0.0 with NO spurious sourceIssue.
            self.assertEqual(by_id["alpha"]["version"], "1.0.0")
            self.assertEqual(by_id["alpha"]["status"], "installed")
            self.assertFalse(by_id["alpha"]["marketPackageAvailable"])
            self.assertNotIn("sourceIssue", by_id["alpha"])

            # Manually installed beta keeps its manual sourceIssue notice.
            self.assertIn("sourceIssue", by_id["beta"])

            # Uninstalled suppressed gamma hides online 1.1.0 package while retaining its local retainedOnly card.
            self.assertTrue(by_id["gamma"].get("retainedOnly"))
            self.assertEqual(by_id["gamma"]["version"], "1.0.0")

            # Online install_online() fails closed with 409 PLUGIN_UPDATE_SUPPRESSED.
            dist = dist_mod.PluginDistribution(installer, server=False)
            with patch.object(dist.sources, "snapshot", return_value=(verified_online, None)), \
                    patch("hub.distribution._open_url", side_effect=AssertionError("suppressed package must not download")):
                with self.assertRaises(HubError) as exc_ctx:
                    dist.install_online("alpha")
                self.assertEqual((exc_ctx.exception.code, exc_ctx.exception.status_code), ("PLUGIN_UPDATE_SUPPRESSED", 409))

            # Manual offline .mihub upload for suppressed v1.1.0 still works!
            raw_mihub = mihub_a2.read_bytes()
            preview = dist.preview(io.BytesIO(raw_mihub), len(raw_mihub), "u10001")
            res = dist.install_preview(preview["token"], "u10001")
            self.assertEqual(res["version"], "1.1.0")


class HostLoadAndIdleProfileTests(unittest.TestCase):
    def test_host_load_sampler_filters_partitions_and_virtual_interfaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            (proc / "net").mkdir(parents=True)
            clk = FakeClock(boottime=100.0)
            sampler = HostLoadSampler(proc_root=proc, monotonic_clock=clk)

            (proc / "stat").write_text("cpu  1000 0 200 8800 0 0 0 0 0 0\n", encoding="ascii")
            (proc / "diskstats").write_text(
                "   8       0 sda 100 0 1000 0 50 0 1000 0 0 0 0\n"
                "   8       1 sda1 999 0 99999 0 999 0 99999 0 0 0 0\n"
                " 259       0 nvme0n1 10 0 500 0 10 0 500 0 0 0 0\n"
                " 259       1 nvme0n1p1 888 0 88888 0 0 0 0 0 0 0 0\n",
                encoding="ascii",
            )
            (proc / "net/dev").write_text(
                "Inter-|   Receive | Transmit\n"
                "    lo: 9999999 0 0 0 0 0 0 0 9999999 0 0 0\n"
                "docker0: 9999999 0 0 0 0 0 0 0 9999999 0 0 0\n"
                "veth12ab: 9999999 0 0 0 0 0 0 0 9999999 0 0 0\n"
                "  eth0: 102400 0 0 0 0 0 0 0 102400 0 0 0\n",
                encoding="ascii",
            )
            self.assertIsNone(sampler.sample())

            clk.advance(10.0)
            # +200 busy jiffies out of 1000 total -> 20.0% CPU; +40 sectors -> 2.0 KB/s; +20480 B net -> 2.0 KB/s
            (proc / "stat").write_text("cpu  1150 0 250 9600 0 0 0 0 0 0\n", encoding="ascii")
            (proc / "diskstats").write_text(
                "   8       0 sda 110 0 1020 0 55 0 1020 0 0 0 0\n"
                "   8       1 sda1 1999 0 199999 0 1999 0 199999 0 0 0 0\n"
                " 259       0 nvme0n1 10 0 500 0 10 0 500 0 0 0 0\n"
                " 259       1 nvme0n1p1 1888 0 188888 0 0 0 0 0 0 0 0\n",
                encoding="ascii",
            )
            (proc / "net/dev").write_text(
                "    lo: 19999999 0 0 0 0 0 0 0 19999999 0 0 0\n"
                "docker0: 19999999 0 0 0 0 0 0 0 19999999 0 0 0\n"
                "  eth0: 112640 0 0 0 0 0 0 0 112640 0 0 0\n",
                encoding="ascii",
            )
            sample = sampler.sample()
            self.assertEqual(sample, {"cpuPct": 20.0, "diskKBps": 2.0, "netKBps": 2.0})

    def test_idle_profile_learning_wraparound_nvr_baseline_and_emmc_throttling(self) -> None:
        state = auto_mod._default_state()
        profile = IdleProfile(state)
        self.assertTrue(profile.is_learning())
        self.assertEqual(profile.window_hours(), [2, 3, 4])
        self.assertEqual(profile.window_label(), "02:00 - 05:00")

        # Simulate 48 hours where hours 23, 0, 1 are quietest and default 02-04 are active.
        steady_nvr_load = {"cpuPct": 12.0, "diskKBps": 2000.0, "netKBps": 800.0}
        for day in range(2):
            for hour in range(24):
                user_active = hour not in (23, 0, 1)
                for tick in range(5):
                    profile.record_sample(
                        hour=hour,
                        hour_key=f"2026-01-{day + 1:02d}-{hour:02d}",
                        user_active=user_active,
                        load_sample=steady_nvr_load,
                    )

        self.assertFalse(profile.is_learning())
        self.assertEqual(state["totalSampleHours"], 48)
        self.assertEqual(profile.window_hours(), [23, 0, 1])
        self.assertEqual(profile.window_label(), "23:00 - 02:00")

        # Steady NVR background load stays allowed after adaptation, while sudden spike blocks.
        ok_steady, _ = profile.is_host_load_idle(steady_nvr_load, proc_available=True)
        self.assertTrue(ok_steady)
        ok_spike, reason_spike = profile.is_host_load_idle(
            {"cpuPct": 72.0, "diskKBps": 2000.0, "netKBps": 800.0},
            proc_available=True,
        )
        self.assertFalse(ok_spike)
        self.assertIn("CPU", reason_spike)

        # Verify AutoUpdater does not persist RAM profile ticks before 6 hours elapse.
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cat, pub, _ = build_sample_catalog(work / "cat")
            inst = HubInstaller(cat, pub, "u10001", root=work / "nas", execute_system=False)
            clk = FakeClock(boottime=1000.0, walltime=1770000000.0)
            au = AutoUpdater(
                installer=inst,
                hub_updater=Mock(),
                distribution=Mock(),
                operation_coordinator=HubOperationCoordinator(),
                wall_clock=clk.wall,
                monotonic_clock=clk,
                load_sampler=Mock(sample=Mock(return_value=steady_nvr_load), proc_available=Mock(return_value=True)),
            )
            state_file = au._state_file
            au.run_once()
            self.assertFalse(state_file.exists())
            clk.advance(3600.0)
            au.run_once()
            self.assertFalse(state_file.exists())
            clk.advance(5 * 3600.0)
            au.run_once()
            self.assertTrue(state_file.exists())


class PluginHealthzContractTests(unittest.TestCase):
    def test_probe_plugin_healthz_variants_and_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sock_dir = root / "run/xmhub-demoplugin"
            sock_dir.mkdir(parents=True)
            sock_path = sock_dir / "http.sock"
            payload_box: list[tuple[int, bytes, str]] = [
                (200, json.dumps({"ok": True, "deferUpdate": False, "lastUserActivityAt": 12345.0}).encode(), "application/json")
            ]

            class _UnixServer(ThreadingHTTPServer):
                address_family = socket.AF_UNIX

            class _Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    code, body, ctype = payload_box[0]
                    self.send_response(code)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_):
                    pass

            srv = _UnixServer(str(sock_path), _Handler)
            start_test_server(srv)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)

            res = probe_plugin_healthz("demoplugin", root=root)
            self.assertEqual(res, {"reachable": True, "deferUpdate": False, "deferReason": "", "lastUserActivityAt": 12345.0})

            payload_box[0] = (
                200,
                json.dumps({"ok": True, "deferUpdate": True, "deferReason": "正在播放"}).encode("utf-8"),
                "application/json",
            )
            res2 = probe_plugin_healthz("demoplugin", root=root)
            self.assertEqual(res2, {"reachable": True, "deferUpdate": True, "deferReason": "正在播放", "lastUserActivityAt": None})

            # Legacy plain "ok" response degrades cleanly to non-blocking.
            payload_box[0] = (200, b"ok\n", "text/plain")
            res3 = probe_plugin_healthz("demoplugin", root=root)
            self.assertEqual(res3, {"reachable": True, "deferUpdate": False, "deferReason": "", "lastUserActivityAt": None})

            # 503 fails closed with deferUpdate=True.
            payload_box[0] = (503, b"starting", "text/plain")
            res4 = probe_plugin_healthz("demoplugin", root=root)
            self.assertTrue(res4["deferUpdate"])

            # Missing socket degrades cleanly without deferring.
            self.assertFalse(probe_plugin_healthz("notinstalled", root=root)["deferUpdate"])

    def test_zero_trust_unix_vs_health_only_and_service_readiness_providers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir = root / "ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            defer_flag = [False, ""]

            class _Handler(ZeroTrustPluginRequestHandler):
                def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
                    if sub_path == "/api/ping":
                        if self._require_auth() is not None:
                            self._send_json(200, {"ok": True})
                        return
                    self._send_json(404, {"ok": False})

                def handle_api_post(self, base_prefix: str, sub_path: str, query: str) -> None:
                    self._send_json(404, {"ok": False})

            sock_path = root / "run/xiaomi-testsvc/http.sock"
            sock_path.parent.mkdir(parents=True)
            unix_srv = ZeroTrustPluginHTTPServer(
                sock_path,
                _Handler,
                plugin_id="testsvc",
                ui_key="testsvc",
                cookie_name="t_sess",
                session_header_name="X-Test-Session",
                ui_dir=ui_dir,
                user_id="u10001",
                state_dir=root / "state",
                proxy_token="tok-secret",
                cgi_proxy_token="tok-secret",
                update_readiness_provider=lambda: tuple(defer_flag),
            )
            health_srv = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0),
                _Handler,
                plugin_id="testsvc",
                ui_key="testsvc",
                cookie_name="t_sess",
                session_header_name="X-Test-Session",
                ui_dir=ui_dir,
                user_id="u10001",
                state_dir=root / "state",
                health_only=True,
                update_readiness_provider=lambda: (True, "should-not-leak"),
            )
            start_test_server(unix_srv)
            start_test_server(health_srv)
            self.addCleanup(unix_srv.server_close)
            self.addCleanup(unix_srv.shutdown)
            self.addCleanup(health_srv.server_close)
            self.addCleanup(health_srv.shutdown)

            # health_only loopback TCP /healthz stays minimal.
            with urllib.request.urlopen(f"http://127.0.0.1:{health_srv.server_port}/healthz", timeout=3) as resp:
                h_doc = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(h_doc, {"ok": True, "service": "xiaomi-testsvc"})

            # Unix socket /healthz returns full readiness + None activity before user request.
            unix_open = urllib.request.build_opener(UnixHTTPHandler(sock_path)).open
            st, body, _ = json_request(unix_open, "http://localhost/healthz")
            self.assertEqual((st, body["ok"], body["deferUpdate"], body["lastUserActivityAt"]), (200, True, False, None))

            # /healthz query alone does not bump activity.
            _, body2, _ = json_request(unix_open, "http://localhost/healthz")
            self.assertIsNone(body2["lastUserActivityAt"])

            # Authenticated UI/API request bumps lastUserActivityAt, and defer flag reflects provider.
            with unix_open(
                urllib.request.Request(
                    "http://localhost/plugin/u10001/testsvc/index.html",
                    headers={
                        "X-Xiaomi-Authenticated-User": "u10001",
                        "X-Xiaomi-LAN-Proxy-Token": "tok-secret",
                    },
                ),
                timeout=3,
            ) as resp:
                self.assertEqual(resp.status, 200)
            defer_flag[:] = [True, "正在同步任务"]
            _, body3, _ = json_request(unix_open, "http://localhost/healthz")
            self.assertTrue(body3["deferUpdate"])
            self.assertEqual(body3["deferReason"], "正在同步任务")
            self.assertIsInstance(body3["lastUserActivityAt"], (int, float))
            self.assertNotIsInstance(body3["lastUserActivityAt"], bool)

            # PcBackup: heartbeat does not bump lastUserActivityAt; active transfer call sets deferUpdate.
            pool = root / "nas/pool0"
            (pool / "u10001/data").mkdir(parents=True)
            pc_backend = PcBackupBackend(state_dir=root / "pcb-state", pool_mount=pool, owner_id="u10001")
            self.assertEqual(pc_backend.update_readiness(), (False, ""))
            pc_sock = root / "run/xiaomi-pcbackup/http.sock"
            pc_sock.parent.mkdir(parents=True)
            pc_srv = PcBackupHTTPServer(
                pc_sock,
                backend=pc_backend,
                ui_dir=ui_dir,
                user_id="u10001",
                proxy_token="pc-tok",
            )
            start_test_server(pc_srv)
            self.addCleanup(pc_srv.server_close)
            self.addCleanup(pc_srv.shutdown)
            pc_open = urllib.request.build_opener(UnixHTTPHandler(pc_sock)).open
            # Companion heartbeat (401 on invalid token still hits heartbeat route without bumping owner activity).
            json_request(pc_open, "http://localhost/plugin/u10001/pcbackup/api/companion/heartbeat", {"device": "pc"})
            self.assertIsNone(pc_srv.last_user_activity_at)
            with pc_backend._transfer_guard_lock:
                pc_backend._active_transfer_calls = 1
            self.assertTrue(pc_backend.update_readiness()[0])

            # DockerCtl / Download / CloudSync / WebDAV / NVR readiness checks.
            dk_rep = HubNotificationReporter("dockerctl", "Docker 控制台", enabled=False)
            self.addCleanup(dk_rep.close, 2.0)
            dk = DockerCtlBackend(
                state_dir=root / "dk-state",
                pool_mount=pool,
                compose_dir=root / "dk-compose",
                owner_id="u10001",
                cmd_runner=lambda *a, **k: (0, "", ""),
                notification_reporter=dk_rep,
            )
            self.addCleanup(dk.close)
            self.assertFalse(dk.update_readiness()[0])
            with dk._ops_lock:
                dk._operations["dk-op-1"] = {"status": "running"}
            self.assertTrue(dk.update_readiness()[0])

            dl_rep = HubNotificationReporter("qbittorrent", "qBittorrent", enabled=False)
            self.addCleanup(dl_rep.close, 2.0)
            dl = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=root / "dl-state",
                pool_mount=pool,
                owner_id="u10001",
                cmd_runner=lambda *a, **k: (0, "", ""),
                notification_reporter=dl_rep,
            )
            self.addCleanup(dl.close)
            self.assertFalse(dl.update_readiness()[0])
            with dl._engine_ops_lock:
                dl._engine_operations["dl-op-1"] = {
                    "opId": "dl-op-1",
                    "kind": "install",
                    "target": "qbittorrent",
                    "engineLabel": "qBittorrent",
                    "status": "running",
                    "stage": "running",
                    "progressMode": "indeterminate",
                    "percent": 0,
                    "detail": "",
                    "updatedAt": 1,
                }
                dl._engine_op_order.append("dl-op-1")
            self.assertTrue(dl.update_readiness()[0])

            cs = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-state",
                pool_mount=pool,
                owner_id="u10001",
                gateway=Mock(),
                start_workers=False,
            )
            self.addCleanup(cs.close)
            self.assertFalse(cs.update_readiness()[0])
            with cs._lock:
                cs._active_job = {"id": "job-1"}
            self.assertTrue(cs.update_readiness()[0])

            wd = WebdavBackend(
                state_dir=root / "wd-state",
                pool_mount=pool,
                owner_id="u10001",
                rclone_runner=lambda *a, **k: (0, "", ""),
                auto_start_scheduler=False,
            )
            self.addCleanup(wd.close)
            self.assertFalse(wd.update_readiness()[0])
            with wd._lock:
                wd._running_task_ids.add("t-1")
            self.assertTrue(wd.update_readiness()[0])

            # NVR active media streams defer update.
            nvr_prep = SimpleNamespace(lock=threading.Lock(), jobs={"j1": SimpleNamespace(state="running", cancel=threading.Event())})
            nvr_media = SimpleNamespace(preparations=nvr_prep, missing_cleanup=SimpleNamespace(status=lambda: {"job": None}))
            nvr_engine = SimpleNamespace(state_dir=root / "nvr-state")
            nvr_sock = root / "run/xiaomi-nvr/http.sock"
            nvr_sock.parent.mkdir(parents=True)
            nvr_srv = NvrHTTPServer(
                nvr_sock,
                engine=nvr_engine,
                media=nvr_media,
                install_state=root / "nvr-state/install.json",
                proxy_token="nvr-tok",
                ui_dir=ui_dir,
                user_id="u10001",
            )
            self.addCleanup(nvr_srv.server_close)
            self.assertTrue(nvr_srv.update_readiness()[0])
            nvr_prep.jobs.clear()
            self.assertFalse(nvr_srv.update_readiness()[0])

    def test_devicemanager_plugin_sdk_and_songloft_readiness(self) -> None:
        dm = _load_dm_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir = root / "dm-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            backend = dm.DeviceMonitorBackend(
                state_dir=root / "dm-state",
                proc_root=root / "proc",
                sys_root=root / "sys",
                pool_mount=root / "nas/pool0",
                cmd_runner=lambda cmd, timeout=5.0: (1, "", "offline"),
                boot_id_reader=lambda: "boot-1",
                shutdown_executor=lambda: None,
            )
            dm_sock = root / "run/xiaomi-devicemanager/http.sock"
            dm_sock.parent.mkdir(parents=True)
            dm_srv = dm.DeviceManagerHTTPServer(
                dm_sock,
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                cgi_proxy_token="dm-tok",
            )
            dm_health = dm.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                health_only=True,
            )
            start_test_server(dm_srv)
            start_test_server(dm_health)
            self.addCleanup(dm_srv.server_close)
            self.addCleanup(dm_srv.shutdown)
            self.addCleanup(dm_health.server_close)
            self.addCleanup(dm_health.shutdown)

            with urllib.request.urlopen(f"http://127.0.0.1:{dm_health.server_port}/healthz", timeout=3) as resp:
                dm_h_doc = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(set(dm_h_doc.keys()), {"ok", "service", "version"})

            dm_open = urllib.request.build_opener(UnixHTTPHandler(dm_sock)).open
            # UPS shutdown countdown sets deferUpdate=True.
            with backend.ups._lock:
                backend.ups._policy_enabled = True
                backend.ups._last_state = "UPS"
                backend.ups._started_boottime = 100.0
                backend.ups._shutdown_request = None
            _, health_doc, _ = json_request(dm_open, "http://localhost/healthz")
            self.assertTrue(health_doc["deferUpdate"])
            self.assertIsNone(health_doc["lastUserActivityAt"])

            # Authenticated UI load bumps lastUserActivityAt.
            with dm_open(
                urllib.request.Request(
                    "http://localhost/plugin/u10001/devicemanager/index.html",
                    headers={
                        "X-Xiaomi-Authenticated-User": "u10001",
                        "X-Xiaomi-LAN-Proxy-Token": "dm-tok",
                    },
                ),
                timeout=3,
            ) as resp:
                self.assertEqual(resp.status, 200)
            _, health_doc2, _ = json_request(dm_open, "http://localhost/healthz")
            self.assertIsInstance(health_doc2["lastUserActivityAt"], (int, float))
            self.assertNotIsInstance(health_doc2["lastUserActivityAt"], bool)

            # plugin_sdk WSGI runtime tracks activity & defer_update hook.
            sdk_busy = [False]
            app = sdk_runtime.plugin_application(
                "sampleext",
                "u10001",
                "sdk-tok",
                ui_dir,
                backend=lambda env, start: (start("200 OK", [("Content-Type", "application/json")]), [b"{}"])[1],
                defer_update=lambda: (sdk_busy[0], "扩展任务进行中"),
            )

            def _call_wsgi(path: str, headers: dict[str, str] | None = None) -> tuple[int, dict]:
                captured: dict = {}
                env = {
                    "REQUEST_METHOD": "GET",
                    "PATH_INFO": path,
                    "QUERY_STRING": "",
                    "wsgi.input": io.BytesIO(b""),
                }
                for k, v in (headers or {}).items():
                    env["HTTP_" + k.upper().replace("-", "_")] = v
                body = b"".join(app(env, lambda st, hdr: captured.update(status=int(st.split()[0]))))
                return captured["status"], json.loads(body.decode("utf-8"))

            st0, d0 = _call_wsgi("/healthz")
            self.assertEqual((st0, d0["deferUpdate"], d0["lastUserActivityAt"]), (200, False, None))
            sdk_busy[0] = True
            _call_wsgi(
                "/plugin/u10001/sampleext/api/ping",
                {"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-LAN-Proxy-Token": "sdk-tok"},
            )
            _, d1 = _call_wsgi("/healthz")
            self.assertTrue(d1["deferUpdate"])
            self.assertEqual(d1["deferReason"], "扩展任务进行中")
            self.assertIsInstance(d1["lastUserActivityAt"], (int, float))
            self.assertNotIsInstance(d1["lastUserActivityAt"], bool)

            # Songloft local playing queue sets deferUpdate=True without network blocking.
            backend_dir = str(REPO_ROOT / "adapters" / "songloft" / "runtime" / "backend")
            with patch.object(sys, "path", [backend_dir, str(REPO_ROOT), *sys.path]):
                from songloft_api import Songloft  # type: ignore

                engine = SimpleNamespace(base_url="http://127.0.0.1:18126", state=lambda: {"running": False})
                sg = Songloft(engine, SimpleNamespace(owner_id="u10001"))
                sg.local.players["dev1"] = Mock(snapshot=Mock(return_value={"state": "playing"}))
                self.assertEqual(sg.update_readiness(), (True, "正在使用局域网音箱播放音乐"))


class AutoUpdaterSchedulingTests(unittest.TestCase):
    def _make_harness(
        self,
        work: Path,
        *,
        initial_plugins: list[str] = (),
        clock: FakeClock | None = None,
        online_catalog: bool = False,
        health_prober=None,
    ):
        clk = clock or FakeClock(boottime=1000.0, walltime=1770026400.0)  # compute local time in setup
        priv, pub = work / "keys/sign.pem", work / "keys/pub.pem"
        ensure_signing_key(priv, pub, create=True)
        specs = {
            "alpha": (12101, 19101),
            "beta": (12102, 19102),
            "gamma": (12103, 19103),
            "delta": (12104, 19104),
        }
        icons: dict[str, bytes] = {}
        packages: list[dict] = []
        for pid in initial_plugins:
            num_id, port = specs[pid]
            _m, entry, icon = _build_plugin_release(
                work, priv, plugin_id=pid, name=pid.title(), version="1.0.0", numeric_id=num_id, port=port
            )
            packages.append(entry)
            icons[pid] = icon
        if not packages:
            _m, entry, icon = _build_plugin_release(
                work, priv, plugin_id="alpha", name="Alpha", version="1.0.0", numeric_id=12101, port=19101
            )
            packages.append(entry)
            icons["alpha"] = icon

        cat_dir = work / "catalog"
        _write_signed_repo_catalog(cat_dir, priv, pub, packages, icons, bundles_dir=work / "built-bundles")
        root = work / "nas"
        root.mkdir(parents=True, exist_ok=True)
        inst = HubInstaller(cat_dir, pub, "u10001", root=root, execute_system=False)
        for pid in initial_plugins:
            inst.install(pid)

        hub_updater = Mock()
        hub_updater.status.return_value = {"currentVersion": HUB_VERSION, "status": "idle"}
        hub_updater.inspect_release.return_value = None
        dist = dist_mod.PluginDistribution(inst, server=False)
        ops = HubOperationCoordinator()
        prober = health_prober or (
            lambda pid: {"reachable": False, "deferUpdate": False, "deferReason": "", "lastUserActivityAt": None}
        )
        au = AutoUpdater(
            installer=inst,
            hub_updater=hub_updater,
            distribution=dist,
            operation_coordinator=ops,
            online_catalog=online_catalog,
            wall_clock=clk.wall,
            monotonic_clock=clk,
            local_time_fn=time.gmtime,
            rand_uniform=lambda a, _b: float(a),
            load_sampler=Mock(
                sample=Mock(return_value={"cpuPct": 5.0, "diskKBps": 10.0, "netKBps": 10.0}),
                proc_available=Mock(return_value=True),
            ),
            plugin_health_prober=prober,
            deploy_lock_factory=lambda _r: closing(open(os.devnull, "rb")),
        )
        return clk, priv, pub, cat_dir, inst, hub_updater, dist, au

    def test_window_wait_no_network_polling_and_48h_starvation_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            # 2026-02-01 10:00:00 UTC -> outside default 02:00-05:00 window.
            t_10am = 1769940000.0
            clk = FakeClock(boottime=100.0, walltime=t_10am)
            clk, priv, pub, cat_dir, inst, hub_updater, dist, au = self._make_harness(
                work, initial_plugins=["alpha"], clock=clk, online_catalog=True
            )
            # Disabled by default.
            self.assertFalse(au.get_config()["autoUpdateHub"])
            au.run_once()
            hub_updater.inspect_release.assert_not_called()

            # Enable Hub auto-update; initial check delay uses rand_uniform lower bound (60s).
            au.update_config({"autoUpdateHub": True})
            major, minor, patch_ver = parse_version(HUB_VERSION)
            target_ver = f"{major}.{minor}.{patch_ver + 1}"
            hub_updater.inspect_release.return_value = {
                "version": target_ver,
                "digest": "d" * 64,
                "hasUpdate": True,
                "autoUpdateAllowed": True,
                "suppressed": False,
            }

            clk.advance(60.0)
            au.run_once()
            self.assertEqual(hub_updater.inspect_release.call_count, 1)
            hub_updater.install_from_auto.assert_not_called()
            self.assertEqual(au.status()["history"][0]["status"], "deferred")

            # Subsequent 60s ticks outside quiet window MUST NOT re-call inspect_release().
            for _ in range(5):
                clk.advance(60.0)
                au.run_once()
            self.assertEqual(hub_updater.inspect_release.call_count, 1)
            hub_updater.install_from_auto.assert_not_called()

            # Advance 49 hours while still at 11:00 UTC (outside quiet window), user inactive -> 48h starvation fallback triggers!
            clk.advance(49 * 3600.0)
            au.run_once()
            # First idle tick outside/starved arms execution jitter (60s).
            hub_updater.install_from_auto.assert_not_called()
            clk.advance(60.0)
            au.run_once()
            hub_updater.install_from_auto.assert_called_once_with(target_ver, "d" * 64)

    def test_hub_first_ordering_and_startup_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            # 2026-02-01 02:30:00 UTC -> inside quiet window (02:00-05:00).
            clk = FakeClock(boottime=100.0, walltime=1769913000.0)
            clk, priv, pub, cat_dir, inst, hub_updater, dist, au = self._make_harness(
                work, initial_plugins=["alpha"], clock=clk, online_catalog=False
            )
            au.update_config({"autoUpdateHub": True, "autoUpdatePlugins": True})
            major, minor, patch_ver = parse_version(HUB_VERSION)
            target_ver = f"{major}.{minor}.{patch_ver + 1}"
            hub_updater.inspect_release.return_value = {
                "version": target_ver,
                "digest": "e" * 64,
                "hasUpdate": True,
                "autoUpdateAllowed": True,
                "suppressed": False,
            }
            # Also publish newer alpha 1.1.0 locally.
            _m_a2, entry_a2, icon_a = _build_plugin_release(
                work, priv, plugin_id="alpha", name="Alpha", version="1.1.0", numeric_id=12101, port=19101
            )
            _write_signed_repo_catalog(cat_dir, priv, pub, [entry_a2], {"alpha": icon_a}, bundles_dir=work / "built-bundles")

            clk.advance(60.0)
            au.run_once()  # discovers Hub update and sets jitter (60s)
            clk.advance(60.0)
            au.run_once()  # executes Hub update and stops before plugin updates!
            hub_updater.install_from_auto.assert_called_once()
            self.assertEqual(inst.installed()["alpha"], "1.0.0")

            # Startup reconciliation: if HUB_VERSION >= target_ver -> records succeeded.
            with patch.object(auto_mod, "HUB_VERSION", target_ver):
                au_ok = AutoUpdater(
                    installer=inst,
                    hub_updater=hub_updater,
                    distribution=dist,
                    operation_coordinator=HubOperationCoordinator(),
                    online_catalog=False,
                    wall_clock=clk.wall,
                    monotonic_clock=clk,
                    local_time_fn=time.gmtime,
                )
            self.assertEqual(au_ok.status()["history"][0]["status"], "succeeded")

            # Startup reconciliation failure case: re-seed pendingAutoHub when HUB_VERSION stayed old -> records failed.
            with au._lock:
                au._state["pendingAutoHub"] = {"fromVersion": HUB_VERSION, "toVersion": target_ver, "startedAt": 100}
                au._persist_state_locked()
            hub_updater.status.return_value = {"currentVersion": HUB_VERSION, "status": "failed", "message": "下载超时"}
            au_fail = AutoUpdater(
                installer=inst,
                hub_updater=hub_updater,
                distribution=dist,
                operation_coordinator=HubOperationCoordinator(),
                online_catalog=False,
                wall_clock=clk.wall,
                monotonic_clock=clk,
                local_time_fn=time.gmtime,
            )
            self.assertEqual(au_fail.status()["history"][0]["status"], "failed")
            self.assertIn("下载超时", au_fail.status()["history"][0]["reason"])

    def test_plugin_serial_deferral_compat_skip_and_backoff_pause(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            clk = FakeClock(boottime=100.0, walltime=1769913000.0)  # 02:30 UTC
            probe_map = {
                "alpha": {"reachable": True, "deferUpdate": True, "deferReason": "正在同步", "lastUserActivityAt": None},
                "beta": {"reachable": True, "deferUpdate": False, "deferReason": "", "lastUserActivityAt": None},
            }
            clk, priv, pub, cat_dir, inst, hub_updater, dist, au = self._make_harness(
                work,
                initial_plugins=["alpha", "beta"],
                clock=clk,
                online_catalog=False,
                health_prober=lambda pid: dict(probe_map.get(pid, {})),
            )

            _m_a2, entry_a2, icon_a = _build_plugin_release(
                work, priv, plugin_id="alpha", name="Alpha", version="1.1.0", numeric_id=12101, port=19101
            )
            _m_b2, entry_b2, icon_b = _build_plugin_release(
                work, priv, plugin_id="beta", name="Beta", version="1.1.0", numeric_id=12102, port=19102
            )
            _write_signed_repo_catalog(
                cat_dir,
                priv,
                pub,
                [entry_a2, entry_b2],
                {"alpha": icon_a, "beta": icon_b},
                bundles_dir=work / "built-bundles",
            )

            # alpha is deferred by /healthz while beta still updates in the same pass.
            au.update_config({"autoUpdatePlugins": True})
            clk.advance(60.0)
            au.run_once()  # sets jitter 60s
            clk.advance(60.0)
            au.run_once()
            self.assertEqual(inst.installed()["beta"], "1.1.0")
            self.assertEqual(inst.installed()["alpha"], "1.0.0")

            # Wait 5-min PLUGIN_DEFER_RETRY_SEC and turn alpha idle -> alpha updates cleanly.
            probe_map["alpha"]["deferUpdate"] = False
            probe_map["alpha"]["deferReason"] = ""
            clk.advance(auto_mod.PLUGIN_DEFER_RETRY_SEC)
            au.run_once()
            self.assertEqual(inst.installed()["alpha"], "1.1.0")

            # Test dataVersion incompatibility skip without auto-cleaning, and 3-failure pause + clear_pause.
            _m_a3, entry_a3, _ = _build_plugin_release(
                work, priv, plugin_id="alpha", name="Alpha", version="2.0.0", numeric_id=12101, port=19101,
                data_version=2, min_data_version=2,
            )
            _m_b3, entry_b3, _ = _build_plugin_release(
                work, priv, plugin_id="beta", name="Beta", version="1.2.0", numeric_id=12102, port=19102
            )
            _write_signed_repo_catalog(
                cat_dir,
                priv,
                pub,
                [entry_a3, entry_b3],
                {"alpha": icon_a, "beta": icon_b},
                bundles_dir=work / "built-bundles",
            )
            with patch.object(inst, "install", side_effect=HubError("临时网络错误", code="PLUGIN_DOWNLOAD_FAILED", status_code=502)):
                # Attempt 1 at ~02:36 UTC, Attempt 2 after 1h backoff (~03:37 UTC), Attempt 3 next night at ~02:37 UTC.
                for wait_sec in (0.0, 3600.0, 23 * 3600.0):
                    clk.advance(wait_sec)
                    if wait_sec == 0.0:
                        with au._lock:
                            au._state["nextCheckAt"] = int(clk.wall())
                    au.run_once()
                    clk.advance(60.0)
                    au.run_once()

            self.assertEqual(inst.installed()["alpha"], "1.1.0")  # never auto-cleaned
            paused = au.status()["pausedTargets"]
            self.assertEqual(len(paused), 1)
            self.assertEqual(paused[0]["targetKey"], "plugin:beta")
            self.assertEqual(paused[0]["version"], "1.2.0")

            au.clear_pause("plugin:beta")
            self.assertEqual(au.status()["pausedTargets"], [])

    def test_online_catalog_third_party_opt_in_and_policy_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            clk = FakeClock(boottime=100.0, walltime=1769913000.0)  # 02:30 UTC
            clk, priv, pub, _cat, inst, _hu, dist, au = self._make_harness(
                work,
                initial_plugins=["alpha", "beta", "gamma", "delta"],
                clock=clk,
                online_catalog=True,
            )
            official_fp = inst._key_fingerprint(pub)
            third_priv, third_pub = work / "keys/tp.pem", work / "keys/tp.pub"
            tp_fp = ensure_signing_key(third_priv, third_pub, create=True)

            # Bind gamma to trusted third-party source 'thirdparty-1'.
            gamma_state_file = inst.state_dir / "gamma.json"
            gamma_state = json.loads(gamma_state_file.read_text(encoding="utf-8"))
            gamma_state["sourceId"] = "thirdparty-1"
            gamma_state["sourceName"] = "第三方源"
            gamma_state["signerFingerprint"] = tp_fp
            gamma_state_file.write_text(json.dumps(gamma_state), encoding="utf-8")

            _m_a, pkg_a, _ = _build_plugin_release(
                work, priv, plugin_id="alpha", name="Alpha", version="1.1.0", numeric_id=12101, port=19101, auto_update=False
            )
            _m_b, pkg_b, _ = _build_plugin_release(
                work, priv, plugin_id="beta", name="Beta", version="1.1.0", numeric_id=12102, port=19102, suppress_update=True
            )
            _m_g, pkg_g, _ = _build_plugin_release(
                work, third_priv, plugin_id="gamma", name="Gamma", version="1.1.0", numeric_id=12103, port=19103
            )
            _m_d, pkg_d, _ = _build_plugin_release(
                work, priv, plugin_id="delta", name="Delta", version="1.1.0", numeric_id=12104, port=19104, min_hub_version="99.0.0"
            )
            catalog_packages = [
                {**pkg_a, "sourceId": "official", "sourceName": "内置第一方源", "sourceFingerprint": official_fp},
                {**pkg_b, "sourceId": "official", "sourceName": "内置第一方源", "sourceFingerprint": official_fp},
                {**pkg_g, "sourceId": "thirdparty-1", "sourceName": "第三方源", "sourceFingerprint": tp_fp},
                {**pkg_d, "sourceId": "official", "sourceName": "内置第一方源", "sourceFingerprint": official_fp},
            ]

            au.update_config({"autoUpdatePlugins": True, "includeThirdPartySources": False})
            with patch.object(dist, "catalog", return_value=({"packages": catalog_packages}, None)), \
                    patch.object(dist, "install_online", return_value={"ok": True, "version": "1.1.0"}) as mock_install:
                clk.advance(60.0)
                au.run_once()
                # All official candidates were skipped (autoUpdate=False, suppressUpdate=True, minHubVersion=99.0.0);
                # gamma was excluded because includeThirdPartySources=False.
                mock_install.assert_not_called()
                hist = au.status()["history"]
                skipped_ids = {h["targetId"]: h["status"] for h in hist}
                self.assertEqual(skipped_ids.get("alpha"), "skipped")
                self.assertEqual(skipped_ids.get("delta"), "skipped")
                self.assertNotIn("beta", skipped_ids)
                self.assertNotIn("gamma", skipped_ids)

                # Now opt in to third-party sources -> gamma becomes eligible and updates!
                with au._lock:
                    au._state["nextCheckAt"] = int(clk.wall())
                au.update_config({"includeThirdPartySources": True})
                au.run_once()  # discovers gamma, arms 60s jitter
                clk.advance(60.0)
                au.run_once()
                mock_install.assert_called_once()
                self.assertEqual(mock_install.call_args.args[0], "gamma")
                self.assertEqual(mock_install.call_args.kwargs["source_id"], "thirdparty-1")

    def test_profile_learns_user_activity_from_plugin_healthz(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            clk = FakeClock(boottime=100.0, walltime=1769940000.0)  # 10:00 UTC
            probe_fn = Mock(
                side_effect=lambda pid: {
                    "reachable": True,
                    "deferUpdate": False,
                    "deferReason": "",
                    "lastUserActivityAt": clk.wall(),
                }
            )
            clk, _priv, _pub, _cat, _inst, _hu, _dist, au = self._make_harness(
                work, initial_plugins=["alpha"], clock=clk, health_prober=probe_fn
            )
            au.run_once()
            self.assertGreater(au._state["hourlyBuckets"][10]["activityScore"], 0.9)
            probe_fn.assert_called_once_with("alpha")


class HubAutoUpdateHTTPAndDiagnosticsTests(unittest.TestCase):
    def test_http_api_auth_csrf_validation_persistence_and_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            cat_dir, pub_key, _fp = build_sample_catalog(work / "repo", plugin_id="dockerctl", version="1.0.0")
            deploy_install(
                user_id="u10001",
                catalog_dir=cat_dir,
                trusted_public_key=pub_key,
                root=root,
                initial_password_reader=lambda: "http-auto-update-pass",
            )
            hub_base = root / "data/plugin/plugin-hub"
            installer = HubInstaller(
                hub_base / "catalog",
                hub_base / "trusted-repository-public.pem",
                "u10001",
                root=root,
                execute_system=False,
            )

            with HubWebServer(("127.0.0.1", 0), installer=installer, trusted_proxy=False) as srv:
                start_test_server(srv)
                try:
                    base = f"http://127.0.0.1:{srv.server_port}"
                    _, auth, _ = json_request(
                        urllib.request.urlopen,
                        base + "/api/auth/login",
                        {"userId": "u10001", "password": "http-auto-update-pass"},
                    )
                    sess_hdrs = {"X-Hub-Session": auth["sessionToken"]}
                    mut_hdrs = {**sess_hdrs, "X-CSRF-Token": auth["csrfToken"]}

                    # Retired GET /api/hub-update/auto returns 404; POST still requires auth
                    st_get_retired, _, _ = json_request(
                        urllib.request.urlopen,
                        base + "/api/hub-update/auto",
                        headers=sess_hdrs,
                    )
                    self.assertEqual(st_get_retired, 404)
                    st401, _, _ = json_request(
                        urllib.request.urlopen,
                        base + "/api/hub-update/auto",
                        {"autoUpdateHub": True},
                    )
                    self.assertEqual(st401, 401)

                    # Default state via GET /api/updates
                    st_get, doc_get, _ = json_request(urllib.request.urlopen, base + "/api/updates", headers=sess_hdrs)
                    self.assertEqual((st_get, doc_get["ok"]), (200, True))
                    self.assertFalse(doc_get["auto"]["config"]["autoUpdateHub"])

                    # POST requires CSRF
                    st403, _, _ = json_request(
                        urllib.request.urlopen,
                        base + "/api/hub-update/auto",
                        {"autoUpdateHub": True},
                        headers=sess_hdrs,
                    )
                    self.assertEqual(st403, 403)

                    # Strict validation rejects unknown keys & non-bool
                    for bad_body in ({"unknown": True}, {"autoUpdateHub": "yes"}, {}):
                        st400, _, _ = json_request(
                            urllib.request.urlopen,
                            base + "/api/hub-update/auto",
                            bad_body,
                            headers=mut_hdrs,
                        )
                        self.assertEqual(st400, 400)

                    # Valid update persists
                    st_ok, doc_ok, _ = json_request(
                        urllib.request.urlopen,
                        base + "/api/hub-update/auto",
                        {"autoUpdateHub": True, "autoUpdatePlugins": True, "includeThirdPartySources": True},
                        headers=mut_hdrs,
                    )
                    self.assertEqual(st_ok, 200)
                    self.assertEqual(
                        doc_ok["config"],
                        {"autoUpdateHub": True, "autoUpdatePlugins": True, "includeThirdPartySources": True},
                    )

                    # Manual check clears Hub pause state
                    assert srv.auto_updater is not None
                    with srv.auto_updater._lock:
                        srv.auto_updater._state["failures"]["hub"] = {
                            "version": "9.9.9",
                            "paused": True,
                            "reason": "test",
                        }
                    with patch.object(srv.hub_updater, "check", return_value={"currentVersion": HUB_VERSION, "status": "up_to_date"}):
                        st_chk, _, _ = json_request(
                            urllib.request.urlopen,
                            base + "/api/updates/check",
                            {"target": "hub"},
                            headers=mut_hdrs,
                        )
                        self.assertEqual(st_chk, 200)
                    self.assertEqual(srv.auto_updater.status()["pausedTargets"], [])
                finally:
                    srv.shutdown()

            # Restarted HubWebServer reloads persisted auto-update settings, and diagnostics summarizes them safely.
            with HubWebServer(("127.0.0.1", 0), installer=installer, trusted_proxy=False) as srv2:
                assert srv2.auto_updater is not None
                self.assertEqual(
                    srv2.auto_updater.get_config(),
                    {"autoUpdateHub": True, "autoUpdatePlugins": True, "includeThirdPartySources": True},
                )
            diag = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                include_logs=False,
            )
            au_diag = diag["hub"].get("autoUpdate")
            self.assertIsInstance(au_diag, dict)
            self.assertEqual(
                (au_diag["autoUpdateHub"], au_diag["autoUpdatePlugins"], au_diag["includeThirdPartySources"]),
                (True, True, True),
            )

    def test_bare_request_handler_without_server_handles_get_and_post(self) -> None:
        for reason, expected in (("identity", 403), ("session", 401), ("csrf", 403)):
            with self.subTest(reason=reason):
                h = object.__new__(HubRequestHandler)
                h.path, h.headers = "/plugin/u10001/pluginhub/api/install", {"Content-Length": "2"}
                h.rfile = Mock()
                h.rfile.read.return_value = b"{}"
                h._has_conflicting_client_identity = Mock(return_value=reason == "identity")
                h._verify_session = Mock(return_value={"csrf": "exp"} if reason == "csrf" else None)
                h._send_json = Mock(side_effect=lambda *_: h.rfile.read.assert_called_once_with(2))
                h.do_POST()
                self.assertEqual(h._send_json.call_args.args[0], expected)

        h_get = object.__new__(HubRequestHandler)
        h_get.path, h_get.headers = "/plugin/u10001/pluginhub/api/status", {}
        h_get._has_conflicting_client_identity = Mock(return_value=True)
        h_get._send_json = Mock()
        h_get.do_GET()
        self.assertEqual(h_get._send_json.call_args.args[0], 403)


if __name__ == "__main__":
    unittest.main()
