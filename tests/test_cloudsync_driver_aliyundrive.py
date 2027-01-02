"""Isolated AliyunDrive OpenAPI driver upload, completion receipt, and fast-skip tests."""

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
from shared.plugin_families.cloudsync import (
    backend as cs_backend,
    bidirectional as cs_bidir,
    files as cs_files,
    http_server as cs_http,
    io_guard as cs_io,
    ledger as cs_ledger,
    policy as cs_policy,
    transport as cs_transport,
)
from shared.plugin_families.cloudsync.backend import CloudSyncBackend
from shared.plugin_families.cloudsync.gateway import RealHttpCloudProviderGateway
from shared.plugin_families.cloudsync.http_server import CloudSyncHTTPServer, run_cloudsync_cli
from shared.plugin_families.cloudsync.io_guard import TransferIoGuard
from shared.plugin_families.cloudsync.policy import (
    CloudProviderError,
    _parse_provider_int,
    normalize_cloud_remote_path,
)
from shared.plugin_families.cloudsync.transport import (
    _HttpHttpsOnlyRedirectHandler,
    _build_oss_v1_url_and_headers,
    _build_transfer_opener,
    _map_storage_http_error,
    _stream_download_with_range_and_verify,
    _urlopen_transfer,
    _validate_provider_transfer_url,
)
from shared.plugin_runtime.errors import SecurityBoundaryError
from shared.plugin_runtime.private_io import atomic_write_private_bytes
from tests._helpers import start_test_server
from tests.helpers.cloudsync_fixtures import (
    AliyunDriveOpenTransferAdapter,
    MemTransferIoGuard,
    Open115TransferAdapter,
    StubCloudGateway,
    _NO_PROXY_OPEN,
    _connect_stub,
    _http_client,
    _run_capture,
    _send_json_resp,
    _wait_until,
    make_real_gateway,
    validate_115_api_envelope,
    validate_alipan_api_payload,
)


from xmhub_115sync import upload as u115_upload
from xmhub_aliyundrivesync import upload as ali_upload


class CloudSyncDriverAliyunDriveTest(unittest.TestCase):
    def test_aliyundrive_completion_receipt_must_match_before_clearing_session(self):
        content = b"candidate"
        sha1 = hashlib.sha1(content).hexdigest()
        for receipt, succeeds in [
            ({"file_id": "different"}, False),
            ({"file_id": "candidate", "size": len(content) + 1}, False),
            ({"file_id": "candidate", "content_hash": "f" * 40}, False),
            ({"file_id": "candidate", "size": len(content), "content_hash": sha1}, True),
        ]:
            with self.subTest(receipt=receipt), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                source = root / "source"
                source.mkdir()
                (source / "one.bin").write_bytes(content)
                state = root / "state"
                state.mkdir()
                factory = lambda key: state / (key + ".json")
                guard = TransferIoGuard()
                adapter = AliyunDriveOpenTransferAdapter(
                    api_base="https://example.invalid", timeout_sec=2, part_bytes=65536,
                    map_http_error=RealHttpCloudProviderGateway._map_http_error)
                def post(route, *_args, **_kwargs):
                    if route.endswith("/openFile/create"):
                        return {"file_id": "candidate", "upload_id": "session",
                                "part_info_list": [{"part_number": 1, "upload_url": "https://example.invalid/object"}]}
                    self.assertTrue(route.endswith("/openFile/complete"))
                    return receipt
                def transfer(req, **_kw):
                    self.assertEqual(req.data.read(), content)
                    return contextlib.nullcontext(io.BytesIO())
                params = dict(access_token="fixture", host_nas_dir=source, cloud_path="/folder",
                              resume_offset_bytes=0, progress_callback=lambda *_: True,
                              upload_state_factory=factory, io_guard=guard)
                with patch.object(adapter, "get_default_drive_id", return_value="drive"), \
                     patch.object(adapter, "_resolve_folder_id", return_value="folder"), \
                     patch.object(adapter, "_post_alipan", side_effect=post), \
                     patch.object(ali_upload, "_validate_provider_transfer_url", side_effect=lambda url, **_: url), \
                     patch.object(ali_upload, "_urlopen_transfer", side_effect=transfer):
                    if succeeds:
                        self.assertTrue(adapter.execute_upload(**params)["completed"])
                        self.assertFalse(factory("ali-up-one.bin").exists())
                    else:
                        with self.assertRaises(CloudProviderError) as ctx:
                            adapter.execute_upload(**params)
                        self.assertEqual(ctx.exception.reason, "provider_error")
                        saved = guard.read_upload_state("ali-up-one.bin", upload_state_factory=factory)
                        self.assertEqual(saved["fileId"], "candidate")
                        self.assertEqual(saved["completedParts"], [1])
                        ledger = guard.read_transfer_ledger(upload_state_factory=factory)
                        self.assertNotIn("one.bin", ledger["completedFiles"])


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

            real_hash = cs_files._compute_file_sha1_and_pre128k_upper
            with (
                patch.object(adapter, "get_default_drive_id", return_value="drv-1"),
                patch.object(adapter, "_resolve_folder_id", return_value="fld-root"),
                patch.object(adapter, "_post_alipan", side_effect=post_alipan),
                patch.object(ali_upload, "_validate_provider_transfer_url", side_effect=lambda url, **_: url),
                patch.object(ali_upload, "_urlopen_transfer", side_effect=transfer),
                patch.object(ali_upload, "_compute_file_sha1_and_pre128k_upper", wraps=real_hash) as hash_spy,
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
                real_hash = cs_files._compute_file_sha1_and_pre128k_upper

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
                        patch.object(u115_upload, "_compute_file_sha1_and_pre128k_upper", wraps=real_hash),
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
                        patch.object(ali_upload, "_compute_file_sha1_and_pre128k_upper", wraps=real_hash),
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
                        **cs_io._file_identity_fields(os.lstat(second_file)),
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


if __name__ == "__main__":
    unittest.main()
