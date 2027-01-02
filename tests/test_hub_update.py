"""Exercise a signed Hub update without touching the host or a public release."""

import io
import hashlib
import json
import os
import shutil
import tarfile
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from hub import stable_release, updater
from hub.deploy import deploy_install
from hub.fs_primitives import TRUSTED_PUBLIC_KEY_POSIX
from hub.installer import HubInstaller
from hub.signing import ensure_signing_key, sign_detached
from hub.version import HUB_VERSION, parse_version
from scripts.build_bootstrap import BOOTSTRAP_PATHS, build_archive
from tests._helpers import REPO_ROOT, build_sample_catalog


class HubUpdateTest(unittest.TestCase):
    def test_stable_pointer_accepts_only_a_pinned_tag_and_bounded_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / updater.ARCHIVE_NAME
            archive.write_bytes(b"bootstrap")
            payload = stable_release.build_stable_release("1.2.3", archive)
            self.assertEqual(stable_release.build_stable_release("1.2.3", archive), payload)
            release = stable_release.parse_stable_release(payload)
            for changes in ({"schemaVersion": True}, {"version": "1.2.3-rc.1"}, {"version": "01.2.3"},
                            {"releaseTag": "latest"}, {"assetName": "other.zip"}, {"assetSize": True},
                            {"assetSize": stable_release.MAX_ARCHIVE_BYTES + 1}, {"sha256": "A" * 64},
                            {"downloadUrl": "https://example.invalid/custom"}):
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    stable_release.parse_stable_release(json.dumps({**release, **changes}).encode())
            with self.assertRaises(ValueError):
                stable_release.parse_stable_release(b'{"version":"9.9.9",' + payload[1:])

    @unittest.skipUnless(os.name == "posix", "The NAS deployment entry point runs in /bin/sh")
    def test_one_click_upgrade_preserves_installed_state_and_requires_pinned_signature(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            key = work / "keys" / "signing.pem"
            catalog, public_key, fingerprint = build_sample_catalog(work / "repository", signing_key=key)
            user_id = "u10001"
            deploy_install(user_id=user_id, catalog_dir=catalog, trusted_public_key=public_key, root=root,
                           initial_password_reader=lambda: "isolated-update-test-password")
            hub_root = root / "data/plugin/plugin-hub"
            anchor = hub_root / "trusted-repository-public.pem"
            installer = HubInstaller(root=root, user_id=user_id, public_key=anchor, catalog_dir=hub_root / "catalog",
                                     execute_system=False)
            manager = updater.HubUpdater(installer)
            current = hub_root / "current"
            marker = current / "hub/VERSION"
            auth = hub_root / "security/lan-auth.json"
            old_auth = auth.read_bytes()
            old_release = current.resolve()
            self.assertEqual(marker.read_text().strip(), HUB_VERSION)

            # Use the real release packer with the installed runtime as the next version's source.
            major, minor, patch_version = parse_version(HUB_VERSION)
            version = f"{major}.{minor}.{patch_version + 1}"
            candidate = work / "candidate"
            shutil.copytree(current, candidate)
            (candidate / "hub/VERSION").write_text(version + "\n", encoding="ascii")
            source = work / "source.tar"
            with tarfile.open(source, "w") as archive:
                for name in BOOTSTRAP_PATHS:
                    path = candidate / name
                    archive.add(path if path.exists() else REPO_ROOT / name, arcname=name)
            package = work / updater.ARCHIVE_NAME
            signature = work / updater.SIGNATURE_NAME
            build_archive(source, hub_root / "catalog", package, fingerprint)
            sign_detached(package, key, signature)
            valid_signature = signature.read_bytes()
            pointer = work / stable_release.MANIFEST_NAME
            pointer_sig = work / stable_release.SIGNATURE_NAME

            def advertise(ver):
                pointer.write_bytes(stable_release.build_stable_release(ver, package))
                sign_detached(pointer, key, pointer_sig)

            def open_fixture(url):
                files = {}
                for repo, base in updater.STABLE_CHANNELS.items():
                    files.update({f"{base}/{p.name}": p for p in (pointer, pointer_sig)})
                    tag = json.loads(pointer.read_bytes())["releaseTag"]
                    files.update({updater._asset_url(tag, p.name, repo): p for p in (package, signature)})
                if url not in files:
                    raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
                return files[url].open("rb")

            advertise(version)
            with patch.object(updater, "_open_url", side_effect=open_fixture), \
                    patch.object(manager, "_start_update_service") as start_service:
                self.assertEqual(manager.check()["status"], "available")
                signature.write_bytes(b"damaged signature")
                self.assertEqual(manager.install(version)["status"], "installing")
                with patch.object(manager, "_update_unit_active", return_value=True):
                    self.assertEqual(manager.install(version)["status"], "installing")
                start_service.assert_called_once()
                self.assertFalse(updater.run_update(root, user_id))
                self.assertEqual(manager.status()["status"], "failed")
                self.assertEqual(current.resolve(), old_release)
                self.assertEqual(marker.read_text().strip(), HUB_VERSION)
                self.assertEqual(anchor.read_bytes(), public_key.read_bytes())
                self.assertEqual(auth.read_bytes(), old_auth)

                signature.write_bytes(valid_signature)
                self.assertEqual(manager.check()["latestVersion"], version)
                manager.install(version)
                pointer.write_bytes(pointer.read_bytes() + b"\n")
                sign_detached(pointer, key, pointer_sig)
                self.assertFalse(updater.run_update(root, user_id))
                self.assertIn("清单已改变", manager.status()["message"])
                self.assertEqual(marker.read_text().strip(), HUB_VERSION)

                advertised_version = f"{major}.{minor}.{patch_version + 2}"
                advertise(advertised_version)
                self.assertEqual(manager.check()["latestVersion"], advertised_version)
                manager.install(advertised_version)
                self.assertFalse(updater.run_update(root, user_id))
                self.assertEqual(marker.read_text().strip(), HUB_VERSION)
                with self.assertRaises(updater.HubUpdateError):
                    manager.install(advertised_version)

                advertise(version)
                self.assertEqual(manager.check()["latestVersion"], version)
                manager.install(version)
                self.assertTrue(updater.run_update(root, user_id), manager.status())
                self.assertEqual(manager.status()["status"], "succeeded")
                self.assertEqual(marker.read_text().strip(), version)
                self.assertEqual(anchor.read_bytes(), public_key.read_bytes())
                self.assertEqual(auth.read_bytes(), old_auth)

    def test_no_public_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installer = HubInstaller(root=root, user_id="u10001", public_key=root / "public.pem", catalog_dir=root / "catalog")
            manager = updater.HubUpdater(installer)
            anchor = root / TRUSTED_PUBLIC_KEY_POSIX.lstrip("/")
            anchor.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO_ROOT / ".github/release-signing.pub", anchor)
            updater.atomic_write_private_json(manager._state_file, {"status": "available", "latestVersion": "99.0.0"})
            self.assertEqual(manager.status(), {"currentVersion": HUB_VERSION, "status": "idle"})
            with self.assertRaisesRegex(updater.HubUpdateError, "请先检查"):
                manager.install("99.0.0")
            not_found = urllib.error.HTTPError("https://example.invalid/", 404, "Not Found", {}, None)
            with patch.object(updater, "_open_url", side_effect=not_found):
                self.assertEqual(manager.check()["status"], "no_release")
            with self.assertRaises(updater.HubUpdateError):
                manager.install("1.0.0")

    def test_mirror_requires_its_own_signed_manifest_and_exact_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            private, public = work / "test.key", work / "test.pub"
            ensure_signing_key(private, public, create=True)
            package = work / updater.ARCHIVE_NAME
            package.write_bytes(b"origin archive")
            signed = work / updater.SIGNATURE_NAME
            sign_detached(package, private, signed)
            manifest = work / stable_release.MANIFEST_NAME
            manifest.write_bytes(stable_release.build_stable_release("99.0.0", package))
            signature = work / stable_release.SIGNATURE_NAME
            sign_detached(manifest, private, signature)
            mirror, origin = updater.STABLE_CHANNELS[updater.CNB_URL], updater.STABLE_CHANNELS[updater.REPOSITORY_URL]
            responses = {
                f"{origin}/{manifest.name}": manifest.read_bytes(),
                f"{origin}/{signature.name}": b"bad signature",
                f"{mirror}/{manifest.name}": manifest.read_bytes(),
                f"{mirror}/{signature.name}": signature.read_bytes(),
            }
            redirect = updater._ReleaseRedirect()
            request = urllib.request.Request(f"{mirror}/{manifest.name}")
            cdn = request.full_url.replace("https://cnb.cool/", "https://cnb-assets.cos.ap-shanghai.myqcloud.com/")
            self.assertEqual(redirect.redirect_request(request, None, 302, "Found", {}, cdn).full_url, cdn)
            for blocked in (cdn.replace("https:", "http:"),
                            cdn.replace("cnb-assets.cos.ap-shanghai.myqcloud.com", "myqcloud.com.example.org"),
                            cdn.replace("cnb-assets.cos.ap-shanghai.myqcloud.com", "raw.githubusercontent.com")):
                with self.subTest(blocked=blocked), self.assertRaises(updater.HubUpdateError):
                    redirect.redirect_request(request, None, 302, "Found", {}, blocked)
            def open_fixture(url):
                return io.BytesIO(responses[url])

            with patch.object(updater, "_open_url", side_effect=open_fixture) as requests:
                release, source, digest = updater._stable_release(public, github_mirrors=[])
                self.assertEqual(digest, hashlib.sha256(manifest.read_bytes()).hexdigest())
                self.assertEqual(source, updater.CNB_URL)
                self.assertEqual({call.args[0] for call in requests.call_args_list}, set(responses))
                for repo in updater.STABLE_CHANNELS:
                    responses[updater._asset_url("v99.0.0", signed.name, repo)] = signed.read_bytes()
                    responses[updater._asset_url("v99.0.0", package.name, repo)] = b"altered bytes!"
                downloads = work / "downloads"
                downloads.mkdir()
                with self.assertRaisesRegex(updater.HubUpdateError, "摘要"):
                    updater._verified_archive(release, updater.REPOSITORY_URL, public, downloads, github_mirrors=[])
                responses[updater._asset_url("v99.0.0", package.name, source)] = package.read_bytes()
                self.assertEqual(
                    updater._verified_archive(release, updater.REPOSITORY_URL, public, downloads, github_mirrors=[]).read_bytes(),
                    package.read_bytes(),
                )
                responses[f"{mirror}/{manifest.name}"] += b" "
                with self.assertRaisesRegex(updater.HubUpdateError, "稳定版清单"):
                    updater._stable_release(public, github_mirrors=[])

    def test_auto_source_prefers_newer_version_and_fast_cnb_mirror(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            private, public = work / "test.key", work / "test.pub"
            ensure_signing_key(private, public, create=True)
            old_pkg = work / "old.tgz"
            new_pkg = work / "new.tgz"
            old_pkg.write_bytes(b"\x1f\x8b" + b"O" * 126)
            new_pkg.write_bytes(b"\x1f\x8b" + b"N" * 126)
            old_sig, new_sig = work / "old.sig", work / "new.sig"
            sign_detached(old_pkg, private, old_sig)
            sign_detached(new_pkg, private, new_sig)
            old_man = work / "old.json"
            new_man = work / "new.json"
            old_man.write_bytes(stable_release.build_stable_release("98.0.0", old_pkg))
            new_man.write_bytes(stable_release.build_stable_release("99.0.0", new_pkg))
            old_man_sig, new_man_sig = work / "old.json.sig", work / "new.json.sig"
            sign_detached(old_man, private, old_man_sig)
            sign_detached(new_man, private, new_man_sig)

            mirror, origin = updater.STABLE_CHANNELS[updater.CNB_URL], updater.STABLE_CHANNELS[updater.REPOSITORY_URL]
            new_release = stable_release.parse_stable_release(new_man.read_bytes())
            # 1. Even if CNB responds immediately with 98.0.0, GitHub's 99.0.0 wins within grace window.
            slow_github = threading.Event()
            responses = {
                f"{origin}/{stable_release.MANIFEST_NAME}": new_man.read_bytes(),
                f"{origin}/{stable_release.SIGNATURE_NAME}": new_man_sig.read_bytes(),
                f"{mirror}/{stable_release.MANIFEST_NAME}": old_man.read_bytes(),
                f"{mirror}/{stable_release.SIGNATURE_NAME}": old_man_sig.read_bytes(),
            }

            def open_fresher(url):
                if url == f"{origin}/{stable_release.MANIFEST_NAME}":
                    slow_github.wait(0.15)
                return io.BytesIO(responses[url])

            with patch.object(updater, "_open_url", side_effect=open_fresher):
                release, source, _ = updater._stable_release(public, github_mirrors=[])
            self.assertEqual((release["version"], source), ("99.0.0", updater.REPOSITORY_URL))

            # 2. When CNB has the same 99.0.0 package and streams faster than GitHub, archive uses CNB.
            github_pkg_url = updater._asset_url("v99.0.0", updater.ARCHIVE_NAME, updater.REPOSITORY_URL)
            cnb_pkg_url = updater._asset_url("v99.0.0", updater.ARCHIVE_NAME, updater.CNB_URL)
            archive_responses = {
                github_pkg_url: new_pkg.read_bytes(),
                updater._asset_url("v99.0.0", updater.SIGNATURE_NAME, updater.REPOSITORY_URL): new_sig.read_bytes(),
                cnb_pkg_url: new_pkg.read_bytes(),
                updater._asset_url("v99.0.0", updater.SIGNATURE_NAME, updater.CNB_URL): new_sig.read_bytes(),
            }
            github_stalled = threading.Event()
            seen_sig_urls = []
            statuses = []

            def open_archive(url):
                if url == github_pkg_url:
                    github_stalled.wait(1.0)
                    raise OSError("slow github")
                if url.endswith(".sig"):
                    seen_sig_urls.append(url)
                return io.BytesIO(archive_responses[url])

            downloads = work / "downloads"
            downloads.mkdir()
            try:
                with patch.object(updater, "_open_url", side_effect=open_archive):
                    path = updater._verified_archive(
                        new_release, updater.REPOSITORY_URL, public, downloads, on_status=statuses.append, github_mirrors=[]
                    )
                self.assertEqual(path.read_bytes(), new_pkg.read_bytes())
                self.assertEqual(seen_sig_urls, [updater._asset_url("v99.0.0", updater.SIGNATURE_NAME, updater.CNB_URL)])
                self.assertTrue(any("CNB" in msg for msg in statuses))
            finally:
                github_stalled.set()

    def test_hub_update_uses_signed_dynamic_github_mirrors_from_official_cache(self):
        import base64
        from hub.manifest import catalog_document
        from hub.mirror_transport import DEFAULT_GITHUB_MIRROR_PREFIXES, apply_github_mirror_prefix

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            hub_root = root / "data/plugin/plugin-hub"
            anchor = root / TRUSTED_PUBLIC_KEY_POSIX.lstrip("/")
            anchor.parent.mkdir(parents=True, exist_ok=True)
            private = work / "test.key"
            ensure_signing_key(private, anchor, create=True)

            # Without cache/catalog, updater falls back to built-in default prefixes.
            self.assertEqual(updater._github_mirrors_for_root(root, anchor), list(DEFAULT_GITHUB_MIRROR_PREFIXES))

            # Signed official.json cache overrides githubMirrors (including explicit empty list).
            cache_dir = hub_root / "market-sources"
            cache_dir.mkdir(parents=True, exist_ok=True)
            cat_file = work / "catalog.json"
            cat_sig = work / "catalog.json.sig"
            cat_file.write_bytes(json.dumps(catalog_document([], 100, github_mirrors=["https://m1.example"])).encode("utf-8"))
            sign_detached(cat_file, private, cat_sig)
            (cache_dir / "official.json").write_text(
                json.dumps([base64.b64encode(cat_file.read_bytes()).decode("ascii"), base64.b64encode(cat_sig.read_bytes()).decode("ascii")]),
                encoding="utf-8",
            )
            self.assertEqual(updater._github_mirrors_for_root(root, anchor), ["https://m1.example"])

            package = work / updater.ARCHIVE_NAME
            package.write_bytes(b"\x1f\x8b" + b"M" * 126)
            sig = work / updater.SIGNATURE_NAME
            sign_detached(package, private, sig)
            manifest = work / stable_release.MANIFEST_NAME
            manifest.write_bytes(stable_release.build_stable_release("99.0.0", package))
            manifest_sig = work / stable_release.SIGNATURE_NAME
            sign_detached(manifest, private, manifest_sig)

            proxy_base = apply_github_mirror_prefix("https://m1.example", updater.STABLE_CHANNELS[updater.REPOSITORY_URL])
            proxy_pkg = updater._asset_url("v99.0.0", updater.ARCHIVE_NAME, "https://m1.example")
            proxy_sig = updater._asset_url("v99.0.0", updater.SIGNATURE_NAME, "https://m1.example")
            github_sig = updater._asset_url("v99.0.0", updater.SIGNATURE_NAME, updater.REPOSITORY_URL)
            responses = {
                f"{proxy_base}/{stable_release.MANIFEST_NAME}": manifest.read_bytes(),
                f"{proxy_base}/{stable_release.SIGNATURE_NAME}": manifest_sig.read_bytes(),
                proxy_pkg: package.read_bytes(),
                github_sig: sig.read_bytes(),
            }
            seen_urls = []
            hold_origin = threading.Event()

            def open_proxy(url, allowed_proxy_prefixes=None):
                seen_urls.append((url, tuple(allowed_proxy_prefixes or ())))
                if url.startswith(updater.CNB_URL) or url.startswith(updater.REPOSITORY_URL) and not url.endswith(".sig"):
                    hold_origin.wait(0.3)
                    raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
                if url == proxy_sig:
                    raise urllib.error.HTTPError(url, 502, "Bad Gateway", {}, None)
                return io.BytesIO(responses[url])

            try:
                with patch.object(updater, "_open_url", side_effect=open_proxy):
                    release, preferred, _ = updater._stable_release(anchor, root=root)
                    self.assertEqual(preferred, "https://m1.example")
                    downloads = work / "downloads"
                    downloads.mkdir()
                    archive_path = updater._verified_archive(
                        release, preferred, anchor, downloads, github_mirrors=["https://m1.example"]
                    )
                    self.assertEqual(archive_path.read_bytes(), package.read_bytes())
                    self.assertTrue(any(u == proxy_pkg and p == ("https://m1.example",) for u, p in seen_urls), seen_urls)
                    self.assertTrue(any(u == github_sig for u, _ in seen_urls), seen_urls)
            finally:
                hold_origin.set()

            # Explicit empty githubMirrors disables proxy candidates.
            cat_file.write_bytes(json.dumps(catalog_document([], 200, github_mirrors=[])).encode("utf-8"))
            sign_detached(cat_file, private, cat_sig)
            (cache_dir / "official.json").write_text(
                json.dumps([base64.b64encode(cat_file.read_bytes()).decode("ascii"), base64.b64encode(cat_sig.read_bytes()).decode("ascii")]),
                encoding="utf-8",
            )
            self.assertEqual(updater._github_mirrors_for_root(root, anchor), [])

    def test_saved_status_handles_empty_or_removed_state_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hub_root = root / "data/plugin/plugin-hub"
            update_dir = hub_root / "update"
            update_dir.mkdir(parents=True)
            state_file = update_dir / "status.json"

            class _MiniInstaller:
                def __init__(self):
                    self.root = root
                    self.hub_root = hub_root

            hu = updater.HubUpdater(_MiniInstaller())

            state_file.write_text("{}", encoding="utf-8")
            with patch("hub.updater.subprocess.run", side_effect=AssertionError("isolated root must not query host")):
                self.assertEqual(hu._saved_status(), {"status": "idle"})
            with patch.object(hu, "_update_unit_active", return_value=True):
                self.assertEqual(hu._saved_status()["status"], "installing")
            self.assertEqual(state_file.read_text(), "{}")

            state_file.write_text(json.dumps({"status": "installing"}), encoding="utf-8")

            def _remove_and_inactive():
                state_file.unlink(missing_ok=True)
                return False

            with patch.object(hu, "_update_unit_active", side_effect=_remove_and_inactive):
                self.assertEqual(hu._saved_status(), {"status": "idle"})

            state_file.write_text(
                json.dumps({"status": "available", "manifestSha256": "abc", "latestVersion": "not-a-version"}),
                encoding="utf-8",
            )
            self.assertEqual(hu._saved_status(), {"status": "idle"})
