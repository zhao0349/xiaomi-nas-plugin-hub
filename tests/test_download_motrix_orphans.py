"""Motrix orphan detection, reconciled BT successor, and concurrent delete tests."""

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


class DownloadMotrixOrphansTest(DownloadTestCase):
    def test_motrix_orphan_detection_and_one_click_clear(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pool_mount = root / "pool0"
            media_dir = pool_mount / "u10001" / "data" / "MediaLibrary"
            media_dir.mkdir(parents=True)
            user_keep = media_dir / "user-keep.mkv"
            user_keep.write_bytes(b"user-keep")
            pre_leftover_iso = media_dir / "leftover.iso"
            pre_leftover_iso.write_bytes(b"user-complete-iso")
            finished_mkv = media_dir / "finished.mkv"
            finished_mkv.write_bytes(b"orphan-completed-file")

            tok_file = root / "mx.tok"
            atomic_write_private_bytes(tok_file, b"mx-op-tok")

            def _on_orphan_create(tid, sp, _uri, btih, _n):
                return {
                    "id": tid, "type": "bt" if btih else "direct", "kind": "bt" if btih else "direct",
                    "infoHash": btih, "saveDir": sp["saveDir"], "finalName": "ActivePack",
                    "status": "downloading", "transitionPhase": "idle",
                    "totalBytes": 2048, "downloadedBytes": 256, "downloadSpeed": 64,
                }

            rpc = MotrixRpcMock(id_prefix="mtx-tracked", on_create=_on_orphan_create).start()
            self.addCleanup(rpc.stop)
            motrix_tasks, motrix_files = rpc.tasks, rpc.files
            eng_url = rpc.url

            mx = self._make_backend(
                provider_id="motrix",
                state_dir=root / "mx-orphan-st",
                pool_mount=pool_mount,
                driver=MotrixServerRpcDriver(api_url=eng_url, operator_token_file=tok_file),
            )

            ui_dir = root / "mx-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            http_srv = DownloadHTTPServer(("127.0.0.1", 0), backend=mx, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
            start_test_server(http_srv)
            self.addCleanup(http_srv.server_close)
            self.addCleanup(http_srv.shutdown)
            base, get_h, post_h = _bootstrap_http_tokens(http_srv.server_address[1], "motrix")

            # Clean state -> orphanTasks must be empty
            st_empty, payload_empty = _http_req(f"{base}/api/status?filter=all", get_h)
            self.assertEqual(st_empty, 200)
            self.assertEqual(payload_empty["orphanTasks"], [])

            # Tracked active Hub task
            active_btih = "9988" * 10
            mx.create_task(
                source_uri=f"magnet:?xt=urn:btih:{active_btih}&dn=ActivePack",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            active_dir = media_dir / "ActivePack"
            active_dir.mkdir()
            active_ep = active_dir / "ep.mkv"
            active_ep_aria2 = active_dir / "ep.mkv.aria2"
            active_ep.write_bytes(b"active-data")
            active_ep_aria2.write_bytes(b"active-ctrl")
            motrix_files["mtx-tracked-1"] = [
                {"index": 0, "path": "ActivePack/ep.mkv", "size": 2048, "selected": True, "completedBytes": 256}
            ]

            # Untracked orphans (incomplete BT, incomplete HTTP, completed, and soft-removed)
            orphan_btih = "1234" * 10
            orphan_dir = media_dir / "OrphanPack"
            orphan_dir.mkdir()
            orphan_part = orphan_dir / "part.mkv"
            orphan_part_aria2 = orphan_dir / "part.mkv.aria2"
            orphan_part.write_bytes(b"orphan-partial")
            orphan_part_aria2.write_bytes(b"orphan-aria2")
            orphan_torrent = media_dir / f"{orphan_btih}.torrent"
            orphan_torrent.write_bytes(b"d8:announce0:e")
            motrix_tasks["orphan-bt-1"] = {
                "id": "orphan-bt-1",
                "type": "bt",
                "kind": "bt",
                "infoHash": orphan_btih,
                "saveDir": str(media_dir),
                "finalName": "OrphanPack",
                "status": "downloading",
                "transitionPhase": "idle",
                "totalBytes": 4096,
                "downloadedBytes": 512,
                "downloadSpeed": 1024,
            }
            motrix_files["orphan-bt-1"] = [
                {"index": 0, "path": "OrphanPack/part.mkv", "size": 4096, "selected": True, "completedBytes": 512}
            ]

            orphan_iso_motrix = media_dir / "leftover.iso.motrix"
            orphan_iso_motrix_aria2 = media_dir / "leftover.iso.motrix.aria2"
            orphan_iso_motrix.write_bytes(b"")
            orphan_iso_motrix_aria2.write_bytes(b"http-aria2")
            motrix_tasks["orphan-http-1"] = {
                "id": "orphan-http-1",
                "type": "direct",
                "kind": "direct",
                "infoHash": "",
                "saveDir": str(media_dir),
                "diskPath": str(orphan_iso_motrix),
                "finalName": "leftover.iso",
                "status": "downloading",
                "transitionPhase": "idle",
                "totalBytes": 8192,
                "downloadedBytes": 0,
                "downloadSpeed": 0,
            }
            motrix_files["orphan-http-1"] = [
                {"index": 0, "path": "leftover.iso", "size": 8192, "selected": True, "completedBytes": 0}
            ]

            motrix_tasks["orphan-done-1"] = {
                "id": "orphan-done-1",
                "type": "direct",
                "kind": "direct",
                "infoHash": "",
                "saveDir": str(media_dir),
                "finalName": "finished.mkv",
                "status": "completed",
                "transitionPhase": "idle",
                "totalBytes": 21,
                "downloadedBytes": 21,
                "downloadSpeed": 0,
            }
            motrix_files["orphan-done-1"] = [
                {"index": 0, "path": "finished.mkv", "size": 21, "selected": True, "completedBytes": 21}
            ]

            motrix_tasks["orphan-gone"] = {
                "id": "orphan-gone",
                "type": "bt",
                "kind": "bt",
                "infoHash": "abcd" * 10,
                "saveDir": str(media_dir),
                "finalName": "RemovedItem",
                "status": "removed",
                "transitionPhase": "idle",
                "totalBytes": 100,
                "downloadedBytes": 0,
                "downloadSpeed": 0,
            }

            st_detected, payload_detected = _http_req(f"{base}/api/status?filter=all", get_h)
            self.assertEqual(st_detected, 200)
            detected_ids = [item["engineTaskId"] for item in payload_detected["orphanTasks"]]
            self.assertEqual(detected_ids, ["orphan-bt-1", "orphan-http-1", "orphan-done-1"])

            st_bad, _ = _http_req(f"{base}/api/tasks/orphans/clear", post_h, {"deleteTempFiles": "yes"})
            self.assertEqual(st_bad, 400)

            st_clr, clr_body = _http_req(f"{base}/api/tasks/orphans/clear", post_h, {"deleteTempFiles": True})
            self.assertEqual(st_clr, 200)
            self.assertTrue(clr_body["ok"])
            self.assertEqual(clr_body["clearedCount"], 3)
            self.assertEqual(clr_body["orphanTasks"], [])
            self.assertEqual(clr_body["cleanedFilesCount"], 4)
            self.assertFalse(clr_body["tempCleanupSkipped"])

            # Tracked task remains active on both Motrix and disk
            self.assertIn("mtx-tracked-1", motrix_tasks)
            self.assertNotIn("orphan-bt-1", motrix_tasks)
            self.assertNotIn("orphan-http-1", motrix_tasks)
            self.assertNotIn("orphan-done-1", motrix_tasks)
            self.assertEqual(active_ep.read_bytes(), b"active-data")
            self.assertEqual(active_ep_aria2.read_bytes(), b"active-ctrl")

            # Orphan temps cleaned while preexisting/completed files stay intact
            self.assertEqual(orphan_part.read_bytes(), b"orphan-partial")
            self.assertFalse(orphan_part_aria2.exists())
            self.assertTrue(orphan_dir.exists())
            self.assertFalse(orphan_torrent.exists())
            self.assertFalse(orphan_iso_motrix.exists())
            self.assertFalse(orphan_iso_motrix_aria2.exists())
            self.assertEqual(user_keep.read_bytes(), b"user-keep")
            self.assertEqual(pre_leftover_iso.read_bytes(), b"user-complete-iso")
            self.assertEqual(finished_mkv.read_bytes(), b"orphan-completed-file")

            # Post-clear 30s watch registered for BT orphan hash
            watch_gid = f"{dl_mod.MOTRIX_BTIH_WATCH_PREFIX}{orphan_btih}"
            self.assertTrue(any(c.get("pendingGid") == watch_gid for c in mx._state.get("cancelledPending") or []))

            # qBittorrent backend without list_engine_tasks reports empty orphanTasks
            qb = self._make_backend(
                provider_id="qbittorrent",
                state_dir=root / "qb-st",
                pool_mount=pool_mount,
                driver=StubDownloadDriver(),
            )
            self.assertEqual(qb.get_status()["orphanTasks"], [])

            # Task API rejects Windows-illegal or case-conflicting new destination segments
            with self.assertRaises(SecurityBoundaryError) as ctx_dl_nul:
                qb.create_task(
                    source_uri="https://mirrors.example.com/debian.iso",
                    save_path="/nas/pool0/u10001/data/NUL",
                )
            self.assertEqual((ctx_dl_nul.exception.code, ctx_dl_nul.exception.status), ("INVALID_SUBFOLDER_NAME", 400))
            with self.assertRaises(SecurityBoundaryError) as ctx_dl_case:
                qb.create_task(
                    source_uri="https://mirrors.example.com/debian.iso",
                    save_path="/nas/pool0/u10001/data/medialibrary",
                )
            self.assertEqual((ctx_dl_case.exception.code, ctx_dl_case.exception.status), ("SUBFOLDER_CASE_CONFLICT", 409))

    def test_motrix_reconciled_bt_successor_not_reported_as_orphan_or_deleted_twice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            media_dir = pool_mount / "u10001" / "data" / "MediaLibrary"
            media_dir.mkdir(parents=True)
            tok_file = root / "mx.tok"
            atomic_write_private_bytes(tok_file, b"mx-op-tok")

            def _on_strict_create(tid, sp, _uri, btih, n):
                return {
                    "id": tid, "type": "bt" if btih else "direct", "kind": "bt" if btih else "direct",
                    "infoHash": btih, "saveDir": sp["saveDir"], "finalName": f"item-{n}",
                    "status": "downloading", "transitionPhase": "idle",
                    "totalBytes": 1000, "downloadedBytes": 100, "downloadSpeed": 50,
                }

            eng_srv = MotrixRpcMock(auth_token=None, strict_remove=True, on_create=_on_strict_create).start()
            self.addCleanup(eng_srv.stop)
            motrix_tasks, remove_calls = eng_srv.tasks, eng_srv.remove_calls

            mx = self._make_backend(
                provider_id="motrix",
                state_dir=root / "mx-bt-succ-st",
                pool_mount=pool_mount,
                driver=MotrixServerRpcDriver(
                    api_url=eng_srv.url,
                    operator_token_file=tok_file,
                ),
            )

            # Keep one active task so reconciliation always fetches prefetched_tasks
            mx.create_task(
                source_uri="https://downloads.example.com/keep.bin",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            cancelled_btih = "5566" * 10
            t_bt = mx.create_task(
                source_uri=f"magnet:?xt=urn:btih:{cancelled_btih}&dn=CancelledPack",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            # Delete the BT task -> creates MOTRIX_BTIH_WATCH_PREFIX entry in cancelledPending
            mx.mutate_task(task_id=t_bt["id"], action="delete")

            # Case 1: BT successor appears; get_status deletes it during reconciliation and must NOT report it as orphan
            motrix_tasks["mtx-successor-1"] = {
                "id": "mtx-successor-1",
                "type": "bt",
                "kind": "bt",
                "infoHash": cancelled_btih,
                "saveDir": str(media_dir),
                "finalName": "CancelledPack",
                "status": "downloading",
                "transitionPhase": "idle",
                "totalBytes": 2000,
                "downloadedBytes": 0,
                "downloadSpeed": 0,
            }
            st = mx.get_status()
            self.assertNotIn("mtx-successor-1", motrix_tasks)
            self.assertEqual(st["orphanTasks"], [])
            self.assertEqual(remove_calls.count("mtx-successor-1"), 1)

            # Case 2: Another BT successor appears; clear_orphan_tasks must NOT attempt to delete it twice
            motrix_tasks["mtx-successor-2"] = {
                "id": "mtx-successor-2",
                "type": "bt",
                "kind": "bt",
                "infoHash": cancelled_btih,
                "saveDir": str(media_dir),
                "finalName": "CancelledPack",
                "status": "downloading",
                "transitionPhase": "idle",
                "totalBytes": 2000,
                "downloadedBytes": 0,
                "downloadSpeed": 0,
            }
            cleared = mx.clear_orphan_tasks(delete_temp_files=False)
            self.assertTrue(cleared["ok"])
            self.assertEqual(cleared["clearedCount"], 0)
            self.assertEqual(cleared["orphanTasks"], [])
            self.assertNotIn("mtx-successor-2", motrix_tasks)
            self.assertEqual(remove_calls.count("mtx-successor-2"), 1)

    def test_motrix_concurrent_delete_and_orphan_clear_do_not_expose_stale_orphans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            media_dir = pool_mount / "u10001" / "data" / "MediaLibrary"
            media_dir.mkdir(parents=True)

            class GatedMotrixDriver(StubDownloadDriver):
                def __init__(self) -> None:
                    super().__init__()
                    self.tasks_lock = threading.Lock()
                    self.engine_tasks: dict[str, dict[str, Any]] = {}
                    self.gate_first_list = False
                    self.list_started = threading.Event()
                    self.list_release = threading.Event()
                    self.list_calls = 0

                def list_engine_tasks(self) -> list[dict[str, Any]]:
                    with self.tasks_lock:
                        self.list_calls += 1
                        snapshot = [dict(v) for v in self.engine_tasks.values()]
                        should_gate = self.gate_first_list
                        if should_gate:
                            self.gate_first_list = False
                    if should_gate:
                        self.list_started.set()
                        self.list_release.wait(timeout=5.0)
                    return snapshot

                def query_tasks_batch(
                    self,
                    engine_gids: list[str],
                    *,
                    prefetched_tasks: list[dict[str, Any]] | None = None,
                ) -> dict[str, dict[str, Any]]:
                    listed = prefetched_tasks if prefetched_tasks is not None else self.list_engine_tasks()
                    by_id = {str(item["id"]): item for item in listed if isinstance(item, dict)}
                    out: dict[str, dict[str, Any]] = {}
                    for gid in engine_gids:
                        item = by_id.get(gid)
                        if item is None:
                            continue
                        out[gid] = {
                            "engineCompleted": False,
                            "status": str(item.get("status") or "downloading"),
                            "totalBytes": int(item.get("totalBytes") or 0),
                            "downloadedBytes": int(item.get("downloadedBytes") or 0),
                            "downloadSpeed": int(item.get("downloadSpeed") or 0),
                            "uploadSpeed": 0,
                            "files": [],
                        }
                    return out

                def add_uri(self, uri: str, save_dir: str, task_name: str) -> str:
                    gid = super().add_uri(uri, save_dir, task_name)
                    with self.tasks_lock:
                        self.engine_tasks[gid] = {
                            "id": gid,
                            "type": "http",
                            "status": "downloading",
                            "totalBytes": 1000,
                            "downloadedBytes": 150,
                            "downloadSpeed": 100,
                            "finalName": task_name,
                        }
                    return gid

                def apply_action(self, engine_gid: str, action: str) -> None:
                    super().apply_action(engine_gid, action)
                    if action == "delete":
                        with self.tasks_lock:
                            self.engine_tasks.pop(engine_gid, None)

            drv = GatedMotrixDriver()
            mx = self._make_backend(
                provider_id="motrix",
                state_dir=root / "mx-stale-orphan-st",
                pool_mount=pool_mount,
                driver=drv,
            )

            t1 = mx.create_task(
                source_uri="https://downloads.example.com/one.bin",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            t2 = mx.create_task(
                source_uri="https://downloads.example.com/two.bin",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            # Advance t2 to 60% in engine
            with mx._lock:
                t2_gid = next(str(t["engineGid"]) for t in mx._state["tasks"] if t["id"] == t2["id"])
            with drv.tasks_lock:
                drv.engine_tasks[t2_gid]["downloadedBytes"] = 600

            # Case 1: Concurrent normal HTTP task deletion while get_status is mid-flight
            drv.gate_first_list = True
            drv.list_started.clear()
            drv.list_release.clear()
            poll_result: dict[str, Any] = {}
            poll_errors: list[BaseException] = []

            def run_poll() -> None:
                try:
                    poll_result["status"] = mx.get_status()
                except BaseException as exc:  # pragma: no cover
                    poll_errors.append(exc)

            th = threading.Thread(target=run_poll)
            th.start()
            try:
                self.assertTrue(drv.list_started.wait(timeout=3.0))

                # Delete t1 while poll holds the pre-delete engine list snapshot
                mx.mutate_task(task_id=t1["id"], action="delete")
            finally:
                drv.list_release.set()
                th.join(timeout=5.0)
            self.assertFalse(th.is_alive())
            self.assertEqual(poll_errors, [])
            st1 = poll_result["status"]
            self.assertEqual(st1["orphanTasks"], [])
            self.assertEqual([t["id"] for t in st1["tasks"]], [t2["id"]])
            self.assertEqual(st1["tasks"][0]["percent"], 60)

            # Case 2: Concurrent clear_orphan_tasks while get_status is mid-flight
            with drv.tasks_lock:
                drv.engine_tasks["mtx-orphan-99"] = {
                    "id": "mtx-orphan-99",
                    "type": "http",
                    "status": "downloading",
                    "totalBytes": 500,
                    "downloadedBytes": 100,
                    "downloadSpeed": 50,
                    "finalName": "orphan.bin",
                }
            drv.gate_first_list = True
            drv.list_started.clear()
            drv.list_release.clear()
            poll_result.clear()

            th2 = threading.Thread(target=run_poll)
            th2.start()
            try:
                self.assertTrue(drv.list_started.wait(timeout=3.0))

                cleared = mx.clear_orphan_tasks(delete_temp_files=False)
                self.assertTrue(cleared["ok"])
                self.assertEqual(cleared["clearedCount"], 1)
                self.assertEqual(cleared["orphanTasks"], [])
            finally:
                drv.list_release.set()
                th2.join(timeout=5.0)
            self.assertFalse(th2.is_alive())
            self.assertEqual(poll_errors, [])
            st2 = poll_result["status"]
            self.assertEqual(st2["orphanTasks"], [])


if __name__ == "__main__":
    unittest.main()
