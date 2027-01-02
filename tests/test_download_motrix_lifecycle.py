"""Motrix download cancel, watcher handoff, magnet followedBy, and temp/dedup tests."""

from __future__ import annotations

import base64
import errno
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from collections import namedtuple
from http import HTTPStatus
from pathlib import Path
from typing import Any
from unittest import mock

import hub.services.download_service as dl_mod
from hub.notification_reporter import HubNotificationReporter
from hub.notifications import InternalNotificationServer, NotificationCenter
from hub.security import SecurityBoundaryError, atomic_write_private_bytes, atomic_write_private_json
from hub.services.download_service import (
    MANAGED_CONTAINER_LABEL_KEY,
    MANAGED_PROVIDER_LABEL_KEY,
    MAX_CANCELLED_PENDING_ENTRIES,
    DownloadBackend,
    DownloadHTTPServer,
    MotrixServerRpcDriver,
    QbittorrentWebApiDriver,
    build_default_download_driver,
    run_download_cli,
    validate_engine_image_ref,
    validate_rfc1918_bridge_cidr,
)
from tests._download_fixtures import (
    DownloadTestCase,
    MotrixRpcMock,
    StubDownloadDriver,
    bootstrap_http_tokens as _bootstrap_http_tokens,
    fake_container_command as _fake_container_command,
    http_req as _http_req,
    make_valid_torrent as _make_valid_torrent,
)
from tests._helpers import MockHTTPRequest, MockHTTPResponse, MockHTTPServer, start_test_server

_NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


class DownloadMotrixLifecycleTest(DownloadTestCase):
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
            with mock.patch.object(dl_mod, "MAX_TASK_SNAPSHOT_BYTES", 64):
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
            watch = dl_mod.MOTRIX_BTIH_WATCH_PREFIX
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
            with mock.patch.object(dl_mod, "MAX_CANCELLED_PENDING_ENTRIES", 1):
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
            with mock.patch.object(dl_mod, "MAX_CANCELLED_PENDING_ENTRIES", 4):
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
                         "pendingGid":dl_mod.PENDING_TAG_PREFIX + "tag","resolvedGid":"busy","cancelledAt":90}
                if watch:
                    entry.update(pendingGid=dl_mod.MOTRIX_BTIH_WATCH_PREFIX + "1"*40, expiresAt=120)
                backend._state["cancelledPending"] = [entry]
                backend._save_task_cleanup_manifest_locked(entry["id"], drv.completion_by_gid["busy"])
                backend.get_status()
                self.assertTrue(backend._state["cancelledPending"])
                clock[0] = 200
                with mock.patch.object(dl_mod, "_dl_log") as log:
                    backend.get_status()
                self.assertIn(mock.call(backend.provider_id, dl_mod.logging.WARNING, "cancel_scope_expired_files_kept",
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

    def test_motrix_magnet_followedby_cleanup_and_rebind(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pool_mount = root / "pool0"
            media_dir = pool_mount / "u10001" / "data" / "MediaLibrary"
            media_dir.mkdir(parents=True)
            existing = media_dir / "existing.mkv"
            existing.write_bytes(b"keep-me")
            tok_file = root / "mx.tok"
            atomic_write_private_bytes(tok_file, b"mx-op-tok")

            rpc = MotrixRpcMock().start()
            self.addCleanup(rpc.stop)
            motrix_tasks, motrix_files, rpc_actions = rpc.tasks, rpc.files, rpc.rpc_actions
            base_url = rpc.url
            now = [1000]
            mx_drv = MotrixServerRpcDriver(api_url=base_url, operator_token_file=tok_file)
            mx = self._make_backend(
                provider_id="motrix",
                state_dir=root / "mx-st",
                pool_mount=pool_mount,
                driver=mx_drv,
                wall_clock=lambda: now[0],
            )

            with self.subTest("direct_delete_removes_split_bt_task_and_partial_files"):
                btih1 = "aa11" * 10
                t1 = mx.create_task(
                    source_uri=f"magnet:?xt=urn:btih:{btih1}&dn=MoviePack",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                bt_dir = media_dir / btih1
                bt_dir.mkdir()
                (bt_dir / "meta.dat").write_bytes(b"tmp")
                unrelated = bt_dir / "personal.txt"
                unrelated.write_bytes(b"personal file")
                torrent_meta = media_dir / f"{btih1}.torrent"
                torrent_meta.write_bytes(b"d8:announce0:e")
                pack_dir = media_dir / "MoviePack"
                pack_dir.mkdir()
                part_file = pack_dir / "part.mkv"
                part_aria2 = pack_dir / "part.mkv.aria2"
                part_file.write_bytes(b"partial-bt")
                part_aria2.write_bytes(b"aria2-ctrl")
                motrix_tasks["mtx-bt-1"] = {
                    "id": "mtx-bt-1",
                    "type": "bt",
                    "kind": "bt",
                    "infoHash": btih1,
                    "saveDir": str(media_dir),
                    "diskPath": str(bt_dir),
                    "status": "downloading",
                    "transitionPhase": "idle",
                    "totalBytes": 2048,
                    "downloadedBytes": 512,
                    "downloadSpeed": 128,
                }
                (pack_dir / "done").write_bytes(b"complete")
                (pack_dir / "unknown").write_bytes(b"unknown")
                motrix_files["mtx-bt-1"] = [
                    {"path": "MoviePack/done", "size": 8, "completedBytes": 8},
                    {"path": "MoviePack/unknown", "size": 8},
                    {"index": 0, "path": "MoviePack/part.mkv", "size": 2048, "selected": True, "completedBytes": 512}
                ]

                rpc_actions.clear()
                del_res = mx.mutate_task(task_id=t1["id"], action="delete", delete_with_files=True)
                self.assertEqual(del_res["deletedTaskId"], t1["id"])
                self.assertEqual(motrix_tasks, {})
                removed_ids = {p["taskId"] for ch, p in rpc_actions if ch == "command:removeTask"}
                self.assertEqual(removed_ids, {"mtx-1", "mtx-bt-1"})
                self.assertFalse(part_file.exists())
                self.assertFalse(part_aria2.exists())
                self.assertEqual((pack_dir / "done").read_bytes(), b"complete")
                self.assertEqual((pack_dir / "unknown").read_bytes(), b"unknown")
                self.assertFalse(torrent_meta.exists())
                self.assertEqual(unrelated.read_bytes(), b"personal file")
                self.assertTrue((bt_dir / "meta.dat").exists())
                self.assertEqual(existing.read_bytes(), b"keep-me")

            with self.subTest("status_rebinds_followed_bt_task_and_routes_actions"):
                now[0] += 60
                btih2 = "bb22" * 10
                t2 = mx.create_task(
                    source_uri=f"magnet:?xt=urn:btih:{btih2}&dn=FollowedPack",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                self.assertEqual(mx._state["tasks"][0]["engineGid"], "mtx-2")
                motrix_tasks["mtx-bt-2"] = {
                    "id": "mtx-bt-2",
                    "type": "bt",
                    "kind": "bt",
                    "infoHash": btih2,
                    "saveDir": str(media_dir),
                    "status": "downloading",
                    "transitionPhase": "idle",
                    "totalBytes": 4096,
                    "downloadedBytes": 1024,
                    "downloadSpeed": 512,
                }
                motrix_files["mtx-bt-2"] = [
                    {"index": 0, "path": "FollowedPack/video.bin", "size": 4096, "selected": True, "completedBytes": 1024}
                ]
                rpc_actions.clear()
                status = mx.get_status()
                self.assertEqual(status["tasks"][0]["percent"], 25)
                self.assertEqual(mx._state["tasks"][0]["engineGid"], "mtx-bt-2")
                self.assertNotIn("mtx-2", motrix_tasks)
                self.assertIn("mtx-bt-2", motrix_tasks)
                rpc_actions.clear()
                mx.mutate_task(task_id=t2["id"], action="pause")
                mx.mutate_task(task_id=t2["id"], action="resume")
                self.assertIn(("command:pauseTask", "mtx-bt-2"), rpc_actions)
                self.assertIn(("command:resumeTask", "mtx-bt-2"), rpc_actions)
                mx.mutate_task(task_id=t2["id"], action="delete", delete_with_files=False)

            with self.subTest("post_delete_watch_catches_late_bt_task_and_readd_clears_watch"):
                now[0] += 60
                btih3 = "cc33" * 10
                t3 = mx.create_task(
                    source_uri=f"magnet:?xt=urn:btih:{btih3}&dn=LateAdopted",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                mx.mutate_task(task_id=t3["id"], action="delete", delete_with_files=True)
                watch_gid = f"{dl_mod.MOTRIX_BTIH_WATCH_PREFIX}{btih3}"
                self.assertTrue(any(c.get("pendingGid") == watch_gid for c in mx._state.get("cancelledPending") or []))

                late_dir = media_dir / "LateAdopted"
                late_dir.mkdir()
                late_file = late_dir / "late.bin"
                late_aria2 = late_dir / "late.bin.aria2"
                late_file.write_bytes(b"")
                late_aria2.write_bytes(b"aria")
                motrix_tasks["mtx-bt-late"] = {
                    "id": "mtx-bt-late",
                    "type": "bt",
                    "kind": "bt",
                    "infoHash": btih3,
                    "saveDir": str(media_dir),
                    "status": "downloading",
                    "transitionPhase": "idle",
                    "totalBytes": 1024,
                    "downloadedBytes": 0,
                    "downloadSpeed": 0,
                }
                motrix_files["mtx-bt-late"] = [
                    {"index": 0, "path": "LateAdopted/late.bin", "size": 1024, "selected": True, "completedBytes": 0}
                ]
                mx.get_status()
                self.assertNotIn("mtx-bt-late", motrix_tasks)
                self.assertFalse(late_file.exists())
                self.assertFalse(late_aria2.exists())
                self.assertFalse(late_dir.exists())

                t3_readd = mx.create_task(
                    source_uri=f"magnet:?xt=urn:btih:{btih3}&dn=LateAdopted",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                self.assertFalse(any(c.get("pendingGid") == watch_gid for c in mx._state.get("cancelledPending") or []))
                readd_gid = mx._state["tasks"][0]["engineGid"]
                motrix_tasks[readd_gid]["type"] = "bt"
                motrix_tasks[readd_gid]["downloadedBytes"] = 256
                motrix_tasks[readd_gid]["totalBytes"] = 1024
                after_readd = mx.get_status()
                self.assertEqual(len(after_readd["tasks"]), 1)
                self.assertEqual(after_readd["tasks"][0]["id"], t3_readd["id"])
                self.assertIn(readd_gid, motrix_tasks)

    def test_motrix_http_incomplete_temp_and_dedup_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pool_mount = root / "pool0"
            media_dir = pool_mount / "u10001" / "data" / "MediaLibrary"
            media_dir.mkdir(parents=True)
            existing_iso = media_dir / "file.iso"
            existing_iso.write_bytes(b"existing-iso")
            tok_file = root / "mx.tok"
            atomic_write_private_bytes(tok_file, b"mx-op-tok")
            def _on_http_create(tid, sp, _uri, _btih, n):
                dedup_name = f"file ({n}).iso"
                dedup_disk = Path(sp["saveDir"]) / f"{dedup_name}.motrix"
                rpc.files[tid] = [{"index": 0, "path": dedup_name, "size": 4096, "selected": True, "completedBytes": 0}]
                return {
                    "id": tid, "type": "direct", "kind": "direct", "saveDir": sp["saveDir"],
                    "diskPath": str(dedup_disk), "finalName": dedup_name, "status": "downloading",
                    "transitionPhase": "idle", "totalBytes": 4096, "downloadedBytes": 0, "downloadSpeed": 0,
                }

            rpc = MotrixRpcMock(auth_token=None, id_prefix="mx-http", on_create=_on_http_create).start()
            self.addCleanup(rpc.stop)
            motrix_tasks, motrix_files = rpc.tasks, rpc.files
            base_url = rpc.url
            mx = self._make_backend(
                provider_id="motrix",
                state_dir=root / "mx-http",
                pool_mount=pool_mount,
                driver=MotrixServerRpcDriver(api_url=base_url, operator_token_file=tok_file),
            )

            temp_motrix = media_dir / "file (1).iso.motrix"
            temp_aria2 = media_dir / "file (1).iso.motrix.aria2"

            t_keep = mx.create_task(
                source_uri="https://93.184.216.34/file.iso",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            temp_motrix.write_bytes(b"")
            temp_aria2.write_bytes(b"aria-seg")
            mx.mutate_task(task_id=t_keep["id"], action="delete", delete_with_files=False)
            self.assertTrue(temp_motrix.exists())
            self.assertTrue(temp_aria2.exists())
            self.assertEqual(existing_iso.read_bytes(), b"existing-iso")

            t_del = mx.create_task(
                source_uri="https://93.184.216.34/file.iso",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            temp_motrix_2 = media_dir / "file (2).iso.motrix"
            temp_aria2_2 = media_dir / "file (2).iso.motrix.aria2"
            temp_motrix_2.write_bytes(b"")
            temp_aria2_2.write_bytes(b"aria-seg-2")
            mx.mutate_task(task_id=t_del["id"], action="delete", delete_with_files=True)
            self.assertFalse(temp_motrix_2.exists())
            self.assertFalse(temp_aria2_2.exists())
            self.assertTrue(temp_motrix.exists())
            self.assertEqual(existing_iso.read_bytes(), b"existing-iso")
            self.assertFalse(mx._task_cleanup_manifest_file(t_del["id"]).exists())
            self.assertFalse(mx._task_snapshot_file(t_del["id"]).exists())


if __name__ == "__main__":
    unittest.main()
