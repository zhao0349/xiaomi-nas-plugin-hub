"""Comprehensive unit and live TLS E2E tests for the Windows PC Backup companion."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import multiprocessing
import os
import secrets
import sqlite3
import socket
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

REPO_ROOT = Path(__file__).resolve().parents[1]


def _config_writer_process(data_dir, operation, value, started, completed, release=None) -> None:
    from companion.pcbackup import config as config_mod

    ctrl = CompanionController(data_dir=data_dir)
    try:
        if operation == "authorize":
            real_write = config_mod.atomic_write_bytes

            def pause_before_write(*args, **kwargs):
                started.set()
                if not release.wait(20):
                    raise RuntimeError("Timed out waiting for configuration write test")
                return real_write(*args, **kwargs)

            with mock.patch.object(config_mod, "atomic_write_bytes", side_effect=pause_before_write):
                ctrl.authorize_directory(value)
        elif operation == "pair":
            real_save = ctrl.secrets_store.save_token

            def pause_after_save(**kwargs):
                real_save(**kwargs)
                started.set()
                if not release.wait(20):
                    raise RuntimeError("Timed out waiting for credential write test")

            with mock.patch.object(ctrl.secrets_store, "save_token", side_effect=pause_after_save), \
                    mock.patch.object(PinnedNasClient, "exchange_pairing", return_value={
                        "deviceId": "synthetic-device", "deviceToken": "synthetic-token-only-for-test",
                    }), mock.patch.object(ctrl, "refresh_from_nas"):
                ctrl.pair_with_bundle(value)
        else:
            started.set()
            if operation == "unpair":
                ctrl.unpair()
            else:
                ctrl.revoke_directory(value)
                ctrl.set_local_paused("pc-job-1", True)
        completed.set()
    finally:
        ctrl.close()


class ConfigWriteConcurrencyTest(unittest.TestCase):
    def _assert_serialized_writes(self, data_dir, first_op, first_value, second_op, second_value):
        ctx = multiprocessing.get_context("spawn")
        writing, first_done, second_started, second_done, release = (ctx.Event() for _ in range(5))
        a = ctx.Process(target=_config_writer_process,
                        args=(data_dir, first_op, first_value, writing, first_done, release))
        b = ctx.Process(target=_config_writer_process,
                        args=(data_dir, second_op, second_value, second_started, second_done))
        a.start()
        try:
            self.assertTrue(writing.wait(15))
            b.start()
            self.assertTrue(second_started.wait(15))
            self.assertFalse(second_done.wait(2), "A concurrent writer bypassed the configuration transaction")
            release.set()
            self.assertTrue(first_done.wait(15))
            self.assertTrue(second_done.wait(15))
        finally:
            release.set()
            for worker in (a, b):
                if worker.pid is not None:
                    worker.join(15)
                    if worker.is_alive():
                        worker.terminate()
                        worker.join(5)
            self.assertEqual(a.exitcode, 0)
            if b.pid is not None:
                self.assertEqual(b.exitcode, 0)

    def test_edit_preserves_unreadable_or_malformed_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            store = CompanionConfigStore(path)
            with store.edit() as cfg:
                cfg.deviceId = "paired-fixture"
            store.authorize_directory(tmp)
            paired = path.read_bytes()
            with mock.patch.object(Path, "read_text", side_effect=PermissionError("busy")), self.assertRaises(PermissionError):
                with store.edit() as cfg:
                    cfg.globalLocalPaused = True
            self.assertEqual(path.read_bytes(), paired)
            self.assertEqual(store.config.deviceId, "paired-fixture")
            self.assertEqual(len(store.config.authorizedSources), 1)
            for invalid in (b'{"deviceId":', b"[]", b'{"authorizedSources": "bad"}'):
                with self.subTest(invalid=invalid):
                    path.write_bytes(invalid)
                    with self.assertRaises(ValueError), store.edit() as cfg:
                        cfg.globalLocalPaused = True
                    self.assertEqual(path.read_bytes(), invalid)

    def test_concurrent_pair_and_unpair_keep_credentials_consistent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            bundle = "XMHUB-PAIR-V1:" + base64.urlsafe_b64encode(json.dumps({
                "v": 1, "nasUrl": "https://example.invalid:18443", "certSha256": "a" * 64,
                "pairCode": "synthetic-pairing-example", "expiresAt": int(time.time()) + 60,
            }).encode("utf-8")).decode("ascii").rstrip("=")
            # Pause pairing after its local credential write. Unpair must
            # wait for the matching config write, not delete the credential
            # and then leave an already-paired configuration on disk.
            self._assert_serialized_writes(data_dir, "pair", bundle, "unpair", None)
            ctrl = CompanionController(data_dir=data_dir)
            try:
                self.assertEqual(ctrl.config_store.config.deviceId, "")
                self.assertIsNone(ctrl.secrets_store.load_token())
            finally:
                ctrl.close()

    def test_repair_and_unpair_publish_config_before_retiring_credential(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = "XMHUB-PAIR-V1:" + base64.urlsafe_b64encode(json.dumps({
                "v": 1, "nasUrl": "https://example.invalid:18443", "certSha256": "a" * 64,
                "pairCode": "synthetic-pairing-example", "expiresAt": int(time.time()) + 60,
            }).encode()).decode().rstrip("=")
            ctrl = CompanionController(data_dir=tmp)
            tokens = ["synthetic-old-device-token", "synthetic-new-device-token"]
            def pair(i):
                with mock.patch.object(PinnedNasClient, "exchange_pairing", return_value={
                    "deviceId": "same-test-device", "deviceToken": tokens[i],
                }), mock.patch.object(ctrl, "refresh_from_nas"):
                    ctrl.pair_with_bundle(bundle)
            try:
                pair(0)
                ctrl.secrets_store.pending.write_bytes(b"unfinished")
                with mock.patch("companion.pcbackup.config.atomic_write_bytes", side_effect=OSError("busy")):
                    with self.assertRaises(OSError):
                        pair(1)
                    with self.assertRaises(OSError):
                        ctrl.unpair()
                ctrl.close()
                ctrl = CompanionController(data_dir=tmp)
                self.assertEqual(ctrl._make_client().device_token, tokens[0])
                with mock.patch.object(ctrl.secrets_store, "promote_pending", side_effect=OSError("busy")):
                    pair(1)
                ctrl.close()
                ctrl = CompanionController(data_dir=tmp)
                self.assertEqual(ctrl._make_client().device_token, tokens[1])
                with mock.patch("companion.pcbackup.config.atomic_write_bytes", side_effect=OSError("busy")):
                    with self.assertRaises(OSError):
                        pair(0)
                self.assertEqual(ctrl._make_client().device_token, tokens[1])
                ctrl.unpair()
                self.assertFalse(ctrl.secrets_store.secrets_file.exists())
                self.assertFalse(ctrl.secrets_store.pending.exists())
            finally:
                ctrl.close()

    def test_staged_credential_is_rejected_by_release_scanner(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SecretsStore(Path(tmp) / "secrets.dpapi")
            archive = Path(tmp) / "fixture.zip"
            with zipfile.ZipFile(archive, "w") as zp:
                zp.writestr("app/" + store.pending.name, b"fixture")
            with self.assertRaisesRegex(CompanionVerificationError, "forbidden secret/server file"):
                _scan_companion_zip(archive, "gui", "cli")

    def test_config_lock_rejects_existing_reparse_but_can_be_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = CompanionConfigStore(Path(tmp) / "config.json")
            with store.edit():
                pass
            with mock.patch("companion.pcbackup.config.is_reparse_or_symlink", return_value=True):
                with self.assertRaises(LocalPathSecurityError), store.edit():
                    pass

    def test_changed_lock_identity_does_not_commit_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = CompanionConfigStore(Path(tmp) / "config.json")
            with store.edit() as cfg:
                cfg.deviceName = "unchanged"
            another = Path(tmp) / "another.lock"
            another.touch()
            with mock.patch("companion.pcbackup.config.os.fstat", return_value=another.stat()):
                with self.assertRaises(LocalPathSecurityError), store.edit() as cfg:
                    cfg.deviceName = "updated"
            self.assertEqual(CompanionConfigStore(store.config_file).config.deviceName, "unchanged")

    def test_unpair_reports_uncleared_slots_without_disclosing_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = CompanionController(data_dir=tmp)
            try:
                slots = ctrl.secrets_store
                slots.pending.write_text("pending fixture", encoding="utf-8")
                slots.secrets_file.write_text("current fixture", encoding="utf-8")
                real_unlink = Path.unlink
                def deny_current(path, *args, **kwargs):
                    if path == slots.secrets_file:
                        raise PermissionError("private-path-test-marker")
                    return real_unlink(path, *args, **kwargs)
                with mock.patch("companion.pcbackup.secrets_store.is_reparse_or_symlink",
                                side_effect=lambda path, *args: path == slots.pending), \
                        mock.patch.object(Path, "unlink", deny_current):
                    ctrl.unpair()
                self.assertTrue(slots.pending.exists())
                self.assertTrue(slots.secrets_file.exists())
                self.assertFalse(ctrl.config_store.config.deviceId)
                log = ctrl.paths.log_file.read_text(encoding="utf-8")
                self.assertIn("pending", log)
                self.assertIn("PermissionError", log)
                self.assertNotIn("private-path-test-marker", log)
            finally:
                ctrl.close()

    def test_sqlite_write_contention_preserves_hashes_and_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.sqlite3"
            db = CacheDB(path)
            lock = sqlite3.connect(path)
            try:
                row = ("source", "item", 1, 1, "fixture-hash", 1, "identity")
                db.upsert_hashes([row])
                db.record_run(run_id="original", job_id="job", started_at=1, finished_at=2, phase="done", summary={})
                db._conn.execute("PRAGMA busy_timeout=1")
                old_conn = db._conn
                lock.execute("BEGIN IMMEDIATE")
                with self.assertRaises(sqlite3.OperationalError):
                    db.upsert_hashes([row])
                self.assertIs(db._conn, old_conn)
                self.assertFalse(old_conn.in_transaction)
                lock.rollback()
                self.assertEqual(db.get_cached_hash(source_id="source", rel_path="item", size=1,
                                                   mtime_ns=1, identity="identity"), "fixture-hash")
                self.assertEqual(db.list_runs()[0]["runId"], "original")
                self.assertEqual(db.corrupt_recoveries, 0)
                self.assertFalse(list(path.parent.glob("*.corrupt.*")))
            finally:
                lock.close()
                db.close()

    def test_concurrent_authorization_and_revocation_preserve_latest_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "companion"
            old_dir, new_dir = root / "old", root / "new"
            old_dir.mkdir()
            new_dir.mkdir()
            ctrl = CompanionController(data_dir=data_dir)
            try:
                source_id = ctrl.authorize_directory(old_dir)["sourceId"]
            finally:
                ctrl.close()

            # Process A pauses at its real atomic-write call, after obtaining
            # its configuration snapshot. Process B must not write a conflicting
            # update until A commits; without the lock, A can restore B's
            # revoked authorization when it writes its older snapshot.
            self._assert_serialized_writes(data_dir, "authorize", new_dir, "revoke", source_id)

            ctrl = CompanionController(data_dir=data_dir)
            try:
                with self.assertRaises(LocalPathSecurityError) as caught:
                    ctrl.config_store.resolve_authorized_source(source_id)
                self.assertEqual(caught.exception.code, "SOURCE_REVOKED")
                cfg = ctrl.config_store.config
                self.assertTrue(any(s.rootPath == str(new_dir.resolve()) and not s.revoked
                                    for s in cfg.authorizedSources))
                self.assertIn("pc-job-1", cfg.localPausedJobs)
            finally:
                ctrl.close()


class PcBackupCompanionTest(unittest.TestCase):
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
        from shared.plugin_runtime.security import leaf_certificate_sha256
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

    def test_live_tls_e2e_sync_resume_modification_isolation_revocation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with start_live_tls_nas(work) as nas:
                auth = nas["admin_login"]()
                pair_doc = nas["admin_post"]("/api/companion/pairings", {"nasUrl": nas["hub_base"], "label": "Win11"}, auth)
                self.assertEqual(pair_doc["certSha256"], nas["cert_fp"])
                bundle = pair_doc["pairingBundle"]
                pair_code = parse_pairing_bundle(bundle)["pairCode"]

                src_a = work / "pc-source-a"
                (src_a / "sub dir").mkdir(parents=True)
                (src_a / "empty.txt").write_bytes(b"")
                big_a = secrets.token_bytes(25 * 1024 + 137)
                (src_a / "sub dir" / "video.bin").write_bytes(big_a)
                (src_a / ".gitignore").write_text("*.log\n", encoding="utf-8")
                (src_a / "temp.tmp").write_text("ignore", encoding="utf-8")
                (src_a / "keep_dot_del.del").write_text("del", encoding="utf-8")

                ctrl = CompanionController(data_dir=work / "comp-a", chunk_size_bytes=8192, batch_file_limit=5, retry_delays=(0.05,))
                try:
                    snap = ctrl.pair_with_bundle(bundle, device_name="PC-Alpha")
                    dev_a_id = snap["deviceId"]
                    raw_dev_token = ctrl.secrets_store.load_token(expected_device_id=dev_a_id) or ""
                    self.assertTrue(raw_dev_token)

                    # Replaying single-use bundle MUST fail
                    ctrl_replay = CompanionController(data_dir=work / "comp-replay")
                    try:
                        with self.assertRaises(NasApiError) as ctx_rep:
                            ctrl_replay.pair_with_bundle(bundle, device_name="Replay")
                        self.assertEqual(ctx_rep.exception.status, 401)
                    finally:
                        ctrl_replay.close()

                    auth_src = ctrl.authorize_directory(src_a, label="StudioA")
                    sid_a = auth_src["sourceId"]
                    ctrl.refresh_from_nas()

                    job = nas["admin_post"](
                        "/api/jobs",
                        {"deviceId": dev_a_id, "sourceId": sid_a, "nasTargetPath": "/nas/pool0/u10001/data/PcAlphaSync", "schedule": "6h"},
                        auth,
                    )["job"]
                    jid = job["id"]

                    # Log out admin web session completely; companion bearer sync MUST work independently
                    nas["admin_logout"](auth)

                    # A companion bearer can sync through LAN HTTPS only on its allowed routes.
                    with self.assertRaises(urllib.error.HTTPError) as denied:
                        nas["https_open"](urllib.request.Request(
                            nas["hub_base"] + "/apps/pcbackup/api/status",
                            headers={"Authorization": f"Bearer {raw_dev_token}"},
                        ), timeout=5)
                    self.assertEqual(denied.exception.code, 403)
                    denied.exception.close()
                    inst = nas["installer"]
                    status, _, _ = page_request(
                        {"USER": "u10001", "REQUEST_METHOD": "GET", "HTTP_AUTHORIZATION": f"Bearer {raw_dev_token}",
                         "REQUEST_URI": "/plugin/10001/pluginhub/apps/pcbackup/api/companion/jobs"},
                        io.BytesIO(), nas["access"], inst.state_dir, nas_root=inst.root, companion_auth_mode=True,
                    )
                    self.assertEqual(status, 403)

                    res1 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(len(res1), 1)
                    self.assertEqual(res1[0]["phase"], "completed_with_warnings")  # .del was skipped with explicit issue
                    nas_target = nas["pool_mount"] / "u10001" / "data" / "PcAlphaSync"
                    self.assertEqual((nas_target / "empty.txt").read_bytes(), b"")
                    self.assertEqual((nas_target / "sub dir" / "video.bin").read_bytes(), big_a)
                    self.assertEqual((nas_target / ".gitignore").read_text(encoding="utf-8"), "*.log\n")
                    self.assertFalse((nas_target / "temp.tmp").exists())
                    self.assertFalse((nas_target / "keep_dot_del.del").exists())

                    # Incremental 2nd run: all unchanged
                    res2 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res2[0]["summary"]["backedUp"], 0)
                    self.assertEqual(res2[0]["summary"]["unchanged"], 3)

                    # Non-destructive guarantee: delete locally on PC -> NAS backup stays intact!
                    (src_a / "empty.txt").unlink()
                    res3 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertIn(res3[0]["phase"], ("completed", "completed_with_warnings"))
                    self.assertTrue((nas_target / "empty.txt").is_file())

                    # Interrupted upload -> resume via GET /api/jobs/session (never re-uploading offset 0)
                    resumable_bytes = secrets.token_bytes(24 * 1024 + 55)
                    res_sha = hashlib.sha256(resumable_bytes).hexdigest()
                    (src_a / "resume.bin").write_bytes(resumable_bytes)
                    cl = ctrl._make_client()
                    pl = cl.plan_batch(job_id=jid, files=[{"relPath": "resume.bin", "size": len(resumable_bytes), "sha256": res_sha}], run_id="run-partial1")
                    cl.upload_chunk(job_id=jid, session_id=pl["sessionId"], rel_path="resume.bin", offset=0, chunk_bytes=resumable_bytes[:8192], file_sha256=res_sha)

                    seen_offsets: list[tuple[str, int]] = []
                    orig_up = nas["backend"].upload_chunk

                    def _spy_upload(*a: Any, **kw: Any) -> dict[str, Any]:
                        seen_offsets.append((str(kw.get("rel_path")), int(kw.get("offset", -1))))
                        return orig_up(*a, **kw)

                    with mock.patch.object(nas["backend"], "upload_chunk", side_effect=_spy_upload):
                        res4 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertIn(("resume.bin", 8192), seen_offsets)
                    self.assertNotIn(("resume.bin", 0), seen_offsets)
                    self.assertEqual((nas_target / "resume.bin").read_bytes(), resumable_bytes)
                    self.assertEqual(res4[0]["summary"]["backedUp"], 1)

                    # Mid-upload source modification guard (no cross-version splicing; sibling succeeds)
                    (src_a / "mutating.bin").write_bytes(b"A" * 20480)
                    (src_a / "sibling.bin").write_bytes(b"S" * 1024)
                    orig_client_up = PinnedNasClient.upload_chunk
                    mutated_once = [False]

                    def _mutate_after_first(self_c: PinnedNasClient, **kw: Any) -> dict[str, Any]:
                        out = orig_client_up(self_c, **kw)
                        if kw.get("rel_path") == "mutating.bin" and kw.get("offset") == 0 and not mutated_once[0]:
                            mutated_once[0] = True
                            (src_a / "mutating.bin").write_bytes(b"B" * 20480)
                        return out

                    with mock.patch.object(PinnedNasClient, "upload_chunk", _mutate_after_first):
                        res5 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertGreaterEqual(res5[0]["summary"]["failed"], 1)
                    self.assertEqual((nas_target / "sibling.bin").read_bytes(), b"S" * 1024)
                    self.assertFalse((nas_target / "mutating.bin").exists())
                    # Remove mutating file or settle next run cleanly
                    (src_a / "mutating.bin").unlink()

                    # Multi-batch test: 12 files across 3 batches (batch_file_limit=5) + 2 workers
                    for idx in range(12):
                        (src_a / f"batch_{idx:02d}.txt").write_text(f"batch-payload-{idx}", encoding="utf-8")
                    res6 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res6[0]["summary"]["backedUp"], 12)
                    self.assertTrue((nas_target / "batch_11.txt").is_file())

                    # Local pause rejects remote Hub Web trigger
                    auth2 = nas["admin_login"]()
                    nas["admin_post"]("/api/jobs/action", {"jobId": jid, "action": "trigger"}, auth2)
                    ctrl.set_local_paused(jid, True)
                    res_p = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res_p[0]["phase"], "paused")
                    ctrl.set_local_paused(jid, False)

                    # Cross-device isolation (Device B cannot access Device A's job)
                    pair_b = nas["admin_post"]("/api/companion/pairings", {"nasUrl": nas["hub_base"], "label": "WinB"}, auth2)
                    ctrl_b = CompanionController(data_dir=work / "comp-b")
                    try:
                        ctrl_b.pair_with_bundle(pair_b["pairingBundle"], device_name="PC-Beta")
                        with self.assertRaises(NasApiError) as ctx_b:
                            ctrl_b._make_client().get_resumable_session(jid)
                        self.assertEqual(ctx_b.exception.status, 403)
                    finally:
                        ctrl_b.close()

                    # A separate CLI process revokes the source during a real multi-chunk upload.
                    (src_a / "revoked.bin").write_bytes(b"R" * (3 * ctrl.chunk_size_bytes))
                    sent_offsets = []

                    def revoke_after_chunk(client: PinnedNasClient, **kwargs: Any) -> dict[str, Any]:
                        result = orig_client_up(client, **kwargs)
                        if kwargs["rel_path"] == "revoked.bin":
                            sent_offsets.append(kwargs["offset"])
                            if kwargs["offset"] == 0:
                                subprocess.run(
                                    [sys.executable, "-m", "companion.pcbackup", "--data-dir", str(work / "comp-a"),
                                     "revoke-dir", "--source-id", sid_a],
                                    check=True, capture_output=True, timeout=30,
                                )
                        return result

                    with mock.patch.object(PinnedNasClient, "upload_chunk", revoke_after_chunk):
                        interrupted = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(interrupted[0]["phase"], "failed")
                    self.assertEqual(sent_offsets, [0])
                    self.assertFalse((nas_target / "revoked.bin").exists())
                    res_rev_src = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res_rev_src[0]["phase"], "failed")
                    self.assertTrue((nas_target / "batch_00.txt").is_file())

                    # Revoking Device A on Hub rejects subsequent calls (401 DEVICE_REVOKED), NAS files preserved
                    nas["admin_post"]("/api/companion/devices/revoke", {"deviceId": dev_a_id}, auth2)
                    with self.assertRaises(NasApiError) as ctx_dev:
                        ctrl.refresh_from_nas()
                    self.assertEqual(ctx_dev.exception.error_code, "DEVICE_REVOKED")
                    self.assertTrue((nas_target / "resume.bin").read_bytes() == resumable_bytes)

                    # Secret redaction in companion.log
                    log_text = ctrl.paths.log_file.read_text(encoding="utf-8") if ctrl.paths.log_file.is_file() else ""
                    self.assertNotIn(raw_dev_token, log_text)
                    self.assertNotIn(pair_code, log_text)
                finally:
                    ctrl.close()

    def test_cli_local_directory_and_job_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cli_dir = Path(tmp) / "cli-comp"
            source = Path(tmp) / "cli-src"
            source.mkdir()

            def run(*args: str) -> dict[str, Any]:
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(companion_cli_main(["--data-dir", str(cli_dir), *args, "--json"]), 0)
                return json.loads(output.getvalue())

            run("authorize-dir", "--path", str(source))
            listed = run("list-dirs")["authorizedSources"]
            self.assertEqual([item["rootPath"] for item in listed], [str(source.resolve())])
            run("pause", "--job-id", "pc-job-1")
            self.assertEqual(run("status")["localPausedJobs"], ["pc-job-1"])
            run("resume", "--job-id", "pc-job-1")
            self.assertEqual(run("status")["localPausedJobs"], [])
            self.assertEqual(run("unpair")["connectionState"], "unpaired")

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

    def test_batch_partial_commit_avoids_reuploading_healthy_files(self) -> None:
        from companion.pcbackup import engine as companion_engine

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with start_live_tls_nas(work) as nas:
                auth = nas["admin_login"]()
                pair_doc = nas["admin_post"]("/api/companion/pairings", {"nasUrl": nas["hub_base"], "label": "PartialPC"}, auth)
                src = work / "pc-partial"
                src.mkdir(parents=True)
                healthy_one = secrets.token_bytes(20 * 1024)  # 3 chunks @ 8 KiB
                healthy_two = secrets.token_bytes(10 * 1024)  # 2 chunks @ 8 KiB
                locked_pst = secrets.token_bytes(12 * 1024)
                (src / "healthy_one.bin").write_bytes(healthy_one)
                (src / "healthy_two.bin").write_bytes(healthy_two)
                (src / "locked_pst.bin").write_bytes(locked_pst)

                ctrl = CompanionController(data_dir=work / "comp-partial", chunk_size_bytes=8192, batch_file_limit=10, retry_delays=(0.02,))
                try:
                    snap = ctrl.pair_with_bundle(pair_doc["pairingBundle"], device_name="WinPartial")
                    sid = ctrl.authorize_directory(src, label="Docs")["sourceId"]
                    ctrl.refresh_from_nas()
                    jid = nas["admin_post"](
                        "/api/jobs",
                        {"deviceId": snap["deviceId"], "sourceId": sid, "nasTargetPath": "/nas/pool0/u10001/data/PartialBatchSync", "schedule": "6h"},
                        auth,
                    )["job"]["id"]

                    upload_counts: dict[str, int] = {}
                    orig_client_up = PinnedNasClient.upload_chunk
                    orig_open = companion_engine.safe_open_regular_file

                    def _spy_upload(self_c: PinnedNasClient, **kw: Any) -> dict[str, Any]:
                        rel = str(kw.get("rel_path") or "")
                        upload_counts[rel] = upload_counts.get(rel, 0) + 1
                        return orig_client_up(self_c, **kw)

                    def _locked_open(root_dir: Path, target: Path) -> tuple[int, os.stat_result]:
                        if target.name == "locked_pst.bin":
                            raise PermissionError("模拟 Outlook/OneDrive 文件占用锁定")
                        return orig_open(root_dir, target)

                    with mock.patch.object(PinnedNasClient, "upload_chunk", _spy_upload):
                        with mock.patch.object(companion_engine, "safe_open_regular_file", _locked_open):
                            res1 = ctrl.run_sync_cycle(target_job_id=jid, force=True)

                    self.assertEqual(res1[0]["phase"], "completed_with_warnings")
                    self.assertEqual(res1[0]["summary"]["backedUp"], 2)
                    self.assertEqual(res1[0]["summary"]["failed"], 1)
                    # Healthy files MUST be uploaded exactly once (no offset-0 re-upload!)
                    self.assertEqual(upload_counts.get("healthy_one.bin"), 3)
                    self.assertEqual(upload_counts.get("healthy_two.bin"), 2)
                    self.assertEqual(upload_counts.get("locked_pst.bin", 0), 0)

                    nas_dir = nas["pool_mount"] / "u10001" / "data" / "PartialBatchSync"
                    self.assertEqual((nas_dir / "healthy_one.bin").read_bytes(), healthy_one)
                    self.assertEqual((nas_dir / "healthy_two.bin").read_bytes(), healthy_two)
                    self.assertFalse((nas_dir / "locked_pst.bin").exists())

                    # Second run after releasing the lock uploads ONLY locked_pst.bin
                    upload_counts.clear()
                    with mock.patch.object(PinnedNasClient, "upload_chunk", _spy_upload):
                        res2 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res2[0]["phase"], "completed")
                    self.assertEqual(res2[0]["summary"]["backedUp"], 1)
                    self.assertEqual(res2[0]["summary"]["unchanged"], 2)
                    self.assertEqual(upload_counts.get("healthy_one.bin", 0), 0)
                    self.assertEqual(upload_counts.get("healthy_two.bin", 0), 0)
                    self.assertEqual(upload_counts.get("locked_pst.bin"), 2)
                    self.assertEqual((nas_dir / "locked_pst.bin").read_bytes(), locked_pst)

                    # On restart after the interval, a new file is backed up without a manual trigger.
                    ctrl.close()
                    ctrl = CompanionController(data_dir=work / "comp-partial")
                    (src / "after-restart.txt").write_bytes(b"after restart")
                    with mock.patch.object(companion_engine, "time", wraps=time) as clock:
                        clock.time.return_value = time.time() + 6 * 3600 + 1
                        self.assertEqual(ctrl.run_sync_cycle()[0]["phase"], "completed")
                    self.assertEqual((nas_dir / "after-restart.txt").read_bytes(), b"after restart")
                finally:
                    ctrl.close()

    def test_nas_api_errors_report_failure_record_history_and_stop_retry_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with start_live_tls_nas(work) as nas:
                auth = nas["admin_login"]()
                pair_doc = nas["admin_post"]("/api/companion/pairings", {"nasUrl": nas["hub_base"], "label": "ErrPC"}, auth)
                src = work / "pc-err"
                src.mkdir(parents=True)
                (src / "conflict.txt").write_text("payload", encoding="utf-8")

                ctrl = CompanionController(
                    data_dir=work / "comp-err",
                    chunk_size_bytes=8192,
                    batch_file_limit=10,
                    retry_delays=(0.01,),
                )
                try:
                    snap = ctrl.pair_with_bundle(pair_doc["pairingBundle"], device_name="WinErr")
                    sid = ctrl.authorize_directory(src, label="Docs")["sourceId"]
                    ctrl.refresh_from_nas()
                    target_logical = "/nas/pool0/u10001/data/ErrSync"
                    jid = nas["admin_post"](
                        "/api/jobs",
                        {"deviceId": snap["deviceId"], "sourceId": sid, "nasTargetPath": target_logical, "schedule": "manual"},
                        auth,
                    )["job"]["id"]

                    # Initial successful sync establishes baseline run count = 1.
                    first = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(first[0]["phase"], "completed")
                    self.assertEqual(len(ctrl.cache_db.list_runs(job_id=jid, limit=20)), 1)

                    # 1) Permanent 4xx (PATH_TYPE_CONFLICT) on triggered job reports failed,
                    # rejects pendingCommand, records local history, and does not re-run on next poll.
                    nas_dir = nas["pool_mount"] / "u10001" / "data" / "ErrSync"
                    (nas_dir / "conflict.txt").unlink()
                    (nas_dir / "conflict.txt").mkdir()
                    (src / "conflict.txt").write_text("payload-updated", encoding="utf-8")

                    nas["admin_post"]("/api/jobs/action", {"jobId": jid, "action": "trigger"}, auth)
                    cycle1 = ctrl.run_sync_cycle(force=False)
                    self.assertEqual(len(cycle1), 1)
                    self.assertEqual(cycle1[0]["phase"], "failed")
                    self.assertEqual(cycle1[0]["errorCode"], "PATH_TYPE_CONFLICT")

                    nas_job = next(j for j in nas["backend"].list_jobs() if j["id"] == jid)
                    self.assertEqual(nas_job["status"], "failed")
                    self.assertEqual(nas_job["phase"], "failed")
                    self.assertEqual(nas_job["pendingCommand"]["status"], "rejected")
                    self.assertEqual(nas_job["reportSummary"]["failed"], 1)

                    runs = ctrl.cache_db.list_runs(job_id=jid, limit=20)
                    self.assertEqual(len(runs), 2)
                    failed_runs = [r for r in runs if r["phase"] == "failed"]
                    self.assertEqual(len(failed_runs), 1)
                    self.assertIn("PATH_TYPE_CONFLICT", failed_runs[0]["summary"]["issues"][0]["reason"])

                    # Next scheduled poll with force=False must NOT re-execute the rejected command.
                    cycle2 = ctrl.run_sync_cycle(force=False)
                    self.assertEqual(cycle2, [])

                    # Restore NAS path before testing 5xx and secondary report failure.
                    (nas_dir / "conflict.txt").rmdir()

                    # 2) Retry-exhausted 5xx reports failure and rejects pendingCommand.
                    nas["admin_post"]("/api/jobs/action", {"jobId": jid, "action": "trigger"}, auth)
                    with mock.patch.object(
                        PinnedNasClient,
                        "plan_batch",
                        side_effect=NasApiError(status=500, error_code="INTERNAL_ERROR", message="NAS 临时异常"),
                    ):
                        res_5xx = ctrl.run_sync_cycle(force=False)
                    self.assertEqual(len(res_5xx), 1)
                    self.assertEqual(res_5xx[0]["phase"], "failed")
                    self.assertEqual(res_5xx[0]["errorCode"], "INTERNAL_ERROR")
                    nas_job_5xx = next(j for j in nas["backend"].list_jobs() if j["id"] == jid)
                    self.assertEqual(nas_job_5xx["status"], "failed")
                    self.assertEqual(nas_job_5xx["pendingCommand"]["status"], "rejected")
                    self.assertEqual(len(ctrl.cache_db.list_runs(job_id=jid, limit=20)), 3)
                    self.assertEqual(ctrl.run_sync_cycle(force=False), [])

                    # 3) Secondary failure while reporting terminal error must not mask original error or skip cache_db.
                    orig_report = PinnedNasClient.report_job_state

                    def _fail_on_failed_report(self_c: PinnedNasClient, **kw: Any) -> dict[str, Any]:
                        if kw.get("phase") == "failed":
                            raise OSError("network dropped during error report")
                        return orig_report(self_c, **kw)

                    with mock.patch.object(
                        PinnedNasClient,
                        "plan_batch",
                        side_effect=NasApiError(status=507, error_code="INSUFFICIENT_STORAGE", message="磁盘空间不足"),
                    ):
                        with mock.patch.object(PinnedNasClient, "report_job_state", _fail_on_failed_report):
                            res_sec = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res_sec[0]["phase"], "failed")
                    self.assertEqual(res_sec[0]["errorCode"], "INSUFFICIENT_STORAGE")
                    self.assertEqual(len(ctrl.cache_db.list_runs(job_id=jid, limit=20)), 4)

                    # 4) JOB_PAUSED skips report_job_state(phase="failed") while recording locally.
                    report_phases: list[str] = []

                    def _spy_report(self_c: PinnedNasClient, **kw: Any) -> dict[str, Any]:
                        report_phases.append(str(kw.get("phase") or ""))
                        return orig_report(self_c, **kw)

                    with mock.patch.object(
                        PinnedNasClient,
                        "plan_batch",
                        side_effect=NasApiError(status=409, error_code="JOB_PAUSED", message="任务已在 NAS 暂停"),
                    ):
                        with mock.patch.object(PinnedNasClient, "report_job_state", _spy_report):
                            res_paused = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res_paused[0]["errorCode"], "JOB_PAUSED")
                    self.assertNotIn("failed", report_phases)
                    self.assertEqual(len(ctrl.cache_db.list_runs(job_id=jid, limit=20)), 5)

                    # 5) DEVICE_REVOKED (401) sets connection_state="revoked", records local failure, skips report_job_state.
                    report_phases.clear()
                    job_snap = next(j for j in nas["backend"].list_jobs() if j["id"] == jid)
                    with mock.patch.object(
                        PinnedNasClient,
                        "plan_batch",
                        side_effect=NasApiError(status=401, error_code="DEVICE_REVOKED", message="设备已吊销"),
                    ):
                        with mock.patch.object(PinnedNasClient, "report_job_state", _spy_report):
                            res_rev = ctrl.sync_single_job(job_snap)
                    self.assertEqual(res_rev["errorCode"], "DEVICE_REVOKED")
                    self.assertNotIn("failed", report_phases)
                    self.assertEqual(ctrl.get_snapshot()["connectionState"], "revoked")
                    self.assertEqual(len(ctrl.cache_db.list_runs(job_id=jid, limit=20)), 6)
                finally:
                    ctrl.close()

    def test_scanner_filters_matching_directories_and_relative_patterns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "project"
            (src_dir / "project.tmp").mkdir(parents=True)
            (src_dir / "node_modules" / "pkg").mkdir(parents=True)
            (src_dir / "cache").mkdir(parents=True)
            (src_dir / "nested" / "cache").mkdir(parents=True)
            (src_dir / "docs").mkdir(parents=True)
            (src_dir / "build").mkdir(parents=True)
            (src_dir / "sub" / "cache").mkdir(parents=True)
            (src_dir / "other" / "cache").mkdir(parents=True)
            (src_dir / "logs" / "cache").mkdir(parents=True)
            (src_dir / "logs" / "sub" / "cache").mkdir(parents=True)
            (src_dir / "logs" / "app.log").mkdir(parents=True)
            (src_dir / "ignored.del").mkdir(parents=True)

            (src_dir / "keep.txt").write_text("keep", encoding="utf-8")
            (src_dir / ".env.example").write_text("PORT=8080\n", encoding="utf-8")
            (src_dir / "scratch.tmp").write_text("temp", encoding="utf-8")
            # Legacy *.tmp rule must NOT skip project.tmp/ directory or its regular files
            (src_dir / "project.tmp" / "report.txt").write_text("important", encoding="utf-8")
            (src_dir / "project.tmp" / "temp.tmp").write_text("temp inside dir", encoding="utf-8")
            # Non-trailing-slash rule matches files only, not directories
            (src_dir / "node_modules" / "pkg" / "index.js").write_text("module.exports = {};\n", encoding="utf-8")
            (src_dir / "nested" / "node_modules").write_text("regular file named node_modules", encoding="utf-8")
            # Trailing-slash directory rules prune matching directories without affecting same-named files
            (src_dir / "cache" / "root.bin").write_bytes(b"cached")
            (src_dir / "nested" / "cache" / "deep.bin").write_bytes(b"cached")
            (src_dir / "docs" / "cache").write_text("regular file named cache", encoding="utf-8")
            (src_dir / "build" / "out.bin").write_bytes(b"artifact")
            (src_dir / "nested" / "build").write_text("regular file named build", encoding="utf-8")
            (src_dir / "sub" / "cache" / "skip.txt").write_text("skip", encoding="utf-8")
            (src_dir / "other" / "cache" / "keep.txt").write_text("keep", encoding="utf-8")
            (src_dir / "logs" / "cache" / "skip.bin").write_bytes(b"log-cache")
            (src_dir / "logs" / "sub" / "cache" / "keep.txt").write_text("keep", encoding="utf-8")
            (src_dir / "logs" / "debug.log").write_text("log", encoding="utf-8")
            (src_dir / "logs" / "summary.txt").write_text("summary", encoding="utf-8")
            # Non-trailing-slash relative file rule logs\*.log must NOT prune directory logs/app.log/
            (src_dir / "logs" / "app.log" / "keep.txt").write_text("keep", encoding="utf-8")
            (src_dir / "ignored.del" / "child.txt").write_text("ignored", encoding="utf-8")

            logs_src = root / "logs-depth"
            (logs_src / "logs" / "year").mkdir(parents=True)
            (logs_src / "logs" / "current.log").write_text("current", encoding="utf-8")
            (logs_src / "logs" / "year" / "historic.log").write_text("historic", encoding="utf-8")
            (logs_src / "logs" / "year" / "memo.txt").write_text("memo", encoding="utf-8")

            ctrl = CompanionController(data_dir=root / "comp")
            try:
                auth_src = ctrl.authorize_directory(src_dir, label="Project")
                src_obj = ctrl.config_store.resolve_authorized_source(auth_src["sourceId"])
                # Synthetic regression combining legacy default file rules + new trailing-slash directory rules
                legacy_patterns = list(ctrl.config_store.config.filterPatterns)
                patterns = [
                    *legacy_patterns,
                    "node_modules",
                    "cache/",
                    "logs/cache/",
                    "build/",
                    r"sub\cache\\",
                    r"logs\*.log",
                    "*.del/",
                    "/",
                ]
                res = scan_authorized_directory(src_obj, filter_patterns=patterns)

                # Relative-only directory rule (without global cache/) verifies logs/cache/ only prunes logs/cache
                res_rel_dir = scan_authorized_directory(src_obj, filter_patterns=[*legacy_patterns, "logs/cache/", "*.del/"])

                logs_auth = ctrl.authorize_directory(logs_src, label="LogsDepth")
                logs_obj = ctrl.config_store.resolve_authorized_source(logs_auth["sourceId"])
                res_rel_log = scan_authorized_directory(logs_obj, filter_patterns=["logs/*.log"])
                res_any_log = scan_authorized_directory(logs_obj, filter_patterns=["*.log"])
            finally:
                ctrl.close()

            rel_set = {f.rel_path for f in res.files}
            self.assertEqual(
                rel_set,
                {
                    "keep.txt",
                    ".env.example",
                    "project.tmp/report.txt",
                    "node_modules/pkg/index.js",
                    "docs/cache",
                    "nested/build",
                    "logs/summary.txt",
                    "logs/app.log/keep.txt",
                },
            )
            # Filtered: scratch.tmp, project.tmp/temp.tmp, nested/node_modules, cache/, nested/cache/,
            # build/, sub/cache/, other/cache/ (matched by cache/), logs/cache/, logs/sub/cache/ (matched by cache/),
            # logs/debug.log, ignored.del/
            self.assertEqual(res.filtered_count, 12)
            # Excluded ignored.del/ directory must not produce a skipped constraint issue
            self.assertEqual(res.skipped_count, 0)
            self.assertEqual(res.issues, [])

            # Relative directory rule logs/cache/ prunes logs/cache/ while keeping other/cache/ and logs/sub/cache/
            rel_dir_set = {f.rel_path for f in res_rel_dir.files}
            self.assertNotIn("logs/cache/skip.bin", rel_dir_set)
            self.assertIn("other/cache/keep.txt", rel_dir_set)
            self.assertIn("logs/sub/cache/keep.txt", rel_dir_set)
            self.assertIn("project.tmp/report.txt", rel_dir_set)
            self.assertNotIn("project.tmp/temp.tmp", rel_dir_set)

            # Per-segment matching: logs/*.log excludes only first-level logs/current.log;
            # *.log matches at any depth and excludes both logs/current.log and logs/year/historic.log.
            self.assertEqual(
                {f.rel_path for f in res_rel_log.files},
                {"logs/year/historic.log", "logs/year/memo.txt"},
            )
            self.assertEqual(res_rel_log.filtered_count, 1)
            self.assertEqual(
                {f.rel_path for f in res_any_log.files},
                {"logs/year/memo.txt"},
            )
            self.assertEqual(res_any_log.filtered_count, 2)

            # Windows case folding and backslash normalization in _matches_filter_pattern
            with mock.patch.object(scanner.os, "name", "nt"):
                self.assertFalse(
                    scanner._matches_filter_pattern(
                        "Project.TMP", ["*.tmp"], rel_posix="Project.TMP", is_dir=True
                    )
                )
                self.assertFalse(
                    scanner._matches_filter_pattern(
                        "Node_Modules", ["node_modules"], rel_posix="Node_Modules", is_dir=True
                    )
                )
                self.assertTrue(
                    scanner._matches_filter_pattern(
                        "Node_Modules", ["node_modules"], rel_posix="Node_Modules", is_dir=False
                    )
                )
                self.assertTrue(
                    scanner._matches_filter_pattern(
                        "Node_Modules", ["node_modules/"], rel_posix="Node_Modules", is_dir=True
                    )
                )
                self.assertFalse(
                    scanner._matches_filter_pattern(
                        "Node_Modules", ["node_modules/"], rel_posix="Node_Modules", is_dir=False
                    )
                )
                self.assertTrue(
                    scanner._matches_filter_pattern(
                        "Cache", [r"Sub\Cache\\"], rel_posix="sub/Cache", is_dir=True
                    )
                )
                self.assertFalse(
                    scanner._matches_filter_pattern(
                        "Cache", [r"Sub\Cache\\"], rel_posix="sub/Cache", is_dir=False
                    )
                )
                self.assertFalse(
                    scanner._matches_filter_pattern(
                        "Build", ["build/", "*.tmp"], rel_posix="Build", is_dir=False
                    )
                )
                self.assertTrue(
                    scanner._matches_filter_pattern(
                        "Build.TMP", ["build/", "*.tmp"], rel_posix="Build.TMP", is_dir=False
                    )
                )
                self.assertTrue(
                    scanner._matches_filter_pattern(
                        "Current.log", [r"Logs\*.LOG"], rel_posix="logs/Current.log", is_dir=False
                    )
                )
                self.assertFalse(
                    scanner._matches_filter_pattern(
                        "App.log", [r"Logs\*.LOG"], rel_posix="logs/App.log", is_dir=True
                    )
                )
                self.assertFalse(
                    scanner._matches_filter_pattern(
                        "Historic.log", [r"Logs\*.LOG"], rel_posix="logs/year/Historic.log", is_dir=False
                    )
                )

    def test_full_verify_propagates_to_nas_plan_and_repairs_corrupted_large_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with start_live_tls_nas(work) as nas:
                auth = nas["admin_login"]()
                pair_doc = nas["admin_post"](
                    "/api/companion/pairings",
                    {"nasUrl": nas["hub_base"], "label": "FullVerifyPC"},
                    auth,
                )
                src = work / "pc-full-verify"
                src.mkdir(parents=True)
                original_bytes = secrets.token_bytes(128 * 1024)
                (src / "archive.bin").write_bytes(original_bytes)

                ctrl = CompanionController(
                    data_dir=work / "comp-full-verify",
                    chunk_size_bytes=32 * 1024,
                    batch_file_limit=10,
                    retry_delays=(0.02,),
                )
                try:
                    snap = ctrl.pair_with_bundle(pair_doc["pairingBundle"], device_name="WinFullVerify")
                    sid = ctrl.authorize_directory(src, label="Archive")["sourceId"]
                    ctrl.refresh_from_nas()
                    jid = nas["admin_post"](
                        "/api/jobs",
                        {
                            "deviceId": snap["deviceId"],
                            "sourceId": sid,
                            "nasTargetPath": "/nas/pool0/u10001/data/FullVerifySync",
                            "schedule": "6h",
                        },
                        auth,
                    )["job"]["id"]

                    res_init = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res_init[0]["phase"], "completed")
                    self.assertEqual(res_init[0]["summary"]["backedUp"], 1)
                    nas_file = nas["pool_mount"] / "u10001" / "data" / "FullVerifySync" / "archive.bin"
                    self.assertEqual(nas_file.read_bytes(), original_bytes)

                    # Simulate silent bitrot on a >64 KiB NAS file with preserved [st_ino, st_mtime_ns, st_ctime_ns].
                    corrupted_bytes = bytes([b ^ 0xFF for b in original_bytes[:4096]]) + original_bytes[4096:]
                    with nas_file.open("r+b") as fh:
                        fh.write(corrupted_bytes)
                    aged_ns = time.time_ns() - 5_000_000_000
                    os.utime(nas_file, ns=(aged_ns, aged_ns))
                    st_after = os.lstat(nas_file)
                    nas["backend"]._manifests[jid]["archive.bin"]["nasStat"] = [
                        int(st_after.st_ino),
                        int(st_after.st_mtime_ns),
                        int(getattr(st_after, "st_ctime_ns", st_after.st_mtime_ns)),
                    ]

                    plan_calls: list[tuple[dict[str, Any], float | None]] = []
                    orig_req = PinnedNasClient._request_json

                    def _spy_request_json(
                        self_c: PinnedNasClient,
                        method: str,
                        subpath: str,
                        *,
                        payload: dict[str, Any] | None = None,
                        include_bearer: bool = True,
                        timeout: float | None = None,
                    ) -> dict[str, Any]:
                        if subpath == "/api/jobs/plan" and payload is not None:
                            plan_calls.append((dict(payload), timeout))
                        return orig_req(
                            self_c,
                            method,
                            subpath,
                            payload=payload,
                            include_bearer=include_bearer,
                            timeout=timeout,
                        )

                    with mock.patch.object(PinnedNasClient, "_request_json", _spy_request_json):
                        res_normal = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res_normal[0]["phase"], "completed")
                    self.assertEqual(res_normal[0]["summary"]["backedUp"], 0)
                    self.assertEqual(res_normal[0]["summary"]["unchanged"], 1)
                    self.assertEqual(len(plan_calls), 1)
                    self.assertNotIn("fullVerify", plan_calls[0][0])
                    self.assertEqual(plan_calls[0][1], 60.0)
                    self.assertEqual(nas_file.read_bytes(), corrupted_bytes)

                    plan_calls.clear()
                    with mock.patch.object(PinnedNasClient, "_request_json", _spy_request_json):
                        res_full = ctrl.run_sync_cycle(target_job_id=jid, full_verify=True, force=True)
                    self.assertEqual(res_full[0]["phase"], "completed")
                    self.assertEqual(res_full[0]["summary"]["backedUp"], 1)
                    self.assertEqual(res_full[0]["summary"]["unchanged"], 0)
                    self.assertEqual(res_full[0]["summary"]["failed"], 0)
                    self.assertEqual(len(plan_calls), 1)
                    self.assertIs(plan_calls[0][0].get("fullVerify"), True)
                    self.assertGreater(plan_calls[0][1] or 0.0, 60.0)
                    self.assertEqual(nas_file.read_bytes(), original_bytes)
                finally:
                    ctrl.close()

    def test_full_verify_old_backend_unexpected_fields_fails_with_upgrade_hint(self) -> None:
        """Old NAS backends reject fullVerify with 400 UNEXPECTED_FIELDS; fail explicitly without silent downgrade."""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with start_live_tls_nas(work) as nas:
                auth = nas["admin_login"]()
                pair_doc = nas["admin_post"](
                    "/api/companion/pairings",
                    {"nasUrl": nas["hub_base"], "label": "OldBackendPC"},
                    auth,
                )
                src = work / "pc-old-backend"
                src.mkdir(parents=True)
                (src / "doc.txt").write_bytes(b"hello-world")

                ctrl = CompanionController(
                    data_dir=work / "comp-old-backend",
                    chunk_size_bytes=32 * 1024,
                    batch_file_limit=10,
                    retry_delays=(0.01,),
                )
                try:
                    snap = ctrl.pair_with_bundle(pair_doc["pairingBundle"], device_name="WinOldBackend")
                    sid = ctrl.authorize_directory(src, label="Docs")["sourceId"]
                    ctrl.refresh_from_nas()
                    jid = nas["admin_post"](
                        "/api/jobs",
                        {
                            "deviceId": snap["deviceId"],
                            "sourceId": sid,
                            "nasTargetPath": "/nas/pool0/u10001/data/OldBackendSync",
                            "schedule": "6h",
                        },
                        auth,
                    )["job"]["id"]

                    plan_payloads: list[dict[str, Any]] = []
                    orig_req = PinnedNasClient._request_json

                    def _old_backend_request_json(
                        self_c: PinnedNasClient,
                        method: str,
                        subpath: str,
                        *,
                        payload: dict[str, Any] | None = None,
                        include_bearer: bool = True,
                        timeout: float | None = None,
                    ) -> dict[str, Any]:
                        if subpath == "/api/jobs/plan" and payload is not None:
                            plan_payloads.append(dict(payload))
                            if "fullVerify" in payload:
                                raise NasApiError(
                                    status=400,
                                    error_code="UNEXPECTED_FIELDS",
                                    message="请求包含未授权字段: fullVerify",
                                )
                        return orig_req(
                            self_c,
                            method,
                            subpath,
                            payload=payload,
                            include_bearer=include_bearer,
                            timeout=timeout,
                        )

                    with mock.patch.object(PinnedNasClient, "_request_json", _old_backend_request_json):
                        res_full = ctrl.run_sync_cycle(target_job_id=jid, full_verify=True, force=True)
                    self.assertEqual(len(res_full), 1)
                    self.assertEqual(res_full[0]["phase"], "failed")
                    self.assertEqual(res_full[0]["errorCode"], "UNEXPECTED_FIELDS")
                    self.assertIn("升级", res_full[0]["error"])
                    self.assertIn("fullVerify", res_full[0]["error"])
                    # Must not silently downgrade and retry without fullVerify.
                    self.assertEqual(len(plan_payloads), 1)
                    self.assertIs(plan_payloads[0].get("fullVerify"), True)

                    # Normal sync remains backward-compatible with older backends (omits fullVerify).
                    plan_payloads.clear()
                    with mock.patch.object(PinnedNasClient, "_request_json", _old_backend_request_json):
                        res_normal = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res_normal[0]["phase"], "completed")
                    self.assertEqual(len(plan_payloads), 1)
                    self.assertNotIn("fullVerify", plan_payloads[0])
                finally:
                    ctrl.close()


if __name__ == "__main__":
    unittest.main()
