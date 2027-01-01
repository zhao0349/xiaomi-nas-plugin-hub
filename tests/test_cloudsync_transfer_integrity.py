"""Offline ordinary cloud sync lifecycle regressions, with synthetic folders and metadata."""
import contextlib
import errno
import hashlib
import io
import json
import os
import stat
import tempfile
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
                guard = cloud.TransferIoGuard()
                adapter = cloud.AliyunDriveOpenTransferAdapter(
                    api_base="https://example.invalid", timeout_sec=2, part_bytes=65536,
                    map_http_error=cloud.RealHttpCloudProviderGateway._map_http_error)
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
                     patch.object(cloud, "_validate_provider_transfer_url", side_effect=lambda url, **_: url), \
                     patch.object(cloud, "_urlopen_transfer", side_effect=transfer):
                    if succeeds:
                        self.assertTrue(adapter.execute_upload(**params)["completed"])
                        self.assertFalse(factory("ali-up-one.bin").exists())
                    else:
                        with self.assertRaises(cloud.CloudProviderError) as ctx:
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

    def test_download_conflict_policy_validation_default_and_persistence(self):
        import urllib.error
        import urllib.request

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pool = root / "pool0"
            (pool / "u10001" / "data" / "Downloads").mkdir(parents=True)
            gateway = StubCloudGateway()
            backend = cloud.CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "state",
                pool_mount=pool,
                owner_id="u10001",
                gateway=gateway,
                start_workers=False,
            )
            try:
                _connect_stub(backend, gateway, account_id="acct-policy")
                # Default for download task when omitted is keep_both.
                default_dl = backend.create_task(
                    name="DefaultDL",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/Downloads",
                    cloud_path="/CloudDocs",
                    schedule="manual",
                )
                self.assertEqual(default_dl["conflictPolicy"], "keep_both")

                for policy in ("keep_both", "skip", "overwrite"):
                    created = backend.create_task(
                        name=f"DL-{policy}",
                        direction="download",
                        nas_path="/nas/pool0/u10001/data/Downloads",
                        cloud_path="/CloudDocs",
                        schedule="6h",
                        conflict_policy=policy,
                    )
                    self.assertEqual(created["conflictPolicy"], policy)

                for bad_policy in ("invalid", "", "merge", "conflict_copy", "prefer_local", "prefer_remote"):
                    with self.assertRaises(SecurityBoundaryError) as ctx:
                        backend.create_task(
                            name="BadDL",
                            direction="download",
                            nas_path="/nas/pool0/u10001/data/Downloads",
                            cloud_path="/CloudDocs",
                            schedule="manual",
                            conflict_policy=bad_policy,
                        )
                    self.assertEqual(ctx.exception.status, 400)
                    self.assertEqual(ctx.exception.code, "INVALID_CONFLICT_POLICY")

                # Bidirectional accepts only bidirectional policies and rejects download policies.
                default_bidir = backend.create_task(
                    name="DefaultBidir",
                    direction="bidirectional",
                    nas_path="/nas/pool0/u10001/data/Downloads",
                    cloud_path="/CloudDocs",
                    schedule="manual",
                )
                self.assertEqual(default_bidir["conflictPolicy"], "conflict_copy")
                for bad_bidir in ("keep_both", "skip", "overwrite", "invalid"):
                    with self.assertRaises(SecurityBoundaryError) as ctx:
                        backend.create_task(
                            name="BadBidir",
                            direction="bidirectional",
                            nas_path="/nas/pool0/u10001/data/Downloads",
                            cloud_path="/CloudDocs",
                            schedule="manual",
                            conflict_policy=bad_bidir,
                        )
                    self.assertEqual(ctx.exception.status, 400)
                    self.assertEqual(ctx.exception.code, "INVALID_CONFLICT_POLICY")

                # Legacy/inconsistent persisted state normalizes to each direction's default on view & reload.
                acct = backend._state["accounts"]["acct-policy"]
                dl_task_rec = next(t for t in acct["tasks"] if t["id"] == default_dl["id"])
                bidir_task_rec = next(t for t in acct["tasks"] if t["id"] == default_bidir["id"])
                dl_task_rec["conflictPolicy"] = "prefer_remote"
                bidir_task_rec["conflictPolicy"] = "overwrite"
                views_by_id = {v["id"]: v for v in backend.get_status()["tasks"]}
                self.assertEqual(views_by_id[default_dl["id"]]["conflictPolicy"], "keep_both")
                self.assertEqual(views_by_id[default_bidir["id"]]["conflictPolicy"], "conflict_copy")
                dl_task_rec.pop("conflictPolicy", None)
                self.assertEqual(
                    {v["id"]: v for v in backend.get_status()["tasks"]}[default_dl["id"]]["conflictPolicy"],
                    "keep_both",
                )

                # Persist inconsistent legacy values to disk and verify _load_state normalizes them.
                dl_task_rec["conflictPolicy"] = "prefer_remote"
                bidir_task_rec["conflictPolicy"] = "overwrite"
                with backend._lock:
                    backend._persist_locked()
                reloaded = cloud.CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=root / "state",
                    pool_mount=pool,
                    owner_id="u10001",
                    gateway=gateway,
                    start_workers=False,
                )
                try:
                    reloaded_by_id = {v["id"]: v for v in reloaded.get_status()["tasks"]}
                    self.assertEqual(reloaded_by_id[default_dl["id"]]["conflictPolicy"], "keep_both")
                    self.assertEqual(reloaded_by_id[default_bidir["id"]]["conflictPolicy"], "conflict_copy")
                finally:
                    reloaded.close()

                # HTTP POST /api/tasks and /api/tasks/update contract: direction-scoped validation & reset.
                from tests.test_cloudsync_backend import _http_client

                ui_dir = root / "ui"
                ui_dir.mkdir()
                (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
                server = cloud.CloudSyncHTTPServer(
                    ("127.0.0.1", 0),
                    backend=backend,
                    ui_dir=ui_dir,
                    proxy_token="cs-proxy-tok",
                )
                import threading

                t = threading.Thread(target=server.serve_forever, daemon=True)
                t.start()
                try:
                    _base, _api_hdrs, post_json = _http_client(server, provider_id="115sync")
                    epoch = int(backend.get_status()["sessionEpoch"])

                    code_def, body = post_json(
                        "/api/tasks",
                        {
                            "name": "HttpDefaultDL",
                            "direction": "download",
                            "nasPath": "/nas/pool0/u10001/data/Downloads",
                            "cloudPath": "/CloudDocs",
                            "schedule": "manual",
                            "expectedAccountId": "acct-policy",
                            "expectedSessionEpoch": epoch,
                        },
                    )
                    self.assertEqual(code_def, 200)
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["task"]["conflictPolicy"], "keep_both")
                    http_task_id = body["task"]["id"]

                    for direction_val, bad_pol in (
                        ("download", "bogus_mode"),
                        ("download", "prefer_remote"),
                        ("bidirectional", "overwrite"),
                    ):
                        code_bad, err_body = post_json(
                            "/api/tasks",
                            {
                                "name": "HttpBadPolicy",
                                "direction": direction_val,
                                "nasPath": "/nas/pool0/u10001/data/Downloads",
                                "cloudPath": "/CloudDocs",
                                "schedule": "manual",
                                "conflictPolicy": bad_pol,
                                "expectedAccountId": "acct-policy",
                                "expectedSessionEpoch": epoch,
                            },
                        )
                        self.assertEqual(code_bad, 400)
                        self.assertEqual(err_body.get("errorCode"), "INVALID_CONFLICT_POLICY")

                    # Update download task to overwrite, then switch to bidirectional without policy -> resets to conflict_copy.
                    code_ov, body_ov = post_json(
                        "/api/tasks/update",
                        {
                            "taskId": http_task_id,
                            "conflictPolicy": "overwrite",
                            "expectedAccountId": "acct-policy",
                            "expectedSessionEpoch": epoch,
                        },
                    )
                    self.assertEqual(code_ov, 200)
                    self.assertEqual(body_ov["task"]["conflictPolicy"], "overwrite")

                    # Reject cross-direction policy during direction switch without mutating task.
                    code_xdir, err_xdir = post_json(
                        "/api/tasks/update",
                        {
                            "taskId": http_task_id,
                            "direction": "bidirectional",
                            "conflictPolicy": "overwrite",
                            "expectedAccountId": "acct-policy",
                            "expectedSessionEpoch": epoch,
                        },
                    )
                    self.assertEqual(code_xdir, 400)
                    self.assertEqual(err_xdir.get("errorCode"), "INVALID_CONFLICT_POLICY")

                    code_to_bidir, body_to_bidir = post_json(
                        "/api/tasks/update",
                        {
                            "taskId": http_task_id,
                            "direction": "bidirectional",
                            "expectedAccountId": "acct-policy",
                            "expectedSessionEpoch": epoch,
                        },
                    )
                    self.assertEqual(code_to_bidir, 200)
                    self.assertEqual(body_to_bidir["task"]["direction"], "bidirectional")
                    self.assertEqual(body_to_bidir["task"]["conflictPolicy"], "conflict_copy")

                    # Set bidirectional policy to prefer_remote, then switch back to download -> resets to keep_both.
                    code_pr, body_pr = post_json(
                        "/api/tasks/update",
                        {
                            "taskId": http_task_id,
                            "conflictPolicy": "prefer_remote",
                            "expectedAccountId": "acct-policy",
                            "expectedSessionEpoch": epoch,
                        },
                    )
                    self.assertEqual(code_pr, 200)
                    self.assertEqual(body_pr["task"]["conflictPolicy"], "prefer_remote")

                    code_bad_back, err_bad_back = post_json(
                        "/api/tasks/update",
                        {
                            "taskId": http_task_id,
                            "direction": "download",
                            "conflictPolicy": "prefer_remote",
                            "expectedAccountId": "acct-policy",
                            "expectedSessionEpoch": epoch,
                        },
                    )
                    self.assertEqual(code_bad_back, 400)
                    self.assertEqual(err_bad_back.get("errorCode"), "INVALID_CONFLICT_POLICY")

                    code_to_dl, body_to_dl = post_json(
                        "/api/tasks/update",
                        {
                            "taskId": http_task_id,
                            "direction": "download",
                            "expectedAccountId": "acct-policy",
                            "expectedSessionEpoch": epoch,
                        },
                    )
                    self.assertEqual(code_to_dl, 200)
                    self.assertEqual(body_to_dl["task"]["direction"], "download")
                    self.assertEqual(body_to_dl["task"]["conflictPolicy"], "keep_both")
                finally:
                    server.shutdown()
                    server.server_close()
                    t.join(timeout=3)
            finally:
                backend.close()

    def test_download_conflict_policies_and_orphan_part_cleanup_both_adapters(self):
        import http.server
        import threading

        cloud_bytes_v1 = b"older-cloud-notes-v1"
        cloud_sha1_v1 = hashlib.sha1(cloud_bytes_v1).hexdigest()
        cloud_bytes_v2 = b"updated-cloud-notes-v2-different-payload"
        cloud_sha1_v2 = hashlib.sha1(cloud_bytes_v2).hexdigest()
        active_cloud = {"bytes": cloud_bytes_v1, "sha1": cloud_sha1_v1}
        local_edited = b"locally-edited-nas-notes-v2"
        dl_hits: list[str] = []

        class _TransferHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                dl_hits.append(self.path)
                payload = active_cloud["bytes"]
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, _fmt: str, *_args) -> None:
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TransferHandler)
        port = int(srv.server_address[1])
        srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_thread.start()
        dl_url = f"http://127.0.0.1:{port}/download/notes.txt"
        try:
            for provider in ("115sync", "aliyundrivesync"):
                active_cloud["bytes"] = cloud_bytes_v1
                active_cloud["sha1"] = cloud_sha1_v1
                with self.subTest(provider=provider), tempfile.TemporaryDirectory() as temp:
                    root = Path(temp)
                    if provider == "115sync":
                        adapter = cloud.Open115TransferAdapter(
                            api_base=f"http://127.0.0.1:{port}",
                            timeout_sec=5,
                            part_bytes=65536,
                            map_http_error=cloud.RealHttpCloudProviderGateway._map_http_error,
                        )
                    else:
                        adapter = cloud.AliyunDriveOpenTransferAdapter(
                            api_base=f"http://127.0.0.1:{port}",
                            timeout_sec=5,
                            part_bytes=65536,
                            map_http_error=cloud.RealHttpCloudProviderGateway._map_http_error,
                        )

                    def run_adapter(
                        dest_dir: Path,
                        state_dir: Path,
                        *,
                        conflict_policy: str,
                        guard: cloud.TransferIoGuard,
                        part_factory,
                    ) -> dict:
                        cur_bytes = active_cloud["bytes"]
                        cur_sha1 = active_cloud["sha1"]
                        state_factory = lambda k: state_dir / f"{k}.json"
                        if provider == "115sync":
                            with (
                                patch.object(adapter, "_resolve_folder_cid", return_value="cid-root"),
                                patch.object(
                                    adapter,
                                    "_list_children",
                                    return_value=[
                                        {
                                            "fn": "notes.txt",
                                            "fc": "1",
                                            "fid": "fid-notes",
                                            "pc": "pc-notes",
                                            "fs": len(cur_bytes),
                                            "sha1": cur_sha1,
                                        }
                                    ],
                                ),
                                patch.object(
                                    adapter,
                                    "_request_115",
                                    return_value=({}, {"fid-notes": {"url": dl_url, "sha1": cur_sha1}}),
                                ),
                            ):
                                return adapter.execute_download(
                                    access_token="tok",
                                    host_nas_dir=dest_dir,
                                    cloud_path="/Docs",
                                    resume_offset_bytes=0,
                                    partial_file_factory=part_factory,
                                    progress_callback=lambda *_: True,
                                    upload_state_factory=state_factory,
                                    io_guard=guard,
                                    conflict_policy=conflict_policy,
                                )
                        with (
                            patch.object(adapter, "get_default_drive_id", return_value="drv-1"),
                            patch.object(adapter, "_resolve_folder_id", return_value="fld-root"),
                            patch.object(
                                adapter,
                                "_post_alipan",
                                side_effect=lambda route, *_a, **_kw: (
                                    {
                                        "items": [
                                            {
                                                "name": "notes.txt",
                                                "type": "file",
                                                "file_id": "fid-notes",
                                                "size": len(cur_bytes),
                                                "content_hash_name": "sha1",
                                                "content_hash": cur_sha1,
                                            }
                                        ]
                                    }
                                    if route.endswith("/openFile/list")
                                    else {"url": dl_url}
                                ),
                            ),
                        ):
                            return adapter.execute_download(
                                access_token="tok",
                                host_nas_dir=dest_dir,
                                cloud_path="/Docs",
                                resume_offset_bytes=0,
                                partial_file_factory=part_factory,
                                progress_callback=lambda *_: True,
                                upload_state_factory=state_factory,
                                io_guard=guard,
                                conflict_policy=conflict_policy,
                            )

                    # 1. keep_both + orphan .part cleanup (including already-missing .part tolerance)
                    d_keep, s_keep = root / "keep_nas", root / "keep_state"
                    d_keep.mkdir(); s_keep.mkdir()
                    (d_keep / "notes.txt").write_bytes(local_edited)
                    part_factory = lambda rel, dd=d_keep: dd / f".{hashlib.sha1(rel.encode()).hexdigest()[:12]}.part"
                    orphan_rel = "deleted-remote-file.bin"
                    missing_rel = "already-gone.bin"
                    orphan_part = part_factory(orphan_rel)
                    orphan_part.write_bytes(b"stale-partial-bytes")
                    guard_keep = cloud.TransferIoGuard()
                    guard_keep.save_transfer_ledger(
                        {
                            "direction": "download",
                            "completedFiles": {},
                            "partialFiles": {
                                orphan_rel: {"fileId": "old-1", "size": 100, "sha1": ""},
                                missing_rel: {"fileId": "old-2", "size": 50, "sha1": ""},
                            },
                        },
                        upload_state_factory=lambda k: s_keep / f"{k}.json",
                    )
                    res_keep = run_adapter(
                        d_keep, s_keep, conflict_policy="keep_both", guard=guard_keep, part_factory=part_factory
                    )
                    self.assertTrue(res_keep["completed"])
                    self.assertEqual(res_keep.get("conflictCount"), 1)
                    self.assertEqual((d_keep / "notes.txt").read_bytes(), local_edited)
                    self.assertEqual((d_keep / "notes.conflict.txt").read_bytes(), cloud_bytes_v1)
                    self.assertFalse(orphan_part.exists())
                    self.assertEqual(list(d_keep.glob("*.part")), [])

                    # Second keep_both run with unchanged remote content reuses notes.conflict.txt without extra copies
                    hits_before_reuse = len(dl_hits)
                    res_keep_reuse = run_adapter(
                        d_keep, s_keep, conflict_policy="keep_both", guard=cloud.TransferIoGuard(), part_factory=part_factory
                    )
                    self.assertTrue(res_keep_reuse["completed"])
                    self.assertNotIn("conflictCount", res_keep_reuse)
                    self.assertEqual(len(dl_hits), hits_before_reuse)
                    self.assertFalse((d_keep / "notes.conflict-2.txt").exists())

                    # Third keep_both run when remote content changes creates collision-free notes.conflict-2.txt
                    active_cloud["bytes"] = cloud_bytes_v2
                    active_cloud["sha1"] = cloud_sha1_v2
                    res_keep_changed = run_adapter(
                        d_keep, s_keep, conflict_policy="keep_both", guard=cloud.TransferIoGuard(), part_factory=part_factory
                    )
                    self.assertTrue(res_keep_changed["completed"])
                    self.assertEqual(res_keep_changed.get("conflictCount"), 1)
                    self.assertEqual((d_keep / "notes.txt").read_bytes(), local_edited)
                    self.assertEqual((d_keep / "notes.conflict.txt").read_bytes(), cloud_bytes_v1)
                    self.assertEqual((d_keep / "notes.conflict-2.txt").read_bytes(), cloud_bytes_v2)

                    # Fourth keep_both run with unchanged v2 reuses notes.conflict-2.txt without creating -3
                    hits_before_reuse_v2 = len(dl_hits)
                    res_keep_reuse_v2 = run_adapter(
                        d_keep, s_keep, conflict_policy="keep_both", guard=cloud.TransferIoGuard(), part_factory=part_factory
                    )
                    self.assertTrue(res_keep_reuse_v2["completed"])
                    self.assertNotIn("conflictCount", res_keep_reuse_v2)
                    self.assertEqual(len(dl_hits), hits_before_reuse_v2)
                    self.assertFalse((d_keep / "notes.conflict-3.txt").exists())

                    # Deleting old v1 (leaving a gap at notes.conflict.txt) and re-syncing unchanged v2
                    # still finds and reuses notes.conflict-2.txt without re-downloading or creating a duplicate v2
                    (d_keep / "notes.conflict.txt").unlink()
                    hits_before_gap_reuse = len(dl_hits)
                    res_keep_gap_reuse = run_adapter(
                        d_keep, s_keep, conflict_policy="keep_both", guard=cloud.TransferIoGuard(), part_factory=part_factory
                    )
                    self.assertTrue(res_keep_gap_reuse["completed"])
                    self.assertNotIn("conflictCount", res_keep_gap_reuse)
                    self.assertEqual(len(dl_hits), hits_before_gap_reuse)
                    self.assertEqual((d_keep / "notes.txt").read_bytes(), local_edited)
                    self.assertFalse((d_keep / "notes.conflict.txt").exists())
                    self.assertEqual((d_keep / "notes.conflict-2.txt").read_bytes(), cloud_bytes_v2)
                    self.assertFalse((d_keep / "notes.conflict-3.txt").exists())

                    active_cloud["bytes"] = cloud_bytes_v1
                    active_cloud["sha1"] = cloud_sha1_v1

                    # 2. skip leaves local file untouched, removes stale .part, and does not download
                    d_skip, s_skip = root / "skip_nas", root / "skip_state"
                    d_skip.mkdir(); s_skip.mkdir()
                    (d_skip / "notes.txt").write_bytes(local_edited)
                    skip_part_factory = lambda rel, dd=d_skip: dd / f".{hashlib.sha1(rel.encode()).hexdigest()[:12]}.part"
                    stale_notes_part = skip_part_factory("notes.txt")
                    stale_notes_part.write_bytes(b"unneeded-partial")
                    hits_before_skip = len(dl_hits)
                    res_skip = run_adapter(
                        d_skip, s_skip, conflict_policy="skip", guard=cloud.TransferIoGuard(), part_factory=skip_part_factory
                    )
                    self.assertTrue(res_skip["completed"])
                    self.assertEqual(res_skip.get("skippedCount"), 1)
                    self.assertEqual(len(dl_hits), hits_before_skip)
                    self.assertEqual((d_skip / "notes.txt").read_bytes(), local_edited)
                    self.assertFalse(stale_notes_part.exists())

                    # 3. overwrite atomically replaces local file after integrity verification
                    d_ov, s_ov = root / "ov_nas", root / "ov_state"
                    d_ov.mkdir(); s_ov.mkdir()
                    (d_ov / "notes.txt").write_bytes(local_edited)
                    ov_part_factory = lambda rel, dd=d_ov: dd / f".{hashlib.sha1(rel.encode()).hexdigest()[:12]}.part"
                    res_ov = run_adapter(
                        d_ov, s_ov, conflict_policy="overwrite", guard=cloud.TransferIoGuard(), part_factory=ov_part_factory
                    )
                    self.assertTrue(res_ov["completed"])
                    self.assertNotIn("conflictCount", res_ov)
                    self.assertEqual((d_ov / "notes.txt").read_bytes(), cloud_bytes_v1)
                    self.assertFalse((d_ov / "notes.conflict.txt").exists())
                    self.assertEqual(list(d_ov.glob("*.part")), [])
        finally:
            srv.shutdown()
            srv.server_close()
            srv_thread.join(timeout=3)

    def test_conflict_copy_fallback_handles_short_writes_and_preserves_part_on_failure(self):
        import errno

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dest = root / "notes.txt"
            dest.write_bytes(b"local-content")
            payload = b"abcdefghijklmnopqrstuvwxyz0123456789-conflict-payload"
            digest = hashlib.sha1(payload).hexdigest()
            guard = cloud.TransferIoGuard()
            real_os_write = os.write

            # 1. Hardlink unsupported + normal POSIX short writes completes full copy and removes .part
            part_short = root / ".short.part"
            part_short.write_bytes(payload)
            write_calls = 0

            def short_write(fd: int, data) -> int:
                nonlocal write_calls
                write_calls += 1
                chunk = bytes(data)[:5]
                return real_os_write(fd, chunk)

            with (
                patch.object(cloud.os, "link", side_effect=OSError(errno.EOPNOTSUPP, "hardlink unsupported")),
                patch.object(cloud.os, "write", side_effect=short_write),
            ):
                self.assertTrue(
                    guard.verify_and_commit_part(
                        part_short,
                        dest,
                        expected_size=len(payload),
                        expected_sha1_lower=digest,
                        conflict_policy="keep_both",
                    )
                )
            self.assertGreater(write_calls, 1)
            self.assertEqual(guard.last_commit_result, ("conflict_kept_both", root / "notes.conflict.txt"))
            self.assertEqual((root / "notes.conflict.txt").read_bytes(), payload)
            self.assertFalse(part_short.exists())

            # 2. Publish-time reuse (even when caller has no pre-listing SHA-1) claims existing matching copy
            part_same = root / ".same.part"
            part_same.write_bytes(payload)
            self.assertTrue(
                guard.verify_and_commit_part(
                    part_same,
                    dest,
                    expected_size=len(payload),
                    expected_sha1_lower="",
                    conflict_policy="keep_both",
                )
            )
            self.assertEqual(guard.last_commit_result, ("unchanged", root / "notes.conflict.txt"))
            self.assertFalse(part_same.exists())
            self.assertFalse((root / "notes.conflict-2.txt").exists())

            # 3. Zero-byte write / write failure cleans up incomplete candidate and preserves verified .part
            payload_v2 = b"new-cloud-payload-for-failure-test"
            digest_v2 = hashlib.sha1(payload_v2).hexdigest()
            part_fail = root / ".fail.part"
            part_fail.write_bytes(payload_v2)

            def zero_after_first(fd: int, data) -> int:
                if len(data) == len(payload_v2):
                    return real_os_write(fd, bytes(data)[:4])
                return 0

            with (
                patch.object(cloud.os, "link", side_effect=OSError(errno.EOPNOTSUPP, "hardlink unsupported")),
                patch.object(cloud.os, "write", side_effect=zero_after_first),
                self.assertRaises(OSError),
            ):
                guard.verify_and_commit_part(
                    part_fail,
                    dest,
                    expected_size=len(payload_v2),
                    expected_sha1_lower=digest_v2,
                    conflict_policy="keep_both",
                )
            self.assertTrue(part_fail.exists())
            self.assertEqual(part_fail.read_bytes(), payload_v2)
            self.assertFalse((root / "notes.conflict-2.txt").exists())

            # 4. Length mismatch cleans up incomplete candidate and preserves verified .part
            real_fstat = os.fstat
            part_fd_ino = part_fail.stat().st_ino

            def truncated_fstat(fd: int):
                st = real_fstat(fd)
                if st.st_ino != part_fd_ino and st.st_size == len(payload_v2):
                    return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, len(payload_v2) - 1, st.st_atime, st.st_mtime, st.st_ctime))
                return st

            with (
                patch.object(cloud.os, "link", side_effect=OSError(errno.EOPNOTSUPP, "hardlink unsupported")),
                patch.object(cloud.os, "fstat", side_effect=truncated_fstat),
                self.assertRaises(OSError),
            ):
                guard.verify_and_commit_part(
                    part_fail,
                    dest,
                    expected_size=len(payload_v2),
                    expected_sha1_lower=digest_v2,
                    conflict_policy="keep_both",
                )
            self.assertTrue(part_fail.exists())
            self.assertEqual(part_fail.read_bytes(), payload_v2)
            self.assertFalse((root / "notes.conflict-2.txt").exists())

            # 5. All-digit 8-hex fallback suffixes (e.g. -12345678) are reused just like -a2345678 / -01234567
            for hex_suffix in ("a2345678", "01234567", "12345678"):
                case_dir = root / f"hex-{hex_suffix}"
                case_dir.mkdir()
                case_dest = case_dir / "notes.txt"
                case_dest.write_bytes(b"local-original")
                existing_hex_copy = case_dir / f"notes.conflict-{hex_suffix}.txt"
                existing_hex_copy.write_bytes(payload)
                part_hex = case_dir / ".hex.part"
                part_hex.write_bytes(payload)
                with part_hex.open("rb") as part_fp:
                    verified = cloud._verify_part(part_fp, len(payload), digest, lambda: True)
                    self.assertIsNotNone(verified)
                    result = cloud._publish_download(
                        part_fp,
                        part_hex,
                        case_dest,
                        verified,
                        None,
                        conflict_policy="keep_both",
                        verified_sha1_lower=digest,
                    )
                self.assertEqual(result, ("unchanged", existing_hex_copy))
                self.assertFalse((case_dir / "notes.conflict.txt").exists())
                self.assertFalse(part_hex.exists())
                self.assertEqual(case_dest.read_bytes(), b"local-original")
            self.assertIsNone(
                cloud._conflict_candidate_sort_key("notes.conflict-1000.txt", stem="notes", suffix=".txt")
            )

    def test_backend_job_orphan_partial_unrecords_partial_artifacts_and_reports_conflict_count(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pool = root / "pool0"
            dl_dir = pool / "u10001" / "data" / "Downloads"
            dl_dir.mkdir(parents=True)
            (dl_dir / "notes.txt").write_bytes(b"local-version")
            gateway = StubCloudGateway()
            backend = cloud.CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "state",
                pool_mount=pool,
                owner_id="u10001",
                gateway=gateway,
                start_workers=False,
            )
            try:
                _connect_stub(backend, gateway, account_id="acct-orphan")
                task = backend.create_task(
                    name="OrphanAndConflict",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/Downloads",
                    cloud_path="/CloudDocs",
                    schedule="manual",
                )
                tid = task["id"]
                self.assertEqual(task["conflictPolicy"], "keep_both")

                recorded_partials_after_discard: list[list[str]] = []

                def execute(**kw):
                    self.assertEqual(kw["conflict_policy"], "keep_both")
                    guard = kw["io_guard"]
                    part_factory = kw["partial_file_factory"]
                    stale_part = part_factory("deleted.bin")
                    stale_part.write_bytes(b"stale")
                    self.assertTrue(guard.discard_partial_file(stale_part))
                    self.assertFalse(stale_part.exists())
                    acct = backend._state["accounts"]["acct-orphan"]
                    t_rec = next(t for t in acct["tasks"] if t["id"] == tid)
                    recorded_partials_after_discard.append(list(t_rec.get("partialArtifacts") or []))
                    kw["progress_callback"](100, 12, True)
                    return {"completed": True, "transferredBytes": 12, "conflictCount": 1}

                gateway.execute_resumable_sync = execute
                backend.mutate_task(task_id=tid, action="run_now")
                backend._execute_transfer_job(*backend._job_queue.pop(0))

                self.assertEqual(recorded_partials_after_discard, [[]])
                updated = backend.get_status()["tasks"][0]
                self.assertEqual(updated["status"], "completed")
                self.assertIn("已保留冲突副本 1 个", updated["lastRunText"])
            finally:
                backend.close()

    @unittest.skipUnless(os.name == "posix", "POSIX symlink semantics")
    def test_conflict_policy_and_orphan_cleanup_never_follow_symlinks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            outside = root / "outside.txt"
            outside.write_bytes(b"sensitive-outside-target")

            # 1. Pruned .part symlink is rejected without unlinking or touching target.
            part_link = root / ".stale.part"
            part_link.symlink_to(outside)
            with self.assertRaises(SecurityBoundaryError) as ctx_unlink:
                cloud._safe_unlink_regular_file(part_link)
            self.assertEqual(ctx_unlink.exception.code, "SYMLINK_FORBIDDEN")
            self.assertTrue(part_link.is_symlink())
            self.assertEqual(outside.read_bytes(), b"sensitive-outside-target")

            # 2. Destination symlink is rejected under all conflict policies.
            dest_link = root / "notes.txt"
            dest_link.symlink_to(outside)
            part_file = root / "notes.part"
            part_file.write_bytes(b"cloud-data")
            digest = hashlib.sha1(b"cloud-data").hexdigest()
            guard = cloud.TransferIoGuard()
            for policy in ("keep_both", "skip", "overwrite"):
                with self.assertRaises(SecurityBoundaryError) as ctx_dest:
                    guard.verify_and_commit_part(
                        part_file,
                        dest_link,
                        expected_size=len(b"cloud-data"),
                        expected_sha1_lower=digest,
                        conflict_policy=policy,
                    )
                self.assertEqual(ctx_dest.exception.code, "SYMLINK_FORBIDDEN")
                self.assertEqual(outside.read_bytes(), b"sensitive-outside-target")

            # 3. Conflict candidate symlink is never followed or overwritten; next candidate is used.
            dest_link.unlink()
            real_dest = root / "notes.txt"
            real_dest.write_bytes(b"local-data")
            conflict_link = root / "notes.conflict.txt"
            conflict_link.symlink_to(outside)
            self.assertTrue(
                guard.verify_and_commit_part(
                    part_file,
                    real_dest,
                    expected_size=len(b"cloud-data"),
                    expected_sha1_lower=digest,
                    conflict_policy="keep_both",
                )
            )
            self.assertEqual(outside.read_bytes(), b"sensitive-outside-target")
            self.assertTrue(conflict_link.is_symlink())
            self.assertEqual(real_dest.read_bytes(), b"local-data")
            self.assertEqual((root / "notes.conflict-2.txt").read_bytes(), b"cloud-data")
