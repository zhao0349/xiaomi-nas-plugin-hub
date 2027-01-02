"""Windows PC Backup companion DPAPI, atomic config, TLS pinning, secrets store, cache, and package signing tests."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import multiprocessing
import os
import secrets
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

from companion.pcbackup import scanner
from companion.pcbackup.cache_db import CacheDB
from companion.pcbackup.cli import main as companion_cli_main
from companion.pcbackup.config import CompanionConfigStore, PairingBundleError, parse_pairing_bundle
from companion.pcbackup.engine import CompanionController
from companion.pcbackup.gui_entry import main as companion_gui_main
from companion.pcbackup.paths import LocalPathSecurityError
from companion.pcbackup.scanner import scan_authorized_directory
from companion.pcbackup.secrets_store import SecretsStore
from companion.pcbackup.single_instance import SingleInstanceGuard
from companion.pcbackup.tls_client import (
    NasApiError,
    PinnedNasClient,
    RedirectDisallowedError,
    TlsPinMismatchError,
)
from hub.native_entry import page_request
from hub.server import create_lan_ssl_context, ensure_lan_tls_certificate
from scripts.build_pcbackup_companion import package_and_sign_companion_dir
from scripts.verify_pcbackup_companion import CompanionVerificationError, _scan_companion_zip, verify_companion_release
from tests._pcbackup_tls import observe_single_tls_peer, start_live_tls_nas

REPO_ROOT = Path(__file__).resolve().parents[2]


class PcBackupCompanionSecurityCacheTest(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows-native DPAPI test")
    def test_dpapi_refuses_ui_and_reports_native_error_for_invalid_fixture(self):
        from companion.pcbackup import secrets_store
        self.assertEqual(secrets_store._DPAPI_USER_SCOPE_FLAGS, 1)
        self.assertEqual(secrets_store.dpapi_unprotect_bytes(secrets_store.dpapi_protect_bytes(b"fixture")), b"fixture")
        with self.assertRaisesRegex(secrets_store.SecretsStoreError, r"CryptUnprotectData failed: err=[1-9][0-9]*"):
            secrets_store.dpapi_unprotect_bytes(b"not a DPAPI blob")

    def test_atomic_config_writes_use_distinct_exclusive_temporary_files(self):
        from concurrent.futures import ThreadPoolExecutor
        from companion.pcbackup.paths import atomic_write_bytes
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.json"
            inputs=[bytes([65+i])*10000 for i in range(8)]
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(lambda data:atomic_write_bytes(path,data),inputs))
            self.assertIn(path.read_bytes(),inputs)
            self.assertEqual(list(path.parent.glob(".state.json.*.tmp")),[])

    def test_atomic_config_write_retries_only_windows_sharing_errors(self) -> None:
        from companion.pcbackup import paths

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            original = b"previous contents"
            replacement = b"new contents"
            real_replace = os.replace
            for winerror in (5, 32):
                with self.subTest(transient=winerror):
                    path.write_bytes(original)
                    denied = PermissionError("simulated Windows sharing conflict")
                    denied.winerror = winerror
                    attempts = []

                    def replace(src, dst):
                        attempts.append(src)
                        self.assertEqual(path.read_bytes(), original)
                        self.assertEqual(Path(src).read_bytes(), replacement)
                        if len(attempts) == 1:
                            raise denied
                        real_replace(src, dst)

                    with mock.patch.object(paths.os, "replace", side_effect=replace), mock.patch.object(paths.time, "sleep"):
                        paths.atomic_write_bytes(path, replacement)
                    self.assertEqual(len(attempts), 2)
                    self.assertEqual(attempts[0], attempts[1])
                    self.assertEqual(path.read_bytes(), replacement)
                    self.assertEqual(list(path.parent.glob(".state.json.*.tmp")), [])

            path.write_bytes(original)
            for winerror, expected_attempts in ((5, 6), (32, 6), (None, 1)):
                with self.subTest(persistent=winerror):
                    denied = PermissionError("simulated persistent failure")
                    if winerror is not None:
                        denied.winerror = winerror
                    with mock.patch.object(paths.os, "replace", side_effect=denied) as replace, mock.patch.object(paths.time, "sleep"):
                        with self.assertRaises(PermissionError):
                            paths.atomic_write_bytes(path, replacement)
                    self.assertEqual(replace.call_count, expected_attempts)
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(list(path.parent.glob(".state.json.*.tmp")), [])

    def test_certificate_leaf_fingerprint_matches_comment_and_chain(self):
        from hub.security import leaf_certificate_sha256
        from hub.native_entry import _read_lan_tls_cert_sha256
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            cert=root/"cert.pem"; key=root/"key.pem"
            ensure_lan_tls_certificate(cert,key,extra_sans=["IP:127.0.0.1"])
            pem=cert.read_text()
            expected=leaf_certificate_sha256(pem)
            cert.write_text("# normal PEM comment\n"+pem+pem)
            self.assertEqual(_read_lan_tls_cert_sha256(cert_path=cert),expected)

    def test_cache_replacement_with_preserved_timestamp_misses(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            source=root/"data"; source.mkdir()
            path=source/"a.txt"; path.write_bytes(b"one")
            old_time=time.time_ns()-5_000_000_000
            os.utime(path,ns=(old_time,old_time))
            # SQLite must release its handles before the temporary directory is removed.
            with contextlib.closing(CacheDB(root/"cache.sqlite3")) as cache:
                src=SimpleNamespace(rootPath=str(source),sourceId="fixture")
                first=scan_authorized_directory(src,cache_db=cache)
                replacement=source/"replacement";replacement.write_bytes(b"two")
                os.utime(replacement,ns=(old_time,old_time))
                replacement.replace(path)
                second=scan_authorized_directory(src,cache_db=cache)
                self.assertEqual(first.files[0].sha256,hashlib.sha256(b"one").hexdigest())
                self.assertEqual(second.files[0].sha256,hashlib.sha256(b"two").hexdigest())

    def test_cached_hash_after_in_place_rewrite_with_restored_mtime(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            path = data / "fixture"
            path.write_bytes(b"one")
            stamp = time.time_ns() - 5_000_000_000
            os.utime(path, ns=(stamp, stamp))
            before = path.stat()
            source = SimpleNamespace(rootPath=str(data), sourceId="fixture")
            with contextlib.closing(CacheDB(root / "cache.db")) as cache:
                def scan():
                    return scan_authorized_directory(source, cache_db=cache).files[0].sha256

                with mock.patch.object(scanner, "_hash_open_fd", wraps=scanner._hash_open_fd) as read:
                    self.assertEqual(scan(), hashlib.sha256(b"one").hexdigest())
                    self.assertEqual(scan(), hashlib.sha256(b"one").hexdigest())
                    self.assertEqual(read.call_count, 1, "unchanged file should hit the cache")
                    # Keep this file object, its size and its last-write timestamp.
                    time.sleep(0.03)
                    with path.open("r+b") as out:
                        out.write(b"two")
                    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                    after = path.stat()
                    self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))
                    self.assertEqual(scan(), hashlib.sha256(b"two").hexdigest())
                    self.assertEqual(read.call_count, 2)
                    # A filesystem without a change token must rehash, even
                    # when a matching path/size/mtime row is already present.
                    with mock.patch.object(scanner, "_file_identity", return_value=None):
                        self.assertEqual(scan(), hashlib.sha256(b"two").hexdigest())
                    self.assertEqual(read.call_count, 3)

    def test_web_link_can_only_open_the_gui(self) -> None:
        with mock.patch("companion.pcbackup.gui_entry.companion_main", return_value=0) as run:
            for args in (["xmhub-pcbackup://pair"], ["xmhub-pcbackup://open?folder=test"],
                         ["xmhub-pcbackup://open", "sync"], []):
                self.assertEqual(companion_gui_main(["--open-uri", *args]), 2)
            run.assert_not_called()
            self.assertEqual(companion_gui_main(["--open-uri", "xmhub-pcbackup://open/"]), 0)
            run.assert_called_once_with(["gui"])

    def test_pairing_bundle_validation_and_strict_tls_pin_zero_byte_leak(self) -> None:
        valid_b64 = (
            base64.urlsafe_b64encode(
                json.dumps(
                    {
                        "v": 1,
                        "nasUrl": "https://192.168.31.10:18443/",
                        "certSha256": "A" * 64,
                        "pairCode": "pair-secret-0123456789abcdef",
                        "expiresAt": 1900000000,
                    }
                ).encode("utf-8")
            )
            .decode("ascii")
            .rstrip("=")
        )
        parsed = parse_pairing_bundle(f"XMHUB-PAIR-V1:{valid_b64}")
        self.assertEqual(parsed["nasUrl"], "https://192.168.31.10:18443")
        self.assertEqual(parsed["certSha256"], "a" * 64)

        for bad in (
            "",
            "BADPREFIX:abc",
            "XMHUB-PAIR-V1:not_valid_base64!!!",
            f"XMHUB-PAIR-V1:{base64.urlsafe_b64encode(json.dumps({'v': 1, 'nasUrl': 'http://127.0.0.1:18443', 'certSha256': 'a'*64, 'pairCode': '0123456789abcdef', 'expiresAt': 10}).encode()).decode()}",
            f"XMHUB-PAIR-V1:{base64.urlsafe_b64encode(json.dumps({'v': 1, 'nasUrl': 'https://127.0.0.1:18443', 'certSha256': 'short', 'pairCode': '0123456789abcdef', 'expiresAt': 10}).encode()).decode()}",
        ):
            with self.assertRaises(PairingBundleError):
                parse_pairing_bundle(bad)

        # Raw rogue TLS server recording decrypted bytes BEFORE closing
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cert_path, key_path = root / "mitm-cert.pem", root / "mitm-key.pem"
            ensure_lan_tls_certificate(cert_path, key_path, extra_sans=["IP:127.0.0.1"])
            srv_ctx = create_lan_ssl_context(cert_path, key_path)
            with observe_single_tls_peer(srv_ctx) as peer:
                client = PinnedNasClient(
                    nas_url=f"https://127.0.0.1:{peer['port']}",
                    cert_sha256="f" * 64,  # intentionally different from mitm cert!
                    device_token="super-secret-bearer-token-never-leak",
                )
                with self.assertRaises(TlsPinMismatchError):
                    client.get_jobs()
                self.assertTrue(peer["handshake"].wait(5), peer["errors"])
                self.assertTrue(peer["closed"].wait(5), peer["errors"])
                self.assertEqual(peer["errors"], [])
                self.assertEqual(bytes(peer["received"]), b"")

            # Redirect rejection (HTTP 302) using matching pin
            real_fp = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="utf-8"))).hexdigest()
            r_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            r_sock.bind(("127.0.0.1", 0))
            r_sock.listen(4)
            r_port = r_sock.getsockname()[1]

            def _serve_302() -> None:
                try:
                    c, _ = r_sock.accept()
                    with srv_ctx.wrap_socket(c, server_side=True) as tc:
                        tc.recv(4096)
                        tc.sendall(b"HTTP/1.1 302 Found\r\nLocation: https://evil.example/\r\nContent-Length: 0\r\n\r\n")
                except Exception:
                    pass

            tr = threading.Thread(target=_serve_302, daemon=True)
            tr.start()
            try:
                r_client = PinnedNasClient(
                    nas_url=f"https://127.0.0.1:{r_port}",
                    cert_sha256=real_fp,
                    device_token="tok-1234567890abcdef",
                )
                with self.assertRaises(RedirectDisallowedError):
                    r_client.get_jobs()
            finally:
                r_sock.close()
                tr.join(timeout=2.0)

    def test_secrets_store_path_safety_scanner_and_sqlite_cache_self_heal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # SecretsStore
            s_file = root / "data" / "secrets.dpapi"
            st = SecretsStore(s_file)
            tok = "tok-companion-secret-abcdef123456"
            st.save_token(device_id="pc-001", device_token=tok)
            if os.name == "nt":
                self.assertNotIn(tok.encode("utf-8"), s_file.read_bytes())
            else:
                self.assertEqual(os.stat(s_file).st_mode & 0o777, 0o600)
            self.assertEqual(st.load_token(expected_device_id="pc-001"), tok)
            self.assertIsNone(st.load_token(expected_device_id="pc-other"))
            st.clear_token()
            self.assertIsNone(st.load_token())

            # Path safety & scanner rules
            ctrl = CompanionController(data_dir=root / "comp")
            with self.assertRaises(LocalPathSecurityError):
                ctrl.authorize_directory("relative/folder")
            with self.assertRaises(LocalPathSecurityError):
                ctrl.authorize_directory(root / "nonexistent-dir")

            src_dir = root / "my-docs"
            src_dir.mkdir()
            (src_dir / "keep.txt").write_text("hello", encoding="utf-8")
            (src_dir / ".env.example").write_text("PORT=8080\n", encoding="utf-8")
            (src_dir / "scratch.tmp").write_text("temp", encoding="utf-8")
            (src_dir / "deleted-from-upstream.del").write_text("important user file", encoding="utf-8")
            recycle = src_dir / "$RECYCLE.BIN"
            recycle.mkdir()
            (recycle / "ignored.txt").write_text("bin", encoding="utf-8")

            outside = root / "outside-secret.txt"
            outside.write_text("TOP_SECRET", encoding="utf-8")
            symlink_created = False
            try:
                os.symlink(outside, src_dir / "escape_link.txt")
                symlink_created = True
            except OSError:
                symlink_created = False

            junction_created = False
            if os.name == "nt":
                out_dir = root / "outside-dir"
                out_dir.mkdir()
                (out_dir / "j.txt").write_text("junction", encoding="utf-8")
                res_j = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(src_dir / "out_junction"), str(out_dir)],
                    capture_output=True,
                    check=False,
                )
                junction_created = res_j.returncode == 0

            auth_src = ctrl.authorize_directory(src_dir, label="MyDocs")
            src_obj = ctrl.config_store.resolve_authorized_source(auth_src["sourceId"])

            # Make mtime old enough for cache to populate & reuse
            old_ts = time.time() - 5
            for p in (src_dir / "keep.txt", src_dir / ".env.example"):
                os.utime(p, (old_ts, old_ts))

            scan1 = scan_authorized_directory(
                src_obj,
                cache_db=ctrl.cache_db,
                filter_patterns=ctrl.config_store.config.filterPatterns,
            )
            rel_set = {f.rel_path for f in scan1.files}
            self.assertIn("keep.txt", rel_set)
            self.assertIn(".env.example", rel_set)  # hidden dotfiles preserved by default
            self.assertNotIn("scratch.tmp", rel_set)
            self.assertNotIn("deleted-from-upstream.del", rel_set)
            self.assertNotIn("escape_link.txt", rel_set)
            self.assertNotIn("out_junction/j.txt", rel_set)
            self.assertGreaterEqual(scan1.filtered_count, 2)  # .tmp + $RECYCLE.BIN
            del_issue = next((i for i in scan1.issues if i.path == "deleted-from-upstream.del"), None)
            self.assertIsNotNone(del_issue)
            self.assertEqual(del_issue.kind, "skipped")  # type: ignore[union-attr]
            if symlink_created or junction_created:
                self.assertTrue(any(i.kind == "skipped" and "链接" in i.reason for i in scan1.issues))

            # SQLite cache hit vs full_verify
            with (src_dir / "keep.txt").open("rb") as kept:
                st = os.fstat(kept.fileno())
                self.assertIsNotNone(ctrl.cache_db.get_cached_hash(
                    source_id=src_obj.sourceId, rel_path="keep.txt", size=st.st_size,
                    mtime_ns=st.st_mtime_ns, identity=scanner._file_identity(st, kept.fileno()),
                ))
            # Corrupt SQLite cache file -> automatic quarantine & recovery
            ctrl.cache_db.close()
            ctrl.paths.cache_db.write_bytes(b"NOT A VALID SQLITE DB HEADER" * 16)
            reopened = CacheDB(ctrl.paths.cache_db)
            self.assertGreaterEqual(reopened.corrupt_recoveries, 1)
            self.assertTrue(list(ctrl.paths.state_dir.glob("cache.sqlite3.corrupt.*")))
            scan_full = scan_authorized_directory(
                src_obj,
                cache_db=reopened,
                filter_patterns=ctrl.config_store.config.filterPatterns,
                full_verify=True,
            )
            self.assertEqual({f.rel_path for f in scan_full.files}, rel_set)
            reopened.close()
            ctrl.close()

            # SingleInstanceGuard
            g1 = SingleInstanceGuard(root / "comp" / "singleton.lock")
            self.assertTrue(g1.acquire())
            g2 = SingleInstanceGuard(root / "comp" / "singleton.lock")
            self.assertFalse(g2.acquire())
            g1.release()
            self.assertTrue(g2.acquire())
            g2.release()

            from companion.pcbackup import single_instance
            with mock.patch.object(single_instance, "os") as platform_os, \
                    mock.patch.object(single_instance, "_get_kernel32") as native, \
                    mock.patch.object(single_instance.ctypes, "get_last_error", return_value=5, create=True):
                platform_os.name = "nt"
                native.return_value.CreateMutexW.return_value = None
                with self.assertRaises(OSError) as denied:
                    g1.acquire()
                self.assertEqual(denied.exception.errno, 5)
                self.assertFalse(g1.acquired)
                native.return_value.CreateEventW.assert_not_called()

    def test_companion_package_signing_and_verification_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            onedir = root / "dist" / "xiaomi-pcbackup-companion"
            internal = onedir / "_internal"
            internal.mkdir(parents=True)
            (onedir / "xiaomi-pcbackup-companion.exe").write_bytes(b"MZ-gui-stub")
            (onedir / "xiaomi-pcbackup-cli.exe").write_bytes(b"MZ-cli-stub")
            (internal / "companion_meta.json").write_text('{"ok": true}', encoding="utf-8")

            rel_dir = root / "release"
            s_key = root / "ci-ephemeral.pem"
            doc = package_and_sign_companion_dir(
                onedir_path=onedir,
                output_dir=rel_dir,
                signing_key=s_key,
                create_key=True,
                version="0.1.0",
                signing_mode="ci-ephemeral-test-key",
            )
            self.assertFalse(doc["authenticodeSigned"])
            res = verify_companion_release(release_dir=rel_dir, expected_public_key_sha256=doc["publicKeySha256"])
            self.assertTrue(res["ok"])

            # The legacy 4-file Release layout contains only the ZIP, manifest and detached signatures.
            verifying_key = rel_dir.joinpath("companion-public.pem").rename(root / "trusted.pub")
            (rel_dir / "companion-public.sha256").unlink()
            (rel_dir / "SHA256SUMS.txt").unlink()
            self.assertTrue(verify_companion_release(release_dir=rel_dir, public_key=verifying_key)["ok"])
            with self.assertRaises(CompanionVerificationError):
                verify_companion_release(release_dir=rel_dir)  # Project key rejects this temporary signer.

            # Orphaned manifest signature without manifest fails closed.
            (rel_dir / "companion-release.json").unlink()
            with self.assertRaises(CompanionVerificationError):
                verify_companion_release(release_dir=rel_dir, public_key=verifying_key)

            # New 2-file Release layout contains only the ZIP and its detached signature.
            (rel_dir / "companion-release.json.sig").unlink()
            minimal = verify_companion_release(release_dir=rel_dir, public_key=verifying_key)
            self.assertTrue(minimal["ok"])
            self.assertEqual((minimal["version"], minimal["arch"]), ("0.1.0", "win-x64"))
            with self.assertRaises(CompanionVerificationError):
                verify_companion_release(release_dir=rel_dir)  # Project key rejects this temporary signer.

            # Dangling symlink for legacy SHA256SUMS.txt must fail closed in 2-file mode.
            dangling = rel_dir / "SHA256SUMS.txt"
            try:
                os.symlink(root / "nonexistent-sums.txt", dangling)
            except OSError:
                pass
            else:
                try:
                    with self.assertRaises(CompanionVerificationError):
                        verify_companion_release(release_dir=rel_dir, public_key=verifying_key)
                finally:
                    dangling.unlink()

            # Tamper detection on ZIP
            zip_p = rel_dir / doc["artifact"]["filename"]
            zip_p.write_bytes(zip_p.read_bytes() + b"\x00")
            with self.assertRaises(CompanionVerificationError):
                verify_companion_release(release_dir=rel_dir, public_key=verifying_key)

    def test_companion_zip_scanner_rejects_xmhub_pcbackup_backend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_zip = Path(tmp) / "bad-companion.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("xiaomi-pcbackup-companion/xiaomi-pcbackup-companion.exe", b"gui")
                zf.writestr("xiaomi-pcbackup-companion/xiaomi-pcbackup-cli.exe", b"cli")
                zf.writestr("xiaomi-pcbackup-companion/_internal/xmhub_pcbackup/backend.py", b"server")
            with self.assertRaises(CompanionVerificationError):
                _scan_companion_zip(
                    bad_zip,
                    "xiaomi-pcbackup-companion/xiaomi-pcbackup-companion.exe",
                    "xiaomi-pcbackup-companion/xiaomi-pcbackup-cli.exe",
                )

if __name__ == "__main__":
    unittest.main()
