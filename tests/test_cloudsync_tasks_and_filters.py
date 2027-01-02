"""R5 CloudSync tests: task migration, in-place updates, filters, history pagination, and bidirectional conflicts."""

from __future__ import annotations

import base64
import contextlib
import copy
import errno
import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import stat
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from unittest import mock
from unittest.mock import patch

from hub.deploy import _deploy_lock
from hub.security import SecurityBoundaryError, atomic_write_private_bytes
from shared.plugin_families.cloudsync import (
    MAX_BACKEND_STATE_JSON_BYTES,
    CloudProviderError,
    CloudSyncBackend,
    RealHttpCloudProviderGateway,
    TransferIoGuard,
    backend_core as cs_backend_core,
    backend_history as cs_backend_history,
    bidirectional as cs_bidirectional,
    http_server as cs_http_server,
    io_guard as cs_io_guard,
    ledger as cs_ledger,
    private_io as cs_private_io,
    transfer_fs as cs_transfer_fs,
    transfer_http as cs_transfer_http,
    run_cloudsync_cli,
)
from shared.plugin_families.cloudsync.filters import _parse_provider_int, normalize_cloud_remote_path
from shared.plugin_families.cloudsync.transfer_http import (
    _HttpHttpsOnlyRedirectHandler,
    _build_transfer_opener,
    _map_storage_http_error,
    _stream_download_with_range_and_verify,
    _urlopen_transfer,
    _validate_provider_transfer_url,
)
from tests._helpers import start_test_server
from tests.helpers.cloudsync_fixtures import (
    CloudSyncHTTPServer,
    AliyunDriveOpenTransferAdapter,
    Open115TransferAdapter,
    StubCloudGateway,
    _NO_PROXY_OPEN,
    _build_oss_v1_url_and_headers,
    _connect_stub,
    _http_client,
    _run_capture,
    _send_json_resp,
    _wait_until,
    xmhub_115sync_adapter,
    xmhub_115sync_upload,
    xmhub_alipan_adapter,
    xmhub_alipan_upload,
)


class CloudSyncTasksAndFiltersTest(unittest.TestCase):
    def test_existing_task_migration_and_in_place_update_with_checkpoint_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            (data_root / "Photos").mkdir(parents=True)
            (data_root / "Docs").mkdir(parents=True)
            state_dir = root / "state"
            state_dir.mkdir(parents=True)

            # Seed legacy state.json without filters, rate limits, or conflictPolicy.
            legacy_state = {
                "schemaVersion": 1,
                "savedAppId": "legacy-app-1",
                "sessionEpoch": 3,
                "phase": "connected",
                "activeAccountId": "acct-mig",
                "accounts": {
                    "acct-mig": {
                        "accountId": "acct-mig",
                        "accountName": "LegacyUser",
                        "quotaUsedText": "1 GB",
                        "quotaTotalText": "10 GB",
                        "completedPaths": [],
                        "tasks": [
                            {
                                "id": "115sync-task-legacy1",
                                "accountId": "acct-mig",
                                "name": "Legacy Photos",
                                "direction": "download",
                                "nasPath": "/nas/pool0/u10001/data/Photos",
                                "cloudPath": "/Photos",
                                "schedule": "6h",
                                "percent": 42,
                                "offsetBytes": 8192,
                                "serverConfirmedCompleted": False,
                                "status": "paused",
                                "lastRunText": "已暂停",
                            }
                        ],
                    }
                },
            }
            atomic_write_private_bytes(
                state_dir / "cloudsync-state.json",
                (json.dumps(legacy_state) + "\n").encode("utf-8"),
                mode=0o600,
            )

            gw = StubCloudGateway()
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text(
                "<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>",
                encoding="utf-8",
            )
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
            )
            srv = CloudSyncHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                dev=False,
                trusted_proxy=True,
                proxy_token="cs-proxy-tok",
            )
            start_test_server(srv)
            try:
                _base, _hdrs, post = _http_client(srv)
                # 1. Verify legacy migration defaults & preserved direction
                st = backend.get_status()
                task = st["tasks"][0]
                self.assertEqual(task["direction"], "download")
                self.assertEqual(
                    task["filters"],
                    {"excludeGlobs": [], "excludeExtensions": [], "maxFileSizeBytes": 0},
                )
                self.assertEqual(task["uploadLimitKbps"], 0)
                self.assertEqual(task["downloadLimitKbps"], 0)
                self.assertEqual(task["conflictPolicy"], "conflict_copy")

                # Seed a dummy checkpoint ledger & baseline to test preserve vs reset
                p_dir = state_dir / "accounts" / backend._account_storage_slug("acct-mig") / "partials"
                p_dir.mkdir(parents=True, exist_ok=True)
                ledger_file = p_dir / "115sync-task-legacy1-__transfer_ledger__.upload-session.json"
                ledger_file.write_text('{"completedFiles":{}}', encoding="utf-8")
                baseline_file = backend._task_baseline_path("acct-mig", "115sync-task-legacy1")
                baseline_file.parent.mkdir(parents=True, exist_ok=True)
                baseline_file.write_text('{"schemaVersion":1,"files":{}}', encoding="utf-8")

                # 2. Validation guards on POST /api/tasks/update
                code, err = post(
                    "/api/tasks/update",
                    {"taskId": "115sync-task-legacy1", "name": "Bad"},
                )
                self.assertEqual(code, 400)
                self.assertEqual(err["errorCode"], "MISSING_EXPECTED_ACCOUNT")

                code, err = post(
                    "/api/tasks/update",
                    {
                        "taskId": "115sync-task-legacy1",
                        "name": "BadAcct",
                        "expectedAccountId": "wrong-acct",
                        "expectedSessionEpoch": 3,
                    },
                )
                self.assertEqual(code, 409)
                self.assertEqual(err["errorCode"], "ACCOUNT_CHANGED")

                code, err = post(
                    "/api/tasks/update",
                    {
                        "taskId": "115sync-task-legacy1",
                        "name": "BadEpoch",
                        "expectedAccountId": "acct-mig",
                        "expectedSessionEpoch": 99,
                    },
                )
                self.assertEqual(code, 409)
                self.assertEqual(err["errorCode"], "ACCOUNT_SESSION_CHANGED")

                # 3. Non-structural update preserves checkpoint, percent, ledger & baseline
                code, resp = post(
                    "/api/tasks/update",
                    {
                        "taskId": "115sync-task-legacy1",
                        "name": "Legacy Photos Updated",
                        "schedule": "1h",
                        "filters": {
                            "excludeGlobs": ["*.tmp", "@eaDir/**"],
                            "excludeExtensions": ["log", ".PART"],
                            "maxFileSizeBytes": 10485760,
                        },
                        "uploadLimitKbps": 512,
                        "downloadLimitKbps": 1024,
                        "conflictPolicy": "prefer_local",
                        "expectedAccountId": "acct-mig",
                        "expectedSessionEpoch": 3,
                    },
                )
                self.assertEqual(code, 200)
                self.assertEqual(resp["task"]["name"], "Legacy Photos Updated")
                self.assertEqual(resp["task"]["percent"], 42)
                self.assertEqual(resp["task"]["filters"]["excludeExtensions"], [".log", ".part"])
                self.assertEqual(resp["task"]["uploadLimitKbps"], 512)
                self.assertEqual(resp["task"]["downloadLimitKbps"], 1024)
                self.assertEqual(resp["task"]["conflictPolicy"], "prefer_local")
                self.assertTrue(ledger_file.exists())
                self.assertTrue(baseline_file.exists())

                # 4. Structural update (direction -> bidirectional) resets checkpoints & ledgers
                code, resp2 = post(
                    "/api/tasks/update",
                    {
                        "taskId": "115sync-task-legacy1",
                        "direction": "bidirectional",
                        "expectedAccountId": "acct-mig",
                        "expectedSessionEpoch": 3,
                    },
                )
                self.assertEqual(code, 200)
                self.assertEqual(resp2["task"]["direction"], "bidirectional")
                self.assertEqual(resp2["task"]["percent"], 0)
                self.assertFalse(ledger_file.exists())
                self.assertFalse(baseline_file.exists())
            finally:
                srv.shutdown()
                srv.server_close()
                backend.close()

            # 5. Restart persistence check
            backend2 = CloudSyncBackend(
                provider_id="115sync",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
            )
            try:
                t2 = backend2.get_status()["tasks"][0]
                self.assertEqual(t2["name"], "Legacy Photos Updated")
                self.assertEqual(t2["direction"], "bidirectional")
                self.assertEqual(t2["uploadLimitKbps"], 512)
                self.assertEqual(t2["downloadLimitKbps"], 1024)
                self.assertEqual(t2["conflictPolicy"], "prefer_local")
                self.assertEqual(t2["filters"]["excludeGlobs"], ["*.tmp", "@eaDir/**"])
            finally:
                backend2.close()

    def test_filters_history_pagination_and_bidirectional_conflicts_both_providers(self) -> None:
        """End-to-end test for exclusion filters, transfer history, and bidirectional sync on 115 & Aliyun."""
        for prov in ("115sync", "aliyundrivesync"):
            with self.subTest(provider=prov), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pool_mount = root / "nas" / "pool0"
                nas_dir = pool_mount / "u10001" / "data" / "SyncDir"
                nas_dir.mkdir(parents=True)

                # In-memory mock cloud storage supporting both 115 and Aliyun Drive APIs
                # Maps rel_posix -> {"content": bytes, "mtime": int, "fid": str}
                cloud_files: dict[str, dict[str, Any]] = {}
                cloud_lock = threading.Lock()
                seq = [100]
                up_pending: dict[str, dict[str, Any]] = {}
                srv_url = [""]

                def _put_cloud(rel: str, data: bytes, mtime: int, fid: str | None = None) -> str:
                    with cloud_lock:
                        if not fid:
                            seq[0] += 1
                            fid = f"fid-{seq[0]}"
                        cloud_files[rel] = {"content": data, "mtime": mtime, "fid": fid}
                        return fid

                def _cloud_children(prefix: str) -> tuple[list[str], list[tuple[str, dict[str, Any]]]]:
                    dirs: set[str] = set()
                    files: list[tuple[str, dict[str, Any]]] = []
                    with cloud_lock:
                        for rel, meta in sorted(cloud_files.items()):
                            if prefix:
                                if not rel.startswith(prefix + "/"):
                                    continue
                                rest = rel[len(prefix) + 1 :]
                            else:
                                rest = rel
                            if "/" in rest:
                                dirs.add(rest.split("/", 1)[0])
                            else:
                                files.append((rest, dict(meta)))
                    return sorted(dirs), files

                # Folder ID <-> prefix mapping
                folder_id_to_prefix: dict[str, str] = {"root": "", "0": "", "sync-root": ""}
                prefix_to_folder_id: dict[str, str] = {"": "sync-root"}

                def _ensure_folder_id(prefix: str) -> str:
                    if prefix in prefix_to_folder_id:
                        return prefix_to_folder_id[prefix]
                    seq[0] += 1
                    fid = f"fld-{seq[0]}"
                    prefix_to_folder_id[prefix] = fid
                    folder_id_to_prefix[fid] = prefix
                    return fid

                class _DualCloudHandler(BaseHTTPRequestHandler):
                    def log_message(self, *_a: Any) -> None:
                        return

                    def do_GET(self) -> None:
                        parsed = urllib.parse.urlsplit(self.path)
                        qs = urllib.parse.parse_qs(parsed.query)
                        if parsed.path.startswith("/cdn/"):
                            fid = parsed.path.rsplit("/", 1)[-1]
                            with cloud_lock:
                                target = next((m for m in cloud_files.values() if m["fid"] == fid), None)
                            if not target:
                                self.send_response(404); self.end_headers(); return
                            data = target["content"]
                            self.send_response(200)
                            self.send_header("Content-Length", str(len(data)))
                            self.end_headers()
                            self.wfile.write(data)
                            return
                        if parsed.path == "/open/user/info":
                            _send_json_resp(self, 200, {"state": True, "data": {"user_id": "u-115", "user_name": "U115"}})
                            return
                        if parsed.path == "/open/folder/get_info":
                            _send_json_resp(self, 200, {"state": True, "data": {"file_id": "sync-root", "file_name": "CloudRoot", "file_category": "0"}})
                            return
                        if parsed.path == "/open/ufile/files":
                            cid = (qs.get("cid") or ["sync-root"])[0]
                            prefix = folder_id_to_prefix.get(cid, "")
                            dirs, files = _cloud_children(prefix)
                            rows: list[dict[str, Any]] = []
                            for d in dirs:
                                sub_p = f"{prefix}/{d}" if prefix else d
                                rows.append({"fid": _ensure_folder_id(sub_p), "fn": d, "fc": "0", "fs": 0})
                            for name, meta in files:
                                rows.append({
                                    "fid": meta["fid"],
                                    "fn": name,
                                    "fc": "1",
                                    "fs": len(meta["content"]),
                                    "sha1": hashlib.sha1(meta["content"]).hexdigest().upper(),
                                    "pc": f"pc-{meta['fid']}",
                                    "upt": meta["mtime"],
                                })
                            _send_json_resp(self, 200, {"state": True, "count": len(rows), "data": rows})
                            return
                        if parsed.path == "/open/upload/get_token":
                            _send_json_resp(self, 200, {
                                "state": True,
                                "data": {
                                    "endpoint": srv_url[0],
                                    "AccessKeyId": "ak",
                                    "AccessKeySecret": "sk",
                                    "SecurityToken": "st",
                                },
                            })
                            return
                        _send_json_resp(self, 404, {})

                    def do_PUT(self) -> None:
                        n = int(self.headers.get("Content-Length") or 0)
                        data = self.rfile.read(n)
                        parsed = urllib.parse.urlsplit(self.path)
                        qs = urllib.parse.parse_qs(parsed.query)
                        if parsed.path.startswith("/bkt/"):
                            obj_key = urllib.parse.unquote(parsed.path[len("/bkt/") :])
                            info = up_pending.setdefault(obj_key, {"rel": obj_key, "parts": {}})
                            if "partNumber" in qs or "uploadId" in qs:
                                pno = int((qs.get("partNumber") or ["1"])[0])
                                info.setdefault("parts", {})[pno] = data
                                self.send_response(200)
                                self.send_header("ETag", f'"e{pno}"')
                                self.send_header("Content-Length", "0")
                                self.end_headers()
                                return
                            fid = _put_cloud(info.get("rel", obj_key), data, int(time.time()))
                            _send_json_resp(self, 200, {"state": True, "data": {"file_id": fid}})
                            return
                        if parsed.path.startswith("/ali-oss/"):
                            parts = parsed.path.split("/")
                            uid = parts[2]
                            pno = int(parts[3])
                            up_pending.setdefault(uid, {}).setdefault("parts", {})[pno] = data
                            self.send_response(200)
                            self.send_header("ETag", f'"p{pno}"')
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        self.send_response(404); self.end_headers()

                    def do_POST(self) -> None:
                        n = int(self.headers.get("Content-Length") or 0)
                        raw = self.rfile.read(n)
                        parsed = urllib.parse.urlsplit(self.path)
                        qs = urllib.parse.parse_qs(parsed.query)
                        # 115 OSS multipart initiate (?uploads) and complete (?uploadId=)
                        if parsed.path.startswith("/bkt/"):
                            obj_key = urllib.parse.unquote(parsed.path[len("/bkt/") :])
                            if "uploads" in parsed.query and "uploadId" not in qs:
                                xml_body = f"<InitiateMultipartUploadResult><UploadId>up-{seq[0]}</UploadId></InitiateMultipartUploadResult>".encode("utf-8")
                                seq[0] += 1
                                self.send_response(200)
                                self.send_header("Content-Type", "application/xml")
                                self.send_header("Content-Length", str(len(xml_body)))
                                self.end_headers()
                                self.wfile.write(xml_body)
                                return
                            info = up_pending.get(obj_key, {})
                            rel = info.get("rel", obj_key)
                            parts_map = info.get("parts", {})
                            blob = b"".join(v for _, v in sorted(parts_map.items()))
                            fid = _put_cloud(rel, blob, int(time.time()))
                            _send_json_resp(self, 200, {"state": True, "data": {"file_id": fid}})
                            return
                        # Form-encoded 115 endpoints
                        if parsed.path.startswith("/open/"):
                            form = {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode("utf-8", errors="replace")).items()}
                            if parsed.path == "/open/folder/get_info":
                                _send_json_resp(self, 200, {"state": True, "data": {"file_id": "sync-root", "file_name": "CloudRoot", "file_category": "0"}})
                                return
                            if parsed.path == "/open/folder/add":
                                parent_p = folder_id_to_prefix.get(form.get("pid", "sync-root"), "")
                                name = form.get("file_name", "")
                                if form.get("pid") in ("0", "root") and name == "CloudRoot":
                                    _send_json_resp(self, 200, {"state": True, "data": {"file_id": "sync-root"}})
                                    return
                                sub_p = f"{parent_p}/{name}" if parent_p else name
                                _send_json_resp(self, 200, {"state": True, "data": {"file_id": _ensure_folder_id(sub_p)}})
                                return
                            if parsed.path == "/open/ufile/downurl":
                                pc = form.get("pick_code", "")
                                fid = pc[3:] if pc.startswith("pc-") else pc
                                _send_json_resp(self, 200, {"state": True, "data": {fid: {"url": {"url": f"{srv_url[0]}/cdn/{fid}"}}}})
                                return
                            if parsed.path == "/open/upload/init":
                                target = form.get("target", "U_1_sync-root")
                                cid = target.split("_", 2)[-1]
                                parent_p = folder_id_to_prefix.get(cid, "")
                                fname = form.get("file_name", "")
                                rel = f"{parent_p}/{fname}" if parent_p else fname
                                obj_key = f"obj-{seq[0]}-{rel}"
                                seq[0] += 1
                                up_pending[obj_key] = {"rel": rel, "parts": {}}
                                _send_json_resp(self, 200, {
                                    "state": True,
                                    "data": {
                                        "status": 1,
                                        "bucket": "bkt",
                                        "object": obj_key,
                                        "callback": {"callback": "cb", "callback_var": "cv"},
                                    },
                                })
                                return
                            _send_json_resp(self, 404, {})
                            return
                        # JSON Aliyun endpoints
                        body = json.loads(raw.decode("utf-8")) if raw else {}
                        if parsed.path == "/adrive/v1.0/user/getDriveInfo":
                            _send_json_resp(self, 200, {"user_id": "u-ali", "nick_name": "UAli", "default_drive_id": "drv-1"})
                            return
                        if parsed.path == "/adrive/v1.0/openFile/get_by_path":
                            _send_json_resp(self, 200, {"file_id": "sync-root", "type": "folder"})
                            return
                        if parsed.path == "/adrive/v1.0/openFile/list":
                            pid = str(body.get("parent_file_id") or "sync-root")
                            prefix = folder_id_to_prefix.get(pid, "")
                            dirs, files = _cloud_children(prefix)
                            items: list[dict[str, Any]] = []
                            for d in dirs:
                                sub_p = f"{prefix}/{d}" if prefix else d
                                items.append({"file_id": _ensure_folder_id(sub_p), "name": d, "type": "folder", "size": 0})
                            for name, meta in files:
                                items.append({
                                    "file_id": meta["fid"],
                                    "name": name,
                                    "type": "file",
                                    "size": len(meta["content"]),
                                    "content_hash_name": "sha1",
                                    "content_hash": hashlib.sha1(meta["content"]).hexdigest().upper(),
                                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(meta["mtime"])),
                                })
                            _send_json_resp(self, 200, {"items": items, "next_marker": ""})
                            return
                        if parsed.path == "/adrive/v1.0/openFile/getDownloadUrl":
                            fid = str(body.get("file_id") or "")
                            _send_json_resp(self, 200, {"url": f"{srv_url[0]}/cdn/{fid}"})
                            return
                        if parsed.path == "/adrive/v1.0/openFile/create":
                            parent_id = str(body.get("parent_file_id") or "sync-root")
                            name = str(body.get("name") or "")
                            if body.get("type") == "folder" and parent_id == "root" and name == "CloudRoot":
                                _send_json_resp(self, 200, {"file_id": "sync-root", "type": "folder"})
                                return
                            parent_p = folder_id_to_prefix.get(parent_id, "")
                            rel = f"{parent_p}/{name}" if parent_p else name
                            if body.get("type") == "folder":
                                _send_json_resp(self, 200, {"file_id": _ensure_folder_id(rel), "type": "folder"})
                                return
                            seq[0] += 1
                            uid = f"u-{seq[0]}"
                            fid = f"fid-{seq[0]}"
                            up_pending[uid] = {"rel": rel, "fid": fid, "parts": {}}
                            _send_json_resp(self, 200, {
                                "file_id": fid,
                                "upload_id": uid,
                                "rapid_upload": False,
                                "part_info_list": [
                                    {"part_number": p["part_number"], "upload_url": f"{srv_url[0]}/ali-oss/{uid}/{p['part_number']}"}
                                    for p in body.get("part_info_list", [])
                                ],
                            })
                            return
                        if parsed.path == "/adrive/v1.0/openFile/complete":
                            uid = str(body.get("upload_id") or "")
                            info = up_pending[uid]
                            blob = b"".join(v for _, v in sorted(info["parts"].items()))
                            fid = _put_cloud(info["rel"], blob, int(time.time()), fid=info["fid"])
                            _send_json_resp(self, 200, {"file_id": fid, "name": info["rel"].rsplit("/", 1)[-1]})
                            return
                        _send_json_resp(self, 404, {})

                srv = ThreadingHTTPServer(("127.0.0.1", 0), _DualCloudHandler)
                srv_url[0] = f"http://127.0.0.1:{srv.server_address[1]}"
                start_test_server(srv)

                # Seed initial files: local-only, remote-only, shared, plus excluded files on both sides
                now_ts = int(time.time())
                (nas_dir / "local_only.txt").write_bytes(b"local-v1")
                (nas_dir / "shared.txt").write_bytes(b"shared-v1")
                (nas_dir / "keep_remote.txt").write_bytes(b"keep-v1")
                (nas_dir / "skip.tmp").write_bytes(b"ignored-ext")
                (nas_dir / "big.dat").write_bytes(b"X" * 2048)
                _put_cloud("remote_only.txt", b"remote-v1", now_ts - 60)
                _put_cloud("shared.txt", b"shared-v1", now_ts - 60)
                _put_cloud("keep_remote.txt", b"keep-v1", now_ts - 60)
                _put_cloud("secret.bak", b"ignored-glob", now_ts - 60)

                gw = RealHttpCloudProviderGateway(
                    timeout_sec=4.0,
                    api_base_overrides={"115sync": srv_url[0], "aliyundrivesync": srv_url[0]},
                )
                st_dir = root / f"st-{prov}"
                backend = CloudSyncBackend(
                    provider_id=prov,
                    state_dir=st_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    start_workers=False,
                )
                try:
                    # Bind account directly in state
                    acct_id = "u-115" if prov == "115sync" else "u-ali"
                    with backend._lock:
                        backend._state["savedAppId"] = "app-bidir"
                        backend._state["phase"] = "connected"
                        backend._state["activeAccountId"] = acct_id
                        backend._state.setdefault("accounts", {})[acct_id] = {
                            "accountId": acct_id,
                            "accountName": "BidirUser",
                            "quotaUsedText": "1 GB",
                            "quotaTotalText": "10 GB",
                            "completedPaths": [],
                            "accessToken": "tok-1",
                            "refreshToken": "ref-1",
                        }
                        backend._persist_locked()

                    task = backend.create_task(
                        name="BidirSync",
                        direction="bidirectional",
                        nas_path="/nas/pool0/u10001/data/SyncDir",
                        cloud_path="/CloudRoot",
                        schedule="manual",
                        filters={
                            "excludeGlobs": ["*.bak"],
                            "excludeExtensions": [".tmp"],
                            "maxFileSizeBytes": 1024,
                        },
                        conflict_policy="conflict_copy",
                    )

                    # Round 1: initial bidirectional sync + filter enforcement
                    backend.mutate_task(task_id=task["id"], action="run_now")
                    with backend._lock:
                        seq1 = int(
                            next(
                                t
                                for t in backend._state["accounts"][acct_id]["tasks"]
                                if t["id"] == task["id"]
                            )["runSeq"]
                        )
                    backend._execute_transfer_job(
                        worker_epoch=backend.current_epoch(),
                        account_id=acct_id,
                        task_id=task["id"],
                        run_seq=seq1,
                    )
                    self.assertEqual(cloud_files["local_only.txt"]["content"], b"local-v1")
                    self.assertEqual((nas_dir / "remote_only.txt").read_bytes(), b"remote-v1")
                    # Excluded files were NOT transferred
                    self.assertNotIn("skip.tmp", cloud_files)
                    self.assertNotIn("big.dat", cloud_files)
                    self.assertFalse((nas_dir / "secret.bak").exists())

                    hist1 = backend.get_task_history(task_id=task["id"], page=1, page_size=50)
                    statuses1 = {(e["path"], e["status"]) for e in hist1["entries"]}
                    self.assertIn(("skip.tmp", "skipped"), statuses1)
                    self.assertIn(("big.dat", "skipped"), statuses1)
                    self.assertIn(("secret.bak", "skipped"), statuses1)
                    self.assertIn(("local_only.txt", "transferred"), statuses1)
                    self.assertIn(("remote_only.txt", "transferred"), statuses1)

                    # Round 2: delete keep_remote.txt locally (must NOT auto-delete remote),
                    # and create two-sided conflict on shared.txt (local newer, remote older)
                    (nas_dir / "keep_remote.txt").unlink()
                    (nas_dir / "shared.txt").write_bytes(b"shared-LOCAL-newer")
                    os.utime(nas_dir / "shared.txt", (now_ts + 120, now_ts + 120))
                    _put_cloud("shared.txt", b"shared-REMOTE-older", now_ts + 30)

                    backend.mutate_task(task_id=task["id"], action="run_now")
                    with backend._lock:
                        seq2 = int(
                            next(
                                t
                                for t in backend._state["accounts"][acct_id]["tasks"]
                                if t["id"] == task["id"]
                            )["runSeq"]
                        )
                    backend._execute_transfer_job(
                        worker_epoch=backend.current_epoch(),
                        account_id=acct_id,
                        task_id=task["id"],
                        run_seq=seq2,
                    )
                    # Deletion was NOT auto-propagated to cloud
                    self.assertIn("keep_remote.txt", cloud_files)
                    # Canonical shared.txt has newer local content on both sides
                    self.assertEqual((nas_dir / "shared.txt").read_bytes(), b"shared-LOCAL-newer")
                    self.assertEqual(cloud_files["shared.txt"]["content"], b"shared-LOCAL-newer")
                    # Conflict copy for remote side exists on both NAS and cloud
                    conflict_locals = list(nas_dir.glob("shared.conflict-*-remote.txt"))
                    self.assertEqual(len(conflict_locals), 1)
                    self.assertEqual(conflict_locals[0].read_bytes(), b"shared-REMOTE-older")
                    self.assertIn(conflict_locals[0].name, cloud_files)
                    self.assertEqual(cloud_files[conflict_locals[0].name]["content"], b"shared-REMOTE-older")

                    # Conflicted event recorded in history
                    hist2 = backend.get_task_history(task_id=task["id"], page=1, page_size=50)
                    self.assertTrue(
                        any(e["path"] == "shared.txt" and e["status"] == "conflicted" for e in hist2["entries"])
                    )

                    # History rotation cap & pagination
                    for idx in range(260):
                        backend._append_task_history(
                            acct_id,
                            task["id"],
                            path=f"batch/file-{idx}.bin",
                            direction="bidirectional",
                            status="transferred",
                            bytes_count=100,
                            reason="ok " + ("x" * 120),
                        )
                    p1 = backend.get_task_history(task_id=task["id"], page=1, page_size=10)
                    p2 = backend.get_task_history(task_id=task["id"], page=2, page_size=10)
                    h_path = backend._task_history_path(acct_id, task["id"])
                    self.assertLessEqual(h_path.stat().st_size, MAX_BACKEND_STATE_JSON_BYTES)
                    self.assertEqual(len(p1["entries"]), 10)
                    self.assertEqual(len(p2["entries"]), 10)
                    self.assertNotEqual(p1["entries"][0]["id"], p2["entries"][0]["id"])
                    self.assertGreater(p1["total"], 10)
                    self.assertGreaterEqual(p1["totalPages"], 2)
                    self.assertTrue(p1["hasMore"])

                    # Delete task cleans up history and baseline files
                    b_path = backend._task_baseline_path(acct_id, task["id"])
                    self.assertTrue(h_path.exists())
                    self.assertTrue(b_path.exists())
                    backend.mutate_task(task_id=task["id"], action="delete")
                    self.assertFalse(h_path.exists())
                    self.assertFalse(b_path.exists())
                finally:
                    backend.close()
                    srv.shutdown()
                    srv.server_close()
