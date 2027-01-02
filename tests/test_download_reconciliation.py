"""Download 30-task batch reconciliation and concurrent lock-free get_status tests."""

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


class DownloadReconciliationTest(DownloadTestCase):
    def test_batch_reconciliation_rpc_counts_and_lazy_completion_for_30_tasks(self) -> None:
        task_count = 30
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u10001" / "data"
            qb_save = data_dir / "QbBatch"
            mx_save = data_dir / "MxBatch"
            qb_save.mkdir(parents=True)
            mx_save.mkdir(parents=True)

            # 1) qBittorrent batch reconciliation: 1 /torrents/info call + 0 /torrents/files for 30 active tasks
            qb_hashes = [f"{i:040x}" for i in range(1, task_count + 1)]
            qb_torrents: dict[str, dict[str, Any]] = {
                h: {
                    "hash": h,
                    "name": f"file-{idx}.bin",
                    "progress": 0.4,
                    "size": 1000,
                    "amount_left": 600,
                    "dlspeed": 1024,
                    "upspeed": 128,
                    "state": "downloading",
                    "save_path": str(qb_save),
                }
                for idx, h in enumerate(qb_hashes, start=1)
            }
            qb_files_map: dict[str, list[dict[str, Any]]] = {
                h: [{"name": f"file-{idx}.bin", "size": 1000, "progress": 0.4, "priority": 1}]
                for idx, h in enumerate(qb_hashes, start=1)
            }
            qb_rpc_counts = {"info": 0, "files": 0}
            qb_delay_sec = 0.015

            def _qb_batch_info(req: MockHTTPRequest) -> Any:
                time.sleep(qb_delay_sec)
                qb_rpc_counts["info"] += 1
                h_q = req.query_first("hashes")
                return [qb_torrents[p.lower()] for p in h_q.split("|") if p.lower() in qb_torrents]

            def _qb_batch_files(req: MockHTTPRequest) -> Any:
                time.sleep(qb_delay_sec)
                qb_rpc_counts["files"] += 1
                return qb_files_map.get(req.query_first("hash").lower(), [])

            qb_srv = MockHTTPServer({
                ("POST", "/*"): MockHTTPResponse(200, b"Ok.", content_type="application/json"),
                ("GET", "/api/v2/torrents/info"): _qb_batch_info,
                ("GET", "/api/v2/torrents/files"): _qb_batch_files,
            }).start()
            self.addCleanup(qb_srv.stop)

            qb_drv = QbittorrentWebApiDriver(
                api_url=qb_srv.url,
                host_data_root=data_dir,
                container_download_root=str(data_dir),
            )
            qb = self._make_backend(
                provider_id="qbittorrent",
                state_dir=root / "qb-batch-st",
                pool_mount=pool_mount,
                driver=qb_drv,
                require_pool_ready=False,
            )

            with qb._lock:
                for idx, h in enumerate(qb_hashes, start=1):
                    qb._state["tasks"].append(
                        {
                            "id": f"qb-task-{idx:012x}",
                            "engineGid": h,
                            "name": f"file-{idx}.bin",
                            "sourceUri": f"magnet:?xt=urn:btih:{h}&dn=file-{idx}.bin",
                            "sizeText": "待解析",
                            "expectedBytes": 0,
                            "totalBytes": 0,
                            "downloadedBytes": 0,
                            "downloadedSizeText": "0 B",
                            "createdAtNs": time.time_ns(),
                            "preexistingTarget": None,
                            "downloadSpeedText": "0 B/s",
                            "uploadSpeedText": "0 B/s",
                            "etaText": "",
                            "percent": 0,
                            "serverConfirmedCompleted": False,
                            "status": "transferring",
                            "category": "downloading",
                            "engineStatus": "",
                            "savePath": "/nas/pool0/u10001/data/QbBatch",
                            "peersText": "",
                        }
                    )
                qb._persist_locked()

            t0 = time.monotonic()
            st_qb = qb.get_status()
            elapsed_qb = time.monotonic() - t0
            self.assertEqual(qb_rpc_counts["info"], 1)
            self.assertEqual(qb_rpc_counts["files"], 0)
            self.assertEqual(st_qb["totalCount"], task_count)
            self.assertTrue(all(t["percent"] == 40 and t["status"] == "transferring" for t in st_qb["tasks"]))
            # 1 batch RPC @ 15ms vs 60 sequential RPCs (~900ms): must stay well below sequential waterfall
            self.assertLess(elapsed_qb, 0.45)

            # Promote 1 task to completion candidate with real file on disk, and 1 without file on disk
            done_hash = qb_hashes[0]
            confirming_hash = qb_hashes[1]
            (qb_save / "file-1.bin").write_bytes(b"a" * 1000)
            qb_torrents[done_hash].update(progress=1.0, amount_left=0, state="uploading", dlspeed=0)
            qb_files_map[done_hash] = [{"name": "file-1.bin", "size": 1000, "progress": 1.0, "priority": 1}]
            qb_torrents[confirming_hash].update(progress=1.0, amount_left=0, state="uploading", dlspeed=0)
            qb_files_map[confirming_hash] = [{"name": "file-2.bin", "size": 1000, "progress": 1.0, "priority": 1}]
            qb_rpc_counts["info"] = 0
            qb_rpc_counts["files"] = 0

            st_qb2 = qb.get_status()
            self.assertEqual(qb_rpc_counts["info"], 1)
            self.assertEqual(qb_rpc_counts["files"], 2)
            by_name_qb = {t["name"]: t for t in st_qb2["tasks"]}
            self.assertEqual(by_name_qb["file-1.bin"]["status"], "completed")
            self.assertTrue(by_name_qb["file-1.bin"]["serverConfirmedCompleted"])
            self.assertEqual(by_name_qb["file-2.bin"]["status"], "confirming")
            self.assertFalse(by_name_qb["file-2.bin"]["serverConfirmedCompleted"])
            self.assertEqual(by_name_qb["file-3.bin"]["status"], "transferring")

            # 2) Motrix batch reconciliation: 1 query:listTasks RPC + 0 detail/files RPCs for 30 active tasks + orphan detection
            mx_tasks_store: dict[str, dict[str, Any]] = {}
            mx_files_store: dict[str, list[dict[str, Any]]] = {}
            for idx in range(1, task_count + 1):
                tid = f"mtx-{idx:03d}"
                is_bt = idx <= 15
                ih = f"{(100 + idx):040x}" if is_bt else ""
                mx_tasks_store[tid] = {
                    "id": tid,
                    "type": "bt" if is_bt else "http",
                    "kind": "bt" if is_bt else "direct",
                    "status": "downloading",
                    "transitionPhase": "idle",
                    "infoHash": ih,
                    "totalBytes": 2000,
                    "downloadedBytes": 1000,
                    "downloadSpeed": 2048,
                    "uploadSpeed": 256,
                    "saveDir": str(mx_save),
                    "finalName": f"mx-{idx}.bin",
                    "finalPath": str(mx_save / f"mx-{idx}.bin"),
                }
                mx_files_store[tid] = [
                    {"path": f"mx-{idx}.bin", "size": 2000, "completedBytes": 1000, "selected": True}
                ]
            # Add an untracked orphan task in Motrix to confirm single-listTasks reuse for orphan detection
            mx_tasks_store["mtx-orphan-1"] = {
                "id": "mtx-orphan-1",
                "type": "http",
                "status": "downloading",
                "totalBytes": 500,
                "downloadedBytes": 100,
                "downloadSpeed": 50,
                "finalName": "stray.bin",
            }
            mx_rpc_counts = {"listTasks": 0, "getTaskDetail": 0, "getTaskFiles": 0}
            mx_delay_sec = 0.015

            def _mx_batch_post(req: MockHTTPRequest) -> Any:
                time.sleep(mx_delay_sec)
                channel = urllib.parse.unquote(req.raw_path.split("/", 3)[-1])
                args = req.json().get("args") or []
                if channel == "query:listTasks":
                    mx_rpc_counts["listTasks"] += 1
                    val: Any = list(mx_tasks_store.values())
                elif channel == "query:getTaskDetail":
                    mx_rpc_counts["getTaskDetail"] += 1
                    val = mx_tasks_store.get(str(args[0])) if args else None
                elif channel == "query:getTaskFiles":
                    mx_rpc_counts["getTaskFiles"] += 1
                    val = mx_files_store.get(str(args[0]), []) if args else []
                else:
                    val = {"ok": True}
                return {"protocol": "motrix-rpc-v1", "ok": True, "value": val}

            mx_srv = MockHTTPServer({("POST", "/*"): _mx_batch_post}).start()
            self.addCleanup(mx_srv.stop)

            mx_drv = MotrixServerRpcDriver(
                api_url=mx_srv.url,
                host_data_root=data_dir,
                container_download_root=str(data_dir),
            )
            mx = self._make_backend(
                provider_id="motrix",
                state_dir=root / "mx-batch-st",
                pool_mount=pool_mount,
                driver=mx_drv,
                require_pool_ready=False,
            )

            with mx._lock:
                for idx in range(1, task_count + 1):
                    tid = f"mtx-{idx:03d}"
                    is_bt = idx <= 15
                    ih = f"{(100 + idx):040x}"
                    src = (
                        f"magnet:?xt=urn:btih:{ih}&dn=mx-{idx}.bin"
                        if is_bt
                        else f"https://downloads.example.com/mx-{idx}.bin"
                    )
                    mx._state["tasks"].append(
                        {
                            "id": f"mx-task-{idx:012x}",
                            "engineGid": tid,
                            "name": f"mx-{idx}.bin",
                            "sourceUri": src,
                            "sizeText": "待解析",
                            "expectedBytes": 0,
                            "totalBytes": 0,
                            "downloadedBytes": 0,
                            "downloadedSizeText": "0 B",
                            "createdAtNs": time.time_ns(),
                            "preexistingTarget": None,
                            "downloadSpeedText": "0 B/s",
                            "uploadSpeedText": "0 B/s",
                            "etaText": "",
                            "percent": 0,
                            "serverConfirmedCompleted": False,
                            "status": "transferring",
                            "category": "downloading",
                            "engineStatus": "",
                            "savePath": "/nas/pool0/u10001/data/MxBatch",
                            "peersText": "",
                        }
                    )
                mx._persist_locked()

            t0_mx = time.monotonic()
            st_mx = mx.get_status()
            elapsed_mx = time.monotonic() - t0_mx
            self.assertEqual(mx_rpc_counts["listTasks"], 1)
            self.assertEqual(mx_rpc_counts["getTaskDetail"], 0)
            self.assertEqual(mx_rpc_counts["getTaskFiles"], 0)
            self.assertEqual(st_mx["totalCount"], task_count)
            self.assertTrue(all(t["percent"] == 50 and t["status"] == "transferring" for t in st_mx["tasks"]))
            self.assertEqual([o["engineTaskId"] for o in st_mx["orphanTasks"]], ["mtx-orphan-1"])
            # 1 batch listTasks RPC @ 15ms vs 76+ sequential RPCs (>1.1s)
            self.assertLess(elapsed_mx, 0.45)

            # Promote 1 Motrix task to completed on engine + write payload on disk -> lazy detail+files fetch
            (mx_save / "mx-1.bin").write_bytes(b"b" * 2000)
            mx_tasks_store["mtx-001"].update(status="completed", downloadedBytes=2000, downloadSpeed=0)
            mx_files_store["mtx-001"] = [
                {"path": "mx-1.bin", "size": 2000, "completedBytes": 2000, "selected": True}
            ]
            mx_rpc_counts["listTasks"] = 0
            mx_rpc_counts["getTaskDetail"] = 0
            mx_rpc_counts["getTaskFiles"] = 0

            st_mx2 = mx.get_status()
            self.assertEqual(mx_rpc_counts["listTasks"], 1)
            self.assertEqual(mx_rpc_counts["getTaskDetail"], 1)
            self.assertEqual(mx_rpc_counts["getTaskFiles"], 1)
            by_name_mx = {t["name"]: t for t in st_mx2["tasks"]}
            self.assertEqual(by_name_mx["mx-1.bin"]["status"], "completed")
            self.assertTrue(by_name_mx["mx-1.bin"]["serverConfirmedCompleted"])
            self.assertEqual(by_name_mx["mx-2.bin"]["status"], "transferring")

    def test_lock_free_get_status_allows_concurrent_mutations_and_prevents_stale_overwrite(self) -> None:
        in_fetch = threading.Event()
        allow_finish = threading.Event()
        block_enabled = threading.Event()

        class SlowBatchDriver(StubDownloadDriver):
            def query_tasks_batch(self, engine_gids: list[str]) -> dict[str, dict[str, Any]]:
                if block_enabled.is_set():
                    in_fetch.set()
                    allow_finish.wait(timeout=5.0)
                return {
                    gid: dict(self.completion_by_gid[gid])
                    for gid in engine_gids
                    if gid in self.completion_by_gid
                }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data" / "MediaLibrary").mkdir(parents=True)
            drv = SlowBatchDriver()
            backend = self._make_backend(
                provider_id="qbittorrent",
                state_dir=root / "conc-st",
                pool_mount=pool_mount,
                driver=drv,
                require_pool_ready=False,
            )

            t_del = backend.create_task(
                source_uri="https://downloads.example.com/del.iso",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            t_pause = backend.create_task(
                source_uri="https://downloads.example.com/pause.iso",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            t_resume = backend.create_task(
                source_uri="https://downloads.example.com/resume.iso",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            t_keep = backend.create_task(
                source_uri="https://downloads.example.com/keep.iso",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            # Pause t_resume first so we can concurrently resume it during in-flight fetch
            backend.mutate_task(task_id=t_resume["id"], action="pause")

            # Prepare stale snapshot responses that SlowBatchDriver will return after mutations happen
            gid_by_id = {t["id"]: t["engineGid"] for t in backend._state["tasks"]}
            drv.completion_by_gid[gid_by_id[t_del["id"]]] = {
                "engineCompleted": False, "status": "downloading", "totalBytes": 1000, "downloadedBytes": 500, "downloadSpeed": 100, "uploadSpeed": 0, "files": [],
            }
            drv.completion_by_gid[gid_by_id[t_pause["id"]]] = {
                "engineCompleted": False, "status": "downloading", "totalBytes": 1000, "downloadedBytes": 500, "downloadSpeed": 100, "uploadSpeed": 0, "files": [],
            }
            drv.completion_by_gid[gid_by_id[t_resume["id"]]] = {
                "engineCompleted": False, "status": "pausedDL", "totalBytes": 1000, "downloadedBytes": 200, "downloadSpeed": 0, "uploadSpeed": 0, "files": [],
            }
            drv.completion_by_gid[gid_by_id[t_keep["id"]]] = {
                "engineCompleted": False, "status": "downloading", "totalBytes": 1000, "downloadedBytes": 600, "downloadSpeed": 100, "uploadSpeed": 0, "files": [],
            }
            block_enabled.set()

            status_box: dict[str, Any] = {}
            status_err: list[BaseException] = []

            def _run_poll() -> None:
                try:
                    status_box["res"] = backend.get_status()
                except BaseException as exc:
                    status_err.append(exc)

            poll_thread = threading.Thread(target=_run_poll, daemon=True)
            poll_thread.start()
            try:
                self.assertTrue(in_fetch.wait(timeout=2.0), "get_status did not enter batch driver fetch")

                # Concurrent speed-limit update and task mutations MUST complete while get_status is blocked in I/O
                t0 = time.monotonic()
                limits = backend.update_speed_limits(download_limit_mib=120, upload_limit_mib=25)
                self.assertEqual(limits, {"downloadLimitMib": 120, "uploadLimitMib": 25})
                backend.mutate_task(task_id=t_del["id"], action="delete")
                backend.mutate_task(task_id=t_pause["id"], action="pause")
                backend.mutate_task(task_id=t_resume["id"], action="resume")
                self.assertLess(time.monotonic() - t0, 1.0, "Concurrent mutations blocked behind slow status RPC")
            finally:
                allow_finish.set()
                poll_thread.join(timeout=3.0)
            self.assertFalse(poll_thread.is_alive())
            self.assertEqual(status_err, [])

            final_tasks = {t["id"]: t for t in status_box["res"]["tasks"]}
            # Deleted task must NOT be resurrected
            self.assertNotIn(t_del["id"], final_tasks)
            # Paused task must NOT be overwritten by stale downloading snapshot
            self.assertEqual(final_tasks[t_pause["id"]]["status"], "paused")
            self.assertEqual(final_tasks[t_pause["id"]]["category"], "stopped")
            # Resumed task must NOT be overwritten by stale paused snapshot
            self.assertEqual(final_tasks[t_resume["id"]]["status"], "transferring")
            self.assertEqual(final_tasks[t_resume["id"]]["category"], "downloading")
            # Unmodified task MUST receive the merged batch progress update
            self.assertEqual(final_tasks[t_keep["id"]]["percent"], 60)
            self.assertEqual(final_tasks[t_keep["id"]]["status"], "transferring")

    def test_concurrent_get_status_rejects_stale_poll_overwrite(self) -> None:
        poll1_entered = threading.Event()
        release_poll1 = threading.Event()
        call_num = [0]
        call_lock = threading.Lock()

        class OutOfOrderBatchDriver(StubDownloadDriver):
            def query_tasks_batch(self, engine_gids: list[str]) -> dict[str, dict[str, Any]]:
                with call_lock:
                    call_num[0] += 1
                    seq = call_num[0]
                if seq == 1:
                    poll1_entered.set()
                    release_poll1.wait(timeout=5.0)
                    pct_bytes = 200
                else:
                    pct_bytes = 800
                return {
                    gid: {
                        "engineCompleted": False,
                        "status": "downloading",
                        "totalBytes": 1000,
                        "downloadedBytes": pct_bytes,
                        "downloadSpeed": 100,
                        "uploadSpeed": 0,
                        "files": [],
                    }
                    for gid in engine_gids
                }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data" / "MediaLibrary").mkdir(parents=True)
            backend = self._make_backend(
                provider_id="qbittorrent",
                state_dir=root / "ooo-st",
                pool_mount=pool_mount,
                driver=OutOfOrderBatchDriver(),
                require_pool_ready=False,
            )

            task = backend.create_task(
                source_uri="https://downloads.example.com/progress.iso",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )

            poll1_box: dict[str, Any] = {}
            poll1_err: list[BaseException] = []

            def _run_poll1() -> None:
                try:
                    poll1_box["res"] = backend.get_status()
                except BaseException as exc:
                    poll1_err.append(exc)

            t1 = threading.Thread(target=_run_poll1, daemon=True)
            t1.start()
            try:
                self.assertTrue(poll1_entered.wait(timeout=2.0), "first get_status did not enter driver")

                # Second poll starts later and finishes first with 80%
                st2 = backend.get_status()
                self.assertEqual(st2["tasks"][0]["percent"], 80)
            finally:
                # Release first poll returning stale 20%; it must NOT overwrite saved 80%
                release_poll1.set()
                t1.join(timeout=3.0)
            self.assertFalse(t1.is_alive())
            self.assertEqual(poll1_err, [])
            self.assertEqual(poll1_box["res"]["tasks"][0]["percent"], 80)

            with backend._lock:
                saved = next(t for t in backend._state["tasks"] if t["id"] == task["id"])
                self.assertEqual(saved["percent"], 80)
                self.assertEqual(saved["downloadedBytes"], 800)


if __name__ == "__main__":
    unittest.main()
