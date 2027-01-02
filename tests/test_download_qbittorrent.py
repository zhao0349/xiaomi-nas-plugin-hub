"""qBittorrent async magnet pending, multifile cleanup, and batch resilience tests."""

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


class DownloadQbittorrentTest(DownloadTestCase):
    def test_qbittorrent_async_magnet_pending_and_multifile_partial_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pool_mount = root / "pool0"
            media_dir = pool_mount / "u10001" / "data" / "MediaLibrary"
            media_dir.mkdir(parents=True)
            keep_existing = media_dir / "keep.mkv"
            keep_existing.write_bytes(b"keep-existing")

            async_btih = "dd44" * 10
            multi_btih = "ee55" * 10
            qb_state: dict[str, Any] = {
                "pending": {async_btih},
                "ready": set(),
                "torrents": {},
                "files": {},
                "deleted_hashes": [],
            }

            def _qb_async_info(req: MockHTTPRequest) -> Any:
                tag_q = req.query_first("tag")
                h_q = req.query_first("hashes")
                if tag_q:
                    return [r for h, r in qb_state["torrents"].items()
                            if h in qb_state["ready"] and tag_q == r.get("tags")]
                if h_q:
                    requested = [p.lower() for p in h_q.split("|") if p]
                    if qb_state.get("unreachable_hash") in requested:
                        req.handler.close_connection = True
                        return None
                    return [
                        qb_state["torrents"][h_norm]
                        for h_norm in requested
                        if h_norm not in (qb_state["pending"] - qb_state["ready"]) and h_norm in qb_state["torrents"]
                    ]
                return list(qb_state["torrents"].values())

            def _qb_async_add(req: MockHTTPRequest) -> Any:
                form = req.form()
                urls = (form.get("urls") or [""])[0]
                tag = (form.get("tags") or [""])[0]
                pending = next((h for h in qb_state["pending"] if h in urls.lower()), None)
                if pending:
                    qb_state["torrents"][pending] = {
                        "hash": pending,
                        "name": "AsyncMagnet",
                        "tags": tag,
                        "progress": 0.0,
                        "size": 1000,
                        "amount_left": 1000,
                        "save_path": str(media_dir),
                        "state": "metaDL",
                    }
                    return (202, {
                        "success_count": 0,
                        "failure_count": 0,
                        "pending_count": 1,
                        "added_torrent_ids": [],
                    })
                return {
                    "success_count": 1,
                    "failure_count": 0,
                    "pending_count": 0,
                    "added_torrent_ids": [multi_btih],
                }

            def _qb_async_stop(req: MockHTTPRequest) -> Any:
                for h in (req.form().get("hashes") or [""])[0].split("|"):
                    if h in qb_state["torrents"] and qb_state.get("honor_stop", True):
                        qb_state["torrents"][h]["state"] = "stoppedDL"
                        if "at_stop" in qb_state:
                            qb_state["files"][h] = qb_state.pop("at_stop")
                        if qb_state.pop("complete_at_stop", False):
                            qb_state["torrents"][h].update(state="stoppedUP", progress=1, amount_left=0)
                        if qb_state.get("disconnect_after_stop"):
                            qb_state["unreachable_hash"] = h
                return MockHTTPResponse(200, b"Ok.", content_type="text/plain")

            def _qb_async_delete(req: MockHTTPRequest) -> Any:
                if qb_state.get("refuse_delete"):
                    return (503, b"busy")
                for h in (req.form().get("hashes") or [""])[0].split("|"):
                    if h:
                        qb_state["deleted_hashes"].append(h)
                        qb_state["torrents"].pop(h.lower(), None)
                        if qb_state.pop("lose_delete_ack", False):
                            qb_state["unreachable_hash"] = h
                            req.handler.close_connection = True
                            return None
                return MockHTTPResponse(200, b"Ok.", content_type="text/plain")

            srv = MockHTTPServer({
                ("GET", "/api/v2/torrents/info"): _qb_async_info,
                ("GET", "/api/v2/torrents/files"): lambda req: qb_state["files"].get(req.query_first("hash").lower(), []),
                ("POST", "/api/v2/torrents/add"): _qb_async_add,
                ("POST", "/api/v2/torrents/stop"): _qb_async_stop,
                ("POST", "/api/v2/torrents/delete"): _qb_async_delete,
            }).start()
            self.addCleanup(srv.stop)
            base_url = srv.url
            qb_drv = QbittorrentWebApiDriver(api_url=base_url, poll_attempts=1, poll_interval_sec=0.0)
            qb = self._make_backend(provider_id="qbittorrent", state_dir=root / "qb-st", pool_mount=pool_mount, driver=qb_drv)

            with self.subTest("async_magnet_returns_pending_tag_and_cancels_after_arrival"):
                t_async = qb.create_task(
                    source_uri=f"magnet:?xt=urn:btih:{async_btih}&dn=AsyncMagnet",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                self.assertTrue(qb._state["tasks"][0]["engineGid"].startswith("pending-tag:xmhub-"))
                # A known hash is still fetching metadata, and the pending sibling
                # could resolve to it. Stop A before hiding it; do not delete the shared hash yet.
                meta = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{multi_btih}&dn=Meta",
                                      save_path="/nas/pool0/u10001/data/MediaLibrary")
                qb_state["torrents"][multi_btih] = {"hash": multi_btih, "state": "metaDL",
                                                    "save_path": str(media_dir)}
                qb_state["honor_stop"] = False
                with self.assertRaises(SecurityBoundaryError) as conflict:
                    qb.mutate_task(task_id=meta["id"], action="delete", delete_with_files=True)
                self.assertEqual(conflict.exception.code, "DELETE_SCOPE_CHANGED")
                self.assertIn(meta["id"], [t["id"] for t in qb.get_status()["tasks"]])
                qb_state["honor_stop"] = True
                deferred = qb.mutate_task(task_id=meta["id"], action="delete", delete_with_files=False)
                self.assertTrue(deferred["deferredEngineCancel"])
                self.assertNotIn("fileCleanupSkipped", deferred)
                self.assertEqual(qb_state["torrents"][multi_btih]["state"], "stoppedDL")
                self.assertNotIn(multi_btih, qb_state["deleted_hashes"])
                del_async = qb.mutate_task(task_id=t_async["id"], action="delete", delete_with_files=True)
                self.assertTrue(del_async.get("deferredEngineCancel"))
                self.assertNotIn("fileCleanupSkipped", del_async)

                qb_state["ready"].add(async_btih)
                qb.get_status()
                self.assertIn(async_btih, qb_state["deleted_hashes"])
                self.assertNotIn(async_btih, qb_state["torrents"])
                self.assertEqual(qb._state.get("cancelledPending") or [], [])

            # Same delete request, with only the cleanup manifest write failing.
            # The API distinguishes a known downgrade from a still-pending cleanup.
            ui = root / "delete-ui"
            ui.mkdir()
            (ui / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">')
            api = DownloadHTTPServer(("127.0.0.1", 0), backend=qb, ui_dir=ui, user_id="u10001", trusted_proxy=True)
            start_test_server(api)
            self.addCleanup(api.server_close)
            self.addCleanup(api.shutdown)
            base, _, headers = _bootstrap_http_tokens(api.server_address[1], "qbittorrent")
            target = "/nas/pool0/u10001/data/MediaLibrary"
            for fault in (errno.ENOSPC, errno.EACCES, None):
                with self.subTest(cleanup_manifest_write=fault):
                    qb_state["ready"].discard(async_btih)
                    pending = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{async_btih}", save_path="/nas/pool0/u10001/data/Elsewhere")
                    known = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{multi_btih}", save_path=target)
                    part = media_dir / f"partial-{fault}.bin"
                    part.write_bytes(b"half")
                    qb_state["torrents"][multi_btih] = {"hash": multi_btih, "state": "downloading",
                        "save_path": str(media_dir), "progress": .5, "size": 8, "amount_left": 4}
                    qb_state["files"][multi_btih] = [{"name": part.name, "size": 8, "progress": .5}]
                    def write(path, *args, **kwargs):
                        if fault and path == qb._task_cleanup_manifest_file(known["id"]):
                            raise OSError(fault, "synthetic manifest write failure")
                        return atomic_write_private_bytes(path, *args, **kwargs)
                    with mock.patch.object(dl_mod, "atomic_write_private_bytes", write):
                        status, result = _http_req(f"{base}/api/tasks/action", headers, {
                            "taskId": known["id"], "action": "delete", "deleteWithFiles": True, "expectedCompleted": False})
                    qb_state["ready"].add(async_btih)
                    qb.get_status()
                    qb.mutate_task(task_id=pending["id"], action="delete")
                    self.assertEqual(status, 200)
                    self.assertTrue(result["deferredEngineCancel"])
                    self.assertNotIn(multi_btih, qb_state["torrents"])
                    self.assertEqual(part.read_bytes() if part.exists() else None, b"half" if fault else None)
                    if fault:
                        self.assertIs(result.get("fileCleanupSkipped"), True)
                    else:
                        self.assertNotIn("fileCleanupSkipped", result)

            # Deleting a second local record for the same torrent keeps the owner's files, too.
            qb_state["ready"].discard(async_btih)
            owner = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{multi_btih}", save_path=target)
            shared = media_dir / "shared-by-alias.bin"
            shared.write_bytes(b"half")
            qb_state["torrents"][multi_btih] = {"hash": multi_btih, "state": "downloading",
                "save_path": str(media_dir), "progress": .5, "size": 8, "amount_left": 4}
            qb_state["files"][multi_btih] = [{"name": shared.name, "size": 8, "progress": .5}]
            duplicate = qb.create_task(source_uri=f"https://93.184.216.34/{async_btih}.torrent", save_path=target)
            qb_state["torrents"][async_btih]["hash"] = multi_btih
            qb_state["ready"].add(async_btih)
            _, result = _http_req(f"{base}/api/tasks/action", headers, {
                "taskId": duplicate["id"], "action": "delete", "deleteWithFiles": True})
            self.assertIs(result.get("fileCleanupSkipped"), True)
            self.assertIn(owner["id"], [row["id"] for row in qb.get_status()["tasks"]])
            self.assertEqual(shared.read_bytes(), b"half")
            self.assertIn(multi_btih, qb_state["torrents"])
            qb.mutate_task(task_id=owner["id"], action="delete")

            with self.subTest("late_hash_stops_before_sibling_and_retry_uses_first_file_identities"):
                qb_state["pending"].add(multi_btih)
                qb_state["ready"].clear()
                qb_state["deleted_hashes"].clear()
                target = "/nas/pool0/u10001/data/MediaLibrary"
                first = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{async_btih}", save_path=target)
                (media_dir.parent / "Sibling").mkdir()
                sibling = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{multi_btih}",
                                         save_path="/nas/pool0/u10001/data/Sibling")
                qb.mutate_task(task_id=first["id"], action="delete", delete_with_files=True)
                names = ("changed", "unchanged", "later-sidecar", "stop-changed")
                for name in names:
                    (media_dir / name).write_bytes(b"first")
                sidecar = media_dir / "changed.!qB"
                sidecar.write_bytes(b"first")
                stop_sidecar = media_dir / "stop-changed.!qB"
                stop_sidecar.write_bytes(b"first")
                qb_state["files"][async_btih] = [{"name": n, "size": 10, "progress": 0.5} for n in names]
                qb_state["ready"].add(async_btih)
                # Resolving the hash doesn't imply an engine is still reachable,
                # nor does a successful stop response imply the engine has stopped.
                qb_state["unreachable_hash"] = async_btih
                qb.get_status()
                del qb_state["unreachable_hash"]
                qb_state["honor_stop"] = False
                qb.get_status()
                self.assertEqual(qb_state["torrents"][async_btih]["state"], "metaDL")
                self.assertFalse(qb_state["deleted_hashes"])
                qb_state["honor_stop"] = True
                qb_state["disconnect_after_stop"] = True
                qb.close()
                qb = self._make_backend(provider_id="qbittorrent", state_dir=root / "qb-st", pool_mount=pool_mount, driver=qb_drv)
                self.assertEqual(qb_state["torrents"][async_btih]["state"], "stoppedDL")
                self.assertEqual(qb_state["torrents"][multi_btih]["state"], "metaDL")
                self.assertFalse(qb_state["deleted_hashes"])
                del qb_state["disconnect_after_stop"], qb_state["unreachable_hash"]
                for path in (media_dir / "stop-changed", stop_sidecar):
                    old = path.stat()
                    temp = media_dir / "replacement"
                    temp.write_bytes(b"later")
                    os.utime(temp, ns=(old.st_atime_ns, old.st_mtime_ns))
                    temp.replace(path)
                qb_state["refuse_delete"] = True
                qb_state["ready"].add(multi_btih)
                qb.get_status()
                for path in (media_dir / "changed", sidecar):
                    old = path.stat()
                    temp = media_dir / "replacement"
                    temp.write_bytes(b"later")
                    os.utime(temp, ns=(old.st_atime_ns, old.st_mtime_ns))
                    temp.replace(path)
                (media_dir / "later-sidecar.!qB").write_bytes(b"new")
                qb_state["refuse_delete"] = False
                qb.close()
                qb = self._make_backend(provider_id="qbittorrent", state_dir=root / "qb-st", pool_mount=pool_mount, driver=qb_drv)
                self.assertEqual(qb_state["deleted_hashes"], [async_btih])
                self.assertEqual([(media_dir / "changed").read_bytes(), sidecar.read_bytes(),
                                  (media_dir / "later-sidecar.!qB").read_bytes()], [b"later", b"later", b"new"])
                self.assertEqual((media_dir / "stop-changed").read_bytes(), b"later")
                self.assertEqual(stop_sidecar.read_bytes(), b"later")
                self.assertFalse((media_dir / "unchanged").exists())
                self.assertFalse((media_dir / "later-sidecar").exists())
                qb.mutate_task(task_id=sibling["id"], action="delete")
                qb_state["pending"].discard(multi_btih)

            # The engine removed the record before the network dropped. Retrying
            # (including startup) must use the stopped selection, not the first read.
            for restart, whole_done in ((False, False), (True, False), (True, True)):
                with self.subTest(lost_delete_ack=True, restart=restart, complete=whole_done):
                    qb_state["ready"].discard(async_btih)
                    task = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{async_btih}",
                                          save_path="/nas/pool0/u10001/data/MediaLibrary")
                    qb.mutate_task(task_id=task["id"], action="delete", delete_with_files=True)
                    names = [f"{task['id']}-{suffix}" for suffix in ("done", "unknown", "absent", "off", "partial", "collision")]
                    for name in names:
                        for leaf in (name, name + ".!qB"):
                            (media_dir / leaf).write_bytes(b"unchanged!")
                    rows = [{"name": n, "size": 10, "progress": .5} for n in names]
                    # A torrent payload can have the exact name of another file's inferred sidecar.
                    collision = {"name": names[-1] + ".!qB", "size": 10}
                    if restart:
                        (media_dir / names[-1]).write_bytes(b"")
                        rows[-1]["progress"] = 0  # no independent evidence the task wrote this placeholder
                    excluded = {"name": names[-2] + ".!qB", "size": 10, "progress": 1, "priority": 0}
                    qb_state["files"][async_btih] = [*rows, {**collision, "priority": 0}, excluded]
                    qb_state["at_stop"] = ([{**row, "progress": 1} for row in rows] if whole_done else
                        [{**rows[0], "progress": 1}, {"name": names[1], "size": 10},
                         {**rows[3], "priority": 0}, *rows[4:], collision if restart else {**collision, "progress": 1}])
                    qb_state["at_stop"].append(excluded)
                    qb_state.update(lose_delete_ack=True, complete_at_stop=whole_done)
                    qb_state["ready"].add(async_btih)
                    qb.get_status()
                    self.assertNotIn(async_btih, qb_state["torrents"])
                    self.assertTrue(qb._state["cancelledPending"])
                    if restart:
                        qb.close()
                    del qb_state["unreachable_hash"]
                    if restart:
                        qb = self._make_backend(provider_id="qbittorrent", state_dir=root / "qb-st",
                                             pool_mount=pool_mount, driver=qb_drv)
                    else:
                        qb.get_status()
                    self.assertFalse(qb._state["cancelledPending"])
                    for n in names:
                        for leaf in (n, n + ".!qB"):
                            keep = (whole_done or n in names[:4] or leaf in (collision["name"], excluded["name"])
                                    or (restart and leaf == names[-1]))
                            self.assertEqual((media_dir / leaf).exists(), keep, leaf)

            # A genuine sidecar can attest to a new empty placeholder; a torrent
            # payload with that name cannot, whether selected or not, in either order.
            for priority, reverse in ((0, False), (1, False), (1, True)):
                with self.subTest(explicit_sidecar_priority=priority, reversed_rows=reverse):
                    task = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{multi_btih}",
                                          save_path="/nas/pool0/u10001/data/MediaLibrary")
                    base = media_dir / task["id"]
                    named = base.with_suffix(".!qB")
                    base.write_bytes(b"")
                    named.write_bytes(b"explicit")
                    rows = [{"name": base.name, "size": 10, "progress": 0},
                            {"name": named.name, "size": 16, "progress": .5 if priority else 1, "priority": priority}]
                    qb_state["files"][multi_btih] = rows[::-1] if reverse else rows
                    qb_state["torrents"][multi_btih] = {"state": "stoppedDL", "save_path": str(media_dir)}
                    self.assertEqual(qb_drv.query_task_completion(multi_btih)["totalBytes"], 26 if priority else 10)
                    reply = qb.mutate_task(task_id=task["id"], action="delete", delete_with_files=True)
                    self.assertEqual(reply.get("unverifiedFilesKept"), 1)
                    self.assertEqual(base.read_bytes(), b"")
                    self.assertEqual(named.exists(), not priority)
                    if not priority:
                        self.assertEqual(named.read_bytes(), b"explicit")

            with self.subTest("unresolved_url_preserves_known_task_scope_and_completion_confirmation"):
                target = "/nas/pool0/u10001/data/MediaLibrary"
                known = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{multi_btih}", save_path=target)
                payload = media_dir / "shared-part"
                sidecar = media_dir / "shared-part.!qB"
                payload.write_bytes(b"first"); sidecar.write_bytes(b"first")
                qb_state["torrents"][multi_btih] = {"hash": multi_btih, "state": "uploading",
                                                     "size": 10, "amount_left": 0, "progress": 1,
                                                     "save_path": str(media_dir)}
                qb_state["files"][multi_btih] = [{"name": payload.name, "size": 10, "progress": 1}]
                qb_state["ready"].discard(async_btih)
                qb_state["deleted_hashes"].clear()
                alias = qb.create_task(source_uri=f"https://93.184.216.34/{async_btih}.torrent",
                                       save_path="/nas/pool0/u10001/data/Sibling")
                with self.assertRaises(SecurityBoundaryError) as conflict:
                    qb.mutate_task(task_id=known["id"], action="delete", delete_with_files=True,
                                   expected_completed=False)
                self.assertEqual(conflict.exception.code, "DELETE_SCOPE_CHANGED")
                self.assertIn(known["id"], [t["id"] for t in qb.get_status()["tasks"]])
                qb_state["torrents"][multi_btih].update(state="downloading", amount_left=5, progress=.5)
                qb_state["files"][multi_btih][0]["progress"] = .5
                for name in ("keep-off", "remove-on"):
                    qb_state["files"][multi_btih].append({"name": name, "size": 10, "progress": .5})
                    for leaf in (name, name + ".!qB"):
                        (media_dir / leaf).write_bytes(b"first")
                qb.mutate_task(task_id=known["id"], action="delete", delete_with_files=True)
                self.assertEqual(qb_state["torrents"][multi_btih]["state"], "downloading")
                qb_state["files"][multi_btih][1]["priority"] = 0
                for path in (payload, sidecar):
                    old = path.stat()
                    temp = media_dir / "replacement"
                    temp.write_bytes(b"later")
                    os.utime(temp, ns=(old.st_atime_ns, old.st_mtime_ns))
                    temp.replace(path)
                qb_state["ready"].add(async_btih)
                qb.get_status()
                self.assertIn(multi_btih, qb_state["deleted_hashes"])
                self.assertEqual((payload.read_bytes(), sidecar.read_bytes()), (b"later", b"later"))
                for name in ("keep-off", "remove-on"):
                    for leaf in (name, name + ".!qB"):
                        self.assertEqual((media_dir / leaf).exists(), name == "keep-off")
                qb.mutate_task(task_id=alias["id"], action="delete")

            with self.subTest("unwritable_capture_slot_downgrades_to_record_only"):
                qb_state["ready"].discard(async_btih)
                t = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{async_btih}",
                                   save_path="/nas/pool0/u10001/data/MediaLibrary")
                qb.mutate_task(task_id=t["id"], action="delete", delete_with_files=True)
                part = media_dir / "denied-part"
                part.write_bytes(b"first")
                qb_state["files"][async_btih] = [{"name": part.name, "size": 10, "progress": .5}]
                qb_state["ready"].add(async_btih)
                permit = qb._task_cleanup_manifest_file(t["id"])
                real_unlink = Path.unlink
                def deny_unlink(path, *args, **kwargs):
                    if path == permit:
                        raise OSError(errno.EACCES, "manifest directory temporarily unwritable")
                    return real_unlink(path, *args, **kwargs)
                with mock.patch.object(Path, "unlink", deny_unlink):
                    qb.get_status()
                self.assertEqual(qb_state["torrents"][async_btih]["state"], "metaDL")
                qb.close()
                qb = self._make_backend(provider_id="qbittorrent", state_dir=root / "qb-st", pool_mount=pool_mount, driver=qb_drv)
                self.assertNotIn(async_btih, qb_state["torrents"])
                self.assertEqual(part.read_bytes(), b"first")

            with self.subTest("unresolved_torrent_url_can_share_the_cancelled_gid"):
                target = "/nas/pool0/u10001/data/MediaLibrary"
                known = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{multi_btih}", save_path=target)
                qb_state["torrents"][multi_btih] = {"hash": multi_btih, "state": "downloading"}
                qb_state["ready"].discard(async_btih)
                qb_state["deleted_hashes"].clear()
                alias = qb.create_task(source_uri=f"https://93.184.216.34/{async_btih}.torrent", save_path=target)
                qb.mutate_task(task_id=known["id"], action="delete", delete_with_files=True)
                qb_state["torrents"][async_btih]["hash"] = multi_btih
                qb_state["ready"].add(async_btih)
                qb.get_status()
                self.assertEqual(qb_state["torrents"][multi_btih]["state"], "downloading")
                self.assertFalse(qb_state["deleted_hashes"])
                qb.mutate_task(task_id=alias["id"], action="delete")

            with self.subTest("multifile_incomplete_cleanup_removes_zero_percent_sidecars_and_parts"):
                t_multi = qb.create_task(
                    source_uri=f"magnet:?xt=urn:btih:{multi_btih}&dn=ShowPack",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                show_dir = media_dir / "ShowPack"
                show_dir.mkdir()
                ep1 = show_dir / "ep1.mkv"
                ep1_qb = show_dir / "ep1.mkv.!qB"
                ep2 = show_dir / "ep2.mkv"
                ep2_qb = show_dir / "ep2.mkv.!qB"
                parts_file = media_dir / f".{multi_btih}.parts"
                ep1.write_bytes(b"ep1-partial")
                ep1_qb.write_bytes(b"ep1-qb")
                ep2.write_bytes(b"")
                ep2_qb.write_bytes(b"")
                parts_file.write_bytes(b"parts-boundary")

                qb_state["torrents"][multi_btih] = {
                    "hash": multi_btih,
                    "name": "ShowPack",
                    "progress": 0.2,
                    "size": 2000,
                    "amount_left": 1600,
                    "save_path": str(media_dir),
                    "state": "downloading",
                }
                (show_dir / "done").write_bytes(b"complete")
                (show_dir / "unknown").write_bytes(b"unknown")
                qb_state["files"][multi_btih] = [
                    {"name": "ShowPack/done", "size": 8, "progress": 1},
                    {"name": "ShowPack/unknown", "size": 8},
                    {"name": "ShowPack/unknown", "size": 8},
                    {"name": "missing", "size": 8},
                    {"name": "keep.mkv", "size": 13},
                    {"name": "ShowPack/ep1.mkv", "size": 1000, "progress": 0.2, "priority": 1},
                    {"name": "ShowPack/ep2.mkv", "size": 1000, "progress": 0.0, "priority": 1},
                ]
                reply = qb.mutate_task(task_id=t_multi["id"], action="delete", delete_with_files=True)
                self.assertEqual(reply.get("unverifiedFilesKept"), 1)
                self.assertFalse(ep1.exists())
                self.assertFalse(ep1_qb.exists())
                self.assertFalse(ep2.exists())
                self.assertFalse(ep2_qb.exists())
                self.assertFalse(parts_file.exists())
                self.assertEqual((show_dir / "done").read_bytes(), b"complete")
                self.assertEqual((show_dir / "unknown").read_bytes(), b"unknown")
                self.assertEqual(keep_existing.read_bytes(), b"keep-existing")

    def test_qbittorrent_batch_preserves_succeeded_tasks_when_files_request_times_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u10001" / "data"
            qb_save = data_dir / "QbPartial"
            qb_save.mkdir(parents=True)

            hash_a = "a" * 40
            hash_b = "b" * 40
            hash_c = "c" * 40
            torrents = {
                hash_a: {
                    "hash": hash_a,
                    "name": "task-a.bin",
                    "progress": 0.6,
                    "size": 1000,
                    "amount_left": 400,
                    "dlspeed": 512,
                    "upspeed": 0,
                    "state": "downloading",
                    "save_path": str(qb_save),
                },
                hash_b: {
                    "hash": hash_b,
                    "name": "task-b.bin",
                    "progress": 1.0,
                    "size": 1000,
                    "amount_left": 0,
                    "dlspeed": 0,
                    "upspeed": 0,
                    "state": "uploading",
                    "save_path": str(qb_save),
                },
                hash_c: {
                    "hash": hash_c,
                    "name": "task-c.bin",
                    "progress": 1.0,
                    "size": 1000,
                    "amount_left": 0,
                    "dlspeed": 0,
                    "upspeed": 0,
                    "state": "uploading",
                    "save_path": str(qb_save),
                },
            }
            files_requested: list[str] = []

            class PartialTimeoutQbDriver(QbittorrentWebApiDriver):
                def _request(
                    self,
                    method: str,
                    path: str,
                    form_fields: dict[str, Any] | None = None,
                    *,
                    allow_404_fallback: bool = False,
                    mark_add_rejected: bool = False,
                ) -> tuple[int, bytes]:
                    parsed = urllib.parse.urlparse(path)
                    qs = urllib.parse.parse_qs(parsed.query)
                    if parsed.path == "/api/v2/torrents/info":
                        h_q = (qs.get("hashes") or [""])[0]
                        rows = [torrents[p.lower()] for p in h_q.split("|") if p.lower() in torrents]
                        return 200, json.dumps(rows).encode("utf-8")
                    if parsed.path == "/api/v2/torrents/files":
                        h = (qs.get("hash") or [""])[0].lower()
                        files_requested.append(h)
                        raise SecurityBoundaryError("ENGINE_UNAVAILABLE", "files request timed out", 503)
                    return 200, b"Ok."

            qb_drv = PartialTimeoutQbDriver(
                api_url="http://127.0.0.1:18088",
                host_data_root=data_dir,
                container_download_root=str(data_dir),
            )
            qb = self._make_backend(
                provider_id="qbittorrent",
                state_dir=root / "qb-partial-st",
                pool_mount=pool_mount,
                driver=qb_drv,
                require_pool_ready=False,
            )

            with qb._lock:
                for idx, (h, name) in enumerate([(hash_a, "task-a.bin"), (hash_b, "task-b.bin"), (hash_c, "task-c.bin")], start=1):
                    qb._state["tasks"].append(
                        {
                            "id": f"qb-part-{idx:012x}",
                            "engineGid": h,
                            "name": name,
                            "sourceUri": f"magnet:?xt=urn:btih:{h}&dn={name}",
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
                            "savePath": "/nas/pool0/u10001/data/QbPartial",
                            "peersText": "",
                        }
                    )
                qb._persist_locked()

            st = qb.get_status()
            pct_by_name = {t["name"]: t["percent"] for t in st["tasks"]}
            # Task A must retain its 60% from batch info; B and C remain at 0%
            self.assertEqual(pct_by_name["task-a.bin"], 60)
            self.assertEqual(pct_by_name["task-b.bin"], 0)
            self.assertEqual(pct_by_name["task-c.bin"], 0)
            # After B's files request fails with ENGINE_UNAVAILABLE, C must NOT trigger another files request
            self.assertEqual(files_requested, [hash_b])

    def test_qbittorrent_batch_preserves_succeeded_chunk_when_second_chunk_response_is_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u10001" / "data"
            qb_save = data_dir / "QbChunk"
            qb_save.mkdir(parents=True)

            task_count = 101
            qb_hashes = [f"{i:040x}" for i in range(1, task_count + 1)]
            hash_101 = qb_hashes[-1]
            second_chunk_body = [b'[{"hash": "truncated']

            def _chunked_info(req: MockHTTPRequest) -> Any:
                req_hashes = [p.lower() for p in req.query_first("hashes").split("|") if p]
                if hash_101 in req_hashes and len(req_hashes) == 1:
                    return MockHTTPResponse(200, second_chunk_body[0], content_type="application/json")
                return [
                    {
                        "hash": h,
                        "name": f"chunk-{idx}.bin",
                        "progress": 0.6,
                        "size": 1000,
                        "amount_left": 400,
                        "dlspeed": 2048,
                        "upspeed": 0,
                        "state": "downloading",
                        "save_path": str(qb_save),
                    }
                    for idx, h in enumerate(req_hashes, start=1)
                ]

            srv = MockHTTPServer({("GET", "/api/v2/torrents/info"): _chunked_info}).start()
            self.addCleanup(srv.stop)

            qb = self._make_backend(
                provider_id="qbittorrent",
                state_dir=root / "qb-chunk-st",
                pool_mount=pool_mount,
                driver=QbittorrentWebApiDriver(
                    api_url=srv.url,
                    host_data_root=data_dir,
                    container_download_root=str(data_dir),
                ),
                require_pool_ready=False,
            )

            with qb._lock:
                for idx, h in enumerate(qb_hashes, start=1):
                    qb._state["tasks"].append(
                        {
                            "id": f"qb-c-{idx:012x}",
                            "engineGid": h,
                            "name": f"chunk-{idx}.bin",
                            "sourceUri": f"magnet:?xt=urn:btih:{h}&dn=chunk-{idx}.bin",
                            "sizeText": "1000 B",
                            "expectedBytes": 1000,
                            "totalBytes": 1000,
                            "downloadedBytes": 150,
                            "downloadedSizeText": "150 B",
                            "createdAtNs": time.time_ns(),
                            "preexistingTarget": None,
                            "downloadSpeedText": "0 B/s",
                            "uploadSpeedText": "0 B/s",
                            "etaText": "",
                            "percent": 15,
                            "serverConfirmedCompleted": False,
                            "status": "transferring",
                            "category": "downloading",
                            "engineStatus": "downloading",
                            "savePath": "/nas/pool0/u10001/data/QbChunk",
                            "peersText": "",
                        }
                    )
                qb._persist_locked()

            # 1) Second chunk returns truncated/incomplete JSON: first 100 update to 60%, 101st stays at 15%
            st = qb.get_status()
            by_id = {t["id"]: t for t in st["tasks"]}
            for idx in range(1, 101):
                t = by_id[f"qb-c-{idx:012x}"]
                self.assertEqual(t["percent"], 60)
                self.assertEqual(t["status"], "transferring")
            t101 = by_id[f"qb-c-{task_count:012x}"]
            self.assertEqual(t101["percent"], 15)
            self.assertEqual(t101["status"], "transferring")
            self.assertNotEqual(t101.get("engineStatus"), "missing")

            # 2) Second chunk returns empty or non-list JSON: still NOT treated as valid empty list / engineMissing
            for bad_payload in (b"", b"{}"):
                second_chunk_body[0] = bad_payload
                st_bad = qb.get_status()
                t101_bad = {t["id"]: t for t in st_bad["tasks"]}[f"qb-c-{task_count:012x}"]
                self.assertEqual(t101_bad["percent"], 15)
                self.assertEqual(t101_bad["status"], "transferring")
                self.assertNotEqual(t101_bad.get("engineStatus"), "missing")


if __name__ == "__main__":
    unittest.main()
