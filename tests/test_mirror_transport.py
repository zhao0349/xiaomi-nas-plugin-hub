"""Unit tests for concurrent mirror probing, source selection, stall fallback, and cancellation."""

import http.client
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
        gitee_url = f"{mt.GITEE_REPOSITORY_URL}/releases/download/v1.0.0/demo.mihub"
        gate = threading.Event()
        loser_sock = mock.Mock(spec=socket.socket)
        winner_sock = mock.Mock(spec=socket.socket)
        github_stream = _BlockingChunkStream(
            [payload[:32768], payload[32768:]],
            release_after=0,
            gate=gate,
            content_length=len(payload),
        )
        gitee_stream = _BlockingChunkStream(
            [payload[:65536], payload[65536:131072], payload[131072:]],
            content_length=len(payload),
        )
        open_counts = {github_url: 0, gitee_url: 0}
        streams = {github_url: github_stream, gitee_url: gitee_stream}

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
                    [("GitHub", github_url), ("Gitee", gitee_url)],
                    dest,
                    expected_size=len(payload),
                    opener=opener,
                    magic_prefix=b"PK\x03\x04",
                    probe_bytes=128 * 1024,
                    on_stage=lambda kind, msg: stages.append((kind, msg)),
                    on_progress=lambda cur, tot: progress.append((cur, tot)),
                )
            gate.set()
            self.assertEqual((label, url, size), ("Gitee", gitee_url, len(payload)))
            self.assertEqual(dest.read_bytes(), payload)
            self.assertEqual(open_counts, {github_url: 1, gitee_url: 1})
            self.assertEqual(stages[0][0], "probing")
            self.assertEqual(stages[1], ("downloading", "正在从 Gitee 下载…"))
            self.assertEqual(progress[-1], (len(payload), len(payload)))
            loser_sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)

    def test_download_short_circuits_immediately_when_other_mirror_404s(self):
        payload = b"\x1f\x8b" + b"H" * 16000
        github_url = f"{mt.GITHUB_REPOSITORY_URL}/releases/download/v1.3.5/hub.tar.gz"
        gitee_url = f"{mt.GITEE_REPOSITORY_URL}/releases/download/v1.3.5/hub.tar.gz"
        gate = threading.Event()
        # GitHub stalls after 1024 bytes; because Gitee 404s immediately, solo survivor wins without probe_timeout.
        github_stream = _BlockingChunkStream(
            [payload[:1024], payload[1024:]],
            release_after=1024,
            gate=gate,
            content_length=len(payload),
        )
        threading.Timer(0.05, gate.set).start()

        def opener(url, timeout=15):
            if url == gitee_url:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            return github_stream

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "hub.tar.gz"
            label, url, size, _ = mt.download_with_auto_source(
                [("GitHub", github_url), ("Gitee", gitee_url)],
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
        gitee_url = f"{mt.GITEE_REPOSITORY_URL}/a.mihub"
        html = b"<!DOCTYPE html><html><body>blocked</body></html>".ljust(len(payload), b" ")

        def opener(url, timeout=15):
            data = html if url == gitee_url else payload
            return _BlockingChunkStream([data], content_length=len(payload))

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "a.mihub"
            label, url, _, _ = mt.download_with_auto_source(
                [("Gitee", gitee_url), ("GitHub", github_url)],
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
        gitee_url = f"{mt.GITEE_REPOSITORY_URL}/b.mihub"
        clock = FakeClock()
        probe_gate = threading.Event()
        github_stall_gate = threading.Event()
        gitee_slow_gate = threading.Event()
        gitee_calls = 0
        lock = threading.Lock()

        def opener(url, timeout=15):
            nonlocal gitee_calls
            if url == github_url:
                # GitHub wins probe cleanly (>= 128 KiB), then stalls silent so FakeClock exceeds stall_window_sec.
                return _BlockingChunkStream(
                    [payload[:131072], payload[131072:]],
                    release_after=131072,
                    gate=github_stall_gate,
                    content_length=len(payload),
                )
            with lock:
                gitee_calls += 1
                call_num = gitee_calls
            if call_num == 1:
                probe_gate.wait(2.0)
                return _BlockingChunkStream([payload], content_length=len(payload))
            # During fallback (last candidate), pause briefly after 4 KiB while FakeClock advances > 10s
            # to prove the LAST candidate does NOT abort for low speed.
            return _BlockingChunkStream(
                [payload[:4096], payload[4096:]],
                release_after=4096,
                gate=gitee_slow_gate,
                content_length=len(payload),
            )

        stages = []
        fallback_timer = None

        def on_stage(kind, msg):
            nonlocal fallback_timer
            stages.append((kind, msg))
            if kind == "fallback":
                probe_gate.set()
                fallback_timer = threading.Timer(0.3, gitee_slow_gate.set)
                fallback_timer.start()

        def fake_monotonic():
            if any(k == "downloading" for k, _ in stages) and not any(k == "fallback" for k, _ in stages):
                clock.advance(4.0)
            return clock()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "b.mihub"
                label, url, size, _ = mt.download_with_auto_source(
                    [("GitHub", github_url), ("Gitee", gitee_url)],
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
                self.assertEqual((label, url, size), ("Gitee", gitee_url, len(payload)))
                self.assertTrue(any(k == "fallback" and "GitHub" in m and "Gitee" in m for k, m in stages), stages)
                self.assertEqual(dest.read_bytes(), payload)
        finally:
            if fallback_timer is not None:
                fallback_timer.cancel()
            probe_gate.set()
            github_stall_gate.set()
            gitee_slow_gate.set()

    def test_midstream_network_error_and_post_download_verify_failure_fall_back(self):
        payload = b"PK\x03\x04" + b"C" * (160 * 1024)
        github_url = f"{mt.GITHUB_REPOSITORY_URL}/c.mihub"
        gitee_url = f"{mt.GITEE_REPOSITORY_URL}/c.mihub"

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
                [("GitHub", github_url), ("Gitee", gitee_url)],
                dest,
                expected_size=len(payload),
                opener=drop_opener,
                magic_prefix=b"PK\x03\x04",
                probe_bytes=128 * 1024,
            )
            self.assertEqual(label, "Gitee")
            self.assertEqual(dest.read_bytes(), payload)

        # Case 2: Corrupted content failing verify_file triggers fallback to healthy mirror.
        bad = b"PK\x03\x04" + b"X" * (len(payload) - 4)

        def verify_cb(path, label, url):
            if path.read_bytes() != payload:
                raise ValueError("checksum mismatch")

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "verify.mihub"
            label, _, _, _ = mt.download_with_auto_source(
                [("GitHub", github_url), ("Gitee", gitee_url)],
                dest,
                expected_size=len(payload),
                opener=lambda u, timeout=15: _BlockingChunkStream([bad if u == github_url else payload], content_length=len(payload)),
                magic_prefix=b"PK\x03\x04",
                verify_file=verify_cb,
            )
            self.assertEqual(label, "Gitee")
            self.assertEqual(dest.read_bytes(), payload)

    def test_cancellation_during_probe_and_during_active_download(self):
        payload = b"PK\x03\x04" + b"D" * (200 * 1024)
        github_url = f"{mt.GITHUB_REPOSITORY_URL}/d.mihub"
        gitee_url = f"{mt.GITEE_REPOSITORY_URL}/d.mihub"
        gate = threading.Event()
        cancel_probe = threading.Event()
        threading.Timer(0.05, cancel_probe.set).start()

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "cancel-probe.mihub"
            with self.assertRaises(mt.TransferCancelledError):
                mt.download_with_auto_source(
                    [("GitHub", github_url), ("Gitee", gitee_url)],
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
                    [("GitHub", github_url), ("Gitee", gitee_url)],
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

    def test_race_verified_metadata_prefers_fresher_or_faster_within_grace(self):
        # 1. Fresher version beats faster stale mirror within grace window.
        gate = threading.Event()

        def fetcher_fresher(sid, _target):
            if sid == "github":
                gate.wait(0.05)
                return (2, "github-new")
            return (1, "gitee-old")

        winner, val, errs = mt.race_verified_metadata(
            [("github", "a"), ("gitee", "b")],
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
                [("github", "a"), ("gitee", "b")],
                fetcher_hang,
                freshness_key=lambda item: item[0],
                grace_sec=0.05,
                overall_timeout=2.0,
            )
            self.assertEqual((winner, val), ("gitee", (5, "gitee")))
        finally:
            hang.set()
