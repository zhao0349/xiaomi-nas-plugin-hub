"""Windows PC Backup companion config lock, credential retirement, and SQLite concurrency tests."""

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


if __name__ == "__main__":
    unittest.main()
