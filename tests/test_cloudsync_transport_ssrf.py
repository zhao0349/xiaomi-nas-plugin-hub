"""CloudSync SSRF DNS pinning, redirect guards, CDN range resume, and FIFO open safety tests."""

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


class CloudSyncTransportSsrfTest(unittest.TestCase):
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
            gw_h = make_real_gateway(timeout_sec=3.0, api_base_overrides={"115sync": srv_u[0]})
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


    def test_transfer_url_oss_validators_and_error_mapper(self) -> None:
        with self.subTest("transfer_url_and_dns_ssrf_guards"):
            for bad_u in ("http://127.0.0.1/a", "http://127.0.0.1:2375/c", "https://localhost/a", "http://[::1]/a", "http://169.254.169.254/latest", "http://10.0.0.1/a", "http://192.168.1.1/a", "http://172.16.0.5/a", "http://[::ffff:127.0.0.1]/a", "http://[64:ff9b:1::7f00:1]/a", "http://[64:ff9b:1::a9fe:a9fe]/a", "http://0177.0.0.1/a", "http://2130706433/a", "https://user:pass@93.184.216.34/a"):
                with self.assertRaises(CloudProviderError, msg=bad_u):
                    _validate_provider_transfer_url(bad_u, context="ssrf")
            with mock.patch("shared.plugin_families.cloudsync.transport.socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.10.0.5", 443))]):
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
                mock.patch("shared.plugin_families.cloudsync.transport.socket.getaddrinfo", side_effect=lambda h, p, *_a, **_k: (dns_hosts.append(h), [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34" if len(dns_hosts) == 1 else "127.0.0.1", p))])[1]),
                mock.patch("shared.plugin_families.cloudsync.transport.socket.socket", side_effect=lambda *_a, **_k: FakeSock(f"HTTP/1.1 200 OK\r\nContent-Length: {len(pay_pin)}\r\n\r\n".encode("ascii") + pay_pin, addrs, sent)),
            ):
                dest = Path(tmp) / "p.bin"
                self.assertIsNone(_stream_download_with_range_and_verify(dl_url="http://cdn.rebind.example/f", dl_headers={}, save_root=Path(tmp), rel_posix="p.bin", dest_file=dest, part_path=Path(tmp) / "p.part", expected_size=len(pay_pin), expected_sha1_lower=hashlib.sha1(pay_pin).hexdigest(), local_start=0, global_cursor=0, total_bytes=len(pay_pin), timeout_sec=2.0, progress_callback=lambda *_: True, map_http_error=RealHttpCloudProviderGateway._map_http_error))
                self.assertEqual((dest.read_bytes(), dns_hosts, addrs), (pay_pin, ["cdn.rebind.example"], [("93.184.216.34", 80)]))
                self.assertIn(b"Host: cdn.rebind.example\r\n", b"".join(sent))

        with self.subTest("redirect_pins_hop2_and_blocks_proxy_or_scheme_bypass"):
            rd_dns, rd_addrs, rd_sent = [], [], []
            sq = iter([b"HTTP/1.1 302 Found\r\nLocation: http://hop2.example/fin\r\nContent-Length: 0\r\n\r\n", b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nhop2"])
            with (
                mock.patch("shared.plugin_families.cloudsync.transport.socket.getaddrinfo", side_effect=lambda h, p, *_a, **_k: (rd_dns.append(h), [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34" if h == "hop1.example" else "93.184.216.35", p))])[1]),
                mock.patch("shared.plugin_families.cloudsync.transport.socket.socket", side_effect=lambda *_a, **_k: FakeSock(next(sq), rd_addrs, rd_sent)),
            ):
                with _urlopen_transfer(urllib.request.Request("http://hop1.example/s"), timeout=2.0) as rh:
                    self.assertEqual(rh.read(), b"hop2")
            self.assertEqual((rd_dns, rd_addrs), (["hop1.example", "hop2.example"], [("93.184.216.34", 80), ("93.184.216.35", 80)]))
            self.assertIn(b"Host: hop2.example\r\n", rd_sent[1])

            px_addrs: list[Any] = []
            with (
                mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:8888", "http_proxy": "http://127.0.0.1:8888"}),
                mock.patch("shared.plugin_families.cloudsync.transport.socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))]),
                mock.patch("shared.plugin_families.cloudsync.transport.socket.socket", side_effect=lambda *_a, **_k: FakeSock(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok", px_addrs, [])),
            ):
                with _urlopen_transfer(urllib.request.Request("http://direct.example/ok"), timeout=2.0, opener=_build_transfer_opener()) as rn:
                    self.assertEqual((rn.read(), px_addrs), (b"ok", [("93.184.216.34", 80)]))

            u_calls: list[str] = []
            with mock.patch("shared.plugin_families.cloudsync.transport.urllib.request.urlopen", side_effect=lambda r, **_k: u_calls.append(r.full_url)):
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
            gw_c = make_real_gateway(timeout_sec=2.0, api_base_overrides={"115sync": cb, "115sync_qrcode": cb, "aliyundrivesync": cb})
            with self.assertRaises(CloudProviderError):
                gw_c.verify_and_start_device_auth("115sync", "app-1")
            self.assertEqual(hits, [])
        finally:
            red_srv.shutdown(); red_srv.server_close()
            sec_srv.shutdown(); sec_srv.server_close()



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
            real_wb = cs_policy._write_bounded_private_json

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
            with mock.patch("shared.plugin_families.cloudsync.backend._write_bounded_private_json", side_effect=lambda *a, **k: (_ for _ in ()).throw(OSError("full")) if fail_wr[0] else real_wb(*a, **k)):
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

if __name__ == "__main__":
    unittest.main()
