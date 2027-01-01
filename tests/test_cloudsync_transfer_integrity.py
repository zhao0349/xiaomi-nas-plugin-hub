"""Offline ordinary cloud sync lifecycle regressions, with synthetic folders and metadata."""
import contextlib
import errno
import hashlib
import io
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from hub.deploy import _deploy_lock
from hub.security import SecurityBoundaryError
from hub.services import cloudsync_service as cloud
from tests.test_cloudsync_backend import StubCloudGateway, _connect_stub


class CloudSyncTransferIntegrityTest(unittest.TestCase):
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
                ledger = cloud._ShardedTransferLedger(
                    direction="upload", guard=guard, upload_state_factory=factory,
                    completed_files=dict(first), partial_files={"c"},
                )
                with guard.bind_transfer_ledger(ledger):
                    ledger.record_completed("b", both["b"])
                    ledger.flush()
                    kw["progress_callback"](80, 8, False)
                    raise OSError("synthetic interruption")

            gateway.execute_resumable_sync = interrupted
            with contextlib.closing(cloud.CloudSyncBackend(**args)) as backend:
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
            with contextlib.closing(cloud.CloudSyncBackend(**args)) as reopened:
                self.assertEqual(reopened.get_status()["tasks"][0]["checkpointOffsetBytes"], 8)
            guard = cloud.TransferIoGuard()
            replay = guard.read_transfer_ledger(upload_state_factory=path)
            self.assertEqual(replay["completedFiles"], both)
            self.assertEqual(replay["partialFiles"], ["c"])
            ledger = cloud._ShardedTransferLedger(
                direction="upload", guard=guard, upload_state_factory=path,
                completed_files=replay["completedFiles"], partial_files=set(replay["partialFiles"]),
            )
            self.assertTrue(ledger.compact())
            self.assertFalse(path("__ledger_journal__").exists())
            self.assertEqual(legacy_snapshot(), both)
            self.assertEqual(cloud.TransferIoGuard().read_transfer_ledger(upload_state_factory=path), replay)

            # A snapshot-only writer can now replace a receipt without a stale 'set' undoing it.
            shard = path(f"__transfer_ledger_s{cloud._ledger_shard_index('b'):02x}__")
            doc = json.loads(shard.read_bytes())
            doc["completedFiles"]["b"]["remoteFileId"] = "replacement"
            shard.write_text(json.dumps(doc), encoding="utf-8")
            upgraded = cloud.TransferIoGuard().read_transfer_ledger(upload_state_factory=path)
            self.assertEqual(upgraded["completedFiles"], legacy_snapshot())
            self.assertEqual((work / "checkpoints.json").read_bytes(), checkpoint)

    @unittest.skipUnless(os.name == "posix", "Hub deploys with flock on the NAS")
    def test_candidate_service_waits_for_hub_commit_before_starting_transfers(self):
        self.addCleanup(os.umask, os.umask(0o077))
        serve_forever = cloud.CloudSyncHTTPServer.serve_forever
        for outcome in ("committed", "rolled_back", "stop_failed"):
            with (
                self.subTest(outcome=outcome),
                tempfile.TemporaryDirectory() as temp,
                contextlib.ExitStack() as install,
            ):
                root = Path(temp)
                lock = root / cloud._HUB_DEPLOY_LOCK.relative_to("/")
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
                    with patch.object(cloud, "_hub_deploy_in_progress") as probe:
                        server.service_actions()
                        probe.assert_not_called()

                with (
                    patch.object(cloud, "_HUB_DEPLOY_LOCK", lock),
                    patch.object(cloud.CloudSyncHTTPServer, "serve_forever", serve),
                ):
                    cloud.run_cloudsync_cli("115sync", 0, "", [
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
            backend = cloud.CloudSyncBackend(provider_id="115sync", state_dir=root / "state",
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
                shard = cloud._ledger_shard_index("one.txt")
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
            adapter = cloud.Open115TransferAdapter(api_base="https://example.invalid",timeout_sec=2,
                part_bytes=65536,map_http_error=cloud.RealHttpCloudProviderGateway._map_http_error)
            params = dict(access_token="test",host_nas_dir=root,cloud_path="/folder",resume_offset_bytes=0,
                progress_callback=lambda *_:True,partial_file_factory=lambda name:root/(name+".part"))
            with patch.object(adapter,"_resolve_folder_cid",return_value="folder"), patch.object(adapter,"_list_children",
                   return_value=[{"fn":"test.txt","fc":"1","fid":"wanted","pc":"test","fs":len(data),"sha1":digest}]), \
                 patch.object(adapter,"_request_115",return_value=({},{"different":{"url":"https://example.invalid/object"}})) as receipt, \
                 patch.object(cloud,"_stream_download_with_range_and_verify") as fetch:
                self.assertTrue(adapter.execute_download(**params)["completed"])
                receipt.assert_not_called()
                fetch.assert_not_called()
                (root/"test.txt").write_bytes(b"changed")
                with self.assertRaises(cloud.CloudProviderError) as ctx:
                    adapter.execute_download(**params)
                self.assertEqual(ctx.exception.reason,"provider_error")
                fetch.assert_not_called()
                self.assertEqual((root/"test.txt").read_bytes(),b"changed")

    def test_file_identity_detects_local_edit_before_next_upload_read(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            original = root/"data.txt"
            original.write_bytes(b"original")
            _, _, size, identity = cloud._collect_local_regular_files(root)[0]
            self.assertEqual(size,8)
            self.assertEqual(cloud._compute_file_sha1_and_pre128k_upper(original, expected=identity)[0],
                hashlib.sha1(b"original").hexdigest().upper())
            original.write_bytes(b"longer edited data")
            with self.assertRaises(cloud.CloudProviderError) as ctx:
                with cloud._BoundedFileSliceReader(original,0,size,expected=identity):
                    pass
            self.assertEqual(ctx.exception.reason,"local_file_changed")

    @unittest.skipUnless(os.name == "posix", "NAS inode change-time semantics")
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
            self.assertEqual(cloud._compute_file_sha1_and_pre128k_upper(original, expected=identity)[0],
                             hashlib.sha1(b"original").hexdigest().upper())
            edit_and_restore_mtime(original, identity)
            with self.assertRaises(cloud.CloudProviderError) as ctx:
                with cloud._BoundedFileSliceReader(original, 0, 8, expected=identity) as reader:
                    reader.read()
            self.assertEqual(ctx.exception.reason, "local_file_changed")

            dest = root / "target"
            partial = root / "target.part"
            dest.write_bytes(b"keep")
            partial.write_bytes(b"original")
            with cloud._open_regular_file_rb(partial) as fh:
                verified = cloud._verify_part(fh, 8, hashlib.sha1(b"original").hexdigest(), lambda: True)
                edit_and_restore_mtime(partial, verified)
                with self.assertRaises(cloud.CloudProviderError) as ctx:
                    cloud._publish_download(fh, partial, dest, verified, None)
                self.assertEqual(ctx.exception.reason, "local_file_changed")
            self.assertEqual(dest.read_bytes(), b"keep")

    @unittest.skipUnless(os.name == "posix", "NAS download modes")
    def test_publish_keeps_part_private_and_directory_sync_failure_is_not_rollback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dest, partial = root / "file", root / ".file.part"
            dest.write_bytes(b"keep")
            guard = cloud.TransferIoGuard()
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
                with self.subTest(owner=owner), cloud._open_regular_file_rb(partial) as fh:
                    verified = cloud._verify_part(fh, 9, digest, lambda: True)
                    with patch.object(cloud.os, "replace", side_effect=refuse_replace), \
                         patch.object(cloud.os, "fchown", side_effect=OSError("unexpected ownership mutation")):
                        with self.assertRaises(OSError) as ctx:
                            cloud._publish_download(fh, partial, dest, verified, owner)
                    self.assertIs(ctx.exception, original_error)
                    self.assertEqual(stat.S_IMODE(partial.stat().st_mode), 0o600)
                    self.assertEqual(dest.read_bytes(), b"keep")

            real_sync = os.fsync
            def fail_directory_sync(fd):
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise OSError(errno.EINVAL, "synthetic unsupported directory sync")
                real_sync(fd)
            with cloud._open_regular_file_rb(partial) as fh:
                verified = cloud._verify_part(fh, 9, digest, lambda: True)
                with patch.object(cloud.os, "fsync", side_effect=fail_directory_sync), \
                     patch.object(cloud, "_cs_log") as log:
                    cloud._publish_download(fh, partial, dest, verified, owners, provider_id="115sync")
                log.assert_called_once()
                self.assertEqual(log.call_args.args[2], "download_directory_sync_failed")
            self.assertFalse(partial.exists())
            self.assertEqual(dest.read_bytes(), b"candidate")
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o644)

    @unittest.skipUnless(os.name == "posix", "NAS download modes")
    def test_publish_reports_permissions_failure_after_verified_bytes_replaced_existing_target(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dest, partial = root / "file", root / ".file.part"
            guard = cloud.TransferIoGuard()
            dest.write_bytes(b"previous")
            with guard.open_part_writer(partial, dest, save_root=root, rel_posix="file") as fh:
                fh.write(b"candidate")
            digest = hashlib.sha1(b"candidate").hexdigest()
            with patch.object(cloud.os, "fchmod", side_effect=OSError(errno.EPERM, "synthetic mode failure")):
                with self.assertRaises(SecurityBoundaryError) as ctx:
                    guard.verify_and_commit_part(partial, dest, expected_size=9, expected_sha1_lower=digest)
            self.assertEqual(ctx.exception.code, "DOWNLOAD_PUBLISHED_PERMISSIONS_FAILED")
            self.assertEqual(dest.read_bytes(), b"candidate")
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)
            self.assertFalse(partial.exists())

    def test_aliyundrive_completion_receipt_must_match_before_clearing_session(self):
        content = b"candidate"
        sha1 = hashlib.sha1(content).hexdigest()
        complete = {"file_id": "candidate", "drive_id": "drive", "size": len(content), "content_hash": sha1}
        for receipt, succeeds in [
            ({"file_id": "different"}, False),
            ({"file_id": "candidate", "size": len(content) + 1}, False),
            ({"file_id": "candidate", "content_hash": "f" * 40}, False),
            ({"file_id": "candidate", "content_hash": sha1, "content_hash_name": "crc64"}, False),
            ({"file_id": "candidate", "content_hash": sha1, "name": "one.bin", "file_name": "other"}, False),
            ({"file_id": "candidate", "drive_id": "drive", "content_hash": sha1, "name": "one (1).bin"}, True),
            (complete, True),  # complete need not return status or parent_file_id.
            ({"file_id": "candidate", "size": len(content), "content_hash": sha1, "name": "one (1).bin"}, True),
            *[({**complete, field: value}, False)
              for field in ("drive_id", "parent_file_id", "status") for value in (None, "", "other")],
        ]:
            with self.subTest(receipt=receipt), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                source = root / "source"
                source.mkdir()
                (source / "one.bin").write_bytes(content)
                state = root / "state"
                state.mkdir()
                factory = lambda key: state / (key + ".json")
                guard = cloud.TransferIoGuard()
                adapter = cloud.AliyunDriveOpenTransferAdapter(
                    api_base="https://example.invalid", timeout_sec=2, part_bytes=65536,
                    map_http_error=cloud.RealHttpCloudProviderGateway._map_http_error)
                queries = []
                def post(route, _token, body, **_kwargs):
                    if route.endswith("/openFile/create"):
                        return {"file_id": "candidate", "upload_id": "session", "status": None,
                                "drive_id": "drive", "parent_file_id": "folder",
                                "part_info_list": [{"part_number": 1, "upload_url": "https://example.invalid/object"}]}
                    if route.endswith("/openFile/get"):
                        queries.append(body)
                        return {**complete, "type": "file", "parent_file_id": "folder", "name": "one (1).bin"}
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
                     patch.object(cloud, "_validate_provider_transfer_url", side_effect=lambda url, **_: url), \
                     patch.object(cloud, "_urlopen_transfer", side_effect=transfer):
                    if succeeds:
                        self.assertTrue(adapter.execute_upload(**params)["completed"])
                        self.assertFalse(factory("ali-up-one.bin").exists())
                        manifest = guard.read_committed_upload_manifest(
                            cloud_path="/folder", target_root_id="alipan:drive:folder", upload_state_factory=factory)
                        self.assertEqual(manifest["one.bin"].get("remoteName"), receipt.get("name"))
                    else:
                        with self.assertRaises(cloud.CloudProviderError) as ctx:
                            adapter.execute_upload(**params)
                        self.assertEqual(ctx.exception.reason, "provider_error")
                        saved = guard.read_upload_state("ali-up-one.bin", upload_state_factory=factory)
                        self.assertEqual(saved["fileId"], "candidate")
                        self.assertEqual(saved["completedParts"], [1])
                        ledger = guard.read_transfer_ledger(upload_state_factory=factory)
                        self.assertNotIn("one.bin", ledger["completedFiles"])
                    expected = [{"drive_id": "drive", "file_id": "candidate"}] if succeeds and "drive_id" not in receipt else []
                    self.assertEqual(queries, expected)

    def test_production_upload_read_participates_in_quiescence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pool = root / "pool0"
            folder = pool / "u10001" / "data" / "upload"
            folder.mkdir(parents=True)
            file = folder / "data.txt"
            file.write_bytes(b"abcdef")
            gateway = StubCloudGateway()
            backend = cloud.CloudSyncBackend(provider_id="115sync", state_dir=root/"state",
                pool_mount=pool, owner_id="u10001", gateway=gateway, start_workers=False)
            try:
                _connect_stub(backend, gateway, account_id="demo")
                task = backend.create_task(name="Upload", direction="upload",
                    nas_path="/nas/pool0/u10001/data/upload", cloud_path="/Album", schedule="manual")
                tid = task["id"]
                checked = []
                real_open = cloud._open_regular_file_rb
                def verify_counted_open(path):
                    self.assertEqual(backend._active_task_io_handles.get(("demo",tid)),1)
                    return real_open(path)
                def execute(**kwargs):
                    guard = kwargs["io_guard"]
                    identity = file.stat()
                    with patch.object(cloud,"_open_regular_file_rb",side_effect=verify_counted_open):
                        self.assertEqual(cloud._compute_file_sha1_and_pre128k_upper(file,guard,identity)[0],
                            hashlib.sha1(b"abcdef").hexdigest().upper())
                    self.assertFalse(backend._active_task_io_handles)
                    with cloud._BoundedFileSliceReader(file,0,6,guard,identity) as reader:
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
            with cloud._open_regular_file_rb(partial) as fh:
                verified = cloud._verify_part(fh,9,hashlib.sha1(b"candidate").hexdigest(),lambda:True)
                partial.write_bytes(b"changed")
                with self.assertRaises(cloud.CloudProviderError):
                    cloud._publish_download(fh,partial,dest,verified,None)
            self.assertEqual(dest.read_bytes(),b"keep")
            self.assertTrue(cloud.TransferIoGuard().verify_and_commit_part(partial,dest,expected_size=7,
                expected_sha1_lower=hashlib.sha1(b"changed").hexdigest()))
            self.assertEqual(dest.read_bytes(),b"changed")

    def test_reserved_internal_name_is_rejected_but_spaces_are_preserved(self):
        for name in (".xiaomi-plugin-hub-staging",".webdav-history",".115sync.demo.task.file.part"):
            with self.assertRaises(SecurityBoundaryError) as ctx:
                cloud._validate_safe_remote_entry_name(name)
            self.assertEqual(ctx.exception.code,"CLOUD_RESERVED_LOCAL_NAME")
        self.assertEqual(cloud._validate_safe_remote_entry_name(" example.part ")," example.part ")

    def test_115_upload_confirmation_requires_matching_name_and_non_empty_sha1(self):
        self._exercise_incremental_upload(aliyun=False)

    def test_aliyundrive_upload_confirmation_requires_matching_name_and_non_empty_sha1(self):
        self._exercise_incremental_upload(aliyun=True)

    def _exercise_incremental_upload(self, *, aliyun):
        files = {"report.txt": b"new data", "zero.txt": b""}
        assigned = "report (1).txt" if aliyun else "report.txt"
        digest = hashlib.sha1(files["report.txt"]).hexdigest()
        with tempfile.TemporaryDirectory() as temp, contextlib.ExitStack() as mocks:
            source, state = Path(temp) / "source", Path(temp) / "state"
            source.mkdir()
            state.mkdir()
            for name, data in files.items():
                (source / name).write_bytes(data)
            factory = lambda key: state / (key + ".json")
            guard = cloud.TransferIoGuard()
            adapter_type = cloud.AliyunDriveOpenTransferAdapter if aliyun else cloud.Open115TransferAdapter
            adapter = adapter_type(api_base="https://example.invalid", timeout_sec=2, part_bytes=65536,
                                   map_http_error=cloud.RealHttpCloudProviderGateway._map_http_error)
            scope = dict(cloud_path="/", target_root_id="alipan:drive:root" if aliyun else "115:0",
                         upload_state_factory=factory)
            created = []
            remote = []
            next_id = 0

            def create(name):
                nonlocal next_id
                next_id += 1
                created.append(name)
                return f"new-{next_id}"

            def post(route, _token, body, **_kw):
                if route.endswith("/openFile/list"):
                    return {"items": remote}
                self.assertTrue(route.endswith("/openFile/create"))
                self.assertEqual(body["check_name_mode"], "auto_rename")
                name = body["name"]
                return {"file_id": create(name), "rapid_upload": True, "size": len(files[name]),
                        "drive_id": "drive", "parent_file_id": "root", "status": "available",
                        "file_name": assigned if name == "report.txt" else name,
                        "content_hash": hashlib.sha1(files[name]).hexdigest()}

            def request(method, route, _token, *, form):
                self.assertEqual((method, route), ("POST", "/open/upload/init"))
                self.assertEqual(form["fileid"], hashlib.sha1(files[form["file_name"]]).hexdigest().upper())
                return {}, {"status": 2, "file_id": create(form["file_name"])}

            if aliyun:
                mocks.enter_context(patch.object(adapter, "get_default_drive_id", return_value="drive"))
                mocks.enter_context(patch.object(adapter, "_post_alipan", side_effect=post))
                name_key, id_key, hash_key, size_key = "name", "file_id", "content_hash", "size"
                kind = {"type": "file", "drive_id": "drive", "parent_file_id": "root"}
            else:
                mocks.enter_context(patch.object(adapter, "_list_children", return_value=remote))
                mocks.enter_context(patch.object(adapter, "_request_115", side_effect=request))
                name_key, id_key, hash_key, size_key = "fn", "fid", "sha1", "fs"
                kind = {"fc": "1"}

            def run(expected):
                created.clear()
                result = adapter.execute_upload(
                    access_token="fixture", host_nas_dir=source, cloud_path="/", resume_offset_bytes=0,
                    progress_callback=lambda *_: True, upload_state_factory=factory,
                )
                self.assertTrue(result["completed"])
                self.assertEqual(created, expected)
                return guard.read_committed_upload_manifest(**scope)

            initial = run(["report.txt", "zero.txt"])
            self.assertEqual(initial["report.txt"].get("remoteName", "report.txt"), assigned)
            self.assertEqual(initial["report.txt"]["sha1"], digest.upper())
            self.assertEqual(initial["zero.txt"]["remoteFileId"], "new-2")
            report = {**kind, id_key: "new-1", name_key: assigned, size_key: len(files["report.txt"]), hash_key: digest}
            zero = {**kind, id_key: "new-2", name_key: "zero.txt", size_key: 0}
            remote[:] = [report, zero]
            self.assertEqual(run([]), initial)

            # A same-name decoy must not hide a rename of the recorded ID.
            remote[:] = [{**report, name_key: "moved.txt"}, {**report, id_key: "decoy"}, zero]
            renamed = run(["report.txt"])
            self.assertEqual(renamed["report.txt"]["remoteFileId"], "new-3")
            self.assertEqual(renamed["zero.txt"], initial["zero.txt"])
            for has_id in (True, False):
                with self.subTest(has_id=has_id):
                    saved = {key: dict(value) for key, value in initial.items()}
                    if not has_id:
                        for value in saved.values():
                            value.pop("remoteFileId")
                    remote[:] = [report, zero]
                    self.assertTrue(guard.save_committed_upload_manifest(saved, **scope))
                    self.assertEqual(run([]), saved)
                    for change in ({hash_key: ""}, {hash_key: "f" * 40}, {size_key: 0}):
                        with self.subTest(change=change):
                            self.assertTrue(guard.save_committed_upload_manifest(saved, **scope))
                            remote[:] = [{**report, **change}, {**zero, hash_key: "f" * 40}]
                            updated = run(["report.txt", "zero.txt"])
                            self.assertEqual(updated["report.txt"]["remoteFileId"], f"new-{next_id - 1}")
                            self.assertEqual(updated["zero.txt"]["remoteFileId"], f"new-{next_id}")
            if aliyun:
                for field in ("drive_id", "parent_file_id"):
                    with self.subTest(missing=field):
                        self.assertTrue(guard.save_committed_upload_manifest(initial, **scope))
                        remote[:] = [{k: v for k, v in report.items() if k != field}, zero]
                        run(["report.txt"])
                # A legacy record has no proof that a different name was assigned at upload.
                initial["report.txt"].pop("remoteName")
                self.assertTrue(guard.save_committed_upload_manifest(initial, **scope))
                remote[:] = [report, zero]
                run(["report.txt"])

    def test_aliyundrive_create_requires_matching_location_and_verified_content(self):
        data = b"candidate"
        meta = {"file_id": "candidate", "drive_id": "drive", "parent_file_id": "root", "name": "item (1)",
                "type": "file", "size": len(data), "content_hash": hashlib.sha1(data).hexdigest()}
        rapid = {**meta, "rapid_upload": True, "status": "available"}
        cases = [({k: v for k, v in rapid.items() if k != field}, meta, True)
                 for field in ("content_hash", "status", "drive_id", "parent_file_id")]
        sparse = {"file_id": "candidate", "rapid_upload": True}
        cases.append((sparse, meta, True))
        cases.append((sparse, {**meta, "status": "available"}, True))
        for field in ("drive_id", "parent_file_id", "type", "size"):
            cases.append((sparse, {k: v for k, v in meta.items() if k != field}, False))
        for changes in ({"file_id": "other"}, {"type": "folder"}, {"size": len(data) + 1}, {"content_hash": ""}):
            cases.append((sparse, {**meta, **changes}, False))
        for field in ("drive_id", "parent_file_id", "status"):
            for value in (None, "", "other"):
                cases.append((sparse, {**meta, field: value}, False))
                cases.append(({**rapid, field: value}, None, False))  # No get to hide a contradiction.
        session = {"file_id": "candidate", "upload_id": "session", "drive_id": "drive", "parent_file_id": "root"}
        for field in ("drive_id", "parent_file_id"):
            cases.append(({k: v for k, v in session.items() if k != field}, None, False))
            cases.append(({**session, field: "other"}, None, False))
        for receipt, details, succeeds in cases:
            with self.subTest(receipt=receipt, details=details), tempfile.TemporaryDirectory() as temp:
                source = Path(temp) / "source"
                source.mkdir()
                (source / "item").write_bytes(data)
                factory = lambda key: Path(temp) / (key + ".json")
                scope = dict(cloud_path="/", target_root_id="alipan:drive:root", upload_state_factory=factory)
                adapter = cloud.AliyunDriveOpenTransferAdapter(
                    api_base="https://example.invalid", timeout_sec=2, part_bytes=65536,
                    map_http_error=cloud.RealHttpCloudProviderGateway._map_http_error)
                result = []

                def post(route, _token, body, **_kw):
                    if route.endswith("/openFile/create"):
                        return receipt
                    self.assertTrue(route.endswith("/openFile/get"))
                    self.assertEqual(body, {"drive_id": "drive", "file_id": "candidate"})
                    self.assertIsNotNone(details)
                    return details

                params = dict(access_token="fixture", host_nas_dir=source, cloud_path="/", resume_offset_bytes=0,
                              progress_callback=lambda *p: result.append(p) or True, upload_state_factory=factory)
                with (
                    patch.object(adapter, "get_default_drive_id", return_value="drive"),
                    patch.object(adapter, "_post_alipan", side_effect=post) as calls,
                ):
                    if not succeeds:
                        with self.assertRaises(cloud.CloudProviderError) as ctx:
                            adapter.execute_upload(**params)
                        self.assertEqual(ctx.exception.reason, "provider_error")
                    else:
                        self.assertTrue(adapter.execute_upload(**params)["completed"])
                self.assertEqual(calls.call_count, 1 if details is None else 2)
                self.assertFalse(factory("ali-up-item").exists())
                self.assertEqual(result[-1][2], succeeds)
                manifest = cloud.TransferIoGuard().read_committed_upload_manifest(**scope)
                if not succeeds:
                    self.assertEqual(manifest, {})
                else:
                    self.assertEqual(manifest["item"]["remoteName"], "item (1)")

    def test_aliyundrive_assigned_name_survives_part_resume_and_journal_replay(self):
        chunk = b"A" * cloud.TRANSFER_CHUNK_BYTES
        data = chunk + b"end"
        assigned = "photo (1).bin"
        receipt = {"file_id": "uploaded", "drive_id": "drive", "size": len(data),
                   "content_hash": hashlib.sha1(data).hexdigest()}
        with tempfile.TemporaryDirectory() as temp:
            source, state = Path(temp) / "source", Path(temp) / "state"
            source.mkdir()
            state.mkdir()
            (source / "photo.bin").write_bytes(data)
            factory = lambda key: state / (key + ".json")
            guard = cloud.TransferIoGuard()
            api = "http://127.0.0.1:12345"
            adapter = cloud.AliyunDriveOpenTransferAdapter(api_base=api, timeout_sec=2,
                part_bytes=len(chunk), map_http_error=cloud.RealHttpCloudProviderGateway._map_http_error)
            created, parts = [], []

            def post(route, _token, body, **_kw):
                if route.endswith("/openFile/create"):
                    created.append(body["check_name_mode"])
                    return {"file_id": "uploaded", "upload_id": "session", "file_name": assigned,
                            "drive_id": "drive", "parent_file_id": "root",
                            "part_info_list": [{"part_number": 1, "upload_url": api + "/first"}]}
                if route.endswith("/openFile/getUploadUrl"):
                    part = body["part_info_list"][0]["part_number"]
                    self.assertIn(part, (1, 2))
                    return {"part_info_list": [{"upload_url": f"{api}/part/{part}"}]}
                if route.endswith("/openFile/complete"):
                    self.assertEqual((body["file_id"], body["upload_id"]), ("uploaded", "session"))
                    return receipt  # The completion response omits the assigned name.
                self.assertTrue(route.endswith("/openFile/list"))
                return {"items": [{**receipt, "type": "file", "name": assigned, "parent_file_id": "root"}]}

            def put(req, **_kw):
                parts.append(req.data.read())
                return io.BytesIO()

            def run(progress):
                return adapter.execute_upload(access_token="fixture", host_nas_dir=source, cloud_path="/",
                    resume_offset_bytes=0, progress_callback=progress, upload_state_factory=factory)

            with (
                patch.object(adapter, "get_default_drive_id", return_value="drive"),
                patch.object(adapter, "_post_alipan", side_effect=post),
                patch.object(cloud, "_urlopen_transfer", side_effect=put),
            ):
                scope = dict(cloud_path="/", target_root_id="alipan:drive:root", upload_state_factory=factory)
                prior = {"photo.bin": {"size": 3, "sha1": hashlib.sha1(b"old").hexdigest(),
                                       "driveId": "drive", "parentDirId": "root", "remoteFileId": "original"}}
                self.assertTrue(guard.save_committed_upload_manifest(prior, **scope))
                # Session write succeeded, but its path did not reach the partial-files header.
                with patch.object(cloud._ShardedTransferLedger, "flush_header_if_changed", side_effect=OSError("full")):
                    with self.assertRaises(OSError):
                        run(lambda *_: True)
                session = factory("ali-up-photo.bin")
                self.assertEqual(json.loads(session.read_bytes())["remoteName"], assigned)
                self.assertTrue(run(lambda _, offset, __: offset < len(chunk))["aborted"])
                saved = json.loads(session.read_bytes())
                self.assertEqual((saved["completedParts"], saved["remoteName"]), ([1], assigned))
                with patch.dict(receipt, name="unrelated.bin"), self.assertRaises(cloud.CloudProviderError):
                    run(lambda *_: True)
                self.assertEqual(json.loads(session.read_bytes())["completedParts"], [1, 2])
                with patch.object(cloud.TransferIoGuard, "append_upload_state_bytes", side_effect=OSError("full")):
                    with self.assertRaises(OSError):
                        run(lambda *_: True)
                self.assertTrue(session.exists())
                self.assertEqual(guard.read_committed_upload_manifest(**scope), prior)
                self.assertTrue(run(lambda pct, *_: pct != 100)["aborted"])
                self.assertFalse(session.exists())
                ledger = guard.read_transfer_ledger(upload_state_factory=factory)
                self.assertEqual(ledger["completedFiles"]["photo.bin"]["remoteName"], assigned)
                self.assertTrue(run(lambda *_: True)["completed"])
                manifest = guard.read_committed_upload_manifest(**scope)
                self.assertEqual(manifest["photo.bin"]["remoteName"], assigned)
                self.assertEqual((created, parts), (["auto_rename"], [chunk, b"end"]))

    def test_close_flushes_pending_ledger_after_stop_and_rolls_back_on_flush_failure(self):
        for scenario in ("flush_succeeds", "flush_fails_no_prior_ckpt", "flush_fails_with_confirmed_ckpt"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                pool = root / "pool"
                (pool / "u10001/data/upload").mkdir(parents=True)
                gateway = StubCloudGateway()
                args = dict(
                    provider_id="115sync",
                    state_dir=root / "state",
                    pool_mount=pool,
                    gateway=gateway,
                    start_workers=True,
                )
                ready = threading.Event()
                release = threading.Event()

                def execute(**kw):
                    guard, factory = kw["io_guard"], kw["upload_state_factory"]
                    ledger = cloud._ShardedTransferLedger(
                        direction="upload",
                        guard=guard,
                        upload_state_factory=factory,
                        completed_files={},
                        partial_files=set(),
                    )
                    with guard.bind_transfer_ledger(ledger):
                        if scenario == "flush_fails_with_confirmed_ckpt":
                            ledger.record_completed("confirmed.bin", {"size": 200})
                            self.assertTrue(ledger.flush())
                            self.assertTrue(kw["progress_callback"](20, 200, False))
                        ledger.record_completed("pending.bin", {"size": 300})
                        self.assertTrue(kw["progress_callback"](50, 500, False))
                        ready.set()
                        release.wait(timeout=5.0)
                    return {"completed": False}

                gateway.execute_resumable_sync = execute
                backend = cloud.CloudSyncBackend(**args)
                try:
                    _connect_stub(backend, gateway, account_id="demo")
                    task = backend.create_task(
                        name="Upload",
                        direction="upload",
                        schedule="manual",
                        nas_path="/nas/pool0/u10001/data/upload",
                        cloud_path="/Album",
                    )
                    tid = task["id"]
                    work = backend._account_work_dir("demo")
                    backend.mutate_task(task_id=tid, action="run_now")
                    self.assertTrue(ready.wait(timeout=5.0))

                    if scenario.startswith("flush_fails"):
                        with backend._lock:
                            backend._state["accounts"]["demo"]["tokenPersistPending"] = True

                        def close_with_release():
                            with patch.object(
                                cloud,
                                "_append_bounded_private_bytes",
                                side_effect=OSError(errno.EIO, "synthetic shutdown flush failure"),
                            ):
                                backend.close()

                        closer = threading.Thread(target=close_with_release)
                    else:
                        closer = threading.Thread(target=backend.close)

                    closer.start()
                    deadline = time.monotonic() + 5.0
                    while not backend._stop_event.is_set() and time.monotonic() < deadline:
                        time.sleep(0.005)
                    self.assertTrue(backend._stop_event.is_set())
                    release.set()
                    closer.join(timeout=5.0)
                    self.assertFalse(closer.is_alive())
                finally:
                    release.set()
                    backend.close()

                def path(key):
                    return work / "partials" / f"{tid}-{key}.upload-session.json"

                persisted_ledger = cloud.TransferIoGuard().read_transfer_ledger(upload_state_factory=path)
                with contextlib.closing(cloud.CloudSyncBackend(**{**args, "start_workers": False})) as reopened:
                    restored_task = reopened.get_status()["tasks"][0]
                    self.assertEqual(restored_task["status"], "paused")
                    if scenario == "flush_succeeds":
                        self.assertEqual(persisted_ledger["completedFiles"], {"pending.bin": {"size": 300}})
                        self.assertEqual(restored_task["checkpointOffsetBytes"], 500)
                        self.assertEqual(restored_task["percent"], 50)
                    elif scenario == "flush_fails_no_prior_ckpt":
                        self.assertEqual(persisted_ledger["completedFiles"], {})
                        self.assertEqual(restored_task["checkpointOffsetBytes"], 0)
                        self.assertEqual(restored_task["percent"], 0)
                    else:
                        self.assertEqual(persisted_ledger["completedFiles"], {"confirmed.bin": {"size": 200}})
                        self.assertEqual(restored_task["checkpointOffsetBytes"], 200)
                        self.assertEqual(restored_task["percent"], 20)

    def test_shutdown_pausing_flush_still_enforces_fencing_checks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pool = root / "pool"
            (pool / "u10001/data/upload").mkdir(parents=True)
            gateway = StubCloudGateway()
            with contextlib.closing(
                cloud.CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=root / "state",
                    pool_mount=pool,
                    gateway=gateway,
                    start_workers=False,
                )
            ) as backend:
                _connect_stub(backend, gateway, account_id="demo")
                task = backend.create_task(
                    name="Upload",
                    direction="upload",
                    schedule="manual",
                    nas_path="/nas/pool0/u10001/data/upload",
                    cloud_path="/Album",
                )
                tid = task["id"]
                with backend._lock:
                    epoch = int(backend._state["sessionEpoch"])
                    acct = backend._state["accounts"]["demo"]
                    cur_task = acct["tasks"][0]
                    cur_task["status"] = "transferring"
                    run_seq = int(cur_task.get("runSeq", 0))

                    backend._stop_event.set()
                    self.assertTrue(backend._is_job_pausing_flush_allowed_locked(epoch, "demo", tid, run_seq))

                    acct["schedulerFrozen"] = True
                    self.assertFalse(backend._is_job_pausing_flush_allowed_locked(epoch, "demo", tid, run_seq))
                    acct["schedulerFrozen"] = False

                    acct["cleanupPendingArtifacts"] = True
                    self.assertFalse(backend._is_job_pausing_flush_allowed_locked(epoch, "demo", tid, run_seq))
                    acct["cleanupPendingArtifacts"] = False

                    self.assertFalse(backend._is_job_pausing_flush_allowed_locked(epoch + 1, "demo", tid, run_seq))
                    self.assertFalse(backend._is_job_pausing_flush_allowed_locked(epoch, "demo", tid, run_seq + 1))

                    backend._state["activeAccountId"] = None
                    self.assertFalse(backend._is_job_pausing_flush_allowed_locked(epoch, "demo", tid, run_seq))

    def test_close_join_timeout_persists_only_confirmed_checkpoint(self):
        for scenario in ("flush_succeeds", "no_prior_ckpt", "with_confirmed_ckpt"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                pool = root / "pool"
                (pool / "u10001/data/upload").mkdir(parents=True)
                gateway = StubCloudGateway()
                args = dict(
                    provider_id="115sync",
                    state_dir=root / "state",
                    pool_mount=pool,
                    gateway=gateway,
                    start_workers=True,
                )
                ready = threading.Event()
                release = threading.Event()

                def execute(**kw):
                    guard, factory = kw["io_guard"], kw["upload_state_factory"]
                    ledger = cloud._ShardedTransferLedger(
                        direction="upload",
                        guard=guard,
                        upload_state_factory=factory,
                        completed_files={},
                        partial_files=set(),
                    )
                    with guard.bind_transfer_ledger(ledger):
                        if scenario in ("flush_succeeds", "with_confirmed_ckpt"):
                            ledger.record_completed("confirmed.bin", {"size": 200})
                            self.assertTrue(ledger.flush())
                            self.assertTrue(kw["progress_callback"](20, 200, False))
                        ledger.record_completed("pending.bin", {"size": 300})
                        self.assertTrue(kw["progress_callback"](50, 500, False))
                        ready.set()
                        release.wait(timeout=10.0)
                    return {"completed": False}

                gateway.execute_resumable_sync = execute
                backend = cloud.CloudSyncBackend(**args)
                try:
                    _connect_stub(backend, gateway, account_id="demo")
                    task = backend.create_task(
                        name="Upload",
                        direction="upload",
                        schedule="manual",
                        nas_path="/nas/pool0/u10001/data/upload",
                        cloud_path="/Album",
                    )
                    tid = task["id"]
                    work = backend._account_work_dir("demo")
                    backend.mutate_task(task_id=tid, action="run_now")
                    self.assertTrue(ready.wait(timeout=5.0))

                    if scenario == "flush_succeeds":
                        backend.close()
                    else:
                        with backend._lock:
                            backend._state["accounts"]["demo"]["tokenPersistPending"] = True

                        with patch.object(
                            cloud,
                            "_append_bounded_private_bytes",
                            side_effect=OSError(errno.EIO, "synthetic shutdown flush failure"),
                        ):
                            backend.close()

                    self.assertIsNotNone(backend._worker_thread)
                    self.assertTrue(backend._worker_thread.is_alive())

                    def path(key):
                        return work / "partials" / f"{tid}-{key}.upload-session.json"

                    persisted_ledger = cloud.TransferIoGuard().read_transfer_ledger(upload_state_factory=path)
                    with contextlib.closing(cloud.CloudSyncBackend(**{**args, "start_workers": False})) as reopened:
                        restored_task = reopened.get_status()["tasks"][0]
                        self.assertEqual(restored_task["status"], "paused")
                        if scenario == "flush_succeeds":
                            self.assertEqual(
                                persisted_ledger["completedFiles"],
                                {"confirmed.bin": {"size": 200}, "pending.bin": {"size": 300}},
                            )
                            self.assertEqual(restored_task["checkpointOffsetBytes"], 500)
                            self.assertEqual(restored_task["percent"], 50)
                        elif scenario == "no_prior_ckpt":
                            self.assertEqual(persisted_ledger["completedFiles"], {})
                            self.assertEqual(restored_task["checkpointOffsetBytes"], 0)
                            self.assertEqual(restored_task["percent"], 0)
                        else:
                            self.assertEqual(persisted_ledger["completedFiles"], {"confirmed.bin": {"size": 200}})
                            self.assertEqual(restored_task["checkpointOffsetBytes"], 200)
                            self.assertEqual(restored_task["percent"], 20)
                finally:
                    release.set()
                    if backend._worker_thread is not None and backend._worker_thread.is_alive():
                        backend._worker_thread.join(timeout=5.0)
                    backend.close()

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
            guard = cloud.TransferIoGuard()
            adapter = cloud.Open115TransferAdapter(
                api_base="https://example.invalid",
                timeout_sec=2,
                part_bytes=65536,
                map_http_error=cloud.RealHttpCloudProviderGateway._map_http_error,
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

            real_hash = cloud._compute_file_sha1_and_pre128k_upper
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
                    cloud,
                    "_build_oss_v1_url_and_headers",
                    side_effect=lambda **kw: (
                        f"https://{kw['bucket']}.oss.invalid/{kw['object_key']}"
                        + (f"?{kw['subresource']}" if kw.get("subresource") else ""),
                        {},
                    ),
                ),
                patch.object(cloud, "_urlopen_transfer", side_effect=urlopen_transfer),
                patch.object(cloud, "_compute_file_sha1_and_pre128k_upper", wraps=real_hash) as hash_spy,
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
            guard = cloud.TransferIoGuard()
            adapter = cloud.AliyunDriveOpenTransferAdapter(
                api_base="https://example.invalid",
                timeout_sec=2,
                part_bytes=65536,
                map_http_error=cloud.RealHttpCloudProviderGateway._map_http_error,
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
                            "drive_id": body["drive_id"],
                            "parent_file_id": body["parent_file_id"],
                            "name": fname,
                            "type": "file",
                            "size": fsize,
                            "content_hash_name": "sha1",
                            "content_hash": fsha1,
                        }
                        return {
                            "file_id": fid,
                            "drive_id": body["drive_id"],
                            "parent_file_id": body["parent_file_id"],
                            "name": fname,
                            "type": "file",
                            "size": fsize,
                            "status": "available",
                            "rapid_upload": True,
                            "content_hash_name": "sha1",
                            "content_hash": fsha1,
                        }
                    uid = f"ali-up-{fid}"
                    pending[uid] = {
                        "file_id": fid,
                        "drive_id": body["drive_id"],
                        "parent_file_id": body["parent_file_id"],
                        "name": fname,
                        "size": fsize,
                        "sha1": fsha1,
                    }
                    return {
                        "file_id": fid,
                        "drive_id": body["drive_id"],
                        "parent_file_id": body["parent_file_id"],
                        "file_name": fname,
                        "upload_id": uid,
                        "part_info_list": [{"part_number": 1, "upload_url": f"https://example.invalid/put/{uid}"}],
                    }
                if route == "/adrive/v1.0/openFile/complete":
                    meta = pending.pop(str(body["upload_id"]))
                    fid = str(meta["file_id"])
                    entry = {
                        "file_id": fid,
                        "drive_id": meta["drive_id"],
                        "parent_file_id": meta["parent_file_id"],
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

            real_hash = cloud._compute_file_sha1_and_pre128k_upper
            with (
                patch.object(adapter, "get_default_drive_id", return_value="drv-1"),
                patch.object(adapter, "_resolve_folder_id", return_value="fld-root"),
                patch.object(adapter, "_post_alipan", side_effect=post_alipan),
                patch.object(cloud, "_validate_provider_transfer_url", side_effect=lambda url, **_: url),
                patch.object(cloud, "_urlopen_transfer", side_effect=transfer),
                patch.object(cloud, "_compute_file_sha1_and_pre128k_upper", wraps=real_hash) as hash_spy,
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
                guard = cloud.TransferIoGuard()
                remote_files: dict[str, dict[str, object]] = {}
                next_fid = 1
                real_hash = cloud._compute_file_sha1_and_pre128k_upper

                if provider == "115":
                    adapter = cloud.Open115TransferAdapter(
                        api_base="https://example.invalid",
                        timeout_sec=2,
                        part_bytes=65536,
                        map_http_error=cloud.RealHttpCloudProviderGateway._map_http_error,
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
                        patch.object(cloud, "_compute_file_sha1_and_pre128k_upper", wraps=real_hash),
                    ]
                else:
                    adapter = cloud.AliyunDriveOpenTransferAdapter(
                        api_base="https://example.invalid",
                        timeout_sec=2,
                        part_bytes=65536,
                        map_http_error=cloud.RealHttpCloudProviderGateway._map_http_error,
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
                                "drive_id": body["drive_id"],
                                "parent_file_id": body["parent_file_id"],
                                "name": str(body["name"]),
                                "type": "file",
                                "size": int(body["size"]),
                                "content_hash_name": "sha1",
                                "content_hash": fsha1,
                            }
                            return {
                                "file_id": fid,
                                "drive_id": body["drive_id"],
                                "parent_file_id": body["parent_file_id"],
                                "name": str(body["name"]),
                                "type": "file",
                                "size": int(body["size"]),
                                "status": "available",
                                "rapid_upload": True,
                                "content_hash_name": "sha1",
                                "content_hash": fsha1,
                            }
                        raise AssertionError(f"unexpected route: {route}")

                    patches = [
                        patch.object(adapter, "get_default_drive_id", return_value="drv-1"),
                        patch.object(adapter, "_resolve_folder_id", return_value="fld-root"),
                        patch.object(adapter, "_post_alipan", side_effect=post_alipan),
                        patch.object(cloud, "_compute_file_sha1_and_pre128k_upper", wraps=real_hash),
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
                        **cloud._file_identity_fields(os.lstat(second_file)),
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
                        with self.assertRaises(cloud.CloudProviderError) as ctx_edit:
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
                        with self.assertRaises(cloud.CloudProviderError) as ctx_del:
                            run_upload(on_progress=delete_second)
                        self.assertEqual(ctx_del.exception.reason, "local_file_changed")
                        self.assertEqual(save_manifest_spy.call_count, 0)
                    self.assertTrue(deleted)
                    self.assertEqual(hash_spy.call_count, 0)
