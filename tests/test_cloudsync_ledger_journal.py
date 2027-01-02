"""CloudSync sharded transfer ledger and incremental journal crash-safety tests."""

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


class CloudSyncLedgerJournalTest(unittest.TestCase):
    def test_sharded_transfer_ledger_over_1mib_and_size_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            led_dir = root / "direct-ledger"; led_dir.mkdir()
            fac = lambda k: led_dir / f"task-lg-{k}.upload-session.json"
            guard = TransferIoGuard()
            sha1_p = hashlib.sha1(b"photo").hexdigest().upper()
            photos = {f"DCIM/2026-11/Album_{i // 100:03d}/IMG_20261113_{i:06d}_{'X' * 120}.JPG": {"size": 4096, "sha1": sha1_p} for i in range(5500)}
            self.assertTrue(guard.save_transfer_ledger({"direction": "upload", "completedFiles": photos, "partialFiles": []}, upload_state_factory=fac))
            self.assertGreater(sum(p.stat().st_size for p in led_dir.glob("*.upload-session.json")), 1_200_000)
            self.assertEqual(guard.read_transfer_ledger(upload_state_factory=fac)["completedFiles"], photos)

            small_dir = root / "small-cap"; small_dir.mkdir()
            sg = TransferIoGuard(max_state_bytes=16384)
            sf = lambda k: small_dir / f"{k}.json"
            valid_sm = {f"A/I_{i:04d}.JPG": {"size": 128, "sha1": sha1_p} for i in range(30)}
            self.assertTrue(sg.save_transfer_ledger({"direction": "upload", "completedFiles": valid_sm}, upload_state_factory=sf))
            with self.assertRaises(SecurityBoundaryError) as ctx_fl:
                sg.save_transfer_ledger({"direction": "upload", "completedFiles": photos}, upload_state_factory=sf)
            self.assertEqual((ctx_fl.exception.code, sg.read_transfer_ledger(upload_state_factory=sf)["completedFiles"]), ("FILE_TOO_LARGE", valid_sm))

            with self.subTest("committed_manifest_migrates_legacy_sha1_scope_on_save"):
                man_dir = root / "manifest-mig"
                man_dir.mkdir()
                mf = lambda k: man_dir / f"{k}.json"
                c_path, r_id = "/Legacy/Album", "115:9988"
                legacy_scope = hashlib.sha1(c_path.encode("utf-8")).hexdigest()[:16]
                new_scope = hashlib.sha256(c_path.encode("utf-8")).hexdigest()[:16]
                cm_dir = man_dir / ".committed_manifests"
                cm_dir.mkdir(parents=True)
                legacy_files = {"01.jpg": {"size": 10, "sha1": sha1_p}}
                shard_idx = cs_policy._ledger_shard_index("01.jpg")
                (cm_dir / f"{legacy_scope}-s{shard_idx:02x}.manifest.json").write_text(
                    json.dumps({"completedFiles": legacy_files}), encoding="utf-8"
                )
                (cm_dir / f"{legacy_scope}-header.manifest.json").write_text(
                    json.dumps({"version": 2, "cloudPath": c_path, "targetRootId": r_id, "shards": [shard_idx]}),
                    encoding="utf-8",
                )
                self.assertEqual(guard.read_committed_upload_manifest(cloud_path=c_path, target_root_id=r_id, upload_state_factory=mf), legacy_files)
                updated_files = {**legacy_files, "02.jpg": {"size": 20, "sha1": sha1_p}}
                self.assertTrue(guard.save_committed_upload_manifest(updated_files, cloud_path=c_path, target_root_id=r_id, upload_state_factory=mf))
                self.assertEqual(guard.read_committed_upload_manifest(cloud_path=c_path, target_root_id=r_id, upload_state_factory=mf), updated_files)
                self.assertTrue((cm_dir / f"{new_scope}-header.manifest.json").is_file())
                self.assertFalse((cm_dir / f"{legacy_scope}-header.manifest.json").exists())
                self.assertFalse((cm_dir / f"{legacy_scope}-s{shard_idx:02x}.manifest.json").exists())


    def test_large_over_1mib_sharded_migration_and_sha1_resume_revalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            sub1, sub2 = "Autumn_Archive_Series", "FullFrame_RAW_Seq"
            album = pool_mount / "u10001" / "data" / "LargeAlbum" / sub1 / sub2
            album.mkdir(parents=True)
            pay = b"RAW-PHOTO-16BYTE"; pay_sha1 = hashlib.sha1(pay).hexdigest().upper()
            long_drv, long_fld = "drv-" + "D" * 180, "fld-" + "P" * 180
            n_files = 2300
            pre_map: dict[str, dict[str, Any]] = {}
            remote_items: list[dict[str, Any]] = []
            for idx in range(n_files):
                fn = f"Pano_{idx:05d}_{'M' * 40}.ARW"
                (album / fn).write_bytes(pay)
                pre_map[f"{sub1}/{sub2}/{fn}"] = {"size": len(pay), "sha1": pay_sha1, "driveId": long_drv, "parentDirId": long_fld}
                remote_items.append({"file_id": f"pf-{idx}", "parent_file_id": long_fld, "name": fn, "type": "file", "size": len(pay), "content_hash_name": "sha1", "content_hash": pay_sha1.lower()})
            tail_pay, head_pay = b"TAIL-IMG", b"HEAD-IMG"
            (album / "zzz-tail.arw").write_bytes(tail_pay)

            up_names, up_blobs, up_bufs, up_n, up_p = [], {}, {}, {}, {}
            lg_by_p: dict[str, list[dict[str, Any]]] = {long_fld: remote_items}
            tail_ent, tail_rel, block_tail, seq, srv_u = threading.Event(), threading.Event(), [True], [0], [""]
            dl_f1, dl_f2, fail_dl2 = b"GOOD_001", b"GOOD_002", [True]
            dl_s1, dl_s2 = hashlib.sha1(dl_f1).hexdigest(), hashlib.sha1(dl_f2).hexdigest()

            class LedgerAndResumeHandler(BaseHTTPRequestHandler):
                def log_message(self, *_a: Any) -> None:
                    return

                def do_PUT(self) -> None:
                    chunk = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                    _, _, _, uid, ps = urllib.parse.urlsplit(self.path).path.split("/", 4)
                    up_bufs.setdefault(uid, {})[int(ps)] = chunk
                    self.send_response(200); self.send_header("Content-Length", "0"); self.end_headers()

                def do_GET(self) -> None:
                    if self.path == "/oauth/qrcode/lg-s/status":
                        _send_json_resp(self, 200, {"status": "LoginSuccess", "authCode": "lg-c"})
                    elif self.path.startswith("/open/ufile/files"):
                        _send_json_resp(self, 200, {"state": True, "code": 0, "count": 2, "data": [{"fid": "115-f1", "fn": "a.bin", "fc": "1", "fs": 8, "pc": "pc1", "sha1": dl_s1.upper()}, {"fid": "115-f2", "fn": "b.bin", "fc": "1", "fs": 8, "pc": "pc2", "sha1": dl_s2.upper()}]})
                    elif self.path in ("/cdn/f1", "/cdn/f2"):
                        if self.path == "/cdn/f2" and fail_dl2[0]:
                            self.send_response(503); self.send_header("Content-Length", "0"); self.end_headers(); return
                        p_bytes = dl_f1 if self.path == "/cdn/f1" else dl_f2
                        self.send_response(200); self.send_header("Content-Length", str(len(p_bytes))); self.end_headers(); self.wfile.write(p_bytes)
                    else:
                        _send_json_resp(self, 404, {})

                def do_POST(self) -> None:
                    raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8")
                    if self.path == "/open/folder/get_info":
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {"file_id": "cid-dl"}}); return
                    if self.path == "/open/ufile/downurl":
                        p1 = "pc1" in raw; fid = "115-f1" if p1 else "115-f2"; sh = dl_s1 if p1 else dl_s2
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {fid: {"url": {"url": f"{srv_u[0]}/cdn/{'f1' if p1 else 'f2'}"}, "sha1": sh}}}); return
                    body = json.loads(raw or "{}")
                    if self.path == "/oauth/authorize/qrcode":
                        _send_json_resp(self, 200, {"sid": "lg-s", "qrCodeUrl": "https://openapi.alipan.com/qr/lg", "expires_in": 300})
                    elif self.path == "/oauth/access_token":
                        _send_json_resp(self, 200, {"access_token": "lg-tok", "refresh_token": "lg-ref", "expires_in": 7200})
                    elif self.path == "/adrive/v1.0/user/getDriveInfo":
                        _send_json_resp(self, 200, {"user_id": "lg-owner", "nick_name": "LG", "default_drive_id": long_drv})
                    elif self.path == "/adrive/v1.0/openFile/get_by_path":
                        _send_json_resp(self, 200, {"file_id": "ali-dir", "type": "folder"})
                    elif self.path == "/adrive/v1.0/openFile/list":
                        pid = str(body.get("parent_file_id") or "")
                        if pid in ("ali-dir", "root"):
                            _send_json_resp(self, 200, {"items": [{"file_id": "af1", "name": "a.bin", "type": "file", "size": 8, "content_hash_name": "sha1", "content_hash": dl_s1.upper()}, {"file_id": "af2", "name": "b.bin", "type": "file", "size": 8, "content_hash_name": "sha1", "content_hash": dl_s2.upper()}], "next_marker": ""})
                        else:
                            items = lg_by_p.get(pid, []); off = int(body.get("marker") or "0"); lim = int(body.get("limit") or 200)
                            _send_json_resp(self, 200, {"items": items[off : off + lim], "next_marker": str(off + lim) if off + lim < len(items) else ""})
                    elif self.path == "/adrive/v1.0/openFile/getDownloadUrl":
                        _send_json_resp(self, 200, {"url": f"{srv_u[0]}/cdn/{'f1' if body.get('file_id') == 'af1' else 'f2'}"})
                    elif self.path == "/adrive/v1.0/openFile/create":
                        if body.get("type") == "folder":
                            _send_json_resp(self, 200, {"file_id": f"fld-{body.get('name')}" if body.get("name") != sub2 else long_fld, "type": "folder"}); return
                        fn = str(body.get("name") or "")
                        if fn == "zzz-tail.arw" and block_tail[0]:
                            block_tail[0] = False; tail_ent.set(); tail_rel.wait(timeout=5.0)
                        seq[0] += 1; fid, uid = f"f-{seq[0]}", f"u-{seq[0]}"
                        up_n[uid], up_p[uid] = fn, str(body.get("parent_file_id") or "")
                        _send_json_resp(self, 200, {"file_id": fid, "upload_id": uid, "rapid_upload": False, "part_info_list": [{"part_number": p["part_number"], "upload_url": f"{srv_u[0]}/oss-lg/up/{uid}/{p['part_number']}"} for p in body.get("part_info_list", [])]})
                    elif self.path == "/adrive/v1.0/openFile/complete":
                        uid = str(body.get("upload_id") or ""); fn = up_n[uid]
                        blob = b"".join(v for _, v in sorted(up_bufs[uid].items()))
                        up_names.append(fn); up_blobs[fn] = blob
                        lg_by_p.setdefault(up_p[uid], []).append({"file_id": str(body["file_id"]), "parent_file_id": up_p[uid], "name": fn, "type": "file", "size": len(blob), "content_hash_name": "sha1", "content_hash": hashlib.sha1(blob).hexdigest()})
                        _send_json_resp(self, 200, {"file_id": body["file_id"], "name": fn})
                    else:
                        _send_json_resp(self, 404, {})

            srv = ThreadingHTTPServer(("127.0.0.1", 0), LedgerAndResumeHandler)
            srv_u[0] = f"http://127.0.0.1:{srv.server_address[1]}"
            start_test_server(srv)
            lg_st = root / "lg-ali-st"
            gw = make_real_gateway(timeout_sec=4.0, api_base_overrides={"aliyundrivesync": srv_u[0], "115sync": srv_u[0]})
            try:
                with self.subTest("v1_to_v2_16_shard_migration_and_head_insert"):
                    b1 = CloudSyncBackend(provider_id="aliyundrivesync", state_dir=lg_st, pool_mount=pool_mount, owner_id="u10001", gateway=gw, start_workers=False)
                    try:
                        b1.verify_and_save_app_id("lg-app-1"); b1.poll_qr_session()
                        t_lg = b1.create_task(name="Over1MiB", direction="upload", nas_path="/nas/pool0/u10001/data/LargeAlbum", cloud_path="/AliB", schedule="manual")
                        p_dir = lg_st / "accounts" / b1._account_storage_slug("lg-owner") / "partials"
                        p_dir.mkdir(parents=True, exist_ok=True)
                        raw_1m = (json.dumps({"direction": "upload", "completedFiles": pre_map, "partialFiles": []}) + "\n").encode("utf-8")
                        self.assertGreater(len(raw_1m), 1_100_000)
                        atomic_write_private_bytes(p_dir / f"{t_lg['id']}-__transfer_ledger__.upload-session.json", raw_1m, mode=0o600)
                        b1.update_worker_progress(worker_epoch=b1.current_epoch(), account_id="lg-owner", task_id=t_lg["id"], percent=99, offset_bytes=n_files * len(pay))
                        b1.mutate_task(task_id=t_lg["id"], action="pause")
                    finally:
                        b1.close()

                    (pool_mount / "u10001" / "data" / "LargeAlbum" / "00-head.arw").write_bytes(head_pay)
                    b2 = CloudSyncBackend(provider_id="aliyundrivesync", state_dir=lg_st, pool_mount=pool_mount, owner_id="u10001", gateway=gw)
                    try:
                        b2.mutate_task(task_id=t_lg["id"], action="resume")
                        self.assertTrue(tail_ent.wait(timeout=8.0))
                        self.assertEqual(up_names, ["00-head.arw"])
                        shards = list(p_dir.glob(f"{t_lg['id']}-__transfer_ledger*.upload-session.json"))
                        self.assertEqual(len(shards), 17)
                        self.assertGreater(sum(p.stat().st_size for p in shards), 1_100_000)
                        b2.mutate_task(task_id=t_lg["id"], action="pause"); tail_rel.set(); time.sleep(0.1)
                        b2.mutate_task(task_id=t_lg["id"], action="resume")
                        self.assertTrue(_wait_until(lambda: next(t for t in b2.get_status()["tasks"] if t["id"] == t_lg["id"])["serverConfirmedCompleted"], 8.0))
                        self.assertEqual((up_names, up_blobs["00-head.arw"], up_blobs["zzz-tail.arw"], list(lg_st.rglob("*.upload-session.json"))), (["00-head.arw", "zzz-tail.arw"], head_pay, tail_pay, []))
                    finally:
                        tail_rel.set(); b2.close()

                for prov in ("115sync", "aliyundrivesync"):
                    with self.subTest("sha1_corrupt_resume_revalidation", provider=prov):
                        dd, sd = root / f"{prov}-dd", root / f"{prov}-sd"
                        dd.mkdir(); sd.mkdir()
                        fail_dl2[0] = True
                        with self.assertRaises(CloudProviderError):
                            gw.execute_resumable_sync(provider_id=prov, app_id="a", access_token="t", direction="download", host_nas_dir=dd, cloud_path="/R", resume_offset_bytes=0, partial_file_factory=lambda n, s=sd: s / f"{n}.p", progress_callback=lambda *_: True, upload_state_factory=lambda k, s=sd: s / f"{k}.j")
                        (dd / "a.bin").write_bytes(b"CORRUPT!")
                        fail_dl2[0] = False
                        self.assertTrue(gw.execute_resumable_sync(provider_id=prov, app_id="a", access_token="t", direction="download", host_nas_dir=dd, cloud_path="/R", resume_offset_bytes=8, partial_file_factory=lambda n, s=sd: s / f"{n}.p", progress_callback=lambda *_: True, upload_state_factory=lambda k, s=sd: s / f"{k}.j")["completed"])
                        self.assertEqual(((dd / "a.bin").read_bytes(), (dd / "b.bin").read_bytes()), (dl_f1, dl_f2))
            finally:
                tail_rel.set(); srv.shutdown(); srv.server_close()


    def test_save_upload_state_single_pass_json_and_no_per_file_shard_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fac = lambda k: root / f"{k}.upload-session.json"
            guard = TransferIoGuard()

            # Regression: save_upload_state must encode JSON exactly once per call
            real_dumps = cs_policy.json.dumps
            dumps_calls = 0

            def counting_dumps(*args: Any, **kwargs: Any) -> str:
                nonlocal dumps_calls
                dumps_calls += 1
                return real_dumps(*args, **kwargs)

            with mock.patch.object(cs_policy.json, "dumps", side_effect=counting_dumps):
                self.assertTrue(guard.save_upload_state("single-pass", {"a": 1, "b": "ok"}, upload_state_factory=fac))
            self.assertEqual(dumps_calls, 1)

            # Regression: record_completed must not rewrite shard files or deepcopy partial_files per file
            led_dir = root / "no-rewrite"
            led_dir.mkdir()
            lfac = lambda k: led_dir / f"{k}.upload-session.json"
            completed: dict[str, dict[str, Any]] = {}
            partials: dict[str, dict[str, Any]] = {"in-flight.bin": {"fileId": "f0", "size": 128, "sha1": "0" * 40}}
            ledger = cs_ledger._ShardedTransferLedger(
                direction="download",
                guard=guard,
                upload_state_factory=lfac,
                completed_files=completed,
                partial_files=partials,
            )
            shard_saves = 0
            real_save = guard.save_upload_state

            def spy_save(session_key: str, payload: dict[str, Any], *, upload_state_factory: Any) -> bool:
                nonlocal shard_saves
                if session_key.startswith("__transfer_ledger_s"):
                    shard_saves += 1
                return real_save(session_key, payload, upload_state_factory=upload_state_factory)

            deepcopy_calls = 0
            real_deepcopy = cs_ledger.copy.deepcopy

            def spy_deepcopy(obj: Any, *args: Any, **kwargs: Any) -> Any:
                nonlocal deepcopy_calls
                deepcopy_calls += 1
                return real_deepcopy(obj, *args, **kwargs)

            with (
                mock.patch.object(guard, "save_upload_state", side_effect=spy_save),
                mock.patch.object(cs_ledger.copy, "deepcopy", side_effect=spy_deepcopy),
            ):
                for i in range(200):
                    self.assertTrue(
                        ledger.record_completed(
                            f"dir/file_{i:04d}.jpg",
                            {"size": 1024, "sha1": "A" * 40},
                        )
                    )
                self.assertTrue(ledger.flush())

            self.assertEqual(shard_saves, 0, "record_completed must buffer and journal instead of rewriting shards per file")
            self.assertEqual(deepcopy_calls, 0, "record_completed must not call copy.deepcopy(partial_files) per file")
            replayed = guard.read_transfer_ledger(upload_state_factory=lfac)
            self.assertEqual(len(replayed["completedFiles"]), 200)
            self.assertEqual(replayed["completedFiles"]["dir/file_0199.jpg"]["size"], 1024)


    def test_ledger_journal_replay_truncated_tail_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guard = TransferIoGuard()

            with self.subTest("v2_snapshot_plus_set_del_and_truncated_trailing_line"):
                v2_dir = root / "v2-replay"
                v2_dir.mkdir()
                fac = lambda k: v2_dir / f"{k}.upload-session.json"
                base = {
                    "keep.jpg": {"size": 10, "sha1": "1" * 40},
                    "remove.jpg": {"size": 20, "sha1": "2" * 40},
                    "update.jpg": {"size": 30, "sha1": "3" * 40},
                }
                self.assertTrue(
                    guard.save_transfer_ledger(
                        {"direction": "upload", "completedFiles": base, "partialFiles": []},
                        upload_state_factory=fac,
                    )
                )
                completed = {k: dict(v) for k, v in base.items()}
                ledger = cs_ledger._ShardedTransferLedger(
                    direction="upload",
                    guard=guard,
                    upload_state_factory=fac,
                    completed_files=completed,
                    partial_files=set(),
                )
                self.assertTrue(ledger.remove_completed("remove.jpg"))
                self.assertTrue(ledger.record_completed("update.jpg", {"size": 35, "sha1": "4" * 40}))
                self.assertTrue(ledger.record_completed("added.jpg", {"size": 40, "sha1": "5" * 40}))
                self.assertTrue(ledger.flush())

                journal_path = fac(cs_policy.TRANSFER_LEDGER_JOURNAL_KEY)
                self.assertTrue(journal_path.is_file())
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(journal_path.stat().st_mode), 0o600)

                # Simulate an unclean shutdown leaving a truncated trailing JSON line
                with open(journal_path, "ab") as jfh:
                    jfh.write(b'{"ops":[["set","partial_crash.jpg",{"size":99')

                loaded = guard.read_transfer_ledger(upload_state_factory=fac)
                self.assertEqual(loaded["version"], 2)
                self.assertEqual(
                    loaded["completedFiles"],
                    {
                        "keep.jpg": {"size": 10, "sha1": "1" * 40},
                        "update.jpg": {"size": 35, "sha1": "4" * 40},
                        "added.jpg": {"size": 40, "sha1": "5" * 40},
                    },
                )

                # clear_transfer_ledger must remove header, journal, and all shard files
                guard.clear_transfer_ledger(upload_state_factory=fac)
                self.assertFalse(journal_path.exists())
                self.assertEqual(list(v2_dir.glob("*.upload-session.json")), [])

            with self.subTest("v1_snapshot_plus_journal_replay"):
                v1_dir = root / "v1-replay"
                v1_dir.mkdir()
                fac1 = lambda k: v1_dir / f"{k}.upload-session.json"
                v1_doc = {
                    "direction": "upload",
                    "completedFiles": {
                        "old.jpg": {"size": 11, "sha1": "A" * 40},
                        "drop.jpg": {"size": 12, "sha1": "B" * 40},
                    },
                    "partialFiles": [],
                }
                self.assertTrue(guard.save_upload_state("__transfer_ledger__", v1_doc, upload_state_factory=fac1))
                journal_bytes = (
                    json.dumps({"op": "del", "k": "drop.jpg"}) + "\n"
                    + json.dumps({"op": "set", "k": "new.jpg", "v": {"size": 13, "sha1": "C" * 40}}) + "\n"
                ).encode("utf-8")
                self.assertIsNotNone(
                    guard.append_upload_state_bytes(
                        cs_policy.TRANSFER_LEDGER_JOURNAL_KEY,
                        journal_bytes,
                        upload_state_factory=fac1,
                    )
                )
                loaded_v1 = guard.read_transfer_ledger(upload_state_factory=fac1)
                self.assertEqual(loaded_v1["version"], 1)
                self.assertEqual(
                    loaded_v1["completedFiles"],
                    {
                        "old.jpg": {"size": 11, "sha1": "A" * 40},
                        "new.jpg": {"size": 13, "sha1": "C" * 40},
                    },
                )


    def test_ledger_journal_compaction_crash_safety_and_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            with self.subTest("compaction_bounds_journal_and_survives_crash_before_truncation"):
                c_dir = root / "compact-crash"
                c_dir.mkdir()
                fac = lambda k: c_dir / f"{k}.upload-session.json"
                guard = TransferIoGuard()
                completed: dict[str, dict[str, Any]] = {}
                ledger = cs_ledger._ShardedTransferLedger(
                    direction="upload",
                    guard=guard,
                    upload_state_factory=fac,
                    completed_files=completed,
                    partial_files=set(),
                    journal_flush_entries=10,
                    compact_max_entries=25,
                    compact_max_bytes=64 * 1024,
                )
                journal_path = fac(cs_policy.TRANSFER_LEDGER_JOURNAL_KEY)

                # Record 20 entries: flushed to journal (2 batches), not yet compacted
                for i in range(20):
                    self.assertTrue(ledger.record_completed(f"f_{i:03d}.bin", {"size": 100 + i, "sha1": "D" * 40}))
                self.assertTrue(journal_path.is_file())
                self.assertLess(journal_path.stat().st_size, 64 * 1024)

                # Simulate crash right before journal truncation during compaction
                real_clear = guard.clear_upload_state
                cleared_journal = False

                def crash_on_journal_clear(session_key: str, *, upload_state_factory: Any) -> None:
                    nonlocal cleared_journal
                    if session_key == cs_policy.TRANSFER_LEDGER_JOURNAL_KEY:
                        cleared_journal = True
                        raise OSError("simulated power loss before journal truncation")
                    real_clear(session_key, upload_state_factory=upload_state_factory)

                with mock.patch.object(guard, "clear_upload_state", side_effect=crash_on_journal_clear):
                    with self.assertRaises(OSError):
                        for i in range(20, 30):
                            ledger.record_completed(f"f_{i:03d}.bin", {"size": 100 + i, "sha1": "D" * 40})
                self.assertTrue(cleared_journal)
                # Both updated shards and un-truncated journal exist on disk; replay must preserve all 30 entries
                self.assertTrue(journal_path.is_file())
                recovered = guard.read_transfer_ledger(upload_state_factory=fac)
                self.assertEqual(len(recovered["completedFiles"]), 30)
                for i in range(30):
                    self.assertEqual(recovered["completedFiles"][f"f_{i:03d}.bin"]["size"], 100 + i)

                # Resume from recovered state and finish compaction cleanly
                resumed = cs_ledger._ShardedTransferLedger(
                    direction="upload",
                    guard=guard,
                    upload_state_factory=fac,
                    completed_files=dict(recovered["completedFiles"]),
                    partial_files=set(),
                    journal_flush_entries=10,
                    compact_max_entries=25,
                    compact_max_bytes=64 * 1024,
                )
                self.assertTrue(resumed.compact())
                self.assertFalse(journal_path.exists())
                after_compact = guard.read_transfer_ledger(upload_state_factory=fac)
                self.assertEqual(after_compact["completedFiles"], recovered["completedFiles"])

            with self.subTest("enforces_max_state_bytes_file_too_large"):
                cap_dir = root / "cap-dir"
                cap_dir.mkdir()
                sfac = lambda k: cap_dir / f"{k}.json"
                small_guard = TransferIoGuard(max_state_bytes=4096)
                with self.assertRaises(SecurityBoundaryError) as ctx_big:
                    small_guard.append_upload_state_bytes(
                        cs_policy.TRANSFER_LEDGER_JOURNAL_KEY,
                        b"x" * 4097,
                        upload_state_factory=sfac,
                    )
                self.assertEqual(ctx_big.exception.code, "FILE_TOO_LARGE")


    def test_ledger_journal_10k_benchmark_write_reduction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fac = lambda k: root / f"{k}.upload-session.json"
            guard = TransferIoGuard()
            completed: dict[str, dict[str, Any]] = {}
            ledger = cs_ledger._ShardedTransferLedger(
                direction="upload",
                guard=guard,
                upload_state_factory=fac,
                completed_files=completed,
                partial_files=set(),
            )

            total_written_bytes = 0
            real_atomic_write = cs_policy.atomic_write_private_bytes
            real_append = cs_policy._append_bounded_private_bytes
            real_dumps = cs_policy.json.dumps
            dumps_calls = 0

            def spy_atomic_write(path: Path, payload: bytes, mode: int = 0o600) -> None:
                nonlocal total_written_bytes
                total_written_bytes += len(payload)
                real_atomic_write(path, payload, mode=mode)

            def spy_append(path: Path, payload: bytes, *, max_bytes: int, mode: int = 0o600) -> int:
                nonlocal total_written_bytes
                total_written_bytes += len(payload)
                return real_append(path, payload, max_bytes=max_bytes, mode=mode)

            def spy_dumps(*args: Any, **kwargs: Any) -> str:
                nonlocal dumps_calls
                dumps_calls += 1
                return real_dumps(*args, **kwargs)

            n_files = 10_000
            sha1_val = "E" * 40
            # Compute baseline quadratic write volume (rewriting the full shard JSON on every file)
            shard_counts = [0] * cs_policy.TRANSFER_LEDGER_SHARD_COUNT
            baseline_quadratic_bytes = 0
            sample_entry_bytes = len(
                json.dumps(
                    {"DCIM/2026-12/Album_000/IMG_000000.JPG": {"size": 4096, "sha1": sha1_val, "parentDirId": "cid-123"}},
                    separators=(",", ":"),
                ).encode("utf-8")
            )

            with (
                mock.patch.object(cs_policy, "atomic_write_private_bytes", side_effect=spy_atomic_write),
                mock.patch.object(cs_io, "_append_bounded_private_bytes", side_effect=spy_append),
                mock.patch.object(cs_policy.json, "dumps", side_effect=spy_dumps),
            ):
                for i in range(n_files):
                    rel = f"DCIM/2026-12/Album_{i // 100:03d}/IMG_{i:06d}.JPG"
                    s_idx = cs_policy._ledger_shard_index(rel)
                    shard_counts[s_idx] += 1
                    baseline_quadratic_bytes += shard_counts[s_idx] * sample_entry_bytes
                    self.assertTrue(
                        ledger.record_completed(
                            rel,
                            {"size": 4096, "sha1": sha1_val, "parentDirId": "cid-123"},
                        )
                    )
                self.assertTrue(ledger.flush())

            reduction_ratio = 1.0 - (total_written_bytes / max(1, baseline_quadratic_bytes))
            self.assertGreater(
                reduction_ratio,
                0.90,
                f"Expected >90% disk write reduction, got {reduction_ratio:.2%} ({total_written_bytes} vs {baseline_quadratic_bytes})",
            )
            # Linear batch writes: ~157 journal batches + a few compactions << 2 * n_files (20,000)
            self.assertLess(dumps_calls, n_files // 10, f"Expected linear batch json.dumps calls, got {dumps_calls}")

            replayed = guard.read_transfer_ledger(upload_state_factory=fac)
            self.assertEqual(len(replayed["completedFiles"]), n_files)
            self.assertEqual(replayed["completedFiles"]["DCIM/2026-12/Album_099/IMG_009999.JPG"]["size"], 4096)


    def test_ledger_journal_truncated_tail_recover_append_and_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guard = TransferIoGuard()

            for variant_name, broken_tail in (
                ("truncated_tail_without_newline", b'{"ops":[["set","partial_crash.bin",{"size":99'),
                ("truncated_tail_with_newline", b'{"ops":[["set","partial_crash.bin",{"size":99\n'),
            ):
                with self.subTest(variant_name):
                    vdir = root / variant_name
                    vdir.mkdir()
                    fac = lambda k, d=vdir: d / f"{k}.upload-session.json"

                    # Step 1: Write A and flush to journal
                    ledger1 = cs_ledger._ShardedTransferLedger(
                        direction="upload",
                        guard=guard,
                        upload_state_factory=fac,
                        completed_files={},
                        partial_files=set(),
                    )
                    self.assertTrue(ledger1.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                    self.assertTrue(ledger1.flush())

                    journal_path = fac(cs_policy.TRANSFER_LEDGER_JOURNAL_KEY)
                    self.assertTrue(journal_path.is_file())
                    with open(journal_path, "ab") as jfh:
                        jfh.write(broken_tail)

                    # Step 2: Restart #1 recovers A safely despite truncated trailing line
                    recovered_1 = guard.read_transfer_ledger(upload_state_factory=fac)
                    self.assertEqual(list(recovered_1["completedFiles"].keys()), ["a.bin"])
                    self.assertEqual(recovered_1["completedFiles"]["a.bin"]["size"], 1)

                    # Step 3: Append B and flush after recovery
                    ledger2 = cs_ledger._ShardedTransferLedger(
                        direction="upload",
                        guard=guard,
                        upload_state_factory=fac,
                        completed_files=dict(recovered_1["completedFiles"]),
                        partial_files=set(),
                    )
                    self.assertTrue(ledger2.record_completed("b.bin", {"size": 2, "sha1": "2" * 40}))
                    self.assertTrue(ledger2.flush())

                    # Step 4: Restart #2 must succeed and return both A and B (no CORRUPTED_STATE_JSON)
                    recovered_2 = guard.read_transfer_ledger(upload_state_factory=fac)
                    self.assertEqual(
                        recovered_2["completedFiles"],
                        {
                            "a.bin": {"size": 1, "sha1": "1" * 40},
                            "b.bin": {"size": 2, "sha1": "2" * 40},
                        },
                    )

            with self.subTest("middle_record_corruption_still_rejected"):
                mdir = root / "corrupt-middle"
                mdir.mkdir()
                mfac = lambda k: mdir / f"{k}.upload-session.json"
                jpath = mfac(cs_policy.TRANSFER_LEDGER_JOURNAL_KEY)
                jpath.write_bytes(
                    b'{"ops":[["set","a.bin",{"size":1}]]}\n'
                    b'{"ops":[["set","corrupted_middle\n'
                    b'{"ops":[["set","c.bin",{"size":3}]]}\n'
                )
                with self.assertRaises(SecurityBoundaryError) as ctx_mid:
                    guard.read_transfer_ledger(upload_state_factory=mfac)
                self.assertEqual(ctx_mid.exception.code, "CORRUPTED_STATE_JSON")


    def test_ledger_journal_same_process_partial_write_enospc_retry_and_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guard = TransferIoGuard()
            real_os_write = os.write

            with self.subTest("after_saved_a_partial_write_b_enospc_same_process_retry"):
                vdir = root / "partial-b"
                vdir.mkdir()
                fac = lambda k, d=vdir: d / f"{k}.upload-session.json"
                ledger = cs_ledger._ShardedTransferLedger(
                    direction="upload",
                    guard=guard,
                    upload_state_factory=fac,
                    completed_files={},
                    partial_files=set(),
                )
                self.assertTrue(ledger.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                self.assertTrue(ledger.flush())
                self.assertTrue(ledger._journal_tail_verified)

                self.assertTrue(ledger.record_completed("b.bin", {"size": 2, "sha1": "2" * 40}))
                write_calls = {"n": 0}

                def _partial_then_enospc(fd: int, data: bytes) -> int:
                    write_calls["n"] += 1
                    if write_calls["n"] == 1:
                        return real_os_write(fd, data[:8])
                    raise OSError(errno.ENOSPC, "No space left on device")

                with mock.patch.object(cs_policy.os, "write", side_effect=_partial_then_enospc):
                    with self.assertRaises(OSError) as ctx_err:
                        ledger.flush()
                self.assertEqual(ctx_err.exception.errno, errno.ENOSPC)
                self.assertFalse(ledger._journal_tail_verified)

                # Same-process retry after space recovers must inspect disk tail and compact cleanly
                self.assertTrue(ledger.flush())

                # Reopening the ledger must succeed with both A and B (no CORRUPTED_STATE_JSON)
                reopened = guard.read_transfer_ledger(upload_state_factory=fac)
                self.assertEqual(
                    reopened["completedFiles"],
                    {
                        "a.bin": {"size": 1, "sha1": "1" * 40},
                        "b.bin": {"size": 2, "sha1": "2" * 40},
                    },
                )

            with self.subTest("first_write_partial_enospc_with_zero_cached_bytes"):
                vdir = root / "partial-first"
                vdir.mkdir()
                fac = lambda k, d=vdir: d / f"{k}.upload-session.json"
                ledger = cs_ledger._ShardedTransferLedger(
                    direction="upload",
                    guard=guard,
                    upload_state_factory=fac,
                    completed_files={},
                    partial_files=set(),
                )
                self.assertEqual(ledger._journal_bytes, 0)
                self.assertTrue(ledger._journal_tail_verified)

                self.assertTrue(ledger.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                # Persist v2 header first so the os.write patch targets the very first journal append
                self.assertTrue(ledger._ensure_header_persisted_locked())
                write_calls = {"n": 0}

                def _first_partial_then_enospc(fd: int, data: bytes) -> int:
                    write_calls["n"] += 1
                    if write_calls["n"] == 1:
                        return real_os_write(fd, data[:8])
                    raise OSError(errno.ENOSPC, "No space left on device")

                with mock.patch.object(cs_policy.os, "write", side_effect=_first_partial_then_enospc):
                    with self.assertRaises(OSError) as ctx_err:
                        ledger.flush()
                self.assertEqual(ctx_err.exception.errno, errno.ENOSPC)
                self.assertEqual(ledger._journal_bytes, 0)
                self.assertFalse(ledger._journal_tail_verified)
                self.assertEqual(fac(cs_policy.TRANSFER_LEDGER_JOURNAL_KEY).stat().st_size, 8)

                # Same-process retry must NOT rely on cached _journal_bytes > 0; must read actual file and recover
                self.assertTrue(ledger.flush())

                reopened = guard.read_transfer_ledger(upload_state_factory=fac)
                self.assertEqual(
                    reopened["completedFiles"],
                    {"a.bin": {"size": 1, "sha1": "1" * 40}},
                )


if __name__ == "__main__":
    unittest.main()
