"""R5 CloudSync tests: snapshot-only read, deploy lock gate, legacy manifest migration, and verified publish."""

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


class CloudSyncIntegrityCoreTest(unittest.TestCase):
    def test_ledger_checkpoint_across_snapshot_only_read_and_reupgrade(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pool = root / "pool"
            (pool / "u10001/data/upload").mkdir(parents=True)
            gateway = StubCloudGateway()
            args = dict(
                provider_id="115sync", state_dir=root / "state", pool_mount=pool,
                gateway=gateway, start_workers=False,
            )
            first = {"a": {"size": 3}}
            both = {**first, "b": {"size": 5}}

            def interrupted(**kw):
                guard, factory = kw["io_guard"], kw["upload_state_factory"]
                guard.save_transfer_ledger(
                    {"direction": "upload", "completedFiles": first, "partialFiles": ["c"]},
                    upload_state_factory=factory,
                )
                ledger = cs_ledger._ShardedTransferLedger(
                    direction="upload", guard=guard, upload_state_factory=factory,
                    completed_files=dict(first), partial_files={"c"},
                )
                with guard.bind_transfer_ledger(ledger):
                    ledger.record_completed("b", both["b"])
                    ledger.flush()
                    kw["progress_callback"](80, 8, False)
                    raise OSError("synthetic interruption")

            gateway.execute_resumable_sync = interrupted
            with contextlib.closing(CloudSyncBackend(**args)) as backend:
                _connect_stub(backend, gateway, account_id="demo")
                task = backend.create_task(
                    name="Upload", direction="upload", schedule="manual",
                    nas_path="/nas/pool0/u10001/data/upload", cloud_path="/Album",
                )
                tid = task["id"]
                work = backend._account_work_dir("demo")
                backend.mutate_task(task_id=tid, action="run_now")
                backend._execute_transfer_job(*backend._job_queue.pop(0))

            def path(key):
                return work / "partials" / f"{tid}-{key}.upload-session.json"

            def legacy_snapshot():
                # The old reader knows only the header and its explicitly listed shards.
                header = json.loads(path("__transfer_ledger__").read_bytes())
                self.assertEqual((header["version"], header["partialFiles"]), (2, ["c"]))
                files = {}
                for index in header["shards"]:
                    shard = json.loads(path(f"__transfer_ledger_s{index:02x}__").read_bytes())
                    files.update(shard["completedFiles"])
                return files

            checkpoint = (work / "checkpoints.json").read_bytes()
            self.assertEqual(json.loads(checkpoint)[tid]["offsetBytes"], 8)
            self.assertEqual(legacy_snapshot(), first)
            self.assertTrue(path("__ledger_journal__").is_file())
            with contextlib.closing(CloudSyncBackend(**args)) as reopened:
                self.assertEqual(reopened.get_status()["tasks"][0]["checkpointOffsetBytes"], 8)
            guard = TransferIoGuard()
            replay = guard.read_transfer_ledger(upload_state_factory=path)
            self.assertEqual(replay["completedFiles"], both)
            self.assertEqual(replay["partialFiles"], ["c"])
            ledger = cs_ledger._ShardedTransferLedger(
                direction="upload", guard=guard, upload_state_factory=path,
                completed_files=replay["completedFiles"], partial_files=set(replay["partialFiles"]),
            )
            self.assertTrue(ledger.compact())
            self.assertFalse(path("__ledger_journal__").exists())
            self.assertEqual(legacy_snapshot(), both)
            self.assertEqual(TransferIoGuard().read_transfer_ledger(upload_state_factory=path), replay)

            # A snapshot-only writer can now replace a receipt without a stale 'set' undoing it.
            shard = path(f"__transfer_ledger_s{cs_io_guard._ledger_shard_index('b'):02x}__")
            doc = json.loads(shard.read_bytes())
            doc["completedFiles"]["b"]["remoteFileId"] = "replacement"
            shard.write_text(json.dumps(doc), encoding="utf-8")
            upgraded = TransferIoGuard().read_transfer_ledger(upload_state_factory=path)
            self.assertEqual(upgraded["completedFiles"], legacy_snapshot())
            self.assertEqual((work / "checkpoints.json").read_bytes(), checkpoint)

    def test_candidate_service_waits_for_hub_commit_before_starting_transfers(self):
        self.addCleanup(os.umask, os.umask(0o077))
        serve_forever = CloudSyncHTTPServer.serve_forever
        for outcome in ("committed", "rolled_back", "stop_failed"):
            with (
                self.subTest(outcome=outcome),
                tempfile.TemporaryDirectory() as temp,
                contextlib.ExitStack() as install,
            ):
                root = Path(temp)
                lock = root / cs_http_server._HUB_DEPLOY_LOCK.relative_to("/")
                install.enter_context(_deploy_lock(root))
                installed = root / "115sync.json"
                state = {"managed": True, "manifest": {"id": "115sync", "version": "0.1.13"}}
                installed.write_text(json.dumps(state), encoding="utf-8")

                def serve(server):
                    if server.health_only:
                        return serve_forever(server, poll_interval=0.01)
                    backend = server.backend
                    server.service_actions()
                    self.assertIsNone(backend._worker_thread)
                    self.assertIsNone(backend._scheduler_thread)
                    if outcome == "rolled_back":
                        return  # Hub stops the candidate before releasing its lock.
                    if outcome == "committed":
                        state["manifest"].update(version="0.1.14", dataVersion=2)
                        installed.write_text(json.dumps(state), encoding="utf-8")
                    install.close()
                    server.service_actions()
                    if outcome == "stop_failed":
                        self.assertIsNone(backend._worker_thread)
                        self.assertIsNone(backend._scheduler_thread)
                    else:
                        self.assertTrue(backend._worker_thread.is_alive())
                        self.assertTrue(backend._scheduler_thread.is_alive())
                    with patch.object(cs_http_server, "_hub_deploy_in_progress") as probe:
                        server.service_actions()
                        probe.assert_not_called()

                with (
                    patch.object(cs_http_server, "_HUB_DEPLOY_LOCK", lock),
                    patch.object(CloudSyncHTTPServer, "serve_forever", serve),
                ):
                    run_cloudsync_cli("115sync", 0, "", [
                        "--state-dir", str(root / "state"), "--pool-mount", str(root / "pool"),
                        "--unix-socket", str(root / "sync.sock"), "--socket-group", "", "--port", "0",
                        "--install-state", str(installed),
                    ])

    def test_production_legacy_manifest_is_migrated_without_probe_artifacts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pool = root / "pool0"
            (pool / "u10001" / "data" / "upload").mkdir(parents=True)
            gateway = StubCloudGateway()
            backend = CloudSyncBackend(provider_id="115sync", state_dir=root / "state",
                pool_mount=pool, owner_id="u10001", gateway=gateway, start_workers=False)
            try:
                _connect_stub(backend, gateway, account_id="demo")
                task = backend.create_task(name="Album", direction="upload",
                    nas_path="/nas/pool0/u10001/data/upload", cloud_path="/Album", schedule="manual")
                tid = task["id"]
                workdir = backend._account_work_dir("demo")
                manifest_dir = workdir / "manifests"
                manifest_dir.mkdir(exist_ok=True)
                cloud_path, target = "/Album", "115:folder"
                legacy = hashlib.sha1(cloud_path.encode()).hexdigest()[:16]
                current = hashlib.sha256(cloud_path.encode()).hexdigest()[:16]
                content = {"one.txt":{"size":3,"sha1":hashlib.sha1(b"one").hexdigest()}}
                shard = cs_io_guard._ledger_shard_index("one.txt")
                (manifest_dir / f"{tid}-{legacy}-header.manifest.json").write_text(json.dumps(
                    {"version":2,"cloudPath":cloud_path,"targetRootId":target,"shards":[shard]}))
                (manifest_dir / f"{tid}-{legacy}-s{shard:02x}.manifest.json").write_text(json.dumps({"completedFiles":content}))
                # A neighboring task's manifest is not a candidate for migration.
                unrelated = manifest_dir / f"other-task-{legacy}-header.manifest.json"
                unrelated.write_text("{}")

                checked = []
                def execute(**kwargs):
                    guard, factory = kwargs["io_guard"], kwargs["upload_state_factory"]
                    params = dict(cloud_path=cloud_path,target_root_id=target,upload_state_factory=factory)
                    self.assertEqual(guard.read_committed_upload_manifest(**params),content)
                    self.assertTrue(guard.save_committed_upload_manifest(content,**params))
                    self.assertEqual(guard.read_committed_upload_manifest(**params),content)
                    checked.append(True)
                    kwargs["progress_callback"](100,3,True)
                    return {"completed":True}
                gateway.execute_resumable_sync = execute
                backend.mutate_task(task_id=tid,action="run_now")
                backend._execute_transfer_job(*backend._job_queue.pop(0))
                self.assertEqual(checked,[True])
                self.assertTrue((manifest_dir / f"{tid}-{current}-header.manifest.json").is_file())
                self.assertFalse((manifest_dir / f"{tid}-{legacy}-header.manifest.json").exists())
                self.assertFalse((manifest_dir / f"{tid}-{legacy}-s{shard:02x}.manifest.json").exists())
                self.assertTrue(unrelated.exists())
                self.assertFalse(any("manifest_probe" in str(p) for p in workdir.rglob("*")))
            finally:
                backend.close()

    def test_existing_verified_payload_skips_transfer_and_mismatched_receipt_stops(self):
        data = b"example"
        digest = hashlib.sha1(data).hexdigest()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root/"test.txt").write_bytes(data)
            adapter = Open115TransferAdapter(api_base="https://example.invalid",timeout_sec=2,
                part_bytes=65536,map_http_error=RealHttpCloudProviderGateway._map_http_error)
            params = dict(access_token="test",host_nas_dir=root,cloud_path="/folder",resume_offset_bytes=0,
                progress_callback=lambda *_:True,partial_file_factory=lambda name:root/(name+".part"))
            with patch.object(adapter,"_resolve_folder_cid",return_value="folder"), patch.object(adapter,"_list_children",
                   return_value=[{"fn":"test.txt","fc":"1","fid":"wanted","pc":"test","fs":len(data),"sha1":digest}]), \
                 patch.object(adapter,"_request_115",return_value=({},{"different":{"url":"https://example.invalid/object"}})) as receipt, \
                 patch.object(xmhub_115sync_adapter, "_stream_download_with_range_and_verify") as fetch:
                self.assertTrue(adapter.execute_download(**params)["completed"])
                receipt.assert_not_called()
                fetch.assert_not_called()
                (root/"test.txt").write_bytes(b"changed")
                with self.assertRaises(CloudProviderError) as ctx:
                    adapter.execute_download(**params)
                self.assertEqual(ctx.exception.reason,"provider_error")
                fetch.assert_not_called()
                self.assertEqual((root/"test.txt").read_bytes(),b"changed")

    def test_file_identity_detects_local_edit_before_next_upload_read(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            original = root/"data.txt"
            original.write_bytes(b"original")
            _, _, size, identity = cs_transfer_fs._collect_local_regular_files(root)[0]
            self.assertEqual(size,8)
            self.assertEqual(cs_transfer_fs._compute_file_sha1_and_pre128k_upper(original, expected=identity)[0],
                hashlib.sha1(b"original").hexdigest().upper())
            original.write_bytes(b"longer edited data")
            with self.assertRaises(CloudProviderError) as ctx:
                with cs_transfer_fs._BoundedFileSliceReader(original,0,size,expected=identity):
                    pass
            self.assertEqual(ctx.exception.reason,"local_file_changed")

    def test_same_size_edit_with_restored_mtime_is_detected(self):
        def edit_and_restore_mtime(path, before):
            path.write_bytes(b"modified")
            # The stat guard can only observe an edit once ctime has changed.
            # Retry the timestamp restoration on a coarse clock, not the guard.
            deadline = time.monotonic() + 3
            while True:
                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                after = path.stat()
                self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))
                if after.st_ctime_ns != before.st_ctime_ns:
                    return
                if time.monotonic() >= deadline:
                    self.skipTest("filesystem did not expose a distinct inode change time")
                time.sleep(0.01)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            original = root / "data.txt"
            original.write_bytes(b"original")
            identity = original.stat()
            self.assertEqual(cs_transfer_fs._compute_file_sha1_and_pre128k_upper(original, expected=identity)[0],
                             hashlib.sha1(b"original").hexdigest().upper())
            edit_and_restore_mtime(original, identity)
            with self.assertRaises(CloudProviderError) as ctx:
                with cs_transfer_fs._BoundedFileSliceReader(original, 0, 8, expected=identity) as reader:
                    reader.read()
            self.assertEqual(ctx.exception.reason, "local_file_changed")

            dest = root / "target"
            partial = root / "target.part"
            dest.write_bytes(b"keep")
            partial.write_bytes(b"original")
            with cs_transfer_fs._open_regular_file_rb(partial) as fh:
                verified = cs_private_io._verify_part(fh, 8, hashlib.sha1(b"original").hexdigest(), lambda: True)
                edit_and_restore_mtime(partial, verified)
                with self.assertRaises(CloudProviderError) as ctx:
                    cs_private_io._publish_download(fh, partial, dest, verified, None)
                self.assertEqual(ctx.exception.reason, "local_file_changed")
            self.assertEqual(dest.read_bytes(), b"keep")

    def test_publish_keeps_part_private_and_directory_sync_failure_is_not_rollback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dest, partial = root / "file", root / ".file.part"
            dest.write_bytes(b"keep")
            guard = TransferIoGuard()
            partial.touch(mode=0o644)
            with guard.open_part_writer(partial, dest, save_root=root, rel_posix="file") as fh:
                self.assertEqual(stat.S_IMODE(os.fstat(fh.fileno()).st_mode), 0o600)
                fh.write(b"candidate")
            digest = hashlib.sha1(b"candidate").hexdigest()
            original_error = OSError(errno.EIO, "synthetic rename failure")

            def refuse_replace(source, target):
                self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o600)
                raise original_error

            owners = (partial.stat().st_uid, partial.stat().st_gid)
            for owner in (None, owners):
                with self.subTest(owner=owner), cs_transfer_fs._open_regular_file_rb(partial) as fh:
                    verified = cs_private_io._verify_part(fh, 9, digest, lambda: True)
                    with patch.object(cs_private_io.os, "replace", side_effect=refuse_replace), \
                         patch.object(cs_private_io.os, "fchown", side_effect=OSError("unexpected ownership mutation")):
                        with self.assertRaises(OSError) as ctx:
                            cs_private_io._publish_download(fh, partial, dest, verified, owner)
                    self.assertIs(ctx.exception, original_error)
                    self.assertEqual(stat.S_IMODE(partial.stat().st_mode), 0o600)
                    self.assertEqual(dest.read_bytes(), b"keep")

            real_sync = os.fsync
            def fail_directory_sync(fd):
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise OSError(errno.EINVAL, "synthetic unsupported directory sync")
                real_sync(fd)
            with cs_transfer_fs._open_regular_file_rb(partial) as fh:
                verified = cs_private_io._verify_part(fh, 9, digest, lambda: True)
                with patch.object(cs_private_io.os, "fsync", side_effect=fail_directory_sync), \
                     patch.object(cs_private_io, "_cs_log") as log:
                    cs_private_io._publish_download(fh, partial, dest, verified, owners, provider_id="115sync")
                log.assert_called_once()
                self.assertEqual(log.call_args.args[2], "download_directory_sync_failed")
            self.assertFalse(partial.exists())
            self.assertEqual(dest.read_bytes(), b"candidate")
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o644)

    def test_publish_reports_permissions_failure_after_verified_bytes_replaced_existing_target(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dest, partial = root / "file", root / ".file.part"
            guard = TransferIoGuard()
            dest.write_bytes(b"previous")
            with guard.open_part_writer(partial, dest, save_root=root, rel_posix="file") as fh:
                fh.write(b"candidate")
            digest = hashlib.sha1(b"candidate").hexdigest()
            with patch.object(cs_private_io.os, "fchmod", side_effect=OSError(errno.EPERM, "synthetic mode failure")):
                with self.assertRaises(SecurityBoundaryError) as ctx:
                    guard.verify_and_commit_part(partial, dest, expected_size=9, expected_sha1_lower=digest)
            self.assertEqual(ctx.exception.code, "DOWNLOAD_PUBLISHED_PERMISSIONS_FAILED")
            self.assertEqual(dest.read_bytes(), b"candidate")
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)
            self.assertFalse(partial.exists())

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
                     patch.object(xmhub_alipan_upload, "_validate_provider_transfer_url", side_effect=lambda url, **_: url), \
                     patch.object(xmhub_alipan_upload, "_urlopen_transfer", side_effect=transfer):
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

    def test_production_upload_read_participates_in_quiescence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pool = root / "pool0"
            folder = pool / "u10001" / "data" / "upload"
            folder.mkdir(parents=True)
            file = folder / "data.txt"
            file.write_bytes(b"abcdef")
            gateway = StubCloudGateway()
            backend = CloudSyncBackend(provider_id="115sync", state_dir=root/"state",
                pool_mount=pool, owner_id="u10001", gateway=gateway, start_workers=False)
            try:
                _connect_stub(backend, gateway, account_id="demo")
                task = backend.create_task(name="Upload", direction="upload",
                    nas_path="/nas/pool0/u10001/data/upload", cloud_path="/Album", schedule="manual")
                tid = task["id"]
                checked = []
                real_open = cs_transfer_fs._open_regular_file_rb
                def verify_counted_open(path):
                    self.assertEqual(backend._active_task_io_handles.get(("demo",tid)),1)
                    return real_open(path)
                def execute(**kwargs):
                    guard = kwargs["io_guard"]
                    identity = file.stat()
                    with patch.object(cs_transfer_fs, "_open_regular_file_rb",side_effect=verify_counted_open):
                        self.assertEqual(cs_transfer_fs._compute_file_sha1_and_pre128k_upper(file,guard,identity)[0],
                            hashlib.sha1(b"abcdef").hexdigest().upper())
                    self.assertFalse(backend._active_task_io_handles)
                    with cs_transfer_fs._BoundedFileSliceReader(file,0,6,guard,identity) as reader:
                        self.assertFalse(backend._active_task_io_handles)
                        from contextlib import contextmanager
                        enter = guard.upload_read
                        @contextmanager
                        def observe_read():
                            with enter():
                                self.assertEqual(backend._active_task_io_handles.get(("demo",tid)),1)
                                checked.append(True)
                                yield
                        with patch.object(guard,"upload_read",observe_read):
                            self.assertEqual(reader.read(), b"abcdef")
                    self.assertFalse(backend._active_task_io_handles)
                    kwargs["progress_callback"](100,6,True)
                    return {"completed":True}
                gateway.execute_resumable_sync = execute
                backend.mutate_task(task_id=tid,action="run_now")
                backend._execute_transfer_job(*backend._job_queue.pop(0))
                self.assertEqual(checked,[True])
            finally:
                backend.close()

    def test_verified_download_does_not_publish_if_source_changed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dest, partial = root/"file.txt", root/"file.txt.part"
            dest.write_bytes(b"keep")
            partial.write_bytes(b"candidate")
            with cs_transfer_fs._open_regular_file_rb(partial) as fh:
                verified = cs_private_io._verify_part(fh,9,hashlib.sha1(b"candidate").hexdigest(),lambda:True)
                partial.write_bytes(b"changed")
                with self.assertRaises(CloudProviderError):
                    cs_private_io._publish_download(fh,partial,dest,verified,None)
            self.assertEqual(dest.read_bytes(),b"keep")
            self.assertTrue(TransferIoGuard().verify_and_commit_part(partial,dest,expected_size=7,
                expected_sha1_lower=hashlib.sha1(b"changed").hexdigest()))
            self.assertEqual(dest.read_bytes(),b"changed")

    def test_reserved_internal_name_is_rejected_but_spaces_are_preserved(self):
        for name in (".xiaomi-plugin-hub-staging",".webdav-history",".115sync.demo.task.file.part"):
            with self.assertRaises(SecurityBoundaryError) as ctx:
                cs_transfer_fs._validate_safe_remote_entry_name(name)
            self.assertEqual(ctx.exception.code,"CLOUD_RESERVED_LOCAL_NAME")
        self.assertEqual(cs_transfer_fs._validate_safe_remote_entry_name(" example.part ")," example.part ")
