"""Downloader file verification, cancellation, deferred cleanup, and snapshot tests."""

from __future__ import annotations

import base64
import errno
import logging
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import shared.plugin_families.downloader.backend as dl_backend
import shared.plugin_families.downloader.cancel_reconcile as dl_cancel
import shared.plugin_families.downloader.task_create as dl_create
from shared.plugin_families.downloader.validation import (
    MAX_CANCELLED_PENDING_ENTRIES,
    MOTRIX_BTIH_WATCH_PREFIX,
    PENDING_TAG_PREFIX,
)
from shared.plugin_runtime.security_io import SecurityBoundaryError
from tests.helpers.download_fixtures import DownloadBackendTestCase, StubDownloadDriver


class DownloadCancelAndVerifyTest(DownloadBackendTestCase):
    def test_verify_guards_fingerprints_sidecars_and_siblings(self) -> None:
        class WipeOnDelDriver(StubDownloadDriver):
            def apply_action(self, engine_gid: str, action: str) -> None:
                super().apply_action(engine_gid, action)
                if action == "delete":
                    self.completion_by_gid.pop(engine_gid, None); self.tasks_by_gid.pop(engine_gid, None)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            media_host = pool_mount / "u10001" / "data" / "MediaBox"
            (media_host / "sub").mkdir(parents=True)
            drv = WipeOnDelDriver()
            b = self._make_backend(provider_id="motrix", state_dir=root / "dl-guard", pool_mount=pool_mount, driver=drv)

            with self.subTest("preexisting_stale_file_and_manifest_guards"):
                stale_f = media_host / "SameName.iso"
                stale_f.write_bytes(b"stale-16-bytes!!")
                t1 = b.create_task(source_uri="https://93.184.216.34/SameName.iso", save_path="/nas/pool0/u10001/data/MediaBox")
                g1 = next(t["engineGid"] for t in b._state["tasks"] if t["id"] == t1["id"])
                for comp, exp_c in (
                    ({"engineCompleted": False, "totalBytes": 16, "files": [{"path": str(stale_f), "size": 16}]}, "ENGINE_NOT_COMPLETED"),
                    ({"engineCompleted": True, "totalBytes": 16, "files": [{"path": str(stale_f), "size": 16}]}, "PREEXISTING_FILE_UNMODIFIED"),
                    ({"engineCompleted": True, "totalBytes": 16, "files": []}, "ENGINE_MANIFEST_INVALID"),
                    ({"engineCompleted": True, "totalBytes": 10, "files": [{"path": str(root / "escape.bin"), "size": 10}]}, "SANDBOX_VIOLATION"),
                ):
                    drv.completion_by_gid[g1] = comp
                    with self.assertRaises(SecurityBoundaryError) as ctx_g:
                        b.mutate_task(task_id=t1["id"], action="verify_complete")
                    self.assertEqual(ctx_g.exception.code, exp_c)
                b.mutate_task(task_id=t1["id"], action="delete", delete_with_files=True)
                self.assertTrue(stale_f.is_file())

            with self.subTest("repeat_verify_keeps_original_fingerprint_on_replacement"):
                tf = media_host / "file-a.bin"
                t2 = b.create_task(source_uri="https://93.184.216.34/file-a.bin", save_path="/nas/pool0/u10001/data/MediaBox")
                g2 = next(t["engineGid"] for t in b._state["tasks"] if t["id"] == t2["id"])
                tf.write_bytes(b"ORIG8BYT")
                drv.completion_by_gid[g2] = {"engineCompleted": True, "totalBytes": 8, "files": [{"path": str(tf), "size": 8}]}
                b.mutate_task(task_id=t2["id"], action="verify_complete")
                tf.unlink(); tf.write_bytes(b"LATER8BY")
                os.utime(tf, ns=(time.time_ns() + 10_000_000, time.time_ns() + 10_000_000))
                b.mutate_task(task_id=t2["id"], action="verify_complete")
                reply = b.mutate_task(task_id=t2["id"], action="delete", delete_with_files=True)
                self.assertEqual(tf.read_bytes(), b"LATER8BY")
                self.assertEqual(reply.get("unverifiedFilesKept"), 1)

            with self.subTest("delete_preserves_later_sidecars_and_active_sibling_files"):
                later_a = media_host / "file-a.bin.aria2"; later_a.write_bytes(b"keep-aria2")
                t_sib1 = b.create_task(source_uri="https://93.184.216.34/p/file.bin", save_path="/nas/pool0/u10001/data/MediaBox")
                t_sib2 = b.create_task(source_uri="https://93.184.216.34/c/file.bin", save_path="/nas/pool0/u10001/data/MediaBox/sub")
                g3 = next(t["engineGid"] for t in b._state["tasks"] if t["id"] == t_sib1["id"])
                g4 = next(t["engineGid"] for t in b._state["tasks"] if t["id"] == t_sib2["id"])
                sub_f, sub_ctrl = media_host / "sub/file.bin", media_host / "sub/file.bin.aria2"
                sub_f.write_bytes(b"part"); sub_ctrl.write_bytes(b"ctrl")
                drv.completion_by_gid[g3] = {"engineCompleted": False, "totalBytes": 200, "downloadedBytes": 4, "files": [{"path": "sub/file.bin", "size": 200, "completedBytes": 4}]}
                drv.completion_by_gid[g4] = {"engineCompleted": False, "totalBytes": 200, "downloadedBytes": 4, "files": [{"path": "file.bin", "size": 200, "completedBytes": 4}]}
                b.mutate_task(task_id=t_sib1["id"], action="delete", delete_with_files=True)
                self.assertTrue(later_a.is_file() and sub_f.is_file() and sub_ctrl.is_file())

    def test_completed_selective_sibling_protects_files_offline_without_blocking_unrelated_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pool = Path(td) / "pool"
            save = pool / "u10001/data/downloads"
            save.mkdir(parents=True)
            driver = StubDownloadDriver()
            backend = self._make_backend(provider_id="qbittorrent", state_dir=Path(td) / "state",
                                      pool_mount=pool, driver=driver)
            def add(name):
                return backend.create_task(source_uri=f"https://93.184.216.34/{name}.torrent",
                                           save_path="/nas/pool0/u10001/data/downloads")["id"]

            sibling, target = add("sibling"), add("target")
            selected, unused, placeholder, partial = [save / n for n in ("done", "empty.!qB", "empty", "partial")]
            selected.write_bytes(b"ok")
            unused.write_bytes(b"sibling")
            placeholder.touch()
            partial.write_bytes(b"partial")
            driver.completion_by_gid["gid-1"] = {"engineCompleted": True, "totalBytes": 2,
                "files": [{"path": str(selected), "size": 2}], "unselectedPaths": [str(unused)]}
            backend.mutate_task(task_id=sibling, action="verify_complete")
            del driver.completion_by_gid["gid-1"], driver.tasks_by_gid["gid-1"]
            driver.completion_by_gid["gid-2"] = {"status": "stoppedDL", "files": [
                {"path": str(placeholder), "size": 10, "progress": 0},
                {"path": str(partial), "size": 10, "progress": .7}]}
            reply = backend.mutate_task(task_id=target, action="delete", delete_with_files=True)
            self.assertFalse(reply.get("deferredFileCleanup"))
            self.assertFalse(partial.exists())
            self.assertEqual((unused.read_bytes(), placeholder.read_bytes()), (b"sibling", b""))

    def test_cancel_checks_after_pausing_and_never_widens_file_consent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pool = Path(tmp) / "pool"
            save = pool / "u10001/data/files"
            save.mkdir(parents=True)
            driver = StubDownloadDriver()
            backend = self._make_backend(provider_id="motrix", state_dir=Path(tmp) / "state",
                                      pool_mount=pool, driver=driver)
            task = backend.create_task(source_uri="https://93.184.216.34/test.bin",
                                       save_path="/nas/pool0/u10001/data/files")
            gid = backend._state["tasks"][0]["engineGid"]
            payload = save / "test.bin"
            payload.write_bytes(b"first")
            lone = save / "report.aria2"
            lone.write_bytes(b"unrelated")
            raw = save / "report.aria2 "
            raw.write_bytes(b"other")
            doc = {"engineCompleted": False, "status": "downloading", "diskPath": str(raw),
                   "files": [{"path": str(payload), "size": 10, "completedBytes": 5}]}
            driver.completion_by_gid[gid] = doc
            def finish_on_pause(_gid, action):
                self.assertEqual(action, "pause")
                doc.update(engineCompleted=True, status="completed")
                doc["files"][0]["completedBytes"] = 10

            def delete():
                return backend.mutate_task(task_id=task["id"], action="delete",
                                           delete_with_files=True, expected_completed=False)

            with mock.patch.object(driver, "apply_action", side_effect=finish_on_pause):
                with self.assertRaises(SecurityBoundaryError) as conflict:
                    delete()
            self.assertEqual(conflict.exception.code, "DELETE_SCOPE_CHANGED")
            self.assertTrue(any(t["id"] == task["id"] for t in backend._state["tasks"]))
            self.assertTrue(payload.exists())

            doc.update(engineCompleted=False, status="downloading")
            doc["files"][0]["completedBytes"] = 5
            sidecar = save / "test.bin.aria2"
            sidecar.write_bytes(b"old")
            def change_on_remove(_gid, action):
                if action == "pause":
                    doc["status"] = "paused"
                elif action == "delete":
                    # A finishing write after the last engine query changes the fingerprint.
                    payload.write_bytes(b"first-last")
                    old = sidecar.stat()
                    replacement = save / "replacement"
                    replacement.write_bytes(b"new")
                    replacement.replace(sidecar)
                    os.utime(sidecar, ns=(old.st_atime_ns, old.st_mtime_ns))
            with mock.patch.object(driver, "apply_action", side_effect=change_on_remove):
                reply = delete()
            self.assertEqual(payload.read_bytes(), b"first-last")
            self.assertEqual(sidecar.read_bytes(), b"new")
            self.assertEqual(reply.get("unverifiedFilesKept"), 2)
            self.assertEqual(lone.read_bytes(), b"unrelated")
            self.assertEqual(raw.read_bytes(), b"other")
            # Even unchanged partial bytes are not ours to delete when the
            # initial directory snapshot did not fit. Do not report full cleanup.
            with mock.patch.object(dl_backend, "MAX_TASK_SNAPSHOT_BYTES", 64):
                second = backend.create_task(source_uri="https://93.184.216.34/other.bin", save_path=task["savePath"])
            part = save / "other.bin"
            part.write_bytes(b"first")
            driver.completion_by_gid["gid-2"] = {"status": "paused",
                "files": [{"path": str(part), "size": 10, "completedBytes": 5}]}
            reply = backend.mutate_task(task_id=second["id"], action="delete", delete_with_files=True)
            self.assertEqual(part.read_bytes(), b"first")
            self.assertEqual(reply.get("unverifiedFilesKept"), 1)

    def test_motrix_handoff_after_primary_removal_keeps_watch_until_paused(self) -> None:
        class FollowingDriver(StubDownloadDriver):
            finished_primary = False
            def find_related_task_ids(self, gid, **_kwargs):
                if self.finished_primary:
                    return ["late"] if "late" in self.completion_by_gid else []
                return [gid] if gid else []

            def apply_action(self, gid, action):
                self.actions.append((gid, action))
                if action == "delete":
                    self.completion_by_gid.pop(gid, None)
                    if gid == "gid-1":
                        self.finished_primary = True
                # A pause response is not proof of quiescence. Simulate a pending pause.

        with tempfile.TemporaryDirectory() as tmp:
            pool = Path(tmp) / "pool"
            save = pool / "u10001/data/files"
            save.mkdir(parents=True)
            drv = FollowingDriver()
            backend = self._make_backend(provider_id="motrix", state_dir=Path(tmp) / "state", pool_mount=pool, driver=drv)
            task = backend.create_task(source_uri="magnet:?xt=urn:btih:" + "1" * 40 + "&dn=show",
                                       save_path="/nas/pool0/u10001/data/files")
            payload = save / "show.bin"
            payload.write_bytes(b"half")
            drv.completion_by_gid.update({
                "gid-1": {"status": "paused", "engineCompleted": False,
                          "files": [{"path": str(payload), "size": 8, "completedBytes": 4}]},
                "late": {"status": "downloading", "engineCompleted": False,
                         "files": [{"path": str(payload), "size": 8, "completedBytes": 4}]},
            })
            reply = backend.mutate_task(task_id=task["id"], action="delete", delete_with_files=True, expected_completed=False)
            self.assertTrue(reply.get("deferredEngineCancel"))
            self.assertFalse(backend._state["tasks"])
            self.assertFalse(backend._state["pendingFileCleanup"])
            self.assertTrue(backend._state["cancelledPending"])
            backend.get_status()
            self.assertIn("late", drv.completion_by_gid)
            self.assertTrue(payload.exists())
            drv.completion_by_gid["late"]["status"] = "paused"
            backend.get_status()
            self.assertNotIn("late", drv.completion_by_gid)
            self.assertFalse(payload.exists())

    def test_returning_pool_does_not_unlink_before_followup_stops(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool, offline = root / "pool", root / "offline"
            save = pool / "u10001/data/files"
            save.mkdir(parents=True)
            class Driver(StubDownloadDriver):
                late = False
                def find_related_task_ids(self, gid, **kwargs):
                    return [gid] if gid else (["late"] if self.late else [])

                def apply_action(self, gid, action):
                    if (gid, action) == ("gid-1", "delete"):
                        pool.rename(offline)
                    if (gid, action) == ("late", "delete"):
                        self.late = False

            drv = Driver()
            backend = self._make_backend(provider_id="motrix", state_dir=root / "state", pool_mount=pool, driver=drv)
            task = backend.create_task(source_uri="magnet:?xt=urn:btih:" + "1"*40 + "&dn=show",
                                       save_path="/nas/pool0/u10001/data/files")
            payload = save / "show.bin"
            payload.write_bytes(b"half")
            doc = {"status": "paused", "files": [{"path": str(payload), "size": 8, "completedBytes": 4}]}
            drv.completion_by_gid["gid-1"] = doc
            self.assertTrue(backend.mutate_task(task_id=task["id"], action="delete",
                                                delete_with_files=True)["deferredFileCleanup"])
            offline.rename(pool)
            drv.late = True
            drv.completion_by_gid["late"] = {**doc, "status": "downloading"}
            backend.get_status()
            self.assertEqual(payload.read_bytes(), b"half")
            drv.completion_by_gid["late"]["status"] = "paused"
            backend.get_status()
            self.assertFalse(payload.exists())

    def test_motrix_watcher_owns_current_cancel_not_stale_same_hash(self) -> None:
        ih = "1" * 40
        other = "2" * 40
        class Driver(StubDownloadDriver):
            available = False
            def find_related_task_ids(self, gid, *, info_hash="", **_kw):
                if info_hash == other and not self.available:
                    raise SecurityBoundaryError("ENGINE_UNAVAILABLE", "temporarily offline", 503)
                if info_hash and info_hash != ih:
                    return []
                return [gid] if gid else ["late"]

        with tempfile.TemporaryDirectory() as tmp:
            pool = Path(tmp) / "pool"
            save = pool / "u10001/data/files"
            save.mkdir(parents=True)
            drv = Driver()
            backend = self._make_backend(provider_id="motrix", state_dir=Path(tmp) / "state", pool_mount=pool, driver=drv)
            task = backend.create_task(source_uri=f"magnet:?xt=urn:btih:{ih}&dn=show",
                                       save_path="/nas/pool0/u10001/data/files")
            # A preceding lookup can fail before reconcile reaches a stale watcher.
            old_path = "/nas/pool0/u10001/data/old"
            watch = MOTRIX_BTIH_WATCH_PREFIX
            backend._state["cancelledPending"] = [
                {"id":"mx-other", "pendingGid":watch+other, "deleteWithFiles":False},
                {"id":"mx-prior", "pendingGid":watch+ih, "deleteWithFiles":False, "savePath":old_path},
            ]
            old = save.parent / "old" / "show.bin"
            old.parent.mkdir()
            old.write_bytes(b"old")
            payload = save / "show.bin"
            payload.write_bytes(b"half")
            drv.completion_by_gid["gid-1"] = {"status":"paused", "files":[
                {"path":str(payload), "size":8, "completedBytes":4}]}
            with mock.patch.object(dl_cancel, "MAX_CANCELLED_PENDING_ENTRIES", 1):
                with self.assertRaises(SecurityBoundaryError) as err:
                    backend.mutate_task(task_id=task["id"], action="delete", delete_with_files=True)
                self.assertEqual(err.exception.code, "CANCEL_QUEUE_FULL")
                self.assertNotIn(("gid-1", "delete"), drv.actions)
            # Over four watches: the fast pass skips remote polls. On capacity
            # pressure, reclaim expired watches before refusing the live task.
            backend._state["cancelledPending"].extend(
                {"id": f"mx-old-{n}", "pendingGid": watch + str(n)*40, "expiresAt": 0} for n in (3, 4, 5)
            )
            drv.available = True
            with mock.patch.object(dl_cancel, "MAX_CANCELLED_PENDING_ENTRIES", 4):
                reply = backend.mutate_task(task_id=task["id"], action="delete", delete_with_files=True)
            self.assertTrue(reply["deferredFileCleanup"])
            saved = json.loads(backend.state_file.read_text())["cancelledPending"]
            (entry,) = [row for row in saved if row["pendingGid"] == watch+ih]
            self.assertEqual((entry["id"], entry["savePath"], entry["watchCleanupPending"]),
                             (task["id"], task["savePath"], True))
            self.assertEqual(old.read_bytes(), b"old")
            self.assertEqual(payload.read_bytes(), b"half")

    def test_deferred_pause_timeout_releases_only_hub_artifacts(self) -> None:
        for watch in (True, False):
            with self.subTest(watch=watch), tempfile.TemporaryDirectory() as tmp:
                pool = Path(tmp) / "pool"
                save = pool / "u10001/data/files"
                save.mkdir(parents=True)
                clock = [100]
                drv = StubDownloadDriver()
                drv.find_related_task_ids = lambda *_a, **_kw: ["busy"]
                def act(gid, action):
                    drv.actions.append((gid, action))
                    if action == "delete" and watch:
                        raise OSError("simulated missing engine response")

                drv.apply_action = act
                backend = self._make_backend(provider_id="motrix" if watch else "qbittorrent",
                    state_dir=Path(tmp) / "state", pool_mount=pool, driver=drv, wall_clock=lambda: clock[0])
                payload = save / "show"
                payload.write_bytes(b"still writing")
                drv.completion_by_gid["busy"] = {"status":"downloading", "files":[
                    {"path":str(payload),"size":20,"completedBytes":5}]}
                entry = {"id":"mx-deferred","savePath":"/nas/pool0/u10001/data/files","deleteWithFiles":True,
                         "pendingGid":PENDING_TAG_PREFIX + "tag","resolvedGid":"busy","cancelledAt":90}
                if watch:
                    entry.update(pendingGid=MOTRIX_BTIH_WATCH_PREFIX + "1"*40, expiresAt=120)
                backend._state["cancelledPending"] = [entry]
                backend._save_task_cleanup_manifest_locked(entry["id"], drv.completion_by_gid["busy"])
                backend.get_status()
                self.assertTrue(backend._state["cancelledPending"])
                clock[0] = 200
                with mock.patch.object(dl_cancel, "_dl_log") as log:
                    backend.get_status()
                self.assertIn(mock.call(backend.provider_id, logging.WARNING, "cancel_scope_expired_files_kept",
                                        persist=True, task_id=entry["id"], unconfirmed=int(watch)), log.call_args_list)
                self.assertFalse(json.loads(backend.state_file.read_text())["cancelledPending"])
                self.assertFalse(backend._task_cleanup_manifest_file(entry["id"]).exists())
                self.assertEqual(drv.actions.count(("busy", "delete")), 1)
                self.assertEqual(payload.read_bytes(), b"still writing")

    def test_deferred_cleanup_rechecks_saved_identity_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool"
            offline = root / "offline"
            save = pool / "u10001/data/files"
            save.mkdir(parents=True)
            driver = StubDownloadDriver()
            kwargs = {"provider_id": "qbittorrent", "state_dir": root / "state", "pool_mount": pool, "driver": driver}
            backend = self._make_backend(**kwargs)
            task = backend.create_task(source_uri="https://93.184.216.34/show",
                                       save_path="/nas/pool0/u10001/data/files")
            gid = backend._state["tasks"][0]["engineGid"]
            keep, remove = save / "changed", save / "unchanged"
            sidecar = save / "changed.!qB"
            late = save / "unchanged.!qB"
            for target in (keep, remove, sidecar):
                target.write_bytes(b"old")
            driver.completion_by_gid[gid] = {
                "status": "paused", "engineCompleted": False,
                "files": [{"path": str(target), "size": 10, "completedBytes": 3} for target in (keep, remove)],
            }
            def unplug(_gid, action):
                self.assertEqual(action, "delete")
                pool.rename(offline)
            with mock.patch.object(driver, "apply_action", side_effect=unplug):
                reply = backend.mutate_task(task_id=task["id"], action="delete", delete_with_files=True,
                                            expected_completed=False)
            self.assertTrue(reply["deferredFileCleanup"])
            backend.close()
            for original in (keep, sidecar):
                elsewhere = offline / original.relative_to(pool)
                before = elsewhere.stat()
                elsewhere.with_suffix(".new").write_bytes(b"new")
                elsewhere.with_suffix(".new").replace(elsewhere)
                os.utime(elsewhere, ns=(before.st_atime_ns, before.st_mtime_ns))
            (offline / late.relative_to(pool)).write_bytes(b"new")
            offline.rename(pool)
            after_restart = self._make_backend(**kwargs)
            self.assertEqual(keep.read_bytes(), b"new")
            self.assertFalse(remove.exists())
            self.assertEqual(sidecar.read_bytes(), b"new")
            self.assertEqual(late.read_bytes(), b"new")
            self.assertFalse(after_restart._state["pendingFileCleanup"])

    def test_duplicate_magnet_and_torrent_409_rejected(self) -> None:
        class SameHashDrv(StubDownloadDriver):
            def add_uri(self, uri: str, host_save_dir: Path, task_name: str) -> str:
                self.added.append((uri, host_save_dir, task_name))
                return "8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "MediaBox" / "sub").mkdir(parents=True)
            hex_h = "8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1"
            b32_h = base64.b32encode(bytes.fromhex(hex_h)).decode("ascii")
            b_ded = self._make_backend(provider_id="qbittorrent", state_dir=root / "dl-dedup", pool_mount=pool_mount, driver=SameHashDrv())
            b_ded.create_task(source_uri=f"magnet:?xt=urn:btih:{hex_h}&dn=First.iso", save_path="/nas/pool0/u10001/data/MediaBox")
            for dup_u in (f"magnet:?xt=urn:btih:{hex_h}&dn=Copy2", f"magnet:?xt=urn:btih:{b32_h}&dn=B32", "https://93.184.216.34/same.torrent"):
                with self.assertRaises(SecurityBoundaryError) as ctx_d:
                    b_ded.create_task(source_uri=dup_u, save_path="/nas/pool0/u10001/data/MediaBox/sub")
                self.assertEqual((ctx_d.exception.code, ctx_d.exception.status), ("DUPLICATE_DOWNLOAD_TASK", 409))

    def test_unmounted_pool_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unmounted_stub = root / "unmounted-pool0"
            unmounted_stub.mkdir()
            b_unm = self._make_backend(provider_id="motrix", state_dir=root / "unm-st", pool_mount=unmounted_stub, driver=StubDownloadDriver(), require_pool_mount=True, mount_checker=lambda _p: False)
            self.assertFalse(b_unm.get_status()["poolReady"])
            with self.assertRaises(SecurityBoundaryError) as ctx_unm:
                b_unm.create_task(source_uri="https://93.184.216.34/a.iso", save_path="/nas/pool0/u10001/data/MediaLibrary")
            self.assertEqual((ctx_unm.exception.code, ctx_unm.exception.status, list(unmounted_stub.iterdir())), ("DATA_POOL_NOT_READY", 503, []))

    def test_snapshots_offload_and_persist_rollbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            media_dir = pool_mount / "u10001" / "data" / "MediaLibrary"
            (media_dir / "shards").mkdir(parents=True)
            snap_st = root / "snap-st"
            drv = StubDownloadDriver()
            b1 = self._make_backend(provider_id="qbittorrent", state_dir=snap_st, pool_mount=pool_mount, owner_id="u10001", driver=drv)
            t1 = b1.create_task(source_uri="https://93.184.216.34/rel-1.iso", save_path="/nas/pool0/u10001/data/MediaLibrary")
            self.assertTrue((snap_st / "snapshots" / f"{t1['id']}.json").is_file())
            self.assertLess((snap_st / "qbittorrent-state.json").stat().st_size, 32 * 1024)

            with self.subTest("unchanged_polled_task_skips_redundant_persists"):
                p_calls = [0]
                real_p = b1._persist_locked
                with mock.patch.object(b1, "_persist_locked", side_effect=lambda: (p_calls.__setitem__(0, p_calls[0] + 1), real_p())[1]):
                    drv.completion_by_gid["gid-1"] = {"engineCompleted": False, "status": "paused", "totalBytes": 100, "downloadedBytes": 20}
                    b1.get_status()
                    for _ in range(4):
                        b1.get_status()
                self.assertEqual(p_calls[0], 1)

            with self.subTest("capacity_precheck_and_post_add_delete_compensation"):
                cur_sz = (snap_st / "qbittorrent-state.json").stat().st_size
                with mock.patch.object(dl_create, "MAX_DOWNLOAD_STATE_BYTES", cur_sz + 10):
                    with self.assertRaises(SecurityBoundaryError) as ctx_cap:
                        b1.create_task(source_uri="https://93.184.216.34/over.iso", save_path="/nas/pool0/u10001/data/MediaLibrary")
                    self.assertEqual(ctx_cap.exception.code, "STATE_CAPACITY_EXCEEDED")
                with mock.patch.object(b1, "_persist_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        b1.create_task(source_uri="https://93.184.216.34/fail.iso", save_path="/nas/pool0/u10001/data/MediaLibrary")
                self.assertEqual(drv.actions[-1], ("gid-2", "delete"))

            with self.subTest("verified_265_file_offload_and_persist_rollback"):
                t_big = b1.create_task(source_uri="magnet:?xt=urn:btih:22334455667788990011aabbccddeeff00112233&dn=Big265", save_path="/nas/pool0/u10001/data/MediaLibrary")
                files_265 = [{"path": str(media_dir / "shards" / f"part-{i:04d}.bin"), "size": 1, "completedBytes": 1} for i in range(265)]
                for idx in range(265):
                    (media_dir / "shards" / f"part-{idx:04d}.bin").write_bytes(b"m")
                gid_big = next(t["engineGid"] for t in b1._state["tasks"] if t["id"] == t_big["id"])
                drv.completion_by_gid[gid_big] = {"engineCompleted": True, "totalBytes": 265, "downloadedBytes": 265, "files": files_265}
                with mock.patch.object(b1, "_persist_locked", side_effect=SecurityBoundaryError("STATE_CAPACITY_EXCEEDED", "cap", 409)):
                    with self.assertRaises(SecurityBoundaryError):
                        b1.get_status()
                self.assertTrue(next(t for t in b1.get_status()["tasks"] if t["id"] == t_big["id"])["serverConfirmedCompleted"])
                self.assertTrue((snap_st / "verified" / f"{t_big['id']}.json").is_file())
                self.assertLess((snap_st / "qbittorrent-state.json").stat().st_size, 16 * 1024)

            with self.subTest("enospc_rolls_back_limits_pause_and_delete"):
                with mock.patch.object(b1, "_persist_locked", side_effect=OSError(errno.ENOSPC, "full")):
                    with self.assertRaises(OSError):
                        b1.update_speed_limits(download_limit_mib=120, upload_limit_mib=40)
                    with self.assertRaises(OSError):
                        b1.mutate_task(task_id=t1["id"], action="pause")
                    with self.assertRaises(OSError):
                        b1.mutate_task(task_id=t1["id"], action="delete")

    def test_pending_tag_reaper_over_24h(self) -> None:
        self.assertGreaterEqual(MAX_CANCELLED_PENDING_ENTRIES, 1024)

        class PendDrv(StubDownloadDriver):
            def __init__(self) -> None:
                super().__init__(); self.resolved: dict[str, str] = {}; self.p_gids: list[str] = []
            def add_uri(self, uri: str, d: Path, n: str) -> str:
                self.added.append((uri, d, n)); g = f"pending-tag:xmhub-{len(self.added)}"; self.p_gids.append(g); return g
            def resolve_pending_gid(self, g: str) -> str:
                return self.resolved.get(g, g)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "MediaLibrary").mkdir(parents=True)
            p_drv, now_c = PendDrv(), [1_800_000_000.0]
            def open_backend():
                return self._make_backend(provider_id="qbittorrent", state_dir=root / "reap-st", pool_mount=pool_mount,
                                       driver=p_drv, wall_clock=lambda: now_c[0], start_reconciler=True,
                                       reconcile_poll_sec=0.03)

            def wait_deleted(gid):
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and (gid, "delete") not in p_drv.actions:
                    time.sleep(0.02)
                self.assertIn((gid, "delete"), p_drv.actions)

            target = "/nas/pool0/u10001/data/MediaLibrary"
            b_reap = open_backend()
            first = b_reap.create_task(source_uri="https://93.184.216.34/partial.torrent", save_path=target)
            b_reap.mutate_task(task_id=first["id"], action="delete", delete_with_files=True)
            marker = b_reap.cleanup_manifests_dir / f"{first['id']}.json"
            unlink = Path.unlink

            def deny_marker(path, *args, **kwargs):
                if path == marker:
                    raise PermissionError(errno.EACCES, "read-only artifact")
                return unlink(path, *args, **kwargs)

            with mock.patch.object(Path, "unlink", deny_marker):
                p_drv.resolved[p_drv.p_gids[0]] = "eeee" * 10
                wait_deleted("eeee" * 10)
                second = b_reap.create_task(source_uri="https://93.184.216.34/overnight.torrent", save_path=target)
                b_reap.mutate_task(task_id=second["id"], action="delete")
                now_c[0] += 90_000.0
                p_drv.resolved[p_drv.p_gids[-1]] = "ffff" * 10
                wait_deleted("ffff" * 10)
                b_reap.close()
                open_backend().close()
                self.assertTrue(marker.is_file())
            open_backend().close()
            self.assertFalse(marker.exists())

    def test_offline_pool_deferred_cleanup_manifest_and_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            off_st = root / "off-cm-st"
            off_dir = pool_mount / "u10001" / "data" / "OffPack"
            (off_dir / "shards").mkdir(parents=True)
            drv = StubDownloadDriver()
            b_off = self._make_backend(provider_id="motrix", state_dir=off_st, pool_mount=pool_mount, owner_id="u10001", driver=drv)
            t_off = b_off.create_task(source_uri="https://93.184.216.34/big-pack", save_path="/nas/pool0/u10001/data/OffPack")
            files_off = [{"path": str(off_dir / "shards" / f"part-{i:04d}.bin"), "size": 1, "completedBytes": 1} for i in range(265)]
            files_off[0].update(size=32, completedBytes=1)
            for idx in range(265):
                (off_dir / "shards" / f"part-{idx:04d}.bin").write_bytes(b"m")
            gid_o = next(t["engineGid"] for t in b_off._state["tasks"] if t["id"] == t_off["id"])
            drv.completion_by_gid[gid_o] = {"engineCompleted": False, "totalBytes": 265, "downloadedBytes": 20, "files": files_off}
            pool_away = root / "pool_away"
            pool_mount.rename(pool_away)
            self.assertTrue(b_off.mutate_task(task_id=t_off["id"], action="delete", delete_with_files=True).get("deferredFileCleanup"))
            self.assertTrue((off_st / "cleanup_manifests" / f"{t_off['id']}.json").is_file())
            # No identity could be captured offline, even for an incomplete file.
            (pool_away / "u10001/data/OffPack/shards/part-0000.bin").write_bytes(b"replacement")
            pool_away.rename(pool_mount)
            b_rem = self._make_backend(provider_id="motrix", state_dir=off_st, pool_mount=pool_mount, owner_id="u10001", driver=drv)
            self.assertEqual(b_rem._state["pendingFileCleanup"], [])
            self.assertEqual((off_dir / "shards" / "part-0001.bin").read_bytes(), b"m")
            self.assertEqual((off_dir / "shards" / "part-0000.bin").read_bytes(), b"replacement")

            with mock.patch.object(dl_cancel, "MAX_CLEANUP_MANIFEST_BYTES", 512):
                b_rem._save_task_cleanup_manifest_locked("qb-task-trunc01", {"engineCompleted": False, "downloadedBytes": 10, "files": [{"path": f"i-{i:03d}.bin", "size": 10, "completedBytes": 5} for i in range(40)]})
                self.assertLessEqual((off_st / "cleanup_manifests" / "qb-task-trunc01.json").stat().st_size, 512)


if __name__ == "__main__":
    unittest.main()
