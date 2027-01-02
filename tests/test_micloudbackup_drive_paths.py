"""Tests for MiCloudBackup Drive path resolution, namespaces, collisions, and reservations."""

from __future__ import annotations

import contextlib
import email.message
import errno
import hashlib
import io
import json
import os
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from unittest import mock

try:
    from .micloudbackup_test_support import (
        BACKEND_DIR,
        DataPoolSandbox,
        REPO_ROOT,
        SecurityBoundaryError,
        _FakeMiCloudClient,
        _encrypt_record_key_be,
        _fast_sqlite_ledgers,
        _isolated_micloud_fixture,
        _make_fake_response,
        _setup_fast_sqlite_ledgers,
        audio_meta,
        auth,
        crypto_openssl,
        e2ee,
        exif,
        gallery,
        ledger,
        make_text_e2ee_payload,
        mcb_app,
        mipush,
        paths,
        recorder,
        service,
        xiaomi_auth,
        xmp,
    )
except ImportError:
    from micloudbackup_test_support import (
        BACKEND_DIR,
        DataPoolSandbox,
        REPO_ROOT,
        SecurityBoundaryError,
        _FakeMiCloudClient,
        _encrypt_record_key_be,
        _fast_sqlite_ledgers,
        _isolated_micloud_fixture,
        _make_fake_response,
        _setup_fast_sqlite_ledgers,
        audio_meta,
        auth,
        crypto_openssl,
        e2ee,
        exif,
        gallery,
        ledger,
        make_text_e2ee_payload,
        mcb_app,
        mipush,
        paths,
        recorder,
        service,
        xiaomi_auth,
        xmp,
    )


class MiCloudBackupDrivePathsTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        _setup_fast_sqlite_ledgers(self)

    def test_drive_api_tree_resolution_privacy_filter_and_zero_byte(self) -> None:
        import drive

        # Path sanitization rules
        self.assertEqual(paths.sanitize_drive_filename(".gitignore", "f1", is_root_child=True), ".gitignore")
        self.assertTrue(paths.sanitize_drive_segment("_history", "d1", is_root_child=True).startswith("_history_"))
        self.assertEqual(paths.sanitize_drive_segment("_history", "d1", is_root_child=False), "_history")
        self.assertTrue(paths.sanitize_drive_segment("CON", "d2", is_root_child=True).startswith("CON_"))
        for name in ("CON.txt", "LPT1.log", "COM¹.dat"):
            safe_dir = paths.sanitize_drive_segment(name, "d2", is_root_child=True)
            safe_file = paths.sanitize_drive_filename(name, "f2", is_root_child=True)
            self.assertNotEqual(safe_dir.split(".", 1)[0].casefold(), name.split(".", 1)[0].casefold())
            self.assertNotEqual(safe_file.split(".", 1)[0].casefold(), name.split(".", 1)[0].casefold())
        self.assertTrue(paths.sanitize_drive_filename(".xmhub-bad", "f2", is_root_child=True).startswith(".xmhub-bad_"))

        # Tree resolution & privacy/deleted/cycle filtering
        nodes = [
            {"id": "d_root", "parentId": "0", "type": "folder", "name": "工作", "status": "normal", "privacyStatus": "NORMAL"},
            {"id": "d_sub", "parentId": "d_root", "type": "folder", "name": "2026", "status": "normal", "privacyStatus": "NORMAL"},
            {"id": "d_priv", "parentId": "0", "type": "folder", "name": "私密", "status": "normal", "privacyStatus": "PRIVACY"},
            {"id": "d_del", "parentId": "0", "type": "folder", "name": "已删", "status": "deleted", "privacyStatus": "NORMAL"},
            {"id": "d_cyc_a", "parentId": "d_cyc_b", "type": "folder", "name": "A", "status": "normal", "privacyStatus": "NORMAL"},
            {"id": "d_cyc_b", "parentId": "d_cyc_a", "type": "folder", "name": "B", "status": "normal", "privacyStatus": "NORMAL"},
        ]
        folder_map = {n["id"]: n for n in nodes}
        segs, top = drive.resolve_drive_tree_rel_path(
            {"id": "f1", "parentId": "d_sub", "type": "file", "name": "报告.pdf", "status": "normal", "privacyStatus": "NORMAL"},
            folder_map,
        )
        self.assertEqual(segs, ("工作", "2026", "报告.pdf"))
        self.assertEqual(top, "d_root")
        self.assertEqual(
            drive.resolve_drive_tree_rel_path(
                {"id": "f_root", "parentId": "0", "type": "file", "name": "readme.txt", "status": "normal", "privacyStatus": "NORMAL"},
                folder_map,
            ),
            (("readme.txt",), ""),
        )
        for bad_node in (
            {"id": "f_p", "parentId": "d_priv", "type": "file", "name": "a.txt", "status": "normal", "privacyStatus": "NORMAL"},
            {"id": "f_p2", "parentId": "0", "type": "file", "name": "b.txt", "status": "normal", "privacyStatus": "PRIVACY"},
            {"id": "f_d", "parentId": "d_del", "type": "file", "name": "c.txt", "status": "normal", "privacyStatus": "NORMAL"},
            {"id": "f_o", "parentId": "missing", "type": "file", "name": "d.txt", "status": "normal", "privacyStatus": "NORMAL"},
            {"id": "f_c", "parentId": "d_cyc_a", "type": "file", "name": "e.txt", "status": "normal", "privacyStatus": "NORMAL"},
        ):
            self.assertEqual(drive.resolve_drive_tree_rel_path(bad_node, folder_map), (None, ""))

        # Root summary + zero-byte commit
        class _FakeClient:
            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if "/folders/children" in path:
                    return 200, {
                        "code": 0,
                        "data": {
                            "hasMore": False,
                            "records": [
                                {"id": "d1", "parentId": "0", "type": "folder", "name": "文档", "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1700000000000},
                                {"id": "d_priv", "parentId": "0", "type": "folder", "name": "隐藏", "status": "normal", "privacyStatus": "PRIVACY"},
                                {"id": "f_root", "parentId": "0", "type": "file", "name": "notes.txt", "status": "normal", "privacyStatus": "NORMAL"},
                            ],
                        },
                    }
                return 404, {"code": 404}

        summary = drive.list_drive_root_summary(_FakeClient())  # type: ignore[arg-type]
        self.assertEqual(len(summary["folders"]), 1)
        self.assertEqual(summary["folders"][0]["folderId"], "d1")
        self.assertEqual(summary["rootFileCount"], 1)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)
            dest = data_dir / "drv"
            res = drive.download_drive_file(
                _FakeClient(),  # type: ignore[arg-type]
                file_id="empty_1",
                expected_sha1=drive.EMPTY_SHA1,
                expected_size=0,
                modify_time_ms=1700000000000,
                micloud_keys={},
                sandbox=sandbox,
                dest_dir=dest,
                final_filename="empty.txt",
            )
            self.assertEqual(res["status"], "downloaded")
            self.assertEqual((dest / "empty.txt").read_bytes(), b"")
            res2 = drive.download_drive_file(
                _FakeClient(),  # type: ignore[arg-type]
                file_id="empty_1",
                expected_sha1=drive.EMPTY_SHA1,
                expected_size=0,
                modify_time_ms=1700000000000,
                micloud_keys={},
                sandbox=sandbox,
                dest_dir=dest,
                final_filename="empty.txt",
            )
            self.assertEqual(res2["status"], "skipped_duplicate")

    def test_drive_sibling_namespace_and_incremental_rename_stability(self) -> None:
        import drive

        def folder(nid: str, name: str, parent: str = "0") -> dict[str, Any]:
            return {"id": nid, "parentId": parent, "type": "folder", "name": name,
                    "status": "normal", "privacyStatus": "NORMAL"}

        def file(nid: str, parent: str, name: str = "same.txt") -> dict[str, Any]:
            return {"id": nid, "parentId": parent, "type": "file", "name": name,
                    "status": "normal", "privacyStatus": "NORMAL", "size": 0, "sha1": drive.EMPTY_SHA1}

        long_name = "长" * 100
        pairs = [
            ("exact", "同名", "同名"),
            ("clean", "A:B", "A?B"),
            ("long", long_name + "甲", long_name + "乙"),
            ("case", "Docs", "docs"),
            ("dots", "trail.", "trail "),
            ("nfc", "Café", "Cafe\u0301"),
            ("nested", "子:目录", "子?目录"),
            ("device", "CON.txt", "CON.txt"),
        ]
        folders = [folder("parent", "父目录"), folder("stable_z", "普通"), folder("dir_file", "占用")]
        files = [file("stable_file", "stable_z"), file("dir_child", "dir_file"), file("root_file", "0", "占用")]
        for prefix, a, b in pairs:
            parent = "parent" if prefix == "nested" else "0"
            # IDs deliberately share the same tail and each file has identical contents.
            for side, name in (("a", a), ("b", b)):
                nid = f"{prefix}_{side}_same_tail"
                folders.append(folder(nid, name, parent))
                files.append(file(nid + "_file", nid))
        suffix_name = "同名_" + hashlib.sha256(b"exact_b_same_tail").hexdigest()[:12]
        folders.append(folder("literal", suffix_name))
        files.extend([file("literal_file", "literal"), file("leaf_a", "parent", "SAME.TXT"),
                      file("leaf_b", "parent", "same.txt"), file("long_leaf_a", "parent", long_name + "甲.txt"),
                      file("long_leaf_b", "parent", long_name + "乙.txt"),
                      file("fallback1", "0", "occupied.txt"),
                      file("literal_collision", "0", "occupied_lback1.txt")])

        state = {"nodes": folders + files, "token": 1}

        class Client:
            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if "/records/sync" in path:
                    return 200, {"code": 0, "data": {"hasMore": False, "syncToken": str(state["token"]),
                                                     "list": state["nodes"]}}
                raise AssertionError(path)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            data = pool / "u100" / "data"
            data.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(root / "state", sandbox,
                client_factory=lambda *_a: Client(), start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0)
            try:
                aid = "acct_namespace"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "fixture", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "fixture", "cloudCookies": {"serviceToken": "fixture"}}
                tid = svc.save_task({"name": "namespace", "accountId": aid, "taskType": "drive",
                    "targetDir": "/nas/pool0/u100/data/namespace", "driveScope": "all", "schedule": "manual"})["task"]["id"]
                book = svc._get_ledger(aid)
                # Simulate an existing legacy task whose directory already contains an unrelated file.
                with svc._lock:
                    svc._tasks[tid]["targetDirPendingEmptyCheck"] = False
                (data / "namespace").mkdir(exist_ok=True)
                (data / "namespace/occupied.txt").write_bytes(b"unrelated-local-file")

                def sync() -> dict[str, str]:
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    run = book.list_runs(task_id=tid, limit=1)[0]
                    self.assertEqual(run["status"], "succeeded", run)
                    self.assertEqual(run["failedCount"], 0, run)
                    return {r["itemId"]: r["relPath"] for r in book.iter_synced_items(tid)}

                first = sync()
                self.assertEqual(len(first), len(files))
                self.assertEqual(len({tuple(unicodedata.normalize("NFC", seg).casefold() for seg in p.split("/"))
                                      for p in first.values()}), len(files), first)
                self.assertEqual(first["stable_file"], "普通/same.txt")
                self.assertEqual(first["literal_file"], suffix_name + "/same.txt")
                self.assertEqual(first["literal_collision"], "occupied_lback1.txt")
                self.assertNotEqual(first["fallback1"], first["literal_collision"])
                self.assertEqual((data / "namespace/occupied.txt").read_bytes(), b"unrelated-local-file")
                self.assertTrue(first["long_leaf_a"].endswith(".txt"))
                self.assertTrue(first["long_leaf_b"].endswith(".txt"))
                self.assertEqual(first["leaf_a"].split("/")[0], "父目录")
                for prefix, _, _ in pairs:
                    a = first[f"{prefix}_a_same_tail_file"].rsplit("/", 1)[0]
                    b = first[f"{prefix}_b_same_tail_file"].rsplit("/", 1)[0]
                    self.assertNotEqual(a.casefold(), b.casefold(), prefix)
                for rel in first.values():
                    self.assertTrue((data / "namespace" / rel).is_file(), rel)
                    for seg in rel.split("/"):
                        self.assertLessEqual(len(seg.encode("utf-8")), 255)
                        self.assertNotIn(seg.split(".", 1)[0].upper(), {"CON", "LPT1"})
                self.assertNotEqual(first["root_file"].casefold(), first["dir_child"].split("/")[0].casefold())

                # Adding a lower-ID sibling cannot steal the first assignment.
                state.update(nodes=[folder("stable_a", "普通"), file("new_file", "stable_a"),
                                    file("fallback_literal", "0", first["fallback1"])], token=2)
                second = sync()
                self.assertEqual(second["stable_file"], first["stable_file"])
                self.assertNotEqual(second["new_file"], second["stable_file"])
                self.assertEqual(second["fallback1"], first["fallback1"])
                self.assertNotEqual(second["fallback_literal"], first["fallback1"])
                # Rename only the colliding sibling; all unaffected mappings stay put.
                state.update(nodes=[folder("stable_a", "改名")], token=3)
                third = sync()
                self.assertEqual(third["new_file"], "改名/same.txt")
                self.assertEqual({k: third[k] for k in first}, first)
                # Non-recycled reservation when the renamed node moves away.
                state.update(nodes=[folder("stable_b", "普通"), file("third_file", "stable_b")], token=4)
                fourth = sync()
                self.assertEqual(fourth["stable_file"], first["stable_file"])
                self.assertNotEqual(fourth["third_file"], second["new_file"])

                # Restart, full refresh with a different list order, case-only rename.
                all_nodes = book.list_drive_nodes(tid)
                book.reset_task_cursors(tid)
                book.close()
                svc._ledgers.pop(aid)
                book = svc._get_ledger(aid)
                for node in all_nodes:
                    if node["id"] == "case_a_same_tail":
                        node["name"] = "DOCS"
                state.update(nodes=list(reversed(all_nodes)), token=5)
                self.assertEqual(sync(), fourth)
                # Deleting the original claimant does not promote a surviving sibling.
                state.update(nodes=[dict(folder("stable_z", "普通"), status="deleted")], token=6)
                fifth = sync()
                self.assertEqual(fifth["third_file"], fourth["third_file"])
                self.assertTrue((data / "namespace" / first["stable_file"]).is_file())
                # Renamed fallback file leaves a historical reservation, even
                # when the old physical path is no longer present after smart move.
                state.update(nodes=[file("fallback1", "0", "renamed_occupied.txt")], token=7)
                sixth = sync()
                self.assertEqual(sixth["fallback1"], "renamed_occupied.txt")
                state.update(nodes=[file("fallback_later", "0", first["fallback1"])], token=8)
                seventh = sync()
                self.assertNotEqual(seventh["fallback_later"], first["fallback1"])
            finally:
                svc.close()

    def test_drive_legacy_shared_paths_upgrade_and_retry(self) -> None:
        import drive

        def node(nid: str, parent: str, name: str, kind: str = "file") -> dict[str, Any]:
            return {"id": nid, "parentId": parent, "name": name, "type": kind,
                    "status": "normal", "privacyStatus": "NORMAL", "size": 0, "sha1": drive.EMPTY_SHA1}

        nodes = [node("d1", "0", "A:B", "folder"), node("d2", "0", "A?B", "folder"),
                 node("f1", "d1", "same.txt"), node("f2", "d2", "same.txt"),
                 node("normal", "0", "普通.txt"), node("retry_dir", "0", "当前", "folder"),
                 node("retry", "retry_dir", "retry.txt"),
                 node("old_leaf1", "0", "leaf:a.txt"), node("old_leaf2", "0", "leaf?a.txt"),
                 node("ud1", "0", "Update:A", "folder"), node("ud2", "0", "Update?A", "folder"),
                 node("uf1", "ud1", "old.txt"), node("uf2", "ud2", "old.txt"),
                 node("live_root", "0", "RetainedAlias.txt"), node("batch_nested", "retry_dir", "other.txt")]
        updated_bytes = b"new-version"
        updated_sha = hashlib.sha1(updated_bytes).hexdigest()
        changes = [node("d1", "0", "Renamed", "folder"), node("new_dir", "0", "Retired", "folder"),
                   node("new_child", "new_dir", "new.txt"), node("past_dir", "0", "Past", "folder"),
                   node("past_child", "past_dir", "new.txt"),
                   dict(node("uf1", "ud1", "old.txt"), size=len(updated_bytes), sha1=updated_sha)]
        class Client:
            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if "/records/sync" in path:
                    return 200, {"code": 0, "data": {"hasMore": False, "syncToken": "next", "list": changes}}
                if "/files/download" in path and '"uf1"' in urllib.parse.unquote(path):
                    return 200, {"code": 0, "data": {"downLoads": [{"kss": {
                        "secure_key": "", "blocks": [{"sha1": updated_sha, "urls": ["https://example.invalid/chunk"]}]
                    }}]}}
                raise AssertionError(path)

            def open_download_stream(self, _url: str, **_kw: Any) -> Any:
                return io.BytesIO(updated_bytes)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            data = pool / "u100" / "data"
            target = data / "legacy"
            target.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(root / "state", sandbox,
                client_factory=lambda *_a: Client(), start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0)
            try:
                aid = "acct_legacy"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "fixture", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "fixture", "cloudCookies": {"serviceToken": "fixture"}}
                tid = svc.save_task({"name": "legacy", "accountId": aid, "taskType": "drive",
                    "targetDir": "/nas/pool0/u100/data/legacy", "driveScope": "all", "schedule": "manual"})["task"]["id"]
                # This fixture simulates an already-initialized task from an older config.
                svc._tasks[tid].pop("targetDirPendingEmptyCheck", None)
                book = svc._get_ledger(aid)
                book.replace_drive_nodes(tid, nodes)
                book.set_cursor(tid, drive.DRIVE_SYNC_CURSOR_KEY, "old")
                old_paths = {"f1": "A_B/same.txt", "f2": "A_B/same.txt", "normal": "普通.txt",
                             "retired": "Retired", "past": "Past/old.txt", "old_leaf1": "leaf_a.txt",
                             "old_leaf2": "leaf_a__leaf2.txt", "uf1": "Update_A/old.txt",
                             "uf2": "Update_A/old.txt", "live_root": "RetainedAlias.txt",
                             "dead_alias": "RetainedAlias.txt", "batch_nested": "当前/other.txt"}
                # The legacy _choose_final_path suffix for old_leaf2 is its last 6 characters.
                for iid, rel in old_paths.items():
                    path = target / rel
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"")
                    book.record_synced_item(task_id=tid, item_id=iid, album_id="0", is_shared=False,
                        file_name=path.name, rel_path=rel, size_bytes=0, sha1=drive.EMPTY_SHA1,
                        media_type="file", date_taken_ms=0)
                book.mark_items_cloud_deleted(tid, ["retired", "past", "dead_alias"], deleted=True)
                book.record_failed_item(task_id=tid, item_id="retry", album_id="retry_dir", is_shared=False,
                    file_name="retry.txt", error_code="DOWNLOAD_FAILED", error_message="fixture", attempts=1,
                    item_json=json.dumps(dict(nodes[6], _relSegs=["过期目录", "retry.txt"])))
                # Re-open an actual pre-mapping SQLite schema; migration must be additive.
                book._conn.execute("DROP TABLE IF EXISTS drive_path_segments")
                book._conn.commit()
                book.close()
                svc._ledgers.pop(aid)
                book = svc._get_ledger(aid)
                self.assertEqual(book.journal_mode().lower(), "delete")
                before = book.iter_synced_items(tid)
                self.assertEqual(len(before), len(old_paths))
                self.assertEqual(book.get_cursor(tid, drive.DRIVE_SYNC_CURSOR_KEY), "old")

                # Without a cached tree a pure legacy repair may restore its
                # exclusive path, but must not prematurely create reservations.
                book.delete_drive_nodes(tid)
                (target / "普通.txt").unlink()
                (target / "当前/other.txt").unlink()
                svc.enqueue_repair(tid, [{"itemId": "normal", "action": "redownload"},
                                         {"itemId": "batch_nested", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue((target / "普通.txt").is_file())
                self.assertTrue((target / "当前/other.txt").is_file())
                self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["failedCount"], 0)
                self.assertEqual(book.list_drive_path_segments(tid), [])
                book.replace_drive_nodes(tid, nodes)
                # A non-shared repair must migrate the old ledger before recording a path.
                (target / "普通.txt").unlink()
                svc.enqueue_repair(tid, [{"itemId": "normal", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue((target / "普通.txt").is_file())
                self.assertTrue(any(r[3] == "Retired" for r in book.list_drive_path_segments(tid)))
                for nid, status, privacy in (("gone", "deleted", "NORMAL"), ("private", "normal", "PRIVATE"),
                                             ("unknown", "normal", "NORMAL")):
                    if nid != "unknown":
                        book.upsert_drive_nodes(tid, [dict(node(nid, "0", nid), status=status, privacyStatus=privacy)])
                    book.record_failed_item(task_id=tid, item_id=nid, album_id="0", is_shared=False,
                        file_name=nid, error_code="DOWNLOAD_FAILED", error_message="fixture", attempts=1,
                        item_json=json.dumps(node(nid, "0", nid)))

                book.upsert_drive_nodes(tid, [
                    node("unknown_parent_file", "absent_parent", "orphan"),
                    dict(node("deleted_parent", "0", "Deleted", "folder"), status="deleted"),
                    node("deleted_child", "deleted_parent", "file"),
                ])
                for nid in ("unknown_parent_file", "deleted_child"):
                    book.record_failed_item(task_id=tid, item_id=nid, album_id="0", is_shared=False,
                        file_name=nid, error_code="DOWNLOAD_FAILED", error_message="fixture", attempts=1,
                        item_json=json.dumps(node(nid, "0", nid)))

                # Destructive repair cannot act on one of two old shared path claims.
                svc.enqueue_repair(tid, [{"itemId": "f1", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["failedCount"], 1)
                self.assertTrue((target / "A_B/same.txt").is_file())

                # Old cache may contain whitespace around the parent ID.
                book.upsert_drive_nodes(tid, [node("retry", " retry_dir ", "retry.txt")])
                (target / "当前").mkdir(exist_ok=True)
                (target / "当前/retry.txt").write_bytes(b"unrelated")
                svc.enqueue_task(tid, mode="retry_failed", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                retry_rel = book.get_synced_item(tid, "retry")["relPath"]
                self.assertNotEqual(retry_rel, "当前/retry.txt")
                self.assertEqual((target / retry_rel).read_bytes(), b"")
                self.assertEqual((target / "当前/retry.txt").read_bytes(), b"unrelated")
                self.assertIn(("retry_dir", "retry", "\x00actual:" + Path(retry_rel).name, Path(retry_rel).name),
                              book.list_drive_path_segments(tid))
                self.assertFalse((target / "过期目录").exists())
                self.assertEqual({r["itemId"] for r in book.list_failed_items(tid)}, {"unknown", "unknown_parent_file"})

                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")
                mapped = {r["itemId"]: r["relPath"] for r in book.iter_synced_items(tid)}
                self.assertEqual(mapped["f1"], "Renamed/same.txt")
                self.assertNotEqual(mapped["f1"], mapped["f2"])
                self.assertTrue((target / mapped["f1"]).is_file())
                self.assertTrue((target / mapped["f2"]).is_file())
                self.assertTrue((target / "A_B/same.txt").is_file(), "shared legacy source must be retained")
                self.assertEqual(mapped["normal"], old_paths["normal"])
                self.assertEqual(mapped["old_leaf2"], old_paths["old_leaf2"])
                self.assertNotEqual(mapped["new_child"].split("/")[0], "Retired")
                self.assertNotEqual(mapped["past_child"].split("/")[0], "Past")
                self.assertTrue((target / "Retired").is_file())
                self.assertTrue((target / "Past/old.txt").is_file())
                self.assertEqual((target / mapped["uf1"]).read_bytes(), updated_bytes)
                self.assertEqual((target / mapped["uf2"]).read_bytes(), b"")
                self.assertEqual((target / "Update_A/old.txt").read_bytes(), b"")
                self.assertNotEqual(mapped["live_root"], mapped["dead_alias"])
                self.assertTrue((target / "RetainedAlias.txt").is_file())

                # The cached cloud parent changed, but copy-repair still targets
                # the physical root path recorded in synced_items.
                book.upsert_drive_nodes(tid, [node("normal", "d1", "普通.txt")])
                svc.enqueue_repair(tid, [{"itemId": "normal", "action": "copy"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["failedCount"], 0)
                copy_rel = book.get_synced_item(tid, "normal")["relPath"]
                self.assertNotIn("/", copy_rel)
                self.assertNotEqual(copy_rel, "普通.txt")
                self.assertTrue((target / copy_rel).is_file())
                self.assertIn(("0", "normal", "\x00actual:" + copy_rel, copy_rel), book.list_drive_path_segments(tid))
                self.assertFalse(any(r[0] == "d1" and r[1] == "normal" for r in book.list_drive_path_segments(tid)))

                # A full authoritative snapshot (unlike incremental retry)
                # can prove that a cached failure ID is missing.
                changes[:] = [n for n in book.list_drive_nodes(tid)
                              if n["id"] != "unknown_parent_file"]
                book.reset_task_cursors(tid)
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertFalse({"unknown", "unknown_parent_file"} & book.list_failed_item_ids(tid))
            finally:
                svc.close()

    def test_drive_legacy_directory_file_collision_and_hidden_repair(self) -> None:
        import drive

        def node(nid, parent, name, kind="file"):
            return {"id": nid, "parentId": parent, "name": name, "type": kind,
                    "status": "normal", "privacyStatus": "NORMAL", "size": 0, "sha1": drive.EMPTY_SHA1}

        for root_id, child_id in (("a", "z"), ("z", "a")):
            with self.subTest(root_id=root_id, child_id=child_id), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pool = root / "pool0"
                target = pool / "u100" / "data" / "legacy"
                # A legacy ledger can claim a root file name that SMB-equates
                # to a directory containing another backed-up file.
                nodes = [node("D", "0", "Docs", "folder"),
                         node(root_id, "0", "docs"), node(child_id, "D", "a.txt"),
                         node("H", "0", ".config", "folder"), node("hidden", "H", "prefs.txt")]

                class Client:
                    def send_auto_renewal(self):
                        return True

                    def get_json(self, path, **_kw):
                        if "/records/sync" in path:
                            return 200, {"code": 0, "data": {"list": nodes, "syncToken": "next", "hasMore": False}}
                        raise AssertionError(path)

                sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
                svc = service.MiCloudBackupService(root / "state", sandbox, client_factory=lambda *_a: Client(),
                                                   start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0)
                try:
                    aid = "acct_legacy"
                    svc._accounts_meta[aid] = {"userId": "100", "nickname": "fixture", "status": "ok"}
                    svc._sessions[aid] = {"userId": "100", "deviceId": "fixture", "cloudCookies": {"serviceToken": "fixture"}}
                    tid = svc.save_task({"name": "legacy", "accountId": aid, "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/legacy", "driveScope": "all", "schedule": "manual"})["task"]["id"]
                    svc._tasks[tid].pop("targetDirPendingEmptyCheck", None)
                    (target / "Docs").mkdir(parents=True)
                    (target / "Docs/a.txt").write_bytes(b"")
                    (target / "Docs/local.txt").write_bytes(b"keep unrelated data")
                    book = svc._get_ledger(aid)
                    book.replace_drive_nodes(tid, nodes)
                    book.set_cursor(tid, drive.DRIVE_SYNC_CURSOR_KEY, "old")
                    for iid, rel in ((root_id, "docs"), (child_id, "Docs/a.txt")):
                        book.record_synced_item(task_id=tid, item_id=iid, album_id="0", is_shared=False,
                            file_name=Path(rel).name, rel_path=rel, size_bytes=0, sha1=drive.EMPTY_SHA1,
                            media_type="file", date_taken_ms=0)

                    # Repair can be the first operation after upgrading.
                    svc.enqueue_repair(tid, [{"itemId": child_id, "action": "copy"}])
                    self.assertTrue(svc.run_next_job_sync())
                    conflicts = book.list_drive_path_segments(tid)
                    self.assertFalse(any(r[0] == root_id for r in conflicts), conflicts)
                    self.assertIn(("0", "D", "docs", "Docs"), conflicts)
                    self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["failedCount"], 0)
                    self.assertTrue((target / "Docs/a.txt").is_file())

                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")
                    mapped = {r["itemId"]: r["relPath"] for r in book.iter_synced_items(tid)}
                    self.assertEqual(mapped[child_id], "Docs/a.txt")
                    self.assertNotEqual(paths.drive_smb_name_key(mapped[root_id]), "docs")
                    self.assertTrue((target / mapped[root_id]).is_file())
                    self.assertEqual((target / "Docs/local.txt").read_bytes(), b"keep unrelated data")
                    self.assertEqual((target / mapped[child_id]).read_bytes(), b"")

                    hidden = target / mapped["hidden"]
                    self.assertEqual(hidden.parent.name, ".config")
                    hidden.unlink()
                    hidden.parent.rmdir()
                    svc.enqueue_repair(tid, [{"itemId": "hidden", "action": "redownload"}])
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["failedCount"], 0)
                    self.assertTrue(hidden.is_file())
                finally:
                    svc.close()

    def test_drive_repair_prefix_requires_directory_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            book = ledger.AccountLedger(Path(tmp) / "test.db")
            try:
                book.reserve_drive_path_segments("t", [
                    ("0", "F", "docs", "Docs"), ("0", "D", "folder", "Folder"),
                    ("0", "D", "\x00actual:actual", "Actual"),
                    ("0", "unknown", "unknown", "Unknown"),
                    ("0", "\x00legacy:dir:1", "historic", "Historic"),
                    ("0", "\x00legacy:leaf:2", "leaf", "Leaf"),
                    ("0", "\x00legacy:3", "old", "Old"),
                    ("0", "\x00legacy:4", "uncertain", "Uncertain"),
                    ("0", "\x00legacy:5", "ambiguous", "Ambiguous"),
                ])
                claims = service._DrivePathClaims(book, "t", [
                    {"itemId": "child", "relPath": "Docs/a.txt"},
                    {"itemId": "historic", "relPath": "Historic/b.txt"},
                    {"itemId": "old", "relPath": "Old/c.txt"},
                    {"itemId": "leaf", "relPath": "Leaf/d.txt"},
                    {"itemId": "ambiguous", "relPath": "Ambiguous"},
                    {"itemId": "ambiguous_child", "relPath": "Ambiguous/e.txt"},
                    {"itemId": "unknown", "relPath": "Unknown/f.txt"},
                ])
                folder_ids = {"D"}
                self.assertEqual(claims.parent_for_prefix(("folder",), folder_ids), "D")
                self.assertEqual(claims.parent_for_prefix(("historic",), folder_ids), "\x00legacy:dir:1")
                self.assertEqual(claims.parent_for_prefix(("old",), folder_ids), "\x00legacy:3")
                for prefix in ("docs", "actual", "unknown", "leaf", "uncertain", "ambiguous"):
                    self.assertIsNone(claims.parent_for_prefix((prefix,), folder_ids), prefix)
                # Even in the absence of directory reservations, an old file
                # cannot take the name of its historical sibling directory.
                pure_legacy = service._DrivePathClaims(book, "old_task", [
                    {"itemId": "child", "relPath": "Docs/a.txt"},
                    {"itemId": "F", "relPath": "docs"}], persist_reservations=False)
                self.assertFalse(pure_legacy.allows("0", "F", (), Path("docs")))
            finally:
                book.close()

    def test_drive_reservation_reconciliation_and_invalid_device_name(self) -> None:
        import drive
        from hub.security import validate_subfolder_name

        def node(nid, parent, name, kind="file"):
            return {"id": nid, "parentId": parent, "name": name, "type": kind,
                    "status": "normal", "privacyStatus": "NORMAL"}
        with tempfile.TemporaryDirectory() as tmp:
            book = ledger.AccountLedger(Path(tmp) / "test.db")
            try:
                nodes = [node("A", "0", "Docs", "folder"), node("B", "0", "Docs", "folder"),
                         node("fa", "A", "a.txt"), node("fb", "B", "b.txt")]
                old = [{"itemId": "fa", "relPath": "Docs/a.txt"}, {"itemId": "fb", "relPath": "Docs/b.txt"}]
                _, rows = drive.allocate_drive_path_segments(nodes, legacy_rows=old)
                # Evidence beats a clean-slate allocation: preserve a real
                # old directory even if a lower-ID sibling has the same name.
                preserved, _ = drive.allocate_drive_path_segments(nodes, legacy_rows=[old[1]])
                self.assertEqual(preserved["B"], "Docs")
                self.assertNotEqual(preserved["A"], "Docs")
                # Conversely, keep an old exclusive file if the conflicting
                # directory has no historical descendants.
                root_file = node("root_file", "0", "docs")
                preserved, _ = drive.allocate_drive_path_segments(
                    [*nodes, root_file], legacy_rows=[{"itemId": "root_file", "relPath": "docs"}])
                self.assertEqual(preserved["root_file"], "docs")
                self.assertNotEqual(paths.drive_smb_name_key(preserved["A"]), "docs")
                # An absent historical folder may have no recoverable cloud
                # ID, but must still reserve a directory slot, not a file slot.
                preserved, unknown_dir_rows = drive.allocate_drive_path_segments(
                    [root_file], legacy_rows=[{"itemId": "root_file", "relPath": "docs"},
                                              {"itemId": "unknown", "relPath": "Docs/old.txt"}])
                self.assertNotEqual(paths.drive_smb_name_key(preserved["root_file"]), "docs")
                self.assertTrue(any(r[1].startswith("\x00legacy:dir:") and r[3] == "Docs"
                                    for r in unknown_dir_rows), unknown_dir_rows)
                self.assertFalse(any(r[:2] == ("A", "fb") for r in rows), rows)
                self.assertTrue(any(r[0] == "A" and r[1].startswith("\x00legacy:") and r[3] == "b.txt" for r in rows))
                moved = [dict(n, parentId="A") if n["id"] == "fb" else n for n in nodes]
                moved.append(node("fc", "A", "b.txt"))
                segments_after_move, new_rows = drive.allocate_drive_path_segments(moved, rows)
                self.assertNotEqual(segments_after_move["fb"], "b.txt")
                self.assertNotEqual(segments_after_move["fc"], "b.txt")
                self.assertNotEqual(segments_after_move["fb"], segments_after_move["fc"])
                self.assertFalse(any(r[0] == "A" and r[1] in ("fb", "fc") and r[3] == "b.txt" for r in new_rows))
                # Simulate conflicting persisted rows using raw SQLite, not guarded API.
                book._conn.executemany("INSERT INTO drive_path_segments VALUES(?,?,?,?,?)",
                    [("t", "0", "a", "foo.txt", "foo.txt"), ("t", "0", "b", "foo.txt", "FOO.TXT")])
                book._conn.commit()
                raw_rows = lambda: [tuple(r) for r in book._conn.execute(
                    "SELECT parent_id, node_id, base_key, segment FROM drive_path_segments WHERE task_id='t' ORDER BY node_id")]
                original = raw_rows()
                self.assertEqual(len(book.list_drive_path_segments("t")), 1)
                self.assertEqual(raw_rows(), original)
                with self.assertRaises(ValueError):
                    book.reserve_drive_path_segments("t", [("0", "b", "foo.txt", "replacement.txt"),
                                                           ("0", "c", "foo.txt", "FOO.TXT")])
                self.assertEqual(raw_rows(), original, "rollback must preserve original conflicting rows")
                files = [node("a", "0", "foo.txt"), node("b", "0", "FOO.TXT")]
                segments = service._drive_segment_map(book, "t", files, [])
                self.assertNotEqual(segments["a"].casefold(), segments["b"].casefold())
                self.assertEqual(service._drive_segment_map(book, "t", files, []), segments)
                persisted = book.list_drive_path_segments("t")
                self.assertEqual({r[1]: r[3] for r in persisted}, segments)
                self.assertEqual(raw_rows(), persisted)
                with self.assertRaises(ValueError):
                    book.reserve_drive_path_segments("t", [("0", "c", "foo.txt", "FOO.TXT")])
                self.assertEqual(book.list_drive_path_segments("t"), persisted)
            finally:
                book.close()
        validate_subfolder_name(paths.sanitize_drive_segment("CON.\u200babc", "d2"))
        class StalledClient:
            def get_json(self, *_a, **_kw):
                return 200, {"code": 0, "data": {"list": [], "syncToken": "stalled", "hasMore": True}}
        _, _, truncated = drive.sync_drive_records_ex(StalledClient())
        self.assertTrue(truncated)

    def test_drive_force_repair_checks_reserved_name_before_read_or_write(self) -> None:
        import drive
        with tempfile.TemporaryDirectory() as tmp:
            pool = Path(tmp) / "pool0"
            dest = pool / "u100" / "data"
            dest.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            path = dest / "reserved.txt"
            for content in (b"", b"original"):
                path.write_bytes(content)
                for action in ("redownload", "overwrite"):
                    with self.subTest(content=content, action=action):
                        with self.assertRaises(auth.MiCloudError) as caught:
                            drive.download_drive_file(
                                object(), file_id="f1", expected_sha1=hashlib.sha1(content).hexdigest(),
                                expected_size=len(content), modify_time_ms=0, micloud_keys={}, sandbox=sandbox,
                                dest_dir=dest, final_filename=path.name, force_target_path=path,
                                repair_mode=action, path_allowed=lambda _: False,
                            )
                        self.assertEqual(caught.exception.code, "TARGET_NAME_CONFLICT")
                        self.assertEqual(path.read_bytes(), content)


if __name__ == "__main__":
    unittest.main()
