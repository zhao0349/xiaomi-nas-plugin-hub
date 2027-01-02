"""R5 CloudSync tests: stat identity persistence, fast-skip backfill, and mid-run edit/delete detection."""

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


class CloudSyncFastSkipIdentityTest(unittest.TestCase):
    def test_115_upload_persists_stat_identity_fast_skips_and_backfills(self):
        stat_keys = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            source.mkdir()
            rapid_file = source / "rapid.bin"
            zero_file = source / "empty.bin"
            normal_file = source / "normal.bin"
            rapid_file.write_bytes(b"rapid-v1")
            zero_file.write_bytes(b"")
            normal_file.write_bytes(b"normal-v1")

            state = root / "state"
            state.mkdir()
            factory = lambda key: state / f"{key}.json"
            guard = TransferIoGuard()
            adapter = Open115TransferAdapter(
                api_base="https://example.invalid",
                timeout_sec=2,
                part_bytes=65536,
                map_http_error=RealHttpCloudProviderGateway._map_http_error,
            )

            remote_files: dict[str, dict[str, object]] = {}
            pending_objects: dict[str, dict[str, object]] = {}
            upload_inits: list[str] = []
            list_calls = 0
            next_fid = 1

            def request_115(_method, path, _token, *, form=None, **_kw):
                nonlocal next_fid
                self.assertEqual(path, "/open/upload/init")
                assert isinstance(form, dict)
                fname = form["file_name"]
                fsize = int(form["file_size"])
                fsha1 = form["fileid"].upper()
                upload_inits.append(fname)
                if fname == "rapid.bin":
                    fid = f"fid-115-{next_fid}"
                    next_fid += 1
                    remote_files[fid] = {"fn": fname, "fc": "1", "fid": fid, "fs": fsize, "sha1": fsha1}
                    return {}, {"status": 2, "file_id": fid}
                obj_key = f"obj-{next_fid}-{fname}"
                fid = f"fid-115-{next_fid}"
                next_fid += 1
                pending_objects[obj_key] = {"fn": fname, "fid": fid, "fs": fsize, "sha1": fsha1}
                return {}, {
                    "status": 1,
                    "bucket": "bkt",
                    "object": obj_key,
                    "pick_code": f"pc-{fid}",
                    "callback": {"callback": "e30=", "callback_var": "e30="},
                }

            def list_children(_token, _cid):
                nonlocal list_calls
                list_calls += 1
                return list(remote_files.values())

            def urlopen_transfer(req, **_kw):
                url = req.full_url
                method = req.get_method()
                obj_key = url.split("bkt.oss.invalid/", 1)[1].split("?", 1)[0]
                meta = pending_objects[obj_key]
                if method == "POST" and "uploads" in url:
                    return contextlib.nullcontext(
                        io.BytesIO(b"<InitiateMultipartUploadResult><UploadId>up-1</UploadId></InitiateMultipartUploadResult>")
                    )
                if method == "PUT" and "partNumber=" in url:
                    req.data.read()
                    resp = io.BytesIO(b"")
                    resp.headers = {"ETag": '"etag-1"'}
                    return contextlib.nullcontext(resp)
                # Zero-byte PUT or multipart Complete POST
                fid = str(meta["fid"])
                remote_files[fid] = {
                    "fn": meta["fn"],
                    "fc": "1",
                    "fid": fid,
                    "fs": meta["fs"],
                    "sha1": meta["sha1"],
                }
                return contextlib.nullcontext(io.BytesIO(json.dumps({"state": True, "data": {"file_id": fid}}).encode("utf-8")))

            progress_events: list[tuple[int, int, bool]] = []

            def run_upload():
                progress_events.clear()
                return adapter.execute_upload(
                    access_token="tok",
                    host_nas_dir=source,
                    cloud_path="/Backup",
                    resume_offset_bytes=0,
                    progress_callback=lambda pct, offset, done: (progress_events.append((pct, offset, done)) or True),
                    upload_state_factory=factory,
                    io_guard=guard,
                )

            real_hash = cs_transfer_fs._compute_file_sha1_and_pre128k_upper
            with (
                patch.object(adapter, "_resolve_folder_cid", return_value="cid-root"),
                patch.object(adapter, "_list_children", side_effect=list_children),
                patch.object(adapter, "_request_115", side_effect=request_115),
                patch.object(
                    adapter,
                    "_get_oss_sts_token",
                    return_value={
                        "endpoint": "https://oss.invalid",
                        "AccessKeyId": "ak",
                        "AccessKeySecret": "sk",
                        "SecurityToken": "st",
                    },
                ),
                patch.object(
                    xmhub_115sync_upload,
                    "_build_oss_v1_url_and_headers",
                    side_effect=lambda **kw: (
                        f"https://{kw['bucket']}.oss.invalid/{kw['object_key']}"
                        + (f"?{kw['subresource']}" if kw.get("subresource") else ""),
                        {},
                    ),
                ),
                patch.object(xmhub_115sync_upload, "_urlopen_transfer", side_effect=urlopen_transfer),
                patch.object(xmhub_115sync_upload, "_compute_file_sha1_and_pre128k_upper", wraps=real_hash) as hash_spy,
            ):
                # 1. Initial upload persists stat identity for rapid, zero-byte, and multipart paths.
                res1 = run_upload()
                self.assertTrue(res1["completed"])
                self.assertEqual(hash_spy.call_count, 3)
                self.assertEqual(sorted(upload_inits), ["empty.bin", "normal.bin", "rapid.bin"])
                manifest = guard.read_committed_upload_manifest(
                    cloud_path="/Backup", target_root_id="115:cid-root", upload_state_factory=factory
                )
                for fname, fpath in (("rapid.bin", rapid_file), ("empty.bin", zero_file), ("normal.bin", normal_file)):
                    rec = manifest[fname]
                    st = os.lstat(fpath)
                    for key in stat_keys:
                        self.assertEqual(rec[key], getattr(st, key))

                # 2. Second run over unchanged tree performs zero SHA-1 reads while confirming remote.
                hash_spy.reset_mock()
                upload_inits.clear()
                list_calls = 0
                res2 = run_upload()
                self.assertTrue(res2["completed"])
                self.assertEqual(hash_spy.call_count, 0)
                self.assertEqual(upload_inits, [])
                self.assertEqual(list_calls, 1)
                self.assertEqual(progress_events[-1], (100, res2["transferredBytes"], True))

                # 3. Modifying size/content invalidates fast-skip and uploads only the changed file.
                hash_spy.reset_mock()
                upload_inits.clear()
                normal_file.write_bytes(b"normal-v2-longer")
                self.assertTrue(run_upload()["completed"])
                self.assertEqual(hash_spy.call_count, 1)
                self.assertEqual(upload_inits, ["normal.bin"])

                # 4. Modifying mtime_ns (same content) invalidates fast-skip, hashes once, confirms & backfills.
                hash_spy.reset_mock()
                upload_inits.clear()
                st_before = os.lstat(normal_file)
                os.utime(normal_file, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 2_000_000_000))
                self.assertTrue(run_upload()["completed"])
                self.assertEqual(hash_spy.call_count, 1)
                self.assertEqual(upload_inits, [])
                hash_spy.reset_mock()
                self.assertTrue(run_upload()["completed"])
                self.assertEqual(hash_spy.call_count, 0)

                # 5. Replacing inode with new content of same size invalidates fast-skip and uploads.
                hash_spy.reset_mock()
                upload_inits.clear()
                replacement = source / ".replace.tmp"
                replacement.write_bytes(b"NORMAL-V3-LONGER")
                os.replace(replacement, normal_file)
                self.assertTrue(run_upload()["completed"])
                self.assertEqual(hash_spy.call_count, 1)
                self.assertEqual(upload_inits, ["normal.bin"])

                # 6. Deleting a file remotely invalidates confirmation and re-uploads even if local stat matches.
                hash_spy.reset_mock()
                upload_inits.clear()
                rapid_fids = [fid for fid, item in remote_files.items() if item["fn"] == "rapid.bin"]
                for fid in rapid_fids:
                    del remote_files[fid]
                self.assertTrue(run_upload()["completed"])
                self.assertEqual(hash_spy.call_count, 1)
                self.assertEqual(upload_inits, ["rapid.bin"])

                # 7. Legacy manifest entry (missing stat fields) and post-reboot st_dev change backfill once.
                manifest_legacy = guard.read_committed_upload_manifest(
                    cloud_path="/Backup", target_root_id="115:cid-root", upload_state_factory=factory
                )
                for key in stat_keys:
                    manifest_legacy["normal.bin"].pop(key, None)
                manifest_legacy["rapid.bin"]["st_dev"] = int(manifest_legacy["rapid.bin"]["st_dev"]) + 999
                self.assertTrue(
                    guard.save_committed_upload_manifest(
                        manifest_legacy,
                        cloud_path="/Backup",
                        target_root_id="115:cid-root",
                        upload_state_factory=factory,
                    )
                )
                hash_spy.reset_mock()
                upload_inits.clear()
                self.assertTrue(run_upload()["completed"])
                self.assertEqual(hash_spy.call_count, 2)
                self.assertEqual(upload_inits, [])
                manifest_after = guard.read_committed_upload_manifest(
                    cloud_path="/Backup", target_root_id="115:cid-root", upload_state_factory=factory
                )
                for fname, fpath in (("rapid.bin", rapid_file), ("normal.bin", normal_file)):
                    st = os.lstat(fpath)
                    for key in stat_keys:
                        self.assertEqual(manifest_after[fname][key], getattr(st, key))
                hash_spy.reset_mock()
                self.assertTrue(run_upload()["completed"])
                self.assertEqual(hash_spy.call_count, 0)

    def test_aliyundrive_upload_persists_stat_identity_fast_skips_and_backfills(self):
        stat_keys = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            source.mkdir()
            rapid_file = source / "rapid.bin"
            normal_file = source / "normal.bin"
            rapid_file.write_bytes(b"ali-rapid-v1")
            normal_file.write_bytes(b"ali-normal-v1")

            state = root / "state"
            state.mkdir()
            factory = lambda key: state / f"{key}.json"
            guard = TransferIoGuard()
            adapter = AliyunDriveOpenTransferAdapter(
                api_base="https://example.invalid",
                timeout_sec=2,
                part_bytes=65536,
                map_http_error=RealHttpCloudProviderGateway._map_http_error,
            )

            remote_files: dict[str, dict[str, object]] = {}
            pending: dict[str, dict[str, object]] = {}
            create_calls: list[str] = []
            list_calls = 0
            next_fid = 1

            def post_alipan(route, _token, body, **_kw):
                nonlocal list_calls, next_fid
                if route == "/adrive/v1.0/openFile/list":
                    list_calls += 1
                    return {"items": list(remote_files.values()), "next_marker": ""}
                if route == "/adrive/v1.0/openFile/create":
                    fname = str(body["name"])
                    fsize = int(body["size"])
                    fsha1 = str(body["content_hash"]).upper()
                    create_calls.append(fname)
                    fid = f"ali-fid-{next_fid}"
                    next_fid += 1
                    if fname == "rapid.bin":
                        remote_files[fid] = {
                            "file_id": fid,
                            "name": fname,
                            "type": "file",
                            "size": fsize,
                            "content_hash_name": "sha1",
                            "content_hash": fsha1,
                        }
                        return {
                            "file_id": fid,
                            "rapid_upload": True,
                            "content_hash_name": "sha1",
                            "content_hash": fsha1,
                        }
                    uid = f"ali-up-{fid}"
                    pending[uid] = {"file_id": fid, "name": fname, "size": fsize, "sha1": fsha1}
                    return {
                        "file_id": fid,
                        "upload_id": uid,
                        "part_info_list": [{"part_number": 1, "upload_url": f"https://example.invalid/put/{uid}"}],
                    }
                if route == "/adrive/v1.0/openFile/complete":
                    meta = pending.pop(str(body["upload_id"]))
                    fid = str(meta["file_id"])
                    entry = {
                        "file_id": fid,
                        "name": meta["name"],
                        "type": "file",
                        "size": meta["size"],
                        "content_hash_name": "sha1",
                        "content_hash": meta["sha1"],
                    }
                    remote_files[fid] = entry
                    return entry
                raise AssertionError(f"unexpected route: {route}")

            def transfer(req, **_kw):
                req.data.read()
                return contextlib.nullcontext(io.BytesIO())

            progress_events: list[tuple[int, int, bool]] = []

            def run_upload():
                progress_events.clear()
                return adapter.execute_upload(
                    access_token="tok",
                    host_nas_dir=source,
                    cloud_path="/Backup",
                    resume_offset_bytes=0,
                    progress_callback=lambda pct, offset, done: (progress_events.append((pct, offset, done)) or True),
                    upload_state_factory=factory,
                    io_guard=guard,
                )

            real_hash = cs_transfer_fs._compute_file_sha1_and_pre128k_upper
            with (
                patch.object(adapter, "get_default_drive_id", return_value="drv-1"),
                patch.object(adapter, "_resolve_folder_id", return_value="fld-root"),
                patch.object(adapter, "_post_alipan", side_effect=post_alipan),
                patch.object(xmhub_alipan_upload, "_validate_provider_transfer_url", side_effect=lambda url, **_: url),
                patch.object(xmhub_alipan_upload, "_urlopen_transfer", side_effect=transfer),
                patch.object(xmhub_alipan_upload, "_compute_file_sha1_and_pre128k_upper", wraps=real_hash) as hash_spy,
            ):
                # 1. Initial upload persists stat identity for both rapid and multipart paths.
                res1 = run_upload()
                self.assertTrue(res1["completed"])
                self.assertEqual(hash_spy.call_count, 2)
                self.assertEqual(sorted(create_calls), ["normal.bin", "rapid.bin"])
                manifest = guard.read_committed_upload_manifest(
                    cloud_path="/Backup", target_root_id="alipan:drv-1:fld-root", upload_state_factory=factory
                )
                for fname, fpath in (("rapid.bin", rapid_file), ("normal.bin", normal_file)):
                    st = os.lstat(fpath)
                    for key in stat_keys:
                        self.assertEqual(manifest[fname][key], getattr(st, key))

                # 2. Second run over unchanged tree performs zero SHA-1 reads while confirming remote.
                hash_spy.reset_mock()
                create_calls.clear()
                list_calls = 0
                res2 = run_upload()
                self.assertTrue(res2["completed"])
                self.assertEqual(hash_spy.call_count, 0)
                self.assertEqual(create_calls, [])
                self.assertEqual(list_calls, 1)
                self.assertEqual(progress_events[-1], (100, res2["transferredBytes"], True))

                # 3. Modifying content/size invalidates fast-skip and uploads only the changed file.
                hash_spy.reset_mock()
                create_calls.clear()
                normal_file.write_bytes(b"ali-normal-v2-updated")
                self.assertTrue(run_upload()["completed"])
                self.assertEqual(hash_spy.call_count, 1)
                self.assertEqual(create_calls, ["normal.bin"])

                # 4. Modifying mtime_ns invalidates fast-skip; unchanged content backfills without re-upload.
                hash_spy.reset_mock()
                create_calls.clear()
                st_before = os.lstat(normal_file)
                os.utime(normal_file, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 2_000_000_000))
                self.assertTrue(run_upload()["completed"])
                self.assertEqual(hash_spy.call_count, 1)
                self.assertEqual(create_calls, [])
                hash_spy.reset_mock()
                self.assertTrue(run_upload()["completed"])
                self.assertEqual(hash_spy.call_count, 0)

                # 5. Replacing inode with new content of same size invalidates fast-skip and uploads.
                hash_spy.reset_mock()
                create_calls.clear()
                replacement = source / ".replace.tmp"
                replacement.write_bytes(b"ALI-NORMAL-V3-UPDATED")
                os.replace(replacement, normal_file)
                self.assertTrue(run_upload()["completed"])
                self.assertEqual(hash_spy.call_count, 1)
                self.assertEqual(create_calls, ["normal.bin"])

                # 6. Deleting a file remotely invalidates confirmation and triggers re-upload.
                hash_spy.reset_mock()
                create_calls.clear()
                for fid in [k for k, v in remote_files.items() if v["name"] == "rapid.bin"]:
                    del remote_files[fid]
                self.assertTrue(run_upload()["completed"])
                self.assertEqual(hash_spy.call_count, 1)
                self.assertEqual(create_calls, ["rapid.bin"])

                # 7. Legacy manifest without stat fields and post-reboot st_dev change backfill once.
                manifest_legacy = guard.read_committed_upload_manifest(
                    cloud_path="/Backup", target_root_id="alipan:drv-1:fld-root", upload_state_factory=factory
                )
                for key in stat_keys:
                    manifest_legacy["normal.bin"].pop(key, None)
                manifest_legacy["rapid.bin"]["st_dev"] = int(manifest_legacy["rapid.bin"]["st_dev"]) + 999
                self.assertTrue(
                    guard.save_committed_upload_manifest(
                        manifest_legacy,
                        cloud_path="/Backup",
                        target_root_id="alipan:drv-1:fld-root",
                        upload_state_factory=factory,
                    )
                )
                hash_spy.reset_mock()
                create_calls.clear()
                self.assertTrue(run_upload()["completed"])
                self.assertEqual(hash_spy.call_count, 2)
                self.assertEqual(create_calls, [])
                hash_spy.reset_mock()
                self.assertTrue(run_upload()["completed"])
                self.assertEqual(hash_spy.call_count, 0)

                # 8. Active partial session prevents fast-skip and forces hashing.
                guard.save_transfer_ledger(
                    {"direction": "upload", "completedFiles": {}, "partialFiles": ["normal.bin"]},
                    upload_state_factory=factory,
                )
                guard.save_upload_state(
                    "ali-up-normal.bin",
                    {
                        "driveId": "drv-1",
                        "parentFolderId": "fld-root",
                        "fileId": "stale-fid",
                        "uploadId": "stale-uid",
                        "sha1": "0" * 40,
                        "fileSize": os.lstat(normal_file).st_size,
                        "partBytes": 65536,
                        "completedParts": [],
                    },
                    upload_state_factory=factory,
                )
                hash_spy.reset_mock()
                create_calls.clear()
                self.assertTrue(run_upload()["completed"])
                self.assertEqual(hash_spy.call_count, 1)
                self.assertEqual(create_calls, ["normal.bin"])

    def test_fast_skip_rechecks_local_file_identity_on_mid_run_edit_and_delete(self):
        for provider in ("115", "aliyundrive"):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                source = root / "source"
                source.mkdir()
                first_file = source / "01_first.bin"
                second_file = source / "02_second.bin"
                first_file.write_bytes(b"1111")
                second_file.write_bytes(b"AAAA")
                # Ensure an in-place same-size overwrite deterministically changes mtime_ns.
                st_second = os.lstat(second_file)
                os.utime(second_file, ns=(st_second.st_atime_ns, st_second.st_mtime_ns - 2_000_000_000))

                state = root / "state"
                state.mkdir()
                factory = lambda key: state / f"{key}.json"
                guard = TransferIoGuard()
                remote_files: dict[str, dict[str, object]] = {}
                next_fid = 1
                real_hash = cs_transfer_fs._compute_file_sha1_and_pre128k_upper

                if provider == "115":
                    adapter = Open115TransferAdapter(
                        api_base="https://example.invalid",
                        timeout_sec=2,
                        part_bytes=65536,
                        map_http_error=RealHttpCloudProviderGateway._map_http_error,
                    )
                    target_root_id = "115:cid-root"

                    def request_115(_method, _path, _token, *, form=None, **_kw):
                        nonlocal next_fid
                        assert isinstance(form, dict)
                        fid = f"fid-115-{next_fid}"
                        next_fid += 1
                        remote_files[fid] = {
                            "fn": form["file_name"],
                            "fc": "1",
                            "fid": fid,
                            "fs": int(form["file_size"]),
                            "sha1": form["fileid"].upper(),
                        }
                        return {}, {"status": 2, "file_id": fid}

                    patches = [
                        patch.object(adapter, "_resolve_folder_cid", return_value="cid-root"),
                        patch.object(adapter, "_list_children", side_effect=lambda _t, _c: list(remote_files.values())),
                        patch.object(adapter, "_request_115", side_effect=request_115),
                        patch.object(xmhub_115sync_upload if provider == "115" else xmhub_alipan_upload, "_compute_file_sha1_and_pre128k_upper", wraps=real_hash),
                    ]
                else:
                    adapter = AliyunDriveOpenTransferAdapter(
                        api_base="https://example.invalid",
                        timeout_sec=2,
                        part_bytes=65536,
                        map_http_error=RealHttpCloudProviderGateway._map_http_error,
                    )
                    target_root_id = "alipan:drv-1:fld-root"

                    def post_alipan(route, _token, body, **_kw):
                        nonlocal next_fid
                        if route == "/adrive/v1.0/openFile/list":
                            return {"items": list(remote_files.values()), "next_marker": ""}
                        if route == "/adrive/v1.0/openFile/create":
                            fid = f"ali-fid-{next_fid}"
                            next_fid += 1
                            fsha1 = str(body["content_hash"]).upper()
                            remote_files[fid] = {
                                "file_id": fid,
                                "name": str(body["name"]),
                                "type": "file",
                                "size": int(body["size"]),
                                "content_hash_name": "sha1",
                                "content_hash": fsha1,
                            }
                            return {
                                "file_id": fid,
                                "rapid_upload": True,
                                "content_hash_name": "sha1",
                                "content_hash": fsha1,
                            }
                        raise AssertionError(f"unexpected route: {route}")

                    patches = [
                        patch.object(adapter, "get_default_drive_id", return_value="drv-1"),
                        patch.object(adapter, "_resolve_folder_id", return_value="fld-root"),
                        patch.object(adapter, "_post_alipan", side_effect=post_alipan),
                        patch.object(xmhub_115sync_upload if provider == "115" else xmhub_alipan_upload, "_compute_file_sha1_and_pre128k_upper", wraps=real_hash),
                    ]

                with contextlib.ExitStack() as stack:
                    entered = [stack.enter_context(p) for p in patches]
                    hash_spy = entered[-1]

                    def run_upload(on_progress=None, *, verify_content=False):
                        def cb(pct, offset, done):
                            if on_progress is not None:
                                on_progress(pct, offset, done)
                            return True

                        return adapter.execute_upload(
                            access_token="tok",
                            host_nas_dir=source,
                            cloud_path="/Backup",
                            resume_offset_bytes=0,
                            progress_callback=cb,
                            upload_state_factory=factory,
                            io_guard=guard,
                            verify_content=verify_content,
                        )

                    # Seed committed manifest & in-memory remote index.
                    res_init = run_upload()
                    self.assertEqual(res_init, {"completed": True, "transferredBytes": 8})
                    self.assertEqual(hash_spy.call_count, 2)

                    sha1_first = hashlib.sha1(b"1111").hexdigest().upper()
                    sha1_aaaa = hashlib.sha1(b"AAAA").hexdigest().upper()
                    sha1_bbbb = hashlib.sha1(b"BBBB").hexdigest().upper()
                    sha1_cccc = hashlib.sha1(b"CCCC").hexdigest().upper()

                    # Control group: unchanged files fast-skip with 0 hashes and manifest matches disk.
                    hash_spy.reset_mock()
                    res_unchanged = run_upload()
                    self.assertEqual(res_unchanged, {"completed": True, "transferredBytes": 8})
                    self.assertEqual(hash_spy.call_count, 0)
                    manifest_unchanged = guard.read_committed_upload_manifest(
                        cloud_path="/Backup", target_root_id=target_root_id, upload_state_factory=factory
                    )
                    self.assertEqual(manifest_unchanged["01_first.bin"]["sha1"], sha1_first)
                    self.assertEqual(manifest_unchanged["02_second.bin"]["sha1"], sha1_aaaa)

                    # Explicit full content verification (verify_content=True) must actually read
                    # file bytes even when all stat fields and remote index match, without re-uploading.
                    hash_spy.reset_mock()
                    upload_calls_before = len(remote_files)
                    res_verify = run_upload(verify_content=True)
                    self.assertEqual(res_verify, {"completed": True, "transferredBytes": 8})
                    self.assertEqual(hash_spy.call_count, 2)
                    self.assertEqual(len(remote_files), upload_calls_before)

                    # Even if disk bytes diverge while stat metadata matches the cached ledger
                    # (e.g. silent corruption), verify_content=True detects the mismatch and re-uploads.
                    second_file.write_bytes(b"CCCC")
                    forged_manifest = guard.read_committed_upload_manifest(
                        cloud_path="/Backup", target_root_id=target_root_id, upload_state_factory=factory
                    )
                    forged_manifest["02_second.bin"] = {
                        **forged_manifest["02_second.bin"],
                        **cs_private_io._file_identity_fields(os.lstat(second_file)),
                    }
                    self.assertTrue(
                        guard.save_committed_upload_manifest(
                            cloud_path="/Backup",
                            target_root_id=target_root_id,
                            completed_files=forged_manifest,
                            upload_state_factory=factory,
                        )
                    )
                    hash_spy.reset_mock()
                    res_verify_corrupt = run_upload(verify_content=True)
                    self.assertEqual(res_verify_corrupt, {"completed": True, "transferredBytes": 8})
                    self.assertEqual(hash_spy.call_count, 2)
                    manifest_after_verify = guard.read_committed_upload_manifest(
                        cloud_path="/Backup", target_root_id=target_root_id, upload_state_factory=factory
                    )
                    self.assertEqual(manifest_after_verify["02_second.bin"]["sha1"], sha1_cccc)

                    # Restore second file back to AAAA for the mid-run edit/delete checks.
                    second_file.write_bytes(b"AAAA")
                    res_restore = run_upload()
                    self.assertEqual(res_restore, {"completed": True, "transferredBytes": 8})

                    # Mutate second file after first item's progress callback: must fail and not commit manifest.
                    hash_spy.reset_mock()
                    mutated = False

                    def mutate_second(_pct, offset, done):
                        nonlocal mutated
                        if not done and offset == 4 and not mutated:
                            mutated = True
                            second_file.write_bytes(b"BBBB")

                    with patch.object(
                        guard, "save_committed_upload_manifest", wraps=guard.save_committed_upload_manifest
                    ) as save_manifest_spy:
                        with self.assertRaises(CloudProviderError) as ctx_edit:
                            run_upload(on_progress=mutate_second)
                        self.assertEqual(ctx_edit.exception.reason, "local_file_changed")
                        self.assertEqual(save_manifest_spy.call_count, 0)
                    self.assertTrue(mutated)
                    self.assertEqual(hash_spy.call_count, 0)

                    # Retry without further edits detects updated second file, hashes it once, and updates manifest.
                    hash_spy.reset_mock()
                    res_retry = run_upload()
                    self.assertEqual(res_retry, {"completed": True, "transferredBytes": 8})
                    self.assertEqual(hash_spy.call_count, 1)
                    manifest_after_retry = guard.read_committed_upload_manifest(
                        cloud_path="/Backup", target_root_id=target_root_id, upload_state_factory=factory
                    )
                    self.assertEqual(manifest_after_retry["01_first.bin"]["sha1"], sha1_first)
                    self.assertEqual(manifest_after_retry["02_second.bin"]["sha1"], sha1_bbbb)

                    # Delete second file after first item's progress callback: must also raise local_file_changed.
                    hash_spy.reset_mock()
                    deleted = False

                    def delete_second(_pct, offset, done):
                        nonlocal deleted
                        if not done and offset == 4 and not deleted:
                            deleted = True
                            second_file.unlink()

                    with patch.object(
                        guard, "save_committed_upload_manifest", wraps=guard.save_committed_upload_manifest
                    ) as save_manifest_spy:
                        with self.assertRaises(CloudProviderError) as ctx_del:
                            run_upload(on_progress=delete_second)
                        self.assertEqual(ctx_del.exception.reason, "local_file_changed")
                        self.assertEqual(save_manifest_spy.call_count, 0)
                    self.assertTrue(deleted)
                    self.assertEqual(hash_spy.call_count, 0)
