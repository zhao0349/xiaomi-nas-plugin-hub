"""Offline ordinary cloud sync lifecycle regressions, with synthetic folders and metadata."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hub.security import SecurityBoundaryError
from hub.services import cloudsync_service as cloud
from tests.test_cloudsync_backend import StubCloudGateway, _connect_stub


class CloudSyncTransferIntegrityTest(unittest.TestCase):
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
