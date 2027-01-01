"""Contracts shared by packaging, mirror verification and the standalone SDK."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import traceback
import unittest
from unittest.mock import patch
import zipfile

from plugin_sdk import runtime
from scripts import actions_release, cnb_mirror_sync as mirror, publish_signed_release as publication
from scripts.build_bootstrap import external_signing_key
from scripts.verify_release import (
    UPSTREAM_WSGIDAV_EXAMPLE,
    VerificationError,
    verify_public_member,
    verify_release_catalog,
)


class ReleaseDiagnosticsTests(unittest.TestCase):
    def test_draft_sha_or_existing_tag_is_required(self):
        good, other = "a" * 40, "b" * 40
        def draft(target):
            return {"isDraft": True, "targetCommitish": target}
        actions_release.check_draft_source("v1", draft(good), good)
        with self.assertRaisesRegex(ValueError, "exact source"):
            actions_release.check_draft_source("v1", draft(other), good)
        with patch.object(actions_release, "remote_head", return_value=""):
            with self.assertRaisesRegex(ValueError, "exact source"):
                actions_release.check_draft_source("v1", draft("main"), good)
        with patch.object(actions_release, "remote_head", return_value=good), patch.object(actions_release, "git", side_effect=["", good]):
            actions_release.check_draft_source("v1", draft("main"), good)

    def test_release_key_name_and_destination_are_both_outside_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "out"
            output.mkdir()
            key = root / "test-key"
            key.write_text("synthetic fixture")
            self.assertEqual(external_signing_key(key, output), key)
            alias = output / "key"
            alias.symlink_to(key)
            with self.assertRaisesRegex(ValueError, "outside"):
                external_signing_key(alias, output)

    def test_packaged_runtime_files_are_not_public_members(self):
        for name in ("qbittorrent-webui-credentials.json", "webdav-frpc.token", "songloft.db", ".env.local", "secrets.pending.DPAPI"):
            with self.subTest(name=name), self.assertRaises(VerificationError):
                verify_public_member("runtime/" + name, b"synthetic data")
        verify_public_member("runtime/.env.example", b"PLACEHOLDER=1")
        verify_public_member("runtime/app.py", b"print('ok')")

    def test_offline_webdav_may_omit_but_never_substitute_vendored_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            catalog = Path(tmp)
            bundle = catalog / "webdav.zip"
            metadata = {"catalog_dir": catalog, "expected_fp": "fixture", "recorded_sums": {},
                        "packages": [{"id": "webdav", "bundle": bundle.name}]}
            with patch("scripts.verify_release.verify_catalog_integrity", return_value=metadata):
                with zipfile.ZipFile(bundle, "w"):
                    pass
                with self.assertRaisesRegex(VerificationError, "Missing pinned WebDAV"):
                    verify_release_catalog(catalog, repo_root=None)
                for tool in ("frpc", "rclone"):
                    with self.subTest(tool=tool), zipfile.ZipFile(bundle, "w") as zf:
                        zf.writestr("runtime/bin/" + tool, b"fixture-version")
                    with self.assertRaisesRegex(VerificationError, "Vendored binary digest mismatch"):
                        verify_release_catalog(catalog, repo_root=None, allow_missing_rclone=True)

    def test_alternate_checkout_uses_its_webdav_pins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = root / "catalog"
            catalog.mkdir()
            spec = root / "adapters/webdav/spec.json"
            spec.parent.mkdir(parents=True)
            spec.write_text(json.dumps({
                "rcloneBinary": {"path":"bin/fixture-rclone","sha256":"0" * 64},
                "frpcBinary": {"path":"bin/fixture-frpc","sha256":"1" * 64},
            }))
            with zipfile.ZipFile(catalog / "webdav.zip", "w"):
                pass
            meta = {"catalog_dir":catalog, "expected_fp":"fixture","recorded_sums":{},
                    "packages":[{"id":"webdav","bundle":"webdav.zip"}]}
            with patch("scripts.verify_release.verify_catalog_integrity", return_value=meta):
                with self.assertRaisesRegex(VerificationError, "fixture-frpc"):
                    verify_release_catalog(catalog, repo_root=root)

    def test_signed_bundle_pin_describes_inner_bytes_and_binds_the_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            envelope = Path(tmp) / "demo.mihub"
            with zipfile.ZipFile(envelope, "w") as zf:
                zf.writestr("package.zip", b"bundle")
                zf.writestr("package.sig", b"signature")
            inner = hashlib.sha256(b"bundle").hexdigest()
            outer = hashlib.sha256(envelope.read_bytes()).hexdigest()
            mirror.verify_package_digest(envelope, inner)
            with self.assertRaisesRegex(mirror.MirrorError, "bundle digest mismatch"):
                mirror.verify_package_digest(envelope, outer)
            src = {"demo": {"digest": "sha256:" + outer, "size": envelope.stat().st_size}}
            dst = {"demo": {"name": "demo", "size": envelope.stat().st_size, "id": "1"}}
            self.assertNotEqual(mirror.compute_receipt(src, dst), mirror.compute_receipt(src, dst, {"demo": inner}))

    def test_git_auth_only_for_the_official_https_transport(self):
        with patch.object(mirror, "git_supports_config_env", return_value=True), patch.object(mirror.subprocess, "check_output", return_value=b"") as run:
            mirror.head(Path("."), "https://cnb.cool/example/repo.git", "main", cnb_token="synthetic")
            self.assertIn("XMHUB_CNB_GIT_AUTH", run.call_args.kwargs["env"])
            mirror.head(Path("."), "https://example.com/example/repo.git", "main", cnb_token="synthetic")
            self.assertNotIn("XMHUB_CNB_GIT_AUTH", run.call_args.kwargs["env"])
            for url in ("http://cnb.cool/example/repo.git", "https://example.com/example/repo.git"):
                with self.subTest(url=url), self.assertRaises(mirror.MirrorError):
                    mirror.git(Path("."), "push", url, "main", push=True, cnb_token="synthetic", cnb_remote=url)

    def test_api_auth_is_not_used_for_public_downloads_and_size_is_bounded(self):
        with patch.dict(publication.os.environ, {"GH_TOKEN": "synthetic"}), patch.object(publication, "command", return_value="[]") as call:
            self.assertIsNone(publication.newest_public_hub("example/repo"))
            self.assertEqual(call.call_args.args[:4], ("gh", "api", "--hostname", "github.com"))
            with tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / "bundle"
                p.write_bytes(b"1234")
                with patch.object(publication.urllib.request, "urlopen", return_value=io.BytesIO(b"12345")) as read:
                    with self.assertRaisesRegex(ValueError, "exceeds expected size"):
                        publication.confirm_public_assets("example/repo", "v1", p.parent)
                    self.assertIsInstance(read.call_args.args[0], str)

    def test_wsgi_lazy_and_post_start_failures_do_not_print_plugin_exception_text(self):
        closed = []
        def stream():
            try:
                yield b"a"
                raise ValueError("private fixture detail")
            finally:
                closed.append(True)
        def make_app(lazy):
            def app(environ, start):
                start("200 OK", [])
                if lazy:
                    return stream()
                raise ValueError("fixture-private")
            return runtime.plugin_application("sample", "u1", "key", Path("."), app)
        for lazy in (True, False):
            env = {"PATH_INFO": "/plugin/u1/sample/api/export", "REQUEST_METHOD": "GET",
                   "HTTP_X_XIAOMI_AUTHENTICATED_USER": "u1", "HTTP_X_XIAOMI_PROXY_TOKEN": "key"}
            with self.subTest(lazy=lazy), contextlib.redirect_stderr(io.StringIO()) as logs:
                try:
                    result = make_app(lazy)(env, lambda *args: None)
                    self.assertEqual(next(iter(result)), b"a")
                    next(result)
                except RuntimeError:
                    tb = traceback.format_exc()
                else:
                    self.fail("response must abort without pretending it was successful")
                self.assertNotIn("private fixture detail", tb + logs.getvalue())
                self.assertNotIn("fixture-private", tb + logs.getvalue())
            if lazy:
                result.close()
        self.assertEqual(closed, [True])

    def test_secret_pattern_prechecks_match_all_variants_and_allow_wsgidav_example(self):
        cases = (
            ("private_key", b"-----BEGIN " + b"RSA PRIVATE KEY-----\nbody\n"),
            ("private_key", b"-----BEGIN " + b"PGP PRIVATE KEY BLOCK-----\nbody\n"),
            ("github_token", b"token=" + b"ghp_" + b"A1b2C3d4E5" * 3),
            ("github_token", b"token=" + b"gho_" + b"A1b2C3d4E5" * 3),
            ("github_token", b"token=" + b"ghu_" + b"A1b2C3d4E5" * 3),
            ("github_token", b"token=" + b"ghs_" + b"A1b2C3d4E5" * 3),
            ("github_token", b"token=" + b"ghr_" + b"A1b2C3d4E5" * 3),
            ("github_token", b"token=" + b"github_pat_" + b"A1b2C3d4E5" * 3),
            ("api_token", b"key=" + b"sk-" + b"aB12cD34" * 5),
            ("api_token", b"key=" + b"sk-proj-" + b"aB12cD34" * 5),
            ("local_macos_user_path", b"path=" + b"/Users" + b"/example/project/file.py"),
            ("local_windows_user_path", b"path=" + b"C:" + b"\\Users\\example\\project\\file.py"),
        )
        for expected_kind, payload in cases:
            with self.subTest(kind=expected_kind, prefix=payload[:20]):
                with self.assertRaises(VerificationError) as ctx:
                    verify_public_member("runtime/sample.txt", payload)
                self.assertIn(f"({expected_kind})", str(ctx.exception))

        # Known upstream documentation example remains explicitly excluded.
        verify_public_member("runtime/doc.txt", b"example: " + UPSTREAM_WSGIDAV_EXAMPLE + b"/index.html")

    def test_parallel_smoke_worker_failure_raises_and_cleans_all_stage_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            catalog = Path(tmp)
            packages = []
            for idx, plugin_id in enumerate(("alphaapp", "betaapp"), start=1):
                bundle_name = f"{plugin_id}.zip"
                manifest = {
                    "schemaVersion": 1,
                    "id": plugin_id,
                    "name": f"Sample {idx}",
                    "version": "1.0.0",
                    "pluginId": 20000 + idx,
                    "port": 19000 + idx,
                    "paths": {
                        "releaseRoot": f"/data/plugin/{plugin_id}",
                        "uiKey": plugin_id,
                        "iconName": f"{plugin_id}.icon",
                    },
                    "service": f"xmhub-{plugin_id}.service",
                    "nginx": f"xmhub-{plugin_id}.conf",
                    "healthPath": "/healthz",
                    "entry": {"type": "unix-http"},
                    "extension": {
                        "author": "Test Author",
                        "source": f"https://example.com/{plugin_id}",
                        "license": "MIT",
                        "minHubVersion": "1.6.0",
                        "architecture": "any",
                    },
                    "registry": {"frontend": {"desc": "Test extension"}, "info": {}},
                }
                with zipfile.ZipFile(catalog / bundle_name, "w") as zf:
                    zf.writestr("manifest.json", json.dumps(manifest))
                packages.append({"id": plugin_id, "version": "1.0.0", "bundle": bundle_name})

            metadata = {
                "catalog_dir": catalog,
                "expected_fp": "fixture",
                "recorded_sums": {},
                "packages": packages,
            }
            lock = threading.Lock()
            barrier = threading.Barrier(2, timeout=5)
            seen_stages: list[Path] = []
            peer_stage_alive_during_work = False

            def fake_smoke(stage: Path, bundle_name: str, repo_root: Path | None, *, entry: str = "server.py") -> None:
                nonlocal peer_stage_alive_during_work
                with lock:
                    seen_stages.append(stage)
                barrier.wait()
                if bundle_name == "alphaapp.zip":
                    raise VerificationError("synthetic smoke failure in alphaapp.zip")
                time.sleep(0.05)
                peer_stage_alive_during_work = stage.is_dir()

            with (
                patch("scripts.verify_release.verify_catalog_integrity", return_value=metadata),
                patch("scripts.verify_release._smoke_verify_vendored_runtime", side_effect=fake_smoke),
            ):
                with self.assertRaisesRegex(VerificationError, "synthetic smoke failure in alphaapp.zip"):
                    verify_release_catalog(catalog, repo_root=None)

            self.assertEqual(len(seen_stages), 2)
            self.assertTrue(peer_stage_alive_during_work)
            for stage in seen_stages:
                self.assertFalse(stage.exists(), f"temporary stage directory was not cleaned up: {stage}")
