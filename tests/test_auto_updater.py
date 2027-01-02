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
from hub.notification_reporter import HubNotificationReporter
from hub.operations import HubOperationCoordinator
from hub.security import ZeroTrustPluginHTTPServer, ZeroTrustPluginRequestHandler
from hub.server import HubRequestHandler, HubWebServer
from hub.services.cloudsync_service import CloudSyncBackend
from adapters.dockerctl.runtime.xmhub_dockerctl import DockerCtlBackend
from hub.services.download_service import DownloadBackend
from hub.services.nvr_service import NvrHTTPServer
from adapters.pcbackup.runtime.xmhub_pcbackup import PcBackupBackend, PcBackupHTTPServer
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


from tests.helpers.auto_updater_fixtures import (
    _build_plugin_release,
    _load_dm_module,
    _sample_icon_bytes,
    _write_signed_repo_catalog,
)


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


if __name__ == "__main__":
    unittest.main()
