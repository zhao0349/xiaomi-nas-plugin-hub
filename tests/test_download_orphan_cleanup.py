"""Motrix magnet followedBy, incomplete temp cleanup, and orphan detection tests."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from typing import Any

from shared.plugin_families.downloader.http_server import DownloadHTTPServer
from shared.plugin_families.downloader.validation import MOTRIX_BTIH_WATCH_PREFIX, _extract_btih_hex
from shared.plugin_runtime.security_io import SecurityBoundaryError, atomic_write_private_bytes
from tests._helpers import MockHTTPRequest, MockHTTPResponse, MockHTTPServer, start_test_server
from tests.helpers.download_fixtures import (
    DownloadBackendTestCase,
    StubDownloadDriver,
    _bootstrap_http_tokens,
    _http_req,
)
from xmhub_motrix.driver import MotrixServerRpcDriver


class DownloadOrphanCleanupTest(DownloadBackendTestCase):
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

            motrix_tasks: dict[str, dict[str, Any]] = {}
            motrix_files: dict[str, list[dict[str, Any]]] = {}
            rpc_actions: list[tuple[str, Any]] = []
            seq = [0]

            def _bt_rpc(req: MockHTTPRequest) -> Any:
                if req.headers.get("Authorization") != "Bearer mx-op-tok":
                    return (401, {"error": "unauthorized"})
                args = list(req.json().get("args") or [])
                if req.path.startswith("/rpc/command/"):
                    ch = urllib.parse.unquote(req.path.removeprefix("/rpc/command/"))
                    rpc_actions.append((ch, args[0] if args else None))
                    if ch == "command:createTask":
                        seq[0] += 1
                        sp = args[0]
                        tid = f"mtx-{seq[0]}"
                        payload = sp.get("payload") if isinstance(sp.get("payload"), dict) else {}
                        uri = str(payload.get("uri") or (sp.get("uris") or [""])[0])
                        btih = _extract_btih_hex(uri) or ""
                        motrix_tasks[tid] = {
                            "id": tid,
                            "type": "magnet" if btih else "direct",
                            "kind": "bt" if btih else "direct",
                            "infoHash": btih,
                            "saveDir": sp["saveDir"],
                            "status": "downloading",
                            "transitionPhase": "following" if btih else "idle",
                            "totalBytes": 0 if btih else 1024,
                            "downloadedBytes": 0,
                            "downloadSpeed": 0,
                        }
                        return {"outcome": "created", "gid": tid, "taskId": tid}
                    if ch == "command:pauseTask" and args[0] in motrix_tasks:
                        motrix_tasks[args[0]]["status"] = "paused"
                    if ch == "command:removeTask":
                        motrix_tasks.pop(str(args[0].get("taskId") or ""), None)
                    return {"ok": True}
                ch = urllib.parse.unquote(req.path.removeprefix("/rpc/query/"))
                if ch == "query:listTasks":
                    return list(motrix_tasks.values())
                tid = str(args[0])
                if ch == "query:getTaskDetail":
                    return motrix_tasks.get(tid)
                if ch == "query:getTaskFiles":
                    return motrix_files.get(tid, [])
                return (404, b"")

            srv = MockHTTPServer({("POST", "/rpc/command/*"): _bt_rpc, ("POST", "/rpc/query/*"): _bt_rpc}).start()
            self.addCleanup(srv.stop)
            base_url = srv.url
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
                watch_gid = f"{MOTRIX_BTIH_WATCH_PREFIX}{btih3}"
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

            motrix_tasks: dict[str, dict[str, Any]] = {}
            motrix_files: dict[str, list[dict[str, Any]]] = {}
            seq = [0]

            def _http_rpc(req: MockHTTPRequest) -> Any:
                args = list(req.json().get("args") or [])
                if req.path.startswith("/rpc/command/"):
                    ch = urllib.parse.unquote(req.path.removeprefix("/rpc/command/"))
                    if ch == "command:createTask":
                        seq[0] += 1
                        sp = args[0]
                        tid = f"mx-http-{seq[0]}"
                        dedup_name = f"file ({seq[0]}).iso"
                        dedup_disk = Path(sp["saveDir"]) / f"{dedup_name}.motrix"
                        motrix_tasks[tid] = {
                            "id": tid,
                            "type": "direct",
                            "kind": "direct",
                            "saveDir": sp["saveDir"],
                            "diskPath": str(dedup_disk),
                            "finalName": dedup_name,
                            "status": "downloading",
                            "transitionPhase": "idle",
                            "totalBytes": 4096,
                            "downloadedBytes": 0,
                            "downloadSpeed": 0,
                        }
                        # Motrix strips `.motrix` in query:getTaskFiles display paths.
                        motrix_files[tid] = [
                            {"index": 0, "path": dedup_name, "size": 4096, "selected": True, "completedBytes": 0}
                        ]
                        return {"outcome": "created", "gid": tid, "taskId": tid}
                    if ch == "command:pauseTask" and args[0] in motrix_tasks:
                        motrix_tasks[args[0]]["status"] = "paused"
                    if ch == "command:removeTask":
                        motrix_tasks.pop(str(args[0].get("taskId") or ""), None)
                    return {"ok": True}
                ch = urllib.parse.unquote(req.path.removeprefix("/rpc/query/"))
                if ch == "query:listTasks":
                    return list(motrix_tasks.values())
                tid = str(args[0])
                if ch == "query:getTaskDetail":
                    return motrix_tasks.get(tid)
                if ch == "query:getTaskFiles":
                    return motrix_files.get(tid, [])
                return (404, b"")

            srv = MockHTTPServer({("POST", "/rpc/command/*"): _http_rpc, ("POST", "/rpc/query/*"): _http_rpc}).start()
            self.addCleanup(srv.stop)
            base_url = srv.url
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

            motrix_tasks: dict[str, dict[str, Any]] = {}
            motrix_files: dict[str, list[dict[str, Any]]] = {}
            seq = [0]

            def _orphan_rpc(req: MockHTTPRequest) -> Any:
                if req.headers.get("Authorization") != "Bearer mx-op-tok":
                    return (401, {"error": "unauthorized"})
                args = list(req.json().get("args") or [])
                if req.path.startswith("/rpc/command/"):
                    ch = urllib.parse.unquote(req.path.removeprefix("/rpc/command/"))
                    if ch == "command:createTask":
                        seq[0] += 1
                        sp = args[0]
                        tid = f"mtx-tracked-{seq[0]}"
                        payload = sp.get("payload") if isinstance(sp.get("payload"), dict) else {}
                        uri = str(payload.get("uri") or (sp.get("uris") or [""])[0])
                        btih = _extract_btih_hex(uri) or ""
                        motrix_tasks[tid] = {
                            "id": tid,
                            "type": "bt" if btih else "direct",
                            "kind": "bt" if btih else "direct",
                            "infoHash": btih,
                            "saveDir": sp["saveDir"],
                            "finalName": "ActivePack",
                            "status": "downloading",
                            "transitionPhase": "idle",
                            "totalBytes": 2048,
                            "downloadedBytes": 256,
                            "downloadSpeed": 64,
                        }
                        return {"outcome": "created", "gid": tid, "taskId": tid}
                    if ch == "command:pauseTask" and args[0] in motrix_tasks:
                        motrix_tasks[args[0]]["status"] = "paused"
                    if ch == "command:removeTask":
                        motrix_tasks.pop(str(args[0].get("taskId") or ""), None)
                    return {"ok": True}
                ch = urllib.parse.unquote(req.path.removeprefix("/rpc/query/"))
                if ch == "query:listTasks":
                    return list(motrix_tasks.values())
                tid = str(args[0])
                if ch == "query:getTaskDetail":
                    return motrix_tasks.get(tid)
                if ch == "query:getTaskFiles":
                    return motrix_files.get(tid, [])
                return (404, b"")

            eng_srv = MockHTTPServer({("POST", "/rpc/command/*"): _orphan_rpc, ("POST", "/rpc/query/*"): _orphan_rpc}).start()
            self.addCleanup(eng_srv.stop)
            eng_url = eng_srv.url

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
            watch_gid = f"{MOTRIX_BTIH_WATCH_PREFIX}{orphan_btih}"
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
