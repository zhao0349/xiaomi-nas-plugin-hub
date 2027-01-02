"""R5 CloudSync tests: sharded recovery, zombie cleanup, HTTP server boundaries, SSRF/DNS pinning, and throttling."""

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


class CloudSyncRecoveryAndHttpTest(unittest.TestCase):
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
                shard_idx = cs_io_guard._ledger_shard_index("01.jpg")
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
            gw = RealHttpCloudProviderGateway(timeout_sec=4.0, api_base_overrides={"aliyundrivesync": srv_u[0], "115sync": srv_u[0]})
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

    def test_restart_recovers_zombie_transfers_and_ticks_scheduler(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            for d in ("Photos", "Docs", "Downloads"):
                (data_root / d).mkdir(parents=True)
            (data_root / "Photos" / "keep.jpg").write_bytes(b"img-1")
            now_s = [1_795_100_000.0]
            res_offs: list[int] = []

            class RecGw(StubCloudGateway):
                def execute_resumable_sync(self, **kw: Any) -> dict[str, Any]:
                    res_offs.append(kw["resume_offset_bytes"])
                    kw["progress_callback"](100, kw["resume_offset_bytes"] + 4096, True)
                    return {"completed": True, "transferredBytes": kw["resume_offset_bytes"] + 4096}

            gw1 = StubCloudGateway()
            st_rec = root / "rec-st"
            b1 = CloudSyncBackend(provider_id="115sync", state_dir=st_rec, pool_mount=pool_mount, owner_id="u10001", gateway=gw1, wall_clock=lambda: now_s[0], start_workers=False)
            try:
                _connect_stub(b1, gw1, account_id="a-rec")
                t_inf = b1.create_task(name="Inf", direction="upload", nas_path="/nas/pool0/u10001/data/Photos", cloud_path="/P", schedule="15m")
                t_cnf = b1.create_task(name="Cnf", direction="download", nas_path="/nas/pool0/u10001/data/Docs", cloud_path="/D", schedule="manual")
                t_up = b1.create_task(name="UP", direction="upload", nas_path="/nas/pool0/u10001/data/Downloads", cloud_path="/DL", schedule="1h")
                b1.mutate_task(task_id=t_up["id"], action="pause")
                b1.update_worker_progress(worker_epoch=b1.current_epoch(), account_id="a-rec", task_id=t_inf["id"], percent=45, offset_bytes=65536)
                b1.update_worker_progress(worker_epoch=b1.current_epoch(), account_id="a-rec", task_id=t_cnf["id"], percent=100, offset_bytes=131072, remote_confirmed=False)
            finally:
                b1.close()

            b2 = CloudSyncBackend(provider_id="115sync", state_dir=st_rec, pool_mount=pool_mount, owner_id="u10001", gateway=RecGw(), wall_clock=lambda: now_s[0], start_workers=True, scheduler_poll_sec=0.05)
            try:
                boot_m = {t["id"]: t for t in b2.get_status()["tasks"]}
                self.assertEqual((boot_m[t_inf["id"]]["status"], boot_m[t_inf["id"]]["checkpointOffsetBytes"], boot_m[t_cnf["id"]]["status"], boot_m[t_cnf["id"]]["checkpointOffsetBytes"], boot_m[t_cnf["id"]]["serverConfirmedCompleted"]), ("paused", 65536, "paused", 131072, False))
                now_s[0] += 905.0
                self.assertTrue(_wait_until(lambda: {t["id"]: t for t in b2.get_status()["tasks"]}[t_inf["id"]]["serverConfirmedCompleted"], 3.0))
                self.assertEqual((res_offs, {t["id"]: t for t in b2.get_status()["tasks"]}[t_up["id"]]["status"]), ([65536], "paused"))
            finally:
                b2.close()

    def test_source_missing_task_io_busy_and_offline_pool_cleanup_deferral(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            (data_root / "Docs").mkdir(parents=True)
            mounted = [True]
            gw_real = RealHttpCloudProviderGateway(timeout_sec=2.0)
            bo = CloudSyncBackend(provider_id="115sync", state_dir=root / "off-st", pool_mount=pool_mount, owner_id="u10001", gateway=gw_real, require_pool_ready=True, require_pool_mount=True, mount_checker=lambda _p: mounted[0], start_workers=False)
            try:
                with mock.patch.object(gw_real, "verify_and_start_device_auth", return_value={"qrCodeToken": "qo", "qrUrl": "https://115.example/qo", "expiresInSec": 180}), mock.patch.object(gw_real, "poll_device_auth", return_value={"status": "authorized", "accountId": "a-off", "accountName": "Off", "accessToken": "to"}):
                    bo.verify_and_save_app_id("115-open-884210"); bo.poll_qr_session()
                with self.assertRaises(SecurityBoundaryError) as ctx_miss:
                    bo.create_task(name="Typo", direction="upload", nas_path="/nas/pool0/u10001/data/Typo", cloud_path="/T", schedule="1h")
                self.assertEqual((ctx_miss.exception.code, (data_root / "Typo").exists()), ("SOURCE_DIR_MISSING", False))

                with mock.patch.object(bo.sandbox, "data_owner_ids", return_value=(10001, 10001)), mock.patch.object(bo, "_persist_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        bo.create_task(name="FailDir", direction="download", nas_path="/nas/pool0/u10001/data/RollbackD/Sub", cloud_path="/RD", schedule="manual")
                self.assertFalse((data_root / "RollbackD").exists())

                td_off = bo.create_task(name="OffPart", direction="download", nas_path="/nas/pool0/u10001/data/Docs", cloud_path="/OffD", schedule="manual")
                p_off = bo.create_tracked_partial_artifact(task_id=td_off["id"], filename="arc.zip", content=b"123", in_nas_dir=True)
                with mock.patch.object(bo, "_wait_for_task_io_quiescence_locked", return_value=False):
                    with self.assertRaises(SecurityBoundaryError) as ctx_busy:
                        bo.mutate_task(task_id=td_off["id"], action="delete")
                    self.assertEqual((ctx_busy.exception.code, ctx_busy.exception.status), ("TASK_IO_BUSY", 409))

                mounted[0] = False
                self.assertEqual(bo.logout_active_account(wipe_local_data=True)["logoutFailure"], "cleanup_incomplete")
                self.assertTrue(p_off.exists())
                mounted[0] = True
                self.assertTrue(bo.logout_active_account(wipe_local_data=True)["ok"])
                self.assertFalse(p_off.exists())
            finally:
                bo.close()

    def test_vanishing_source_persist_rollbacks_and_qr_switch_enospc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            (data_root / "Photos").mkdir(parents=True)
            (data_root / "SyncC").mkdir(parents=True)
            gw_v = StubCloudGateway()
            bv = CloudSyncBackend(provider_id="115sync", state_dir=root / "van-st", pool_mount=pool_mount, owner_id="u10001", gateway=gw_v, start_workers=False, scheduler_poll_sec=60.0)
            try:
                _connect_stub(bv, gw_v, account_id="a-van")
                t_v = bv.create_task(name="Van", direction="upload", nas_path="/nas/pool0/u10001/data/Photos", cloud_path="/Van", schedule="6h")
                t_c = bv.create_task(name="Sib", direction="download", nas_path="/nas/pool0/u10001/data/SyncC", cloud_path="/Sib", schedule="manual")

                with self.subTest("vanishing_source_dir_pauses_task_without_recreating_dir"):
                    bv.mutate_task(task_id=t_v["id"], action="run_now")
                    job_v = bv._job_queue.pop(0)
                    moved = data_root / "PhotosMoved"
                    (data_root / "Photos").rename(moved)
                    bv._execute_transfer_job(*job_v)
                    self.assertEqual(next(t for t in bv.get_status()["tasks"] if t["id"] == t_v["id"])["status"], "paused")
                    self.assertFalse((data_root / "Photos").exists())
                    moved.rename(data_root / "Photos")

                with self.subTest("run_now_and_delete_persist_rollbacks_preserve_sibling_queue"):
                    with mock.patch.object(bv, "_persist_locked", side_effect=OSError(errno.ENOSPC, "full")):
                        with self.assertRaises(OSError):
                            bv.mutate_task(task_id=t_v["id"], action="run_now")
                        self.assertEqual(bv._job_queue, [])
                    bv.mutate_task(task_id=t_v["id"], action="run_now")
                    bv.mutate_task(task_id=t_c["id"], action="run_now")
                    with mock.patch.object(bv, "_wait_for_task_io_quiescence_locked", side_effect=lambda *_a, **_k: bv._job_queue.__setitem__(slice(None), [j for j in bv._job_queue if j[2] != t_c["id"]]) or True), mock.patch.object(bv, "_persist_locked", side_effect=OSError("full")):
                        with self.assertRaises(OSError):
                            bv.mutate_task(task_id=t_v["id"], action="delete")
                    with bv._lock:
                        self.assertTrue(any(j[2] == t_v["id"] for j in bv._job_queue))
                        self.assertFalse(any(j[2] == t_c["id"] for j in bv._job_queue))

                with self.subTest("qr_switch_enospc_rolls_back_active_account"):
                    bv.start_qr_session()
                    gw_v.next_poll_result = {"status": "authorized", "accountId": "a-new-fail", "accountName": "B", "accessToken": "tb"}
                    orig_wd = bv._account_work_dir
                    with mock.patch.object(bv, "_account_work_dir", side_effect=lambda aid: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")) if aid == "a-new-fail" else orig_wd(aid)):
                        with self.assertRaises(OSError):
                            bv.poll_qr_session()
                    self.assertEqual(bv._state["activeAccountId"], "a-van")
                    self.assertFalse((root / "van-st" / "accounts" / bv._account_storage_slug("a-new-fail")).exists())
            finally:
                bv.close()

    def test_http_server_health_sandbox_and_boundary_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            data_root.mkdir(parents=True)
            (data_root / " Photos").mkdir()
            ui_dir = root / "cs-ui"; ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")

            gw = StubCloudGateway()
            b = CloudSyncBackend(provider_id="115sync", state_dir=root / "http-st", pool_mount=pool_mount, owner_id="u10001", gateway=gw, start_workers=False)
            srv = CloudSyncHTTPServer(("127.0.0.1", 0), backend=b, ui_dir=ui_dir, user_id="u10001", dev=False, trusted_proxy=True, proxy_token="cs-proxy-tok")
            start_test_server(srv)
            try:
                _base, hdrs, post = _http_client(srv)
                _connect_stub(b, gw)

                with self.subTest("sandbox_guards_and_leading_space_task"):
                    t_lead = b.create_task(name="Lead", direction="upload", nas_path="/nas/pool0/u10001/data/ Photos", cloud_path="/Lead", schedule="manual")
                    self.assertEqual(t_lead["nasPath"], "/nas/pool0/u10001/data/ Photos")
                    st_sys, d_sys = post("/api/tasks", {"name": "Sys", "direction": "download", "nasPath": "/etc/passwd", "cloudPath": "/E", "schedule": "manual", "expectedAccountId": "acct-1", "expectedSessionEpoch": b.get_status()["sessionEpoch"]})
                    st_esc, d_esc = post("/api/tasks", {"name": "Esc", "direction": "download", "nasPath": "/nas/pool0/u10002/data/Other", "cloudPath": "/E", "schedule": "manual", "expectedAccountId": "acct-1", "expectedSessionEpoch": b.get_status()["sessionEpoch"]})
                    self.assertEqual((st_sys, d_sys["errorCode"], st_esc, d_esc["errorCode"]), (403, "SYSTEM_PARTITION_DENIED", 403, "CROSS_OWNER_POOL_DENIED"))

                with self.subTest("invalid_field_type_and_content_length"):
                    self.assertEqual(post("/api/appid/verify", {"appId": 999})[1]["errorCode"], "INVALID_FIELD_TYPE")
                    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
                    try:
                        conn.putrequest("POST", "/plugin/u10001/115sync/api/auth/logout", skip_host=True, skip_accept_encoding=True)
                        conn.putheader("Host", f"127.0.0.1:{srv.server_address[1]}")
                        for hk, hv in hdrs.items():
                            conn.putheader(hk, hv)
                        conn.putheader("Content-Length", "bad-int")
                        conn.endheaders()
                        rr = conn.getresponse()
                        self.assertEqual((rr.status, json.loads(rr.read().decode("utf-8"))["errorCode"]), (400, "INVALID_CONTENT_LENGTH"))
                    finally:
                        conn.close()

                with self.subTest("mkdir_cross_platform_guards_and_health_probe"):
                    st_mk, d_mk = post("/api/directories/mkdir", {"parentPath": "/nas/pool0/u10001/data/ Photos", "name": "My Sub"})
                    self.assertEqual((st_mk, d_mk["path"]), (200, "/nas/pool0/u10001/data/ Photos/My Sub"))
                    self.assertIn("/nas/pool0/u10001/data/ Photos/My Sub", d_mk["directories"])
                    for bad_name in (" Sub", "NUL", "a:b", ".hidden"):
                        st_bad_mk, d_bad_mk = post("/api/directories/mkdir", {"parentPath": "/nas/pool0/u10001/data/ Photos", "name": bad_name})
                        self.assertEqual((st_bad_mk, d_bad_mk["errorCode"]), (400, "INVALID_SUBFOLDER_NAME"))
                    st_case_mk, d_case_mk = post("/api/directories/mkdir", {"parentPath": "/nas/pool0/u10001/data/ Photos", "name": "my sub"})
                    self.assertEqual((st_case_mk, d_case_mk["errorCode"]), (409, "SUBFOLDER_CASE_CONFLICT"))
                    st_bad_dl, d_bad_dl = post("/api/tasks", {"name": "NulTask", "direction": "download", "nasPath": "/nas/pool0/u10001/data/NUL", "cloudPath": "/E", "schedule": "manual", "expectedAccountId": "acct-1", "expectedSessionEpoch": b.get_status()["sessionEpoch"]})
                    self.assertEqual((st_bad_dl, d_bad_dl["errorCode"]), (400, "INVALID_SUBFOLDER_NAME"))
                    gw.health_error = "network_error"
                    st_h, d_h = post("/api/auth/health-check", {})
                    self.assertEqual((st_h, d_h["phase"], d_h["exceptionType"]), (200, "exception", "network_unreachable"))
            finally:
                srv.shutdown()
                srv.server_close()
                b.close()

    def test_run_cloudsync_cli_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            captured_ui: list[Path] = []

            class StopSrv:
                def __init__(self, *_a: Any, **kw: Any) -> None:
                    captured_ui.append(Path(kw["ui_dir"]))
                def serve_forever(self) -> None:
                    return
                def server_close(self) -> None:
                    return

            with mock.patch.dict("os.environ", {"PORT": "  ", "STATIC_DIR": "", "NAS_USER_ID": "10001"}, clear=False), mock.patch("shared.plugin_families.cloudsync.http_server.build_cloudsync_http_classes", return_value=(StopSrv, object)):
                rc = run_cloudsync_cli(provider_id="115sync", default_port=18121, default_socket=str(root / "115.sock"), argv=["--dev", "--state-dir", str(root / "cli-st"), "--pool-mount", str(pool_mount)])
            self.assertEqual((rc, captured_ui[0].as_posix()), (0, "/data/plugin/115-sync/current/ui"))

    def test_transfer_url_oss_validators_and_error_mapper(self) -> None:
        with self.subTest("transfer_url_and_dns_ssrf_guards"):
            for bad_u in ("http://127.0.0.1/a", "http://127.0.0.1:2375/c", "https://localhost/a", "http://[::1]/a", "http://169.254.169.254/latest", "http://10.0.0.1/a", "http://192.168.1.1/a", "http://172.16.0.5/a", "http://[::ffff:127.0.0.1]/a", "http://[64:ff9b:1::7f00:1]/a", "http://[64:ff9b:1::a9fe:a9fe]/a", "http://0177.0.0.1/a", "http://2130706433/a", "https://user:pass@93.184.216.34/a"):
                with self.assertRaises(CloudProviderError, msg=bad_u):
                    _validate_provider_transfer_url(bad_u, context="ssrf")
            with mock.patch("shared.plugin_families.cloudsync.transfer_http.socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.10.0.5", 443))]):
                with self.assertRaises(CloudProviderError):
                    _validate_provider_transfer_url("https://cdn.example.com/f", context="dns_ssrf")

        with self.subTest("oss_builder_int_parser_and_redirect_handler"):
            for kw in ({"endpoint": "http://169.254.169.254", "bucket": "bkt"}, {"endpoint": "http://[::1/bad", "bucket": "bkt"}, {"endpoint": "ftp://oss.example.com", "bucket": "bkt"}, {"endpoint": "https://93.184.216.34", "bucket": "bad/bkt"}):
                with self.assertRaises(CloudProviderError):
                    _build_oss_v1_url_and_headers(object_key="o", subresource="", method="PUT", access_key_id="ak", access_key_secret="sk", security_token="st", **kw)  # type: ignore[arg-type]
            for bad_v in (True, "abc", "", None):
                with self.assertRaises(CloudProviderError):
                    _parse_provider_int(bad_v, field_name="count")
            with self.assertRaises(CloudProviderError):
                _HttpHttpsOnlyRedirectHandler().redirect_request(urllib.request.Request("https://93.184.216.34/dl"), None, 302, "Found", {}, "http://169.254.169.254/meta")  # type: ignore[arg-type]

        with self.subTest("map_storage_http_error_closes_open_and_survives_closed_fp"):
            fp = io.BytesIO(b"<Error><Code>NoSuchUpload</Code></Error>")
            err_open = urllib.error.HTTPError("https://93.184.216.34/x", 404, "Not Found", {}, fp)  # type: ignore[arg-type]
            self.assertEqual((_map_storage_http_error(err_open, allow_not_found=True).reason, fp.closed, _map_storage_http_error(err_open, allow_not_found=True).reason, RealHttpCloudProviderGateway._map_http_error(err_open).reason), ("not_found", True, "not_found", "network_error"))

    def test_dns_pinning_redirect_and_proxy_bypass_guards(self) -> None:
        class FakeSock:
            def __init__(self, resp: bytes | None, addrs: list[Any], sent: list[bytes]) -> None:
                self._resp, self._addrs, self._sent = resp, addrs, sent
            def settimeout(self, _t: Any) -> None: return
            def setsockopt(self, *_a: Any) -> None: return
            def bind(self, _a: Any) -> None: return
            def connect(self, a: Any) -> None: self._addrs.append(a)
            def sendall(self, d: bytes) -> None: self._sent.append(bytes(d))
            def makefile(self, m: str, _b: Any = None) -> io.BytesIO: return io.BytesIO(self._resp or b"") if "r" in m else io.BytesIO()
            def close(self) -> None: return

        with self.subTest("single_lookup_dns_pinning_prevents_rebinding"):
            addrs, sent, dns_hosts = [], [], []
            pay_pin = b"pinned-ok"
            with (
                tempfile.TemporaryDirectory() as tmp,
                mock.patch("shared.plugin_families.cloudsync.transfer_http.socket.getaddrinfo", side_effect=lambda h, p, *_a, **_k: (dns_hosts.append(h), [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34" if len(dns_hosts) == 1 else "127.0.0.1", p))])[1]),
                mock.patch("shared.plugin_families.cloudsync.transfer_http.socket.socket", side_effect=lambda *_a, **_k: FakeSock(f"HTTP/1.1 200 OK\r\nContent-Length: {len(pay_pin)}\r\n\r\n".encode("ascii") + pay_pin, addrs, sent)),
            ):
                dest = Path(tmp) / "p.bin"
                self.assertIsNone(_stream_download_with_range_and_verify(dl_url="http://cdn.rebind.example/f", dl_headers={}, save_root=Path(tmp), rel_posix="p.bin", dest_file=dest, part_path=Path(tmp) / "p.part", expected_size=len(pay_pin), expected_sha1_lower=hashlib.sha1(pay_pin).hexdigest(), local_start=0, global_cursor=0, total_bytes=len(pay_pin), timeout_sec=2.0, progress_callback=lambda *_: True, map_http_error=RealHttpCloudProviderGateway._map_http_error))
                self.assertEqual((dest.read_bytes(), dns_hosts, addrs), (pay_pin, ["cdn.rebind.example"], [("93.184.216.34", 80)]))
                self.assertIn(b"Host: cdn.rebind.example\r\n", b"".join(sent))

        with self.subTest("redirect_pins_hop2_and_blocks_proxy_or_scheme_bypass"):
            rd_dns, rd_addrs, rd_sent = [], [], []
            sq = iter([b"HTTP/1.1 302 Found\r\nLocation: http://hop2.example/fin\r\nContent-Length: 0\r\n\r\n", b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nhop2"])
            with (
                mock.patch("shared.plugin_families.cloudsync.transfer_http.socket.getaddrinfo", side_effect=lambda h, p, *_a, **_k: (rd_dns.append(h), [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34" if h == "hop1.example" else "93.184.216.35", p))])[1]),
                mock.patch("shared.plugin_families.cloudsync.transfer_http.socket.socket", side_effect=lambda *_a, **_k: FakeSock(next(sq), rd_addrs, rd_sent)),
            ):
                with _urlopen_transfer(urllib.request.Request("http://hop1.example/s"), timeout=2.0) as rh:
                    self.assertEqual(rh.read(), b"hop2")
            self.assertEqual((rd_dns, rd_addrs), (["hop1.example", "hop2.example"], [("93.184.216.34", 80), ("93.184.216.35", 80)]))
            self.assertIn(b"Host: hop2.example\r\n", rd_sent[1])

            px_addrs: list[Any] = []
            with (
                mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:8888", "http_proxy": "http://127.0.0.1:8888"}),
                mock.patch("shared.plugin_families.cloudsync.transfer_http.socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))]),
                mock.patch("shared.plugin_families.cloudsync.transfer_http.socket.socket", side_effect=lambda *_a, **_k: FakeSock(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok", px_addrs, [])),
            ):
                with _urlopen_transfer(urllib.request.Request("http://direct.example/ok"), timeout=2.0, opener=_build_transfer_opener()) as rn:
                    self.assertEqual((rn.read(), px_addrs), (b"ok", [("93.184.216.34", 80)]))

            u_calls: list[str] = []
            with mock.patch("shared.plugin_families.cloudsync.transfer_http.urllib.request.urlopen", side_effect=lambda r, **_k: u_calls.append(r.full_url)):
                for bad_r in ("file:///etc/passwd", "http://127.0.0.1:9/s"):
                    with self.assertRaises(CloudProviderError):
                        _urlopen_transfer(urllib.request.Request(bad_r), timeout=2.0)
            self.assertEqual(u_calls, [])

    def test_control_plane_redirect_ssrf_blocked(self) -> None:
        hits: list[str] = []

        class SecretH(BaseHTTPRequestHandler):
            def log_message(self, *_a: Any) -> None: return
            def do_GET(self) -> None: hits.append(self.path); self.send_response(200); self.end_headers()
            def do_POST(self) -> None: hits.append(self.path); self.send_response(200); self.end_headers()

        sec_srv = ThreadingHTTPServer(("127.0.0.1", 0), SecretH)

        class RedirH(BaseHTTPRequestHandler):
            def log_message(self, *_a: Any) -> None: return
            def do_GET(self) -> None:
                self.send_response(302); self.send_header("Location", f"http://127.0.0.1:{sec_srv.server_address[1]}/pwn"); self.send_header("Content-Length", "0"); self.end_headers()
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0)); self.do_GET()

        red_srv = ThreadingHTTPServer(("127.0.0.1", 0), RedirH)
        start_test_server(sec_srv)
        start_test_server(red_srv)
        try:
            cb = f"http://127.0.0.1:{red_srv.server_address[1]}"
            with self.assertRaises(CloudProviderError):
                Open115TransferAdapter(api_base=cb, timeout_sec=2.0, part_bytes=65536, map_http_error=RealHttpCloudProviderGateway._map_http_error)._request_115("GET", "/open/user/info", "t")
            with self.assertRaises(CloudProviderError):
                AliyunDriveOpenTransferAdapter(api_base=cb, timeout_sec=2.0, part_bytes=65536, map_http_error=RealHttpCloudProviderGateway._map_http_error)._post_alipan("/adrive/v1.0/user/getDriveInfo", "t", {})
            gw_c = RealHttpCloudProviderGateway(timeout_sec=2.0, api_base_overrides={"115sync": cb, "115sync_qrcode": cb, "aliyundrivesync": cb})
            with self.assertRaises(CloudProviderError):
                gw_c.verify_and_start_device_auth("115sync", "app-1")
            self.assertEqual(hits, [])
        finally:
            red_srv.shutdown(); red_srv.server_close()
            sec_srv.shutdown(); sec_srv.server_close()

    def test_bandwidth_throttling_paces_transfers_without_blocking_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = os.urandom(64 * 1024)  # 64 KiB
            src = root / "src.bin"
            src.write_bytes(payload)

            # 1. Upload slice reader pacing at 128 KB/s (~0.5s for 64 KiB)
            guard_up = TransferIoGuard(upload_limit_kbps=128)
            reader = cs_transfer_fs._BoundedFileSliceReader(src, 0, len(payload), guard=guard_up)
            t0 = time.monotonic()
            chunks: list[bytes] = []
            try:
                while True:
                    c = reader.read(32768)
                    if not c:
                        break
                    chunks.append(c)
            finally:
                reader.close()
            elapsed_up = time.monotonic() - t0
            self.assertEqual(b"".join(chunks), payload)
            self.assertGreaterEqual(elapsed_up, 0.30)

            # 2. Abort responsiveness during extreme throttle (1 KB/s)
            live_flag = [True]

            class _AbortableGuard(TransferIoGuard):
                def is_live(self) -> bool:
                    return live_flag[0]

            guard_abort = _AbortableGuard(upload_limit_kbps=1)
            reader2 = cs_transfer_fs._BoundedFileSliceReader(src, 0, len(payload), guard=guard_abort)

            def _cancel_soon() -> None:
                time.sleep(0.08)
                live_flag[0] = False

            th = threading.Thread(target=_cancel_soon, daemon=True)
            th.start()
            t1 = time.monotonic()
            try:
                with self.assertRaises(cs_transfer_fs._TransferJobAborted):
                    while reader2.read(16384):
                        pass
            finally:
                reader2.close()
                th.join(timeout=2.0)
            self.assertLess(time.monotonic() - t1, 0.6)

            # 3. Download streaming pacing at 128 KB/s
            class _DlHandler(BaseHTTPRequestHandler):
                def log_message(self, *_a: Any) -> None:
                    return

                def do_GET(self) -> None:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), _DlHandler)
            start_test_server(srv)
            try:
                dl_url = f"http://127.0.0.1:{srv.server_address[1]}/file.bin"
                dest_dir = root / "dl_dest"
                dest_dir.mkdir()
                dest_file = dest_dir / "file.bin"
                part_path = root / "dl.part"
                guard_dl = TransferIoGuard(download_limit_kbps=128)
                t2 = time.monotonic()
                dl_res = _stream_download_with_range_and_verify(
                    dl_url=dl_url,
                    dl_headers={},
                    save_root=dest_dir,
                    rel_posix="file.bin",
                    dest_file=dest_file,
                    part_path=part_path,
                    expected_size=len(payload),
                    expected_sha1_lower=hashlib.sha1(payload).hexdigest().lower(),
                    local_start=0,
                    global_cursor=0,
                    total_bytes=len(payload),
                    timeout_sec=5.0,
                    progress_callback=lambda *_a: True,
                    map_http_error=RealHttpCloudProviderGateway._map_http_error,
                    io_guard=guard_dl,
                    allowed_origins=frozenset({("http", "127.0.0.1", srv.server_address[1])}),
                )
                elapsed_dl = time.monotonic() - t2
                self.assertIsNone(dl_res)
                self.assertEqual(dest_file.read_bytes(), payload)
                self.assertGreaterEqual(elapsed_dl, 0.30)
            finally:
                srv.shutdown()
                srv.server_close()
