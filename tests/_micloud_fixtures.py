"""Shared fixtures, module loader, and fake MiCloud clients for micloudbackup tests."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import sqlite3
import struct
import sys
import tempfile
import unittest
import urllib.parse
import zlib
from pathlib import Path
from typing import Any
from unittest import mock

from hub.security import DataPoolSandbox, SecurityBoundaryError
from hub.services import xiaomi_auth
from hub.services import xiaomi_crypto as crypto_openssl
from hub.services import xiaomi_e2ee as e2ee

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "adapters" / "micloudbackup" / "runtime" / "backend"


def _load_mcb_modules() -> tuple[Any, ...]:
    """Load micloudbackup flat modules without colliding with sibling plugin `app` modules in sys.modules."""
    cached = getattr(xiaomi_auth, "_test_mcb_loaded_modules", None)
    if cached is not None:
        return cached
    names = ("auth", "exif", "paths", "xmp", "audio_meta", "ledger", "gallery", "recorder", "mipush", "service", "app")
    saved_path = list(sys.path)
    saved_mods = {name: sys.modules.get(name) for name in names}
    try:
        sys.path.insert(0, str(BACKEND_DIR))
        loaded = {}
        for name in names:
            if name in sys.modules:
                del sys.modules[name]
            spec = importlib.util.spec_from_file_location(f"mcb_{name}" if name == "app" else name, BACKEND_DIR / f"{name}.py")
            assert spec and spec.loader
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            loaded[name] = mod
        result = tuple(loaded[name] for name in names)
        setattr(xiaomi_auth, "_test_mcb_loaded_modules", result)
        return result
    finally:
        sys.path[:] = saved_path
        for name in names:
            prev = saved_mods[name]
            if prev is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = prev


auth, exif, paths, xmp, audio_meta, ledger, gallery, recorder, mipush, service, mcb_app = _load_mcb_modules()


class _FastSqliteCursor(sqlite3.Cursor):
    def execute(self, sql: str, *args: Any, **kwargs: Any):
        if sql.strip().upper() == "PRAGMA SYNCHRONOUS=NORMAL;":
            return super().execute("PRAGMA synchronous=OFF;", *args, **kwargs)
        return super().execute(sql, *args, **kwargs)


class _FastSqliteConnection(sqlite3.Connection):
    def cursor(self, factory: Any = _FastSqliteCursor):
        return super().cursor(factory)


class _FastSqliteModuleProxy:
    def __init__(self, real_mod: Any) -> None:
        self._real = real_mod

    def connect(self, *args: Any, **kwargs: Any):
        kwargs.setdefault("factory", _FastSqliteConnection)
        return self._real.connect(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


@contextlib.contextmanager
def _fast_sqlite_ledgers():
    """Temporarily set PRAGMA synchronous=OFF on newly opened test ledgers and restore on exit."""
    with mock.patch.object(ledger, "sqlite3", _FastSqliteModuleProxy(ledger.sqlite3)):
        yield


def _setup_fast_sqlite_ledgers(
    test_case: unittest.TestCase,
    *,
    real_durability_tests: frozenset[str] = frozenset(),
) -> None:
    """Enable _fast_sqlite_ledgers() for test_case unless the current test requires real durability."""
    if test_case._testMethodName not in real_durability_tests:
        ctx = _fast_sqlite_ledgers()
        ctx.__enter__()
        test_case.addCleanup(ctx.__exit__, None, None, None)


@contextlib.contextmanager
def _isolated_micloud_fixture(
    client_factory: Any,
    *,
    aid: str = "fixture",
    user_id: str = "100",
    fast_sqlite: bool = True,
    **service_options: Any,
):
    """Offline service, synthetic account, and data pool with deterministic cleanup."""
    service_options.setdefault("retry_backoff_sec", 0.0)
    with contextlib.ExitStack() as stack:
        if fast_sqlite:
            stack.enter_context(_fast_sqlite_ledgers())
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        root = Path(tmp)
        pool = root / "pool0"
        data = pool / "u100" / "data"
        data.mkdir(parents=True)
        svc = service.MiCloudBackupService(
            root / "state",
            DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False),
            client_factory=client_factory,
            start_scheduler=False,
            start_realtime=False,
            **service_options,
        )
        try:
            svc._accounts_meta[aid] = {"userId": user_id, "nickname": "fixture", "status": "ok"}
            svc._sessions[aid] = {"userId": user_id, "deviceId": "fixture", "cloudCookies": {"serviceToken": "fixture"}}
            yield svc, root, data, aid
        finally:
            svc.close()


def _make_fake_response(data: bytes, status: int = 200):
    class _Resp:
        def __init__(self, payload: bytes, code: int) -> None:
            self._buf = io.BytesIO(payload)
            self.status = code

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def close(self) -> None:
            self._buf.close()

    return _Resp(data, status)


def _encrypt_record_key_be(record_key: bytes, record_iv: bytes, app_key_b64: str) -> str:
    ct = crypto_openssl.aes_256_gcm_encrypt(e2ee.b64u_decode(app_key_b64), record_iv, record_key, b"")
    crc_be = struct.pack(">I", zlib.crc32(record_key) & 0xFFFFFFFF)
    return e2ee.b64u_encode(ct + crc_be)


def make_text_e2ee_payload(plaintext: str, app_key_bytes: bytes, app_key_ver: int = 100) -> tuple[str, dict[str, Any]]:
    rk = os.urandom(32)
    iv = os.urandom(16)
    wrapped_rk = e2ee.aes_256_gcm_encrypt(app_key_bytes, iv, rk, b"") + struct.pack(">I", zlib.crc32(rk) & 0xFFFFFFFF)
    ct = e2ee.TEXT_E2EE_HEADER + e2ee.aes_256_gcm_encrypt(rk, iv, plaintext.encode("utf-8"), b"")
    return e2ee.b64u_encode(ct), {
        "appKeyVersion": app_key_ver,
        "encryptedRecordKey": e2ee.b64u_encode(wrapped_rk),
        "recordIV": e2ee.b64u_encode(iv),
    }


class BaseFakeMiCloudClient(auth.MiCloudClient):
    """Base offline synthetic Xiaomi Cloud client with default session/check stubs."""

    def __init__(self, session: dict[str, Any] | None = None, on_change: Any = None, *, routes: dict[str, Any] | None = None) -> None:
        super().__init__(session if session is not None else {}, on_session_change=on_change)
        self._routes = dict(routes or {})

    def send_auto_renewal(self) -> bool:
        return True

    def common_check(self) -> dict[str, Any]:
        return {"http": 200, "code": 0, "result": "ok"}

    def silent_renew(self, *, force: bool = False) -> dict[str, Any]:
        self.session.setdefault("cloudCookies", {})["serviceToken"] = "mock_st"
        return {"ok": True, "mode": "pc_silent"}

    def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True) -> tuple[int, dict[str, Any]]:
        parsed = urllib.parse.urlsplit(path_and_query)
        handler = self._routes.get(parsed.path)
        if callable(handler):
            return handler(parsed, urllib.parse.parse_qs(parsed.query))
        if handler is not None:
            return handler
        return 404, {"code": 404}


class _FakeMiCloudClient(BaseFakeMiCloudClient):
    """Offline synthetic Xiaomi Cloud client supporting legacy RC4, E2EE CTR, and Private Album."""

    def __init__(self, session: dict[str, Any], on_change: Any, app_key_b64: str, media_store: dict[str, dict[str, Any]]) -> None:
        super().__init__(session, on_change=on_change)
        self._app_key_b64 = app_key_b64
        self._media_store = media_store
        self.fail_once: set[str] = set()
        self.fail_always: set[str] = set()
        self.allitems_calls: list[tuple[str, str]] = []
        self.storage_calls: list[str] = []

    def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True) -> tuple[int, dict[str, Any]]:
        parsed = urllib.parse.urlsplit(path_and_query)
        q = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/status/lite/profile":
            return 200, {"code": 0, "data": {"nickname": "测试机主"}}
        if parsed.path == "/status/lite/alldetail":
            return 200, {"code": 0, "data": {"used": 1024, "totalQuota": 10240, "level": "FirstLevel", "quotaStatus": "none"}}
        if parsed.path == "/mic/keybag/v1/getEncInfo":
            return 200, {"code": 0, "data": {"e2eeStatus": "open", "zone": 301, "serverSignZone": 401, "nonce": "n", "maxAppkey": {"appKeyVersion": 100}}}
        if parsed.path == "/gallery/user/album/list":
            if q.get("isShared", ["false"])[0] == "true":
                return 200, {"code": 0, "data": {"albums": [], "isLastPage": True}}
            return 200, {
                "code": 0,
                "data": {
                    "albums": [
                        {"albumId": "1", "name": "相机", "mediaCount": 2},
                        {"albumId": "1000", "name": "私密相册", "mediaCount": 1},
                    ],
                    "isLastPage": True,
                },
            }
        if parsed.path == "/gallery/allitems":
            group_id = q.get("groupId", [""])[0]
            tag = q.get("tag", ["0"])[0]
            self.allitems_calls.append((group_id, tag))
            items = [
                v["item"]
                for v in self._media_store.values()
                if str(v["item"].get("groupId") or "") == group_id
            ]
            next_tag = "99" if group_id == "1" else "7"
            return 200, {"code": 0, "data": {"content": items, "syncTag": next_tag, "lastPage": True}}
        if parsed.path in ("/gallery/image/storage", "/gallery/video/storage"):
            item_id = q.get("id", [""])[0]
            self.storage_calls.append(item_id)
            if item_id in self.fail_always:
                return 200, {"code": 50001, "result": "error"}
            if item_id in self.fail_once:
                self.fail_once.discard(item_id)
                return 200, {"code": 50001, "result": "transient"}
            entry = self._media_store[item_id]
            return 200, {"code": 0, "data": entry["storage"]}
        return 404, {"code": 404}

    def open_download_stream(self, url: str, timeout: float = 90.0) -> Any:
        # url format: mock://<item_id>/<blk_idx>
        parts = url.removeprefix("mock://").split("/")
        entry = self._media_store[parts[0]]
        return _make_fake_response(entry["wire_blocks"][int(parts[1])])


class MiCloudTestCase(unittest.TestCase):
    """Base TestCase enabling fast SQLite ledgers unless opted into real durability."""

    _REAL_DURABILITY_TESTS: frozenset[str] = frozenset()

    def setUp(self) -> None:
        super().setUp()
        _setup_fast_sqlite_ledgers(self, real_durability_tests=self._REAL_DURABILITY_TESTS)

    def _make_text_e2ee_payload(self, plaintext: str, app_key_bytes: bytes, app_key_ver: int = 100) -> tuple[str, dict[str, Any]]:
        return make_text_e2ee_payload(plaintext, app_key_bytes, app_key_ver=app_key_ver)
