"""End-to-end tests for MiCloudBackup MiPush protocol, listener, and realtime push manager."""

from __future__ import annotations

import contextlib
import email.message
import errno
import hashlib
import io
import json
import os
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from unittest import mock

try:
    from .micloudbackup_test_support import (
        BACKEND_DIR,
        DataPoolSandbox,
        REPO_ROOT,
        SecurityBoundaryError,
        _FakeMiCloudClient,
        _encrypt_record_key_be,
        _fast_sqlite_ledgers,
        _isolated_micloud_fixture,
        _make_fake_response,
        _setup_fast_sqlite_ledgers,
        audio_meta,
        auth,
        crypto_openssl,
        e2ee,
        exif,
        gallery,
        ledger,
        make_text_e2ee_payload,
        mcb_app,
        mipush,
        paths,
        recorder,
        service,
        xiaomi_auth,
        xmp,
    )
except ImportError:
    from micloudbackup_test_support import (
        BACKEND_DIR,
        DataPoolSandbox,
        REPO_ROOT,
        SecurityBoundaryError,
        _FakeMiCloudClient,
        _encrypt_record_key_be,
        _fast_sqlite_ledgers,
        _isolated_micloud_fixture,
        _make_fake_response,
        _setup_fast_sqlite_ledgers,
        audio_meta,
        auth,
        crypto_openssl,
        e2ee,
        exif,
        gallery,
        ledger,
        make_text_e2ee_payload,
        mcb_app,
        mipush,
        paths,
        recorder,
        service,
        xiaomi_auth,
        xmp,
    )


class MiCloudBackupE2EMiPushRealtimeTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        _setup_fast_sqlite_ledgers(self)

    def test_mipush_protocol_framing_xml_and_gslb_guard(self) -> None:
        # Protobuf round-trip & XIAOMI-PASS deterministic signature
        hdr = mipush.encode_client_header(2, 1234567890, "wb_dev", "CBIND", "abcde_1")
        parsed = mipush.decode_client_header(hdr)
        self.assertEqual(parsed["chid"], 2)
        self.assertEqual(parsed["uuid"], 1234567890)
        self.assertEqual(parsed["cmd"], "CBIND")
        self.assertEqual(parsed["id"], "abcde_1")

        sig1 = mipush.compute_cbind_sig(1234567890, "wb_dev", "abcde_1", "tok_123")
        sig2 = mipush.compute_cbind_sig(1234567890, "wb_dev", "abcde_1", "tok_123")
        sig3 = mipush.compute_cbind_sig(1234567890, "wb_dev", "abcde_2", "tok_123")
        self.assertEqual(sig1, sig2)
        self.assertNotEqual(sig1, sig3)

        cbind = mipush.encode_xm_msg_conn_bind("tok_123", sig1, "udid123456")
        self.assertTrue(cbind)

        resp = mipush.decode_conn_bind_resp(
            mipush._pb_str(1, "ch") + mipush._pb_str(2, "fe") + mipush._pb_varint(4, 1)
        )
        self.assertTrue(resp["ok"])
        kick = mipush.decode_kick(
            mipush._pb_str(1, "token-expired") + mipush._pb_str(2, "invalid-token")
        )
        self.assertEqual(kick["type"], "token-expired")

        # v7 framing + Adler-32 + tampered rejection + 16-byte PING
        frame = mipush.encode_packet_v7(hdr, cbind)
        dec_h, dec_p = mipush.decode_packet_v7_bytes(frame)
        self.assertEqual(dec_h, hdr)
        self.assertEqual(dec_p, cbind)
        bad_frame = bytearray(frame)
        bad_frame[-1] ^= 0xFF
        with self.assertRaises(ValueError):
            mipush.decode_packet_v7_bytes(bytes(bad_frame))
        ping = mipush.encode_ping_packet()
        self.assertEqual(len(ping), 16)
        self.assertEqual(mipush.decode_packet_v7_bytes(ping), (b"", b""))

        # Idle wakeup + server PING cmd response handling via fake socket
        class _TimeoutSock:
            def recv(self, _n: int) -> bytes:
                raise TimeoutError("timed out")

        import socket as _sock_mod

        class _SocketTimeoutSock:
            def recv(self, _n: int) -> bytes:
                raise _sock_mod.timeout("idle")

        stop_ev = threading.Event()
        kind, _h, _p = mipush.read_packet_v7(_SocketTimeoutSock(), stop_ev)  # type: ignore[arg-type]
        self.assertEqual(kind, "idle")
        stop_ev.set()
        kind2, _h2, _p2 = mipush.read_packet_v7(_TimeoutSock(), stop_ev)  # type: ignore[arg-type]
        self.assertEqual(kind2, "stopped")

        # XML watermark parsing, ACK construction & DTD rejection
        xml_set = (
            b'<iq type="set" from="wm@xiaomi.com" to="1@xiaomi.com/dev" id="w1">'
            b'<watermark xmlns="xiaomi:watermark"><item name="micloud.gallery.sync">10002</item></watermark></iq>'
        )
        iq_type, wm_val, ack = mipush.parse_watermark_xml_and_build_ack(xml_set)
        self.assertEqual(iq_type, "set")
        self.assertEqual(wm_val, "10002")
        self.assertIsNotNone(ack)
        assert ack is not None
        self.assertIn(b'type="ack"', ack)
        self.assertNotIn(b"from=", ack)
        with self.assertRaises(ValueError):
            mipush.parse_watermark_xml_and_build_ack(b'<!DOCTYPE foo><iq type="set"/>')
        with self.assertRaises(ValueError):
            mipush.parse_watermark_xml_and_build_ack(b" " * 600 + b'<!DOCTYPE foo><iq type="set"/>')
        with self.assertRaises(ValueError):
            mipush.parse_watermark_xml_and_build_ack(b"\xff\xfe" + '<iq type="set"/>'.encode("utf-16-le"))
        with self.assertRaises(ValueError):
            mipush._read_varint(b"\x80" * 10 + b"\x01", 0)
        with self.assertRaises(ValueError):
            mipush.encode_packet_v7(b"", b"x" * (mipush.MAX_PACKET_LEN + 1))
        with self.assertRaises(ValueError):
            mipush.MiPushAccountListener(
                account_id="acct_bad",
                user_id="not-a-number",
                device_id="wb_dev",
                token_getter=lambda: "tok",
                renew_fn=lambda: {"ok": False},
                on_gallery_change=lambda _aid: None,
                on_auth_expired=lambda _aid: None,
            )

        # Baseline result snapshot must not trigger; subsequent changed result or set must trigger.
        events: list[str] = []
        listener = mipush.MiPushAccountListener(
            account_id="acct_1",
            user_id="1234567890",
            device_id="wb_dev",
            token_getter=lambda: "tok",
            renew_fn=lambda: {"ok": False},
            on_gallery_change=events.append,
            on_auth_expired=lambda _aid: None,
        )
        self.assertFalse(listener._handle_gallery_watermark("result", "100"))
        self.assertFalse(listener._handle_gallery_watermark("result", "100"))
        self.assertTrue(listener._handle_gallery_watermark("set", "101"))
        self.assertFalse(listener._handle_gallery_watermark("set", "101"))
        self.assertTrue(listener._handle_gallery_watermark("result", "102"))

        # GSLB parser must drop private/loopback/NAT64/invalid IPs and disallowed ports
        gslb_payload = {
            "S": "Ok",
            "R": {
                "wifi": {
                    "app.chat.xiaomi.net": [
                        "127.0.0.1:5170",
                        "192.168.1.10:5170",
                        "10.0.0.5:5170",
                        "[64:ff9b::127.0.0.1]:5170",
                        "220.181.106.152:9999",
                        "220.181.106.152:5170",
                        "not-an-ip:5170",
                    ]
                }
            },
        }
        self.assertEqual(
            mipush.parse_gslb_endpoints_payload(gslb_payload),
            [("220.181.106.152", 5170)],
        )
        self.assertTrue(mipush.MIPUSH_GSLB_URL.startswith("https://"))

    def test_mipush_listener_socketpair_end_to_end(self) -> None:
        import socket as _sock_mod

        def _wait_until(pred: Any, timeout: float = 2.0) -> bool:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if pred():
                    return True
                time.sleep(0.01)
            return bool(pred())

        def _recv_exact_s(sock: _sock_mod.socket, n: int) -> bytes:
            buf = bytearray()
            while len(buf) < n:
                chunk = sock.recv(n - len(buf))
                if not chunk:
                    raise EOFError("socket closed")
                buf.extend(chunk)
            return bytes(buf)

        def _recv_v7(sock: _sock_mod.socket) -> tuple[bytes, bytes]:
            hdr = _recv_exact_s(sock, mipush.MIPUSH_HEADER_LEN)
            _m, _v, _pt, hlen, plen = struct.unpack(">HHHHI", hdr)
            rest = _recv_exact_s(sock, hlen + plen + 4)
            return mipush.decode_packet_v7_bytes(hdr + rest)

        def _send_v7(sock: _sock_mod.socket, cmd: str, payload: bytes, pkt_id: str = "s_1") -> None:
            hdr = mipush.encode_client_header(2, 1234567890, "wb_dev", cmd, pkt_id)
            sock.sendall(mipush.encode_packet_v7(hdr, payload))

        # 1. Bound session: CBIND -> PING 2-byte pong -> SECMSG result baseline -> SECMSG set ACK + raising callback -> stop() UBND
        srv1, cli1 = _sock_mod.socketpair()
        srv1.settimeout(3.0)
        cli1.settimeout(0.2)
        seen_change = threading.Event()

        def _raising_gallery_cb(_aid: str) -> None:
            seen_change.set()
            raise RuntimeError("boom in gallery callback")

        listener1 = mipush.MiPushAccountListener(
            account_id="acct_sp1",
            user_id="1234567890",
            device_id="wb_dev",
            token_getter=lambda: "tok_ok",
            renew_fn=lambda: {"ok": False},
            on_gallery_change=_raising_gallery_cb,
            on_auth_expired=lambda _aid: None,
            endpoint_resolver=lambda: [("220.181.106.152", 5170)],
        )
        opened1 = False

        def _fake_open1(_eps: Any) -> Any:
            nonlocal opened1
            if opened1:
                raise ConnectionAbortedError("no reconnect")
            opened1 = True
            return cli1

        try:
            with mock.patch.object(listener1, "_open_tls", side_effect=_fake_open1):
                listener1.start()
                ch_bytes, _ = _recv_v7(srv1)
                self.assertEqual(mipush.decode_client_header(ch_bytes)["cmd"], "CBIND")
                _send_v7(srv1, "CBIND", mipush._pb_varint(4, 1), pkt_id="cb_1")
                self.assertTrue(_wait_until(lambda: listener1.snapshot()["status"] == "connected"))

                # Server PING with 2-byte payload (observed RP05 pong format)
                _send_v7(srv1, "PING", b"\x00\x01", pkt_id="p_1")
                # Baseline result snapshot must NOT trigger callback
                xml_base = (
                    b'<iq type="result" id="w0"><watermark xmlns="xiaomi:watermark">'
                    b'<item name="micloud.gallery.sync">100</item></watermark></iq>'
                )
                _send_v7(srv1, "SECMSG", xml_base, pkt_id="sm_0")
                # Set push must send ACK and invoke callback (even if callback raises)
                xml_set = (
                    b'<iq type="set" from="wm@xiaomi.com" id="w1"><watermark xmlns="xiaomi:watermark">'
                    b'<item name="micloud.gallery.sync">101</item></watermark></iq>'
                )
                _send_v7(srv1, "SECMSG", xml_set, pkt_id="sm_1")
                ack_hdr, ack_body = _recv_v7(srv1)
                self.assertEqual(mipush.decode_client_header(ack_hdr)["cmd"], "SECMSG")
                self.assertIn(b'type="ack"', ack_body)
                self.assertIn(b"101", ack_body)
                self.assertTrue(seen_change.wait(2.0))
                self.assertEqual(listener1.snapshot()["status"], "connected")
                self.assertTrue(listener1.is_alive())

                # stop() closes the connection cleanly without cross-thread TLS writes.
                listener1.stop(timeout=2.0)
                self.assertEqual(srv1.recv(16), b"")
                self.assertFalse(listener1.is_alive())
        finally:
            listener1.stop(timeout=2.0)
            for s in (srv1, cli1):
                try:
                    s.close()
                except OSError:
                    pass

        # 1b. Empty-payload CBIND error frame (err_code in ClientHeader) must NOT be swallowed as PONG.
        srv1b, cli1b = _sock_mod.socketpair()
        srv1b.settimeout(3.0)
        cli1b.settimeout(0.2)
        renew_called = threading.Event()
        listener1b = mipush.MiPushAccountListener(
            account_id="acct_sp1b",
            user_id="1234567890",
            device_id="wb_dev",
            token_getter=lambda: "tok_ok",
            renew_fn=lambda: (renew_called.set(), {"ok": False, "kind": "auth_expired"})[1],
            on_gallery_change=lambda _aid: None,
            on_auth_expired=lambda _aid: None,
            endpoint_resolver=lambda: [("220.181.106.152", 5170)],
        )
        try:
            with mock.patch.object(listener1b, "_open_tls", return_value=cli1b):
                listener1b.start()
                _recv_v7(srv1b)  # CBIND
                err_hdr = mipush.encode_client_header(
                    2, 1234567890, "wb_dev", "CBIND", "cb_err", err_code=100
                )
                srv1b.sendall(mipush.encode_packet_v7(err_hdr, b""))
                self.assertTrue(_wait_until(lambda: listener1b.snapshot()["status"] == "reconnecting"))
                self.assertNotEqual(listener1b.snapshot()["status"], "connected")
        finally:
            listener1b.stop(timeout=2.0)
            for s in (srv1b, cli1b):
                try:
                    s.close()
                except OSError:
                    pass

        # 2. KICK(invalid-token) -> renew auth_expired -> raising callback must preserve auth_expired status
        srv2, cli2 = _sock_mod.socketpair()
        srv2.settimeout(3.0)
        cli2.settimeout(0.2)
        seen_expired = threading.Event()

        def _raising_expired_cb(_aid: str) -> None:
            seen_expired.set()
            raise RuntimeError("boom in auth expired callback")

        listener2 = mipush.MiPushAccountListener(
            account_id="acct_sp2",
            user_id="1234567890",
            device_id="wb_dev",
            token_getter=lambda: "tok_old",
            renew_fn=lambda: {"ok": False, "kind": "auth_expired"},
            on_gallery_change=lambda _aid: None,
            on_auth_expired=_raising_expired_cb,
            endpoint_resolver=lambda: [("220.181.106.152", 5170)],
        )
        try:
            with mock.patch.object(listener2, "_open_tls", return_value=cli2):
                listener2.start()
                _recv_v7(srv2)  # CBIND
                _send_v7(srv2, "CBIND", mipush._pb_varint(4, 1), pkt_id="cb_2")
                self.assertTrue(_wait_until(lambda: listener2.snapshot()["status"] == "connected"))
                _send_v7(srv2, "KICK", mipush._pb_str(2, "invalid-token"), pkt_id="k_1")
                self.assertTrue(seen_expired.wait(2.0))
                self.assertTrue(_wait_until(lambda: not listener2.is_alive()))
                self.assertEqual(listener2.snapshot()["status"], "auth_expired")
        finally:
            listener2.stop(timeout=2.0)
            for s in (srv2, cli2):
                try:
                    s.close()
                except OSError:
                    pass

    def test_realtime_push_manager_debounce_cap_replace_and_close(self) -> None:
        triggers: list[str] = []
        trig_ev = threading.Event()

        class _StubListener:
            def __init__(self, **kwargs: Any) -> None:
                self.account_id = kwargs["account_id"]
                self.alive = True
                self.stopped = False
                self.started = False

            def start(self) -> None:
                self.started = True

            def stop(self, timeout: float = 3.0) -> None:
                self.stopped = True
                self.alive = False

            def is_alive(self) -> bool:
                return self.alive

            def snapshot(self) -> dict[str, Any]:
                return {"status": "connected" if self.alive else "reconnecting", "lastEventAt": None}

        created: list[_StubListener] = []

        def _factory(**kwargs: Any) -> _StubListener:
            inst = _StubListener(**kwargs)
            created.append(inst)
            return inst

        mgr = mipush.RealtimePushManager(
            on_trigger=lambda aid: (triggers.append(aid), trig_ev.set()),
            on_auth_expired=lambda _aid, _gen: None,
            debounce_sec=0.06,
            max_wait_sec=0.14,
            listener_factory=_factory,
        )
        try:
            spec = {
                "a1": {
                    "user_id": "1001",
                    "device_id": "d1",
                    "session_gen": 1,
                    "token_getter": lambda: "t",
                    "renew_fn": lambda: {"ok": False},
                }
            }
            mgr.reconcile(spec)
            self.assertEqual(len(created), 1)
            # Continuous bursts must still fire once max_wait_sec elapses.
            for _ in range(8):
                mgr.notify_event("a1")
                if trig_ev.is_set():
                    break
                time.sleep(0.025)
            self.assertTrue(trig_ev.wait(0.3))
            self.assertEqual(triggers, ["a1"])

            # Dead-thread replacement must cancel pending debounce timer.
            triggers.clear()
            trig_ev.clear()
            mgr.notify_event("a1")
            created[0].alive = False
            mgr.reconcile(spec)
            self.assertEqual(len(created), 2)
            self.assertTrue(created[0].stopped)
            time.sleep(0.12)
            self.assertEqual(triggers, [])

            # close() must cancel pending debounce timer.
            mgr.notify_event("a1")
            mgr.close()
            time.sleep(0.12)
            self.assertEqual(triggers, [])
        finally:
            mgr.close()

    def test_realtime_push_lifecycle_debounce_dedup_and_notifications(self) -> None:
        class _FakeListener:
            def __init__(self, **kwargs: Any) -> None:
                self.kwargs = kwargs
                self.account_id = kwargs["account_id"]
                self.started = False
                self.stopped = False
                self._status = "connected"
                self._last_event_at: int | None = None

            def start(self) -> None:
                self.started = True

            def stop(self, timeout: float = 3.0) -> None:
                self.stopped = True

            def is_alive(self) -> bool:
                return self.started and not self.stopped

            def snapshot(self) -> dict[str, Any]:
                return {"status": self._status, "lastEventAt": self._last_event_at}

            def emit_gallery_change(self) -> None:
                self._last_event_at = int(time.time())
                self.kwargs["on_gallery_change"](self.account_id)

            def emit_auth_expired(self) -> None:
                self._status = "auth_expired"
                self.stopped = True
                self.kwargs["on_auth_expired"](self.account_id)

        class _FakeNotifier:
            def __init__(self) -> None:
                self.events: list[tuple[str, str, dict[str, Any]]] = []

            def upsert(self, nid: str, **kwargs: Any) -> None:
                self.events.append(("upsert", nid, kwargs))

            def remove(self, nid: str) -> None:
                self.events.append(("remove", nid, {}))

            def close(self, timeout: float = 1.5) -> None:
                pass

        def _wait_until(pred: Any, timeout: float = 2.0) -> bool:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if pred():
                    return True
                time.sleep(0.01)
            return bool(pred())

        created_listeners: list[_FakeListener] = []
        captured_callbacks: list[Any] = []
        scan_gate_entered = threading.Event()
        scan_gate_release = threading.Event()
        hold_scan = False

        def _make_listener(**kwargs: Any) -> _FakeListener:
            inst = _FakeListener(**kwargs)
            created_listeners.append(inst)
            return inst

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)

            img_bytes = b"realtime-image-payload"
            img_sha = hashlib.sha1(img_bytes).hexdigest()
            cloud_items: list[dict[str, Any]] = []

            class _FakeClient:
                def __init__(self, session: dict[str, Any], _cb: Any = None) -> None:
                    self.session = session
                    self.on_change = _cb
                    captured_callbacks.append(_cb)

                def common_check(self) -> dict[str, Any]:
                    return {"http": 200, "code": 0, "result": "ok"}

                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(
                    self,
                    path_and_query: str,
                    *,
                    timeout: float = 30.0,
                    retry_auth: bool = True,
                ) -> tuple[int, dict[str, Any]]:
                    if path_and_query.startswith("/status/lite/profile"):
                        return 200, {"code": 0, "data": {"nickname": "测试账号"}}
                    if path_and_query.startswith("/status/lite/alldetail"):
                        return 200, {"code": 0, "data": {"used": 100, "totalQuota": 1000}}
                    if path_and_query.startswith("/mic/keybag/v1/getEncInfo"):
                        return 200, {"code": 0, "data": {"e2eeStatus": "close"}}
                    if path_and_query.startswith("/gallery/user/album/list"):
                        if "isShared=true" in path_and_query:
                            return 200, {"code": 0, "data": {"albums": [], "isLastPage": True}}
                        return 200, {"code": 0, "data": {"albums": [{"albumId": "1", "name": "相机", "mediaCount": len(cloud_items)}], "isLastPage": True}}
                    if path_and_query.startswith("/gallery/allitems"):
                        if hold_scan:
                            scan_gate_entered.set()
                            scan_gate_release.wait(2.0)
                        return 200, {"code": 0, "data": {"content": list(cloud_items), "lastPage": True, "syncTag": "10"}}
                    if path_and_query.startswith("/gallery/image/storage"):
                        return 200, {
                            "code": 0,
                            "data": {"kss": {"blocks": [{"sha1": img_sha, "urls": ["mock://rt/0"], "size": len(img_bytes)}]}},
                        }
                    raise AssertionError(f"unexpected GET: {path_and_query}")

                def open_download_stream(self, _url: str, timeout: float = 90.0) -> Any:
                    return _make_fake_response(img_bytes)

            notifier = _FakeNotifier()
            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _FakeClient(s, cb),
                start_scheduler=False,
                start_realtime=True,
                realtime_debounce_sec=0.05,
                realtime_listener_factory=_make_listener,
                notification_reporter=notifier,
                retry_backoff_sec=0.0,
            )
            try:
                acct = svc.import_credentials({"userId": "100001234", "passToken": "pt", "serviceToken": "st"})["account"]
                aid = acct["accountId"]
                # Default: zero listeners when no task enables realtimeEnabled.
                self.assertEqual(len(created_listeners), 0)
                self.assertEqual(acct["realtimeStatus"], "disabled")

                # Save task with realtimeEnabled=True -> listener starts on demand.
                saved = svc.save_task({
                    "name": "实时相册",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiRT",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "realtimeEnabled": True,
                    "schedule": "manual",
                    "enabled": True,
                })
                tid = saved["task"]["id"]
                self.assertTrue(saved["task"]["realtimeEnabled"])
                self.assertEqual(len(created_listeners), 1)
                self.assertTrue(created_listeners[0].started)
                self.assertEqual(svc.get_state()["accounts"][0]["realtimeStatus"], "connected")

                # Burst 3 push events -> debounced into a single realtime queued run.
                l1 = created_listeners[0]
                l1.emit_gallery_change()
                l1.emit_gallery_change()
                l1.emit_gallery_change()
                self.assertTrue(_wait_until(lambda: len(svc._queue) == 1))
                with svc._queue_cond:
                    queued_jobs = list(svc._queue)
                self.assertEqual(len(queued_jobs), 1)
                self.assertEqual(queued_jobs[0]["triggerType"], "realtime")

                # Realtime no-op run (0 downloaded) removes notification silently.
                notifier.events.clear()
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(notifier.events[-1][0], "remove")

                # Realtime run with actual new file keeps succeeded notification.
                cloud_items.append({
                    "id": "rt_1",
                    "groupId": "1",
                    "type": "image",
                    "mimeType": "image/jpeg",
                    "fileName": "rt_shot.jpg",
                    "size": len(img_bytes),
                    "sha1": img_sha,
                    "dateTaken": 1700000000000,
                })
                notifier.events.clear()
                l1.emit_gallery_change()
                self.assertTrue(_wait_until(lambda: len(svc._queue) == 1))
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue(any(ev == "upsert" and kw.get("status") == "succeeded" for ev, _, kw in notifier.events))
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["triggerType"], "realtime")

                # Realtime trigger arriving while task is alreadyRunning must enqueue a single follow-up sync.
                hold_scan = True
                scan_gate_entered.clear()
                scan_gate_release.clear()
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                run_thread = threading.Thread(target=svc.run_next_job_sync, daemon=True)
                run_thread.start()
                try:
                    self.assertTrue(scan_gate_entered.wait(2.0))
                    svc._handle_realtime_trigger(aid)
                    with svc._queue_cond:
                        self.assertIn(tid, svc._pending_realtime_tasks)
                finally:
                    hold_scan = False
                    scan_gate_release.set()
                    run_thread.join(timeout=2.0)
                with svc._queue_cond:
                    self.assertEqual(len(svc._queue), 1)
                    self.assertEqual(svc._queue[0]["triggerType"], "realtime")
                    self.assertNotIn(tid, svc._pending_realtime_tasks)
                self.assertTrue(svc.run_next_job_sync())

                # Realtime trigger arriving while a non-sync job (verify) is queued must also follow up with sync.
                svc.enqueue_verify(tid, verify_mode="quick")
                svc._handle_realtime_trigger(aid)
                with svc._queue_cond:
                    self.assertIn(tid, svc._pending_realtime_tasks)
                self.assertTrue(svc.run_next_job_sync())  # executes verify
                with svc._queue_cond:
                    self.assertEqual(len(svc._queue), 1)
                    self.assertEqual(svc._queue[0]["mode"], "sync")
                    self.assertEqual(svc._queue[0]["triggerType"], "realtime")
                    self.assertNotIn(tid, svc._pending_realtime_tasks)
                self.assertTrue(svc.run_next_job_sync())  # executes follow-up realtime sync

                # Auth expired event pauses realtime listener and marks account auth_expired.
                l1.emit_auth_expired()
                acct_after_exp = svc.get_state()["accounts"][0]
                self.assertEqual(acct_after_exp["status"], "auth_expired")
                self.assertEqual(acct_after_exp["realtimeStatus"], "auth_expired")

                # refresh_account() recovering from auth_expired bumps session_gen and recreates listener.
                svc.refresh_account(aid)
                self.assertEqual(len(created_listeners), 2)
                self.assertEqual(svc.get_state()["accounts"][0]["realtimeStatus"], "connected")

                # Re-login also recovers and recreates listener cleanly with bumped session generation.
                created_listeners[1].emit_auth_expired()
                svc.import_credentials({
                    "userId": "100001234",
                    "passToken": "pt2",
                    "serviceToken": "st2",
                    "reloginAccountId": aid,
                })
                self.assertEqual(len(created_listeners), 3)
                self.assertEqual(svc.get_state()["accounts"][0]["realtimeStatus"], "connected")
                # A delayed callback from the replaced session must not expire the new login.
                created_listeners[1].emit_auth_expired()
                self.assertEqual(svc.get_state()["accounts"][0]["status"], "ok")
                self.assertEqual(svc.get_state()["accounts"][0]["realtimeStatus"], "connected")

                # Disabling task stops listener immediately and cancels pending debounce timer.
                l3 = created_listeners[2]
                l3.emit_gallery_change()
                svc.save_task({
                    "id": tid,
                    "name": "实时相册",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiRT",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "realtimeEnabled": True,
                    "schedule": "manual",
                    "enabled": False,
                })
                self.assertTrue(l3.stopped)
                self.assertEqual(svc.get_state()["accounts"][0]["realtimeStatus"], "disabled")
                time.sleep(0.12)
                with svc._queue_cond:
                    self.assertEqual(len(svc._queue), 0)

                # Re-enable then delete task -> listener stopped.
                svc.save_task({
                    "id": tid,
                    "name": "实时相册",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiRT",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "realtimeEnabled": True,
                    "schedule": "manual",
                    "enabled": True,
                })
                self.assertEqual(len(created_listeners), 4)
                svc.delete_task(tid)
                self.assertTrue(created_listeners[3].stopped)
                self.assertEqual(svc.get_state()["accounts"][0]["realtimeStatus"], "disabled")

                # Deleting account must block stale _on_change callbacks from writing credentials back.
                stale_cb = captured_callbacks[-1]
                svc.delete_account(aid)
                stale_cb({"userId": "100001234", "cloudCookies": {"serviceToken": "stale_token"}})
                with svc._lock:
                    self.assertNotIn(aid, svc._sessions)
                sec_data = json.loads((root / "state" / "secrets.json").read_text(encoding="utf-8"))
                self.assertNotIn(aid, sec_data.get("sessions") or {})
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()
