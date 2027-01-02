"""Isolated 115 OpenAPI driver upload, download, and stat identity tests."""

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


class CloudSyncDriver115Test(unittest.TestCase):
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
                gw = make_real_gateway(timeout_sec=4.0, api_base_overrides={"aliyundrivesync": st["url"], "115sync": st["url"]})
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

            real_hash = cs_files._compute_file_sha1_and_pre128k_upper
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
                    u115_upload,
                    "_build_oss_v1_url_and_headers",
                    side_effect=lambda **kw: (
                        f"https://{kw['bucket']}.oss.invalid/{kw['object_key']}"
                        + (f"?{kw['subresource']}" if kw.get("subresource") else ""),
                        {},
                    ),
                ),
                patch.object(u115_upload, "_urlopen_transfer", side_effect=urlopen_transfer),
                patch.object(u115_upload, "_compute_file_sha1_and_pre128k_upper", wraps=real_hash) as hash_spy,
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


if __name__ == "__main__":
    unittest.main()
