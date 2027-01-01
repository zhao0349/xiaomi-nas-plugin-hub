"""Unit tests for concurrent mirror probing, source selection, stall fallback, and cancellation."""

import http.client
import os
import socket
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from hub import mirror_transport as mt
from tests._helpers import FakeClock


class _BlockingChunkStream:
    """Thread-controllable stream emulating HTTPResponse read1/close."""

    def __init__(self, chunks, *, release_after=None, gate=None, error_after=None, status=200, content_length=None):
        self._chunks = list(chunks)
        self._idx = 0
        self._release_after = release_after
        self._gate = gate
        self._error_after = error_after
        self.status = status
        self.headers = {"Content-Length": str(content_length)} if content_length is not None else {}
        self.closed = False
        self._sent = 0

    def read1(self, size):
        if self.closed:
            return b""
        if self._error_after is not None and self._sent >= self._error_after:
            raise http.client.IncompleteRead(b"")
        if self._release_after is not None and self._sent >= self._release_after and self._gate is not None:
            self._gate.wait(2.0)
            if self.closed:
                return b""
        if self._idx >= len(self._chunks):
            return b""
        chunk = self._chunks[self._idx]
        self._idx += 1
        self._sent += len(chunk)
        return chunk

    def read(self, size):
        return self.read1(size)

    def close(self):
        self.closed = True
        if self._gate is not None:
            self._gate.set()


class MirrorTransportTest(unittest.TestCase):
    def test_download_picks_faster_mirror_reuses_stream_and_closes_loser(self):
        payload = b"PK\x03\x04" + b"X" * (200 * 1024)
        github_url = f"{mt.GITHUB_REPOSITORY_URL}/releases/download/v1.0.0/demo.mihub"
        cnb_url = f"{mt.CNB_REPOSITORY_URL}/-/releases/download/v1.0.0/demo.mihub"
        gate = threading.Event()
        loser_sock = mock.Mock(spec=socket.socket)
        winner_sock = mock.Mock(spec=socket.socket)
        github_stream = _BlockingChunkStream(
            [payload[:32768], payload[32768:]],
            release_after=0,
            gate=gate,
            content_length=len(payload),
        )
        cnb_stream = _BlockingChunkStream(
            [payload[:65536], payload[65536:131072], payload[131072:]],
            content_length=len(payload),
        )
        open_counts = {github_url: 0, cnb_url: 0}
        streams = {github_url: github_stream, cnb_url: cnb_stream}

        def opener(url, timeout=15):
            open_counts[url] += 1
            return streams[url]

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "demo.mihub"
            stages = []
            progress = []
            with mock.patch.object(
                mt,
                "_dup_response_socket",
                side_effect=lambda resp: loser_sock if resp is github_stream else winner_sock,
            ):
                label, url, size, _ = mt.download_with_auto_source(
                    [("GitHub", github_url), ("CNB", cnb_url)],
                    dest,
                    expected_size=len(payload),
                    opener=opener,
                    magic_prefix=b"PK\x03\x04",
                    probe_bytes=128 * 1024,
                    on_stage=lambda kind, msg: stages.append((kind, msg)),
                    on_progress=lambda cur, tot: progress.append((cur, tot)),
                )
            gate.set()
            self.assertEqual((label, url, size), ("CNB", cnb_url, len(payload)))
            self.assertEqual(dest.read_bytes(), payload)
            self.assertEqual(open_counts, {github_url: 1, cnb_url: 1})
            self.assertEqual(stages[0][0], "probing")
            self.assertEqual(stages[1], ("downloading", "正在从 CNB 下载…"))
            self.assertEqual(progress[-1], (len(payload), len(payload)))
            loser_sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)

    def test_download_short_circuits_immediately_when_other_mirror_404s(self):
        payload = b"\x1f\x8b" + b"H" * 16000
        github_url = f"{mt.GITHUB_REPOSITORY_URL}/releases/download/v1.3.5/hub.tar.gz"
        cnb_url = f"{mt.CNB_REPOSITORY_URL}/-/releases/download/v1.3.5/hub.tar.gz"
        gate = threading.Event()
        # GitHub stalls after 1024 bytes; because CNB 404s immediately, solo survivor wins without probe_timeout.
        github_stream = _BlockingChunkStream(
            [payload[:1024], payload[1024:]],
            release_after=1024,
            gate=gate,
            content_length=len(payload),
        )
        threading.Timer(0.05, gate.set).start()

        def opener(url, timeout=15):
            if url == cnb_url:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            return github_stream

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "hub.tar.gz"
            label, url, size, _ = mt.download_with_auto_source(
                [("GitHub", github_url), ("CNB", cnb_url)],
                dest,
                expected_size=len(payload),
                opener=opener,
                magic_prefix=b"\x1f\x8b",
                probe_timeout=5.0,
            )
            self.assertEqual((label, url, size), ("GitHub", github_url, len(payload)))
            self.assertEqual(dest.read_bytes(), payload)

    def test_probe_rejects_html_and_bad_magic_while_valid_mirror_wins(self):
        payload = b"PK\x03\x04" + b"Z" * 8000
        github_url = f"{mt.GITHUB_REPOSITORY_URL}/a.mihub"
        cnb_url = f"{mt.CNB_REPOSITORY_URL}/a.mihub"
        html = b"<!DOCTYPE html><html><body>blocked</body></html>".ljust(len(payload), b" ")

        def opener(url, timeout=15):
            data = html if url == cnb_url else payload
            return _BlockingChunkStream([data], content_length=len(payload))

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "a.mihub"
            label, url, _, _ = mt.download_with_auto_source(
                [("CNB", cnb_url), ("GitHub", github_url)],
                dest,
                expected_size=len(payload),
                opener=opener,
                magic_prefix=b"PK\x03\x04",
            )
            self.assertEqual((label, url), ("GitHub", github_url))
            self.assertEqual(dest.read_bytes(), payload)

    def test_low_speed_stall_falls_back_deterministically_and_last_source_never_aborts_for_speed(self):
        payload = b"PK\x03\x04" + b"B" * (200 * 1024)
        github_url = f"{mt.GITHUB_REPOSITORY_URL}/b.mihub"
        cnb_url = f"{mt.CNB_REPOSITORY_URL}/b.mihub"
        clock = FakeClock()
        probe_gate = threading.Event()
        github_stall_gate = threading.Event()
        cnb_slow_gate = threading.Event()
        cnb_calls = 0
        lock = threading.Lock()

        def opener(url, timeout=15):
            nonlocal cnb_calls
            if url == github_url:
                # GitHub wins probe cleanly (>= 128 KiB), then stalls silent so FakeClock exceeds stall_window_sec.
                return _BlockingChunkStream(
                    [payload[:131072], payload[131072:]],
                    release_after=131072,
                    gate=github_stall_gate,
                    content_length=len(payload),
                )
            with lock:
                cnb_calls += 1
                call_num = cnb_calls
            if call_num == 1:
                probe_gate.wait(2.0)
                return _BlockingChunkStream([payload], content_length=len(payload))
            # During fallback (last candidate), pause briefly after 4 KiB while FakeClock advances > 10s
            # to prove the LAST candidate does NOT abort for low speed.
            return _BlockingChunkStream(
                [payload[:4096], payload[4096:]],
                release_after=4096,
                gate=cnb_slow_gate,
                content_length=len(payload),
            )

        stages = []
        fallback_timer = None

        def on_stage(kind, msg):
            nonlocal fallback_timer
            stages.append((kind, msg))
            if kind == "fallback":
                probe_gate.set()
                fallback_timer = threading.Timer(0.3, cnb_slow_gate.set)
                fallback_timer.start()

        def fake_monotonic():
            if any(k == "downloading" for k, _ in stages) and not any(k == "fallback" for k, _ in stages):
                clock.advance(4.0)
            return clock()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "b.mihub"
                label, url, size, _ = mt.download_with_auto_source(
                    [("GitHub", github_url), ("CNB", cnb_url)],
                    dest,
                    expected_size=len(payload),
                    opener=opener,
                    magic_prefix=b"PK\x03\x04",
                    probe_bytes=128 * 1024,
                    stall_window_sec=10.0,
                    min_speed_bps=16 * 1024,
                    monotonic=fake_monotonic,
                    on_stage=on_stage,
                )
                self.assertEqual((label, url, size), ("CNB", cnb_url, len(payload)))
                self.assertTrue(any(k == "fallback" and "GitHub" in m and "CNB" in m for k, m in stages), stages)
                self.assertEqual(dest.read_bytes(), payload)
        finally:
            if fallback_timer is not None:
                fallback_timer.cancel()
            probe_gate.set()
            github_stall_gate.set()
            cnb_slow_gate.set()

    def test_midstream_network_error_and_post_download_verify_failure_fall_back(self):
        payload = b"PK\x03\x04" + b"C" * (160 * 1024)
        github_url = f"{mt.GITHUB_REPOSITORY_URL}/c.mihub"
        cnb_url = f"{mt.CNB_REPOSITORY_URL}/c.mihub"

        # Case 1: Mid-stream network drop on winner falls back cleanly.
        def drop_opener(url, timeout=15):
            if url == github_url:
                return _BlockingChunkStream(
                    [payload[:131072], payload[131072:]],
                    error_after=131072,
                    content_length=len(payload),
                )
            return _BlockingChunkStream([payload], content_length=len(payload))

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "drop.mihub"
            label, _, _, _ = mt.download_with_auto_source(
                [("GitHub", github_url), ("CNB", cnb_url)],
                dest,
                expected_size=len(payload),
                opener=drop_opener,
                magic_prefix=b"PK\x03\x04",
                probe_bytes=128 * 1024,
            )
            self.assertEqual(label, "CNB")
            self.assertEqual(dest.read_bytes(), payload)

        # Case 2: Corrupted content failing verify_file triggers fallback to healthy mirror.
        bad = b"PK\x03\x04" + b"X" * (len(payload) - 4)

        def verify_cb(path, label, url):
            if path.read_bytes() != payload:
                raise ValueError("checksum mismatch")

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "verify.mihub"
            label, _, _, _ = mt.download_with_auto_source(
                [("GitHub", github_url), ("CNB", cnb_url)],
                dest,
                expected_size=len(payload),
                opener=lambda u, timeout=15: _BlockingChunkStream([bad if u == github_url else payload], content_length=len(payload)),
                magic_prefix=b"PK\x03\x04",
                verify_file=verify_cb,
            )
            self.assertEqual(label, "CNB")
            self.assertEqual(dest.read_bytes(), payload)

    def test_cancellation_during_probe_and_during_active_download(self):
        payload = b"PK\x03\x04" + b"D" * (200 * 1024)
        github_url = f"{mt.GITHUB_REPOSITORY_URL}/d.mihub"
        cnb_url = f"{mt.CNB_REPOSITORY_URL}/d.mihub"
        gate = threading.Event()
        cancel_probe = threading.Event()
        threading.Timer(0.05, cancel_probe.set).start()

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "cancel-probe.mihub"
            with self.assertRaises(mt.TransferCancelledError):
                mt.download_with_auto_source(
                    [("GitHub", github_url), ("CNB", cnb_url)],
                    dest,
                    expected_size=len(payload),
                    opener=lambda u, timeout=15: _BlockingChunkStream([payload], release_after=0, gate=gate, content_length=len(payload)),
                    cancel_event=cancel_probe,
                    probe_timeout=5.0,
                )
            gate.set()
            self.assertFalse(dest.exists())

        cancel_dl = threading.Event()
        gate_dl = threading.Event()

        def on_prog(cur, _tot):
            if cur > 0:
                cancel_dl.set()

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "cancel-dl.mihub"
            with self.assertRaises(mt.TransferCancelledError):
                mt.download_with_auto_source(
                    [("GitHub", github_url), ("CNB", cnb_url)],
                    dest,
                    expected_size=len(payload),
                    opener=lambda u, timeout=15: (
                        _BlockingChunkStream([payload[:131072], payload[131072:]], release_after=131072, gate=gate_dl, content_length=len(payload))
                        if u == github_url
                        else _BlockingChunkStream([payload], release_after=0, gate=gate_dl, content_length=len(payload))
                    ),
                    cancel_event=cancel_dl,
                    on_progress=on_prog,
                    probe_bytes=128 * 1024,
                )
            gate_dl.set()
            self.assertFalse(dest.exists())

    def test_single_metadata_source_honors_overall_wait(self):
        done = threading.Event()
        try:
            selected, _, _ = mt.race_verified_metadata(
                [("one", "unused")], lambda *_: done.wait(1),
                freshness_key=lambda _: 0, overall_timeout=0.02,
            )
            self.assertIsNone(selected)
        finally:
            done.set()

    def test_race_verified_metadata_prefers_fresher_or_faster_within_grace(self):
        # 1. Fresher version beats faster stale mirror within grace window.
        gate = threading.Event()

        def fetcher_fresher(sid, _target):
            if sid == "github":
                gate.wait(0.05)
                return (2, "github-new")
            return (1, "cnb-old")

        winner, val, errs = mt.race_verified_metadata(
            [("github", "a"), ("cnb", "b")],
            fetcher_fresher,
            freshness_key=lambda item: item[0],
            grace_sec=0.5,
            overall_timeout=2.0,
        )
        self.assertEqual((winner, val, errs), ("github", (2, "github-new"), {}))

        # 2. Equal freshness picks fastest responder and returns after grace window when other hangs.
        hang = threading.Event()

        def fetcher_hang(sid, _target):
            if sid == "github":
                hang.wait(2.0)
            return (5, sid)

        try:
            winner, val, _ = mt.race_verified_metadata(
                [("github", "a"), ("cnb", "b")],
                fetcher_hang,
                freshness_key=lambda item: item[0],
                grace_sec=0.05,
                overall_timeout=2.0,
            )
            self.assertEqual((winner, val), ("cnb", (5, "cnb")))
        finally:
            hang.set()

    def test_github_mirror_prefix_validation_and_candidate_ordering(self):
        self.assertEqual(mt.validate_github_mirrors([]), [])
        self.assertEqual(
            mt.parse_github_mirrors_input("https://GHFAST.top/ , https://gh-proxy.org/sub/ "),
            ["https://ghfast.top", "https://gh-proxy.org/sub"],
        )
        for bad in (
            ["http://ghfast.top"],
            ["https://ghfast.top:8443"],
            ["https://user@ghfast.top"],
            ["https://ghfast.top?foo=1"],
            ["https://ghfast.top#frag"],
            ["https://127.0.0.1"],
            ["https://localhost"],
            ["https://proxy.local"],
            ["https://github.com"],
            ["https://cnb.cool"],
            ["https://m1.example", "https://m1.example/"],
            ["https://m1.example", "https://m2.example", "https://m3.example", "https://m4.example"],
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                mt.validate_github_mirrors(bad)

        rel = mt.official_release_candidates("v1.3.4", "xmhub-bootstrap.tar.gz", github_mirrors=["https://m1.example", "https://m2.example"])
        self.assertEqual(
            rel,
            [
                ("CNB", f"{mt.CNB_REPOSITORY_URL}/-/releases/download/v1.3.4/xmhub-bootstrap.tar.gz"),
                ("加速源 (m1.example)", f"https://m1.example/{mt.GITHUB_REPOSITORY_URL}/releases/download/v1.3.4/xmhub-bootstrap.tar.gz"),
                ("加速源 (m2.example)", f"https://m2.example/{mt.GITHUB_REPOSITORY_URL}/releases/download/v1.3.4/xmhub-bootstrap.tar.gz"),
                ("GitHub", f"{mt.GITHUB_REPOSITORY_URL}/releases/download/v1.3.4/xmhub-bootstrap.tar.gz"),
            ],
        )
        raw = mt.official_raw_candidates("catalog", "catalog.json", github_mirrors=["https://m1.example"])
        self.assertEqual(
            raw,
            [
                ("CNB", f"{mt.CNB_REPOSITORY_URL}/-/git/raw/catalog/catalog.json"),
                ("加速源 (m1.example)", f"https://m1.example/https://raw.githubusercontent.com/{mt.PROJECT_SLUG}/catalog/catalog.json"),
                ("GitHub", f"https://raw.githubusercontent.com/{mt.PROJECT_SLUG}/catalog/catalog.json"),
            ],
        )
        # CNB does not sync catalog-v2 and must not be advertised for it.
        self.assertFalse(hasattr(mt, "CNB_RAW_CATALOG_V2"))
        raw_v2 = mt.official_raw_candidates(
            mt.DECLARATIVE_CATALOG_BRANCH, "catalog.json", github_mirrors=["https://m1.example"]
        )
        self.assertEqual(
            raw_v2,
            [
                ("加速源 (m1.example)", f"https://m1.example/https://raw.githubusercontent.com/{mt.PROJECT_SLUG}/catalog-v2/catalog.json"),
                ("GitHub", f"https://raw.githubusercontent.com/{mt.PROJECT_SLUG}/catalog-v2/catalog.json"),
            ],
        )
        raw_v2_empty = mt.official_raw_candidates(mt.DECLARATIVE_CATALOG_BRANCH, "catalog.json", github_mirrors=[])
        self.assertEqual(
            raw_v2_empty,
            [("GitHub", f"https://raw.githubusercontent.com/{mt.PROJECT_SLUG}/catalog-v2/catalog.json")],
        )

    def test_five_way_race_picks_fast_proxy_and_falls_back_on_corruption(self):
        payload = b"PK\x03\x04" + b"P" * (200 * 1024)
        bad_payload = b"PK\x03\x04" + b"X" * (len(payload) - 4)
        mirrors = ["https://m1.example", "https://m2.example", "https://m3.example"]
        candidates = mt.official_release_candidates("plugin-dm-v1.0.0", "dm-1.0.0.mihub", github_mirrors=mirrors)
        slow_gate = threading.Event()
        stages = []

        def opener(url, timeout=15):
            if url == candidates[0][1]:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            if url == candidates[-1][1]:
                return _BlockingChunkStream([payload[:1024], payload[1024:]], release_after=1024, gate=slow_gate, content_length=len(payload))
            if url == candidates[1][1]:
                return _BlockingChunkStream([bad_payload], content_length=len(payload))
            if url == candidates[2][1]:
                return _BlockingChunkStream([payload], content_length=len(payload))
            return _BlockingChunkStream([payload[:1024], payload[1024:]], release_after=1024, gate=slow_gate, content_length=len(payload))

        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "dm.mihub"
                label, url, _, _ = mt.download_with_auto_source(
                    candidates,
                    dest,
                    expected_size=len(payload),
                    opener=opener,
                    magic_prefix=b"PK\x03\x04",
                    probe_bytes=128 * 1024,
                    on_stage=lambda kind, msg: stages.append((kind, msg)),
                    verify_file=lambda p, _l, _u: (_ for _ in ()).throw(ValueError("bad")) if p.read_bytes() != payload else None,
                )
            self.assertEqual((label, url), candidates[2])
            self.assertEqual(stages[0], ("probing", "正在并发探测下载源（CNB / GitHub 加速 / GitHub）…"))
            self.assertTrue(any(k == "fallback" and "m1.example" in m and "m2.example" in m for k, m in stages), stages)
        finally:
            slow_gate.set()

    def test_redirect_and_ssrf_boundaries_for_cnb_github_and_proxies(self):
        prefixes = ["https://m1.example"]
        handler = mt.ReleaseRedirectHandler(allowed_proxy_prefixes=prefixes)

        cnb_req = urllib.request.Request(f"{mt.CNB_REPOSITORY_URL}/-/releases/download/v1.3.4/xmhub-bootstrap.tar.gz")
        for ok_cnb in (
            "https://cnb-assets-125.cos.ap-shanghai.myqcloud.com/pkg.tar.gz",
            "https://asset.cnb.cool/pkg.tar.gz",
        ):
            self.assertEqual(handler.redirect_request(cnb_req, None, 302, "Found", {}, ok_cnb).full_url, ok_cnb)
        for bad_cnb in (
            "http://cnb.cool/x",
            "https://myqcloud.com.evil.example/pkg.tar.gz",
            "https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/download/v1.3.4/xmhub-bootstrap.tar.gz",
        ):
            with self.subTest(bad_cnb=bad_cnb), self.assertRaises(mt.SecurityBoundaryError):
                handler.redirect_request(cnb_req, None, 302, "Found", {}, bad_cnb)

        proxy_url = mt.apply_github_mirror_prefix("https://m1.example", f"{mt.GITHUB_REPOSITORY_URL}/releases/download/v1.3.4/a.tar.gz")
        proxy_req = urllib.request.Request(proxy_url)
        with mock.patch.object(mt.socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]):
            redirected = handler.redirect_request(proxy_req, None, 302, "Found", {}, "https://cdn.example.org/file")
            self.assertTrue(getattr(redirected, "_xmhub_proxy_request", False))
            self.assertEqual(redirected.full_url, "https://cdn.example.org/file")

        for private_ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1"):
            with self.subTest(private_ip=private_ip), \
                    mock.patch.object(mt.socket, "getaddrinfo", return_value=[(socket.AF_INET6 if ":" in private_ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (private_ip, 443))]), \
                    self.assertRaises(mt.SecurityBoundaryError):
                handler.redirect_request(proxy_req, None, 302, "Found", {}, "https://cdn.example.org/file")

        # Exercise open_release_url -> _PublicHTTPSHandler.https_open -> _PublicHTTPSConnection.connect.
        with mock.patch.object(
            mt.socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        ), self.assertRaises(mt.SecurityBoundaryError):
            mt.open_release_url(proxy_url, allowed_proxy_prefixes=prefixes)

        class _PinnedConnectHit(RuntimeError):
            pass

        connected_addrs = []

        class _FakeSocket:
            def settimeout(self, timeout):
                pass

            def connect(self, addr):
                connected_addrs.append(addr)
                raise _PinnedConnectHit("pinned connect verified")

            def close(self):
                pass

        with mock.patch.dict(
            os.environ,
            {"HTTPS_PROXY": "http://127.0.0.1:10808", "https_proxy": "http://127.0.0.1:10808"},
        ), mock.patch.object(
            mt.socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        ), mock.patch.object(mt.socket, "socket", return_value=_FakeSocket()):
            with self.assertRaises(_PinnedConnectHit):
                mt.open_release_url(proxy_url, allowed_proxy_prefixes=prefixes)
        self.assertEqual(connected_addrs, [("93.184.216.34", 443)])

        for bad_proxy in (
            "http://cdn.example.org/file",
            "https://127.0.0.1/file",
            "https://cdn.example.org:8443/file",
        ):
            with self.subTest(bad_proxy=bad_proxy), self.assertRaises(mt.SecurityBoundaryError):
                handler.redirect_request(proxy_req, None, 302, "Found", {}, bad_proxy)

        with self.assertRaises(mt.SecurityBoundaryError):
            mt.open_release_url("https://unapproved.example/file", allowed_proxy_prefixes=prefixes)
