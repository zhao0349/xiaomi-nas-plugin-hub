"""R5 CloudSync tests: resumable uploads/downloads, token auto-refresh, and staging coalescing."""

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


class CloudSyncResumableAndTokensTest(unittest.TestCase):
    def test_real_115_and_aliyundrive_resumable_upload_download_json_xml_and_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "AutoRenameDocs").mkdir(parents=True)
            (pool_mount / "u10001" / "data" / "AutoRenameDocs" / "notes.txt").write_bytes(b"v1-notes")
            json_doc = b'{"code":"draft","message":"notes","state":false,"error":"none"}'
            chunjie_b = (b"C" * 65536) + (b"J" * 65536)
            yuandan_b = (b"Y" * 65536) + (b"D" * 65536)
            slash_b, under_b, lead_b, plain_b = b"SLASH", b"UNDER", b"LEAD", b"NORM"

            st: dict[str, Any] = {
                "url": "",
                "xml_bodies": [],
                "bad_int": False,
                "ali_mode": "cjk",
                "115_mode": "normal",
                "115_count": 2,
                "bad_item": {},
                "remote_files": [],
                "pending_up": {},
                "cjk_items": [{"file_id": "fid-chunjie", "name": "春节.bin", "type": "file", "size": len(chunjie_b), "content_hash_name": "crc64", "content_hash": "123"}],
                "pause_cj": True,
                "mid_ent": threading.Event(),
                "mid_rel": threading.Event(),
                "range_by_fid": {},
            }
            blobs = {"fid-chunjie": chunjie_b, "fid-yuandan": yuandan_b, "fid-slash": slash_b, "fid-under": under_b, "fid-json": json_doc, "lead": lead_b, "plain": plain_b}

            class CombinedCloudHandler(BaseHTTPRequestHandler):
                def log_message(self, *_a: Any) -> None:
                    return

                def do_PUT(self) -> None:
                    data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                    if self.path.startswith("/upload/"):
                        uid = self.path.rsplit("/", 1)[-1]
                        if uid in st["pending_up"]:
                            st["pending_up"][uid]["buf"].extend(data)
                    self.send_response(200); self.send_header("ETag", '"etag&<1>"'); self.send_header("Content-Length", "0"); self.end_headers()

                def do_GET(self) -> None:
                    p = urllib.parse.urlsplit(self.path)
                    qs = urllib.parse.parse_qs(p.query)
                    if p.path == "/oauth/qrcode/ali-s/status":
                        _send_json_resp(self, 200, {"status": "LoginSuccess", "authCode": "ali-c"}); return
                    if p.path.startswith("/cdn/"):
                        fid = p.path.rsplit("/", 1)[-1]
                        blob = blobs[fid]
                        rng = self.headers.get("Range", "")
                        st["range_by_fid"].setdefault(fid, []).append(rng)
                        start = int(rng.split("=", 1)[1].split("-", 1)[0]) if rng.startswith("bytes=") else 0
                        pay = blob[start:]
                        self.send_response(206 if start > 0 else 200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(len(pay)))
                        if start > 0:
                            self.send_header("Content-Range", f"bytes {start}-{len(blob) - 1}/{len(blob)}")
                        self.end_headers()
                        if fid == "fid-chunjie" and st["pause_cj"]:
                            st["pause_cj"] = False
                            self.wfile.write(pay[:65536]); self.wfile.flush()
                            st["mid_ent"].set(); st["mid_rel"].wait(timeout=5.0); return
                        self.wfile.write(pay); return
                    if p.path == "/open/upload/get_token":
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {"endpoint": st["url"], "AccessKeyId": "ak", "AccessKeySecret": "sk", "SecurityToken": "sts"}}); return
                    if p.path == "/open/ufile/files":
                        if st["bad_int"]:
                            _send_json_resp(self, 200, {"state": True, "code": 0, "count": "not-an-int", "data": []}); return
                        cid, off, m = (qs.get("cid") or ["0"])[0], int((qs.get("offset") or ["0"])[0]), st["115_mode"]
                        if cid == "0":
                            _send_json_resp(self, 200, {"state": True, "code": 0, "count": 1, "data": [{"fn": "Root", "fc": "0", "fid": "cid-r"}]}); return
                        if cid == "d1":
                            _send_json_resp(self, 200, {"state": True, "code": 0, "count": 0, "data": []}); return
                        if m == "spaces":
                            items = [{"fn": " report.txt", "fc": "1", "fid": "f1", "pc": "pc1", "fs": 4, "sha1": hashlib.sha1(lead_b).hexdigest()}, {"fn": "report.txt", "fc": "1", "fid": "f2", "pc": "pc2", "fs": 4, "sha1": hashlib.sha1(plain_b).hexdigest()}]
                        elif m == "dup":
                            items = [{"fn": "dup.txt", "fc": "1", "fid": "f1", "pc": "pc1", "fs": 4, "sha1": hashlib.sha1(lead_b).hexdigest()}, {"fn": "dup.txt", "fc": "1", "fid": "f2", "pc": "pc2", "fs": 4, "sha1": hashlib.sha1(plain_b).hexdigest()}]
                        elif m == "fld_vs_file":
                            items = [{"fn": "docs", "fc": "0", "fid": "d1"}, {"fn": "docs", "fc": "1", "fid": "f1", "pc": "pc1", "fs": 4, "sha1": hashlib.sha1(lead_b).hexdigest()}]
                        elif m in ("bad_count", "empty_zero"):
                            _send_json_resp(self, 200, {"state": True, "code": 0, "count": st["115_count"], "data": []}); return
                        elif m == "trunc":
                            _send_json_resp(self, 200, {"state": True, "code": 0, "count": 3, "data": ([{"fn": "a.txt", "fc": "1", "fid": "f1", "pc": "pc1", "fs": 10}, {"fn": "b.txt", "fc": "1", "fid": "f2", "pc": "pc2", "fs": 10}] if off == 0 else [])}); return
                        elif m == "bad_entry":
                            items = [st["bad_item"]]
                        else:
                            items = [{"fid": "cid-1", "fn": "Up", "fc": "0"}]
                        _send_json_resp(self, 200, {"state": True, "code": 0, "count": len(items), "data": items}); return
                    _send_json_resp(self, 404, {"code": "NotFound"})

                def do_POST(self) -> None:
                    raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                    if self.path.startswith("/open/upload/init"):
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {"status": 1, "bucket": "bkt", "object": "obj/test.bin", "pick_code": "pc-1", "callback": {"callback": "{}", "callback_var": "{}"}}}); return
                    if "uploads" in self.path:
                        xml = b"<InitiateMultipartUploadResult><UploadId>up-1</UploadId></InitiateMultipartUploadResult>"
                        self.send_response(200); self.send_header("Content-Type", "application/xml"); self.send_header("Content-Length", str(len(xml))); self.end_headers(); self.wfile.write(xml); return
                    if "uploadId=up-1" in self.path:
                        st["xml_bodies"].append(raw)
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {"file_id": "fid-1"}}); return
                    if self.path == "/open/folder/get_info":
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {"file_id": "cid-r"}}); return
                    if self.path == "/open/ufile/downurl":
                        suf = "lead" if "pc1" in raw.decode("utf-8") else "plain"
                        fid = "f1" if suf == "lead" else "f2"
                        sh = hashlib.sha1(lead_b if suf == "lead" else plain_b).hexdigest()
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {fid: {"url": f"{st['url']}/cdn/{suf}", "sha1": sh}}}); return
                    body = json.loads(raw.decode("utf-8") or "{}")
                    if self.path == "/oauth/authorize/qrcode":
                        _send_json_resp(self, 200, {"sid": "ali-s", "qrCodeUrl": "https://openapi.alipan.com/qr/s", "expires_in": 300})
                    elif self.path == "/oauth/access_token":
                        _send_json_resp(self, 200, {"access_token": "ali-t", "refresh_token": "ali-r", "expires_in": 7200})
                    elif self.path == "/adrive/v1.0/user/getDriveInfo":
                        _send_json_resp(self, 200, {"user_id": "ali-owner", "nick_name": "Combined", "default_drive_id": "drv-1"})
                    elif self.path == "/adrive/v1.0/openFile/get_by_path":
                        _send_json_resp(self, 200, {"file_id": "ali-root", "type": "folder"})
                    elif self.path == "/adrive/v1.0/openFile/list":
                        pid, m = body.get("parent_file_id"), st["ali_mode"]
                        if m == "cjk":
                            if pid == "ali-root":
                                _send_json_resp(self, 200, {"items": list(st["cjk_items"]), "next_marker": ""})
                            elif pid == "fld-sub-a":
                                _send_json_resp(self, 200, {"items": [{"file_id": "fid-slash", "name": "b.bin", "type": "file", "size": len(slash_b)}], "next_marker": ""})
                            else:
                                _send_json_resp(self, 200, {"items": [], "next_marker": ""})
                        elif m == "json":
                            _send_json_resp(self, 200, {"items": [{"file_id": "fid-json", "name": "draft.json", "type": "file", "size": len(json_doc), "content_hash_name": "sha1", "content_hash": hashlib.sha1(json_doc).hexdigest()}], "next_marker": ""})
                        elif m == "autorename":
                            _send_json_resp(self, 200, {"items": [{"file_id": "dir-sync", "name": "Sync", "type": "folder"}], "next_marker": ""} if pid == "root" else {"items": list(st["remote_files"]), "next_marker": ""})
                        elif m == "spaces":
                            _send_json_resp(self, 200, {"items": [{"name": " report.txt", "file_id": "af1", "type": "file", "size": 4, "content_hash_name": "sha1", "content_hash": hashlib.sha1(lead_b).hexdigest()}, {"name": "report.txt", "file_id": "af2", "type": "file", "size": 4, "content_hash_name": "sha1", "content_hash": hashlib.sha1(plain_b).hexdigest()}], "next_marker": ""})
                        elif m == "dup":
                            _send_json_resp(self, 200, {"items": [{"name": "dup.txt", "file_id": "af1", "type": "file", "size": 4, "content_hash_name": "sha1", "content_hash": hashlib.sha1(lead_b).hexdigest()}, {"name": "dup.txt", "file_id": "af2", "type": "file", "size": 4, "content_hash_name": "sha1", "content_hash": hashlib.sha1(plain_b).hexdigest()}], "next_marker": ""})
                        elif m == "bad_entry":
                            _send_json_resp(self, 200, {"items": [st["bad_item"]], "next_marker": ""})
                    elif self.path == "/adrive/v1.0/openFile/getDownloadUrl":
                        fid = str(body.get("file_id") or "")
                        suf = "lead" if fid == "af1" else ("plain" if fid == "af2" else fid)
                        _send_json_resp(self, 200, {"url": f"{st['url']}/cdn/{suf}"})
                    elif self.path == "/adrive/v1.0/openFile/create":
                        if body.get("type") == "folder":
                            _send_json_resp(self, 200, {"file_id": "dir-sync", "file_name": body.get("name")}); return
                        req_n = str(body.get("name") or "notes.txt")
                        exist = {f["name"] for f in st["remote_files"]}
                        act_n = req_n
                        if act_n in exist and body.get("check_name_mode") == "auto_rename":
                            stem, dot, ext = req_n.partition("."); n = 1
                            while act_n in exist:
                                act_n = f"{stem} ({n}){dot}{ext}"; n += 1
                        fid = f"fid-{len(st['remote_files']) + len(st['pending_up']) + 1}"
                        uid = f"up-{fid}"
                        st["pending_up"][uid] = {"file_id": fid, "name": act_n, "size": int(body.get("size") or 0), "sha1": str(body.get("content_hash") or "").upper(), "buf": bytearray()}
                        _send_json_resp(self, 200, {"file_id": fid, "upload_id": uid, "file_name": act_n, "rapid_upload": False, "part_info_list": [{"part_number": 1, "upload_url": f"{st['url']}/upload/{uid}"}]})
                    elif self.path == "/adrive/v1.0/openFile/complete":
                        meta = st["pending_up"].pop(str(body.get("upload_id") or ""))
                        entry = {"file_id": meta["file_id"], "name": meta["name"], "type": "file", "size": meta["size"], "content_hash_name": "sha1", "content_hash": meta["sha1"]}
                        st["remote_files"].append(entry)
                        _send_json_resp(self, 200, entry)
                    else:
                        _send_json_resp(self, 404, {"code": "NotFound"})

            srv = ThreadingHTTPServer(("127.0.0.1", 0), CombinedCloudHandler)
            st["url"] = f"http://127.0.0.1:{srv.server_address[1]}"
            start_test_server(srv)
            try:
                gw = RealHttpCloudProviderGateway(timeout_sec=4.0, api_base_overrides={"aliyundrivesync": st["url"], "115sync": st["url"]})
                a115 = Open115TransferAdapter(api_base=st["url"], timeout_sec=4.0, part_bytes=65536, map_http_error=RealHttpCloudProviderGateway._map_http_error)
                aali = AliyunDriveOpenTransferAdapter(api_base=st["url"], timeout_sec=4.0, part_bytes=65536, map_http_error=RealHttpCloudProviderGateway._map_http_error)

                with self.subTest("115_xml_etag_escape_and_bad_int_guard"):
                    up_src = root / "up-115"; up_src.mkdir(); (up_src / "test.bin").write_bytes(b"PAYLOAD-123")
                    led115 = root / "led-115"; led115.mkdir()
                    self.assertTrue(a115.execute_upload(access_token="t", host_nas_dir=up_src, cloud_path="/Up", resume_offset_bytes=0, progress_callback=lambda *_: True, upload_state_factory=lambda k: led115 / f"{k}.json")["completed"])
                    self.assertIn(b"&amp;&lt;1&gt;", st["xml_bodies"][0])
                    self.assertEqual(ET.fromstring(st["xml_bodies"][0]).findtext("./Part/ETag"), '"etag&<1>"')
                    st["bad_int"] = True
                    with self.assertRaises(CloudProviderError) as ctx_bi:
                        a115._list_children("t", "cid-r")
                    self.assertEqual(ctx_bi.exception.reason, "provider_error")
                    st["bad_int"] = False

                with self.subTest("alipan_cjk_partial_isolation_and_draft_json"):
                    st["ali_mode"] = "cjk"
                    bali = CloudSyncBackend(provider_id="aliyundrivesync", state_dir=root / "cjk-st", pool_mount=pool_mount, owner_id="u10001", gateway=gw)
                    try:
                        bali.verify_and_save_app_id("cjk-app-1"); bali.poll_qr_session()
                        t_cjk = bali.create_task(name="中文防碰撞", direction="download", nas_path="/nas/pool0/u10001/data/DocsCJK", cloud_path="/Festival", schedule="manual")
                        p_s = bali.create_tracked_partial_artifact(task_id=t_cjk["id"], filename="a/b.bin", content=b"1", in_nas_dir=True)
                        p_u = bali.create_tracked_partial_artifact(task_id=t_cjk["id"], filename="a_b.bin", content=b"2", in_nas_dir=True)
                        self.assertNotEqual(p_s, p_u); p_s.unlink(); p_u.unlink()
                        bali.mutate_task(task_id=t_cjk["id"], action="run_now")
                        self.assertTrue(st["mid_ent"].wait(timeout=4.0))
                        docs_cjk = pool_mount / "u10001" / "data" / "DocsCJK"
                        self.assertTrue(_wait_until(lambda: any(p.is_file() and p.stat().st_size >= 65536 for p in docs_cjk.glob(".*.part")), 2.5))
                        bali.mutate_task(task_id=t_cjk["id"], action="pause")
                        time.sleep(0.1); st["mid_rel"].set(); time.sleep(0.05)
                        bali.create_tracked_partial_artifact(task_id=t_cjk["id"], filename="元旦.bin", content=b"Z" * 65536, in_nas_dir=True)
                        st["cjk_items"] = [
                            {"file_id": "fid-yuandan", "name": "元旦.bin", "type": "file", "size": len(yuandan_b), "content_hash_name": "crc64", "content_hash": "99"},
                            {"file_id": "fid-chunjie", "name": "春节.bin", "type": "file", "size": len(chunjie_b), "content_hash_name": "crc64", "content_hash": "12"},
                            {"file_id": "fld-sub-a", "name": "a", "type": "folder"},
                            {"file_id": "fid-under", "name": "a_b.bin", "type": "file", "size": len(under_b)},
                        ]
                        bali.mutate_task(task_id=t_cjk["id"], action="resume")
                        self.assertTrue(_wait_until(lambda: next(t for t in bali.get_status()["tasks"] if t["id"] == t_cjk["id"])["serverConfirmedCompleted"], 5.0))
                        self.assertEqual((st["range_by_fid"]["fid-yuandan"], (docs_cjk / "元旦.bin").read_bytes()), ([""], yuandan_b))
                        self.assertIn("bytes=65536-", st["range_by_fid"]["fid-chunjie"])
                        self.assertEqual(((docs_cjk / "春节.bin").read_bytes(), (docs_cjk / "a" / "b.bin").read_bytes(), (docs_cjk / "a_b.bin").read_bytes()), (chunjie_b, slash_b, under_b))

                        st["ali_mode"] = "json"
                        t_js = bali.create_task(name="JSON", direction="download", nas_path="/nas/pool0/u10001/data/DocsJSON", cloud_path="/Cfg", schedule="manual")
                        bali.mutate_task(task_id=t_js["id"], action="run_now")
                        self.assertTrue(_wait_until(lambda: next(t for t in bali.get_status()["tasks"] if t["id"] == t_js["id"])["serverConfirmedCompleted"], 4.0))
                        self.assertEqual((pool_mount / "u10001" / "data" / "DocsJSON" / "draft.json").read_bytes(), json_doc)
                    finally:
                        st["mid_rel"].set()
                        bali.close()

                with self.subTest("alipan_auto_rename_file_id_dedup"):
                    st["ali_mode"] = "autorename"
                    st_ar = root / "ali-ar-st"; st_ar.mkdir()
                    note_f = pool_mount / "u10001" / "data" / "AutoRenameDocs" / "notes.txt"
                    run_ar = lambda: gw.execute_resumable_sync(provider_id="aliyundrivesync", app_id="a", access_token="ali-t", direction="upload", host_nas_dir=note_f.parent, cloud_path="/Sync", resume_offset_bytes=0, partial_file_factory=lambda n: st_ar / n, progress_callback=lambda *_: True, upload_state_factory=lambda k: st_ar / f"{k}.json")
                    run_ar()
                    self.assertEqual([f["name"] for f in st["remote_files"]], ["notes.txt"])
                    note_f.write_bytes(b"v2-notes-updated"); run_ar(); run_ar(); run_ar()
                    self.assertEqual([f["name"] for f in st["remote_files"]], ["notes.txt", "notes (1).txt"])
                    st["remote_files"][:] = [f for f in st["remote_files"] if f["file_id"] != "fid-2"]
                    run_ar()
                    self.assertEqual([f["name"] for f in st["remote_files"]], ["notes.txt", "notes (1).txt"])

                with self.subTest("spaces_path_conflict_and_ledger_preservation"):
                    st["115_mode"], st["ali_mode"] = "spaces", "spaces"
                    for idx, (adp, tok) in enumerate(((a115, "t115"), (aali, "tali"))):
                        d_dst, p_dst = root / f"sp-d-{idx}", root / f"sp-p-{idx}"
                        d_dst.mkdir(); p_dst.mkdir()
                        res_sp = adp.execute_download(access_token=tok, host_nas_dir=d_dst, cloud_path="/Docs", resume_offset_bytes=0, partial_file_factory=lambda r, pd=p_dst: pd / (hashlib.sha1(r.encode()).hexdigest()[:12] + ".part"), progress_callback=lambda *_: True, upload_state_factory=lambda k, pd=p_dst: pd / f"{hashlib.sha1(k.encode()).hexdigest()[:12]}.json")
                        self.assertEqual((res_sp, (d_dst / " report.txt").read_bytes(), (d_dst / "report.txt").read_bytes()), ({"completed": True, "transferredBytes": 8}, lead_b, plain_b))

                    for m115 in ("dup", "fld_vs_file"):
                        st["115_mode"] = m115
                        with self.assertRaises(SecurityBoundaryError) as ctx_c:
                            a115.execute_download(access_token="t115", host_nas_dir=root / "sp-d-0", cloud_path="/Docs", resume_offset_bytes=0, partial_file_factory=lambda r: root / "sp-p-0" / f"{r}.p", progress_callback=lambda *_: True, upload_state_factory=lambda k: root / "sp-p-0" / f"{k}.j")
                        self.assertEqual(ctx_c.exception.code, "CLOUD_PATH_CONFLICT")
                    st["ali_mode"] = "dup"
                    with self.assertRaises(SecurityBoundaryError) as ctx_ac:
                        aali.execute_download(access_token="tali", host_nas_dir=root / "sp-d-1", cloud_path="/Docs", resume_offset_bytes=0, partial_file_factory=lambda r: root / "sp-p-1" / f"{r}.p", progress_callback=lambda *_: True, upload_state_factory=lambda k: root / "sp-p-1" / f"{k}.j")
                    self.assertEqual(ctx_ac.exception.code, "CLOUD_PATH_CONFLICT")

                    guard = TransferIoGuard()
                    led_g = root / "led-guard"; led_g.mkdir()
                    fac_g = lambda k: led_g / f"{k}.json"
                    exp_comp = {"keep.txt": {"size": 4, "sha1": "a" * 40}}
                    self.assertTrue(guard.save_transfer_ledger({"direction": "download", "completedFiles": exp_comp}, upload_state_factory=fac_g))
                    empty_dst = root / "empty-dst"; empty_dst.mkdir()

                    st["115_mode"] = "bad_count"
                    for bad_c in (2, None, "", "0.5", -1, True):
                        st["115_count"] = bad_c
                        with self.assertRaises(CloudProviderError) as ctx_bc:
                            a115.execute_download(access_token="t115", host_nas_dir=empty_dst, cloud_path="/Root", resume_offset_bytes=0, progress_callback=lambda *_: True, upload_state_factory=fac_g, partial_file_factory=lambda k: root / f"{k}.part", io_guard=guard)
                        self.assertEqual((ctx_bc.exception.reason, guard.read_transfer_ledger(upload_state_factory=fac_g).get("completedFiles")), ("provider_error", exp_comp))
                    st["115_mode"] = "trunc"
                    with self.assertRaises(CloudProviderError):
                        a115._list_children("t115", "cid-r")

                    st["115_mode"] = "bad_entry"
                    for bad_115 in ({"fn": "d.txt", "fid": "f1", "pc": "p1", "fs": 10}, {"fn": "d.txt", "fc": "2", "fid": "f1", "pc": "p1", "fs": 10}, {"fn": "d.txt", "fc": True, "fid": "f1", "pc": "p1", "fs": 10}):
                        st["bad_item"] = bad_115
                        with self.assertRaises(CloudProviderError):
                            a115.execute_download(access_token="t115", host_nas_dir=empty_dst, cloud_path="/Root", resume_offset_bytes=0, progress_callback=lambda *_: True, upload_state_factory=fac_g, partial_file_factory=lambda k: root / f"{k}.part", io_guard=guard)
                        self.assertEqual(guard.read_transfer_ledger(upload_state_factory=fac_g).get("completedFiles"), exp_comp)
                    st["ali_mode"] = "bad_entry"
                    for bad_ali in ({"name": "d.txt", "file_id": "a1", "size": 10}, {"name": "d.txt", "file_id": "a1", "type": "symlink", "size": 10}, "not-a-dict"):
                        st["bad_item"] = bad_ali
                        with self.assertRaises(CloudProviderError):
                            aali.execute_download(access_token="tali", host_nas_dir=empty_dst, cloud_path="/Root", resume_offset_bytes=0, progress_callback=lambda *_: True, upload_state_factory=fac_g, partial_file_factory=lambda k: root / f"{k}.part", io_guard=guard)
                        self.assertEqual(guard.read_transfer_ledger(upload_state_factory=fac_g).get("completedFiles"), exp_comp)

                    st["115_mode"], st["115_count"] = "empty_zero", "0"
                    self.assertEqual(a115.execute_download(access_token="t115", host_nas_dir=empty_dst, cloud_path="/Root", resume_offset_bytes=0, progress_callback=lambda *_: True, upload_state_factory=fac_g, partial_file_factory=lambda k: root / f"{k}.part", io_guard=guard), {"completed": True, "transferredBytes": 0})
                    self.assertEqual(guard.read_transfer_ledger(upload_state_factory=fac_g), {})
            finally:
                srv.shutdown()
                srv.server_close()

    def test_token_auto_refresh_and_concurrent_single_use_serialization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            docs = pool_mount / "u10001" / "data" / "Documents"
            docs.mkdir(parents=True)
            (docs / "doc.txt").write_bytes(b"refresh-payload")

            now_sec = [1_795_300_000.0]
            s: dict[str, Any] = {
                "acc115": "115-t1", "ref115": "115-r1", "allow115": True, "calls115": [],
                "accali": "ali-t1", "consumed_ali": set(), "ali_calls": [], "ali_outage": False,
                "gate_ent": threading.Event(), "gate_rel": threading.Event(), "use_gate": False,
            }

            class RefreshHandler(BaseHTTPRequestHandler):
                def log_message(self, *_a: Any) -> None:
                    return

                def do_GET(self) -> None:
                    p = urllib.parse.urlsplit(self.path).path
                    if p == "/get/status/":
                        _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"status": 2}})
                    elif p == "/open/user/info":
                        if self.headers.get("Authorization") != f"Bearer {s['acc115']}":
                            _send_json_resp(self, 401, {"state": 0, "code": 40140125, "message": "expired"})
                        else:
                            _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"user_id": "u115-r", "user_name": "115续期"}})
                    elif p.startswith("/oauth/qrcode/") and p.endswith("/status"):
                        _send_json_resp(self, 200, {"status": "LoginSuccess", "authCode": "ali-c"})
                    else:
                        _send_json_resp(self, 404, {})

                def do_POST(self) -> None:
                    raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8")
                    if self.path == "/open/authDeviceCode":
                        _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"uid": "u115-r-qr", "time": 1, "sign": "s", "qrcode": "https://qrcode.115.com/r", "expires_in": 300}})
                    elif self.path == "/open/deviceCodeToToken":
                        _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"access_token": s["acc115"], "refresh_token": s["ref115"], "expires_in": 7200}})
                    elif self.path == "/open/refreshToken":
                        got = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}.get("refresh_token", "")
                        s["calls115"].append(got)
                        if not s["allow115"] or got != s["ref115"]:
                            _send_json_resp(self, 200, {"state": 0, "code": 40140116, "message": "expired", "data": {}})
                        else:
                            s["acc115"], s["ref115"] = "115-t2", "115-r2"
                            _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"access_token": s["acc115"], "refresh_token": s["ref115"], "expires_in": 7200}})
                    elif self.path in ("/open/folder/get_info", "/open/upload/init"):
                        if self.headers.get("Authorization") != f"Bearer {s['acc115']}":
                            _send_json_resp(self, 200, {"state": 0, "code": 40140125, "message": "expired"})
                        elif self.path == "/open/folder/get_info":
                            _send_json_resp(self, 200, {"state": True, "code": 0, "data": {"file_id": "cid-r"}})
                        else:
                            _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"status": 2}})
                    else:
                        body = json.loads(raw or "{}")
                        if self.path == "/oauth/authorize/qrcode":
                            _send_json_resp(self, 200, {"sid": "ali-r-s", "qrCodeUrl": "https://openapi.alipan.com/qr/r", "expires_in": 300})
                        elif self.path == "/oauth/access_token":
                            if body.get("grant_type") == "refresh_token":
                                rt = str(body.get("refresh_token") or "")
                                s["ali_calls"].append(rt)
                                if s["ali_outage"]:
                                    _send_json_resp(self, 503, {"message": "down"}); return
                                if rt in s["consumed_ali"] or rt != "ali-r1":
                                    _send_json_resp(self, 401, {"code": "AccessTokenInvalid", "message": "replayed"}); return
                                s["consumed_ali"].add(rt)
                                if s["use_gate"]:
                                    s["gate_ent"].set(); s["gate_rel"].wait(timeout=4.0)
                                s["accali"] = "ali-t2"
                                _send_json_resp(self, 200, {"access_token": "ali-t2", "refresh_token": "ali-r2", "expires_in": 7200})
                            else:
                                _send_json_resp(self, 200, {"access_token": s["accali"], "refresh_token": "ali-r1", "expires_in": 7200})
                        elif self.path == "/adrive/v1.0/user/getDriveInfo":
                            if self.headers.get("Authorization") != f"Bearer {s['accali']}":
                                _send_json_resp(self, 401, {"code": "AccessTokenInvalid"})
                            else:
                                _send_json_resp(self, 200, {"user_id": "uali-r", "nick_name": "阿里续期", "default_drive_id": "drv-r"})
                        elif self.path == "/adrive/v1.0/openFile/create":
                            if self.headers.get("Authorization") != f"Bearer {s['accali']}":
                                _send_json_resp(self, 401, {"code": "AccessTokenInvalid"})
                            elif body.get("type") == "folder":
                                _send_json_resp(self, 200, {"file_id": "fld-r", "type": "folder"})
                            else:
                                _send_json_resp(self, 200, {"file_id": "fid-r", "rapid_upload": True})
                        else:
                            _send_json_resp(self, 404, {})

            srv = ThreadingHTTPServer(("127.0.0.1", 0), RefreshHandler)
            srv_u = f"http://127.0.0.1:{srv.server_address[1]}"
            start_test_server(srv)
            try:
                with self.subTest("115_auto_refresh_and_revoked_scheduler_stop"):
                    b115 = CloudSyncBackend(provider_id="115sync", state_dir=root / "r115", pool_mount=pool_mount, owner_id="u10001", gateway=RealHttpCloudProviderGateway(timeout_sec=4.0, api_base_overrides={"115sync": srv_u, "115sync_qrcode": srv_u}), wall_clock=lambda: now_sec[0], start_workers=True, scheduler_poll_sec=0.04)
                    try:
                        b115.verify_and_save_app_id("115-r"); b115.poll_qr_session()
                        t115 = b115.create_task(name="R115", direction="upload", nas_path="/nas/pool0/u10001/data/Documents", cloud_path="/R115", schedule="1h")
                        s["acc115"] = "expired-v1"
                        now_sec[0] += 3601.0
                        self.assertTrue(_wait_until(lambda: next(t for t in b115.get_status()["tasks"] if t["id"] == t115["id"])["serverConfirmedCompleted"], 4.0))
                        self.assertEqual((b115.get_status()["phase"], s["calls115"]), ("connected", ["115-r1"]))
                        s["allow115"], s["acc115"] = False, "revoked"
                        st_rev = b115.check_connection_health()
                        self.assertEqual((st_rev["phase"], st_rev["exceptionType"], b115.tick_scheduler()), ("exception", "auth_expired", []))
                        reauth = b115.start_qr_session()
                        self.assertEqual((reauth["phase"], reauth["exceptionType"]), ("qr_connecting", "auth_expired"))
                        self.assertEqual(b115.tick_scheduler(), [])
                    finally:
                        b115.close()

                with self.subTest("alipan_outage_recovery_and_concurrent_refresh_serialization"):
                    s["use_gate"], s["ali_outage"] = True, True
                    bali = CloudSyncBackend(provider_id="aliyundrivesync", state_dir=root / "rali", pool_mount=pool_mount, owner_id="u10001", gateway=RealHttpCloudProviderGateway(timeout_sec=4.0, api_base_overrides={"aliyundrivesync": srv_u}), wall_clock=lambda: now_sec[0], start_workers=True, scheduler_poll_sec=0.05)
                    try:
                        bali.verify_and_save_app_id("ali-r"); bali.poll_qr_session()
                        ta = bali.create_task(name="RAli", direction="upload", nas_path="/nas/pool0/u10001/data/Documents", cloud_path="/RAli", schedule="1h")
                        s["accali"] = "invalidated-ali"
                        st_o = bali.check_connection_health()
                        self.assertEqual((st_o["phase"], st_o["exceptionType"], len(s["ali_calls"])), ("exception", "network_unreachable", 1))
                        s["ali_outage"] = False
                        s["ali_calls"].clear()
                        h_res: list[dict[str, Any]] = []
                        now_sec[0] += 3601.0
                        th_h = threading.Thread(target=lambda: h_res.append(bali.check_connection_health()), daemon=True)
                        self.assertTrue(s["gate_ent"].wait(timeout=3.0))
                        th_h.start()
                        time.sleep(0.08)
                        s["gate_rel"].set()
                        th_h.join(timeout=4.0)
                        self.assertTrue(_wait_until(lambda: next(t for t in bali.get_status()["tasks"] if t["id"] == ta["id"])["serverConfirmedCompleted"], 4.0))
                        self.assertEqual((s["ali_calls"], bali.get_status()["exceptionType"], h_res[0]["exceptionType"]), (["ali-r1"], None, None))
                    finally:
                        s["gate_rel"].set()
                        bali.close()
            finally:
                srv.shutdown()
                srv.server_close()

    def test_rotating_refresh_token_persist_failure_survival(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "Documents").mkdir(parents=True)
            now_sec = [1_795_300_000.0]
            st_rot = root / "rot-st"
            fail_wr, valid_acc = [False], {"acc-1"}
            rot_map = {"ref-1": ("acc-2", "ref-2"), "ref-2": ("acc-3", "ref-3")}
            consumed, probes, refs, sync_toks = set(), [], [], []
            sync_ent = threading.Event()
            real_wb = cs_private_io._write_bounded_private_json

            class RotGw(StubCloudGateway):
                def probe_account_health(self, _p: str, _a: str, tok: str) -> dict[str, Any]:
                    probes.append(tok)
                    if tok not in valid_acc:
                        raise CloudProviderError("auth_expired", "expired")
                    return {"ok": True}

                def refresh_access_token(self, _p: str, _a: str, rt: str) -> dict[str, Any]:
                    refs.append(rt)
                    if rt in consumed or rt not in rot_map:
                        raise CloudProviderError("auth_expired", "replayed")
                    consumed.add(rt); na, nr = rot_map[rt]; valid_acc.clear(); valid_acc.add(na)
                    return {"accessToken": na, "refreshToken": nr, "expiresInSec": 7200}

                def execute_resumable_sync(self, **kw: Any) -> dict[str, Any]:
                    tok = kw["access_token"]; sync_toks.append(tok)
                    if tok not in valid_acc:
                        fail_wr[0] = True; sync_ent.set(); raise CloudProviderError("auth_expired", "expired")
                    kw["progress_callback"](100, 1024, True)
                    return {"aborted": False, "completedBytes": 1024, "remoteConfirmed": True}

            rgw = RotGw()
            with mock.patch("shared.plugin_families.cloudsync.backend_core._write_bounded_private_json", side_effect=lambda *a, **k: (_ for _ in ()).throw(OSError("full")) if fail_wr[0] else real_wb(*a, **k)):
                br = CloudSyncBackend(provider_id="115sync", state_dir=st_rot, pool_mount=pool_mount, owner_id="u10001", gateway=rgw, wall_clock=lambda: now_sec[0], start_workers=True, scheduler_poll_sec=60.0)
                try:
                    _connect_stub(br, rgw, account_id="rot-a", access_token="acc-1", refresh_token="ref-1")
                    valid_acc.discard("acc-1"); fail_wr[0] = True
                    with self.assertRaises(SecurityBoundaryError) as ctx_tp:
                        br.check_connection_health()
                    self.assertEqual((ctx_tp.exception.code, ctx_tp.exception.status, br.get_status()["tokenPersistPending"], refs), ("TOKEN_PERSIST_FAILED", 503, True, ["ref-1"]))
                    fail_wr[0] = False
                    st_rec = br.check_connection_health()
                    self.assertEqual((st_rec["tokenPersistPending"], probes[-1], refs), (False, "acc-2", ["ref-1"]))
                    t_rot = br.create_task(name="Rot", direction="download", nas_path="/nas/pool0/u10001/data/Documents", cloud_path="/Rot", schedule="1h")
                    valid_acc.discard("acc-2")
                    br.mutate_task(task_id=t_rot["id"], action="run_now")
                    self.assertTrue(sync_ent.wait(timeout=3.0))
                    self.assertTrue(_wait_until(lambda: br.get_status()["tokenPersistPending"] and br.get_status()["tasks"][0]["status"] == "paused", 3.0))
                    fail_wr[0] = False
                    now_sec[0] += 3605.0
                    br.tick_scheduler()
                    self.assertTrue(_wait_until(lambda: br.get_status()["tasks"][0]["serverConfirmedCompleted"] and not br.get_status()["tokenPersistPending"], 3.0))
                    self.assertEqual((sync_toks[-1], refs), ("acc-3", ["ref-1", "ref-2"]))
                finally:
                    br.close()

            br2 = CloudSyncBackend(provider_id="115sync", state_dir=st_rot, pool_mount=pool_mount, owner_id="u10001", gateway=rgw, start_workers=False)
            try:
                self.assertEqual((br2.check_connection_health()["tokenPersistPending"], probes[-1]), (False, "acc-3"))
            finally:
                br2.close()

    def test_open_part_writer_fifo_closes_fd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            save_root = Path(tmp) / "nas" / "pool0" / "u10001" / "data" / "BigDownloads"
            save_root.mkdir(parents=True)
            guard = TransferIoGuard()
            with guard.open_part_writer(save_root / "c.part", save_root / "c.bin", save_root=save_root, rel_posix="c.bin") as pfh:
                assert pfh is not None
                pfh.write(b"HI"); pfh.seek(0); self.assertEqual(pfh.read(), b"HI")
            opened_f, closed_f = [], []
            o_open, o_close = os.open, os.close
            with (
                mock.patch("shared.plugin_families.cloudsync.io_guard.os.open", side_effect=lambda p, f, m=0o777: (fd := o_open(p, f, m), opened_f.append(fd), fd)[2]),
                mock.patch("shared.plugin_families.cloudsync.io_guard.os.close", side_effect=lambda fd: (closed_f.append(fd), o_close(fd))[1]),
                mock.patch("shared.plugin_families.cloudsync.io_guard.os.fstat", return_value=mock.Mock(st_mode=stat.S_IFIFO | 0o600)),
            ):
                with self.assertRaises(SecurityBoundaryError) as ctx_fifo:
                    with guard.open_part_writer(save_root / "c.part", save_root / "c.bin", save_root=save_root, rel_posix="c.bin"):
                        pass
                self.assertEqual((ctx_fifo.exception.code, closed_f), ("SYMLINK_FORBIDDEN", opened_f))

    def test_pool_staging_coalesced_progress_and_wipe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "MediaLibrary").mkdir(parents=True)
            flash_st = root / "data-emmc" / "115-state"
            stub_gateway = StubCloudGateway()
            bm = CloudSyncBackend(provider_id="115sync", state_dir=flash_st, pool_mount=pool_mount, owner_id="u10001", gateway=stub_gateway, start_workers=False)
            try:
                ep = _connect_stub(bm, stub_gateway, account_id="uid-100")["sessionEpoch"]
                tm = bm.create_task(name="PoolStage", direction="download", nas_path="/nas/pool0/u10001/data/MediaLibrary", cloud_path="/Archive", schedule="manual")
                part_p = bm.create_tracked_partial_artifact(task_id=tm["id"], filename="large.iso", content=b"partial-iso-payload", in_nas_dir=False)
                self.assertTrue(str(part_p.resolve()).startswith(str((pool_mount / ".xiaomi-plugin-hub-staging" / "u10001").resolve())))
                self.assertEqual(list(flash_st.rglob("*.part")), [])

                p_cnt = [0]
                orig_pm = bm._persist_locked
                with mock.patch.object(bm, "_persist_locked", side_effect=lambda: (p_cnt.__setitem__(0, p_cnt[0] + 1), orig_pm())[1]):
                    for step in range(1, 81):
                        self.assertTrue(bm.update_worker_progress(worker_epoch=ep, account_id="uid-100", task_id=tm["id"], percent=min(95, step), offset_bytes=step * 65536))
                self.assertEqual(bm.get_status()["tasks"][0]["checkpointOffsetBytes"], 80 * 65536)
                self.assertLessEqual(p_cnt[0], 2)
                out_w = bm.logout_active_account(wipe_local_data=True, expected_account_id="uid-100", expected_session_epoch=ep)
                self.assertEqual((out_w["reconciliationStatus"], part_p.exists()), ("confirmed_logged_out", False))
            finally:
                bm.close()

    def test_cdn_download_coalesced_flush_range_resume_and_close_persist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "BigDownloads").mkdir(parents=True)
            p4m = (b"4MIB-" * ((4 * 1024 * 1024) // 5 + 1))[: 4 * 1024 * 1024]
            p2m = (b"2MIB-" * ((2 * 1024 * 1024) // 5 + 1))[: 2 * 1024 * 1024]
            act_f = {"name": "big4m.bin", "pay": p4m, "sha1": hashlib.sha1(p4m).hexdigest().upper()}
            mode, mid_ent, rel_st, srv_u = ["fast"], threading.Event(), threading.Event(), [""]
            ranges: list[str] = []

            class CdnHandler(BaseHTTPRequestHandler):
                def log_message(self, *_a: Any) -> None:
                    return

                def do_GET(self) -> None:
                    p = urllib.parse.urlsplit(self.path).path
                    if p == "/open/ufile/files":
                        _send_json_resp(self, 200, {"state": True, "code": 0, "count": 1, "data": [{"fid": "fb", "fc": "1", "fn": act_f["name"], "fs": len(act_f["pay"]), "pc": "pc1", "sha1": act_f["sha1"], "fta": "1"}]})
                    elif p == "/cdn/big":
                        data = act_f["pay"]; rng = self.headers.get("Range", ""); ranges.append(rng)
                        st_off = int(rng.split("=", 1)[1].split("-", 1)[0]) if rng.startswith("bytes=") else 0
                        sl = data[st_off:]
                        self.send_response(206 if st_off > 0 else 200); self.send_header("Content-Type", "application/octet-stream"); self.send_header("Content-Length", str(len(sl)))
                        if st_off > 0:
                            self.send_header("Content-Range", f"bytes {st_off}-{len(data)-1}/{len(data)}")
                        self.end_headers()
                        if mode[0] == "fast":
                            self.wfile.write(sl); return
                        sent = 0
                        while sent < len(sl):
                            try:
                                self.wfile.write(sl[sent : sent + 65536]); self.wfile.flush()
                            except OSError:
                                break
                            sent += 65536
                            if sent >= 512 * 1024:
                                mid_ent.set(); rel_st.wait(timeout=3.0); time.sleep(0.02)
                    else:
                        _send_json_resp(self, 404, {})

                def do_POST(self) -> None:
                    self.rfile.read(int(self.headers.get("Content-Length") or 0))
                    if self.path == "/open/folder/get_info":
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {"file_id": "cid-b"}})
                    elif self.path == "/open/ufile/downurl":
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {"fb": {"file_name": act_f["name"], "file_size": len(act_f["pay"]), "pick_code": "pc1", "sha1": act_f["sha1"], "url": {"url": f"{srv_u[0]}/cdn/big"}}}})

            srv = ThreadingHTTPServer(("127.0.0.1", 0), CdnHandler)
            srv_u[0] = f"http://127.0.0.1:{srv.server_address[1]}"
            start_test_server(srv)
            gw_h = RealHttpCloudProviderGateway(timeout_sec=3.0, api_base_overrides={"115sync": srv_u[0]})
            co_st = root / "co-st"
            b = CloudSyncBackend(provider_id="115sync", state_dir=co_st, pool_mount=pool_mount, owner_id="u10001", gateway=gw_h, start_workers=True, scheduler_poll_sec=60.0)
            try:
                with mock.patch.object(gw_h, "verify_and_start_device_auth", return_value={"qrCodeToken": "q", "qrUrl": "https://115.example/q", "expiresInSec": 180}), mock.patch.object(gw_h, "poll_device_auth", return_value={"status": "authorized", "accountId": "115-big", "accountName": "Big", "accessToken": "tok"}):
                    b.verify_and_save_app_id("115-open-884210"); b.poll_qr_session()

                with self.subTest("4mib_download_coalesces_progress_persists"):
                    t4m = b.create_task(name="4MiB", direction="download", nas_path="/nas/pool0/u10001/data/BigDownloads", cloud_path="/CloudBig", schedule="manual")
                    p_cnts, pr_cnts, pr_pers = [0], [0], [0]
                    op, ou = b._persist_locked, b.update_worker_progress
                    with mock.patch.object(b, "_persist_locked", side_effect=lambda: (p_cnts.__setitem__(0, p_cnts[0] + 1), op())[1]), mock.patch.object(b, "update_worker_progress", side_effect=lambda **kw: (pr_cnts.__setitem__(0, pr_cnts[0] + 1), pr_pers.__setitem__(0, pr_pers[0] + (1 if kw.get("persist", True) else 0)), ou(**kw))[2]):
                        b.mutate_task(task_id=t4m["id"], action="run_now")
                        self.assertTrue(_wait_until(lambda: next(t for t in b.get_status()["tasks"] if t["id"] == t4m["id"])["serverConfirmedCompleted"], 8.0))
                    self.assertGreaterEqual(pr_cnts[0], 64); self.assertLessEqual(pr_pers[0], 4); self.assertLessEqual(p_cnts[0], 12)
                    self.assertEqual((pool_mount / "u10001" / "data" / "BigDownloads" / "big4m.bin").read_bytes(), p4m)

                with self.subTest("mid_transfer_pause_and_range_resume"):
                    act_f = {"name": "big2m_p.bin", "pay": p2m, "sha1": hashlib.sha1(p2m).hexdigest().upper()}
                    mode[0] = "pause_mid"; mid_ent.clear(); rel_st.clear(); ranges.clear()
                    tp = b.create_task(name="2MiB-P", direction="download", nas_path="/nas/pool0/u10001/data/BigDownloads", cloud_path="/CP", schedule="manual")
                    b.mutate_task(task_id=tp["id"], action="run_now")
                    self.assertTrue(mid_ent.wait(timeout=4.0))
                    self.assertTrue(_wait_until(lambda: next(t for t in b.get_status()["tasks"] if t["id"] == tp["id"])["checkpointOffsetBytes"] >= 512 * 1024, 3.0))
                    b.mutate_task(task_id=tp["id"], action="pause"); rel_st.set()
                    pv = next(t for t in b.get_status()["tasks"] if t["id"] == tp["id"])
                    self.assertEqual(pv["status"], "paused")
                    mode[0] = "fast"; b.mutate_task(task_id=tp["id"], action="resume")
                    self.assertTrue(_wait_until(lambda: next(t for t in b.get_status()["tasks"] if t["id"] == tp["id"])["serverConfirmedCompleted"], 8.0))
                    self.assertTrue(any(pv["checkpointOffsetBytes"] <= int(r.split("=")[1].split("-")[0]) < len(p2m) for r in ranges if r.startswith("bytes=")))

                with self.subTest("graceful_close_flushes_dirty_checkpoint"):
                    act_f = {"name": "big2m_c.bin", "pay": p2m, "sha1": hashlib.sha1(p2m).hexdigest().upper()}
                    mode[0] = "close_mid"; mid_ent.clear(); rel_st.clear()
                    tc = b.create_task(name="2MiB-C", direction="download", nas_path="/nas/pool0/u10001/data/BigDownloads", cloud_path="/CC", schedule="manual")
                    b.mutate_task(task_id=tc["id"], action="run_now")
                    self.assertTrue(mid_ent.wait(timeout=4.0))
                    self.assertTrue(_wait_until(lambda: next(t for t in b.get_status()["tasks"] if t["id"] == tc["id"])["checkpointOffsetBytes"] >= 512 * 1024, 3.0))
                    rel_st.set(); b.close()
                    br = CloudSyncBackend(provider_id="115sync", state_dir=co_st, pool_mount=pool_mount, owner_id="u10001", gateway=gw_h, start_workers=False)
                    try:
                        rt = next(t for t in br.get_status()["tasks"] if t["id"] == tc["id"])
                        self.assertEqual(rt["status"], "paused"); self.assertGreaterEqual(rt["checkpointOffsetBytes"], 512 * 1024)
                    finally:
                        br.close()
            finally:
                rel_st.set(); b.close(); srv.shutdown(); srv.server_close()
