"""CloudSync bidirectional size-filter and one-sided deletion asymmetry tests."""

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


from xmhub_115sync.adapter import Open115TransferAdapter
from xmhub_aliyundrivesync.adapter import AliyunDriveOpenTransferAdapter


class CloudSyncBidirectionalFiltersTest(unittest.TestCase):
    def test_bidirectional_size_filtered_files_not_overwritten_in_either_direction(self) -> None:
        """Bidirectional sync must never treat a size-filtered file on either side as absent or overwrite it."""
        local_big = b"LOCAL-24-BYTES-CONTENT!!"  # 24 B (> 10 B limit)
        remote_small = b"SMALL"  # 5 B (<= 10 B limit)
        local_small = b"TINY!"  # 5 B (<= 10 B limit)
        remote_big = b"REMOTE-24-BYTES-CONTENT!"  # 24 B (> 10 B limit)
        self.assertEqual(len(local_big), 24)
        self.assertEqual(len(remote_small), 5)
        self.assertEqual(len(local_small), 5)
        self.assertEqual(len(remote_big), 24)

        orig_report_base = {
            "size": 6,
            "sha1": hashlib.sha1(b"BASE-1").hexdigest().upper(),
            "localMtimeNs": 1000,
            "remoteId": "rem-report-base",
            "remoteUpdatedAt": 1700000000,
        }
        orig_remote_big_base = {
            "size": 6,
            "sha1": hashlib.sha1(b"BASE-2").hexdigest().upper(),
            "localMtimeNs": 1000,
            "remoteId": "rem-big-base",
            "remoteUpdatedAt": 1700000000,
        }

        for provider_id in ("115sync", "aliyundrivesync"):
            with self.subTest(provider=provider_id), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                nas_dir = root / "nas"
                nas_dir.mkdir()
                (nas_dir / "report.txt").write_bytes(local_big)
                (nas_dir / "remote_big.txt").write_bytes(local_small)
                (nas_dir / "new_local_big.txt").write_bytes(local_big)

                baseline_store: dict[str, dict[str, Any]] = {
                    "report.txt": dict(orig_report_base),
                    "remote_big.txt": dict(orig_remote_big_base),
                }
                events: list[dict[str, Any]] = []
                upload_calls: list[set[str] | None] = []
                download_calls: list[set[str] | None] = []

                class _FilteredMemGuard(TransferIoGuard):
                    def read_baseline_ledger(self, **kwargs: Any) -> dict[str, dict[str, Any]]:
                        return copy.deepcopy(baseline_store)

                    def save_baseline_ledger(self, files_map: dict[str, dict[str, Any]], **kwargs: Any) -> bool:
                        baseline_store.clear()
                        baseline_store.update(copy.deepcopy(files_map))
                        return True

                    def record_transfer_event(self, **kwargs: Any) -> None:
                        events.append(dict(kwargs))

                if provider_id == "115sync":
                    adapter: Any = Open115TransferAdapter(
                        api_base="http://127.0.0.1:1",
                        timeout_sec=1.0,
                        part_bytes=1024,
                        map_http_error=lambda *a, **kw: CloudProviderError("network_error", "offline"),
                    )
                    adapter._resolve_folder_cid = lambda access_token, cloud_path, ensure_create=False: "cid-root"
                    adapter._list_children = lambda access_token, cid: [
                        {
                            "fn": "report.txt",
                            "fc": "1",
                            "fid": "fid-report",
                            "pc": "pc-report",
                            "fs": len(remote_small),
                            "sha1": hashlib.sha1(remote_small).hexdigest(),
                            "te": 1700000100,
                        },
                        {
                            "fn": "remote_big.txt",
                            "fc": "1",
                            "fid": "fid-remote-big",
                            "pc": "pc-remote-big",
                            "fs": len(remote_big),
                            "sha1": hashlib.sha1(remote_big).hexdigest(),
                            "te": 1700000100,
                        },
                        {
                            "fn": "new_local_big.txt",
                            "fc": "1",
                            "fid": "fid-new-big",
                            "pc": "pc-new-big",
                            "fs": len(remote_small),
                            "sha1": hashlib.sha1(remote_small).hexdigest(),
                            "te": 1700000100,
                        },
                    ]
                else:
                    adapter = AliyunDriveOpenTransferAdapter(
                        api_base="http://127.0.0.1:1",
                        timeout_sec=1.0,
                        part_bytes=1024,
                        map_http_error=lambda *a, **kw: CloudProviderError("network_error", "offline"),
                    )
                    adapter.get_default_drive_id = lambda access_token: "drv-1"
                    adapter._resolve_folder_id = lambda access_token, drive_id, cloud_path, ensure_create=False: "fld-root"
                    adapter._post_alipan = lambda path, access_token, payload, required_keys=(): {
                        "items": [
                            {
                                "name": "report.txt",
                                "type": "file",
                                "file_id": "ali-report",
                                "size": len(remote_small),
                                "content_hash_name": "sha1",
                                "content_hash": hashlib.sha1(remote_small).hexdigest(),
                                "updated_at": "2026-01-01T00:00:00Z",
                            },
                            {
                                "name": "remote_big.txt",
                                "type": "file",
                                "file_id": "ali-remote-big",
                                "size": len(remote_big),
                                "content_hash_name": "sha1",
                                "content_hash": hashlib.sha1(remote_big).hexdigest(),
                                "updated_at": "2026-01-01T00:00:00Z",
                            },
                            {
                                "name": "new_local_big.txt",
                                "type": "file",
                                "file_id": "ali-new-big",
                                "size": len(remote_small),
                                "content_hash_name": "sha1",
                                "content_hash": hashlib.sha1(remote_small).hexdigest(),
                                "updated_at": "2026-01-01T00:00:00Z",
                            },
                        ],
                        "next_marker": "",
                    }

                def _fail_upload(**kw: Any) -> dict[str, Any]:
                    upload_calls.append(kw.get("only_rel_paths"))
                    raise AssertionError(f"Unexpected upload for filtered paths: {kw.get('only_rel_paths')}")

                def _fail_download(**kw: Any) -> dict[str, Any]:
                    download_calls.append(kw.get("only_rel_paths"))
                    raise AssertionError(f"Unexpected download for filtered paths: {kw.get('only_rel_paths')}")

                adapter.execute_upload = _fail_upload
                adapter.execute_download = _fail_download

                res = cs_bidir._execute_bidirectional_sync(
                    adapter=adapter,
                    access_token="tok",
                    host_nas_dir=nas_dir,
                    cloud_path="/Sync",
                    resume_offset_bytes=0,
                    partial_file_factory=lambda name: root / name,
                    progress_callback=lambda pct, off, conf: True,
                    io_guard=_FilteredMemGuard(
                        filters={
                            "excludeGlobs": [],
                            "excludeExtensions": [],
                            "maxFileSizeBytes": 10,
                        }
                    ),
                )

                self.assertTrue(res.get("completed"))
                self.assertEqual(res.get("transferredBytes"), 0)
                self.assertEqual(upload_calls, [])
                self.assertEqual(download_calls, [])
                # Original local files and directory contents must be completely untouched (no overwrite, no conflict copy)
                self.assertEqual((nas_dir / "report.txt").read_bytes(), local_big)
                self.assertEqual((nas_dir / "remote_big.txt").read_bytes(), local_small)
                self.assertEqual((nas_dir / "new_local_big.txt").read_bytes(), local_big)
                self.assertEqual(
                    sorted(p.name for p in nas_dir.iterdir()),
                    ["new_local_big.txt", "remote_big.txt", "report.txt"],
                )
                # Prior baselines preserved verbatim; unfiltered-prior-absent path stays absent from baseline
                self.assertEqual(baseline_store, {
                    "report.txt": orig_report_base,
                    "remote_big.txt": orig_remote_big_base,
                })
                skipped_paths = {e["path"] for e in events if e["status"] == "skipped"}
                self.assertEqual(skipped_paths, {"report.txt", "remote_big.txt", "new_local_big.txt"})


    def test_bidirectional_one_sided_deletions_preserve_asymmetry_across_consecutive_rounds(self) -> None:
        """One-sided deletions must keep the surviving side, never auto-restore the deleted side across consecutive rounds (even after surviving-side edits), drop baseline when both sides are gone, and resume 3-way sync/conflict logic upon active user restore."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nas_dir = root / "nas"
            nas_dir.mkdir()
            now_ts = 1775990000

            (nas_dir / "local_del.txt").write_bytes(b"keep-on-remote")
            (nas_dir / "remote_del.txt").write_bytes(b"keep-on-local")
            (nas_dir / "local_del_conflict.txt").write_bytes(b"conflict-v1")
            (nas_dir / "both_del.txt").write_bytes(b"remove-both-v1")
            (nas_dir / "both_edit.txt").write_bytes(b"shared-v1")
            for name in ("local_del.txt", "remote_del.txt", "local_del_conflict.txt", "both_del.txt", "both_edit.txt"):
                os.utime(nas_dir / name, (now_ts, now_ts))

            remote_files: dict[str, dict[str, Any]] = {}
            baseline_store: dict[str, dict[str, Any]] = {}
            events: list[dict[str, Any]] = []
            upload_calls: list[set[str]] = []
            download_calls: list[set[str]] = []

            def _put_remote(rel: str, content: bytes, mtime_sec: int) -> None:
                remote_files[rel] = {
                    "relPosix": rel,
                    "content": content,
                    "size": len(content),
                    "sha1": hashlib.sha1(content).hexdigest().upper(),
                    "remoteId": f"rem-{rel}",
                    "mtimeSec": mtime_sec,
                }

            class _SyntheticBidirAdapter:
                def list_remote_snapshot(self, **_kw: Any) -> tuple[list[dict[str, Any]], set[str], str]:
                    entries = [
                        {
                            "relPosix": rel,
                            "size": item["size"],
                            "sha1": item["sha1"],
                            "remoteId": item["remoteId"],
                            "mtimeSec": item["mtimeSec"],
                        }
                        for rel, item in sorted(remote_files.items())
                    ]
                    return (entries, set(), "root")

                def execute_upload(self, **kw: Any) -> dict[str, Any]:
                    rels = set(kw.get("only_rel_paths") or set())
                    upload_calls.append(rels)
                    total = 0
                    for rel in sorted(rels):
                        data = (nas_dir / rel).read_bytes()
                        _put_remote(rel, data, now_ts + 200)
                        total += len(data)
                    return {"completed": True, "transferredBytes": total}

                def execute_download(self, **kw: Any) -> dict[str, Any]:
                    rels = set(kw.get("only_rel_paths") or set())
                    overrides = dict(kw.get("dest_rel_overrides") or {})
                    download_calls.append(rels)
                    total = 0
                    for rel in sorted(rels):
                        item = remote_files[rel]
                        dest_rel = overrides.get(rel, rel)
                        dest_path = nas_dir / dest_rel
                        dest_path.parent.mkdir(parents=True, exist_ok=True)
                        dest_path.write_bytes(item["content"])
                        total += len(item["content"])
                    return {"completed": True, "transferredBytes": total}

            guard = MemTransferIoGuard(
                baseline_store=baseline_store,
                events=events,
                conflict_policy="conflict_copy",
                wall_clock=lambda: float(now_ts + 300),
            )
            adapter = _SyntheticBidirAdapter()

            def _run_round() -> dict[str, Any]:
                upload_calls.clear()
                download_calls.clear()
                return cs_bidir._execute_bidirectional_sync(
                    adapter=adapter,  # type: ignore[arg-type]
                    access_token="tok",
                    host_nas_dir=nas_dir,
                    cloud_path="/Sync",
                    resume_offset_bytes=0,
                    partial_file_factory=lambda name: root / name,
                    progress_callback=lambda pct, off, conf: True,
                    io_guard=guard,
                )

            # Round 1: initial sync establishes shared baseline for all five files
            res1 = _run_round()
            self.assertTrue(res1.get("completed"))
            expected_all = {"local_del.txt", "remote_del.txt", "local_del_conflict.txt", "both_del.txt", "both_edit.txt"}
            self.assertEqual(set(remote_files.keys()), expected_all)
            self.assertEqual(set(baseline_store.keys()), expected_all)
            orig_local_del_base = copy.deepcopy(baseline_store["local_del.txt"])
            orig_remote_del_base = copy.deepcopy(baseline_store["remote_del.txt"])
            orig_local_del_conflict_base = copy.deepcopy(baseline_store["local_del_conflict.txt"])

            # Perform one-sided deletions on opposite sides
            (nas_dir / "local_del.txt").unlink()
            (nas_dir / "local_del_conflict.txt").unlink()
            del remote_files["remote_del.txt"]
            del remote_files["both_del.txt"]

            # Round 2 & Round 3: consecutive normal syncs must preserve asymmetry on both sides
            for round_idx in (2, 3):
                with self.subTest(round=round_idx):
                    res = _run_round()
                    self.assertTrue(res.get("completed"))
                    self.assertEqual(res.get("transferredBytes"), 0)
                    self.assertEqual(upload_calls, [])
                    self.assertEqual(download_calls, [])
                    # Local deletion: remote kept, local NOT auto-restored
                    self.assertFalse((nas_dir / "local_del.txt").exists())
                    self.assertIn("local_del.txt", remote_files)
                    self.assertEqual(remote_files["local_del.txt"]["content"], b"keep-on-remote")
                    self.assertFalse((nas_dir / "local_del_conflict.txt").exists())
                    self.assertEqual(remote_files["local_del_conflict.txt"]["content"], b"conflict-v1")
                    # Remote deletion: local kept, remote NOT auto-restored
                    self.assertTrue((nas_dir / "remote_del.txt").exists())
                    self.assertEqual((nas_dir / "remote_del.txt").read_bytes(), b"keep-on-local")
                    self.assertNotIn("remote_del.txt", remote_files)
                    self.assertTrue((nas_dir / "both_del.txt").exists())
                    self.assertNotIn("both_del.txt", remote_files)
                    # Original baseline entries retained across consecutive rounds
                    self.assertEqual(baseline_store["local_del.txt"], orig_local_del_base)
                    self.assertEqual(baseline_store["remote_del.txt"], orig_remote_del_base)
                    self.assertEqual(baseline_store["local_del_conflict.txt"], orig_local_del_conflict_base)
                    self.assertIn("both_del.txt", baseline_store)

            # Edit surviving sides on BOTH directions after deletion; also delete remaining local copy of both_del.txt
            _put_remote("local_del.txt", b"keep-on-remote-edited-v2", now_ts + 100)
            _put_remote("local_del_conflict.txt", b"conflict-remote-edited-v2", now_ts + 100)
            (nas_dir / "remote_del.txt").write_bytes(b"keep-on-local-edited-v2")
            os.utime(nas_dir / "remote_del.txt", (now_ts + 100, now_ts + 100))
            (nas_dir / "both_del.txt").unlink()

            # Round 4 & Round 5: surviving-side edits must NOT recreate deleted sides in either direction
            for round_idx in (4, 5):
                with self.subTest(round=round_idx):
                    res = _run_round()
                    self.assertTrue(res.get("completed"))
                    self.assertEqual(res.get("transferredBytes"), 0)
                    self.assertEqual(upload_calls, [])
                    self.assertEqual(download_calls, [])
                    # Local-deleted paths stay absent locally; surviving remote edits & original baselines kept
                    self.assertFalse((nas_dir / "local_del.txt").exists())
                    self.assertEqual(remote_files["local_del.txt"]["content"], b"keep-on-remote-edited-v2")
                    self.assertEqual(baseline_store["local_del.txt"], orig_local_del_base)
                    self.assertFalse((nas_dir / "local_del_conflict.txt").exists())
                    self.assertEqual(remote_files["local_del_conflict.txt"]["content"], b"conflict-remote-edited-v2")
                    self.assertEqual(baseline_store["local_del_conflict.txt"], orig_local_del_conflict_base)
                    # Remote-deleted path stays absent remotely; surviving local edit & original baseline kept
                    self.assertTrue((nas_dir / "remote_del.txt").exists())
                    self.assertEqual((nas_dir / "remote_del.txt").read_bytes(), b"keep-on-local-edited-v2")
                    self.assertNotIn("remote_del.txt", remote_files)
                    self.assertEqual(baseline_store["remote_del.txt"], orig_remote_del_base)
                    # Both-sides-absent path is naturally removed from baseline
                    self.assertNotIn("both_del.txt", baseline_store)

            # Round 6: active user restore/recreation resumes 3-way comparison & conflict logic
            # 1) User copies surviving remote edit back to local -> converges cleanly without transfer
            (nas_dir / "local_del.txt").write_bytes(b"keep-on-remote-edited-v2")
            # 2) User restores original baseline content on remote while local has surviving edit -> 3-way uploads local edit
            _put_remote("remote_del.txt", b"keep-on-local", now_ts + 50)
            # 3) User recreates local with different new content while remote also edited -> 3-way conflict copy
            (nas_dir / "local_del_conflict.txt").write_bytes(b"conflict-local-recreated-v2")
            os.utime(nas_dir / "local_del_conflict.txt", (now_ts + 150, now_ts + 150))
            # 4) User creates a brand-new file at previously both-deleted path -> treated as new addition and uploaded
            (nas_dir / "both_del.txt").write_bytes(b"brand-new-after-both-deleted")
            os.utime(nas_dir / "both_del.txt", (now_ts + 150, now_ts + 150))
            # 5) Normal two-sided concurrent edit on both_edit.txt -> conflict copy preserved
            (nas_dir / "both_edit.txt").write_bytes(b"both-local-v2")
            os.utime(nas_dir / "both_edit.txt", (now_ts + 120, now_ts + 120))
            _put_remote("both_edit.txt", b"both-remote-v2", now_ts + 30)

            res6 = _run_round()
            self.assertTrue(res6.get("completed"))
            # 1) Identical active restore converges cleanly with no transfer and updated baseline
            self.assertEqual((nas_dir / "local_del.txt").read_bytes(), b"keep-on-remote-edited-v2")
            self.assertEqual(remote_files["local_del.txt"]["content"], b"keep-on-remote-edited-v2")
            self.assertEqual(
                baseline_store["local_del.txt"]["sha1"],
                hashlib.sha1(b"keep-on-remote-edited-v2").hexdigest().upper(),
            )
            for rel_set in upload_calls + download_calls:
                self.assertNotIn("local_del.txt", rel_set)
            # 2) Restoring original baseline on remote resumes 3-way diff -> local surviving edit propagates to remote
            self.assertEqual((nas_dir / "remote_del.txt").read_bytes(), b"keep-on-local-edited-v2")
            self.assertEqual(remote_files["remote_del.txt"]["content"], b"keep-on-local-edited-v2")
            self.assertEqual(
                baseline_store["remote_del.txt"]["sha1"],
                hashlib.sha1(b"keep-on-local-edited-v2").hexdigest().upper(),
            )
            # 3) Recreating local with divergent content triggers 3-way conflict copy preservation
            self.assertEqual((nas_dir / "local_del_conflict.txt").read_bytes(), b"conflict-local-recreated-v2")
            self.assertEqual(remote_files["local_del_conflict.txt"]["content"], b"conflict-local-recreated-v2")
            restored_conflicts = list(nas_dir.glob("local_del_conflict.conflict-*-remote.txt"))
            self.assertEqual(len(restored_conflicts), 1)
            self.assertEqual(restored_conflicts[0].read_bytes(), b"conflict-remote-edited-v2")
            self.assertIn(restored_conflicts[0].name, remote_files)
            self.assertTrue(any(e["path"] == "local_del_conflict.txt" and e["status"] == "conflicted" for e in events))
            # 4) Brand-new file after both-sides deletion syncs cleanly as new addition
            self.assertEqual(remote_files["both_del.txt"]["content"], b"brand-new-after-both-deleted")
            self.assertEqual(
                baseline_store["both_del.txt"]["sha1"],
                hashlib.sha1(b"brand-new-after-both-deleted").hexdigest().upper(),
            )
            # 5) Two-sided concurrent edit still preserves both versions via conflict copy
            self.assertEqual((nas_dir / "both_edit.txt").read_bytes(), b"both-local-v2")
            self.assertEqual(remote_files["both_edit.txt"]["content"], b"both-local-v2")
            conflict_copies = list(nas_dir.glob("both_edit.conflict-*-remote.txt"))
            self.assertEqual(len(conflict_copies), 1)
            self.assertEqual(conflict_copies[0].read_bytes(), b"both-remote-v2")
            self.assertIn(conflict_copies[0].name, remote_files)
            self.assertEqual(remote_files[conflict_copies[0].name]["content"], b"both-remote-v2")
            self.assertTrue(any(e["path"] == "both_edit.txt" and e["status"] == "conflicted" for e in events))


if __name__ == "__main__":
    unittest.main()
