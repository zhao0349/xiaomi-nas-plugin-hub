"""Comprehensive unit & offline integration tests for `micloudbackup` backend."""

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
import unittest
import urllib.error
import urllib.parse
import urllib.request
import unicodedata
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from unittest import mock

import importlib.util

from hub.services import xiaomi_auth
from hub.services import xiaomi_crypto as crypto_openssl
from hub.services import xiaomi_e2ee as e2ee

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "adapters" / "micloudbackup" / "runtime" / "backend"


def _load_mcb_modules() -> tuple[Any, ...]:
    """Load micloudbackup flat modules without colliding with sibling plugin `app` modules in sys.modules."""
    return_names = ("auth", "exif", "paths", "xmp", "audio_meta", "ledger", "gallery", "recorder", "mipush", "service", "app")
    names = ("auth", "exif", "paths", "xmp", "audio_meta", "ledger", "gallery", "recorder", "mipush", "task_rules", "task_store", "sync_common", "sync_media", "sync_drive", "sync_notes", "sync_structured", "sync_runner", "repair_structured", "repair_executor", "repair_verify", "service", "app")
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
        return tuple(loaded[name] for name in return_names)
    finally:
        sys.path[:] = saved_path
        for name in names:
            prev = saved_mods[name]
            if prev is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = prev


auth, exif, paths, xmp, audio_meta, ledger, gallery, recorder, mipush, service, mcb_app = _load_mcb_modules()
from hub.security import DataPoolSandbox, SecurityBoundaryError  # noqa: E402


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
    client_factory, *, aid="fixture", user_id="100", fast_sqlite: bool = True, **service_options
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
            root / "state", DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False),
            client_factory=client_factory, start_scheduler=False, start_realtime=False, **service_options,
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


class MiCloudBackupCryptoAndE2eeTest(unittest.TestCase):
    def test_aes_ctr_gcm_rc4_and_rsa_oaep_roundtrip(self) -> None:
        # 1. AES-256-CTR streaming across > 4 MiB
        key = os.urandom(32)
        iv = os.urandom(16)
        plain = os.urandom(4 * 1024 * 1024 + 54321)
        with crypto_openssl.Aes256CtrStream(key, iv, encrypt=True) as enc:
            ct = enc.update(plain) + enc.finalize()
        chunks: list[bytes] = []
        with crypto_openssl.Aes256CtrStream(key, iv, encrypt=False) as dec:
            for off in range(0, len(ct), 65536):
                chunks.append(dec.update(ct[off : off + 65536]))
            chunks.append(dec.finalize())
        self.assertEqual(b"".join(chunks), plain)

        # 2. AES-256-GCM encrypt/decrypt + tamper rejection
        nonce = os.urandom(12)
        aad = b"aad-header"
        msg = b"record-key-32-bytes-0123456789ab"
        ct_gcm = crypto_openssl.aes_256_gcm_encrypt(key, nonce, msg, aad)
        self.assertEqual(crypto_openssl.aes_256_gcm_decrypt(key, nonce, ct_gcm, aad), msg)
        tampered = ct_gcm[:-1] + bytes([ct_gcm[-1] ^ 0x01])
        with self.assertRaises(crypto_openssl.CryptoError):
            crypto_openssl.aes_256_gcm_decrypt(key, nonce, tampered, aad)

        # 3. Ephemeral RSA-2048 OAEP-SHA1 + PKCS#1 conversion
        priv_pem, spki_pem, pkcs1_pem = crypto_openssl.rsa_generate_2048_ephemeral()
        self.assertTrue(pkcs1_pem.startswith("-----BEGIN RSA PUBLIC KEY-----\n"))
        self.assertTrue(pkcs1_pem.endswith("\n-----END RSA PUBLIC KEY-----\n"))
        secret_gcm_key = os.urandom(32)
        enc_key = crypto_openssl.rsa_oaep_sha1_encrypt(spki_pem, secret_gcm_key)
        self.assertEqual(crypto_openssl.rsa_oaep_sha1_decrypt(priv_pem, enc_key), secret_gcm_key)

        # 4. Streaming RC4 (16-byte KSS key)
        rc4_key = os.urandom(16)
        sample = os.urandom(4096)
        ct_rc4 = crypto_openssl.Rc4Stream(rc4_key).update(sample)
        pt_rc4 = crypto_openssl.Rc4Stream(rc4_key).update(ct_rc4)
        self.assertEqual(pt_rc4, sample)

    def test_e2ee_hsm_map_tickets_recordkey_crc_and_block_iv(self) -> None:
        self.assertEqual(len(e2ee.HSM_PUBLIC_KEY_MAP), 15)
        for zone in sorted(e2ee.HSM_PUBLIC_KEY_MAP):
            pem = e2ee.get_hsm_public_key_pem(zone)
            self.assertTrue(pem.startswith(b"-----BEGIN PUBLIC KEY-----\n"))

        hsm_priv, hsm_spki, hsm_pkcs1 = crypto_openssl.rsa_generate_2048_ephemeral()
        cticket = e2ee.build_captcha_ticket(123456, "654321", hsm_spki, 301, "n1", 401, hsm_pkcs1)
        parts = cticket.split("~")
        self.assertEqual(len(parts), 5)
        dec_cap = e2ee.parse_keybag_ticket(parts[3], parts[1], parts[2], parts[4], hsm_priv)
        self.assertEqual(dec_cap["captchaCode"], "654321")
        self.assertEqual(
            dec_cap["clientSign"],
            e2ee.compute_client_sign(["2", "123456", "900000", "1", hsm_pkcs1, "654321"]),
        )

        # Big-endian CRC32 check and tamper rejection
        app_key_b64 = e2ee.b64u_encode(os.urandom(32))
        rk = os.urandom(32)
        iv = os.urandom(16)
        enc_rk = _encrypt_record_key_be(rk, iv, app_key_b64)
        got_rk, got_iv = e2ee.unwrap_record_key(
            {"appKeyVersion": 100, "encryptedRecordKey": enc_rk, "recordIV": e2ee.b64u_encode(iv)},
            {100: app_key_b64},
        )
        self.assertEqual(got_rk, rk)
        self.assertEqual(got_iv, iv)

        # Wrong CRC endianness (little-endian) must fail closed
        raw_ct = crypto_openssl.aes_256_gcm_encrypt(e2ee.b64u_decode(app_key_b64), iv, rk, b"")
        bad_crc_le = e2ee.b64u_encode(raw_ct + struct.pack("<I", zlib.crc32(rk) & 0xFFFFFFFF))
        with self.assertRaises(e2ee.E2eeError) as ctx:
            e2ee.unwrap_record_key(
                {"appKeyVersion": 100, "encryptedRecordKey": bad_crc_le, "recordIV": e2ee.b64u_encode(iv)},
                {100: app_key_b64},
            )
        self.assertEqual(ctx.exception.code, "E2EE_CRC_MISMATCH")

        # Missing key version prompts E2EE_UNLOCK_REQUIRED
        with self.assertRaises(e2ee.E2eeError) as ctx2:
            e2ee.unwrap_record_key(
                {"appKeyVersion": 999, "encryptedRecordKey": enc_rk, "recordIV": e2ee.b64u_encode(iv)},
                {100: app_key_b64},
            )
        self.assertEqual(ctx2.exception.code, "E2EE_UNLOCK_REQUIRED")

        # Error code mapping
        for code, expected in ((14000000, "E2EE_CODE_WRONG"), (32002, "E2EE_CODE_EXPIRED"), (10000000, "E2EE_RATE_LIMITED")):
            with self.assertRaises(e2ee.E2eeError) as ctx3:
                e2ee.keybag_unwrap_response({"code": code})
            self.assertEqual(ctx3.exception.code, expected)

        # calc_block_iv matches 128-bit big-endian counter addition
        for idx in (0, 1, 2, 63, 64, 1000, 65535):
            base = os.urandom(16)
            expected_iv = ((int.from_bytes(base, "big") + ((4 * idx) << 16)) & ((1 << 128) - 1)).to_bytes(16, "big")
            self.assertEqual(e2ee.calc_block_iv(base, idx), expected_iv)


class MiCloudBackupAuthPathsExifLedgerTest(unittest.TestCase):
    def test_cookie_filtering_and_curl_parser(self) -> None:
        msg = email.message.Message()
        msg.add_header("Set-Cookie", "passToken=EXPIRED; Path=/")
        msg.add_header("Set-Cookie", "old=val; Max-Age=0; Path=/")
        msg.add_header("Set-Cookie", "past=val; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Path=/")
        msg.add_header("Set-Cookie", "serviceToken=good_tok; Path=/; Secure")
        self.assertEqual(auth.parse_set_cookie_pairs(msg), {"serviceToken": "good_tok"})
        self.assertEqual(auth.find_expired_set_cookies(msg), ["passToken", "old", "past"])

        bash_curl = (
            "curl 'https://i.mi.com/common/check' \\\n"
            "  -H 'Cookie: userId=123456789; passToken=pt_abc; serviceToken=st_xyz; trust_device_auth_token=tr_1'"
        )
        parsed = auth.parse_curl_or_manual_credentials({"curlText": bash_curl})
        self.assertEqual(parsed["userId"], "123456789")
        self.assertEqual(parsed["accountCookies"]["passToken"], "pt_abc")
        self.assertEqual(parsed["cloudCookies"]["serviceToken"], "st_xyz")
        self.assertEqual(parsed["cloudCookies"]["trust_device_auth_token"], "tr_1")

        # account.xiaomi.com cURL should NOT blindly copy serviceToken into i.mi.com cloudCookies
        acct_curl = "curl 'https://account.xiaomi.com/pass/serviceLogin' -b 'userId=123456789; passToken=pt_ok; serviceToken=acct_only'"
        parsed_acct = auth.parse_curl_or_manual_credentials({"curlText": acct_curl})
        self.assertEqual(parsed_acct["accountCookies"]["passToken"], "pt_ok")
        self.assertNotIn("serviceToken", parsed_acct["cloudCookies"])

        # account.xiaomi.com URL containing i.mi.com in query string must still be treated as account-only
        acct_qs_curl = (
            "curl 'https://account.xiaomi.com/pass/serviceLogin?sid=i.mi.com&callback=https%3A%2F%2Fi.mi.com%2Fsts' "
            "-H 'Cookie: userId=123456789; passToken=pt_ok; serviceToken=acct_only'"
        )
        parsed_acct_qs = auth.parse_curl_or_manual_credentials({"curlText": acct_qs_curl})
        self.assertEqual(parsed_acct_qs["accountCookies"]["passToken"], "pt_ok")
        self.assertNotIn("serviceToken", parsed_acct_qs["cloudCookies"])

        # i.mi.com URL with account.xiaomi.com in Referer header must keep cloudCookies.serviceToken
        cloud_ref_curl = (
            "curl 'https://i.mi.com/status/lite/profile' "
            "-H 'Referer: https://account.xiaomi.com/' "
            "-H 'Cookie: userId=123456789; passToken=pt_ok; serviceToken=cloud_st'"
        )
        parsed_cloud_ref = auth.parse_curl_or_manual_credentials({"curlText": cloud_ref_curl})
        self.assertEqual(parsed_cloud_ref["cloudCookies"]["serviceToken"], "cloud_st")

        # Redirect cookie routing must require exact/subdomain boundary for account.xiaomi.com
        seen_cookies: dict[str, str] = {}

        def fake_redirect(url: str, *, headers: dict[str, str] | None = None, timeout: float = 30.0):
            seen_cookies[url] = (headers or {}).get("Cookie", "")
            resp = email.message.Message()
            if "evilaccount.xiaomi.com" in url:
                resp.add_header("Set-Cookie", "passToken=hijack; Path=/")
                resp.add_header("Location", "https://cn.account.xiaomi.com/pass")
                return 302, resp, b""
            return 200, resp, b""

        ac_jar = {"passToken": "orig_pt"}
        cc_jar = {"serviceToken": "cloud_st"}
        auth.follow_redirects_collecting_cookies(
            "https://evilaccount.xiaomi.com/step",
            account_cookies=ac_jar,
            cloud_cookies=cc_jar,
            http_fn=fake_redirect,
        )
        self.assertNotIn("passToken", seen_cookies["https://evilaccount.xiaomi.com/step"])
        self.assertEqual(ac_jar["passToken"], "orig_pt")
        self.assertEqual(cc_jar["passToken"], "hijack")
        self.assertIn("passToken=orig_pt", seen_cookies["https://cn.account.xiaomi.com/pass"])

    def test_redirect_location_validates_raw_characters_before_urljoin(self) -> None:
        start = "https://account.xiaomi.com/pass/login"
        transport = mock.Mock()
        with self.assertRaises(auth.MiCloudError) as caught:
            auth.follow_redirects_collecting_cookies(start + "\t", account_cookies={}, cloud_cookies={}, http_fn=transport)
        self.assertEqual(caught.exception.code, "UNTRUSTED_REDIRECT")
        transport.assert_not_called()
        for location in ("/pass/next\nstep", "/pass/next\x7fstep", "/pass/next\\step",
                         "../step?opaque=%5C%0A", "https://i.mi.com/sts?opaque=%5C"):
            with self.subTest(location=repr(location)):
                transport = mock.Mock(side_effect=[(302, {"Location": location}, b""), (200, {}, b"")])
                if any(ch in location for ch in ("\n", "\x7f", "\\")):
                    with self.assertRaises(auth.MiCloudError) as caught:
                        auth.follow_redirects_collecting_cookies(start, account_cookies={}, cloud_cookies={}, http_fn=transport)
                    self.assertEqual(caught.exception.code, "UNTRUSTED_REDIRECT")
                    self.assertEqual(transport.call_count, 1)
                else:
                    result = auth.follow_redirects_collecting_cookies(start, account_cookies={}, cloud_cookies={}, http_fn=transport)
                    self.assertEqual(result[0], 200)
                    self.assertEqual(transport.call_args.args[0], urllib.parse.urljoin(start, location))
                    self.assertEqual(transport.call_count, 2)

    def test_response_date_cookie_expiration_and_max_age_precedence(self) -> None:
        server_ts = 1735689600.0  # 2025-01-01T00:00:00Z
        date = "Wed, 01 Jan 2025 00:00:00 GMT"
        future = "Wed, 01 Jan 2025 00:01:00 GMT"
        past = "Tue, 31 Dec 2024 23:59:00 GMT"
        epoch = "Thu, 01 Jan 1970 00:00:00 GMT"
        headers = email.message.Message()
        headers.add_header("dAtE", date)
        for cookie in (
            f"ick=fixture; Expires={future}",
            "naive=fixture; Expires=Wed, 01 Jan 2025 00:01:00",
            f"past=fixture; Expires={past}",
            f"equal=fixture; Expires={date}",
            f"renew=fixture; Expires={epoch}; Max-Age=60",
            f"old=fixture; Max-Age=0; Expires={future}",
            f"negative=fixture; Max-Age=-10; Expires={future}",
            f"malformed_age=fixture; Max-Age=+60; Expires={past}",
            "explicit=EXPIRED; Max-Age=60",
            "empty=; Max-Age=60",
            f"legacy_clear=fixture; Expires={epoch}",
        ):
            headers.add_header("Set-Cookie", cookie)
        valid = {"ick": "fixture", "naive": "fixture", "renew": "fixture"}
        clears = ["past", "equal", "old", "negative", "malformed_age", "explicit", "empty", "legacy_clear"]

        # A fast local clock must not discard a short-lived valid server cookie;
        # a slow one must not revive a cookie the server has already expired.
        for offset in (600, -600):
            with self.subTest(offset=offset), mock.patch.object(auth.time, "time", return_value=server_ts + offset):
                self.assertEqual(auth.parse_set_cookie_pairs(headers), valid)
                self.assertEqual(auth.find_expired_set_cookies(headers), clears)

        # Without an unambiguous server Date, retain the previous conservative
        # local-clock filtering instead of accepting every non-epoch Expires.
        for missing_or_bad_date in ({}, {"DaTe": "invalid"}, {"Date": date, "date": future}):
            fallback = {**missing_or_bad_date, "set-cookie": [f"ick=fixture; Expires={future}"]}
            with mock.patch.object(auth.time, "time", return_value=server_ts + 600):
                self.assertEqual(auth.parse_set_cookie_pairs(fallback), {})
                self.assertEqual(auth.find_expired_set_cookies(fallback), ["ick"])
        with mock.patch.object(auth.time, "time", return_value=server_ts + 600):
            self.assertEqual(
                auth.parse_set_cookie_pairs({"DaTe": date, "set-cookie": f"ick=fixture; Expires={future}"}),
                {"ick": "fixture"},
            )
        with mock.patch.object(auth.time, "time", return_value=-1):
            self.assertEqual(auth.parse_set_cookie_pairs({"Set-Cookie": f"clear=fixture; Expires={epoch}"}), {})

        # On a UTC+8 local clock, timezone-less HTTP/cookie date text is still UTC.
        if hasattr(time, "tzset"):
            try:
                with mock.patch.dict(os.environ, {"TZ": "UTC-8"}):
                    time.tzset()
                    self.assertEqual(xiaomi_auth.http_date_timestamp("Wed, 01 Jan 2025 00:01:00"), server_ts + 60)
                    self.assertEqual(xiaomi_auth.response_date_timestamp({"Date": "Wed, 01 Jan 2025 00:00:00"}), server_ts)
                    self.assertEqual(auth.parse_set_cookie_pairs(headers), valid)
            finally:
                time.tzset()

    def test_password_captcha_cookie_with_server_date_and_fast_local_clock(self) -> None:
        server_ts = 1735689600.0
        submitted_cookies: list[str] = []

        def fake_http(url: str, *, headers: dict[str, str] | None = None, **_kw: Any):
            msg = email.message.Message()
            msg.add_header("Date", "Wed, 01 Jan 2025 00:00:00 GMT")
            if "/pass/serviceLogin?" in url:
                msg.add_header("Set-Cookie", "login_ctx=fixture; Expires=Wed, 01 Jan 2025 00:01:00 GMT")
                return 200, msg, json.dumps({"sid": "i.mi.com", "callback": "https://i.mi.com/sts", "_sign": "fixture", "qs": "fixture"}).encode("utf-8")
            if "/pass/serviceLoginAuth2" in url:
                cookie = (headers or {}).get("Cookie", "")
                submitted_cookies.append(cookie)
                if "ick=fixture_ick" not in cookie:
                    return 200, msg, b'{"captchaUrl":"/pass/getCode?t=1"}'
                return 200, msg, b'{"code":0,"userId":"1","passToken":"fixture"}'
            if "/pass/getCode" in url:
                msg.add_header("Content-Type", "image/png")
                msg.add_header("Set-Cookie", "ick=fixture_ick; Expires=Wed, 01 Jan 2025 00:01:00 GMT")
                return 200, msg, b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
            raise AssertionError(url)

        manager = auth.PasswordLoginManager(on_completed=lambda session, _rid: {"userId": session["userId"]}, http_fn=fake_http)
        with mock.patch.object(auth.time, "time", return_value=server_ts + 600):
            first = manager.start("fixture", "fixture-password")
            self.assertEqual(first["status"], "captcha_required")
            second = manager.start("fixture", "fixture-password", captcha_code="ABCD", flow_id=first["flowId"])
        self.assertEqual(second["status"], "completed")
        self.assertIn("login_ctx=fixture", submitted_cookies[0])
        self.assertIn("ick=fixture_ick", submitted_cookies[1])


    def test_cold_renew_rejects_error_after_intermediate_credential(self) -> None:
        session = {
            "userId": "100", "deviceId": "fixture",
            "accountCookies": {"userId": "100", "passToken": "fixture-old-pass"},
            "cloudCookies": {"serviceToken": "fixture-old-cloud"},
        }
        for terminal in (401, 403, 500, 302, 200, 204):
            with self.subTest(terminal=terminal):
                calls: list[str] = []
                persisted: list[dict[str, Any]] = []

                def _http(url: str, **_kw: Any):
                    calls.append(url)
                    h = email.message.Message()
                    if "serviceLogin" in url:
                        h.add_header("Location", "https://i.mi.com/sts?ticket=fixture")
                        return 302, h, b""
                    if "/sts" in url:
                        h.add_header("Set-Cookie", "serviceToken=fixture-new-cloud; Path=/")
                        h.add_header("Location", "https://i.mi.com/silentLogin")
                        return 302, h, b""
                    self.assertIn("/silentLogin", url)
                    return terminal, h, b"{}"

                client = auth.MiCloudClient(session, http_fn=_http, on_session_change=persisted.append)
                result = client.silent_renew(force=True)
                self.assertEqual(len(calls), 3)  # Never try an alternate route after failure with a partial credential.
                snap = client.session_snapshot()
                if terminal in (200, 204):
                    self.assertTrue(result["ok"])
                    self.assertEqual(snap["cloudCookies"]["serviceToken"], "fixture-new-cloud")
                    self.assertEqual(len(persisted), 1)
                else:
                    self.assertFalse(result["ok"])
                    self.assertEqual(snap["cloudCookies"]["serviceToken"], "fixture-old-cloud")
                    self.assertEqual(persisted, [])
                    self.assertEqual(result["kind"], "network_error" if terminal in (302, 500) else "auth_expired")
                    self.assertEqual(client.silent_renew()["reason"], "cooldown")
                    self.assertEqual(len(calls), 3)

    def test_keepalive_https_pool_reuse_stale_reconnect_and_fallback(self) -> None:
        import http.client

        created: list[Any] = []
        plan: dict[str, list[Any]] = {
            "actions": [
                ("ok", 200, b'{"ok":1}', False),
                ("ok", 200, b'{"ok":2}', False),
                ("raise", http.client.RemoteDisconnected("stale")),
                ("ok", 200, b'{"ok":3}', False),
            ]
        }

        class _FakeResp:
            def __init__(self, status: int, body: bytes, will_close: bool) -> None:
                self.status = status
                self._body = body
                self.will_close = will_close
                self.headers = email.message.Message()
                self.headers["Connection"] = "close" if will_close else "keep-alive"

            def getheader(self, name: str, default: Any = None) -> Any:
                return self.headers.get(name, default)

            def read(self) -> bytes:
                return self._body

            def close(self) -> None:
                pass

        class _FakeConn:
            def __init__(self, host: str, port: int, timeout: float = 30.0, context: Any = None) -> None:
                self.host = host
                self.port = port
                self.timeout = timeout
                self.sock = mock.Mock()
                self.closed = False
                self.requests = 0
                created.append(self)

            def request(self, method: str, path: str, body: Any = None, headers: Any = None) -> None:
                self.requests += 1

            def getresponse(self) -> _FakeResp:
                kind, *rest = plan["actions"].pop(0)
                if kind == "raise":
                    raise rest[0]
                return _FakeResp(*rest)

            def close(self) -> None:
                self.closed = True
                self.sock = None

        pool = auth._KeepAliveHttpsPool(max_per_host=2, idle_ttl=30.0)
        try:
            with mock.patch.object(auth.urllib.request, "getproxies", return_value={}), \
                 mock.patch.object(auth.http.client, "HTTPSConnection", _FakeConn):
                # Two GETs reuse a single connection.
                self.assertEqual(pool.request("https://i.mi.com/a")[2], b'{"ok":1}')
                self.assertEqual(pool.request("https://i.mi.com/b")[2], b'{"ok":2}')
                self.assertEqual(len(created), 1)
                self.assertEqual(created[0].requests, 2)

                # Reused stale socket retries once on a fresh connection.
                self.assertEqual(pool.request("https://i.mi.com/c")[2], b'{"ok":3}')
                self.assertEqual(len(created), 2)
                self.assertTrue(created[0].closed)

                # Fresh socket error must NOT retry.
                plan["actions"] = [("raise", http.client.RemoteDisconnected("fresh"))]
                with self.assertRaises(http.client.RemoteDisconnected):
                    pool.request("https://i.mi.com/d?x=1", method="POST")
                self.assertEqual(len(created), 3)

                # IncompleteRead on reused socket must NOT retry.
                plan["actions"] = [("ok", 200, b"partial", False)]
                orig_getresp = _FakeConn.getresponse

                def _incomplete_resp(self_c: _FakeConn) -> Any:
                    plan["actions"].pop(0)
                    raise http.client.IncompleteRead(b"partial")

                with mock.patch.object(_FakeConn, "getresponse", _incomplete_resp):
                    with self.assertRaises(http.client.IncompleteRead):
                        pool.request("https://i.mi.com/e")
                self.assertEqual(len(created), 3)
                _FakeConn.getresponse = orig_getresp

                # After concurrent reads, more than one idle socket may have expired at the peer.
                for _ in range(2):
                    stale = mock.Mock()
                    stale.getresponse.side_effect = http.client.RemoteDisconnected("expired at peer")
                    pool._return_idle(("i.mi.com", 443), stale)
                plan["actions"] = [("ok", 200, b"fresh", False)]
                self.assertEqual(pool.request("https://i.mi.com/f")[2], b"fresh")
                self.assertEqual(len(created), 4)

                # TLS EOF / connection abort before response headers is an idle socket failure.
                for failure in (auth.ssl.SSLEOFError("idle EOF"), ConnectionAbortedError("idle abort")):
                    prior = created[-1]
                    plan["actions"] = [("raise", failure), ("ok", 200, b"fresh", False)]
                    self.assertEqual(pool.request("https://i.mi.com/g")[2], b"fresh")
                    self.assertTrue(prior.closed)

                plan["actions"] = [("ok", 200, b"explicit close", False)]
                with mock.patch.object(_FakeConn, "request", autospec=True) as request:
                    prior = created[-1]
                    self.assertEqual(pool.request("https://i.mi.com/h", headers={"connection": "close"})[2], b"explicit close")
                    self.assertEqual([(k.lower(), v) for k, v in request.call_args.kwargs["headers"].items() if k.lower() == "connection"], [("connection", "close")])
                    self.assertIsNot(created[-1], prior)
                    self.assertTrue(created[-1].closed)

                # Retiring a pool must leave a borrowed connection alive until its request completes.
                plan["actions"] = [("ok", 200, b"borrowed", False)]
                def retire_during_request(conn, *args, **kwargs):
                    pool.close()
                    self.assertFalse(conn.closed)
                with mock.patch.object(_FakeConn, "request", autospec=True, side_effect=retire_during_request):
                    self.assertEqual(pool.request("https://i.mi.com/i")[2], b"borrowed")
                self.assertTrue(created[-1].closed)
                with mock.patch.object(auth, "default_http_request", return_value=(200, email.message.Message(), b"retired")) as fallback:
                    self.assertEqual(pool.request("https://i.mi.com/j")[2], b"retired")
                    fallback.assert_called_once()

            # Non-HTTPS or proxy present delegates to default_http_request.
            with mock.patch.object(auth.urllib.request, "getproxies", return_value={"https": "http://127.0.0.1:8080"}), \
                 mock.patch.object(auth, "default_http_request", return_value=(200, email.message.Message(), b"proxied")) as fb:
                self.assertEqual(pool.request("https://i.mi.com/p")[2], b"proxied")
                fb.assert_called_once()
            with mock.patch.object(auth.urllib.request, "getproxies", return_value={}), \
                 mock.patch.object(auth, "default_http_request", return_value=(200, email.message.Message(), b"plain")) as fb2:
                self.assertEqual(pool.request("http://example.invalid/p")[2], b"plain")
                fb2.assert_called_once()
        finally:
            pool.close()

    def test_cold_renew_preserves_existing_fallback_but_stops_on_api_denial(self) -> None:
        session = {
            "userId": "100",
            "accountCookies": {"userId": "100", "passToken": "fixture-pass"},
            "cloudCookies": {},
        }
        for terminal in (401, 403, 200):
            with self.subTest(terminal=terminal):
                calls: list[str] = []

                def _http(url: str, **_kw: Any):
                    calls.append(url)
                    h = email.message.Message()
                    if "serviceLogin" in url:
                        return 200, h, b"{}"  # Prior PC strategy did not mint a credential.
                    if "/api/user/login" in url:
                        return terminal, h, b'{"data":{"loginUrl":"https://i.mi.com/sts"}}'
                    self.assertIn("/sts", url)
                    h.add_header("Set-Cookie", "serviceToken=fixture-new-cloud; Path=/")
                    return 200, h, b"{}"

                client = auth.MiCloudClient(session, http_fn=_http)
                result = client.silent_renew(force=True)
                if terminal == 200:
                    self.assertTrue(result["ok"])
                    self.assertEqual(result["mode"], "api")
                    self.assertEqual(len(calls), 3)
                else:
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["kind"], "auth_expired")
                    self.assertEqual(len(calls), 2)
                    self.assertNotIn("serviceToken", client.session_snapshot()["cloudCookies"])

    def test_cold_silent_renew_and_network_vs_auth_distinction(self) -> None:
        calls: list[str] = []

        def fake_http(url: str, *, method: str = "GET", headers: dict[str, str] | None = None, data: bytes | None = None, timeout: float = 30.0):
            calls.append(url)
            if "serviceLogin" in url:
                h = email.message.Message()
                h.add_header("Location", "https://i.mi.com/sts?ticket=ok")
                return 302, h, b""
            if "/sts" in url:
                h = email.message.Message()
                h.add_header("Set-Cookie", "serviceToken=fresh_st; Path=/")
                h.add_header("Set-Cookie", "passToken=EXPIRED; Path=/")
                h.add_header("Location", "https://i.mi.com/silentLogin")
                return 302, h, b""
            return 200, email.message.Message(), b"{}"

        session = {
            "userId": "123456789",
            "deviceId": "wb_test",
            "accountCookies": {"userId": "123456789", "passToken": "orig_pt", "deviceId": "wb_test"},
            "cloudCookies": {"trust_device_auth_token": "old_trust"},
        }
        client = auth.MiCloudClient(session, http_fn=fake_http)
        res = client.silent_renew(force=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "pc_silent")
        snap = client.session_snapshot()
        self.assertEqual(snap["cloudCookies"]["serviceToken"], "fresh_st")
        self.assertEqual(snap["cloudCookies"]["trust_device_auth_token"], "old_trust")
        # Caller dict must stay isolated (copy-on-write snapshot semantics).
        self.assertNotIn("serviceToken", session["cloudCookies"])
        # passToken MUST NOT be clobbered by EXPIRED
        self.assertEqual(snap["accountCookies"]["passToken"], "orig_pt")

        # Network error distinction + cooldown
        def fail_net(_url: str, **_kw: Any):
            raise OSError("network unreachable")

        c_net = auth.MiCloudClient(
            {"userId": "123456", "accountCookies": {"userId": "123456", "passToken": "pt"}, "cloudCookies": {}},
            http_fn=fail_net,
        )
        r_net = c_net.silent_renew(force=True)
        self.assertFalse(r_net["ok"])
        self.assertEqual(r_net["kind"], "network_error")
        r_cd = c_net.silent_renew(force=False)
        self.assertEqual(r_cd["reason"], "cooldown")

        # Distinguish expired passToken vs 2FA interception.
        def expired_http(url: str, **_kw: Any):
            if "api/user/login" in url:
                return 200, email.message.Message(), b'{"code":0,"data":{"loginUrl":"https://account.xiaomi.com/pass/serviceLogin?sid=i.mi.com"}}'
            h = email.message.Message()
            h.add_header("Set-Cookie", "passToken=EXPIRED; Path=/pass")
            return 200, h, b"{}"

        c_exp = auth.MiCloudClient(
            {"userId": "123456", "accountCookies": {"userId": "123456", "passToken": "stale_pt"}, "cloudCookies": {}},
            http_fn=expired_http,
        )
        r_exp = c_exp.silent_renew(force=True)
        self.assertFalse(r_exp["ok"])
        self.assertEqual(r_exp["reason"], "pass_token_expired")

        def twofa_http(url: str, **_kw: Any):
            if "api/user/login" in url:
                return 200, email.message.Message(), b'{"code":0,"data":{"loginUrl":"https://account.xiaomi.com/pass/serviceLogin?sid=i.mi.com"}}'
            if "serviceLogin" in url:
                h = email.message.Message()
                h.add_header("Location", "https://account.xiaomi.com/fe/service/identity/authStart?context=1")
                return 302, h, b""
            return 200, email.message.Message(), b""

        c_2fa = auth.MiCloudClient(
            {"userId": "123456", "accountCookies": {"userId": "123456", "passToken": "pt"}, "cloudCookies": {}},
            http_fn=twofa_http,
        )
        r_2fa = c_2fa.silent_renew(force=True)
        self.assertFalse(r_2fa["ok"])
        self.assertEqual(r_2fa["reason"], "twofa_required")

    def test_private_album_two_stage_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_root = root / "u10001" / "data"
            parent = data_root / "小米云相册"
            parent.mkdir(parents=True)
            sandbox = DataPoolSandbox(root, "u10001", require_mount=False)

            # Valid hidden & visible targets do NOT auto-create directories
            eff_name, eff_logical, eff_host = paths.validate_private_album_target(
                sandbox, "/nas/pool0/u10001/data/小米云相册", "私密归档", True
            )
            self.assertEqual(eff_name, ".私密归档")
            self.assertEqual(eff_logical, "/nas/pool0/u10001/data/小米云相册/.私密归档")
            self.assertFalse(eff_host.exists())

            # Stage 1 rejects any dot in user input
            for bad in (".", "..", ".hidden", "foo.bar", "a/b", "a\\b", "CON", "  lead", "trail ", ""):
                with self.assertRaises(SecurityBoundaryError, msg=repr(bad)):
                    paths.validate_private_album_target(
                        sandbox, "/nas/pool0/u10001/data/小米云相册", bad, True
                    )

            # Stage 2 rejects reserved prefixes after dot prepend
            for reserved in ("xmhub-tmp", "xiaomi-plugin-hub-staging"):
                with self.assertRaises(SecurityBoundaryError, msg=reserved):
                    paths.validate_private_album_target(
                        sandbox, "/nas/pool0/u10001/data/小米云相册", reserved, True
                    )

            # Stage 2 rejects length > 120 chars after dot prepend
            with self.assertRaises(SecurityBoundaryError):
                paths.validate_private_album_target(
                    sandbox, "/nas/pool0/u10001/data/小米云相册", "a" * 120, True
                )

            # Stage 2 rejects case-insensitive sibling conflict
            (parent / ".MyVault").mkdir()
            with self.assertRaises(SecurityBoundaryError) as ctx:
                paths.validate_private_album_target(
                    sandbox, "/nas/pool0/u10001/data/小米云相册", "myvault", True
                )
            self.assertEqual(ctx.exception.code, "SUBFOLDER_CASE_CONFLICT")

            # Sandbox rejects /data and /nas/pool0/*/bak
            for forbidden_parent in ("/data/plugin", "/nas/pool0/u10001/bak"):
                with self.assertRaises(SecurityBoundaryError):
                    paths.validate_private_album_target(sandbox, forbidden_parent, "vault", True)

    def test_jpeg_exif_backfill_only_when_missing(self) -> None:
        minimal_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xda\x00\x02\xff\xd9"
        ts_ms = 1766400000000  # 2025-12-22 10:40:00 UTC
        patched, modified = exif.ensure_jpeg_datetime_original(minimal_jpeg, ts_ms)
        self.assertTrue(modified)
        self.assertIn(b"Exif\x00\x00", patched)
        # Running again must leave bytes untouched
        patched2, modified2 = exif.ensure_jpeg_datetime_original(patched, ts_ms)
        self.assertFalse(modified2)
        self.assertEqual(patched2, patched)
        # Non-JPEG untouched
        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x00"
        out_png, mod_png = exif.ensure_jpeg_datetime_original(png_bytes, ts_ms)
        self.assertFalse(mod_png)
        self.assertEqual(out_png, png_bytes)

    def test_ledger_uses_delete_journal_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Production default (no test patch active): DELETE + synchronous=NORMAL (1).
            db = ledger.AccountLedger(tmp_path / "acct.db")
            try:
                self.assertEqual(db.journal_mode(), "delete")
                self.assertEqual(int(db._conn.execute("PRAGMA synchronous;").fetchone()[0]), 1)
                self.assertEqual(db.get_cursor("t1", "1"), "0")
                self.assertEqual(db.get_cursor("t1", "1000"), "0")
                db.set_cursor("t1", "1", "42")
                self.assertEqual(db.get_cursor("t1", "1"), "42")
                self.assertEqual(db.get_cursor("t1", "1000"), "0")
                db.set_cursor("t1", "1000", "7")
                self.assertEqual(db.get_cursor("t1", "1000"), "7")
                db.record_synced_item(
                    task_id="t1", item_id="i1", album_id="1", is_shared=False,
                    file_name="a.jpg", rel_path="相机/a.jpg", size_bytes=123, sha1="abc", date_taken_ms=1000,
                )
                self.assertTrue(db.is_item_synced("t1", "i1"))
            finally:
                db.close()

            # Scoped test-only fast SQLite patch sets synchronous=OFF (0) and restores NORMAL (1) on exit.
            with _fast_sqlite_ledgers():
                fast_db = ledger.AccountLedger(tmp_path / "fast.db")
                try:
                    self.assertEqual(fast_db.journal_mode(), "delete")
                    self.assertEqual(int(fast_db._conn.execute("PRAGMA synchronous;").fetchone()[0]), 0)
                finally:
                    fast_db.close()

            restored_db = ledger.AccountLedger(tmp_path / "restored.db")
            try:
                self.assertEqual(int(restored_db._conn.execute("PRAGMA synchronous;").fetchone()[0]), 1)
            finally:
                restored_db.close()

            # Also restores cleanly when an exception unwinds the context.
            with self.assertRaises(RuntimeError):
                with _fast_sqlite_ledgers():
                    raise RuntimeError("boom")
            after_exc_db = ledger.AccountLedger(tmp_path / "after_exc.db")
            try:
                self.assertEqual(int(after_exc_db._conn.execute("PRAGMA synchronous;").fetchone()[0]), 1)
            finally:
                after_exc_db.close()


class _FakeMiCloudClient(auth.MiCloudClient):
    """Offline synthetic Xiaomi Cloud client supporting legacy RC4, E2EE CTR, and Private Album."""

    def __init__(self, session: dict[str, Any], on_change: Any, app_key_b64: str, media_store: dict[str, dict[str, Any]]) -> None:
        super().__init__(session, on_session_change=on_change)
        self._app_key_b64 = app_key_b64
        self._media_store = media_store
        self.fail_once: set[str] = set()
        self.fail_always: set[str] = set()
        self.allitems_calls: list[tuple[str, str]] = []
        self.storage_calls: list[str] = []

    def send_auto_renewal(self) -> bool:
        return True

    def common_check(self) -> dict[str, Any]:
        return {"http": 200, "code": 0, "result": "ok"}

    def silent_renew(self, *, force: bool = False) -> dict[str, Any]:
        self.session.setdefault("cloudCookies", {})["serviceToken"] = "mock_st"
        return {"ok": True, "mode": "pc_silent"}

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


class MiCloudBackupEndToEndServiceTest(unittest.TestCase):
    _REAL_DURABILITY_TESTS = frozenset({
        "test_restart_reconciles_only_stale_running_history_after_process_exit",
        "test_cloud_probe_round_robin_survives_ledger_reopen",
    })

    def setUp(self) -> None:
        super().setUp()
        _setup_fast_sqlite_ledgers(self, real_durability_tests=self._REAL_DURABILITY_TESTS)

    def test_pending_rebuild_primary_does_not_update_its_existing_companion(self):
        for kind, side_name, option in (
            ("gallery", "file.jpg.xmp", "xmpSidecar"),
            ("recorder", "file.mp3.json", "metadataSidecar"),
        ):
            with self.subTest(kind=kind), _isolated_micloud_fixture(lambda *_: self.fail("unexpected cloud access")) as (svc, _, data, aid):
                root = data / "fixture"
                root.mkdir()
                side = root / side_name
                side.write_bytes(b"previous companion")
                primary = root / side_name.rsplit(".", 1)[0]
                primary.write_bytes(b"pending local original")
                task = dict(id="t", accountId=aid, taskType=kind, targetDir="/nas/pool0/u100/data/fixture", **{option: True})
                book = svc._get_ledger(aid)
                book.mark_rebuild_started("t")
                cloud_digest = hashlib.sha1(b"cloud version").hexdigest()
                book.record_rebuild_conflict("t", "a", "album", False, primary.name, primary.name,
                    "REBUILD_CONFLICT", "fixture", "{}", cloud_sha1=cloud_digest)
                book.record_rebuild_sidecar("t", "sidecar:a", side_name, hashlib.sha1(side.read_bytes()).hexdigest())
                item = dict(id="a", fileName=primary.name, sha1=cloud_digest, geoInfo={"address": "new"})
                stats = dict(downloaded=0, skipped=0, failed=0, bytes=0)
                args = dict(task=task, client=None, ledger=book, item=item, cancel_event=threading.Event(), stats=stats)
                if kind == "gallery":
                    svc._process_single_item(**args, gallery_keys={}, album_names={}, album_id="album", is_shared=False)
                else:
                    svc._process_single_recording(**args, micloud_keys={})
                self.assertEqual(stats["failed"], 1)
                self.assertEqual(primary.read_bytes(), b"pending local original")
                self.assertEqual(side.read_bytes(), b"previous companion")
                self.assertTrue(book.is_rebuild_conflict_pending("t", "a"))

    def test_sync_legacy_rc4_e2ee_ctr_private_album_retries_and_wsgi(self) -> None:
        app_key_b64 = e2ee.b64u_encode(os.urandom(32))
        block_size = 4 * 1024 * 1024

        # Item 1: legacy RC4 2-block image in album 1
        plain_rc4 = b"\xff\xd8\xff\xe0" + os.urandom(block_size + 100)
        sec_key = os.urandom(16)
        b0_rc4 = plain_rc4[:block_size]
        b1_rc4 = plain_rc4[block_size:]
        # Same RC4 key initialized per block
        w0_rc4 = crypto_openssl.Rc4Stream(sec_key).update(b0_rc4)
        w1_rc4 = crypto_openssl.Rc4Stream(sec_key).update(b1_rc4)

        # Item 2: E2EE AES-256-CTR 2-block photo in album 1
        plain_e2ee = b"\xff\xd8\xff\xe0" + os.urandom(block_size + 200)
        rk = os.urandom(32)
        riv = os.urandom(16)
        enc_rk = _encrypt_record_key_be(rk, riv, app_key_b64)
        w_e2ee: list[bytes] = []
        blk_e2ee: list[dict[str, Any]] = []
        for idx in range(2):
            part = plain_e2ee[idx * block_size : (idx + 1) * block_size]
            with crypto_openssl.Aes256CtrStream(rk, e2ee.calc_block_iv(riv, idx), encrypt=True) as enc:
                w_e2ee.append(enc.update(part) + enc.finalize())
            blk_e2ee.append({"sha1": hashlib.sha1(part).hexdigest(), "urls": [f"mock://item_e2ee/{idx}"], "size": len(part)})

        # Item 3: Private Album (1000) E2EE image
        plain_priv = b"\xff\xd8\xff\xe0" + b"private-image-payload"
        with crypto_openssl.Aes256CtrStream(rk, e2ee.calc_block_iv(riv, 0), encrypt=True) as enc:
            w_priv = enc.update(plain_priv) + enc.finalize()

        # Item 4: Permanent failing item to verify retry isolation
        media_store: dict[str, dict[str, Any]] = {
            "item_rc4": {
                "item": {"id": "item_rc4", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "legacy.jpg", "size": len(plain_rc4), "sha1": hashlib.sha1(plain_rc4).hexdigest(), "dateTaken": 1700000000000},
                "wire_blocks": [w0_rc4, w1_rc4],
                "storage": {
                    "kss": {
                        "secure_key": sec_key.hex(),
                        "blocks": [
                            {"sha1": hashlib.sha1(b0_rc4).hexdigest(), "urls": ["mock://item_rc4/0"], "size": len(b0_rc4)},
                            {"sha1": hashlib.sha1(b1_rc4).hexdigest(), "urls": ["mock://item_rc4/1"], "size": len(b1_rc4)},
                        ],
                    }
                },
            },
            "item_e2ee": {
                "item": {"id": "item_e2ee", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "e2ee.jpg", "size": len(plain_e2ee), "sha1": hashlib.sha1(plain_e2ee).hexdigest(), "dateTaken": 1766400000000},
                "wire_blocks": w_e2ee,
                "storage": {
                    "kss": {"blocks": blk_e2ee},
                    "encryptInfo": {"appKeyVersion": 100, "encryptedRecordKey": enc_rk, "recordIV": e2ee.b64u_encode(riv)},
                },
            },
            "item_priv": {
                "item": {"id": "item_priv", "groupId": "1000", "type": "image", "mimeType": "image/jpeg", "fileName": "secret.jpg", "size": len(plain_priv), "sha1": hashlib.sha1(plain_priv).hexdigest(), "dateTaken": 1766400000000},
                "wire_blocks": [w_priv],
                "storage": {
                    "kss": {"blocks": [{"sha1": hashlib.sha1(plain_priv).hexdigest(), "urls": ["mock://item_priv/0"], "size": len(plain_priv)}]},
                    "encryptInfo": {"appKeyVersion": 100, "encryptedRecordKey": enc_rk, "recordIV": e2ee.b64u_encode(riv)},
                },
            },
            "item_bad": {
                "item": {"id": "item_bad", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "broken.jpg", "size": 10, "sha1": hashlib.sha1(b"0123456789").hexdigest(), "dateTaken": 1766400000000},
                "wire_blocks": [b"0123456789"],
                "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(b"0123456789").hexdigest(), "urls": ["mock://item_bad/0"], "size": 10}]}},
            },
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)

            fake_client_holder: dict[str, _FakeMiCloudClient] = {}

            def _factory(session: dict[str, Any], cb: Any):
                c = _FakeMiCloudClient(session, cb, app_key_b64, media_store)
                c.fail_always.add("item_bad")
                fake_client_holder["c"] = c
                return c

            svc = service.MiCloudBackupService(
                state_dir,
                sandbox,
                client_factory=_factory,
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                # Import credentials and inject E2EE key
                imp = svc.import_credentials({"userId": "123456789", "passToken": "secret_pt_never_echo"})
                aid = imp["account"]["accountId"]
                svc._e2ee_keys[aid] = {
                    "zone": 301,
                    "maxAppKeyVersion": "100",
                    "gallery": [{"appKeyVersion": 100, "appKey": app_key_b64}],
                    "micloud": [],
                }
                svc._save_secrets_locked()

                # Albums MUST exclude 1000 from normal list
                albs = svc.get_albums(aid)
                self.assertEqual([a["albumId"] for a in albs["albums"]], ["1"])
                self.assertTrue(albs["privateAlbum"]["present"])
                self.assertEqual(albs["privateAlbum"]["count"], 1)

                # Save task with Private Album enabled + hidden dot folder (no premature mkdir!)
                saved = svc.save_task({
                    "name": "测试任务",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiBackup",
                    "selectedAlbumIds": ["1", "1000"],  # "1000" must be stripped from selectedAlbumIds
                    "includePrivateAlbum": True,
                    "privateAlbumConfirmed": True,
                    "privateParentPath": "/nas/pool0/u10001/data/MiBackup",
                    "privateFolderName": "私密归档",
                    "privateHideDot": True,
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                tid = saved["task"]["id"]
                self.assertNotIn("1000", saved["task"]["selectedAlbumIds"])
                self.assertFalse((pool_mount / "u10001" / "data" / "MiBackup").exists())

                # Run job synchronously
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())

                # Verify outputs
                legacy_file = pool_mount / "u10001" / "data" / "MiBackup" / "相机" / "legacy.jpg"
                e2ee_file = pool_mount / "u10001" / "data" / "MiBackup" / "相机" / "e2ee.jpg"
                priv_file = pool_mount / "u10001" / "data" / "MiBackup" / ".私密归档" / "secret.jpg"
                self.assertEqual(legacy_file.read_bytes(), plain_rc4)
                self.assertEqual(e2ee_file.read_bytes(), plain_e2ee)
                self.assertEqual(priv_file.read_bytes(), plain_priv)
                self.assertEqual(int(legacy_file.stat().st_mtime), 1700000000)

                # Verify /gallery/allitems sent explicit per-album groupId and stored independent cursors
                self.assertEqual(sorted(fake_client_holder["c"].allitems_calls), [("1", "0"), ("1000", "0")])
                lgr = svc._get_ledger(aid)
                self.assertEqual(lgr.get_cursor(tid, "1"), "99")
                self.assertEqual(lgr.get_cursor(tid, "1000"), "7")
                self.assertEqual(lgr.get_cursor(tid, "2"), "0")

                # Adding a brand-new album (2) later starts from tag 0 while keeping album 1/1000 cursors
                saved_added = svc.save_task({
                    "id": tid,
                    "name": "测试任务",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiBackup",
                    "selectedAlbumIds": ["1", "2"],
                    "includePrivateAlbum": True,
                    "privateParentPath": "/nas/pool0/u10001/data/MiBackup",
                    "privateFolderName": "私密归档",
                    "privateHideDot": True,
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                self.assertEqual(saved_added["task"]["id"], tid)
                fake_client_holder["c"].allitems_calls.clear()
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(
                    sorted(fake_client_holder["c"].allitems_calls),
                    [("1", "99"), ("1000", "7"), ("2", "0")],
                )

                # Verify secret never leaks in API state
                state_json = json.dumps(svc.get_state(), ensure_ascii=False)
                self.assertNotIn("secret_pt_never_echo", state_json)
                self.assertNotIn(app_key_b64, state_json)

                # Verify failed item isolated and retried
                failed = svc.list_failed_items(tid)["items"]
                self.assertEqual([x["itemId"] for x in failed], ["item_bad"])
                fake_client_holder["c"].fail_always.clear()
                svc.enqueue_task(tid, mode="retry_failed", trigger_type="retry")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_failed_items(tid)["items"], [])

                # Verify WSGI REMOTE_USER owner enforcement
                wsgi = mcb_app.create_application(svc)
                captured: dict[str, Any] = {}

                def start_resp(status: str, headers: list[tuple[str, str]]) -> None:
                    captured["status"] = status
                    captured["headers"] = dict(headers)

                body_403 = b"".join(
                    wsgi({"REQUEST_METHOD": "GET", "PATH_INFO": "/api/state", "REMOTE_USER": "u99999", "QUERY_STRING": ""}, start_resp)
                )
                self.assertTrue(captured["status"].startswith("403"))
                self.assertFalse(json.loads(body_403)["ok"])

                body_200 = b"".join(
                    wsgi({"REQUEST_METHOD": "GET", "PATH_INFO": "/api/state", "REMOTE_USER": "u10001", "QUERY_STRING": ""}, start_resp)
                )
                self.assertTrue(captured["status"].startswith("200"))
                self.assertTrue(json.loads(body_200)["ok"])
            finally:
                svc.close()

    def test_app_module_bootstrap_under_runtime_env(self) -> None:
        from hub.signing import extract_verified_bundle
        from scripts.build_catalog import build_catalog
        from scripts.verify_release import verify_release_catalog

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = root / "catalog"
            built = build_catalog(catalog, root / "fixture-signing.pem", create_key=True, plugin_ids=["micloudbackup"])
            self.assertEqual(verify_release_catalog(catalog, repo_root=REPO_ROOT)["verifiedPackages"], ["micloudbackup"])
            unpacked = root / "unpacked"
            extract_verified_bundle(catalog / built["catalog"]["packages"][0]["bundle"], unpacked)
            runtime = unpacked / "runtime"
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            env = {
                **os.environ,
                "XMHUB_PLUGIN_ID": "micloudbackup",
                "NAS_USER_ID": "u10001",
                "XMHUB_STATE_DIR": str(state_dir),
                "XMHUB_POOL_MOUNT": str(pool_mount),
                "XMHUB_REQUIRE_POOL_MOUNT": "0",
                "XMHUB_LOG_DIR": str(root / "logs"),
                "XMHUB_LOG_SETTINGS_FILE": "",
                "XMHUB_NOTIFICATION_SOCKET": str(root / "notifications.sock"),
            }
            script = (
                "import importlib, json, pathlib, sys, time; "
                "runtime = pathlib.Path(sys.argv[1]); "
                "sys.path[:0] = [str(runtime / 'backend'), str(runtime)]; "
                "mod = importlib.import_module('app'); "
                "sdk = importlib.import_module('sdk_http'); "
                "app = sdk.plugin_application('micloudbackup', 'u10001', 'fixture', runtime / 'ui', mod.application); "
                "status = []; "
                "payload = b''.join(app({'PATH_INFO': '/plugin/u10001/micloudbackup/api/state', "
                "'REQUEST_METHOD': 'GET', 'QUERY_STRING': '', 'HTTP_X_XIAOMI_AUTHENTICATED_USER': 'u10001', "
                "'HTTP_X_XIAOMI_PROXY_TOKEN': 'fixture'}, lambda s, h: status.append(s))); "
                "assert status == ['200 OK'] and json.loads(payload)['ok']; "
                "assert callable(mod.application); "
                "assert callable(mod.defer_update); "
                "assert mod.defer_update() == (False, ''); "
                "assert callable(mod.begin_shutdown); "
                "assert callable(mod.shutdown); "
                "assert mod.MANAGED_SHUTDOWN_SECONDS == 29.0; "
                "mod.begin_shutdown(); "
                "assert mod._service._stop_event.is_set(); "
                "close=mod._service.close; budgets=[]; "
                "mod._service.close=lambda timeout: budgets.append(timeout) or close(timeout=timeout); "
                "time.sleep(0.05); "
                "assert mod.shutdown() is True; assert mod.shutdown() is True; "
                "assert len(budgets)==1 and 0 < budgets[0] < mod.MANAGED_SHUTDOWN_SECONDS-0.02; "
                "print('BOOTSTRAP_OK')"
            )
            res = subprocess.run(
                [sys.executable, "-I", "-X", "utf8", "-c", script, str(runtime)],
                cwd=unpacked,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
            self.assertIn("BOOTSTRAP_OK", res.stdout)

    def test_lazy_ensure_host_dir_invoked_for_normal_and_private(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            ensured_calls: list[tuple[str, bool]] = []
            orig_ensure = sandbox.ensure_host_dir

            def tracking_ensure(raw_path: str, *, validate_new_segments: bool = True):
                ensured_calls.append((raw_path, validate_new_segments))
                return orig_ensure(raw_path, validate_new_segments=validate_new_segments)

            sandbox.ensure_host_dir = tracking_ensure  # type: ignore[method-assign]
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            plain = b"\xff\xd8\xff\xe0hello"
            media_store = {
                "n1": {
                    "item": {"id": "n1", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "n1.jpg", "size": len(plain), "sha1": hashlib.sha1(plain).hexdigest(), "dateTaken": 1766400000000},
                    "wire_blocks": [plain],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(plain).hexdigest(), "urls": ["mock://n1/0"], "size": len(plain)}]}},
                },
                "p1": {
                    "item": {"id": "p1", "groupId": "1000", "type": "image", "mimeType": "image/jpeg", "fileName": "p1.jpg", "size": len(plain), "sha1": hashlib.sha1(plain).hexdigest(), "dateTaken": 1766400000000},
                    "wire_blocks": [plain],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(plain).hexdigest(), "urls": ["mock://p1/0"], "size": len(plain)}]}},
                },
            }
            svc = service.MiCloudBackupService(
                state_dir,
                sandbox,
                client_factory=lambda s, cb: _FakeMiCloudClient(s, cb, app_key_b64, media_store),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                saved = svc.save_task({
                    "name": "lazy",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Nested/Target",
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": True,
                    "privateAlbumConfirmed": True,
                    "privateParentPath": "/nas/pool0/u10001/data/Nested/PrivParent",
                    "privateFolderName": "MySecret",
                    "privateHideDot": True,
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                # Nothing created during save_task
                self.assertEqual(ensured_calls, [])
                self.assertFalse((pool_mount / "u10001" / "data" / "Nested").exists())

                svc.enqueue_task(saved["task"]["id"])
                self.assertTrue(svc.run_next_job_sync())

                # Sandbox ensure_host_dir was invoked for normal dir, private parent, and private hidden dot dir
                self.assertIn(("/nas/pool0/u10001/data/Nested/Target/相机", True), ensured_calls)
                self.assertIn(("/nas/pool0/u10001/data/Nested/PrivParent", True), ensured_calls)
                self.assertIn(("/nas/pool0/u10001/data/Nested/PrivParent/.MySecret", False), ensured_calls)
                self.assertEqual((pool_mount / "u10001" / "data" / "Nested" / "Target" / "相机" / "n1.jpg").read_bytes(), plain)
                self.assertEqual((pool_mount / "u10001" / "data" / "Nested" / "PrivParent" / ".MySecret" / "p1.jpg").read_bytes(), plain)
            finally:
                svc.close()

    def test_download_redirect_ssrf_and_valid_https_follow(self) -> None:
        client = auth.MiCloudClient(
            {"userId": "123456", "accountCookies": {"passToken": "pt"}, "cloudCookies": {"serviceToken": "st"}},
        )

        class _FakeOpener:
            def __init__(self, handler_fn):
                self._handler = handler_fn

            def open(self, req: Any, timeout: float = 90.0):
                return self._handler(req.full_url, timeout)

        # 302 redirect to loopback MUST be rejected with UNTRUSTED_DOWNLOAD_URL
        def _to_loopback(url: str, _timeout: float):
            if url == "https://cdn.example.com/b0":
                hdrs = email.message.Message()
                hdrs.add_header("Location", "http://127.0.0.1:18120/secret")
                raise urllib.error.HTTPError(url, 302, "Found", hdrs, io.BytesIO(b""))
            raise AssertionError(f"Unexpected request to {url}")

        with mock.patch.object(auth.urllib.request, "build_opener", return_value=_FakeOpener(_to_loopback)):
            with self.assertRaises(auth.MiCloudError) as ctx:
                client.open_download_stream("https://cdn.example.com/b0")
            self.assertEqual(ctx.exception.code, "UNTRUSTED_DOWNLOAD_URL")

        # Valid 302 redirect to another public HTTPS CDN MUST succeed
        def _to_cdn2(url: str, _timeout: float):
            if url == "https://cdn.example.com/b0":
                hdrs = email.message.Message()
                hdrs.add_header("Location", "https://cdn2.example.com/b0")
                raise urllib.error.HTTPError(url, 302, "Found", hdrs, io.BytesIO(b""))
            if url == "https://cdn2.example.com/b0":
                return _make_fake_response(b"ok-bytes")
            raise AssertionError(f"Unexpected request to {url}")

        with mock.patch.object(auth.urllib.request, "build_opener", return_value=_FakeOpener(_to_cdn2)):
            resp = client.open_download_stream("https://cdn.example.com/b0")
            try:
                self.assertEqual(resp.read(), b"ok-bytes")
            finally:
                resp.close()

    def test_password_captcha_preserves_set_cookie(self) -> None:
        seen_auth2_cookies: list[str] = []
        tiny_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

        def _fake_http(
            url: str,
            *,
            method: str = "GET",
            headers: dict[str, str] | None = None,
            data: bytes | None = None,
            timeout: float = 30.0,
        ):
            cookie_hdr = (headers or {}).get("Cookie", "")
            msg = email.message.Message()
            if "/pass/serviceLogin?" in url:
                body = (
                    "&&&START&&&"
                    + json.dumps({"sid": "i.mi.com", "callback": "https://i.mi.com/sts", "_sign": "sig", "qs": "qs"})
                ).encode("utf-8")
                return 200, msg, body
            if "/pass/serviceLoginAuth2" in url:
                seen_auth2_cookies.append(cookie_hdr)
                if "ick=cap_cookie_123" not in cookie_hdr:
                    body = ("&&&START&&&" + json.dumps({"captchaUrl": "/pass/getCode?t=1"})).encode("utf-8")
                    return 200, msg, body
                body = ("&&&START&&&" + json.dumps({"code": 0, "userId": "123456", "passToken": "pt_ok"})).encode("utf-8")
                return 200, msg, body
            if "/pass/getCode" in url:
                msg.add_header("Content-Type", "image/png")
                msg.add_header("Set-Cookie", "ick=cap_cookie_123; Path=/")
                return 200, msg, tiny_png
            raise AssertionError(f"Unexpected URL: {url}")

        mgr = auth.PasswordLoginManager(on_completed=lambda s, _rid: {"userId": s["userId"]})
        mgr._http_fn = _fake_http
        r1 = mgr.start("user@example.com", "pw")
        self.assertEqual(r1["status"], "captcha_required")
        self.assertTrue(r1["captchaDataUrl"].startswith("data:image/png;base64,"))
        # Second attempt MUST send the `ick` cookie captured from /pass/getCode
        r2 = mgr.start("user@example.com", "pw", captcha_code="ABCD", flow_id=r1["flowId"])
        self.assertEqual(r2["status"], "completed")
        self.assertGreaterEqual(len(seen_auth2_cookies), 2)
        self.assertIn("ick=cap_cookie_123", seen_auth2_cookies[1])

    def test_login_cannot_duplicate_or_restore_account_changed_during_cloud_check(self) -> None:
        # Schedule each competing operation precisely between lookup and commit.
        during_check: list[Any] = []
        clients: list[Any] = []
        retired: list[tuple[Any, bool]] = []

        class Client(_FakeMiCloudClient):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                clients.append(self)

            def close(self):
                retired.append((self, svc._lock._is_owned()))
                super().close()

            def common_check(self):
                if during_check:
                    during_check.pop()()
                return super().common_check()

        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as cleanup:
            root = Path(tmp)
            (root / "pool" / "u10001" / "data").mkdir(parents=True)
            svc = service.MiCloudBackupService(
                root / "state", DataPoolSandbox(root / "pool", "u10001", require_mount=False),
                client_factory=lambda s, cb: Client(s, cb, "", {}), start_scheduler=False, start_realtime=False,
                retry_backoff_sec=0.0,
            )
            cleanup.callback(svc.close)
            creds = {"userId": "123456", "passToken": "fixture"}
            during_check.append(lambda: svc.import_credentials(creds))
            with self.assertRaises(auth.MiCloudError) as duplicate:
                svc.import_credentials(creds)
            self.assertEqual((duplicate.exception.code, duplicate.exception.status), ("ACCOUNT_ALREADY_EXISTS", 409))
            [account] = svc.get_state()["accounts"]
            aid = account["accountId"]
            self.assertEqual(retired, [(clients[0], False)])

            # A failed ordinary re-login retires its candidate but leaves the current client.
            def refuse():
                raise auth.MiCloudError("NETWORK_ERROR", "synthetic")
            during_check.append(refuse)
            with self.assertRaises(auth.MiCloudError):
                svc.import_credentials(dict(creds, reloginAccountId=aid))
            self.assertEqual(retired[-1], (clients[2], False))
            self.assertIs(svc._get_client(aid), clients[1])

            svc.import_credentials(dict(creds, reloginAccountId=aid))
            self.assertIs(svc._get_client(aid), clients[3])
            self.assertEqual(retired[-1], (clients[1], False))

            during_check.append(lambda: svc.delete_account(aid))
            with self.assertRaises(auth.MiCloudError) as deleted:
                svc.import_credentials(dict(creds, reloginAccountId=aid))
            self.assertEqual((deleted.exception.code, deleted.exception.status), ("ACCOUNT_NOT_FOUND", 404))
            self.assertEqual(svc.get_state()["accounts"], [])
            self.assertCountEqual(retired, [(item, False) for item in clients])

    def test_relogin_mismatch_and_task_account_immutable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _FakeMiCloudClient(s, cb, app_key_b64, {}),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid1 = svc.import_credentials({"userId": "111111111", "passToken": "pt1"})["account"]["accountId"]
                aid2 = svc.import_credentials({"userId": "222222222", "passToken": "pt2"})["account"]["accountId"]

                # Relogin with a different userId MUST be rejected with 409 RELOGIN_USER_MISMATCH
                with self.assertRaises(auth.MiCloudError) as ctx:
                    svc.import_credentials({"userId": "999888777", "passToken": "pt_other", "reloginAccountId": aid1})
                self.assertEqual(ctx.exception.code, "RELOGIN_USER_MISMATCH")
                self.assertEqual(ctx.exception.status, 409)
                self.assertEqual(svc._accounts_meta[aid1]["userId"], "111111111")

                # Editing an existing task with a different accountId MUST be rejected with 400
                saved = svc.save_task({
                    "name": "t1",
                    "accountId": aid1,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                tid = saved["task"]["id"]
                with self.assertRaises(auth.MiCloudError) as ctx2:
                    svc.save_task({
                        "id": tid,
                        "name": "t1",
                        "accountId": aid2,
                        "targetDir": "/nas/pool0/u10001/data/Mi",
                        "selectedAlbumIds": ["1"],
                        "dirPreset": "album_flat",
                        "schedule": "manual",
                    })
                self.assertEqual(ctx2.exception.code, "TASK_ACCOUNT_IMMUTABLE")
                self.assertEqual(ctx2.exception.status, 400)
            finally:
                svc.close()

    def test_retry_failed_status_empty_page_and_progress_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            big_payload = os.urandom(3 * 64 * 1024 + 500)
            media_store = {
                "big1": {
                    "item": {"id": "big1", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "big.jpg", "size": len(big_payload), "sha1": hashlib.sha1(big_payload).hexdigest(), "dateTaken": 1700000000000},
                    "wire_blocks": [big_payload],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(big_payload).hexdigest(), "urls": ["mock://big1/0"], "size": len(big_payload)}]}},
                },
                "bad1": {
                    "item": {"id": "bad1", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "bad.jpg", "size": 10, "sha1": hashlib.sha1(b"0123456789").hexdigest(), "dateTaken": 1700000000000},
                    "wire_blocks": [b"0123456789"],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(b"0123456789").hexdigest(), "urls": ["mock://bad1/0"], "size": 10}]}},
                },
            }

            client_holder: dict[str, _FakeMiCloudClient] = {}

            def _factory(s: dict[str, Any], cb: Any):
                c = _FakeMiCloudClient(s, cb, app_key_b64, media_store)
                c.fail_always.add("bad1")
                client_holder["c"] = c
                return c

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=_factory,
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                tid = svc.save_task({
                    "name": "t_prog",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]

                observed_bytes: list[int] = []
                observed_percents: list[float] = []
                orig_update = svc._update_progress

                def _spy_update(**kw: Any) -> None:
                    if "bytes" in kw:
                        observed_bytes.append(int(kw["bytes"]))
                    if isinstance(kw.get("percent"), (int, float)):
                        observed_percents.append(float(kw["percent"]))
                    orig_update(**kw)

                svc._update_progress = _spy_update  # type: ignore[method-assign]
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                # Progress bytes must strictly increase across multiple 64 KiB chunks
                self.assertGreaterEqual(max(observed_bytes), len(big_payload))
                self.assertGreater(len(set(b for b in observed_bytes if b > 0)), 2)
                # Real progress percent must advance monotonically from intermediate values to 100.0 (never stuck at 50)
                self.assertTrue(any(0.0 < p < 100.0 and p != 50.0 for p in observed_percents), observed_percents)
                self.assertEqual(observed_percents[-1], 100.0)
                self.assertEqual(observed_percents, sorted(observed_percents))

                # Retry when ALL failed items still fail MUST record status == "failed"
                svc.enqueue_task(tid, mode="retry_failed", trigger_type="retry")
                self.assertTrue(svc.run_next_job_sync())
                runs = svc.list_runs(task_id=tid, limit=5)
                self.assertEqual(runs[0]["status"], "failed")
                self.assertEqual(runs[0]["failedCount"], 1)

                # Empty page with lastPage=False and advancing syncTag must continue paging
                pages = [
                    (200, {"code": 0, "data": {"content": [], "syncTag": "10", "lastPage": False}}),
                    (200, {"code": 0, "data": {"content": [{"id": "x1"}], "syncTag": "20", "lastPage": True}}),
                ]
                idx = {"i": 0}

                class _EmptyPageClient:
                    def get_json(self, _path: str):
                        res = pages[idx["i"]]
                        idx["i"] += 1
                        return res

                batches = list(gallery.iter_all_items_batches(_EmptyPageClient(), album_id="1", sync_tag="0"))
                self.assertEqual(len(batches), 2)
                self.assertEqual(batches[0][0], [])
                self.assertEqual(batches[1][0], [{"id": "x1"}])
            finally:
                svc.close()

    def test_gallery_temp_id_sanitization_and_multiblock_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            dest = pool_mount / "u10001" / "data" / "album"
            dest.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)

            bad_payload = b"hello"
            item = {
                "id": "../escape/x",
                "type": "image",
                "mimeType": "image/jpeg",
                "fileName": "safe.jpg",
                "size": len(bad_payload),
                "sha1": hashlib.sha1(bad_payload).hexdigest(),
                "dateTaken": 1700000000000,
            }
            block_abort_seen = threading.Event()
            block_started = threading.Event()

            class _SlowFailClient:
                def get_json(self, _path: str):
                    return 200, {
                        "code": 0,
                        "data": {
                            "kss": {
                                "blocks": [
                                    {"sha1": "deadbeef", "urls": ["mock://b0"], "size": 5},
                                    {"sha1": "deadbeef", "urls": ["mock://b1"], "size": 5},
                                ]
                            }
                        },
                    }

                def open_download_stream(self, url: str, timeout: float = 90.0):
                    if url == "mock://b0":
                        raise RuntimeError("boom")
                    block_started.set()

                    class _SlowResp:
                        status = 200
                        _reads = 0

                        def read(self, _n: int) -> bytes:
                            self._reads += 1
                            if self._reads == 1:
                                return b"a"
                            time.sleep(0.05)
                            if self._reads > 20:
                                return b""
                            return b"a"

                        def close(self) -> None:
                            block_abort_seen.set()

                    return _SlowResp()

            t0 = time.monotonic()
            with self.assertRaises(auth.MiCloudError):
                gallery.download_and_decrypt_item(
                    _SlowFailClient(),
                    item,
                    is_shared=False,
                    gallery_keys={},
                    sandbox=sandbox,
                    dest_dir=dest,
                    final_filename="safe.jpg",
                )
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.8)
            self.assertFalse((dest / "escape").exists())
            self.assertFalse((dest.parent / "escape").exists())

    def test_delete_account_while_running_keeps_worker_alive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            plain = b"media-bytes-123"
            slow_entered = threading.Event()
            release_slow = threading.Event()
            media_store = {
                "slow1": {
                    "item": {"id": "slow1", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "s1.jpg", "size": len(plain), "sha1": hashlib.sha1(plain).hexdigest(), "dateTaken": 1700000000000},
                    "wire_blocks": [plain],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(plain).hexdigest(), "urls": ["mock://slow1/0"], "size": len(plain)}]}},
                },
                "fast2": {
                    "item": {"id": "fast2", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "f2.jpg", "size": len(plain), "sha1": hashlib.sha1(plain).hexdigest(), "dateTaken": 1700000000000},
                    "wire_blocks": [plain],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(plain).hexdigest(), "urls": ["mock://fast2/0"], "size": len(plain)}]}},
                },
            }

            class _SlowClient(_FakeMiCloudClient):
                def open_download_stream(self, url: str, timeout: float = 90.0):
                    if "slow1" in url:
                        slow_entered.set()
                        release_slow.wait(timeout=3.0)
                    return super().open_download_stream(url, timeout=timeout)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _SlowClient(s, cb, app_key_b64, media_store),
                start_scheduler=True,
                retry_backoff_sec=0.0,
            )
            try:
                aid1 = svc.import_credentials({"userId": "111111111", "passToken": "pt1"})["account"]["accountId"]
                aid2 = svc.import_credentials({"userId": "222222222", "passToken": "pt2"})["account"]["accountId"]
                tid1 = svc.save_task({
                    "name": "t1",
                    "accountId": aid1,
                    "targetDir": "/nas/pool0/u10001/data/A1",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]
                tid2 = svc.save_task({
                    "name": "t2",
                    "accountId": aid2,
                    "targetDir": "/nas/pool0/u10001/data/A2",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]

                svc.enqueue_task(tid1)
                self.assertTrue(slow_entered.wait(timeout=5.0))

                # Short timeout while job is still blocked MUST return 409 TASK_STOPPING
                with self.assertRaises(auth.MiCloudError) as ctx:
                    svc.delete_account(aid1, wait_timeout=0.05)
                self.assertEqual(ctx.exception.code, "TASK_STOPPING")
                self.assertEqual(ctx.exception.status, 409)

                # Once released, deleting account1 completes cleanly and worker stays alive
                release_slow.set()
                del_res = svc.delete_account(aid1, wait_timeout=5.0)
                self.assertTrue(del_res["deleted"])
                self.assertIsNotNone(svc._worker_thread)
                self.assertTrue(svc._worker_thread.is_alive())

                # Subsequent job on account2 still executes on the same worker thread
                svc.enqueue_task(tid2)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if svc.list_runs(task_id=tid2, limit=1):
                        if svc.list_runs(task_id=tid2, limit=1)[0]["status"] == "succeeded":
                            break
                    time.sleep(0.05)
                self.assertTrue(svc._worker_thread.is_alive())
                self.assertEqual(svc.list_runs(task_id=tid2, limit=1)[0]["status"], "succeeded")
            finally:
                release_slow.set()
                svc.close()

    def test_shutdown_retires_login_candidate_that_finishes_after_cleanup(self) -> None:
        # A QR or push callback can already be checking the profile when its
        # manager closes. It must not save an account after the service closes.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = _FakeMiCloudClient({"userId": "123"}, None, "", {})
            sandbox = DataPoolSandbox(root / "pool0", "u100", require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state", sandbox, client_factory=lambda *_: client, start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            def finish_check_after_shutdown() -> dict[str, int]:
                self.assertTrue(svc.close())
                return {"http": 200, "code": 0}

            with mock.patch.object(client, "common_check", side_effect=finish_check_after_shutdown), \
                    mock.patch.object(client, "close", wraps=client.close) as retire:
                with self.assertRaises(auth.MiCloudError) as rejected:
                    svc._finalize_login({"userId": "123", "cloudCookies": {"serviceToken": "test"}}, None)
                self.assertEqual(rejected.exception.code, "SERVICE_STOPPING")
                retire.assert_called_once_with()
            self.assertFalse(svc._clients)
            self.assertFalse(svc.get_accounts_state()["accounts"])
            self.assertFalse(svc._config_path.exists())
            self.assertFalse(svc._secrets_path.exists())

    def test_shutdown_stale_realtime_renew_cannot_reopen_pool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sandbox = DataPoolSandbox(root / "pool0", "u100", require_mount=False)
            factory = mock.Mock()
            svc = service.MiCloudBackupService(root / "state", sandbox, client_factory=factory, start_scheduler=False, retry_backoff_sec=0.0)
            svc._accounts_meta["acct"] = {"userId": "123", "status": "ok"}
            svc._sessions["acct"] = {"userId": "123"}
            svc._tasks["t"] = {"accountId": "acct", "realtimeEnabled": True}
            svc._start_realtime = True
            with mock.patch.object(svc._realtime, "reconcile") as capture:
                svc._reconcile_realtime()
            renew = capture.call_args.args[0]["acct"]["renew_fn"]
            self.assertTrue(svc.close())
            result = renew()
            factory.assert_not_called()
            self.assertEqual(result, {"ok": False, "kind": "auth_expired"})
            self.assertFalse(svc._clients)

    def test_shutdown_cancels_active_download_before_closing_ledger(self) -> None:
        # Exercise both ordinary service stop and a read blocked beyond its stop
        # budget. The first item must remain durable and the second must be
        # retried on reopening the service, not reported as finished.
        for stop_mode in ("normal", "timeout", "managed"):
            with self.subTest(stop_mode=stop_mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pool = root / "pool0"
                data = pool / "u100" / "data"
                data.mkdir(parents=True)
                sandbox = DataPoolSandbox(pool, "u100", require_mount=False)
                entered = threading.Event()
                release = threading.Event()
                media_store = {}
                for iid in ("first", "slow"):
                    plain = f"synthetic-media-{iid}".encode()
                    sha = hashlib.sha1(plain).hexdigest()
                    media_store[iid] = {
                        "item": {"id": iid, "groupId": "1", "type": "image", "mimeType": "image/jpeg",
                                 "fileName": f"{iid}.jpg", "size": len(plain), "sha1": sha,
                                 "dateTaken": 1700000000000},
                        "wire_blocks": [plain],
                        "storage": {"kss": {"blocks": [{"sha1": sha, "urls": [f"mock://{iid}/0"],
                                                       "size": len(plain)}]}},
                    }

                closed_clients = []

                class SlowClient(_FakeMiCloudClient):
                    def close(self) -> None:
                        closed_clients.append(self)
                        super().close()

                    def open_download_stream(self, url: str, timeout: float = 90.0):
                        if "slow" in url:
                            entered.set()
                            if stop_mode == "managed":
                                # A blocked read returns on its own after early cancellation.
                                svc._stop_event.wait(timeout=5.0)
                                time.sleep(0.15)
                            else:
                                release.wait(timeout=5.0)
                        return super().open_download_stream(url, timeout=timeout)

                svc = service.MiCloudBackupService(
                    root / "state", sandbox,
                    client_factory=lambda s, cb: SlowClient(s, cb, "", media_store),
                    start_scheduler=True, start_realtime=False, retry_backoff_sec=0.0,
                )
                closer = None
                try:
                    aid = svc.import_credentials({"userId": "100000000", "passToken": "fixture"})["account"]["accountId"]
                    tid = svc.save_task({
                        "name": "fixture", "accountId": aid,
                        "targetDir": "/nas/pool0/u100/data/Backup", "selectedAlbumIds": ["1"],
                        "dirPreset": "album_flat", "schedule": "manual",
                    })["task"]["id"]
                    svc.enqueue_task(tid)
                    self.assertTrue(entered.wait(timeout=5.0))
                    book = svc._get_ledger(aid)
                    self.assertIsNotNone(book.get_synced_item(tid, "first"))
                    self.assertIsNone(book.get_synced_item(tid, "slow"))
                    if stop_mode == "managed":
                        svc.begin_shutdown()
                        self.assertTrue(svc._stop_event.is_set())
                        self.assertTrue(svc.close(timeout=2.0))  # no manual release or second close
                    else:
                        if stop_mode == "timeout":
                            before = time.monotonic()
                            self.assertFalse(svc.close(timeout=0.05))
                            self.assertFalse(closed_clients)
                            self.assertLess(time.monotonic() - before, 1.0)
                        else:
                            closer = threading.Thread(target=svc.close, daemon=True)
                            closer.start()
                            self.assertTrue(svc._stop_event.wait(timeout=2.0))
                            closer.join(timeout=0.1)
                            self.assertTrue(closer.is_alive())
                        self.assertTrue(svc._active_job["cancel"].is_set())
                        self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["status"], "running")
                        with self.assertRaises(auth.MiCloudError) as ctx:
                            svc.enqueue_task(tid)
                        self.assertEqual(ctx.exception.code, "SERVICE_STOPPING")
                        self.assertFalse(svc.run_next_job_sync())

                        release.set()
                        if closer:
                            closer.join(timeout=3.0)
                            self.assertFalse(closer.is_alive())
                        svc._worker_thread.join(timeout=3.0)
                        self.assertFalse(svc._worker_thread.is_alive())
                        self.assertTrue(svc.close())
                        self.assertTrue(svc.close())  # repeated close is harmless
                    self.assertEqual(svc._ledgers, {})
                    self.assertEqual(len(closed_clients), 1)
                    self.assertEqual(svc._clients, {})
                finally:
                    release.set()
                    if closer:
                        closer.join(timeout=3.0)
                    svc.close()

                resumed = service.MiCloudBackupService(
                    root / "state", sandbox,
                    client_factory=lambda s, cb: _FakeMiCloudClient(s, cb, "", media_store),
                    start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0,
                )
                try:
                    prior = resumed.list_runs(task_id=tid, limit=1)[0]
                    self.assertEqual(prior["status"], "cancelled")
                    self.assertEqual(prior["downloadedCount"], 1)
                    self.assertEqual(resumed._tasks[tid]["lastRunStatus"], "cancelled")
                    book = resumed._get_ledger(aid)
                    self.assertIsNotNone(book.get_synced_item(tid, "first"))
                    self.assertIsNone(book.get_synced_item(tid, "slow"))
                    target = data / "Backup" / "相机"
                    self.assertEqual((target / "first.jpg").read_bytes(), media_store["first"]["wire_blocks"][0])
                    self.assertFalse((target / "slow.jpg").exists())
                    resumed.enqueue_task(tid)
                    self.assertTrue(resumed.run_next_job_sync())
                    self.assertEqual(resumed.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")
                    self.assertIsNotNone(book.get_synced_item(tid, "slow"))
                    self.assertEqual(resumed._get_client(aid).storage_calls, ["slow"])
                    self.assertEqual((target / "slow.jpg").read_bytes(), media_store["slow"]["wire_blocks"][0])
                finally:
                    resumed.close()

    def test_restart_reconciles_only_stale_running_history_after_process_exit(self) -> None:
        with _isolated_micloud_fixture(lambda *_: None, fast_sqlite=False) as (original, root, data, aid):
            original._tasks["fixture-task"] = {"lastRunAt": 123, "lastRunStatus": "succeeded"}
            original._save_config_locked()
            original.close()
            db_path = root / "state" / "ledgers" / f"{aid}.db"
            script = (
                "import os,sys; "
                f"sys.path.insert(0, {str(BACKEND_DIR)!r}); "
                "from ledger import AccountLedger; "
                f"book=AccountLedger({str(db_path)!r}); "
                f"common=dict(task_id='fixture-task',account_id={aid!r},task_name='fixture',trigger_type='manual'); "
                "book.record_run_start(run_id='completed',**common); "
                "book.record_run_finish(run_id='completed',status='succeeded',downloaded_count=1,"
                "skipped_count=0,failed_count=0,bytes_transferred=3,message=''); "
                "book.record_run_start(run_id='unfinished',**common); "
                "book.record_synced_item(task_id='fixture-task',item_id='saved',album_id='1',is_shared=False,"
                "file_name='a.jpg',rel_path='a.jpg',size_bytes=3,sha1='fixture',date_taken_ms=0); "
                "os._exit(17)"
            )
            proc = subprocess.run([sys.executable, "-B", "-c", script], capture_output=True, timeout=5)
            self.assertEqual(proc.returncode, 17, proc.stderr)
            resumed = service.MiCloudBackupService(
                root / "state", DataPoolSandbox(root / "pool0", "u100", require_mount=False),
                client_factory=lambda *_: None, start_scheduler=False, start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                book = resumed._get_ledger(aid)
                self.assertEqual(int(book._conn.execute("PRAGMA synchronous;").fetchone()[0]), 1)
                runs = book.list_runs(task_id="fixture-task")
                self.assertEqual([r["runId"] for r in runs], ["unfinished", "completed"])
                self.assertEqual(runs[0]["status"], "interrupted")
                self.assertIsNone(runs[0]["finishedAt"])
                self.assertEqual(runs[0]["downloadedCount"], 0)
                self.assertEqual((runs[1]["status"], runs[1]["downloadedCount"]), ("succeeded", 1))
                self.assertIsNotNone(book.get_synced_item("fixture-task", "saved"))
                self.assertEqual(resumed._tasks["fixture-task"]["lastRunAt"], 123)
                book.record_run_start(run_id="current", task_id="fixture-task", account_id=aid,
                                      task_name="fixture", trigger_type="manual")
                current = resumed.list_runs(task_id="fixture-task")
                self.assertEqual({r["runId"]: r["status"] for r in current}["current"], "running")
            finally:
                resumed.close()

    def test_album_ym_and_exif_use_local_timezone(self) -> None:
        ts_ms = 1767222000000  # 2025-12-31 23:00:00 UTC (2026-01-01 07:00:00 in UTC+8)
        expected_dt = datetime.fromtimestamp(ts_ms / 1000.0).astimezone()
        rel = paths.compute_target_rel_path("album_ym", "相机", "a.jpg", ts_ms)
        self.assertEqual(rel, ("相机", f"{expected_dt.year:04d}", f"{expected_dt.month:02d}", "a.jpg"))

        minimal_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xda\x00\x02\xff\xd9"
        patched, modified = exif.ensure_jpeg_datetime_original(minimal_jpeg, ts_ms)
        self.assertTrue(modified)
        self.assertIn(expected_dt.strftime("%Y:%m:%d %H:%M:%S").encode("ascii"), patched)

    def test_orphan_task_prevents_zombie_db_and_allows_rebind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _FakeMiCloudClient(s, cb, app_key_b64, {}),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid1 = svc.import_credentials({"userId": "111111111", "passToken": "pt1"})["account"]["accountId"]
                aid2 = svc.import_credentials({"userId": "222222222", "passToken": "pt2"})["account"]["accountId"]
                tid1 = svc.save_task({
                    "name": "orphan",
                    "accountId": aid1,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "1h",
                    "enabled": True,
                })["task"]["id"]
                db1 = svc._ledgers_dir / f"{aid1}.db"
                self.assertTrue(svc._get_ledger(aid1))
                self.assertTrue(db1.exists())

                svc.delete_account(aid1, delete_tasks=False)
                self.assertFalse(db1.exists())
                self.assertIn(tid1, svc._tasks)
                self.assertFalse(svc._tasks[tid1]["enabled"])

                # Accessing deleted account ledger/task MUST fail closed without recreating DB
                for fn in (
                    lambda: svc._get_ledger(aid1),
                    lambda: svc.enqueue_task(tid1),
                    lambda: svc.list_failed_items(tid1),
                ):
                    with self.assertRaises(auth.MiCloudError) as ctx:
                        fn()
                    self.assertEqual(ctx.exception.code, "ACCOUNT_NOT_FOUND")
                    self.assertEqual(ctx.exception.status, 404)
                self.assertFalse(db1.exists())

                # Rebinding orphan task to a live account MUST succeed
                rebound = svc.save_task({
                    "id": tid1,
                    "name": "orphan",
                    "accountId": aid2,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "1h",
                    "enabled": True,
                })["task"]
                self.assertEqual(rebound["accountId"], aid2)
                self.assertTrue(svc.enqueue_task(tid1)["queued"])
            finally:
                svc.close()

    def test_id_segment_sanitization_and_non_public_ip_blocking(self) -> None:
        raw_bad = "../escape/x"
        safe_seg = paths.sanitize_id_segment(raw_bad)
        self.assertNotIn("/", safe_seg)
        self.assertNotIn("..", safe_seg)
        alb = paths.sanitize_album_dir_name("..", raw_bad)
        self.assertNotIn("/", alb)
        self.assertNotIn("..", alb)
        media = paths.sanitize_media_filename("", raw_bad, "image/jpeg")
        self.assertNotIn("/", media)
        self.assertNotIn("..", media)
        self.assertTrue(media.endswith(".jpg"))

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            (dest / "dup.jpg").write_bytes(b"existing")
            alt, same, _, _ = gallery._choose_final_path(dest, "dup.jpg", raw_bad, "00" * 20)
            self.assertFalse(same)
            self.assertEqual(alt.parent, dest)
            self.assertNotIn("..", alt.name)

        for blocked in (
            "https://100.64.0.1/a",
            "https://224.0.0.1/a",
            "https://[ff02::1]/a",
            "https://[::ffff:100.64.0.1]/a",
            "https://127.0.0.1/a",
            "https://169.254.169.254/latest",
            "http://127.0.0.1/b0",
            "http://169.254.169.254/latest",
            "http://ali.xmssdn.micloud.mi.com:8080/b0",
            "https://ali.xmssdn.micloud.mi.com:8443/b0",
            "http://ali.xmssdn.micloud.mi.com:99999/b0",
            "https://ali.xmssdn.micloud.mi.com:abc/b0",
            "http://nas.local/b0",
            "file:///etc/passwd",
        ):
            self.assertFalse(auth.is_allowed_download_https_url(blocked), msg=blocked)
        for allowed in (
            "https://8.8.8.8/a",
            "https://[2606:4700::1]/a",
            "http://ali.xmssdn.micloud.mi.com/b0",
            "http://ali.xmssdn.micloud.mi.com:80/b0",
            "https://ali.xmssdn.micloud.mi.com/b0",
        ):
            self.assertTrue(auth.is_allowed_download_https_url(allowed), msg=allowed)

        # HTTPS-first expansion only for implicit-port Xiaomi HTTP URLs
        self.assertEqual(
            gallery._expand_block_download_urls(["http://ali.xmssdn.micloud.mi.com/x?a=1"]),
            ["https://ali.xmssdn.micloud.mi.com/x?a=1", "http://ali.xmssdn.micloud.mi.com/x?a=1"],
        )
        self.assertEqual(
            gallery._expand_block_download_urls(["http://ali.xmssdn.micloud.mi.com:80/x?a=1"]),
            ["http://ali.xmssdn.micloud.mi.com:80/x?a=1"],
        )
        self.assertEqual(
            gallery._expand_block_download_urls(["http://other.example.com/x?a=1"]),
            ["http://other.example.com/x?a=1"],
        )

    def test_overlapping_tasks_local_dedup_collision_suffix_and_exif_disk_sha1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            minimal_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xda\x00\x02\xff\xd9"
            dup_a = b"\xff\xd8\xff\xe0" + b"dup-a-content-1111"
            dup_b = b"\xff\xd8\xff\xe0" + b"dup-b-content-2222"
            exif_cloud_sha1 = hashlib.sha1(minimal_jpeg).hexdigest()
            media_store = {
                "p_exif": {
                    "item": {
                        "id": "p_exif",
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "noexif.jpg",
                        "size": len(minimal_jpeg),
                        "sha1": exif_cloud_sha1,
                        "dateTaken": 1766400000000,
                    },
                    "wire_blocks": [minimal_jpeg],
                    "storage": {"kss": {"blocks": [{"sha1": exif_cloud_sha1, "urls": ["mock://p_exif/0"], "size": len(minimal_jpeg)}]}},
                },
                "dup_item_a": {
                    "item": {
                        "id": "dup_item_a",
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "IMG.jpg",
                        "size": len(dup_a),
                        "sha1": hashlib.sha1(dup_a).hexdigest(),
                        "dateTaken": 1766400001000,
                    },
                    "wire_blocks": [dup_a],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(dup_a).hexdigest(), "urls": ["mock://dup_item_a/0"], "size": len(dup_a)}]}},
                },
                "dup_item_b": {
                    "item": {
                        "id": "dup_item_b",
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "IMG.jpg",
                        "size": len(dup_b),
                        "sha1": hashlib.sha1(dup_b).hexdigest(),
                        "dateTaken": 1766400002000,
                    },
                    "wire_blocks": [dup_b],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(dup_b).hexdigest(), "urls": ["mock://dup_item_b/0"], "size": len(dup_b)}]}},
                },
            }

            client_holder: dict[str, _FakeMiCloudClient] = {}

            def _factory(s: dict[str, Any], cb: Any):
                c = _FakeMiCloudClient(s, cb, app_key_b64, media_store)
                client_holder["c"] = c
                return c

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=_factory,
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                t1_id = svc.save_task({
                    "name": "单相册任务",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiPhotos",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "exifBackfillJpeg": True,
                    "schedule": "manual",
                })["task"]["id"]

                svc.enqueue_task(t1_id)
                self.assertTrue(svc.run_next_job_sync())
                runs_t1 = svc.list_runs(task_id=t1_id, limit=1)
                self.assertEqual(runs_t1[0]["downloadedCount"], 3)

                cam_dir = pool_mount / "u10001" / "data" / "MiPhotos" / "相机"
                files_after_t1 = sorted(p.name for p in cam_dir.iterdir() if p.is_file())
                self.assertEqual(len(files_after_t1), 3)
                patched_disk_sha1 = hashlib.sha1((cam_dir / "noexif.jpg").read_bytes()).hexdigest()
                self.assertNotEqual(patched_disk_sha1, exif_cloud_sha1)

                lgr = svc._get_ledger(aid)
                with lgr._lock:
                    plan_rows = lgr._conn.execute(
                        "EXPLAIN QUERY PLAN SELECT sha1, disk_sha1 FROM synced_items WHERE item_id = ?",
                        ("p_exif",),
                    ).fetchall()
                plan_text = " ".join(str(r[3]) for r in plan_rows)
                self.assertIn("idx_synced_items_item_id", plan_text)
                self.assertNotIn("SCAN synced_items", plan_text)
                known_exif_sha1s = lgr.find_known_disk_sha1s("p_exif")
                self.assertIn(exif_cloud_sha1, known_exif_sha1s)
                self.assertIn(patched_disk_sha1, known_exif_sha1s)

                # Same-dir Task 2 is now rejected under unified exclusivity (409 TASK_DIR_CONFLICT),
                # and recreating over the non-empty folder after deleting Task 1 is rejected (409 TASK_DIR_NOT_EMPTY).
                with self.assertRaises(service.MiCloudError) as ctx_dup:
                    svc.save_task({
                        "name": "全量任务",
                        "accountId": aid,
                        "targetDir": "/nas/pool0/u10001/data/MiPhotos",
                        "selectedAlbumIds": ["1"],
                        "dirPreset": "album_flat",
                        "exifBackfillJpeg": False,
                        "schedule": "manual",
                    })
                self.assertEqual(ctx_dup.exception.code, "TASK_DIR_CONFLICT")

                # Re-running the same Task 1 skips everything with zero extra /storage calls or duplicates
                client_holder["c"].storage_calls.clear()
                svc.enqueue_task(t1_id)
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(client_holder["c"].storage_calls, [])
                runs_t1_r2 = svc.list_runs(task_id=t1_id, limit=1)
                self.assertEqual(runs_t1_r2[0]["downloadedCount"], 0)
                self.assertEqual(runs_t1_r2[0]["skippedCount"], 3)
                self.assertEqual(runs_t1_r2[0]["failedCount"], 0)
                files_after_t2 = sorted(p.name for p in cam_dir.iterdir() if p.is_file())
                self.assertEqual(files_after_t2, files_after_t1)

                # Deleting Task 1 keeps files on disk and blocks plain recreate on non-empty targetDir
                svc.delete_task(t1_id)
                self.assertTrue((cam_dir / "noexif.jpg").is_file())
                with self.assertRaises(service.MiCloudError) as ctx_ne:
                    svc.save_task({
                        "name": "重建任务",
                        "accountId": aid,
                        "targetDir": "/nas/pool0/u10001/data/MiPhotos",
                        "selectedAlbumIds": ["1"],
                        "dirPreset": "album_flat",
                        "schedule": "manual",
                    })
                self.assertEqual(ctx_ne.exception.code, "TASK_DIR_NOT_EMPTY")
            finally:
                svc.close()

    def test_progress_caps_below_100_when_cached_album_count_underestimates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            p1 = b"page-one-bytes"
            p2 = b"page-two-bytes"
            media_store = {
                "pg1": {
                    "item": {"id": "pg1", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "p1.jpg", "size": len(p1), "sha1": hashlib.sha1(p1).hexdigest(), "dateTaken": 1700000000000},
                    "wire_blocks": [p1],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(p1).hexdigest(), "urls": ["mock://pg1/0"], "size": len(p1)}]}},
                },
                "pg2": {
                    "item": {"id": "pg2", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "p2.jpg", "size": len(p2), "sha1": hashlib.sha1(p2).hexdigest(), "dateTaken": 1700000001000},
                    "wire_blocks": [p2],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(p2).hexdigest(), "urls": ["mock://pg2/0"], "size": len(p2)}]}},
                },
            }

            class _TwoPageUnderestimatedClient(_FakeMiCloudClient):
                def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True):
                    parsed = urllib.parse.urlsplit(path_and_query)
                    q = urllib.parse.parse_qs(parsed.query)
                    if parsed.path == "/gallery/user/album/list" and q.get("isShared", ["false"])[0] != "true":
                        return 200, {
                            "code": 0,
                            "data": {
                                "albums": [{"albumId": "1", "name": "相机", "mediaCount": 1}],
                                "isLastPage": True,
                            },
                        }
                    if parsed.path == "/gallery/allitems":
                        tag = q.get("tag", ["0"])[0]
                        if tag == "0":
                            return 200, {"code": 0, "data": {"content": [media_store["pg1"]["item"]], "syncTag": "10", "lastPage": False}}
                        return 200, {"code": 0, "data": {"content": [media_store["pg2"]["item"]], "syncTag": "20", "lastPage": True}}
                    return super().get_json(path_and_query, timeout=timeout, retry_auth=retry_auth)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _TwoPageUnderestimatedClient(s, cb, app_key_b64, media_store),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                tid = svc.save_task({
                    "name": "underest",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]

                observed: list[float] = []
                orig_update = svc._update_progress

                def _spy(**kw: Any) -> None:
                    if isinstance(kw.get("percent"), (int, float)):
                        observed.append(float(kw["percent"]))
                    orig_update(**kw)

                svc._update_progress = _spy  # type: ignore[method-assign]
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["downloadedCount"], 2)
                self.assertIn(99.5, observed)
                self.assertEqual(observed[-1], 100.0)
                first_100 = observed.index(100.0)
                self.assertTrue(all(p == 100.0 for p in observed[first_100:]), observed)
            finally:
                svc.close()

    def test_multiblock_resume_ttl_and_safe_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            dest = pool_mount / "u10001" / "data" / "Mi"
            dest.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            b0 = os.urandom(4 * 1024 * 1024)
            b1 = os.urandom(128 * 1024)
            full = b0 + b1
            b0_sha1 = hashlib.sha1(b0).hexdigest()
            b1_sha1 = hashlib.sha1(b1).hexdigest()
            full_sha1 = hashlib.sha1(full).hexdigest()
            item = {
                "id": "vid_resume_1",
                "groupId": "1",
                "type": "video",
                "mimeType": "video/mp4",
                "fileName": "big.mp4",
                "size": len(full),
                "sha1": full_sha1,
                "dateTaken": 1700000000000,
            }
            media_store = {
                "vid_resume_1": {
                    "item": item,
                    "wire_blocks": [b0, b1],
                    "storage": {
                        "kss": {
                            "blocks": [
                                {"sha1": b0_sha1, "urls": ["mock://vid_resume_1/0"], "size": len(b0)},
                                {"sha1": b1_sha1, "urls": ["mock://vid_resume_1/1"], "size": len(b1)},
                            ]
                        }
                    },
                }
            }
            dl_calls: list[str] = []
            fail_b1 = True
            b0_done = threading.Event()

            class _FlakyBlockClient(_FakeMiCloudClient):
                def open_download_stream(self, url: str, *, timeout: float = 60.0):
                    dl_calls.append(url)
                    if url.endswith("/1") and fail_b1:
                        # Wait until block 0 has been completely read before simulating block 1 failure.
                        b0_done.wait(timeout=5.0)
                        time.sleep(0.05)
                        return _make_fake_response(b"", status=503)
                    resp = super().open_download_stream(url, timeout=timeout)
                    if url.endswith("/0"):
                        orig_read = resp.read

                        def _read_and_signal(n: int = -1) -> bytes:
                            data = orig_read(n)
                            if not data:
                                b0_done.set()
                            return data

                        resp.read = _read_and_signal  # type: ignore[method-assign]
                    return resp

            client = _FlakyBlockClient({"userId": "123456789"}, lambda _: None, app_key_b64, media_store)

            # First attempt fails on block 1; block 0 verified part MUST be retained.
            with self.assertRaises(auth.MiCloudError) as ctx:
                gallery.download_and_decrypt_item(
                    client,
                    item,
                    is_shared=False,
                    gallery_keys={},
                    sandbox=sandbox,
                    dest_dir=dest,
                    final_filename="big.mp4",
                )
            self.assertEqual(ctx.exception.code, "BLOCK_DOWNLOAD_FAILED")
            staging = dest / gallery.TEMP_STAGING_DIR_NAME
            part0 = staging / "vid_resume_1.b0.part"
            part1 = staging / "vid_resume_1.b1.part"
            self.assertTrue(part0.is_file())
            self.assertFalse(part1.exists())
            self.assertFalse((staging / "vid_resume_1.b1.downloading").exists())

            # Second attempt succeeds and reuses block 0 WITHOUT hitting network for /0.
            dl_calls.clear()
            fail_b1 = False
            res = gallery.download_and_decrypt_item(
                client,
                item,
                is_shared=False,
                gallery_keys={},
                sandbox=sandbox,
                dest_dir=dest,
                final_filename="big.mp4",
            )
            self.assertEqual(res["status"], "downloaded")
            self.assertEqual(res["reusedBlocks"], 1)
            self.assertEqual(res["networkBytes"], len(b1))
            self.assertEqual(res["fileSize"], len(full))
            self.assertEqual(dl_calls, ["mock://vid_resume_1/1"])
            self.assertFalse(staging.exists())
            self.assertEqual((dest / "big.mp4").read_bytes(), full)

            # Tampered part file must be rejected and re-downloaded cleanly.
            staging.mkdir(parents=True, exist_ok=True)
            part0.write_bytes(b"corrupted-part-data")
            (dest / "big.mp4").unlink()
            dl_calls.clear()
            res2 = gallery.download_and_decrypt_item(
                client,
                item,
                is_shared=False,
                gallery_keys={},
                sandbox=sandbox,
                dest_dir=dest,
                final_filename="big.mp4",
            )
            self.assertEqual(res2["reusedBlocks"], 0)
            self.assertIn("mock://vid_resume_1/0", dl_calls)
            self.assertEqual((dest / "big.mp4").read_bytes(), full)

            # TTL cleanup removes > 7d parts and temp files without creating missing dirs.
            missing_dir = dest / "does_not_exist"
            self.assertEqual(gallery.cleanup_stale_staging_dirs(missing_dir), 0)
            self.assertFalse(missing_dir.exists())
            staging.mkdir(parents=True, exist_ok=True)
            old_part = staging / "old.b0.part"
            fresh_part = staging / "fresh.b0.part"
            leftover = staging / "left.merged.tmp"
            old_part.write_bytes(b"old")
            fresh_part.write_bytes(b"fresh")
            leftover.write_bytes(b"tmp")
            old_ts = time.time() - gallery.RESUME_BLOCK_TTL_SEC - 60
            os.utime(old_part, (old_ts, old_ts))
            removed = gallery.cleanup_stale_staging_dirs(dest)
            self.assertEqual(removed, 2)
            self.assertFalse(old_part.exists())
            self.assertFalse(leftover.exists())
            self.assertTrue(fresh_part.exists())
            # Shared purge targets only specified item_id.
            other_part = staging / "keep.b0.part"
            other_part.write_bytes(b"keep")
            self.assertEqual(gallery.purge_staging_parts(dest, item_ids={"fresh"}), 1)
            self.assertFalse(fresh_part.exists())
            self.assertTrue(other_part.exists())

    def test_verified_publication_conflict_copy_failure_and_merge_cancellation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            dest = pool / "u10001" / "data" / "Mi"
            dest.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u10001", require_mount=False)
            blocks = [b"first synthetic block", b"second synthetic block"]
            full = b"".join(blocks)
            item = {"id": "synthetic", "type": "image", "sha1": hashlib.sha1(full).hexdigest(), "size": len(full)}
            target = dest / "sample.jpg"
            local = b"local file created while download was running"

            class Cloud:
                def get_json(self, *_args, **_kwargs):
                    return 200, {"code": 0, "data": {"kss": {"blocks": [
                        {"sha1": hashlib.sha1(data).hexdigest(), "urls": [f"mock://synthetic/{i}"]}
                        for i, data in enumerate(blocks)
                    ]}}}

                def open_download_stream(self, url, **_kwargs):
                    if url.endswith("/0") and create_collision:
                        target.write_bytes(local)
                    return _make_fake_response(blocks[int(url.rsplit("/", 1)[1])])

            def download(**kwargs):
                return gallery.download_and_decrypt_item(
                    Cloud(), item, is_shared=False, gallery_keys={}, sandbox=sandbox,
                    dest_dir=dest, final_filename=target.name, **kwargs,
                )

            create_collision = True
            result = download()
            self.assertEqual(target.read_bytes(), local)
            self.assertNotEqual(result["path"], target)
            self.assertEqual(result["path"].read_bytes(), full)
            result["path"].unlink()
            create_collision = False

            real_replace = gallery.os.replace

            def cross_dir_replace(src, dst):
                if Path(src).name.endswith(".merged.tmp"):
                    raise OSError(errno.EXDEV, "simulated cross-directory rename")
                return real_replace(src, dst)

            def interrupted_copy(src, dst, _cancel):
                Path(dst).write_bytes(Path(src).read_bytes()[:4])
                raise OSError(errno.ENOSPC, "simulated incomplete copy")

            with mock.patch.object(gallery.os, "replace", side_effect=cross_dir_replace):
                with mock.patch.object(gallery, "_copy_file_cancellable", side_effect=interrupted_copy):
                    with self.assertRaises(OSError):
                        download(force_target_path=target, repair_mode="overwrite")
                self.assertEqual(target.read_bytes(), local)
                self.assertEqual(list(dest.glob(".xmhub-micloud-*.tmp")), [])

                # Trigger stop after the first read of the real EXDEV copy, before
                # it can read a second chunk or publish the replacement.
                cancel_copy = threading.Event()
                read_sizes: list[int] = []
                real_path_open = Path.open

                def cancel_copy_open(path, *args, **kwargs):
                    file = real_path_open(path, *args, **kwargs)
                    if not path.name.endswith(".merged.tmp") or args != ("rb",):
                        return file

                    @contextlib.contextmanager
                    def wrapped():
                        with file:
                            reader = mock.Mock(wraps=file)

                            def read(size):
                                data = file.read(size)
                                read_sizes.append(len(data))
                                cancel_copy.set()
                                return data

                            reader.read.side_effect = read
                            yield reader

                    return wrapped()

                with mock.patch.object(Path, "open", cancel_copy_open), mock.patch.object(gallery, "CHUNK_SIZE", 8):
                    with self.assertRaises(gallery.TaskCancelledError):
                        download(force_target_path=target, repair_mode="overwrite", cancel_event=cancel_copy)
                self.assertEqual(read_sizes, [8])
                self.assertEqual(target.read_bytes(), local)
                self.assertEqual(list(dest.glob(".xmhub-micloud-*.tmp")), [])

                # Timestamp preservation is best-effort, including the EXDEV sibling.
                real_utime = gallery.os.utime

                def unsupported_timestamp(path, *args, **kwargs):
                    if Path(path).name.startswith(".xmhub-micloud-"):
                        raise OSError(errno.EPERM, "simulated unsupported timestamp")
                    return real_utime(path, *args, **kwargs)

                with mock.patch.object(gallery.os, "utime", side_effect=unsupported_timestamp):
                    download(force_target_path=target, repair_mode="overwrite")
                self.assertEqual(target.read_bytes(), full)

            # EXDEV on no-overwrite publication also uses an atomic sibling commit.
            target.unlink()
            real_publish = gallery._rename_noreplace

            def cross_dir_publish(src, dst):
                if src.name.endswith(".merged.tmp"):
                    raise OSError(errno.EXDEV, "simulated cross-directory rename")
                return real_publish(src, dst)

            with mock.patch.object(gallery, "_rename_noreplace", side_effect=cross_dir_publish):
                self.assertEqual(download()["path"].read_bytes(), full)
            target.unlink()

            if os.name == "posix":
                # Force the hard-link branch instead of relying on renameat2 support.
                with mock.patch.object(gallery.ctypes, "CDLL", return_value=object()), \
                        mock.patch.object(gallery.os, "link", wraps=os.link) as link:
                    self.assertEqual(download()["path"].read_bytes(), full)
                    self.assertFalse(link.call_args.kwargs["follow_symlinks"])
                target.unlink()

            cancel = threading.Event()
            real_open = gallery._open_staging_write

            def cancel_at_merge(path):
                if path.name.endswith(".merged.tmp"):
                    cancel.set()
                return real_open(path)

            with mock.patch.object(gallery, "_open_staging_write", side_effect=cancel_at_merge):
                with self.assertRaises(gallery.TaskCancelledError):
                    download(cancel_event=cancel)
            self.assertFalse(target.exists())
            staging = dest / gallery.TEMP_STAGING_DIR_NAME
            self.assertEqual([p.read_bytes() for p in sorted(staging.glob("*.part"))], blocks)
            self.assertEqual(download()["reusedBlocks"], 2)
            self.assertEqual(target.read_bytes(), full)

    def test_cloud_probe_round_robin_survives_ledger_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u10001" / "data" / "Mi").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u10001", require_mount=False)
            svc = service.MiCloudBackupService(root / "state", sandbox, start_scheduler=False, retry_backoff_sec=0.0)
            probes: list[str] = []
            fail_at = ""
            error_code = "NETWORK_ERROR"

            class Cloud:
                def get_json(self, path, **_kwargs):
                    iid = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["id"][0]
                    probes.append(iid)
                    if iid == fail_at:
                        raise auth.MiCloudError(error_code, "simulated unavailable cloud", 502)
                    if iid == "item050":
                        return 200, {"code": 50050}
                    return 200, {"code": 0, "data": {"kss": {}}}

            db = root / "ledger.db"
            task = {"id": "synthetic", "targetDir": "/nas/pool0/u10001/data/Mi"}
            acc = ledger.AccountLedger(db)
            try:
                self.assertEqual(int(acc._conn.execute("PRAGMA synchronous;").fetchone()[0]), 1)
                for i in range(51):
                    iid = f"item{i:03d}"
                    acc.record_synced_item(task_id="synthetic", item_id=iid, album_id="1", is_shared=False,
                                           file_name=iid + ".jpg", rel_path=iid + ".jpg", size_bytes=1,
                                           sha1="a" * 40, media_type="image", date_taken_ms=0)
                def verify():
                    svc._run_verify_body(task=task, ledger=acc, verify_mode="quick", cancel_event=threading.Event(),
                                         stats={"failed": 0}, client_getter=Cloud)
                verify()
                self.assertEqual(len(probes), 50)
                self.assertEqual(acc.get_verify_report("synthetic")["prunedDeletedCount"], 0)
                acc.close()
                acc = ledger.AccountLedger(db)
                # Fail immediately after reopening the ledger. No successful probe
                # means the cursor must not advance, regardless of failure type.
                for code in ("NETWORK_ERROR", "AUTH_EXPIRED"):
                    error_code = code
                    fail_at = "item050"
                    verify()
                    self.assertEqual(probes[-1], "item050")
                    self.assertEqual(acc.get_verify_probe_cursor("synthetic"), "item049")
                    self.assertEqual(acc.get_verify_report("synthetic")["prunedDeletedCount"], 0)
                fail_at = ""
                verify()
                self.assertEqual(len(probes), 102)
                self.assertEqual(probes[52], "item050")
                self.assertEqual(len(set(probes)), 51)
                self.assertIsNone(acc.get_synced_item("synthetic", "item050"))
                self.assertEqual(acc.get_verify_report("synthetic")["prunedDeletedCount"], 1)
                self.assertEqual(acc.count_synced("synthetic"), 50)
                acc.set_verify_probe_cursor("synthetic", "")
                error_code = "NETWORK_ERROR"
                fail_at = "item002"
                probes.clear()
                verify()
                self.assertEqual(probes, ["item000", "item001", "item002"])
                self.assertEqual(acc.get_verify_probe_cursor("synthetic"), "item001")
                self.assertEqual(acc.get_verify_report("synthetic")["prunedDeletedCount"], 0)
                fail_at = ""
                probes.clear()
                verify()
                self.assertEqual(probes[0], "item002")
                self.assertEqual(len(probes), 50)
            finally:
                acc.close()
                svc.close()

    def test_notifications_media_filter_presets_and_xmp_sidecar(self) -> None:
        import xml.etree.ElementTree as ET

        # 1. All 5 controlled dir presets
        dt_ms = int(datetime(2026, 5, 17, 12, 30, 0).astimezone().timestamp() * 1000)
        self.assertEqual(paths.compute_target_rel_path("album_flat", "相机", "a.jpg", dt_ms), ("相机", "a.jpg"))
        self.assertEqual(paths.compute_target_rel_path("album_ym", "相机", "a.jpg", dt_ms), ("相机", "2026", "05", "a.jpg"))
        self.assertEqual(paths.compute_target_rel_path("ym_flat", "相机", "a.jpg", dt_ms), ("2026", "05", "a.jpg"))
        self.assertEqual(paths.compute_target_rel_path("ym_album", "相机", "a.jpg", dt_ms), ("2026", "05", "相机", "a.jpg"))
        self.assertEqual(paths.compute_target_rel_path("album_ym_dash", "相机", "a.jpg", dt_ms), ("相机", "2026-05", "a.jpg"))

        # 2. XMP sidecar XML safety and fields
        xmp_bytes = xmp.render_xmp_sidecar(
            {
                "dateTaken": dt_ms,
                "exifInfo": {
                    "make": "Xiaomi",
                    "model": "14 Ultra & <Pro>\x01",
                    "orientation": 6,
                    "imageWidth": 4096,
                    "imageLength": 3072,
                    "focalLength": "23/1",
                    "exposureTime": "1/100",
                    "ISOSpeedRatings": 200,
                    "GPSLatitude": "39/1,54/1,12/1",
                    "GPSLatitudeRef": "N",
                    "GPSLongitude": 116.4074,
                    "GPSLongitudeRef": "E",
                },
                "geoInfo": {"address": "北京市朝阳区"},
            },
            album_name="旅行 & 风景",
        )
        root_xml = ET.fromstring(xmp_bytes)
        self.assertIn(b"39,54.2000N", xmp_bytes)
        self.assertIn(b"116,24.4440E", xmp_bytes)
        self.assertIn("旅行 &amp; 风景".encode("utf-8"), xmp_bytes)
        self.assertNotIn(b"\x01", xmp_bytes)
        self.assertIsNotNone(root_xml)
        subject_texts = [el.text for el in root_xml.iter() if el.tag.endswith("}li") and el.text]
        self.assertIn("旅行 & 风景", subject_texts)

        # 3. End-to-end service test: notifications, mediaFilter cursor reset, XMP sidecar
        class _FakeNotifier:
            def __init__(self) -> None:
                self.events: list[tuple[str, str, dict[str, Any]]] = []

            def upsert(self, nid: str, **kw: Any) -> int:
                self.events.append(("upsert", nid, kw))
                return len(self.events)

            def remove(self, nid: str) -> int:
                self.events.append(("remove", nid, {}))
                return len(self.events)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            img_bytes = b"image-payload-xmp"
            vid_bytes = b"video-payload-filter"
            media_store = {
                "f_img": {
                    "item": {
                        "id": "f_img",
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "shot.jpg",
                        "size": len(img_bytes),
                        "sha1": hashlib.sha1(img_bytes).hexdigest(),
                        "dateTaken": dt_ms,
                        "exifInfo": {"model": "Xiaomi 14"},
                    },
                    "wire_blocks": [img_bytes],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(img_bytes).hexdigest(), "urls": ["mock://f_img/0"], "size": len(img_bytes)}]}},
                },
                "f_vid": {
                    "item": {
                        "id": "f_vid",
                        "groupId": "1",
                        "type": "video",
                        "mimeType": "video/mp4",
                        "fileName": "clip.mp4",
                        "size": len(vid_bytes),
                        "sha1": hashlib.sha1(vid_bytes).hexdigest(),
                        "dateTaken": dt_ms,
                    },
                    "wire_blocks": [vid_bytes],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(vid_bytes).hexdigest(), "urls": ["mock://f_vid/0"], "size": len(vid_bytes)}]}},
                },
            }
            notifier = _FakeNotifier()
            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _FakeMiCloudClient(s, cb, app_key_b64, media_store),
                start_scheduler=False,
                retry_backoff_sec=0.0,
                notification_reporter=notifier,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                saved = svc.save_task({
                    "name": "仅图片XMP",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "ym_album",
                    "mediaFilter": "image",
                    "xmpSidecar": True,
                    "schedule": "manual",
                })
                tid = saved["task"]["id"]
                self.assertFalse(saved["cursorReset"])
                svc.enqueue_task(tid, trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())

                # Only image synced + sidecar written preserving extension + original bytes untouched.
                img_path = pool_mount / "u10001" / "data" / "Mi" / "2026" / "05" / "相机" / "shot.jpg"
                xmp_path = img_path.with_name("shot.jpg.xmp")
                vid_path = img_path.with_name("clip.mp4")
                self.assertTrue(img_path.is_file())
                self.assertEqual(img_path.read_bytes(), img_bytes)
                self.assertTrue(xmp_path.is_file())
                self.assertFalse(vid_path.exists())
                # Manual succeeded emits succeeded notification.
                self.assertTrue(any(ev == "upsert" and kw.get("status") == "succeeded" for ev, _, kw in notifier.events))

                # Scheduled no-op run must remove notification silently.
                notifier.events.clear()
                svc.enqueue_task(tid, trigger_type="schedule")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(notifier.events[-1][0], "remove")

                # Expanding mediaFilter image -> all MUST reset cursors and backfill video only.
                upd = svc.save_task({
                    "id": tid,
                    "name": "仅图片XMP",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "ym_album",
                    "mediaFilter": "all",
                    "xmpSidecar": True,
                    "schedule": "manual",
                })
                self.assertTrue(upd["cursorReset"])
                svc.enqueue_task(tid, trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue(vid_path.is_file())
                self.assertTrue(vid_path.with_name("clip.mp4.xmp").is_file())
                run = svc.list_runs(task_id=tid, limit=1)[0]
                self.assertEqual(run["downloadedCount"], 1)
                self.assertEqual(run["skippedCount"], 1)

                # Narrowing all -> image must NOT reset cursors.
                narrow = svc.save_task({
                    "id": tid,
                    "name": "仅图片XMP",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "ym_album",
                    "mediaFilter": "image",
                    "xmpSidecar": True,
                    "schedule": "manual",
                })
                self.assertFalse(narrow["cursorReset"])

                # Queued cancel must remove queued notification.
                notifier.events.clear()
                svc.enqueue_task(tid, trigger_type="manual")
                svc.stop_task(tid)
                self.assertEqual(notifier.events[-1][0], "remove")

                # Manual stop terminal state must remove notification instead of reporting `interrupted`.
                notifier.events.clear()
                svc._notify_terminal(
                    tid,
                    "仅图片XMP",
                    "sync",
                    "manual",
                    status="cancelled",
                    downloaded=0,
                    failed=0,
                    message="任务已停止：已完成 0，跳过 2",
                )
                self.assertEqual(notifier.events[-1][0], "remove")
                self.assertFalse(
                    any(ev == "upsert" and kw.get("status") == "interrupted" for ev, _, kw in notifier.events)
                )
            finally:
                svc.close()

    def test_notification_labels_match_all_seven_task_types(self) -> None:
        expected_titles = {
            "gallery": "云相册备份：演示任务",
            "recorder": "云录音备份：演示任务",
            "drive": "云盘备份：演示任务",
            "note": "云笔记备份：演示任务",
            "contact": "通讯录备份：演示任务",
            "sms": "短信备份：演示任务",
            "calllog": "通话记录备份：演示任务",
            "unknown_type": "小米云备份：演示任务",
        }
        expected_scans = {
            "gallery": "正在扫描云端相册",
            "recorder": "正在扫描云端录音",
            "drive": "正在扫描云盘目录树",
            "note": "正在扫描云笔记与待办",
            "contact": "正在拉取云端通讯录",
            "sms": "正在扫描云端短信",
            "calllog": "正在拉取云端通话记录",
            "unknown_type": "正在扫描云端数据",
        }
        for ttype, exp_title in expected_titles.items():
            self.assertEqual(service.MiCloudBackupService._notif_title("演示任务", "sync", ttype), exp_title)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)

            class _RecordingNotifier:
                def __init__(self) -> None:
                    self.events: list[tuple[str, str, dict[str, Any]]] = []

                def upsert(self, nid: str, **kwargs: Any) -> None:
                    self.events.append(("upsert", nid, kwargs))

                def remove(self, nid: str) -> None:
                    self.events.append(("remove", nid, {}))

                def close(self, timeout: float = 0.0) -> None:
                    pass

            notifier = _RecordingNotifier()
            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                start_scheduler=False,
                retry_backoff_sec=0.0,
                notification_reporter=notifier,
                start_realtime=False,
            )
            try:
                for ttype, exp_scan in expected_scans.items():
                    with self.subTest(task_type=ttype):
                        notifier.events.clear()
                        svc._active_job = {
                            "taskId": f"t_{ttype}",
                            "taskName": "演示任务",
                            "taskType": ttype,
                            "mode": "sync",
                            "progress": {"phase": "preparing"},
                        }
                        svc._update_progress(phase="scanning", processed=0, totalItems=None, percent=None)
                        self.assertEqual(len(notifier.events), 1)
                        ev, _nid, kw = notifier.events[0]
                        self.assertEqual(ev, "upsert")
                        self.assertEqual(kw["title"], expected_titles[ttype])
                        self.assertEqual(kw["stage"], exp_scan)
                        self.assertEqual(kw["detail"], exp_scan)
                        if ttype != "gallery":
                            for field in ("title", "stage", "detail"):
                                self.assertNotIn("云相册", kw[field])
                                self.assertNotIn("云端相册", kw[field])
            finally:
                svc._active_job = None
                svc.close()

    def test_verify_quick_deep_and_controlled_repair_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            p_ok = b"ok-content-12345"
            p_miss = b"missing-content-67890"
            p_corrupt = os.urandom(80 * 1024)  # >= 64 KiB
            p_edited = b"E" * (70 * 1024)
            p_deleted = b"cloud-gone-content"
            media_store = {}
            for iid, fname, data in (
                ("v_ok", "ok.jpg", p_ok),
                ("v_miss", "miss.jpg", p_miss),
                ("v_corrupt", "corrupt.jpg", p_corrupt),
                ("v_edited", "edited.jpg", p_edited),
                ("v_gone", "gone.jpg", p_deleted),
            ):
                sha = hashlib.sha1(data).hexdigest()
                media_store[iid] = {
                    "item": {
                        "id": iid,
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": fname,
                        "size": len(data),
                        "sha1": sha,
                        "dateTaken": 1700000000000,
                    },
                    "wire_blocks": [data],
                    "storage": {"kss": {"blocks": [{"sha1": sha, "urls": [f"mock://{iid}/0"], "size": len(data)}]}},
                }

            cloud_deleted: set[str] = set()

            class _RepairFakeClient(_FakeMiCloudClient):
                def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True):
                    parsed = urllib.parse.urlsplit(path_and_query)
                    q = urllib.parse.parse_qs(parsed.query)
                    if parsed.path.endswith("/storage"):
                        iid = q.get("id", [""])[0]
                        if iid in cloud_deleted:
                            return 200, {"code": 50050, "result": "error"}
                    return super().get_json(path_and_query, timeout=timeout, retry_auth=retry_auth)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _RepairFakeClient(s, cb, app_key_b64, media_store),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                tid = svc.save_task({
                    "name": "校验测试",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())

                alb_dir = pool_mount / "u10001" / "data" / "Mi" / "相机"
                (alb_dir / "miss.jpg").unlink()
                (alb_dir / "corrupt.jpg").write_bytes(b"short")  # < 50% of 80 KiB -> suspectedCorrupted
                (alb_dir / "edited.jpg").write_bytes(b"X" * len(p_edited))  # same size, different bytes!
                (alb_dir / "gone.jpg").unlink()
                cloud_deleted.add("v_gone")

                # Quick verify detects missing + corrupt, and auto-prunes doubly-deleted v_gone via cloud probe.
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                qrep = svc.get_verify_report(tid)["report"]
                self.assertEqual(qrep["missingCount"], 1)
                self.assertEqual(qrep["prunedDeletedCount"], 1)
                self.assertEqual(qrep["totalChecked"], 4)
                self.assertEqual(qrep["mismatchCount"], 1)
                self.assertEqual(qrep["suspectedCorruptedCount"], 1)
                by_id = {it["itemId"]: it for it in qrep["items"]}
                self.assertNotIn("v_gone", by_id)
                self.assertIsNone(svc._get_ledger(aid).get_synced_item(tid, "v_gone"))
                self.assertEqual(by_id["v_corrupt"]["defaultAction"], "overwrite")
                self.assertTrue(by_id["v_corrupt"]["suspectedCorrupted"])
                self.assertEqual(by_id["v_miss"]["defaultAction"], "redownload")

                # Deep verify also catches same-size SHA-1 mismatch (not suspected corrupted -> default skip).
                svc.enqueue_verify(tid, verify_mode="deep")
                self.assertTrue(svc.run_next_job_sync())
                drep = svc.get_verify_report(tid)["report"]
                self.assertEqual(drep["mismatchCount"], 2)
                by_id = {it["itemId"]: it for it in drep["items"]}
                self.assertEqual(by_id["v_edited"]["status"], "sha1_mismatch")
                self.assertFalse(by_id["v_edited"]["suspectedCorrupted"])
                self.assertEqual(by_id["v_edited"]["defaultAction"], "skip")

                # Repair: redownload miss, overwrite corrupt, copy edited (keeps original!).
                svc.enqueue_repair(
                    tid,
                    [
                        {"itemId": "v_miss", "action": "redownload"},
                        {"itemId": "v_corrupt", "action": "overwrite"},
                        {"itemId": "v_edited", "action": "copy"},
                    ],
                )
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((alb_dir / "miss.jpg").read_bytes(), p_miss)
                self.assertEqual((alb_dir / "corrupt.jpg").read_bytes(), p_corrupt)
                # Original edited.jpg MUST remain untouched while cloud copy exists alongside.
                self.assertEqual((alb_dir / "edited.jpg").read_bytes(), b"X" * len(p_edited))
                copies = list(alb_dir.glob("edited_cloud_*.jpg"))
                self.assertEqual(len(copies), 1)
                self.assertEqual(copies[0].read_bytes(), p_edited)

                after = svc.get_verify_report(tid)["report"]
                self.assertEqual(after["items"], [])
                self.assertEqual(after["missingCount"], 0)
                self.assertEqual(after["mismatchCount"], 0)

                # Cloud-deleted file whose local file still exists: keep local, mark cloudDeleted, allow offline forget.
                ledger = svc._get_ledger(aid)
                (alb_dir / "corrupt.jpg").write_bytes(b"user-local-modified-bytes")
                cloud_deleted.add("v_corrupt")
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                svc.enqueue_repair(tid, [{"itemId": "v_corrupt", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue((alb_dir / "corrupt.jpg").is_file())
                self.assertEqual((alb_dir / "corrupt.jpg").read_bytes(), b"user-local-modified-bytes")
                kept_rep = svc.get_verify_report(tid)["report"]
                self.assertEqual(len(kept_rep["items"]), 1)
                self.assertTrue(kept_rep["items"][0]["cloudDeleted"])
                self.assertTrue(ledger.get_synced_item(tid, "v_corrupt")["cloudDeleted"])
                # Forget removes ledger + report entry without touching local file (and runs offline).
                svc.enqueue_repair(tid, [{"itemId": "v_corrupt", "action": "forget"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertIsNone(ledger.get_synced_item(tid, "v_corrupt"))
                self.assertTrue((alb_dir / "corrupt.jpg").is_file())
                forget_rep = svc.get_verify_report(tid)["report"]
                self.assertEqual(forget_rep["items"], [])
                self.assertEqual(forget_rep["prunedDeletedCount"], 1)

                # Offline/capped verify + repair(50050) on missing local file auto-prunes instead of sticking.
                (alb_dir / "miss.jpg").unlink()
                cloud_deleted.add("v_miss")
                stats_off = {"downloaded": 0, "skipped": 0, "failed": 0, "bytes": 0}
                svc._run_verify_body(
                    task=dict(svc._tasks[tid]),
                    ledger=ledger,
                    verify_mode="quick",
                    cancel_event=threading.Event(),
                    stats=stats_off,
                    client_getter=None,
                    max_cloud_probes=0,
                )
                off_rep = svc.get_verify_report(tid)["report"]
                self.assertEqual(off_rep["missingCount"], 1)
                svc.enqueue_repair(tid, [{"itemId": "v_miss", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertIsNone(ledger.get_synced_item(tid, "v_miss"))
                self.assertEqual(svc.get_verify_report(tid)["report"]["items"], [])
                self.assertEqual(svc.get_verify_report(tid)["report"]["prunedDeletedCount"], 1)

                # Sync delta marks cloud_deleted=1 (keeps local file); restore resets to 0; offline verify prunes doubly-deleted.
                ledger.mark_items_cloud_deleted(tid, ["v_ok"], deleted=True)
                self.assertTrue(ledger.get_synced_item(tid, "v_ok")["cloudDeleted"])
                ledger.mark_items_cloud_deleted(tid, ["v_ok"], deleted=False)
                self.assertFalse(ledger.get_synced_item(tid, "v_ok")["cloudDeleted"])
                ledger.mark_items_cloud_deleted(tid, ["v_ok"], deleted=True)
                (alb_dir / "ok.jpg").unlink()
                svc._run_verify_body(
                    task=dict(svc._tasks[tid]),
                    ledger=ledger,
                    verify_mode="quick",
                    cancel_event=threading.Event(),
                    stats={"downloaded": 0, "skipped": 0, "failed": 0, "bytes": 0},
                    client_getter=None,
                    max_cloud_probes=0,
                )
                self.assertIsNone(ledger.get_synced_item(tid, "v_ok"))
                self.assertEqual(svc.get_verify_report(tid)["report"]["prunedDeletedCount"], 1)
                self.assertEqual(svc.get_verify_report(tid)["report"]["missingCount"], 0)
            finally:
                svc.close()

    def test_nested_dir_delete_and_active_tmp_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            parent_dir = pool_mount / "u10001" / "data" / "Backup"
            child_dir = parent_dir / "Videos"
            child_staging = child_dir / gallery.TEMP_STAGING_DIR_NAME
            child_staging.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            child_part = child_staging / "vid_b.b0.part"
            child_dl = child_staging / "vid_b.b1.downloading"
            child_part.write_bytes(b"part-bytes")
            child_dl.write_bytes(b"dl-bytes")

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _FakeMiCloudClient(s, cb, app_key_b64, {}),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                # Creating a new task over an already non-empty folder is rejected.
                with self.assertRaises(service.MiCloudError) as ctx_ne:
                    svc.save_task({
                        "name": "父目录任务",
                        "accountId": aid,
                        "targetDir": "/nas/pool0/u10001/data/Backup",
                        "selectedAlbumIds": ["1"],
                        "dirPreset": "album_flat",
                        "schedule": "manual",
                    })
                self.assertEqual(ctx_ne.exception.code, "TASK_DIR_NOT_EMPTY")
                # Inject legacy nested configs directly to verify delete_task still protects child staging.
                tid_a = "task_legacy_parent"
                tid_b = "task_legacy_child"
                with svc._lock:
                    svc._tasks[tid_a] = {
                        "id": tid_a,
                        "name": "父目录任务",
                        "accountId": aid,
                        "taskType": "gallery",
                        "targetDir": "/nas/pool0/u10001/data/Backup",
                        "selectedAlbumIds": ["1"],
                        "selectedSharedAlbumIds": [],
                        "dirPreset": "album_flat",
                        "schedule": "manual",
                        "enabled": True,
                    }
                    svc._tasks[tid_b] = {
                        "id": tid_b,
                        "name": "子目录任务",
                        "accountId": aid,
                        "taskType": "gallery",
                        "targetDir": "/nas/pool0/u10001/data/Backup/Videos",
                        "selectedAlbumIds": ["2"],
                        "selectedSharedAlbumIds": [],
                        "dirPreset": "album_flat",
                        "schedule": "manual",
                        "enabled": True,
                    }
                    svc._save_config_locked()

                # Deleting parent-dir task A MUST NOT wipe child-dir task B staging files.
                svc.delete_task(tid_a)
                self.assertTrue(child_part.is_file())
                self.assertTrue(child_dl.is_file())

                # Targeted purge_staging_parts(item_ids=...) defaults to keeping active tmp files.
                foo_part = child_staging / "foo.b0.part"
                foo_dl = child_staging / "foo.b0.downloading"
                foo_merged = child_staging / "foo.merged.tmp"
                foo_part.write_bytes(b"p")
                foo_dl.write_bytes(b"d")
                foo_merged.write_bytes(b"m")
                removed = gallery.purge_staging_parts(child_dir, item_ids={"foo"})
                self.assertEqual(removed, 1)
                self.assertFalse(foo_part.exists())
                self.assertTrue(foo_dl.is_file())
                self.assertTrue(foo_merged.is_file())
            finally:
                svc.close()

    def test_repair_interrupted_writeback_and_truncated_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            p1 = b"item-one-payload"
            p2 = b"item-two-payload"
            media_store = {}
            for iid, fname, data in (("r1", "r1.jpg", p1), ("r2", "r2.jpg", p2)):
                sha = hashlib.sha1(data).hexdigest()
                media_store[iid] = {
                    "item": {
                        "id": iid,
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": fname,
                        "size": len(data),
                        "sha1": sha,
                        "dateTaken": 1700000000000,
                    },
                    "wire_blocks": [data],
                    "storage": {"kss": {"blocks": [{"sha1": sha, "urls": [f"mock://{iid}/0"], "size": len(data)}]}},
                }

            cancel_ev = threading.Event()
            cancel_armed = False

            class _CancelOnSecondClient(_FakeMiCloudClient):
                def open_download_stream(self, url: str, timeout: float = 90.0):
                    if cancel_armed and "mock://r2/" in url:
                        cancel_ev.set()
                    return super().open_download_stream(url, timeout=timeout)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _CancelOnSecondClient(s, cb, app_key_b64, media_store),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                tid = svc.save_task({
                    "name": "中断回写",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())

                alb_dir = pool_mount / "u10001" / "data" / "Mi" / "相机"
                (alb_dir / "r1.jpg").unlink()
                (alb_dir / "r2.jpg").unlink()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())

                task = dict(svc._tasks[tid])
                ledger = svc._get_ledger(aid)
                client = svc._get_client(aid)
                stats = {"downloaded": 0, "skipped": 0, "failed": 0, "bytes": 0}
                cancel_armed = True
                with self.assertRaises(gallery.TaskCancelledError):
                    svc._run_repair_body(
                        task=task,
                        client=client,
                        ledger=ledger,
                        gallery_keys=svc._gallery_key_map(aid),
                        album_names={"1": "相机"},
                        actions=[
                            {"itemId": "r1", "action": "redownload"},
                            {"itemId": "r2", "action": "redownload"},
                        ],
                        cancel_event=cancel_ev,
                        stats=stats,
                    )
                # Item r1 MUST already be removed from verify_reports while r2 remains.
                rep_after_cancel = svc.get_verify_report(tid)["report"]
                self.assertEqual([it["itemId"] for it in rep_after_cancel["items"]], ["r2"])
                self.assertTrue((alb_dir / "r1.jpg").is_file())

                # Truncated report: repairing 1 missing item must adjust counts incrementally.
                trunc_report = {
                    "taskId": tid,
                    "mode": "quick",
                    "status": "succeeded",
                    "checkedAt": int(time.time()),
                    "totalChecked": 5000,
                    "okCount": 2000,
                    "missingCount": 3000,
                    "mismatchCount": 0,
                    "suspectedCorruptedCount": 0,
                    "unreadableCount": 0,
                    "truncated": True,
                    "items": [
                        {
                            "itemId": "r2",
                            "albumId": "1",
                            "isShared": False,
                            "fileName": "r2.jpg",
                            "relPath": "相机/r2.jpg",
                            "logicalPath": "/nas/pool0/u10001/data/Mi/相机/r2.jpg",
                            "status": "missing",
                            "expectedSize": len(p2),
                            "actualSize": None,
                            "suspectedCorrupted": False,
                            "defaultAction": "redownload",
                        },
                        {
                            "itemId": "r_other",
                            "albumId": "1",
                            "isShared": False,
                            "fileName": "other.jpg",
                            "relPath": "相机/other.jpg",
                            "logicalPath": "/nas/pool0/u10001/data/Mi/相机/other.jpg",
                            "status": "missing",
                            "expectedSize": 1024,
                            "actualSize": None,
                            "suspectedCorrupted": False,
                            "defaultAction": "redownload",
                        },
                    ],
                }
                ledger.save_verify_report(tid, trunc_report)
                svc.enqueue_repair(tid, [{"itemId": "r2", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                trunc_after = svc.get_verify_report(tid)["report"]
                self.assertTrue(trunc_after["truncated"])
                self.assertEqual(trunc_after["missingCount"], 2999)
                self.assertEqual(trunc_after["okCount"], 2001)
                self.assertEqual([it["itemId"] for it in trunc_after["items"]], ["r_other"])
            finally:
                svc.close()

    def test_redownload_no_overwrite_and_xmp_resilience_and_preserve(self) -> None:
        # 1. NaN/Inf EXIF values and overflowing timestamp must not crash XMP rendering.
        weird_item = {
            "dateTaken": 1e20,
            "exifInfo": {
                "make": "Xiaomi",
                "orientation": "NaN",
                "imageWidth": "inf",
                "ISOSpeedRatings": "-inf",
                "GPSLatitude": "NaN",
                "GPSLongitude": "inf",
            },
        }
        rendered = xmp.render_xmp_sidecar(weird_item, album_name="测试")
        self.assertIn(b"<x:xmpmeta", rendered)
        self.assertNotIn(b"exif:DateTimeOriginal", rendered)
        self.assertNotIn(b"exif:GPSLatitude", rendered)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            # 2. write_xmp_sidecar must refuse symlink targets.
            dummy_media = pool_mount / "u10001" / "data" / "sym_test.jpg"
            dummy_media.write_bytes(b"img")
            with mock.patch.object(Path, "is_symlink", return_value=True):
                with self.assertRaises(OSError):
                    xmp.write_xmp_sidecar(dummy_media, {"dateTaken": 1700000000000})

            # 3. Normal sync writes rich XMP, bad XMP metadata does not break sync,
            #    repair(overwrite) preserves rich XMP, and repair(redownload) refuses overwrite.
            rich_bytes = b"rich-photo-bytes"
            bad_xmp_bytes = b"bad-xmp-photo-bytes"
            media_store = {
                "x1": {
                    "item": {
                        "id": "x1",
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "rich.jpg",
                        "size": len(rich_bytes),
                        "sha1": hashlib.sha1(rich_bytes).hexdigest(),
                        "dateTaken": 1700000000000,
                        "exifInfo": {
                            "make": "Xiaomi",
                            "model": "14 Ultra",
                            "GPSLatitude": 39.9042,
                            "GPSLatitudeRef": "N",
                            "GPSLongitude": 116.4074,
                            "GPSLongitudeRef": "E",
                        },
                        "geoInfo": {"address": "北京市"},
                    },
                    "wire_blocks": [rich_bytes],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(rich_bytes).hexdigest(), "urls": ["mock://x1/0"], "size": len(rich_bytes)}]}},
                },
                "x2": {
                    "item": {
                        "id": "x2",
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "weird.jpg",
                        "size": len(bad_xmp_bytes),
                        "sha1": hashlib.sha1(bad_xmp_bytes).hexdigest(),
                        "dateTaken": 1e20,
                        "exifInfo": {"orientation": "NaN", "GPSLatitude": "inf"},
                    },
                    "wire_blocks": [bad_xmp_bytes],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(bad_xmp_bytes).hexdigest(), "urls": ["mock://x2/0"], "size": len(bad_xmp_bytes)}]}},
                },
            }

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _FakeMiCloudClient(s, cb, app_key_b64, media_store),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                tid = svc.save_task({
                    "name": "XMP保护测试",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "xmpSidecar": True,
                    "schedule": "manual",
                })["task"]["id"]
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())

                alb_dir = pool_mount / "u10001" / "data" / "Mi" / "相机"
                rich_path = alb_dir / "rich.jpg"
                rich_xmp_path = alb_dir / "rich.jpg.xmp"
                weird_path = alb_dir / "weird.jpg"
                self.assertTrue(rich_path.is_file())
                self.assertTrue(weird_path.is_file())
                orig_xmp = rich_xmp_path.read_bytes()
                self.assertIn(b"14 Ultra", orig_xmp)
                self.assertIn(b"exif:GPSLatitude", orig_xmp)

                # Overwrite repair MUST restore media while preserving existing rich XMP.
                rich_path.write_bytes(b"corrupted-local")
                svc.enqueue_repair(tid, [{"itemId": "x1", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(rich_path.read_bytes(), rich_bytes)
                self.assertEqual(rich_xmp_path.read_bytes(), orig_xmp)

                # Redownload repair MUST refuse to overwrite an existing different-content file,
                # MUST NOT pollute failed_items, and MUST write error back to verify_reports.
                user_edit = b"user-local-different-content"
                weird_path.write_bytes(user_edit)
                svc.enqueue_verify(tid, verify_mode="deep")
                self.assertTrue(svc.run_next_job_sync())
                svc.enqueue_repair(tid, [{"itemId": "x2", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(weird_path.read_bytes(), user_edit)
                self.assertEqual(svc.list_failed_items(tid)["items"], [])
                self.assertEqual(svc._get_ledger(aid).count_failed(tid), 0)
                rep = svc.get_verify_report(tid)["report"]
                rep_by_id = {it["itemId"]: it for it in rep["items"]}
                self.assertIn("REPAIR_TARGET_EXISTS", rep_by_id["x2"].get("error", ""))

                # Network 503 during repair MUST also keep failed_items empty and record verify_reports.items[].error.
                orig_open = svc._get_client(aid).open_download_stream
                with mock.patch.object(
                    svc._get_client(aid),
                    "open_download_stream",
                    side_effect=lambda url, timeout=90.0: (
                        _make_fake_response(b"", status=503) if "mock://x2/" in url else orig_open(url, timeout=timeout)
                    ),
                ):
                    svc.enqueue_repair(tid, [{"itemId": "x2", "action": "overwrite"}])
                    self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc._get_ledger(aid).count_failed(tid), 0)
                rep2 = svc.get_verify_report(tid)["report"]
                rep2_by_id = {it["itemId"]: it for it in rep2["items"]}
                self.assertIn("HTTP 503", rep2_by_id["x2"].get("error", ""))
            finally:
                svc.close()

    def test_staging_dir_and_temp_file_symlink_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            dest = pool_mount / "u10001" / "data" / "Mi"
            dest.mkdir(parents=True)
            external_dir = root / "outside"
            external_dir.mkdir(parents=True)
            external_file = external_dir / "victim.txt"
            external_file.write_bytes(b"do-not-touch")
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            plain = b"hello-safe-staging"
            sha = hashlib.sha1(plain).hexdigest()
            item = {
                "id": "sym_item_1",
                "groupId": "1",
                "type": "image",
                "mimeType": "image/jpeg",
                "fileName": "safe.jpg",
                "size": len(plain),
                "sha1": sha,
                "dateTaken": 1700000000000,
            }
            media_store = {
                "sym_item_1": {
                    "item": item,
                    "wire_blocks": [plain],
                    "storage": {"kss": {"blocks": [{"sha1": sha, "urls": ["mock://sym_item_1/0"], "size": len(plain)}]}},
                }
            }
            client = _FakeMiCloudClient({"userId": "123456789"}, lambda _: None, app_key_b64, media_store)

            # Scenario A: `.xmhub-micloud-tmp` is a symlink pointing outside the sandbox.
            staging = dest / gallery.TEMP_STAGING_DIR_NAME
            use_real_symlink = False
            try:
                os.symlink(external_dir, staging, target_is_directory=True)
                use_real_symlink = True
            except OSError:
                staging.mkdir()

            orig_is_symlink = Path.is_symlink

            def _fake_dir_symlink(self_path: Path) -> bool:
                if self_path == staging:
                    return True
                return orig_is_symlink(self_path)

            if use_real_symlink:
                with self.assertRaises(auth.MiCloudError) as ctx:
                    gallery.download_and_decrypt_item(
                        client, item, is_shared=False, gallery_keys={}, sandbox=sandbox, dest_dir=dest, final_filename="safe.jpg"
                    )
                staging.unlink()
            else:
                with mock.patch.object(Path, "is_symlink", autospec=True, side_effect=_fake_dir_symlink):
                    with self.assertRaises(auth.MiCloudError) as ctx:
                        gallery.download_and_decrypt_item(
                            client, item, is_shared=False, gallery_keys={}, sandbox=sandbox, dest_dir=dest, final_filename="safe.jpg"
                        )
            self.assertEqual(ctx.exception.code, "STAGING_DIR_UNSAFE")
            self.assertEqual(list(external_dir.iterdir()), [external_file])
            self.assertEqual(external_file.read_bytes(), b"do-not-touch")

            # Scenario B: `.downloading` and `.merged.tmp` inside a real staging dir are symlinks.
            staging.mkdir(exist_ok=True)
            for tmp_name in ("sym_item_1.b0.downloading", "sym_item_1.merged.tmp"):
                tmp_path = staging / tmp_name
                used_real_file_link = False
                try:
                    os.symlink(external_file, tmp_path)
                    used_real_file_link = True
                except OSError:
                    tmp_path.write_bytes(b"placeholder")
                try:
                    if used_real_file_link:
                        with self.assertRaises(auth.MiCloudError) as ctx2:
                            gallery.download_and_decrypt_item(
                                client, item, is_shared=False, gallery_keys={}, sandbox=sandbox, dest_dir=dest, final_filename="safe.jpg"
                            )
                    else:
                        def _fake_file_symlink(self_path: Path, target: Path = tmp_path) -> bool:
                            if self_path == target:
                                return True
                            return orig_is_symlink(self_path)

                        with mock.patch.object(Path, "is_symlink", autospec=True, side_effect=_fake_file_symlink):
                            with self.assertRaises(auth.MiCloudError) as ctx2:
                                gallery.download_and_decrypt_item(
                                    client, item, is_shared=False, gallery_keys={}, sandbox=sandbox, dest_dir=dest, final_filename="safe.jpg"
                                )
                    self.assertEqual(ctx2.exception.code, "STAGING_DIR_UNSAFE")
                    self.assertEqual(external_file.read_bytes(), b"do-not-touch")
                finally:
                    if tmp_path.exists() or tmp_path.is_symlink():
                        tmp_path.unlink()

    def test_repair_historical_private_album_after_config_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            p_norm = b"normal-album-photo"
            p_priv = b"private-album-photo"
            media_store = {
                "n1": {
                    "item": {
                        "id": "n1",
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "norm.jpg",
                        "size": len(p_norm),
                        "sha1": hashlib.sha1(p_norm).hexdigest(),
                        "dateTaken": 1700000000000,
                    },
                    "wire_blocks": [p_norm],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(p_norm).hexdigest(), "urls": ["mock://n1/0"], "size": len(p_norm)}]}},
                },
                "p1": {
                    "item": {
                        "id": "p1",
                        "groupId": "1000",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "secret.jpg",
                        "size": len(p_priv),
                        "sha1": hashlib.sha1(p_priv).hexdigest(),
                        "dateTaken": 1700000000000,
                    },
                    "wire_blocks": [p_priv],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(p_priv).hexdigest(), "urls": ["mock://p1/0"], "size": len(p_priv)}]}},
                },
            }

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _FakeMiCloudClient(s, cb, app_key_b64, media_store),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                tid = svc.save_task({
                    "name": "私密变更补拉",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": True,
                    "privateAlbumConfirmed": True,
                    "privateParentPath": "/nas/pool0/u10001/data/Mi",
                    "privateFolderName": "OldSecret",
                    "privateHideDot": True,
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())

                old_priv_dir = pool_mount / "u10001" / "data" / "Mi" / ".OldSecret"
                norm_file = pool_mount / "u10001" / "data" / "Mi" / "相机" / "norm.jpg"
                self.assertEqual((old_priv_dir / "secret.jpg").read_bytes(), p_priv)
                self.assertEqual(norm_file.read_bytes(), p_norm)

                # Scenario A: disable includePrivateAlbum, remove both files & .OldSecret dir, then repair both.
                svc.save_task({
                    "id": tid,
                    "name": "私密变更补拉",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": False,
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                (old_priv_dir / "secret.jpg").unlink()
                old_priv_dir.rmdir()
                norm_file.unlink()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                svc.enqueue_repair(tid, [{"itemId": "p1", "action": "redownload"}, {"itemId": "n1", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((old_priv_dir / "secret.jpg").read_bytes(), p_priv)
                self.assertEqual(norm_file.read_bytes(), p_norm)

                # Scenario B: re-enabling private album at the SAME path preserves historical p1 for repair,
                # while switching to a NEW folder name resets private state and syncs into .NewSecret.
                res_same = svc.save_task({
                    "id": tid,
                    "name": "私密变更补拉",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": True,
                    "privateAlbumConfirmed": True,
                    "privateParentPath": "/nas/pool0/u10001/data/Mi",
                    "privateFolderName": "OldSecret",
                    "privateHideDot": True,
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                self.assertFalse(res_same["cursorReset"])
                (old_priv_dir / "secret.jpg").unlink()
                old_priv_dir.rmdir()
                svc.enqueue_repair(tid, [{"itemId": "p1", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((old_priv_dir / "secret.jpg").read_bytes(), p_priv)

                res_new = svc.save_task({
                    "id": tid,
                    "name": "私密变更补拉",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": True,
                    "privateAlbumConfirmed": True,
                    "privateParentPath": "/nas/pool0/u10001/data/Mi",
                    "privateFolderName": "NewSecret",
                    "privateHideDot": True,
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                self.assertTrue(res_new["cursorReset"])
                new_priv_dir = pool_mount / "u10001" / "data" / "Mi" / ".NewSecret"
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((new_priv_dir / "secret.jpg").read_bytes(), p_priv)

                # Scenario C: tampered historical private rel_path fails individually without aborting valid normal item.
                ledger = svc._get_ledger(aid)
                with ledger._lock:
                    ledger._conn.execute(
                        "UPDATE synced_items SET rel_path = ? WHERE task_id = ? AND item_id = ?",
                        ("/nas/pool0/u10001/data/.xmhub-micloud-tmp/bad.jpg", tid, "p1"),
                    )
                    ledger._conn.commit()
                norm_file.unlink()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                svc.enqueue_repair(tid, [{"itemId": "p1", "action": "redownload"}, {"itemId": "n1", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(norm_file.read_bytes(), p_norm)
                self.assertEqual(ledger.count_failed(tid), 0)
                rep_c = svc.get_verify_report(tid)["report"]
                rep_c_by_id = {it["itemId"]: it for it in rep_c["items"]}
                self.assertIn("p1", rep_c_by_id)
                self.assertNotIn("n1", rep_c_by_id)
                self.assertTrue(rep_c_by_id["p1"].get("error"))
            finally:
                svc.close()

    def test_gallery_private_path_change_resets_private_cursor_and_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            p_norm = b"normal-album-photo-v1"
            p_priv = b"private-album-photo-v1"
            media_store = {
                "n1": {
                    "item": {
                        "id": "n1",
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "norm.jpg",
                        "size": len(p_norm),
                        "sha1": hashlib.sha1(p_norm).hexdigest(),
                        "dateTaken": 1700000000000,
                    },
                    "wire_blocks": [p_norm],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(p_norm).hexdigest(), "urls": ["mock://n1/0"], "size": len(p_norm)}]}},
                },
                "p1": {
                    "item": {
                        "id": "p1",
                        "groupId": "1000",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "secret.jpg",
                        "size": len(p_priv),
                        "sha1": hashlib.sha1(p_priv).hexdigest(),
                        "dateTaken": 1700000000000,
                    },
                    "wire_blocks": [p_priv],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(p_priv).hexdigest(), "urls": ["mock://p1/0"], "size": len(p_priv)}]}},
                },
            }

            class _IncrementalFakeClient(_FakeMiCloudClient):
                def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True) -> tuple[int, dict[str, Any]]:
                    parsed = urllib.parse.urlsplit(path_and_query)
                    if parsed.path == "/gallery/allitems":
                        q = urllib.parse.parse_qs(parsed.query)
                        group_id = q.get("groupId", [""])[0]
                        tag = q.get("tag", ["0"])[0]
                        self.allitems_calls.append((group_id, tag))
                        next_tag = "99" if group_id == "1" else "7"
                        if tag == next_tag:
                            return 200, {"code": 0, "data": {"content": [], "syncTag": next_tag, "lastPage": True}}
                        items = [
                            v["item"]
                            for v in self._media_store.values()
                            if str(v["item"].get("groupId") or "") == group_id
                        ]
                        return 200, {"code": 0, "data": {"content": items, "syncTag": next_tag, "lastPage": True}}
                    return super().get_json(path_and_query, timeout=timeout, retry_auth=retry_auth)

            clients: list[_IncrementalFakeClient] = []

            def _factory(s: dict[str, Any], cb: Any) -> _IncrementalFakeClient:
                c = _IncrementalFakeClient(s, cb, app_key_b64, media_store)
                clients.append(c)
                return c

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=_factory,
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                base_payload: dict[str, Any] = {
                    "name": "私密路径切换",
                    "accountId": aid,
                    "taskType": "gallery",
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": True,
                    "privateAlbumConfirmed": True,
                    "privateParentPath": "/nas/pool0/u10001/data/Mi",
                    "privateFolderName": "VaultA",
                    "privateHideDot": True,
                    "dirPreset": "album_flat",
                    "mediaFilter": "image",
                    "schedule": "manual",
                }
                tid = svc.save_task(base_payload)["task"]["id"]
                base_payload["id"] = tid
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())

                ledger = svc._get_ledger(aid)
                self.assertEqual(ledger.get_cursor(tid, "1"), "99")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")
                self.assertIsNotNone(ledger.get_synced_item(tid, "n1"))
                self.assertIsNotNone(ledger.get_synced_item(tid, "p1"))
                self.assertEqual(
                    (pool_mount / "u10001" / "data" / "Mi" / ".VaultA" / "secret.jpg").read_bytes(),
                    p_priv,
                )

                # Seed one regular failed item and one private failed item to confirm only private rows clear.
                ledger.record_failed_item(
                    task_id=tid,
                    item_id="n_fail",
                    album_id="1",
                    is_shared=False,
                    file_name="n_fail.jpg",
                    error_code="ERR",
                    error_message="regular fail",
                    attempts=1,
                    item_json="{}",
                )
                ledger.record_failed_item(
                    task_id=tid,
                    item_id="p_fail",
                    album_id=gallery.PRIVATE_ALBUM_ID,
                    is_shared=False,
                    file_name="p_fail.jpg",
                    error_code="ERR",
                    error_message="private fail",
                    attempts=1,
                    item_json="{}",
                )

                # 1. Change privateParentPath -> resets private cursor & ledger, preserves regular album, populates new dir.
                res_parent = svc.save_task({
                    **base_payload,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivateRoot",
                })
                self.assertTrue(res_parent["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, "1"), "99")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "0")
                self.assertIsNotNone(ledger.get_synced_item(tid, "n1"))
                self.assertIsNone(ledger.get_synced_item(tid, "p1"))
                failed_ids = {it["itemId"] for it in svc.list_failed_items(tid)["items"]}
                self.assertEqual(failed_ids, {"n_fail"})

                clients[-1].allitems_calls.clear()
                clients[-1].storage_calls.clear()
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertIn(("1", "99"), clients[-1].allitems_calls)
                self.assertIn(("1000", "0"), clients[-1].allitems_calls)
                self.assertEqual(clients[-1].storage_calls, ["p1"])
                self.assertEqual(
                    (pool_mount / "u10001" / "data" / "PrivateRoot" / ".VaultA" / "secret.jpg").read_bytes(),
                    p_priv,
                )
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")

                # 2. Change privateFolderName -> resets private cursor & ledger, populates new folder.
                res_folder = svc.save_task({
                    **base_payload,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivateRoot",
                    "privateFolderName": "VaultB",
                })
                self.assertTrue(res_folder["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, "1"), "99")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "0")
                self.assertIsNone(ledger.get_synced_item(tid, "p1"))
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(
                    (pool_mount / "u10001" / "data" / "PrivateRoot" / ".VaultB" / "secret.jpg").read_bytes(),
                    p_priv,
                )

                # 3. Change privateHideDot (True -> False) -> resets private cursor & ledger, populates non-dot folder.
                res_dot = svc.save_task({
                    **base_payload,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivateRoot",
                    "privateFolderName": "VaultB",
                    "privateHideDot": False,
                })
                self.assertTrue(res_dot["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, "1"), "99")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "0")
                self.assertIsNone(ledger.get_synced_item(tid, "p1"))
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(
                    (pool_mount / "u10001" / "data" / "PrivateRoot" / "VaultB" / "secret.jpg").read_bytes(),
                    p_priv,
                )

                # 4. Toggle includePrivateAlbum off and back on at the SAME path -> preserves private state.
                res_off = svc.save_task({
                    **base_payload,
                    "includePrivateAlbum": False,
                })
                self.assertFalse(res_off["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")
                self.assertIsNotNone(ledger.get_synced_item(tid, "p1"))

                res_same_on = svc.save_task({
                    **base_payload,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivateRoot",
                    "privateFolderName": "VaultB",
                    "privateHideDot": False,
                })
                self.assertFalse(res_same_on["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")
                self.assertIsNotNone(ledger.get_synced_item(tid, "p1"))

                # 5. Atomic rollback if config save fails during reset_private.
                with mock.patch.object(svc, "_save_config_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(service.MiCloudError) as ctx_fail:
                        svc.save_task({
                            **base_payload,
                            "privateParentPath": "/nas/pool0/u10001/data/PrivateRoot",
                            "privateFolderName": "VaultRollback",
                            "privateHideDot": False,
                        })
                self.assertEqual(ctx_fail.exception.code, "TASK_TARGET_CONFIG_SAVE_FAILED")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")
                self.assertIsNotNone(ledger.get_synced_item(tid, "p1"))
                self.assertEqual(
                    svc._public_task_view(tid)["privateEffectivePath"],
                    "/nas/pool0/u10001/data/PrivateRoot/VaultB",
                )

                # 6a. Atomic rollback if config save fails during simultaneous filter_expands ("image" -> "all") and priv_changed.
                with mock.patch.object(svc, "_save_config_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(service.MiCloudError) as ctx_both_fail:
                        svc.save_task({
                            **base_payload,
                            "privateParentPath": "/nas/pool0/u10001/data/PrivateRoot",
                            "privateFolderName": "VaultCRollback",
                            "privateHideDot": False,
                            "mediaFilter": "all",
                        })
                self.assertEqual(ctx_both_fail.exception.code, "TASK_TARGET_CONFIG_SAVE_FAILED")
                self.assertEqual(ledger.get_cursor(tid, "1"), "99")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")
                self.assertIsNotNone(ledger.get_synced_item(tid, "n1"))
                self.assertIsNotNone(ledger.get_synced_item(tid, "p1"))
                view_after_fail = svc._public_task_view(tid)
                self.assertEqual(
                    view_after_fail["privateEffectivePath"],
                    "/nas/pool0/u10001/data/PrivateRoot/VaultB",
                )
                self.assertEqual(view_after_fail["mediaFilter"], "image")

                # 6b. Simultaneous filter_expands ("image" -> "all") and priv_changed resets both cursors & private ledger.
                res_both = svc.save_task({
                    **base_payload,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivateRoot",
                    "privateFolderName": "VaultC",
                    "privateHideDot": False,
                    "mediaFilter": "all",
                })
                self.assertTrue(res_both["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, "1"), "0")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "0")
                self.assertIsNotNone(ledger.get_synced_item(tid, "n1"))
                self.assertIsNone(ledger.get_synced_item(tid, "p1"))
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(
                    (pool_mount / "u10001" / "data" / "PrivateRoot" / "VaultC" / "secret.jpg").read_bytes(),
                    p_priv,
                )
            finally:
                svc.close()

    def test_gallery_same_path_private_and_regular_album_reenable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data" / "Mi").mkdir(parents=True)
            (pool_mount / "u10001" / "data" / "PrivateRoot").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            def _make_entry(iid: str, group_id: str, fname: str, payload: bytes) -> dict[str, Any]:
                sha = hashlib.sha1(payload).hexdigest()
                return {
                    "item": {
                        "id": iid,
                        "groupId": group_id,
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": fname,
                        "size": len(payload),
                        "sha1": sha,
                        "dateTaken": 1700000000000,
                    },
                    "wire_blocks": [payload],
                    "storage": {
                        "kss": {"blocks": [{"sha1": sha, "urls": [f"mock://{iid}/0"], "size": len(payload)}]},
                    },
                }

            p_norm1 = b"normal-album-1"
            p_norm2 = b"normal-album-2"
            p_priv = b"private-synced-item"
            p_priv_fail = b"private-failed-item"
            media_store = {
                "n1": _make_entry("n1", "1", "cam.jpg", p_norm1),
                "n2": _make_entry("n2", "2", "shot.jpg", p_norm2),
                "p1": _make_entry("p1", gallery.PRIVATE_ALBUM_ID, "secret.jpg", p_priv),
            }
            album_tags = {"1": "99", "2": "55", gallery.PRIVATE_ALBUM_ID: "7"}

            class _IncrementalFakeClient(_FakeMiCloudClient):
                def __init__(self, *args: Any, **kwargs: Any) -> None:
                    super().__init__(*args, **kwargs)
                    self.allitems_calls: list[tuple[str, str]] = []

                def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True) -> tuple[int, dict[str, Any]]:
                    parsed = urllib.parse.urlsplit(path_and_query)
                    q = urllib.parse.parse_qs(parsed.query)
                    if parsed.path == "/gallery/user/album/list":
                        if q.get("isShared", ["false"])[0] == "true":
                            return 200, {"code": 0, "data": {"albums": [], "isLastPage": True}}
                        return 200, {
                            "code": 0,
                            "data": {
                                "albums": [
                                    {"albumId": "1", "name": "相机", "mediaCount": 1},
                                    {"albumId": "2", "name": "截图", "mediaCount": 1},
                                    {"albumId": gallery.PRIVATE_ALBUM_ID, "name": "私密相册", "mediaCount": 2},
                                ],
                                "isLastPage": True,
                            },
                        }
                    if parsed.path == "/gallery/allitems":
                        group_id = q.get("groupId", ["1"])[0]
                        tag = q.get("tag", ["0"])[0]
                        self.allitems_calls.append((group_id, tag))
                        next_tag = album_tags.get(group_id, "1")
                        if tag == next_tag:
                            return 200, {"code": 0, "data": {"content": [], "syncTag": next_tag, "lastPage": True}}
                        items = [
                            v["item"]
                            for v in self._media_store.values()
                            if str(v["item"].get("groupId") or "") == group_id
                        ]
                        return 200, {"code": 0, "data": {"content": items, "syncTag": next_tag, "lastPage": True}}
                    return super().get_json(path_and_query, timeout=timeout, retry_auth=retry_auth)

            clients: list[_IncrementalFakeClient] = []

            def _factory(s: dict[str, Any], cb: Any) -> _IncrementalFakeClient:
                c = _IncrementalFakeClient(s, cb, app_key_b64, media_store)
                clients.append(c)
                return c

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=_factory,
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                base_payload: dict[str, Any] = {
                    "name": "同路径与普通相册同时重启用",
                    "accountId": aid,
                    "taskType": "gallery",
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1", "2"],
                    "includePrivateAlbum": True,
                    "privateAlbumConfirmed": True,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivateRoot",
                    "privateFolderName": "VaultSame",
                    "privateHideDot": False,
                    "dirPreset": "album_flat",
                    "mediaFilter": "all",
                    "schedule": "manual",
                }
                tid = svc.save_task(base_payload)["task"]["id"]
                base_payload["id"] = tid
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())

                ledger = svc._get_ledger(aid)
                self.assertEqual(ledger.get_cursor(tid, "1"), "99")
                self.assertEqual(ledger.get_cursor(tid, "2"), "55")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")
                self.assertIsNotNone(ledger.get_synced_item(tid, "p1"))

                # Disable regular album "2" and private album (no failed items -> cursors stay 99/55/7).
                res_off = svc.save_task({
                    **base_payload,
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": False,
                })
                self.assertFalse(res_off["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, "1"), "99")
                self.assertEqual(ledger.get_cursor(tid, "2"), "55")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")

                # Re-enable regular album "2" AND private album at the SAME path together:
                # regular album "2" resets per #346 (cursorReset=True), while same-path historical
                # private album preserves its cursor ("7") and synced_items.
                res_both_on = svc.save_task({
                    **base_payload,
                    "selectedAlbumIds": ["1", "2"],
                    "includePrivateAlbum": True,
                })
                self.assertTrue(res_both_on["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, "1"), "99")
                self.assertEqual(ledger.get_cursor(tid, "2"), "0")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")
                self.assertIsNotNone(ledger.get_synced_item(tid, "p1"))

                clients[-1].allitems_calls.clear()
                clients[-1].storage_calls.clear()
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertIn(("1", "99"), clients[-1].allitems_calls)
                self.assertIn(("2", "0"), clients[-1].allitems_calls)
                self.assertIn((gallery.PRIVATE_ALBUM_ID, "7"), clients[-1].allitems_calls)
                self.assertEqual(clients[-1].storage_calls, [])

                # Scope-pruned private failure invalidates private cursor to "0"; re-enabling at
                # the SAME path with historical p1 must NOT restore the old cursor and must recover p_fail.
                media_store["p_fail"] = _make_entry("p_fail", gallery.PRIVATE_ALBUM_ID, "retry_secret.jpg", p_priv_fail)
                ledger.record_failed_item(
                    task_id=tid,
                    item_id="p_fail",
                    album_id=gallery.PRIVATE_ALBUM_ID,
                    is_shared=False,
                    file_name="retry_secret.jpg",
                    error_code="ERR",
                    error_message="private transient fail",
                    attempts=1,
                    item_json=json.dumps(media_store["p_fail"]["item"]),
                )
                svc.save_task({
                    **base_payload,
                    "selectedAlbumIds": ["1", "2"],
                    "includePrivateAlbum": False,
                })
                self.assertEqual(svc.list_failed_items(tid)["items"], [])
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "0")

                res_same_after_prune = svc.save_task({
                    **base_payload,
                    "selectedAlbumIds": ["1", "2"],
                    "includePrivateAlbum": True,
                })
                self.assertFalse(res_same_after_prune["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "0")
                self.assertIsNotNone(ledger.get_synced_item(tid, "p1"))

                clients[-1].allitems_calls.clear()
                clients[-1].storage_calls.clear()
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertIn((gallery.PRIVATE_ALBUM_ID, "0"), clients[-1].allitems_calls)
                self.assertEqual(clients[-1].storage_calls, ["p_fail"])
                self.assertEqual(
                    (pool_mount / "u10001" / "data" / "PrivateRoot" / "VaultSame" / "retry_secret.jpg").read_bytes(),
                    p_priv_fail,
                )
            finally:
                svc.close()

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

    def test_forget_zombie_report_batch_status_order_verify_401_and_cloud_probe_fallback(self) -> None:
        # 1. gallery.check_item_exists_on_cloud fallback matrix
        class _ProbeStubClient:
            def __init__(self, responses: dict[str, tuple[int, dict[str, Any]]]) -> None:
                self._responses = responses

            def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True):
                parsed = urllib.parse.urlsplit(path_and_query)
                return self._responses[parsed.path]

        item = {"id": "p_1", "type": "image"}
        # primary 50050, fallback 502 -> fail-open STORAGE_META_FAILED
        with self.assertRaises(auth.MiCloudError) as ctx1:
            gallery.check_item_exists_on_cloud(
                _ProbeStubClient({
                    "/gallery/image/storage": (200, {"code": 50050, "result": "error"}),
                    "/gallery/video/storage": (502, {"code": 502, "result": "error"}),
                }),
                item,
                is_shared=False,
                allow_type_fallback=True,
            )
        self.assertEqual(ctx1.exception.code, "STORAGE_META_FAILED")

        # primary 502, fallback 50050 -> fail-open STORAGE_META_FAILED
        with self.assertRaises(auth.MiCloudError) as ctx2:
            gallery.check_item_exists_on_cloud(
                _ProbeStubClient({
                    "/gallery/image/storage": (502, {"code": 502, "result": "error"}),
                    "/gallery/video/storage": (200, {"code": 50050, "result": "error"}),
                }),
                item,
                is_shared=False,
                allow_type_fallback=True,
            )
        self.assertEqual(ctx2.exception.code, "STORAGE_META_FAILED")

        # both 50050 -> False
        self.assertFalse(
            gallery.check_item_exists_on_cloud(
                _ProbeStubClient({
                    "/gallery/image/storage": (200, {"code": 50050, "result": "error"}),
                    "/gallery/video/storage": (200, {"code": 50050, "result": "error"}),
                }),
                item,
                is_shared=False,
                allow_type_fallback=True,
            )
        )

        # primary 50050, fallback valid kss -> True
        self.assertTrue(
            gallery.check_item_exists_on_cloud(
                _ProbeStubClient({
                    "/gallery/image/storage": (200, {"code": 50050, "result": "error"}),
                    "/gallery/video/storage": (200, {"code": 0, "data": {"kss": {"blocks": []}}}),
                }),
                item,
                is_shared=False,
                allow_type_fallback=True,
            )
        )

        # 2. Service regressions: P1 zombie forget, P2-1 batch order, P2-2 verify probe 401
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            p_a = b"alpha-bytes-123"
            p_b = b"beta-bytes-456"
            media_store = {}
            for iid, fname, data in (("b_a", "a.jpg", p_a), ("b_b", "b.jpg", p_b)):
                sha = hashlib.sha1(data).hexdigest()
                media_store[iid] = {
                    "item": {
                        "id": iid,
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": fname,
                        "size": len(data),
                        "sha1": sha,
                        "dateTaken": 1700000000000,
                        "status": "custom",
                    },
                    "wire_blocks": [data],
                    "storage": {"kss": {"blocks": [{"sha1": sha, "urls": [f"mock://{iid}/0"], "size": len(data)}]}},
                }

            batch_override: list[dict[str, Any]] | None = None
            storage_return_401 = False

            class _EdgeFakeClient(_FakeMiCloudClient):
                def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True):
                    parsed = urllib.parse.urlsplit(path_and_query)
                    if parsed.path == "/gallery/allitems" and batch_override is not None:
                        return 200, {
                            "code": 0,
                            "data": {"content": list(batch_override), "syncTag": "99", "lastPage": True},
                        }
                    if parsed.path.endswith("/storage") and storage_return_401:
                        return 401, {"code": 401, "result": "error"}
                    return super().get_json(path_and_query, timeout=timeout, retry_auth=retry_auth)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _EdgeFakeClient(s, cb, app_key_b64, media_store),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                tid = svc.save_task({
                    "name": "边界回归",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())

                ledger = svc._get_ledger(aid)
                alb_dir = pool_mount / "u10001" / "data" / "Mi" / "相机"

                # P2-1: same batch custom -> deleted ends cloudDeleted=True; deleted -> custom ends False
                ledger.set_cursor(tid, "1", "0")
                item_a_custom = dict(media_store["b_a"]["item"], status="custom")
                item_a_deleted = dict(media_store["b_a"]["item"], status="deleted")
                item_b_deleted = dict(media_store["b_b"]["item"], status="deleted")
                item_b_custom = dict(media_store["b_b"]["item"], status="custom")
                batch_override = [item_a_custom, item_a_deleted, item_b_deleted, item_b_custom]
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue(ledger.get_synced_item(tid, "b_a")["cloudDeleted"])
                self.assertFalse(ledger.get_synced_item(tid, "b_b")["cloudDeleted"])
                # Even if b_a local file were absent, custom -> deleted must NOT re-download it into active state.
                batch_override = None

                # P1: zombie verify_report entry whose synced_items row is already gone
                ledger.save_verify_report(
                    tid,
                    {
                        "taskId": tid,
                        "mode": "quick",
                        "status": "succeeded",
                        "checkedAt": int(time.time()),
                        "totalChecked": 2,
                        "okCount": 1,
                        "missingCount": 1,
                        "mismatchCount": 0,
                        "suspectedCorruptedCount": 0,
                        "unreadableCount": 0,
                        "prunedDeletedCount": 0,
                        "truncated": False,
                        "items": [
                            {
                                "itemId": "zombie_gone",
                                "albumId": "1",
                                "isShared": False,
                                "fileName": "zombie.jpg",
                                "relPath": "相机/zombie.jpg",
                                "logicalPath": "/nas/pool0/u10001/data/Mi/相机/zombie.jpg",
                                "status": "missing",
                                "expectedSize": 100,
                                "actualSize": None,
                                "suspectedCorrupted": False,
                                "cloudDeleted": True,
                                "defaultAction": "skip",
                            }
                        ],
                    },
                )
                self.assertIsNone(ledger.get_synced_item(tid, "zombie_gone"))
                svc.enqueue_repair(tid, [{"itemId": "zombie_gone", "action": "forget"}])
                self.assertTrue(svc.run_next_job_sync())
                zrep = svc.get_verify_report(tid)["report"]
                self.assertEqual(zrep["items"], [])
                self.assertEqual(zrep["prunedDeletedCount"], 1)
                self.assertEqual(zrep["missingCount"], 0)

                # P2-2: verify online probe hitting 401 stays fail-open AND marks account auth_expired
                (alb_dir / "b.jpg").unlink()
                storage_return_401 = True
                reconcile_calls = 0
                orig_reconcile = svc._reconcile_realtime

                def _spy_reconcile() -> None:
                    nonlocal reconcile_calls
                    reconcile_calls += 1
                    orig_reconcile()

                svc._reconcile_realtime = _spy_reconcile  # type: ignore[method-assign]
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                vrep = svc.get_verify_report(tid)["report"]
                self.assertEqual(vrep["missingCount"], 1)
                self.assertEqual([it["itemId"] for it in vrep["items"]], ["b_b"])
                acct_state = svc.get_state()["accounts"][0]
                self.assertEqual(acct_state["status"], "auth_expired")
                self.assertGreaterEqual(reconcile_calls, 1)
            finally:
                svc.close()


class MiCloudBackupRecorderTest(unittest.TestCase):
    _REAL_DURABILITY_TESTS = frozenset({
        "test_run_history_limit_validation_pruning_and_persistence",
    })

    def setUp(self) -> None:
        super().setUp()
        _setup_fast_sqlite_ledgers(self, real_durability_tests=self._REAL_DURABILITY_TESTS)

    def test_recorder_parser_paths_sidecar_whitelist_and_id3_guard(self) -> None:
        # 1. Official right-to-left parsing, xx@ stripping, contact/phone extraction, extraInfo whitelist
        raw_call = {
            "id": "90000000000000001",
            "ver": "90000000000000002",
            "sha1": "A" * 40,
            "size": 254496,
            "name": "01@Alice(13800138000)_20261201101500.mp3_63_1_1796091300000_1796091365000",
            "extraInfo": json.dumps(
                {
                    "mark": "重要沟通",
                    "time": 12,
                    "appType": 0,
                    "appTypeTime": 0,
                    "encryptInfo": {"encryptedRecordKey": "SECRET_MUST_NOT_LEAK"},
                }
            ),
        }
        p_call = recorder.parse_recorder_item(raw_call)
        self.assertEqual(p_call["category"], "phonecall")
        self.assertEqual(p_call["categoryLabel"], "通话录音")
        self.assertEqual(p_call["durationSec"], 63)
        self.assertEqual(p_call["contactName"], "Alice")
        self.assertEqual(p_call["phoneNumber"], "13800138000")
        self.assertEqual(p_call["fileName"], "Alice(13800138000)_20261201101500.mp3")
        self.assertNotIn("encryptInfo", p_call)

        raw_app = {
            "id": "90000000000000003",
            "size": 1503808,
            "name": "微信录音 DemoUser_20261202140000.aac_62_3_1796191200000_1796191265000",
            "extraInfo": json.dumps({"appType": 1, "appTypeTime": 1796191200000, "mark": ""}),
        }
        p_app = recorder.parse_recorder_item(raw_app)
        self.assertEqual(p_app["category"], "app")
        self.assertEqual(p_app["appLabel"], "微信")
        self.assertEqual(p_app["extension"], "aac")

        raw_legacy = {
            "id": "90000000000000004",
            "size": 30_000,
            "name": "memo_a_b.amr_0_1700000000000_1700000010000",
        }
        p_legacy = recorder.parse_recorder_item(raw_legacy)
        self.assertEqual(p_legacy["category"], "recorder")
        self.assertEqual(p_legacy["durationSec"], 10)
        self.assertEqual(p_legacy["fileName"], "memo_a_b.amr")

        # 2. All 5 recorder dir presets
        ts_ms = int(datetime(2026, 12, 15, 10, 0, 0).timestamp() * 1000)
        self.assertEqual(paths.compute_recorder_rel_path("category_ym", "phonecall", "a.mp3", ts_ms), ("通话录音", "2026-12", "a.mp3"))
        self.assertEqual(paths.compute_recorder_rel_path("category_flat", "app", "a.aac", ts_ms), ("应用录音", "a.aac"))
        self.assertEqual(paths.compute_recorder_rel_path("ym_category", "fm", "a.mp3", ts_ms), ("2026-12", "FM 录音", "a.mp3"))
        self.assertEqual(paths.compute_recorder_rel_path("ym_flat", "recorder", "a.m4a", ts_ms), ("2026-12", "a.m4a"))
        self.assertEqual(paths.compute_recorder_rel_path("flat", "recorder", "a.m4a", ts_ms), ("a.m4a",))

        # 3. Sidecar whitelist rejects encryptInfo
        sidecar = audio_meta.build_recorder_sidecar_dict({**p_call, "encryptInfo": {"secret": "x"}})
        self.assertNotIn("encryptInfo", json.dumps(sidecar))
        self.assertEqual(sidecar["schema"], "xmhub.micloudbackup.recorder.v1")
        self.assertEqual(sidecar["mark"], "重要沟通")

        # 4. MP3-only ID3v2.3 detection strictly rejects ADTS AAC, existing ID3v2, M4A, AMR, WAV
        self.assertTrue(audio_meta.is_raw_mp3_without_id3v2(b"\xff\xfb\x90\x00"))
        self.assertFalse(audio_meta.is_raw_mp3_without_id3v2(b"\xff\xf1\x50\x80"))  # ADTS AAC
        self.assertFalse(audio_meta.is_raw_mp3_without_id3v2(b"ID3\x03\x00\x00\x00\x00\x00\x00"))
        self.assertFalse(audio_meta.is_raw_mp3_without_id3v2(b"\x00\x00\x00\x18ftypM4A "))
        self.assertFalse(audio_meta.is_raw_mp3_without_id3v2(b"#!AMR\n"))
        self.assertFalse(audio_meta.is_raw_mp3_without_id3v2(b"RIFF\x24\x00\x00\x00WAVE"))

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            staging = tdir / ".tmp"
            staging.mkdir()
            raw_mp3 = tdir / "call.mp3"
            raw_payload = b"\xff\xfb\x90\x00" + b"\x11" * 2048
            raw_mp3.write_bytes(raw_payload)
            modified, new_size, new_sha1 = audio_meta.backfill_mp3_id3v23_file(raw_mp3, staging, p_call)
            self.assertTrue(modified)
            final_bytes = raw_mp3.read_bytes()
            self.assertTrue(final_bytes.startswith(b"ID3\x03\x00\x00"))
            self.assertTrue(final_bytes.endswith(raw_payload))
            self.assertEqual(new_size, len(final_bytes))
            self.assertEqual(new_sha1, hashlib.sha1(final_bytes).hexdigest())
            # Second run must skip because ID3v2 header is already present
            mod2, _, _ = audio_meta.backfill_mp3_id3v23_file(raw_mp3, staging, p_call)
            self.assertFalse(mod2)
            # Non-MP3 (even if renamed .mp3) must be untouched
            fake_adts = tdir / "adts.mp3"
            adts_bytes = b"\xff\xf1\x50\x80" + b"\x22" * 512
            fake_adts.write_bytes(adts_bytes)
            mod3, _, _ = audio_meta.backfill_mp3_id3v23_file(fake_adts, staging, p_app)
            self.assertFalse(mod3)
            self.assertEqual(fake_adts.read_bytes(), adts_bytes)

    def test_recorder_service_e2ee_sync_sidecar_id3_verify_50202_and_repair(self) -> None:
        app_key_b64 = e2ee.b64u_encode(os.urandom(32))
        app_key_ver = 10002

        mp3_plain = b"\xff\xfb\x90\x00" + b"M" * 4096
        mp3_sha = hashlib.sha1(mp3_plain).hexdigest()
        rec_key = os.urandom(32)
        rec_iv = os.urandom(16)
        enc_rk_b64 = _encrypt_record_key_be(rec_key, rec_iv, app_key_b64)
        with crypto_openssl.Aes256CtrStream(rec_key, e2ee.calc_block_iv(rec_iv, 0), encrypt=True) as aes:
            mp3_ct = aes.update(mp3_plain) + aes.finalize()

        m4a_plain = b"\x00\x00\x00\x18ftypM4A " + b"A" * 2048
        m4a_sha = hashlib.sha1(m4a_plain).hexdigest()
        rc4_key = os.urandom(16)
        m4a_ct = crypto_openssl.Rc4Stream(rc4_key).update(m4a_plain)

        deleted_ids: set[str] = set()
        raw_cloud_items = [
            {
                "id": "rec_mp3_1",
                "ver": "1",
                "sha1": mp3_sha,
                "size": len(mp3_plain),
                "name": "DemoCaller(13800000000)_20261210093000.mp3_15_1_1796866200000_1796866220000",
                "extraInfo": json.dumps({"mark": "回访", "appType": 0, "encryptInfo": {"leak": "NEVER"}}),
            },
            {
                "id": "rec_m4a_2",
                "ver": "1",
                "sha1": m4a_sha,
                "size": len(m4a_plain),
                "name": "语音备忘.m4a_30_0_1796866300000_1796866335000",
                "extraInfo": json.dumps({"mark": "", "appType": 0}),
            },
        ]

        class _FakeNotifier:
            def __init__(self) -> None:
                self.titles: list[str] = []

            def upsert(self, _nid: str, **kwargs: Any) -> None:
                if "title" in kwargs:
                    self.titles.append(str(kwargs["title"]))

            def remove(self, _nid: str) -> None:
                pass

            def close(self, timeout: float = 1.5) -> None:
                pass

        class _FakeClient:
            def __init__(self, session: dict[str, Any], _cb: Any = None) -> None:
                self.session = session

            def common_check(self) -> dict[str, Any]:
                return {"http": 200, "code": 0}

            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
                if path.startswith("/status/lite/profile"):
                    return 200, {"code": 0, "data": {"nickname": "测试录音账号"}}
                if path.startswith("/status/lite/alldetail"):
                    return 200, {"code": 0, "data": {"used": 0, "totalQuota": 1000}}
                if path.startswith("/mic/keybag/v1/getEncInfo"):
                    return 200, {"code": 0, "data": {"e2eeStatus": "open", "maxAppkey": {"appKeyVersion": app_key_ver}}}
                if path.startswith("/sfs/ns/recorder/dir/0/list"):
                    active = [it for it in raw_cloud_items if it["id"] not in deleted_ids]
                    return 200, {"code": 0, "data": {"list": active}}
                if "/sfs/ns/recorder/file/rec_mp3_1/block/storage" in path:
                    if "rec_mp3_1" in deleted_ids:
                        return 200, {"code": 50202, "result": "error", "reason": "file not found"}
                    return 200, {
                        "code": 0,
                        "data": {
                            "kss": {"blocks": [{"sha1": mp3_sha, "size": len(mp3_plain), "urls": ["https://c.xmssdn.micloud.mi.com/mp3"]}]},
                            "encryptInfo": {
                                "appKeyVersion": app_key_ver,
                                "encryptedRecordKey": enc_rk_b64,
                                "recordIV": e2ee.b64u_encode(rec_iv),
                            },
                        },
                    }
                if "/sfs/ns/recorder/file/rec_m4a_2/block/storage" in path:
                    if "rec_m4a_2" in deleted_ids:
                        return 200, {"code": 50202, "result": "error", "reason": "file not found"}
                    return 200, {
                        "code": 0,
                        "data": {
                            "kss": {
                                "secure_key": rc4_key.hex(),
                                "blocks": [{"sha1": m4a_sha, "size": len(m4a_plain), "urls": ["https://c.xmssdn.micloud.mi.com/m4a"]}],
                            }
                        },
                    }
                raise AssertionError(f"unexpected path: {path}")

            def open_download_stream(self, url: str, **_kwargs: Any) -> Any:
                return _make_fake_response(mp3_ct if url.endswith("/mp3") else m4a_ct)

        notifier = _FakeNotifier()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _FakeClient(s, cb),
                start_scheduler=False,
                retry_backoff_sec=0.0,
                notification_reporter=notifier,
                start_realtime=False,
            )
            try:
                acct = svc._finalize_login(
                    {"userId": "100010001", "deviceId": "wb_rec", "accountCookies": {"passToken": "p"}, "cloudCookies": {"serviceToken": "s"}},
                    None,
                )
                aid = acct["accountId"]
                # Populate ONLY micloud key namespace to confirm recorder uses micloud keys (not gallery)
                svc._e2ee_keys[aid] = {
                    "maxAppKeyVersion": app_key_ver,
                    "gallery": [],
                    "micloud": [{"appKeyVersion": app_key_ver, "appKey": app_key_b64}],
                }

                # WSGI recorder-summary endpoint
                wsgi_app = mcb_app.create_application(svc)
                captured_status: list[str] = []
                body = b"".join(
                    wsgi_app(
                        {
                            "REQUEST_METHOD": "GET",
                            "PATH_INFO": "/api/accounts/recorder-summary",
                            "QUERY_STRING": f"accountId={aid}",
                            "REMOTE_USER": "u10001",
                        },
                        lambda st, _hdrs: captured_status.append(st),
                    )
                )
                self.assertEqual(captured_status[0], "200 OK")
                sum_json = json.loads(body.decode("utf-8"))
                self.assertEqual(sum_json["totalCount"], 2)
                counts = {c["category"]: c["count"] for c in sum_json["categories"]}
                self.assertEqual(counts, {"recorder": 1, "phonecall": 1, "fm": 0, "app": 0})

                # Validation rejects empty categories and realtimeEnabled is forced False
                with self.assertRaises(auth.MiCloudError) as cm_empty:
                    svc.save_task(
                        {
                            "name": "bad",
                            "accountId": aid,
                            "taskType": "recorder",
                            "targetDir": "/nas/pool0/u10001/data/录音",
                            "selectedCategories": [],
                        }
                    )
                self.assertEqual(cm_empty.exception.code, "TASK_NO_CATEGORIES")

                saved = svc.save_task(
                    {
                        "name": "云录音全量",
                        "accountId": aid,
                        "taskType": "recorder",
                        "targetDir": "/nas/pool0/u10001/data/录音",
                        "selectedCategories": ["recorder", "phonecall", "fm", "app"],
                        "dirPreset": "category_flat",
                        "metadataSidecar": True,
                        "audioTagBackfillMp3": True,
                        "realtimeEnabled": True,
                        "schedule": "manual",
                        "enabled": True,
                    }
                )
                task = saved["task"]
                tid = task["id"]
                self.assertEqual(task["taskType"], "recorder")
                self.assertFalse(task["realtimeEnabled"])

                # taskType is immutable on edit
                with self.assertRaises(auth.MiCloudError) as cm_imm:
                    svc.save_task(
                        {
                            "id": tid,
                            "name": "改类型",
                            "accountId": aid,
                            "taskType": "gallery",
                            "targetDir": "/nas/pool0/u10001/data/录音",
                            "selectedAlbumIds": ["1"],
                        }
                    )
                self.assertEqual(cm_imm.exception.code, "TASK_TYPE_IMMUTABLE")

                # Execute sync: E2EE mp3 gets ID3v2.3 + sidecar JSON; RC4 m4a stays exact bytes + sidecar JSON
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue(any(t.startswith("云录音备份：") for t in notifier.titles))

                rec_root = pool_mount / "u10001" / "data" / "录音"
                mp3_path = rec_root / "通话录音" / "DemoCaller(13800000000)_20261210093000.mp3"
                m4a_path = rec_root / "普通录音" / "语音备忘.m4a"
                self.assertTrue(mp3_path.is_file())
                self.assertTrue(mp3_path.read_bytes().startswith(b"ID3\x03\x00\x00"))
                self.assertTrue(mp3_path.read_bytes().endswith(mp3_plain))
                self.assertEqual(m4a_path.read_bytes(), m4a_plain)

                mp3_json = json.loads(mp3_path.with_name(f"{mp3_path.name}.json").read_text(encoding="utf-8"))
                self.assertEqual(mp3_json["mark"], "回访")
                self.assertNotIn("NEVER", json.dumps(mp3_json))
                self.assertNotIn("encryptInfo", json.dumps(mp3_json))

                # Deep verify must pass using disk_sha1 even though ID3v2.3 changed mp3 bytes
                svc.enqueue_verify(tid, verify_mode="deep")
                self.assertTrue(svc.run_next_job_sync())
                vrep = svc.get_verify_report(tid)["report"]
                self.assertEqual(vrep["okCount"], 2)
                self.assertEqual(vrep["missingCount"], 0)
                self.assertEqual(vrep["mismatchCount"], 0)

                # Doubly deleted (local missing + cloud 50202) auto-prunes on verify
                mp3_path.unlink()
                deleted_ids.add("rec_mp3_1")
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                vrep2 = svc.get_verify_report(tid)["report"]
                self.assertEqual(vrep2["prunedDeletedCount"], 1)
                self.assertEqual(vrep2["missingCount"], 0)
                self.assertEqual(vrep2["items"], [])

                # Locally deleted while still on cloud -> missing -> repair redownload succeeds
                m4a_path.unlink()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                vrep3 = svc.get_verify_report(tid)["report"]
                self.assertEqual(vrep3["missingCount"], 1)
                svc.enqueue_repair(tid, [{"itemId": "rec_m4a_2", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(m4a_path.read_bytes(), m4a_plain)
            finally:
                svc.close()

    def test_recorder_list_dedup_truncation_and_repair_metadata_restore(self) -> None:
        # 1. list_recordings_ex deduplicates overlapping offset pages and flags max_pages truncation
        class _PagingClient:
            def __init__(self, pages: list[list[dict[str, Any]]]) -> None:
                self.pages = pages
                self.calls = 0

            def get_json(self, _path: str, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
                batch = self.pages[self.calls] if self.calls < len(self.pages) else []
                self.calls += 1
                return 200, {"code": 0, "data": {"list": batch}}

        p_items = [
            {"id": "a", "name": "a.mp3_1_0_1000_1000", "size": 10},
            {"id": "b", "name": "b.mp3_2_0_2000_2000", "size": 20},
            {"id": "c", "name": "c.mp3_3_0_3000_3000", "size": 30},
        ]
        dedup_client = _PagingClient([[p_items[0], p_items[1]], [p_items[1], p_items[2]], []])
        items, truncated = recorder.list_recordings_ex(dedup_client, limit=2, max_pages=5)
        self.assertEqual([it["id"] for it in items], ["a", "b", "c"])
        self.assertFalse(truncated)

        trunc_client = _PagingClient([[p_items[0], p_items[1]], [p_items[1], p_items[2]]])
        items_trunc, is_trunc = recorder.list_recordings_ex(trunc_client, limit=2, max_pages=1)
        self.assertEqual([it["id"] for it in items_trunc], ["a", "b"])
        self.assertTrue(is_trunc)

        # 2. Repair with audioTagBackfillMp3 + metadataSidecar restores full cloud metadata & original sizeBytes
        #    and truncated sync does NOT mark missing historical items as cloud_deleted.
        mp3_plain = b"\xff\xfb\x90\x00" + b"R" * 4096
        mp3_sha = hashlib.sha1(mp3_plain).hexdigest()
        rc4_key = os.urandom(16)
        mp3_ct = crypto_openssl.Rc4Stream(rc4_key).update(mp3_plain)
        raw_cloud_item = {
            "id": "rec_call_full",
            "ver": "1",
            "sha1": mp3_sha,
            "size": len(mp3_plain),
            "name": "Bob(13900000000)_20261211120000.mp3_42_1_1796961600000_1796961655000",
            "extraInfo": json.dumps({"mark": "合同确认", "appType": 0, "encryptInfo": {"leak": "NO"}}),
        }

        class _FakeRepairClient:
            def __init__(self, session: dict[str, Any], _cb: Any = None) -> None:
                self.session = session

            def common_check(self) -> dict[str, Any]:
                return {"http": 200, "code": 0}

            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
                if path.startswith("/status/lite/profile"):
                    return 200, {"code": 0, "data": {"nickname": "补拉测试账号"}}
                if path.startswith("/status/lite/alldetail"):
                    return 200, {"code": 0, "data": {"used": 0, "totalQuota": 1000}}
                if path.startswith("/mic/keybag/v1/getEncInfo"):
                    return 200, {"code": 0, "data": {"e2eeStatus": "close"}}
                if path.startswith("/sfs/ns/recorder/dir/0/list"):
                    return 200, {"code": 0, "data": {"list": [raw_cloud_item]}}
                if "/sfs/ns/recorder/file/rec_call_full/block/storage" in path:
                    return 200, {
                        "code": 0,
                        "data": {
                            "kss": {
                                "secure_key": rc4_key.hex(),
                                "blocks": [{"sha1": mp3_sha, "size": len(mp3_plain), "urls": ["https://c.xmssdn.micloud.mi.com/call"]}],
                            }
                        },
                    }
                raise AssertionError(f"unexpected path: {path}")

            def open_download_stream(self, _url: str, **_kwargs: Any) -> Any:
                return _make_fake_response(mp3_ct)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _FakeRepairClient(s, cb),
                start_scheduler=False,
                retry_backoff_sec=0.0,
                start_realtime=False,
            )
            try:
                acct = svc._finalize_login(
                    {"userId": "100010002", "deviceId": "wb_rec2", "accountCookies": {"passToken": "p"}, "cloudCookies": {"serviceToken": "s"}},
                    None,
                )
                aid = acct["accountId"]
                tid = svc.save_task(
                    {
                        "name": "通话补拉测试",
                        "accountId": aid,
                        "taskType": "recorder",
                        "targetDir": "/nas/pool0/u10001/data/通话",
                        "selectedCategories": ["phonecall"],
                        "dirPreset": "category_flat",
                        "metadataSidecar": True,
                        "audioTagBackfillMp3": True,
                        "schedule": "manual",
                        "enabled": True,
                    }
                )["task"]["id"]

                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())

                mp3_path = pool_mount / "u10001" / "data" / "通话" / "通话录音" / "Bob(13900000000)_20261211120000.mp3"
                sidecar_path = mp3_path.with_name(f"{mp3_path.name}.json")
                initial_bytes = mp3_path.read_bytes()
                initial_sha1 = hashlib.sha1(initial_bytes).hexdigest()
                initial_json = json.loads(sidecar_path.read_text(encoding="utf-8"))
                self.assertEqual(initial_json["contactName"], "Bob")
                self.assertEqual(initial_json["phoneNumber"], "13900000000")
                self.assertEqual(initial_json["durationSec"], 42)
                self.assertEqual(initial_json["mark"], "合同确认")
                self.assertEqual(initial_json["sizeBytes"], len(mp3_plain))

                # Delete both local audio and sidecar, then repair via redownload
                mp3_path.unlink()
                sidecar_path.unlink()
                svc.enqueue_repair(tid, [{"itemId": "rec_call_full", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())

                repaired_bytes = mp3_path.read_bytes()
                self.assertEqual(repaired_bytes, initial_bytes)
                self.assertEqual(hashlib.sha1(repaired_bytes).hexdigest(), initial_sha1)
                repaired_json = json.loads(sidecar_path.read_text(encoding="utf-8"))
                self.assertEqual(repaired_json["contactName"], "Bob")
                self.assertEqual(repaired_json["phoneNumber"], "13900000000")
                self.assertEqual(repaired_json["durationSec"], 42)
                self.assertEqual(repaired_json["mark"], "合同确认")
                self.assertEqual(repaired_json["uploadedAtMs"], 1796961655000)
                self.assertEqual(repaired_json["sizeBytes"], len(mp3_plain))
                self.assertNotIn("encryptInfo", json.dumps(repaired_json))

                # Truncated list_recordings_ex must NOT mark existing rows cloud_deleted
                orig_list_ex = service.list_recordings_ex
                try:
                    service.list_recordings_ex = lambda *_a, **_kw: ([], True)  # type: ignore[assignment]
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                finally:
                    service.list_recordings_ex = orig_list_ex  # type: ignore[assignment]
                row_after = svc._get_ledger(aid).get_synced_item(tid, "rec_call_full")
                self.assertIsNotNone(row_after)
                self.assertFalse(bool(row_after.get("cloudDeleted")))
            finally:
                svc.close()

    def test_recorder_staging_cleanup_and_extreme_timestamp_fallback(self) -> None:
        # 1. cleanup_stale_staging and purge_staging_parts remove .json.tmp / .id3.tmp and empty staging dir
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging = root / gallery.TEMP_STAGING_DIR_NAME
            staging.mkdir()
            (staging / "call.mp3.json.tmp").write_bytes(b"{}")
            (staging / "call.mp3.id3.tmp").write_bytes(b"ID3")
            removed_stale = gallery.cleanup_stale_staging_dirs(root)
            self.assertEqual(removed_stale, 2)
            self.assertFalse(staging.exists())

            staging.mkdir()
            (staging / "call2.mp3.json.tmp").write_bytes(b"{}")
            (staging / "call2.mp3.id3.tmp").write_bytes(b"ID3")
            removed_purge = gallery.purge_staging_parts(root)
            self.assertEqual(removed_purge, 2)
            self.assertFalse(staging.exists())

        # 2. Out-of-range timestamps fall back cleanly to 1970-01 instead of raising ValueError
        self.assertEqual(
            paths.compute_recorder_rel_path("category_ym", "phonecall", "a.mp3", 999_999_999_999_999),
            ("通话录音", "1970-01", "a.mp3"),
        )
        self.assertEqual(
            paths.compute_target_rel_path("album_ym", "相机", "a.jpg", 999_999_999_999_999),
            ("相机", "1970", "01", "a.jpg"),
        )

    def test_drive_api_tree_resolution_privacy_filter_and_zero_byte(self) -> None:
        import drive

        # Path sanitization rules
        self.assertEqual(paths.sanitize_drive_filename(".gitignore", "f1", is_root_child=True), ".gitignore")
        self.assertTrue(paths.sanitize_drive_segment("_history", "d1", is_root_child=True).startswith("_history_"))
        self.assertEqual(paths.sanitize_drive_segment("_history", "d1", is_root_child=False), "_history")
        self.assertTrue(paths.sanitize_drive_segment("CON", "d2", is_root_child=True).startswith("CON_"))
        for name in ("CON.txt", "LPT1.log", "COM¹.dat"):
            safe_dir = paths.sanitize_drive_segment(name, "d2", is_root_child=True)
            safe_file = paths.sanitize_drive_filename(name, "f2", is_root_child=True)
            self.assertNotEqual(safe_dir.split(".", 1)[0].casefold(), name.split(".", 1)[0].casefold())
            self.assertNotEqual(safe_file.split(".", 1)[0].casefold(), name.split(".", 1)[0].casefold())
        self.assertTrue(paths.sanitize_drive_filename(".xmhub-bad", "f2", is_root_child=True).startswith(".xmhub-bad_"))

        # Tree resolution & privacy/deleted/cycle filtering
        nodes = [
            {"id": "d_root", "parentId": "0", "type": "folder", "name": "工作", "status": "normal", "privacyStatus": "NORMAL"},
            {"id": "d_sub", "parentId": "d_root", "type": "folder", "name": "2026", "status": "normal", "privacyStatus": "NORMAL"},
            {"id": "d_priv", "parentId": "0", "type": "folder", "name": "私密", "status": "normal", "privacyStatus": "PRIVACY"},
            {"id": "d_del", "parentId": "0", "type": "folder", "name": "已删", "status": "deleted", "privacyStatus": "NORMAL"},
            {"id": "d_cyc_a", "parentId": "d_cyc_b", "type": "folder", "name": "A", "status": "normal", "privacyStatus": "NORMAL"},
            {"id": "d_cyc_b", "parentId": "d_cyc_a", "type": "folder", "name": "B", "status": "normal", "privacyStatus": "NORMAL"},
        ]
        folder_map = {n["id"]: n for n in nodes}
        segs, top = drive.resolve_drive_tree_rel_path(
            {"id": "f1", "parentId": "d_sub", "type": "file", "name": "报告.pdf", "status": "normal", "privacyStatus": "NORMAL"},
            folder_map,
        )
        self.assertEqual(segs, ("工作", "2026", "报告.pdf"))
        self.assertEqual(top, "d_root")
        self.assertEqual(
            drive.resolve_drive_tree_rel_path(
                {"id": "f_root", "parentId": "0", "type": "file", "name": "readme.txt", "status": "normal", "privacyStatus": "NORMAL"},
                folder_map,
            ),
            (("readme.txt",), ""),
        )
        for bad_node in (
            {"id": "f_p", "parentId": "d_priv", "type": "file", "name": "a.txt", "status": "normal", "privacyStatus": "NORMAL"},
            {"id": "f_p2", "parentId": "0", "type": "file", "name": "b.txt", "status": "normal", "privacyStatus": "PRIVACY"},
            {"id": "f_d", "parentId": "d_del", "type": "file", "name": "c.txt", "status": "normal", "privacyStatus": "NORMAL"},
            {"id": "f_o", "parentId": "missing", "type": "file", "name": "d.txt", "status": "normal", "privacyStatus": "NORMAL"},
            {"id": "f_c", "parentId": "d_cyc_a", "type": "file", "name": "e.txt", "status": "normal", "privacyStatus": "NORMAL"},
        ):
            self.assertEqual(drive.resolve_drive_tree_rel_path(bad_node, folder_map), (None, ""))

        # Root summary + zero-byte commit
        class _FakeClient:
            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if "/folders/children" in path:
                    return 200, {
                        "code": 0,
                        "data": {
                            "hasMore": False,
                            "records": [
                                {"id": "d1", "parentId": "0", "type": "folder", "name": "文档", "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1700000000000},
                                {"id": "d_priv", "parentId": "0", "type": "folder", "name": "隐藏", "status": "normal", "privacyStatus": "PRIVACY"},
                                {"id": "f_root", "parentId": "0", "type": "file", "name": "notes.txt", "status": "normal", "privacyStatus": "NORMAL"},
                            ],
                        },
                    }
                return 404, {"code": 404}

        summary = drive.list_drive_root_summary(_FakeClient())  # type: ignore[arg-type]
        self.assertEqual(len(summary["folders"]), 1)
        self.assertEqual(summary["folders"][0]["folderId"], "d1")
        self.assertEqual(summary["rootFileCount"], 1)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)
            dest = data_dir / "drv"
            res = drive.download_drive_file(
                _FakeClient(),  # type: ignore[arg-type]
                file_id="empty_1",
                expected_sha1=drive.EMPTY_SHA1,
                expected_size=0,
                modify_time_ms=1700000000000,
                micloud_keys={},
                sandbox=sandbox,
                dest_dir=dest,
                final_filename="empty.txt",
            )
            self.assertEqual(res["status"], "downloaded")
            self.assertEqual((dest / "empty.txt").read_bytes(), b"")
            res2 = drive.download_drive_file(
                _FakeClient(),  # type: ignore[arg-type]
                file_id="empty_1",
                expected_sha1=drive.EMPTY_SHA1,
                expected_size=0,
                modify_time_ms=1700000000000,
                micloud_keys={},
                sandbox=sandbox,
                dest_dir=dest,
                final_filename="empty.txt",
            )
            self.assertEqual(res2["status"], "skipped_duplicate")

    def test_drive_sibling_namespace_and_incremental_rename_stability(self) -> None:
        import drive

        def folder(nid: str, name: str, parent: str = "0") -> dict[str, Any]:
            return {"id": nid, "parentId": parent, "type": "folder", "name": name,
                    "status": "normal", "privacyStatus": "NORMAL"}

        def file(nid: str, parent: str, name: str = "same.txt") -> dict[str, Any]:
            return {"id": nid, "parentId": parent, "type": "file", "name": name,
                    "status": "normal", "privacyStatus": "NORMAL", "size": 0, "sha1": drive.EMPTY_SHA1}

        long_name = "长" * 100
        pairs = [
            ("exact", "同名", "同名"),
            ("clean", "A:B", "A?B"),
            ("long", long_name + "甲", long_name + "乙"),
            ("case", "Docs", "docs"),
            ("dots", "trail.", "trail "),
            ("nfc", "Café", "Cafe\u0301"),
            ("nested", "子:目录", "子?目录"),
            ("device", "CON.txt", "CON.txt"),
        ]
        folders = [folder("parent", "父目录"), folder("stable_z", "普通"), folder("dir_file", "占用")]
        files = [file("stable_file", "stable_z"), file("dir_child", "dir_file"), file("root_file", "0", "占用")]
        for prefix, a, b in pairs:
            parent = "parent" if prefix == "nested" else "0"
            # IDs deliberately share the same tail and each file has identical contents.
            for side, name in (("a", a), ("b", b)):
                nid = f"{prefix}_{side}_same_tail"
                folders.append(folder(nid, name, parent))
                files.append(file(nid + "_file", nid))
        suffix_name = "同名_" + hashlib.sha256(b"exact_b_same_tail").hexdigest()[:12]
        folders.append(folder("literal", suffix_name))
        files.extend([file("literal_file", "literal"), file("leaf_a", "parent", "SAME.TXT"),
                      file("leaf_b", "parent", "same.txt"), file("long_leaf_a", "parent", long_name + "甲.txt"),
                      file("long_leaf_b", "parent", long_name + "乙.txt"),
                      file("fallback1", "0", "occupied.txt"),
                      file("literal_collision", "0", "occupied_lback1.txt")])

        state = {"nodes": folders + files, "token": 1}

        class Client:
            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if "/records/sync" in path:
                    return 200, {"code": 0, "data": {"hasMore": False, "syncToken": str(state["token"]),
                                                     "list": state["nodes"]}}
                raise AssertionError(path)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            data = pool / "u100" / "data"
            data.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(root / "state", sandbox,
                client_factory=lambda *_a: Client(), start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0)
            try:
                aid = "acct_namespace"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "fixture", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "fixture", "cloudCookies": {"serviceToken": "fixture"}}
                tid = svc.save_task({"name": "namespace", "accountId": aid, "taskType": "drive",
                    "targetDir": "/nas/pool0/u100/data/namespace", "driveScope": "all", "schedule": "manual"})["task"]["id"]
                book = svc._get_ledger(aid)
                # Simulate an existing legacy task whose directory already contains an unrelated file.
                with svc._lock:
                    svc._tasks[tid]["targetDirPendingEmptyCheck"] = False
                (data / "namespace").mkdir(exist_ok=True)
                (data / "namespace/occupied.txt").write_bytes(b"unrelated-local-file")

                def sync() -> dict[str, str]:
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    run = book.list_runs(task_id=tid, limit=1)[0]
                    self.assertEqual(run["status"], "succeeded", run)
                    self.assertEqual(run["failedCount"], 0, run)
                    return {r["itemId"]: r["relPath"] for r in book.iter_synced_items(tid)}

                first = sync()
                self.assertEqual(len(first), len(files))
                self.assertEqual(len({tuple(unicodedata.normalize("NFC", seg).casefold() for seg in p.split("/"))
                                      for p in first.values()}), len(files), first)
                self.assertEqual(first["stable_file"], "普通/same.txt")
                self.assertEqual(first["literal_file"], suffix_name + "/same.txt")
                self.assertEqual(first["literal_collision"], "occupied_lback1.txt")
                self.assertNotEqual(first["fallback1"], first["literal_collision"])
                self.assertEqual((data / "namespace/occupied.txt").read_bytes(), b"unrelated-local-file")
                self.assertTrue(first["long_leaf_a"].endswith(".txt"))
                self.assertTrue(first["long_leaf_b"].endswith(".txt"))
                self.assertEqual(first["leaf_a"].split("/")[0], "父目录")
                for prefix, _, _ in pairs:
                    a = first[f"{prefix}_a_same_tail_file"].rsplit("/", 1)[0]
                    b = first[f"{prefix}_b_same_tail_file"].rsplit("/", 1)[0]
                    self.assertNotEqual(a.casefold(), b.casefold(), prefix)
                for rel in first.values():
                    self.assertTrue((data / "namespace" / rel).is_file(), rel)
                    for seg in rel.split("/"):
                        self.assertLessEqual(len(seg.encode("utf-8")), 255)
                        self.assertNotIn(seg.split(".", 1)[0].upper(), {"CON", "LPT1"})
                self.assertNotEqual(first["root_file"].casefold(), first["dir_child"].split("/")[0].casefold())

                # Adding a lower-ID sibling cannot steal the first assignment.
                state.update(nodes=[folder("stable_a", "普通"), file("new_file", "stable_a"),
                                    file("fallback_literal", "0", first["fallback1"])], token=2)
                second = sync()
                self.assertEqual(second["stable_file"], first["stable_file"])
                self.assertNotEqual(second["new_file"], second["stable_file"])
                self.assertEqual(second["fallback1"], first["fallback1"])
                self.assertNotEqual(second["fallback_literal"], first["fallback1"])
                # Rename only the colliding sibling; all unaffected mappings stay put.
                state.update(nodes=[folder("stable_a", "改名")], token=3)
                third = sync()
                self.assertEqual(third["new_file"], "改名/same.txt")
                self.assertEqual({k: third[k] for k in first}, first)
                # Non-recycled reservation when the renamed node moves away.
                state.update(nodes=[folder("stable_b", "普通"), file("third_file", "stable_b")], token=4)
                fourth = sync()
                self.assertEqual(fourth["stable_file"], first["stable_file"])
                self.assertNotEqual(fourth["third_file"], second["new_file"])

                # Restart, full refresh with a different list order, case-only rename.
                all_nodes = book.list_drive_nodes(tid)
                book.reset_task_cursors(tid)
                book.close()
                svc._ledgers.pop(aid)
                book = svc._get_ledger(aid)
                for node in all_nodes:
                    if node["id"] == "case_a_same_tail":
                        node["name"] = "DOCS"
                state.update(nodes=list(reversed(all_nodes)), token=5)
                self.assertEqual(sync(), fourth)
                # Deleting the original claimant does not promote a surviving sibling.
                state.update(nodes=[dict(folder("stable_z", "普通"), status="deleted")], token=6)
                fifth = sync()
                self.assertEqual(fifth["third_file"], fourth["third_file"])
                self.assertTrue((data / "namespace" / first["stable_file"]).is_file())
                # Renamed fallback file leaves a historical reservation, even
                # when the old physical path is no longer present after smart move.
                state.update(nodes=[file("fallback1", "0", "renamed_occupied.txt")], token=7)
                sixth = sync()
                self.assertEqual(sixth["fallback1"], "renamed_occupied.txt")
                state.update(nodes=[file("fallback_later", "0", first["fallback1"])], token=8)
                seventh = sync()
                self.assertNotEqual(seventh["fallback_later"], first["fallback1"])
            finally:
                svc.close()

    def test_drive_legacy_shared_paths_upgrade_and_retry(self) -> None:
        import drive

        def node(nid: str, parent: str, name: str, kind: str = "file") -> dict[str, Any]:
            return {"id": nid, "parentId": parent, "name": name, "type": kind,
                    "status": "normal", "privacyStatus": "NORMAL", "size": 0, "sha1": drive.EMPTY_SHA1}

        nodes = [node("d1", "0", "A:B", "folder"), node("d2", "0", "A?B", "folder"),
                 node("f1", "d1", "same.txt"), node("f2", "d2", "same.txt"),
                 node("normal", "0", "普通.txt"), node("retry_dir", "0", "当前", "folder"),
                 node("retry", "retry_dir", "retry.txt"),
                 node("old_leaf1", "0", "leaf:a.txt"), node("old_leaf2", "0", "leaf?a.txt"),
                 node("ud1", "0", "Update:A", "folder"), node("ud2", "0", "Update?A", "folder"),
                 node("uf1", "ud1", "old.txt"), node("uf2", "ud2", "old.txt"),
                 node("live_root", "0", "RetainedAlias.txt"), node("batch_nested", "retry_dir", "other.txt")]
        updated_bytes = b"new-version"
        updated_sha = hashlib.sha1(updated_bytes).hexdigest()
        changes = [node("d1", "0", "Renamed", "folder"), node("new_dir", "0", "Retired", "folder"),
                   node("new_child", "new_dir", "new.txt"), node("past_dir", "0", "Past", "folder"),
                   node("past_child", "past_dir", "new.txt"),
                   dict(node("uf1", "ud1", "old.txt"), size=len(updated_bytes), sha1=updated_sha)]
        class Client:
            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if "/records/sync" in path:
                    return 200, {"code": 0, "data": {"hasMore": False, "syncToken": "next", "list": changes}}
                if "/files/download" in path and '"uf1"' in urllib.parse.unquote(path):
                    return 200, {"code": 0, "data": {"downLoads": [{"kss": {
                        "secure_key": "", "blocks": [{"sha1": updated_sha, "urls": ["https://example.invalid/chunk"]}]
                    }}]}}
                raise AssertionError(path)

            def open_download_stream(self, _url: str, **_kw: Any) -> Any:
                return io.BytesIO(updated_bytes)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            data = pool / "u100" / "data"
            target = data / "legacy"
            target.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(root / "state", sandbox,
                client_factory=lambda *_a: Client(), start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0)
            try:
                aid = "acct_legacy"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "fixture", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "fixture", "cloudCookies": {"serviceToken": "fixture"}}
                tid = svc.save_task({"name": "legacy", "accountId": aid, "taskType": "drive",
                    "targetDir": "/nas/pool0/u100/data/legacy", "driveScope": "all", "schedule": "manual"})["task"]["id"]
                # This fixture simulates an already-initialized task from an older config.
                svc._tasks[tid].pop("targetDirPendingEmptyCheck", None)
                book = svc._get_ledger(aid)
                book.replace_drive_nodes(tid, nodes)
                book.set_cursor(tid, drive.DRIVE_SYNC_CURSOR_KEY, "old")
                old_paths = {"f1": "A_B/same.txt", "f2": "A_B/same.txt", "normal": "普通.txt",
                             "retired": "Retired", "past": "Past/old.txt", "old_leaf1": "leaf_a.txt",
                             "old_leaf2": "leaf_a__leaf2.txt", "uf1": "Update_A/old.txt",
                             "uf2": "Update_A/old.txt", "live_root": "RetainedAlias.txt",
                             "dead_alias": "RetainedAlias.txt", "batch_nested": "当前/other.txt"}
                # The legacy _choose_final_path suffix for old_leaf2 is its last 6 characters.
                for iid, rel in old_paths.items():
                    path = target / rel
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"")
                    book.record_synced_item(task_id=tid, item_id=iid, album_id="0", is_shared=False,
                        file_name=path.name, rel_path=rel, size_bytes=0, sha1=drive.EMPTY_SHA1,
                        media_type="file", date_taken_ms=0)
                book.mark_items_cloud_deleted(tid, ["retired", "past", "dead_alias"], deleted=True)
                book.record_failed_item(task_id=tid, item_id="retry", album_id="retry_dir", is_shared=False,
                    file_name="retry.txt", error_code="DOWNLOAD_FAILED", error_message="fixture", attempts=1,
                    item_json=json.dumps(dict(nodes[6], _relSegs=["过期目录", "retry.txt"])))
                # Re-open an actual pre-mapping SQLite schema; migration must be additive.
                book._conn.execute("DROP TABLE IF EXISTS drive_path_segments")
                book._conn.commit()
                book.close()
                svc._ledgers.pop(aid)
                book = svc._get_ledger(aid)
                self.assertEqual(book.journal_mode().lower(), "delete")
                before = book.iter_synced_items(tid)
                self.assertEqual(len(before), len(old_paths))
                self.assertEqual(book.get_cursor(tid, drive.DRIVE_SYNC_CURSOR_KEY), "old")

                # Without a cached tree a pure legacy repair may restore its
                # exclusive path, but must not prematurely create reservations.
                book.delete_drive_nodes(tid)
                (target / "普通.txt").unlink()
                (target / "当前/other.txt").unlink()
                svc.enqueue_repair(tid, [{"itemId": "normal", "action": "redownload"},
                                         {"itemId": "batch_nested", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue((target / "普通.txt").is_file())
                self.assertTrue((target / "当前/other.txt").is_file())
                self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["failedCount"], 0)
                self.assertEqual(book.list_drive_path_segments(tid), [])
                book.replace_drive_nodes(tid, nodes)
                # A non-shared repair must migrate the old ledger before recording a path.
                (target / "普通.txt").unlink()
                svc.enqueue_repair(tid, [{"itemId": "normal", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue((target / "普通.txt").is_file())
                self.assertTrue(any(r[3] == "Retired" for r in book.list_drive_path_segments(tid)))
                for nid, status, privacy in (("gone", "deleted", "NORMAL"), ("private", "normal", "PRIVATE"),
                                             ("unknown", "normal", "NORMAL")):
                    if nid != "unknown":
                        book.upsert_drive_nodes(tid, [dict(node(nid, "0", nid), status=status, privacyStatus=privacy)])
                    book.record_failed_item(task_id=tid, item_id=nid, album_id="0", is_shared=False,
                        file_name=nid, error_code="DOWNLOAD_FAILED", error_message="fixture", attempts=1,
                        item_json=json.dumps(node(nid, "0", nid)))

                book.upsert_drive_nodes(tid, [
                    node("unknown_parent_file", "absent_parent", "orphan"),
                    dict(node("deleted_parent", "0", "Deleted", "folder"), status="deleted"),
                    node("deleted_child", "deleted_parent", "file"),
                ])
                for nid in ("unknown_parent_file", "deleted_child"):
                    book.record_failed_item(task_id=tid, item_id=nid, album_id="0", is_shared=False,
                        file_name=nid, error_code="DOWNLOAD_FAILED", error_message="fixture", attempts=1,
                        item_json=json.dumps(node(nid, "0", nid)))

                # Destructive repair cannot act on one of two old shared path claims.
                svc.enqueue_repair(tid, [{"itemId": "f1", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["failedCount"], 1)
                self.assertTrue((target / "A_B/same.txt").is_file())

                # Old cache may contain whitespace around the parent ID.
                book.upsert_drive_nodes(tid, [node("retry", " retry_dir ", "retry.txt")])
                (target / "当前").mkdir(exist_ok=True)
                (target / "当前/retry.txt").write_bytes(b"unrelated")
                svc.enqueue_task(tid, mode="retry_failed", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                retry_rel = book.get_synced_item(tid, "retry")["relPath"]
                self.assertNotEqual(retry_rel, "当前/retry.txt")
                self.assertEqual((target / retry_rel).read_bytes(), b"")
                self.assertEqual((target / "当前/retry.txt").read_bytes(), b"unrelated")
                self.assertIn(("retry_dir", "retry", "\x00actual:" + Path(retry_rel).name, Path(retry_rel).name),
                              book.list_drive_path_segments(tid))
                self.assertFalse((target / "过期目录").exists())
                self.assertEqual({r["itemId"] for r in book.list_failed_items(tid)}, {"unknown", "unknown_parent_file"})

                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")
                mapped = {r["itemId"]: r["relPath"] for r in book.iter_synced_items(tid)}
                self.assertEqual(mapped["f1"], "Renamed/same.txt")
                self.assertNotEqual(mapped["f1"], mapped["f2"])
                self.assertTrue((target / mapped["f1"]).is_file())
                self.assertTrue((target / mapped["f2"]).is_file())
                self.assertTrue((target / "A_B/same.txt").is_file(), "shared legacy source must be retained")
                self.assertEqual(mapped["normal"], old_paths["normal"])
                self.assertEqual(mapped["old_leaf2"], old_paths["old_leaf2"])
                self.assertNotEqual(mapped["new_child"].split("/")[0], "Retired")
                self.assertNotEqual(mapped["past_child"].split("/")[0], "Past")
                self.assertTrue((target / "Retired").is_file())
                self.assertTrue((target / "Past/old.txt").is_file())
                self.assertEqual((target / mapped["uf1"]).read_bytes(), updated_bytes)
                self.assertEqual((target / mapped["uf2"]).read_bytes(), b"")
                self.assertEqual((target / "Update_A/old.txt").read_bytes(), b"")
                self.assertNotEqual(mapped["live_root"], mapped["dead_alias"])
                self.assertTrue((target / "RetainedAlias.txt").is_file())

                # The cached cloud parent changed, but copy-repair still targets
                # the physical root path recorded in synced_items.
                book.upsert_drive_nodes(tid, [node("normal", "d1", "普通.txt")])
                svc.enqueue_repair(tid, [{"itemId": "normal", "action": "copy"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["failedCount"], 0)
                copy_rel = book.get_synced_item(tid, "normal")["relPath"]
                self.assertNotIn("/", copy_rel)
                self.assertNotEqual(copy_rel, "普通.txt")
                self.assertTrue((target / copy_rel).is_file())
                self.assertIn(("0", "normal", "\x00actual:" + copy_rel, copy_rel), book.list_drive_path_segments(tid))
                self.assertFalse(any(r[0] == "d1" and r[1] == "normal" for r in book.list_drive_path_segments(tid)))

                # A full authoritative snapshot (unlike incremental retry)
                # can prove that a cached failure ID is missing.
                changes[:] = [n for n in book.list_drive_nodes(tid)
                              if n["id"] != "unknown_parent_file"]
                book.reset_task_cursors(tid)
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertFalse({"unknown", "unknown_parent_file"} & book.list_failed_item_ids(tid))
            finally:
                svc.close()

    def test_drive_legacy_directory_file_collision_and_hidden_repair(self) -> None:
        import drive

        def node(nid, parent, name, kind="file"):
            return {"id": nid, "parentId": parent, "name": name, "type": kind,
                    "status": "normal", "privacyStatus": "NORMAL", "size": 0, "sha1": drive.EMPTY_SHA1}

        for root_id, child_id in (("a", "z"), ("z", "a")):
            with self.subTest(root_id=root_id, child_id=child_id), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pool = root / "pool0"
                target = pool / "u100" / "data" / "legacy"
                # A legacy ledger can claim a root file name that SMB-equates
                # to a directory containing another backed-up file.
                nodes = [node("D", "0", "Docs", "folder"),
                         node(root_id, "0", "docs"), node(child_id, "D", "a.txt"),
                         node("H", "0", ".config", "folder"), node("hidden", "H", "prefs.txt")]

                class Client:
                    def send_auto_renewal(self):
                        return True

                    def get_json(self, path, **_kw):
                        if "/records/sync" in path:
                            return 200, {"code": 0, "data": {"list": nodes, "syncToken": "next", "hasMore": False}}
                        raise AssertionError(path)

                sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
                svc = service.MiCloudBackupService(root / "state", sandbox, client_factory=lambda *_a: Client(),
                                                   start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0)
                try:
                    aid = "acct_legacy"
                    svc._accounts_meta[aid] = {"userId": "100", "nickname": "fixture", "status": "ok"}
                    svc._sessions[aid] = {"userId": "100", "deviceId": "fixture", "cloudCookies": {"serviceToken": "fixture"}}
                    tid = svc.save_task({"name": "legacy", "accountId": aid, "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/legacy", "driveScope": "all", "schedule": "manual"})["task"]["id"]
                    svc._tasks[tid].pop("targetDirPendingEmptyCheck", None)
                    (target / "Docs").mkdir(parents=True)
                    (target / "Docs/a.txt").write_bytes(b"")
                    (target / "Docs/local.txt").write_bytes(b"keep unrelated data")
                    book = svc._get_ledger(aid)
                    book.replace_drive_nodes(tid, nodes)
                    book.set_cursor(tid, drive.DRIVE_SYNC_CURSOR_KEY, "old")
                    for iid, rel in ((root_id, "docs"), (child_id, "Docs/a.txt")):
                        book.record_synced_item(task_id=tid, item_id=iid, album_id="0", is_shared=False,
                            file_name=Path(rel).name, rel_path=rel, size_bytes=0, sha1=drive.EMPTY_SHA1,
                            media_type="file", date_taken_ms=0)

                    # Repair can be the first operation after upgrading.
                    svc.enqueue_repair(tid, [{"itemId": child_id, "action": "copy"}])
                    self.assertTrue(svc.run_next_job_sync())
                    conflicts = book.list_drive_path_segments(tid)
                    self.assertFalse(any(r[0] == root_id for r in conflicts), conflicts)
                    self.assertIn(("0", "D", "docs", "Docs"), conflicts)
                    self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["failedCount"], 0)
                    self.assertTrue((target / "Docs/a.txt").is_file())

                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")
                    mapped = {r["itemId"]: r["relPath"] for r in book.iter_synced_items(tid)}
                    self.assertEqual(mapped[child_id], "Docs/a.txt")
                    self.assertNotEqual(paths.drive_smb_name_key(mapped[root_id]), "docs")
                    self.assertTrue((target / mapped[root_id]).is_file())
                    self.assertEqual((target / "Docs/local.txt").read_bytes(), b"keep unrelated data")
                    self.assertEqual((target / mapped[child_id]).read_bytes(), b"")

                    hidden = target / mapped["hidden"]
                    self.assertEqual(hidden.parent.name, ".config")
                    hidden.unlink()
                    hidden.parent.rmdir()
                    svc.enqueue_repair(tid, [{"itemId": "hidden", "action": "redownload"}])
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["failedCount"], 0)
                    self.assertTrue(hidden.is_file())
                finally:
                    svc.close()

    def test_drive_repair_prefix_requires_directory_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            book = ledger.AccountLedger(Path(tmp) / "test.db")
            try:
                book.reserve_drive_path_segments("t", [
                    ("0", "F", "docs", "Docs"), ("0", "D", "folder", "Folder"),
                    ("0", "D", "\x00actual:actual", "Actual"),
                    ("0", "unknown", "unknown", "Unknown"),
                    ("0", "\x00legacy:dir:1", "historic", "Historic"),
                    ("0", "\x00legacy:leaf:2", "leaf", "Leaf"),
                    ("0", "\x00legacy:3", "old", "Old"),
                    ("0", "\x00legacy:4", "uncertain", "Uncertain"),
                    ("0", "\x00legacy:5", "ambiguous", "Ambiguous"),
                ])
                claims = service._DrivePathClaims(book, "t", [
                    {"itemId": "child", "relPath": "Docs/a.txt"},
                    {"itemId": "historic", "relPath": "Historic/b.txt"},
                    {"itemId": "old", "relPath": "Old/c.txt"},
                    {"itemId": "leaf", "relPath": "Leaf/d.txt"},
                    {"itemId": "ambiguous", "relPath": "Ambiguous"},
                    {"itemId": "ambiguous_child", "relPath": "Ambiguous/e.txt"},
                    {"itemId": "unknown", "relPath": "Unknown/f.txt"},
                ])
                folder_ids = {"D"}
                self.assertEqual(claims.parent_for_prefix(("folder",), folder_ids), "D")
                self.assertEqual(claims.parent_for_prefix(("historic",), folder_ids), "\x00legacy:dir:1")
                self.assertEqual(claims.parent_for_prefix(("old",), folder_ids), "\x00legacy:3")
                for prefix in ("docs", "actual", "unknown", "leaf", "uncertain", "ambiguous"):
                    self.assertIsNone(claims.parent_for_prefix((prefix,), folder_ids), prefix)
                # Even in the absence of directory reservations, an old file
                # cannot take the name of its historical sibling directory.
                pure_legacy = service._DrivePathClaims(book, "old_task", [
                    {"itemId": "child", "relPath": "Docs/a.txt"},
                    {"itemId": "F", "relPath": "docs"}], persist_reservations=False)
                self.assertFalse(pure_legacy.allows("0", "F", (), Path("docs")))
            finally:
                book.close()

    def test_drive_reservation_reconciliation_and_invalid_device_name(self) -> None:
        import drive
        from hub.security import validate_subfolder_name

        def node(nid, parent, name, kind="file"):
            return {"id": nid, "parentId": parent, "name": name, "type": kind,
                    "status": "normal", "privacyStatus": "NORMAL"}
        with tempfile.TemporaryDirectory() as tmp:
            book = ledger.AccountLedger(Path(tmp) / "test.db")
            try:
                nodes = [node("A", "0", "Docs", "folder"), node("B", "0", "Docs", "folder"),
                         node("fa", "A", "a.txt"), node("fb", "B", "b.txt")]
                old = [{"itemId": "fa", "relPath": "Docs/a.txt"}, {"itemId": "fb", "relPath": "Docs/b.txt"}]
                _, rows = drive.allocate_drive_path_segments(nodes, legacy_rows=old)
                # Evidence beats a clean-slate allocation: preserve a real
                # old directory even if a lower-ID sibling has the same name.
                preserved, _ = drive.allocate_drive_path_segments(nodes, legacy_rows=[old[1]])
                self.assertEqual(preserved["B"], "Docs")
                self.assertNotEqual(preserved["A"], "Docs")
                # Conversely, keep an old exclusive file if the conflicting
                # directory has no historical descendants.
                root_file = node("root_file", "0", "docs")
                preserved, _ = drive.allocate_drive_path_segments(
                    [*nodes, root_file], legacy_rows=[{"itemId": "root_file", "relPath": "docs"}])
                self.assertEqual(preserved["root_file"], "docs")
                self.assertNotEqual(paths.drive_smb_name_key(preserved["A"]), "docs")
                # An absent historical folder may have no recoverable cloud
                # ID, but must still reserve a directory slot, not a file slot.
                preserved, unknown_dir_rows = drive.allocate_drive_path_segments(
                    [root_file], legacy_rows=[{"itemId": "root_file", "relPath": "docs"},
                                              {"itemId": "unknown", "relPath": "Docs/old.txt"}])
                self.assertNotEqual(paths.drive_smb_name_key(preserved["root_file"]), "docs")
                self.assertTrue(any(r[1].startswith("\x00legacy:dir:") and r[3] == "Docs"
                                    for r in unknown_dir_rows), unknown_dir_rows)
                self.assertFalse(any(r[:2] == ("A", "fb") for r in rows), rows)
                self.assertTrue(any(r[0] == "A" and r[1].startswith("\x00legacy:") and r[3] == "b.txt" for r in rows))
                moved = [dict(n, parentId="A") if n["id"] == "fb" else n for n in nodes]
                moved.append(node("fc", "A", "b.txt"))
                segments_after_move, new_rows = drive.allocate_drive_path_segments(moved, rows)
                self.assertNotEqual(segments_after_move["fb"], "b.txt")
                self.assertNotEqual(segments_after_move["fc"], "b.txt")
                self.assertNotEqual(segments_after_move["fb"], segments_after_move["fc"])
                self.assertFalse(any(r[0] == "A" and r[1] in ("fb", "fc") and r[3] == "b.txt" for r in new_rows))
                # Simulate conflicting persisted rows using raw SQLite, not guarded API.
                book._conn.executemany("INSERT INTO drive_path_segments VALUES(?,?,?,?,?)",
                    [("t", "0", "a", "foo.txt", "foo.txt"), ("t", "0", "b", "foo.txt", "FOO.TXT")])
                book._conn.commit()
                raw_rows = lambda: [tuple(r) for r in book._conn.execute(
                    "SELECT parent_id, node_id, base_key, segment FROM drive_path_segments WHERE task_id='t' ORDER BY node_id")]
                original = raw_rows()
                self.assertEqual(len(book.list_drive_path_segments("t")), 1)
                self.assertEqual(raw_rows(), original)
                with self.assertRaises(ValueError):
                    book.reserve_drive_path_segments("t", [("0", "b", "foo.txt", "replacement.txt"),
                                                           ("0", "c", "foo.txt", "FOO.TXT")])
                self.assertEqual(raw_rows(), original, "rollback must preserve original conflicting rows")
                files = [node("a", "0", "foo.txt"), node("b", "0", "FOO.TXT")]
                segments = service._drive_segment_map(book, "t", files, [])
                self.assertNotEqual(segments["a"].casefold(), segments["b"].casefold())
                self.assertEqual(service._drive_segment_map(book, "t", files, []), segments)
                persisted = book.list_drive_path_segments("t")
                self.assertEqual({r[1]: r[3] for r in persisted}, segments)
                self.assertEqual(raw_rows(), persisted)
                with self.assertRaises(ValueError):
                    book.reserve_drive_path_segments("t", [("0", "c", "foo.txt", "FOO.TXT")])
                self.assertEqual(book.list_drive_path_segments("t"), persisted)
            finally:
                book.close()
        validate_subfolder_name(paths.sanitize_drive_segment("CON.\u200babc", "d2"))
        class StalledClient:
            def get_json(self, *_a, **_kw):
                return 200, {"code": 0, "data": {"list": [], "syncToken": "stalled", "hasMore": True}}
        _, _, truncated = drive.sync_drive_records_ex(StalledClient())
        self.assertTrue(truncated)

    def test_drive_force_repair_checks_reserved_name_before_read_or_write(self) -> None:
        import drive
        with tempfile.TemporaryDirectory() as tmp:
            pool = Path(tmp) / "pool0"
            dest = pool / "u100" / "data"
            dest.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            path = dest / "reserved.txt"
            for content in (b"", b"original"):
                path.write_bytes(content)
                for action in ("redownload", "overwrite"):
                    with self.subTest(content=content, action=action):
                        with self.assertRaises(auth.MiCloudError) as caught:
                            drive.download_drive_file(
                                object(), file_id="f1", expected_sha1=hashlib.sha1(content).hexdigest(),
                                expected_size=len(content), modify_time_ms=0, micloud_keys={}, sandbox=sandbox,
                                dest_dir=dest, final_filename=path.name, force_target_path=path,
                                repair_mode=action, path_allowed=lambda _: False,
                            )
                        self.assertEqual(caught.exception.code, "TARGET_NAME_CONFLICT")
                        self.assertEqual(path.read_bytes(), content)

    def test_drive_service_three_sync_modes_history_relocate_and_no_local_delete(self) -> None:
        import drive

        for sync_mode in ("smart", "append_only", "strict"):
            with self.subTest(sync_mode=sync_mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pool_mount = root / "pool0"
                data_dir = pool_mount / "u100" / "data"
                data_dir.mkdir(parents=True)
                state_dir = root / "state"
                sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

                v1_bytes = b"drive-content-v1-" * 20
                v2_bytes = b"drive-content-v2-modified-" * 20
                v1_sha1 = hashlib.sha1(v1_bytes).hexdigest()
                v2_sha1 = hashlib.sha1(v2_bytes).hexdigest()
                phase = {"step": 1, "fail_download": False}
                file_blobs = {v1_sha1: v1_bytes, v2_sha1: v2_bytes}

                class _FakeDriveClient:
                    def send_auto_renewal(self) -> bool:
                        return True

                    def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                        if "/drive/v2/user/records/sync" in path:
                            if phase["step"] == 1:
                                return 200, {
                                    "code": 0,
                                    "data": {
                                        "hasMore": False,
                                        "syncToken": "tok_1",
                                        "list": [
                                            {"id": "d1", "parentId": "0", "type": "folder", "name": "工作", "status": "normal", "privacyStatus": "NORMAL"},
                                            {"id": "d2", "parentId": "0", "type": "folder", "name": "归档", "status": "normal", "privacyStatus": "NORMAL"},
                                            {"id": "f1", "parentId": "d1", "type": "file", "name": "doc.txt", "size": len(v1_bytes), "sha1": v1_sha1, "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1700000000000},
                                        ],
                                    },
                                }
                            if phase["step"] == 2:
                                # Rename/move f1 to 归档/doc_moved.txt with same SHA-1
                                return 200, {
                                    "code": 0,
                                    "data": {
                                        "hasMore": False,
                                        "syncToken": "tok_2",
                                        "list": [
                                            {"id": "f1", "parentId": "d2", "type": "file", "name": "doc_moved.txt", "size": len(v1_bytes), "sha1": v1_sha1, "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1700000010000},
                                        ],
                                    },
                                }
                            if phase["step"] == 3:
                                # Modify f1 content in place
                                return 200, {
                                    "code": 0,
                                    "data": {
                                        "hasMore": False,
                                        "syncToken": "tok_3",
                                        "list": [
                                            {"id": "f1", "parentId": "d2", "type": "file", "name": "doc_moved.txt", "size": len(v2_bytes), "sha1": v2_sha1, "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1700000020000},
                                        ],
                                    },
                                }
                            # Step 4: delete f1 on cloud
                            return 200, {
                                "code": 0,
                                "data": {
                                    "hasMore": False,
                                    "syncToken": "tok_4",
                                    "list": [
                                        {"id": "f1", "parentId": "d2", "type": "file", "name": "doc_moved.txt", "size": len(v2_bytes), "sha1": v2_sha1, "status": "deleted", "privacyStatus": "NORMAL", "modifyTime": 1700000030000},
                                    ],
                                },
                            }
                        if "/drive/v2/user/files/download" in path:
                            if phase["fail_download"]:
                                return 500, {"code": 500, "description": "boom"}
                            cur_sha = v2_sha1 if phase["step"] >= 3 else v1_sha1
                            return 200, {
                                "code": 0,
                                "data": {
                                    "downLoads": [
                                        {
                                            "kss": {
                                                "secure_key": "",
                                                "blocks": [{"sha1": cur_sha, "urls": [f"https://example.invalid/{cur_sha}"]}],
                                            }
                                        }
                                    ]
                                },
                            }
                        return 404, {"code": 404}

                    def open_download_stream(self, url: str, **_kw: Any) -> Any:
                        import io

                        key = url.rsplit("/", 1)[-1]
                        return io.BytesIO(file_blobs[key])

                svc = service.MiCloudBackupService(
                    state_dir,
                    sandbox,
                    client_factory=lambda _s, _cb: _FakeDriveClient(),  # type: ignore[arg-type,return-value]
                    start_scheduler=False,
                    start_realtime=False,
                    retry_backoff_sec=0.0,
                )
                try:
                    aid = "acct_drv"
                    svc._accounts_meta[aid] = {"userId": "100", "nickname": "Test", "status": "ok"}
                    svc._sessions[aid] = {"userId": "100", "deviceId": "dev1", "cloudCookies": {"serviceToken": "tok"}}
                    target_logical = "/nas/pool0/u100/data/drv"
                    saved = svc.save_task(
                        {
                            "name": f"云盘-{sync_mode}",
                            "accountId": aid,
                            "taskType": "drive",
                            "targetDir": target_logical,
                            "driveScope": "all",
                            "driveSyncMode": sync_mode,
                            "schedule": "manual",
                        }
                    )
                    tid = saved["task"]["id"]

                    # Step 1: initial sync
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    p_old = data_dir / "drv" / "工作" / "doc.txt"
                    p_new = data_dir / "drv" / "归档" / "doc_moved.txt"
                    self.assertEqual(p_old.read_bytes(), v1_bytes)

                    # Step 2: rename/move with identical SHA-1 (zero network download)
                    phase["step"] = 2
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(p_new.read_bytes(), v1_bytes)
                    if sync_mode == "append_only":
                        self.assertEqual(p_old.read_bytes(), v1_bytes)
                    else:
                        self.assertFalse(p_old.exists())

                    # Step 3a (smart): failed download must NOT archive existing local file prematurely
                    phase["step"] = 3
                    hist_dir = data_dir / "drv" / paths.DRIVE_HISTORY_DIR_NAME
                    if sync_mode == "smart":
                        phase["fail_download"] = True
                        svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                        self.assertTrue(svc.run_next_job_sync())
                        self.assertEqual(p_new.read_bytes(), v1_bytes)
                        self.assertFalse(hist_dir.exists())
                        phase["fail_download"] = False
                        # Reset cursor so next sync re-sees step 3 modification
                        svc._get_ledger(aid).set_cursor(tid, "__drive_sync__", "tok_2")

                    # Step 3b: modify content succeeds
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(p_new.read_bytes(), v2_bytes)
                    if sync_mode in ("smart", "append_only"):
                        hist_files = list(hist_dir.rglob("*.txt"))
                        self.assertEqual(len(hist_files), 1)
                        self.assertEqual(hist_files[0].read_bytes(), v1_bytes)
                    else:
                        self.assertFalse(hist_dir.exists())

                    # Step 4: delete on cloud -> NEVER delete local file
                    phase["step"] = 4
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(p_new.read_bytes(), v2_bytes)
                    row = svc._get_ledger(aid).get_synced_item(tid, "f1")
                    self.assertIsNotNone(row)
                    self.assertTrue(bool(row.get("cloudDeleted")))
                finally:
                    svc.close()

    def test_drive_in_place_update_preserves_live_file_on_cancel_or_io_error_after_archive(self) -> None:
        for sync_mode in ("smart", "append_only"):
            for interrupt_kind in ("cancel", "io_error", "transient_io_error"):
                with self.subTest(sync_mode=sync_mode, interrupt_kind=interrupt_kind), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    pool_mount = root / "pool0"
                    data_dir = pool_mount / "u100" / "data"
                    data_dir.mkdir(parents=True)
                    state_dir = root / "state"
                    sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

                    v1_bytes = b"drive-live-v1-" * 20
                    v2_bytes = b"drive-live-v2-updated-" * 20
                    v1_sha1 = hashlib.sha1(v1_bytes).hexdigest()
                    v2_sha1 = hashlib.sha1(v2_bytes).hexdigest()
                    phase = {"step": 1}
                    file_blobs = {v1_sha1: v1_bytes, v2_sha1: v2_bytes}

                    class _FakeDriveClient:
                        def send_auto_renewal(self) -> bool:
                            return True

                        def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                            if "/drive/v2/user/records/sync" in path:
                                if phase["step"] == 1:
                                    return 200, {
                                        "code": 0,
                                        "data": {
                                            "hasMore": False,
                                            "syncToken": "tok_1",
                                            "list": [
                                                {"id": "d1", "parentId": "0", "type": "folder", "name": "工作", "status": "normal", "privacyStatus": "NORMAL"},
                                                {"id": "f1", "parentId": "d1", "type": "file", "name": "doc.txt", "size": len(v1_bytes), "sha1": v1_sha1, "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1700000000000},
                                            ],
                                        },
                                    }
                                return 200, {
                                    "code": 0,
                                    "data": {
                                        "hasMore": False,
                                        "syncToken": "tok_2",
                                        "list": [
                                            {"id": "f1", "parentId": "d1", "type": "file", "name": "doc.txt", "size": len(v2_bytes), "sha1": v2_sha1, "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1700000010000},
                                        ],
                                    },
                                }
                            if "/drive/v2/user/files/download" in path:
                                cur_sha = v2_sha1 if phase["step"] >= 2 else v1_sha1
                                return 200, {
                                    "code": 0,
                                    "data": {
                                        "downLoads": [
                                            {
                                                "kss": {
                                                    "secure_key": "",
                                                    "blocks": [{"sha1": cur_sha, "urls": [f"https://example.invalid/{cur_sha}"]}],
                                                }
                                            }
                                        ]
                                    },
                                }
                            return 404, {"code": 404}

                        def open_download_stream(self, url: str, **_kw: Any) -> Any:
                            import io

                            key = url.rsplit("/", 1)[-1]
                            return io.BytesIO(file_blobs[key])

                    svc = service.MiCloudBackupService(
                        state_dir,
                        sandbox,
                        client_factory=lambda _s, _cb: _FakeDriveClient(),  # type: ignore[arg-type,return-value]
                        start_scheduler=False,
                        start_realtime=False,
                    )
                    try:
                        aid = "acct_drv"
                        svc._accounts_meta[aid] = {"userId": "100", "nickname": "Test", "status": "ok"}
                        svc._sessions[aid] = {"userId": "100", "deviceId": "dev1", "cloudCookies": {"serviceToken": "tok"}}
                        target_logical = "/nas/pool0/u100/data/drv"
                        saved = svc.save_task(
                            {
                                "name": f"云盘-{sync_mode}-{interrupt_kind}",
                                "accountId": aid,
                                "taskType": "drive",
                                "targetDir": target_logical,
                                "driveScope": "all",
                                "driveSyncMode": sync_mode,
                                "schedule": "manual",
                            }
                        )
                        tid = saved["task"]["id"]

                        # Step 1: initial sync writes v1
                        svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                        self.assertTrue(svc.run_next_job_sync())
                        live_path = data_dir / "drv" / "工作" / "doc.txt"
                        hist_dir = data_dir / "drv" / paths.DRIVE_HISTORY_DIR_NAME
                        self.assertEqual(live_path.read_bytes(), v1_bytes)
                        self.assertFalse(hist_dir.exists())

                        # Seed a pre-existing history file from an earlier version to verify it stays untouched
                        prior_hist_bytes = b"drive-content-v0-previous"
                        prior_hist_path = hist_dir / "工作" / "doc.20250101_000000.txt"
                        prior_hist_path.parent.mkdir(parents=True, exist_ok=True)
                        prior_hist_path.write_bytes(prior_hist_bytes)

                        # Step 2: interrupt right after _archive_before_commit, before _publish_verified_file
                        phase["step"] = 2
                        orig_archive = service.archive_drive_file_to_history
                        orig_publish = gallery._publish_verified_file
                        hook_state = {"archive_calls": 0, "publish_attempts": 0, "interrupted": False}

                        def _archive_wrapper(*args: Any, **kwargs: Any) -> Path:
                            dst = orig_archive(*args, **kwargs)
                            hook_state["archive_calls"] += 1
                            if interrupt_kind == "cancel" and not hook_state["interrupted"]:
                                hook_state["interrupted"] = True
                                ce = kwargs.get("cancel_event")
                                if ce is not None:
                                    ce.set()
                            return dst

                        def _publish_wrapper(source: Path, target: Path, *args: Any, **kwargs: Any) -> None:
                            if target == live_path and hook_state["archive_calls"] > 0:
                                hook_state["publish_attempts"] += 1
                                if interrupt_kind == "io_error":
                                    hook_state["interrupted"] = True
                                    raise OSError(errno.EIO, "simulated publish I/O error")
                                if interrupt_kind == "transient_io_error" and hook_state["publish_attempts"] == 1:
                                    hook_state["interrupted"] = True
                                    raise OSError(errno.EIO, "simulated transient publish I/O error")
                            orig_publish(source, target, *args, **kwargs)

                        with (
                            mock.patch.object(service, "archive_drive_file_to_history", side_effect=_archive_wrapper),
                            mock.patch.object(gallery, "_publish_verified_file", side_effect=_publish_wrapper),
                        ):
                            svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                            self.assertTrue(svc.run_next_job_sync())

                        self.assertEqual(hook_state["archive_calls"], 1)
                        self.assertTrue(hook_state["interrupted"])

                        if interrupt_kind == "transient_io_error":
                            # Attempt 2 reused the verified v1 archive and atomically committed v2
                            self.assertEqual(hook_state["publish_attempts"], 2)
                            self.assertEqual(live_path.read_bytes(), v2_bytes)
                            row_after = svc._get_ledger(aid).get_synced_item(tid, "f1")
                            self.assertIsNotNone(row_after)
                            self.assertEqual(row_after.get("sha1"), v2_sha1)
                            hist_files_after = sorted(hist_dir.rglob("*.txt"))
                            self.assertEqual(len(hist_files_after), 2)
                            self.assertEqual(prior_hist_path.read_bytes(), prior_hist_bytes)
                            new_hist = [p for p in hist_files_after if p != prior_hist_path]
                            self.assertEqual(len(new_hist), 1)
                            self.assertEqual(new_hist[0].read_bytes(), v1_bytes)
                        else:
                            if interrupt_kind == "io_error":
                                self.assertEqual(hook_state["publish_attempts"], service.MAX_ITEM_ATTEMPTS)
                            # Live file must still exist with v1 bytes, consistent with ledger,
                            # and the uncommitted v1 archive must be rolled back without touching prior history
                            self.assertTrue(live_path.is_file())
                            self.assertEqual(live_path.read_bytes(), v1_bytes)
                            hist_files = sorted(hist_dir.rglob("*.txt"))
                            self.assertEqual(hist_files, [prior_hist_path])
                            self.assertEqual(prior_hist_path.read_bytes(), prior_hist_bytes)
                            row = svc._get_ledger(aid).get_synced_item(tid, "f1")
                            self.assertIsNotNone(row)
                            self.assertEqual(row.get("sha1"), v1_sha1)

                            # Step 3: recovery run succeeds and atomically replaces live file with v2,
                            # leaving exactly one v1 archive plus the untouched prior history file
                            svc._get_ledger(aid).set_cursor(tid, "__drive_sync__", "tok_1")
                            svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                            self.assertTrue(svc.run_next_job_sync())
                            self.assertEqual(live_path.read_bytes(), v2_bytes)
                            row_after = svc._get_ledger(aid).get_synced_item(tid, "f1")
                            self.assertIsNotNone(row_after)
                            self.assertEqual(row_after.get("sha1"), v2_sha1)
                            hist_files_after = sorted(hist_dir.rglob("*.txt"))
                            self.assertEqual(len(hist_files_after), 2)
                            self.assertEqual(prior_hist_path.read_bytes(), prior_hist_bytes)
                            new_hist = [p for p in hist_files_after if p != prior_hist_path]
                            self.assertEqual(len(new_hist), 1)
                            self.assertEqual(new_hist[0].read_bytes(), v1_bytes)
                    finally:
                        svc.close()

    def test_drive_in_place_update_preserves_local_edit_after_archive(self) -> None:
        for sync_mode in ("smart", "append_only"):
            for edit_window in ("after_archive", "during_exdev_copy"):
                with self.subTest(sync_mode=sync_mode, edit_window=edit_window), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    pool_mount = root / "pool0"
                    data_dir = pool_mount / "u100" / "data"
                    data_dir.mkdir(parents=True)
                    state_dir = root / "state"
                    sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

                    v1_bytes = b"drive-live-v1-" * 20
                    v2_bytes = b"drive-cloud-v2-updated-" * 20
                    local_edit_bytes = b"drive-local-user-saved-newer-" * 20
                    v1_sha1 = hashlib.sha1(v1_bytes).hexdigest()
                    v2_sha1 = hashlib.sha1(v2_bytes).hexdigest()
                    phase = {"step": 1}
                    file_blobs = {v1_sha1: v1_bytes, v2_sha1: v2_bytes}

                    class _FakeDriveClient:
                        def send_auto_renewal(self) -> bool:
                            return True

                        def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                            if "/drive/v2/user/records/sync" in path:
                                if phase["step"] == 1:
                                    return 200, {
                                        "code": 0,
                                        "data": {
                                            "hasMore": False,
                                            "syncToken": "tok_1",
                                            "list": [
                                                {"id": "d1", "parentId": "0", "type": "folder", "name": "工作", "status": "normal", "privacyStatus": "NORMAL"},
                                                {"id": "f1", "parentId": "d1", "type": "file", "name": "doc.txt", "size": len(v1_bytes), "sha1": v1_sha1, "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1700000000000},
                                            ],
                                        },
                                    }
                                return 200, {
                                    "code": 0,
                                    "data": {
                                        "hasMore": False,
                                        "syncToken": "tok_2",
                                        "list": [
                                            {"id": "f1", "parentId": "d1", "type": "file", "name": "doc.txt", "size": len(v2_bytes), "sha1": v2_sha1, "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1700000010000},
                                        ],
                                    },
                                }
                            if "/drive/v2/user/files/download" in path:
                                cur_sha = v2_sha1 if phase["step"] >= 2 else v1_sha1
                                return 200, {
                                    "code": 0,
                                    "data": {
                                        "downLoads": [
                                            {
                                                "kss": {
                                                    "secure_key": "",
                                                    "blocks": [{"sha1": cur_sha, "urls": [f"https://example.invalid/{cur_sha}"]}],
                                                }
                                            }
                                        ]
                                    },
                                }
                            return 404, {"code": 404}

                        def open_download_stream(self, url: str, **_kw: Any) -> Any:
                            import io

                            key = url.rsplit("/", 1)[-1]
                            return io.BytesIO(file_blobs[key])

                    svc = service.MiCloudBackupService(
                        state_dir,
                        sandbox,
                        client_factory=lambda _s, _cb: _FakeDriveClient(),  # type: ignore[arg-type,return-value]
                        start_scheduler=False,
                        start_realtime=False,
                    )
                    try:
                        aid = "acct_drv"
                        svc._accounts_meta[aid] = {"userId": "100", "nickname": "Test", "status": "ok"}
                        svc._sessions[aid] = {"userId": "100", "deviceId": "dev1", "cloudCookies": {"serviceToken": "tok"}}
                        target_logical = "/nas/pool0/u100/data/drv"
                        saved = svc.save_task(
                            {
                                "name": f"云盘-{sync_mode}-{edit_window}",
                                "accountId": aid,
                                "taskType": "drive",
                                "targetDir": target_logical,
                                "driveScope": "all",
                                "driveSyncMode": sync_mode,
                                "schedule": "manual",
                            }
                        )
                        tid = saved["task"]["id"]

                        # Step 1: initial sync writes v1
                        svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                        self.assertTrue(svc.run_next_job_sync())
                        live_path = data_dir / "drv" / "工作" / "doc.txt"
                        hist_dir = data_dir / "drv" / paths.DRIVE_HISTORY_DIR_NAME
                        self.assertEqual(live_path.read_bytes(), v1_bytes)

                        # Seed a pre-existing v0 archive to verify prior history stays untouched
                        prior_hist_bytes = b"drive-content-v0-previous"
                        prior_hist_path = hist_dir / "工作" / "doc.20250101_000000.txt"
                        prior_hist_path.parent.mkdir(parents=True, exist_ok=True)
                        prior_hist_path.write_bytes(prior_hist_bytes)

                        # Step 2: user saves a newer local version after archive finishes (either before
                        # direct replace or during the EXDEV temp-file copy fallback).
                        phase["step"] = 2
                        orig_archive = service.archive_drive_file_to_history
                        orig_replace = gallery.os.replace
                        orig_copy = gallery._copy_file_cancellable
                        hook_state = {"archive_calls": 0, "exdev_injected": False, "local_edited": False}

                        def _archive_wrapper(*args: Any, **kwargs: Any) -> Path:
                            dst = orig_archive(*args, **kwargs)
                            hook_state["archive_calls"] += 1
                            if edit_window == "after_archive" and not hook_state["local_edited"]:
                                hook_state["local_edited"] = True
                                live_path.write_bytes(local_edit_bytes)
                            return dst

                        def _replace_wrapper(src: Any, dst: Any) -> None:
                            if (
                                edit_window == "during_exdev_copy"
                                and Path(dst) == live_path
                                and not hook_state["exdev_injected"]
                            ):
                                hook_state["exdev_injected"] = True
                                raise OSError(errno.EXDEV, "simulated cross-device link")
                            orig_replace(src, dst)

                        def _copy_wrapper(src: Path, dst: Path, cancel_ev: Any) -> None:
                            orig_copy(src, dst, cancel_ev)
                            if (
                                edit_window == "during_exdev_copy"
                                and hook_state["exdev_injected"]
                                and dst.parent == live_path.parent
                                and not hook_state["local_edited"]
                            ):
                                hook_state["local_edited"] = True
                                live_path.write_bytes(local_edit_bytes)

                        with (
                            mock.patch.object(service, "archive_drive_file_to_history", side_effect=_archive_wrapper),
                            mock.patch.object(gallery.os, "replace", side_effect=_replace_wrapper),
                            mock.patch.object(gallery, "_copy_file_cancellable", side_effect=_copy_wrapper),
                        ):
                            svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                            self.assertTrue(svc.run_next_job_sync())

                        self.assertEqual(hook_state["archive_calls"], 1)
                        self.assertTrue(hook_state["local_edited"])
                        if edit_window == "during_exdev_copy":
                            self.assertTrue(hook_state["exdev_injected"])

                        # Sync must fail/defer with conflict without overwriting the user's new local file,
                        # and must keep both the v1 archive snapshot and prior v0 archive intact.
                        self.assertEqual(live_path.read_bytes(), local_edit_bytes)
                        ledger = svc._get_ledger(aid)
                        self.assertTrue(ledger.has_failed_item(tid, "f1", "REPAIR_TARGET_EXISTS"))
                        row = ledger.get_synced_item(tid, "f1")
                        self.assertIsNotNone(row)
                        self.assertEqual(row.get("sha1"), v1_sha1)

                        hist_files = sorted(hist_dir.rglob("*.txt"))
                        self.assertEqual(len(hist_files), 2)
                        self.assertEqual(prior_hist_path.read_bytes(), prior_hist_bytes)
                        new_hist = [p for p in hist_files if p != prior_hist_path]
                        self.assertEqual(len(new_hist), 1)
                        self.assertEqual(new_hist[0].read_bytes(), v1_bytes)

                        leftover_tmps = list(live_path.parent.glob(".xmhub-micloud-*.tmp"))
                        self.assertEqual(leftover_tmps, [])
                    finally:
                        svc.close()

    def test_drive_service_scope_filter_verify_cloud_deleted_and_repair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u100" / "data"
            data_dir.mkdir(parents=True)
            state_dir = root / "state"
            sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

            payload_keep = b"folder-work-file-bytes"
            sha_keep = hashlib.sha1(payload_keep).hexdigest()
            payload_root = b"root-file-bytes"
            sha_root = hashlib.sha1(payload_root).hexdigest()
            cloud_deleted = {"f_keep": False}

            class _FakeClient:
                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if "/drive/v2/user/records/sync" in path:
                        return 200, {
                            "code": 0,
                            "data": {
                                "hasMore": False,
                                "syncToken": "t1",
                                "list": [
                                    {"id": "d_work", "parentId": "0", "type": "folder", "name": "工作", "status": "normal", "privacyStatus": "NORMAL"},
                                    {"id": "d_other", "parentId": "0", "type": "folder", "name": "其他", "status": "normal", "privacyStatus": "NORMAL"},
                                    {"id": "f_keep", "parentId": "d_work", "type": "file", "name": "keep.txt", "size": len(payload_keep), "sha1": sha_keep, "status": "normal", "privacyStatus": "NORMAL"},
                                    {"id": "f_skip", "parentId": "d_other", "type": "file", "name": "skip.txt", "size": 5, "sha1": hashlib.sha1(b"12345").hexdigest(), "status": "normal", "privacyStatus": "NORMAL"},
                                    {"id": "f_root", "parentId": "0", "type": "file", "name": "root.txt", "size": len(payload_root), "sha1": sha_root, "status": "normal", "privacyStatus": "NORMAL"},
                                ],
                            },
                        }
                    if "/drive/v2/user/files/download" in path:
                        if "f_keep" in path and cloud_deleted["f_keep"]:
                            return 200, {"code": 20001, "data": {}}
                        if "f_keep" in path:
                            return 200, {"code": 0, "data": {"downLoads": [{"kss": {"secure_key": "", "blocks": [{"sha1": sha_keep, "urls": ["https://example.invalid/keep"]}]}}]}}
                        return 200, {"code": 0, "data": {"downLoads": [{"kss": {"secure_key": "", "blocks": [{"sha1": sha_root, "urls": ["https://example.invalid/root"]}]}}]}}
                    return 404, {"code": 404}

                def open_download_stream(self, url: str, **_kw: Any) -> Any:
                    import io

                    return io.BytesIO(payload_keep if url.endswith("/keep") else payload_root)

            svc = service.MiCloudBackupService(
                state_dir,
                sandbox,
                client_factory=lambda _s, _cb: _FakeClient(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_drv2"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "Test2", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev2", "cloudCookies": {"serviceToken": "tok"}}
                saved = svc.save_task(
                    {
                        "name": "指定文件夹云盘",
                        "accountId": aid,
                        "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/drv2",
                        "driveScope": "selected",
                        "selectedDriveFolderIds": ["d_work"],
                        "includeDriveRootFiles": True,
                        "driveSyncMode": "smart",
                        "schedule": "manual",
                    }
                )
                tid = saved["task"]["id"]
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue((data_dir / "drv2" / "工作" / "keep.txt").is_file())
                self.assertTrue((data_dir / "drv2" / "root.txt").is_file())
                self.assertFalse((data_dir / "drv2" / "其他" / "skip.txt").exists())

                # Remove root.txt locally and repair via redownload
                (data_dir / "drv2" / "root.txt").unlink()
                # Remove keep.txt locally and mark deleted on cloud -> verify auto-prunes it
                (data_dir / "drv2" / "工作" / "keep.txt").unlink()
                cloud_deleted["f_keep"] = True

                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                rep = svc.get_verify_report(tid)["report"]
                self.assertEqual(rep["prunedDeletedCount"], 1)
                self.assertEqual(rep["missingCount"], 1)
                self.assertEqual(rep["items"][0]["itemId"], "f_root")

                svc.enqueue_repair(tid, [{"itemId": "f_root", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((data_dir / "drv2" / "root.txt").read_bytes(), payload_root)

                # Changing scope resets cursor
                upd = svc.save_task(
                    {
                        "id": tid,
                        "name": "指定文件夹云盘",
                        "accountId": aid,
                        "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/drv2",
                        "driveScope": "all",
                        "driveSyncMode": "smart",
                        "schedule": "manual",
                    }
                )
                self.assertTrue(upd["cursorReset"])
            finally:
                svc.close()

    def test_mipush_multi_watermark_dispatches_gallery_and_drive_independently(self) -> None:
        # 1. XML parser extracts multiple watermarks and preserves ACK stripping
        xml = (
            b'<iq type="set" from="watermark@xiaomi.com" id="m1">'
            b'<watermark xmlns="xiaomi:watermark">'
            b'<item name="micloud.gallery.sync">101</item>'
            b'<item name="micloud.cloud.disk.sync">202</item>'
            b"</watermark></iq>"
        )
        iq_type, wms, ack = mipush.parse_watermarks_xml_and_build_ack(xml)
        self.assertEqual(iq_type, "set")
        self.assertEqual(wms["micloud.gallery.sync"], "101")
        self.assertEqual(wms["micloud.cloud.disk.sync"], "202")
        self.assertIsNotNone(ack)
        self.assertIn(b'type="ack"', ack or b"")
        self.assertNotIn(b"from=", ack or b"")

        # 2. Listener baseline vs change triggers only matching watermark
        seen: list[frozenset[str]] = []
        listener = mipush.MiPushAccountListener(
            account_id="a1",
            user_id="100",
            device_id="d1",
            token_getter=lambda: "tok",
            renew_fn=lambda: {"ok": False},
            on_watermark_change=lambda _aid, ch: seen.append(ch),
            on_auth_expired=lambda _aid: None,
        )
        ch_init = listener._handle_watermarks(
            "result",
            {"micloud.gallery.sync": "1", "micloud.cloud.disk.sync": "10"},
        )
        self.assertEqual(ch_init, frozenset())
        ch_drv = listener._handle_watermarks("set", {"micloud.cloud.disk.sync": "11"})
        self.assertEqual(ch_drv, frozenset({"micloud.cloud.disk.sync"}))

        # 2b. Enabling drive watermark later on an active gallery listener updates watched set in place
        created_listeners: list[Any] = []

        class _FakeLiveListener:
            def __init__(self, **_kw: Any) -> None:
                self.watched: frozenset[str] = frozenset(_kw.get("watched_watermarks") or ())
                self.started = False
                self.stopped = False
                created_listeners.append(self)

            def start(self) -> None:
                self.started = True

            def stop(self) -> None:
                self.stopped = True

            def is_alive(self) -> bool:
                return self.started and not self.stopped

            def snapshot(self) -> dict[str, Any]:
                return {"status": "connected", "lastEventAt": None}

            def set_watched_watermarks(self, wms: Any) -> None:
                self.watched = frozenset(wms)

        mgr = mipush.RealtimePushManager(
            on_watermark_trigger=lambda _aid, _wms: None,
            on_auth_expired=lambda _aid, _gen: None,
            listener_factory=lambda **kw: _FakeLiveListener(**kw),
        )
        base_spec = {
            "user_id": "100",
            "device_id": "d1",
            "session_gen": 1,
            "token_getter": lambda: "tok",
            "renew_fn": lambda: {"ok": False},
        }
        mgr.reconcile({"a1": {**base_spec, "watched_watermarks": frozenset({"micloud.gallery.sync"})}})
        self.assertEqual(len(created_listeners), 1)
        mgr.reconcile(
            {"a1": {**base_spec, "watched_watermarks": frozenset({"micloud.gallery.sync", "micloud.cloud.disk.sync"})}}
        )
        self.assertEqual(len(created_listeners), 1)
        self.assertFalse(created_listeners[0].stopped)
        self.assertEqual(
            created_listeners[0].watched,
            frozenset({"micloud.gallery.sync", "micloud.cloud.disk.sync"}),
        )
        mgr.close()

        # Also confirm real MiPushAccountListener baselines unwatched known watermark without triggering
        gal_only = mipush.MiPushAccountListener(
            account_id="a1",
            user_id="100",
            device_id="d1",
            token_getter=lambda: "tok",
            renew_fn=lambda: {"ok": False},
            on_watermark_change=lambda _aid, _ch: None,
            on_auth_expired=lambda _aid: None,
            watched_watermarks=frozenset({"micloud.gallery.sync"}),
        )
        self.assertEqual(
            gal_only._handle_watermarks("result", {"micloud.gallery.sync": "1", "micloud.cloud.disk.sync": "50"}),
            frozenset(),
        )
        gal_only.set_watched_watermarks(frozenset({"micloud.gallery.sync", "micloud.cloud.disk.sync"}))
        self.assertEqual(
            gal_only._handle_watermarks("set", {"micloud.cloud.disk.sync": "50"}),
            frozenset(),
        )
        self.assertEqual(
            gal_only._handle_watermarks("set", {"micloud.cloud.disk.sync": "51"}),
            frozenset({"micloud.cloud.disk.sync"}),
        )

        # 3. Service dispatches drive watermark ONLY to drive realtime tasks, not gallery
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u100" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_rt"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "RT", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                t_gal = svc.save_task(
                    {
                        "name": "实时相册",
                        "accountId": aid,
                        "taskType": "gallery",
                        "targetDir": "/nas/pool0/u100/data/g",
                        "selectedAlbumIds": ["1"],
                        "realtimeEnabled": True,
                        "schedule": "manual",
                    }
                )["task"]["id"]
                t_drv = svc.save_task(
                    {
                        "name": "实时云盘",
                        "accountId": aid,
                        "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/d",
                        "driveScope": "all",
                        "driveSyncMode": "smart",
                        "realtimeEnabled": True,
                        "schedule": "manual",
                    }
                )["task"]["id"]

                svc._handle_realtime_trigger(aid, frozenset({"micloud.cloud.disk.sync"}))
                with svc._queue_cond:
                    queued = [j["taskId"] for j in svc._queue]
                self.assertEqual(queued, [t_drv])
                self.assertNotIn(t_gal, queued)

                # Account with ONLY a drive realtime task must report auth_expired when credentials expire.
                svc.delete_task(t_gal)
                svc._mark_account_auth_expired(aid, "expired")
                acct_views = {a["accountId"]: a for a in svc.get_state()["accounts"]}
                self.assertEqual(acct_views[aid]["realtimeStatus"], "auth_expired")
            finally:
                svc.close()

    def test_drive_content_update_collision_target_dir_switch_and_zero_byte_empty_sha1(self) -> None:
        import io

        # Item 1A & 1B: content update path collisions in strict and smart modes
        for sync_mode in ("strict", "smart"):
            with self.subTest(collision_mode=sync_mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pool_mount = root / "pool0"
                data_dir = pool_mount / "u100" / "data"
                data_dir.mkdir(parents=True)
                sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

                f1_v1 = b"f1-original-content"
                f2_v1 = b"f2-original-content"
                f2_v2 = b"f2-updated-content-v2"
                d1_v1 = b"deleted-f1-retained-content"
                d2_v1 = b"draft-f2-v1"
                d2_v2 = b"draft-f2-v2-modified"
                blobs = {
                    hashlib.sha1(b).hexdigest(): b
                    for b in (f1_v1, f2_v1, f2_v2, d1_v1, d2_v1, d2_v2)
                }
                state = {"step": 1}

                class _CollisionClient:
                    def send_auto_renewal(self) -> bool:
                        return True

                    def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                        if "/drive/v2/user/records/sync" in path:
                            if state["step"] == 1:
                                return 200, {
                                    "code": 0,
                                    "data": {
                                        "hasMore": False,
                                        "syncToken": "t1",
                                        "list": [
                                            {"id": "d_docs", "parentId": "0", "type": "folder", "name": "Docs", "status": "normal", "privacyStatus": "NORMAL"},
                                            {"id": "f1", "parentId": "d_docs", "type": "file", "name": "a:b.txt", "size": len(f1_v1), "sha1": hashlib.sha1(f1_v1).hexdigest(), "status": "normal", "privacyStatus": "NORMAL"},
                                            {"id": "f2", "parentId": "d_docs", "type": "file", "name": "a?b.txt", "size": len(f2_v1), "sha1": hashlib.sha1(f2_v1).hexdigest(), "status": "normal", "privacyStatus": "NORMAL"},
                                            {"id": "r1", "parentId": "d_docs", "type": "file", "name": "report.txt", "size": len(d1_v1), "sha1": hashlib.sha1(d1_v1).hexdigest(), "status": "normal", "privacyStatus": "NORMAL"},
                                            {"id": "r2", "parentId": "d_docs", "type": "file", "name": "draft.txt", "size": len(d2_v1), "sha1": hashlib.sha1(d2_v1).hexdigest(), "status": "normal", "privacyStatus": "NORMAL"},
                                        ],
                                    },
                                }
                            return 200, {
                                "code": 0,
                                "data": {
                                    "hasMore": False,
                                    "syncToken": "t2",
                                    "list": [
                                        # Item 1A: f2 updates content while f1 still owns Docs/a_b.txt
                                        {"id": "f2", "parentId": "d_docs", "type": "file", "name": "a?b.txt", "size": len(f2_v2), "sha1": hashlib.sha1(f2_v2).hexdigest(), "status": "normal", "privacyStatus": "NORMAL"},
                                        # Item 1B: r1 deleted on cloud (kept locally), r2 renamed to report.txt + modified
                                        {"id": "r1", "parentId": "d_docs", "type": "file", "name": "report.txt", "size": len(d1_v1), "sha1": hashlib.sha1(d1_v1).hexdigest(), "status": "deleted", "privacyStatus": "NORMAL"},
                                        {"id": "r2", "parentId": "d_docs", "type": "file", "name": "report.txt", "size": len(d2_v2), "sha1": hashlib.sha1(d2_v2).hexdigest(), "status": "normal", "privacyStatus": "NORMAL"},
                                    ],
                                },
                            }
                        if "/drive/v2/user/files/download" in path:
                            unquoted = urllib.parse.unquote(path)
                            if '"f1"' in unquoted:
                                sha = hashlib.sha1(f1_v1).hexdigest()
                            elif '"f2"' in unquoted:
                                sha = hashlib.sha1(f2_v2 if state["step"] >= 2 else f2_v1).hexdigest()
                            elif '"r1"' in unquoted:
                                sha = hashlib.sha1(d1_v1).hexdigest()
                            else:
                                sha = hashlib.sha1(d2_v2 if state["step"] >= 2 else d2_v1).hexdigest()
                            return 200, {"code": 0, "data": {"downLoads": [{"kss": {"secure_key": "", "blocks": [{"sha1": sha, "urls": [f"https://example.invalid/{sha}"]}]}}]}}
                        return 404, {"code": 404}

                    def open_download_stream(self, url: str, **_kw: Any) -> Any:
                        return io.BytesIO(blobs[url.rsplit("/", 1)[-1]])

                svc = service.MiCloudBackupService(
                    root / "state",
                    sandbox,
                    client_factory=lambda _s, _cb: _CollisionClient(),  # type: ignore[arg-type,return-value]
                    start_scheduler=False,
                    start_realtime=False,
                    retry_backoff_sec=0.0,
                )
                try:
                    aid = "acct_col"
                    svc._accounts_meta[aid] = {"userId": "100", "nickname": "Col", "status": "ok"}
                    svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                    tid = svc.save_task(
                        {
                            "name": f"冲突测试-{sync_mode}",
                            "accountId": aid,
                            "taskType": "drive",
                            "targetDir": "/nas/pool0/u100/data/col",
                            "driveScope": "all",
                            "driveSyncMode": sync_mode,
                            "schedule": "manual",
                        }
                    )["task"]["id"]

                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    docs = data_dir / "col" / "Docs"
                    f1_row = svc._get_ledger(aid).get_synced_item(tid, "f1")
                    f2_row = svc._get_ledger(aid).get_synced_item(tid, "f2")
                    self.assertIsNotNone(f1_row)
                    self.assertIsNotNone(f2_row)
                    f1_path = data_dir / "col" / f1_row["relPath"]  # type: ignore[index]
                    f2_path = data_dir / "col" / f2_row["relPath"]  # type: ignore[index]
                    self.assertNotEqual(f1_path, f2_path)
                    self.assertEqual(f1_path.read_bytes(), f1_v1)
                    self.assertEqual(f2_path.read_bytes(), f2_v1)
                    self.assertEqual((docs / "report.txt").read_bytes(), d1_v1)
                    self.assertEqual((docs / "draft.txt").read_bytes(), d2_v1)

                    state["step"] = 2
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())

                    # Item 1A: f1 MUST remain untouched, f2 updated in place at its disambiguated path
                    self.assertEqual(f1_path.read_bytes(), f1_v1)
                    self.assertEqual(f2_path.read_bytes(), f2_v2)
                    self.assertEqual(
                        svc._get_ledger(aid).get_synced_item(tid, "f2")["relPath"],  # type: ignore[index]
                        f2_row["relPath"],  # type: ignore[index]
                    )

                    # Item 1B: retained deleted report.txt MUST remain untouched, r2 disambiguated
                    self.assertEqual((docs / "report.txt").read_bytes(), d1_v1)
                    r2_row = svc._get_ledger(aid).get_synced_item(tid, "r2")
                    self.assertIsNotNone(r2_row)
                    r2_path = data_dir / "col" / r2_row["relPath"]  # type: ignore[index]
                    self.assertNotEqual(r2_path, docs / "report.txt")
                    self.assertEqual(r2_path.read_bytes(), d2_v2)

                    hist_dir = data_dir / "col" / paths.DRIVE_HISTORY_DIR_NAME
                    if sync_mode == "strict":
                        self.assertFalse((docs / "draft.txt").exists())
                        self.assertFalse(hist_dir.exists())
                    else:
                        hist_contents = sorted(p.read_bytes() for p in hist_dir.rglob("*.txt"))
                        self.assertEqual(hist_contents, sorted([f2_v1, d2_v1]))
                        self.assertFalse((docs / "draft.txt").exists())
                finally:
                    svc.close()

        # Item 2 (targetDir switch + scope normalization), Item 4 (size=0, sha1=""), Item 5.1 & 5.2
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

            doc_bytes = b"hello-target-switch"
            doc_sha = hashlib.sha1(doc_bytes).hexdigest()
            state = {"step": 1, "hold": False}
            sync_entered = threading.Event()
            sync_release = threading.Event()

            class _MiscClient:
                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if "/drive/v2/user/records/sync" in path:
                        if state["hold"]:
                            sync_entered.set()
                            sync_release.wait(timeout=3.0)
                        if state["step"] == 1:
                            return 200, {
                                "code": 0,
                                "data": {
                                    "hasMore": False,
                                    "syncToken": "tok_a",
                                    "list": [
                                        {"id": "d_skip", "parentId": "0", "type": "folder", "name": "Other", "status": "normal", "privacyStatus": "NORMAL"},
                                        {"id": "f_unselected", "parentId": "d_skip", "type": "file", "name": "other.txt", "size": len(doc_bytes), "sha1": doc_sha, "status": "normal", "privacyStatus": "NORMAL"},
                                        {"id": "f_doc", "parentId": "0", "type": "file", "name": "doc.txt", "size": len(doc_bytes), "sha1": doc_sha, "status": "normal", "privacyStatus": "NORMAL"},
                                        {"id": "f_zero", "parentId": "0", "type": "file", "name": "empty.txt", "size": 0, "sha1": "", "status": "normal", "privacyStatus": "NORMAL"},
                                        {"id": "f_zombie", "parentId": "0", "type": "file", "name": "gone.txt", "size": 0, "sha1": "", "status": "normal", "privacyStatus": "NORMAL"},
                                    ],
                                },
                            }
                        if state["step"] == 2:
                            # Same zero-byte file returned again with sha1=""
                            return 200, {
                                "code": 0,
                                "data": {
                                    "hasMore": False,
                                    "syncToken": "tok_b",
                                    "list": [
                                        {"id": "f_zero", "parentId": "0", "type": "file", "name": "empty.txt", "size": 0, "sha1": "", "status": "normal", "privacyStatus": "NORMAL"},
                                    ],
                                },
                            }
                        if state["step"] == 3:
                            # Full re-pull after scope change / targetDir switch; f_zombie vanished from cloud
                            return 200, {
                                "code": 0,
                                "data": {
                                    "hasMore": False,
                                    "syncToken": "tok_c",
                                    "list": [
                                        {"id": "d_skip", "parentId": "0", "type": "folder", "name": "Other", "status": "normal", "privacyStatus": "NORMAL"},
                                        {"id": "f_unselected", "parentId": "d_skip", "type": "file", "name": "other.txt", "size": len(doc_bytes), "sha1": doc_sha, "status": "normal", "privacyStatus": "NORMAL"},
                                        {"id": "f_doc", "parentId": "0", "type": "file", "name": "doc.txt", "size": len(doc_bytes), "sha1": doc_sha, "status": "normal", "privacyStatus": "NORMAL"},
                                        {"id": "f_zero", "parentId": "0", "type": "file", "name": "empty.txt", "size": 0, "sha1": "", "status": "normal", "privacyStatus": "NORMAL"},
                                    ],
                                },
                            }
                        # Step 4: rename zero-byte file (with sha1="") in smart mode -> relocate, no _history
                        return 200, {
                            "code": 0,
                            "data": {
                                "hasMore": False,
                                "syncToken": "tok_d",
                                "list": [
                                    {"id": "f_zero", "parentId": "0", "type": "file", "name": "empty_renamed.txt", "size": 0, "sha1": "", "status": "normal", "privacyStatus": "NORMAL"},
                                ],
                            },
                        }
                    if "/drive/v2/user/files/download" in path:
                        return 200, {"code": 0, "data": {"downLoads": [{"kss": {"secure_key": "", "blocks": [{"sha1": doc_sha, "urls": [f"https://example.invalid/{doc_sha}"]}]}}]}}
                    return 404, {"code": 404}

                def open_download_stream(self, _url: str, **_kw: Any) -> Any:
                    return io.BytesIO(doc_bytes)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda _s, _cb: _MiscClient(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_misc"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "Misc", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                tid = svc.save_task(
                    {
                        "name": "杂项边界测试",
                        "accountId": aid,
                        "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/dir_a",
                        "driveScope": "all",
                        "driveSyncMode": "strict",
                        "schedule": "manual",
                    }
                )["task"]["id"]

                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((data_dir / "dir_a" / "doc.txt").read_bytes(), doc_bytes)
                self.assertEqual((data_dir / "dir_a" / "empty.txt").read_bytes(), b"")
                self.assertEqual((data_dir / "dir_a" / "Other" / "other.txt").read_bytes(), doc_bytes)

                # Item 4: strict second sync for size=0, sha1="" must skip (downloaded == 0)
                state["step"] = 2
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                last_run = svc._get_ledger(aid).list_runs(task_id=tid, limit=1)[0]
                self.assertEqual(last_run["downloadedCount"], 0)
                self.assertGreaterEqual(last_run["skippedCount"], 1)

                # Item 2: driveScope="all" with includeDriveRootFiles=False must NOT reset cursor
                no_reset = svc.save_task(
                    {
                        "id": tid,
                        "name": "杂项边界测试",
                        "accountId": aid,
                        "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/dir_a",
                        "driveScope": "all",
                        "includeDriveRootFiles": False,
                        "driveSyncMode": "strict",
                        "schedule": "manual",
                    }
                )
                self.assertFalse(no_reset["cursorReset"])

                # Round 2 Item 1: while running, changing targetDir or driveScope must return 409 TASK_RUNNING
                state["hold"] = True
                sync_entered.clear()
                sync_release.clear()
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                runner = threading.Thread(target=svc.run_next_job_sync, daemon=True)
                runner.start()
                self.assertTrue(sync_entered.wait(timeout=3.0))
                try:
                    with self.assertRaises(service.MiCloudError) as ctx_dir:
                        svc.save_task(
                            {
                                "id": tid,
                                "name": "杂项边界测试",
                                "accountId": aid,
                                "taskType": "drive",
                                "targetDir": "/nas/pool0/u100/data/dir_b",
                                "driveScope": "all",
                                "driveSyncMode": "strict",
                                "schedule": "manual",
                            }
                        )
                    self.assertEqual(ctx_dir.exception.code, "TASK_RUNNING")
                    self.assertEqual(ctx_dir.exception.status, 409)
                    with self.assertRaises(service.MiCloudError) as ctx_scope:
                        svc.save_task(
                            {
                                "id": tid,
                                "name": "杂项边界测试",
                                "accountId": aid,
                                "taskType": "drive",
                                "targetDir": "/nas/pool0/u100/data/dir_a",
                                "driveScope": "selected",
                                "selectedDriveFolderIds": [],
                                "includeDriveRootFiles": True,
                                "driveSyncMode": "strict",
                                "schedule": "manual",
                            }
                        )
                    self.assertEqual(ctx_scope.exception.code, "TASK_RUNNING")
                    self.assertEqual(ctx_scope.exception.status, 409)
                    self.assertEqual(svc._get_ledger(aid).get_cursor(tid, "__drive_sync__"), "tok_b")
                    self.assertIsNotNone(svc._get_ledger(aid).get_synced_item(tid, "f_doc"))
                finally:
                    state["hold"] = False
                    sync_release.set()
                    runner.join(timeout=3.0)
                self.assertFalse(runner.is_alive())

                # Round 2 Item 2: scope reset keeps dir_a synced_items; full re-pull marks vanished f_zombie
                # cloudDeleted=True and removes it from drive_nodes without mis-marking unselected f_unselected
                state["step"] = 3
                scoped = svc.save_task(
                    {
                        "id": tid,
                        "name": "杂项边界测试",
                        "accountId": aid,
                        "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/dir_a",
                        "driveScope": "selected",
                        "selectedDriveFolderIds": [],
                        "includeDriveRootFiles": True,
                        "driveSyncMode": "strict",
                        "schedule": "manual",
                    }
                )
                self.assertTrue(scoped["cursorReset"])
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                ledger = svc._get_ledger(aid)
                self.assertIsNone(ledger.get_drive_node(tid, "f_zombie"))
                self.assertTrue(ledger.get_synced_item(tid, "f_zombie")["cloudDeleted"])  # type: ignore[index]
                self.assertFalse(ledger.get_synced_item(tid, "f_doc")["cloudDeleted"])  # type: ignore[index]
                self.assertFalse(ledger.get_synced_item(tid, "f_unselected")["cloudDeleted"])  # type: ignore[index]

                # Item 2 + 5.1: switching targetDir resets cursor + synced_items and populates dir_b, purging f_zombie
                switched = svc.save_task(
                    {
                        "id": tid,
                        "name": "杂项边界测试",
                        "accountId": aid,
                        "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/dir_b",
                        "driveScope": "all",
                        "driveSyncMode": "smart",
                        "schedule": "manual",
                    }
                )
                self.assertTrue(switched["cursorReset"])
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((data_dir / "dir_a" / "doc.txt").read_bytes(), doc_bytes)
                self.assertEqual((data_dir / "dir_b" / "doc.txt").read_bytes(), doc_bytes)
                self.assertEqual((data_dir / "dir_b" / "empty.txt").read_bytes(), b"")
                self.assertIsNone(ledger.get_drive_node(tid, "f_zombie"))

                # Item 4: renaming zero-byte file with sha1="" in smart mode relocates without _history
                state["step"] = 4
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertFalse((data_dir / "dir_b" / "empty.txt").exists())
                self.assertEqual((data_dir / "dir_b" / "empty_renamed.txt").read_bytes(), b"")
                self.assertFalse((data_dir / "dir_b" / paths.DRIVE_HISTORY_DIR_NAME).exists())

                # Round 2 Item 3.2: quick verify catches size bloat on a 0-byte file
                (data_dir / "dir_b" / "empty_renamed.txt").write_bytes(b"bloated")
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                rep = svc.get_verify_report(tid)["report"]
                self.assertEqual(rep["mismatchCount"], 1)
                self.assertEqual(rep["items"][0]["itemId"], "f_zero")
                self.assertEqual(rep["items"][0]["status"], "size_mismatch")

                # Item 5.2: cleanup_stale_staging_dirs removes leftover .drive.tmp files
                staging = data_dir / "dir_b" / gallery.TEMP_STAGING_DIR_NAME
                staging.mkdir(parents=True, exist_ok=True)
                stale_tmp = staging / ".xmhub-drive-copy-stale.drive.tmp"
                stale_tmp.write_bytes(b"partial")
                removed = gallery.cleanup_stale_staging_dirs(data_dir / "dir_b")
                self.assertEqual(removed, 1)
                self.assertFalse(stale_tmp.exists())
                self.assertFalse(staging.exists())
            finally:
                svc.close()

    def test_drive_delta_scoped_incremental_sync_and_conditional_ledger_updates(self) -> None:
        import drive

        a1_bytes = b"branch-a-sub-file"
        a1_sha = hashlib.sha1(a1_bytes).hexdigest()
        b1_bytes = b"branch-b-file"
        b1_sha = hashlib.sha1(b1_bytes).hexdigest()
        root_bytes = b"root-unchanged-file"
        root_sha = hashlib.sha1(root_bytes).hexdigest()
        col_bytes = b"colliding-cloud-file"
        col_sha = hashlib.sha1(col_bytes).hexdigest()
        blobs = {a1_sha: a1_bytes, b1_sha: b1_bytes, root_sha: root_bytes, col_sha: col_bytes}

        def fnode(nid: str, parent: str, name: str, *, status: str = "normal") -> dict[str, Any]:
            return {"id": nid, "parentId": parent, "type": "folder", "name": name,
                    "status": status, "privacyStatus": "NORMAL"}

        def file_node(nid: str, parent: str, name: str, data: bytes, *, status: str = "normal") -> dict[str, Any]:
            return {"id": nid, "parentId": parent, "type": "file", "name": name,
                    "size": len(data), "sha1": hashlib.sha1(data).hexdigest(),
                    "status": status, "privacyStatus": "NORMAL"}

        state: dict[str, Any] = {
            "token": "tok_1",
            "changes": [
                fnode("d_a", "0", "BranchA"),
                fnode("d_sub", "d_a", "Sub"),
                fnode("d_b", "0", "BranchB"),
                file_node("f_a1", "d_sub", "a1.txt", a1_bytes),
                file_node("f_b1", "d_b", "b1.txt", b1_bytes),
                file_node("f_root", "0", "root.txt", root_bytes),
            ],
        }
        id_to_sha = {"f_a1": a1_sha, "f_b1": b1_sha, "f_root": root_sha, "f_col": col_sha}

        class _DeltaClient:
            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if "/drive/v2/user/records/sync" in path:
                    return 200, {"code": 0, "data": {
                        "hasMore": False,
                        "syncToken": state["token"],
                        "list": list(state["changes"]),
                    }}
                if "/drive/v2/user/files/download" in path:
                    unquoted = urllib.parse.unquote(path)
                    for fid, sha in id_to_sha.items():
                        if f'"{fid}"' in unquoted:
                            return 200, {"code": 0, "data": {"downLoads": [{"kss": {
                                "secure_key": "",
                                "blocks": [{"sha1": sha, "urls": [f"https://example.invalid/{sha}"]}],
                            }}]}}
                return 404, {"code": 404}

            def open_download_stream(self, url: str, **_kw: Any) -> Any:
                return io.BytesIO(blobs[url.rsplit("/", 1)[-1]])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u100" / "data").mkdir(parents=True)
            target = pool / "u100" / "data" / "delta_drv"
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state", sandbox,
                client_factory=lambda *_a: _DeltaClient(),
                start_scheduler=False, start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_delta"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "delta", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                tid = svc.save_task({
                    "name": "delta",
                    "accountId": aid,
                    "taskType": "drive",
                    "targetDir": "/nas/pool0/u100/data/delta_drv",
                    "driveScope": "all",
                    "driveSyncMode": "smart",
                    "schedule": "manual",
                })["task"]["id"]

                # Initial full sync
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((target / "BranchA" / "Sub" / "a1.txt").read_bytes(), a1_bytes)
                self.assertEqual((target / "BranchB" / "b1.txt").read_bytes(), b1_bytes)
                self.assertEqual((target / "root.txt").read_bytes(), root_bytes)

                book = svc._get_ledger(aid)
                self.assertEqual(book.journal_mode().lower(), "delete")

                # 1. Conditional mark_items_cloud_deleted skips unchanged rows
                changes_before = book._conn.total_changes
                self.assertEqual(book.mark_items_cloud_deleted(tid, ["f_a1", "f_b1", "f_root"], deleted=False), 0)
                self.assertEqual(book._conn.total_changes, changes_before)

                # 2. Zero-change incremental sync fast path: 0 synced_items SELECT/UPDATE, 0 drive_nodes SELECT
                state["changes"] = []
                state["token"] = "tok_1"
                sql_log: list[str] = []
                book._conn.set_trace_callback(sql_log.append)
                try:
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                finally:
                    book._conn.set_trace_callback(None)
                self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")
                self.assertFalse([s for s in sql_log if "UPDATE synced_items" in s], sql_log)
                self.assertFalse([s for s in sql_log if "FROM synced_items" in s], sql_log)
                self.assertFalse([s for s in sql_log if "FROM drive_nodes" in s], sql_log)
                self.assertFalse([s for s in sql_log if "INSERT INTO task_cursors" in s], sql_log)

                # Empty delta with advancing token updates cursor only
                state["token"] = "tok_1b"
                sql_log.clear()
                book._conn.set_trace_callback(sql_log.append)
                try:
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                finally:
                    book._conn.set_trace_callback(None)
                self.assertEqual(book.get_cursor(tid, drive.DRIVE_SYNC_CURSOR_KEY), "tok_1b")
                self.assertFalse([s for s in sql_log if "UPDATE synced_items" in s], sql_log)
                self.assertFalse([s for s in sql_log if "FROM synced_items" in s], sql_log)

                # 3. Folder rename updates descendants only (untouched f_b1 / f_root not processed)
                processed_ids: list[str] = []
                orig_process = svc._process_single_drive_file

                def _spy_process(*args: Any, **kwargs: Any) -> None:
                    processed_ids.append(str(kwargs["item"]["id"]))
                    orig_process(*args, **kwargs)

                state["token"] = "tok_2"
                state["changes"] = [fnode("d_a", "0", "BranchA_Renamed")]
                with mock.patch.object(svc, "_process_single_drive_file", side_effect=_spy_process):
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(processed_ids, ["f_a1"])
                self.assertFalse((target / "BranchA" / "Sub" / "a1.txt").exists())
                self.assertEqual((target / "BranchA_Renamed" / "Sub" / "a1.txt").read_bytes(), a1_bytes)
                self.assertEqual(book.get_synced_item(tid, "f_a1")["relPath"], "BranchA_Renamed/Sub/a1.txt")

                # 4. Folder move updates descendants only
                processed_ids.clear()
                state["token"] = "tok_3"
                state["changes"] = [fnode("d_sub", "d_b", "Sub")]
                with mock.patch.object(svc, "_process_single_drive_file", side_effect=_spy_process):
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(processed_ids, ["f_a1"])
                self.assertFalse((target / "BranchA_Renamed" / "Sub" / "a1.txt").exists())
                self.assertEqual((target / "BranchB" / "Sub" / "a1.txt").read_bytes(), a1_bytes)

                # 5. Folder delete marks all descendant files cloud_deleted=True without touching root.txt
                state["token"] = "tok_4"
                state["changes"] = [fnode("d_b", "0", "BranchB", status="deleted")]
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue(book.get_synced_item(tid, "f_b1")["cloudDeleted"])
                self.assertTrue(book.get_synced_item(tid, "f_a1")["cloudDeleted"])
                self.assertFalse(book.get_synced_item(tid, "f_root")["cloudDeleted"])

                # 6. Folder restore clears cloud_deleted=False on all descendants
                processed_ids.clear()
                state["token"] = "tok_5"
                state["changes"] = [fnode("d_b", "0", "BranchB", status="normal")]
                with mock.patch.object(svc, "_process_single_drive_file", side_effect=_spy_process):
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(sorted(processed_ids), ["f_a1", "f_b1"])
                self.assertFalse(book.get_synced_item(tid, "f_b1")["cloudDeleted"])
                self.assertFalse(book.get_synced_item(tid, "f_a1")["cloudDeleted"])

                # 7. Colliding filename fallback reservation queries only its parent_id rows
                (target / "BranchB" / "collide.txt").write_bytes(b"unrelated-local")
                state["token"] = "tok_6"
                state["changes"] = [file_node("f_col", "d_b", "collide.txt", col_bytes)]
                sql_log.clear()
                book._conn.set_trace_callback(sql_log.append)
                try:
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                finally:
                    book._conn.set_trace_callback(None)
                col_row = book.get_synced_item(tid, "f_col")
                self.assertIsNotNone(col_row)
                self.assertNotEqual(col_row["relPath"], "BranchB/collide.txt")
                self.assertEqual((target / col_row["relPath"]).read_bytes(), col_bytes)
                self.assertEqual((target / "BranchB" / "collide.txt").read_bytes(), b"unrelated-local")
                seg_selects = [s for s in sql_log if "FROM drive_path_segments" in s and "LIMIT 1" not in s]
                self.assertTrue(seg_selects)
                for q in seg_selects:
                    self.assertIn("parent_id IN", q, q)

                # 8. Unchanged file with preloaded_synced_rows skips get_synced_item, find_known_disk_sha1s, and path normalization
                preloaded = book.get_synced_items_by_ids(tid, ["f_root"])
                stats = {"downloaded": 0, "skipped": 0, "failed": 0, "bytes": 0}
                with mock.patch.object(book, "get_synced_item", side_effect=AssertionError("should not query synced_items")), \
                     mock.patch.object(book, "find_known_disk_sha1s", side_effect=AssertionError("should not query known_disk_sha1s")), \
                     mock.patch.object(sandbox, "normalize_logical_and_host_path", side_effect=AssertionError("should not normalize unchanged path")):
                    svc._process_single_drive_file(
                        task=svc._tasks[tid],
                        client=_DeltaClient(),  # type: ignore[arg-type]
                        ledger=book,
                        micloud_keys={},
                        item=file_node("f_root", "0", "root.txt", root_bytes),
                        rel_segs=("root.txt",),
                        top_folder_id="",
                        cancel_event=threading.Event(),
                        stats=stats,
                        total_items=1,
                        preloaded_synced_rows=preloaded,
                        has_rebuild_choices=False,
                    )
                self.assertEqual(stats["skipped"], 1)
                self.assertEqual(stats["downloaded"], 0)
            finally:
                svc.close()

    def test_drive_incremental_reconcile_edge_cases(self) -> None:
        """Verify cleared failures, sparse folder deletes, legacy shared-path migration, and legacy padded parent_id."""
        blobs: dict[str, bytes] = {}
        id_to_sha: dict[str, str] = {}

        def reg_file(fid: str, pid: str, name: str, data: bytes) -> dict[str, Any]:
            sha = hashlib.sha1(data).hexdigest()
            blobs[sha] = data
            id_to_sha[fid] = sha
            return {
                "id": fid, "parentId": pid, "type": "file", "name": name,
                "status": "normal", "privacyStatus": "NORMAL",
                "size": len(data), "sha1": sha, "modifyTime": 1_700_000_000_000,
            }

        def fnode(fid: str, pid: str, name: str, status: str = "normal") -> dict[str, Any]:
            return {
                "id": fid, "parentId": pid, "type": "folder", "name": name,
                "status": status, "privacyStatus": "NORMAL", "modifyTime": 1_700_000_000_000,
            }

        f_ok = reg_file("f_ok", "0", "ok.txt", b"ok-content")
        f_fail = reg_file("f_fail", "0", "retry_me.txt", b"retry-content")
        f_sub = reg_file("f_sub", "d_sub", "nested.txt", b"nested-content")
        f_up = reg_file("f_up", "0", "Report.txt", b"upper-report")
        f_lo = reg_file("f_lo", "0", "report.txt", b"lower-report")
        f_ws = reg_file("f_ws", "d_ws", "child.txt", b"ws-child")

        state: dict[str, Any] = {
            "token": "tok_1",
            "changes": [
                f_ok,
                f_fail,
                fnode("d_sparse", "0", "SparseDir"),
                fnode("d_sub", "d_sparse", "SubDir"),
                f_sub,
            ],
            "fail_ids": {"f_fail"},
        }

        class _EdgeClient:
            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if "/drive/v2/user/records/sync" in path:
                    return 200, {"code": 0, "data": {
                        "hasMore": False,
                        "syncToken": state["token"],
                        "list": list(state["changes"]),
                    }}
                if "/drive/v2/user/files/download" in path:
                    unquoted = urllib.parse.unquote(path)
                    for fid in state["fail_ids"]:
                        if f'"{fid}"' in unquoted:
                            return 502, {"code": 502, "description": "temporary"}
                    for fid, sha in id_to_sha.items():
                        if f'"{fid}"' in unquoted:
                            return 200, {"code": 0, "data": {"downLoads": [{"kss": {
                                "secure_key": "",
                                "blocks": [{"sha1": sha, "urls": [f"https://example.invalid/{sha}"]}],
                            }}]}}
                return 404, {"code": 404}

            def open_download_stream(self, url: str, **_kw: Any) -> Any:
                return io.BytesIO(blobs[url.rsplit("/", 1)[-1]])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u100" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state", sandbox,
                client_factory=lambda *_a: _EdgeClient(),
                start_scheduler=False, start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_edge"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "edge", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}

                # --- Case 1: Clearing ordinary failed items reconciles on next empty-delta sync ---
                target1 = pool / "u100" / "data" / "edge_drv_1"
                tid1 = svc.save_task({
                    "name": "edge1", "accountId": aid, "taskType": "drive",
                    "targetDir": "/nas/pool0/u100/data/edge_drv_1",
                    "driveScope": "all", "driveSyncMode": "smart", "schedule": "manual",
                })["task"]["id"]

                svc.enqueue_task(tid1, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                book = svc._get_ledger(aid)
                self.assertEqual(book.count_failed(tid1), 1)
                self.assertIsNone(book.get_synced_item(tid1, "f_fail"))
                self.assertFalse((target1 / "retry_me.txt").exists())

                # User clears failed list; cloud cursor must remain untouched.
                cleared = svc.clear_failed_items(tid1)
                self.assertEqual(cleared["cleared"], 1)
                self.assertEqual(book.count_failed(tid1), 0)
                self.assertEqual(book.get_cursor(tid1, service.DRIVE_SYNC_CURSOR_KEY), "tok_1")

                # Download recovers; cloud has zero changes.
                state["fail_ids"].clear()
                state["changes"] = []
                svc.enqueue_task(tid1, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                run = book.list_runs(task_id=tid1, limit=1)[0]
                self.assertEqual(run["status"], "succeeded")
                self.assertEqual(run["downloadedCount"], 1)
                self.assertEqual((target1 / "retry_me.txt").read_bytes(), b"retry-content")
                self.assertIsNotNone(book.get_synced_item(tid1, "f_fail"))

                # Next empty-delta sync must hit the O(1) fast path again.
                sql_log: list[str] = []
                book._conn.set_trace_callback(sql_log.append)
                try:
                    svc.enqueue_task(tid1, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                finally:
                    book._conn.set_trace_callback(None)
                self.assertFalse([s for s in sql_log if "FROM synced_items" in s], sql_log)
                self.assertFalse([s for s in sql_log if "FROM drive_nodes" in s], sql_log)

                # --- Case 2: Sparse folder delete missing `type` marks descendants cloud_deleted ---
                self.assertEqual((target1 / "SparseDir" / "SubDir" / "nested.txt").read_bytes(), b"nested-content")
                self.assertFalse(book.get_synced_item(tid1, "f_sub")["cloudDeleted"])
                state["token"] = "tok_2"
                state["changes"] = [{"id": "d_sparse", "status": "deleted"}]  # sparse record without `type`
                svc.enqueue_task(tid1, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue(book.get_synced_item(tid1, "f_sub")["cloudDeleted"])
                self.assertEqual((target1 / "SparseDir" / "SubDir" / "nested.txt").read_bytes(), b"nested-content")

                # --- Case 3: Legacy ledger with unmigrated shared paths splits both files before early return ---
                target2 = pool / "u100" / "data" / "edge_drv_2"
                tid2 = svc.save_task({
                    "name": "edge2", "accountId": aid, "taskType": "drive",
                    "targetDir": "/nas/pool0/u100/data/edge_drv_2",
                    "driveScope": "all", "driveSyncMode": "smart", "schedule": "manual",
                })["task"]["id"]
                svc._tasks[tid2].pop("targetDirPendingEmptyCheck", None)
                target2.mkdir(parents=True, exist_ok=True)
                (target2 / "Report.txt").write_bytes(b"upper-report")
                book.upsert_drive_nodes(tid2, [f_up, f_lo])
                book.set_cursor(tid2, service.DRIVE_SYNC_CURSOR_KEY, "tok_legacy")
                for fid, fname, raw in (("f_up", "Report.txt", b"upper-report"), ("f_lo", "report.txt", b"lower-report")):
                    sha = hashlib.sha1(raw).hexdigest()
                    book.record_synced_item(
                        task_id=tid2, item_id=fid, album_id="0", is_shared=False,
                        file_name=fname, rel_path="Report.txt", size_bytes=len(raw),
                        sha1=sha, disk_sha1=sha, media_type="file", mime_type="", date_taken_ms=0,
                    )
                self.assertFalse(book.has_drive_path_segments(tid2))

                state["token"] = "tok_legacy"
                state["changes"] = []
                svc.enqueue_task(tid2, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                up_row = book.get_synced_item(tid2, "f_up")
                lo_row = book.get_synced_item(tid2, "f_lo")
                self.assertIsNotNone(up_row)
                self.assertIsNotNone(lo_row)
                self.assertNotEqual(up_row["relPath"].lower(), lo_row["relPath"].lower())
                self.assertEqual((target2 / up_row["relPath"]).read_bytes(), b"upper-report")
                self.assertEqual((target2 / lo_row["relPath"]).read_bytes(), b"lower-report")

                # Subsequent empty-delta sync hits fast path.
                sql_log.clear()
                book._conn.set_trace_callback(sql_log.append)
                try:
                    svc.enqueue_task(tid2, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                finally:
                    book._conn.set_trace_callback(None)
                self.assertFalse([s for s in sql_log if "FROM synced_items" in s], sql_log)
                self.assertFalse([s for s in sql_log if "FROM drive_nodes" in s], sql_log)

                # --- Case 4: Legacy padded parent_id normalized once on schema open, then folder rename moves child ---
                target3 = pool / "u100" / "data" / "edge_drv_3"
                tid3 = svc.save_task({
                    "name": "edge3", "accountId": aid, "taskType": "drive",
                    "targetDir": "/nas/pool0/u100/data/edge_drv_3",
                    "driveScope": "all", "driveSyncMode": "smart", "schedule": "manual",
                })["task"]["id"]
                state["token"] = "tok_ws_1"
                state["changes"] = [fnode("d_ws", "0", "OldWS"), f_ws]
                svc.enqueue_task(tid3, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((target3 / "OldWS" / "child.txt").read_bytes(), b"ws-child")

                # Simulate pre-migration legacy DB with whitespace-padded parent_id and user_version = 0
                with book._lock:
                    book._conn.execute(
                        "UPDATE drive_nodes SET parent_id = ' d_ws ' WHERE task_id = ? AND node_id = 'f_ws'",
                        (tid3,),
                    )
                    book._conn.execute("PRAGMA user_version = 0")
                    book._conn.commit()
                book.close()
                svc._ledgers.pop(aid, None)

                # Reopening ledger performs one-time normalization without per-query TRIM.
                reopened = svc._get_ledger(aid)
                with reopened._lock:
                    row = reopened._conn.execute(
                        "SELECT parent_id FROM drive_nodes WHERE task_id = ? AND node_id = 'f_ws'",
                        (tid3,),
                    ).fetchone()
                    ver = int(reopened._conn.execute("PRAGMA user_version").fetchone()[0])
                self.assertEqual(str(row["parent_id"]), "d_ws")
                self.assertEqual(ver, 2)

                state["token"] = "tok_ws_2"
                state["changes"] = [fnode("d_ws", "0", "NewWS")]
                svc.enqueue_task(tid3, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertFalse((target3 / "OldWS" / "child.txt").exists())
                self.assertEqual((target3 / "NewWS" / "child.txt").read_bytes(), b"ws-child")
                self.assertEqual(reopened.get_synced_item(tid3, "f_ws")["relPath"], "NewWS/child.txt")
            finally:
                svc.close()

    def test_drive_legacy_shared_path_migration_via_repair_retry_and_upgrade(self) -> None:
        """Legacy shared-path migration marks reconcile via repair, retry_failed, and pre-initialized DB upgrade."""
        blobs: dict[str, bytes] = {}
        id_to_sha: dict[str, str] = {}

        def reg_file(fid: str, pid: str, name: str, data: bytes) -> dict[str, Any]:
            sha = hashlib.sha1(data).hexdigest()
            blobs[sha] = data
            id_to_sha[fid] = sha
            return {
                "id": fid, "parentId": pid, "type": "file", "name": name,
                "status": "normal", "privacyStatus": "NORMAL",
                "size": len(data), "sha1": sha, "modifyTime": 1_700_000_000_000,
            }

        def fnode(fid: str, pid: str, name: str) -> dict[str, Any]:
            return {
                "id": fid, "parentId": pid, "type": "folder", "name": name,
                "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1_700_000_000_000,
            }

        d_docs = fnode("d_docs", "0", "Docs")
        f_note_a = reg_file("f_note_a", "d_docs", "note.txt", b"note-a-bytes")
        f_note_b = reg_file("f_note_b", "d_docs", "Note.txt", b"note-b-bytes")
        f_other = reg_file("f_other", "0", "other.txt", b"other-bytes")
        f_fail = reg_file("f_fail", "0", "failed.txt", b"failed-bytes")

        class _MigrationClient:
            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if "/drive/v2/user/records/sync" in path:
                    return 200, {"code": 0, "data": {
                        "hasMore": False,
                        "syncToken": "tok_legacy",
                        "list": [],
                    }}
                if "/drive/v2/user/files/download" in path:
                    unquoted = urllib.parse.unquote(path)
                    for fid, sha in id_to_sha.items():
                        if f'"{fid}"' in unquoted:
                            return 200, {"code": 0, "data": {"downLoads": [{"kss": {
                                "secure_key": "",
                                "blocks": [{"sha1": sha, "urls": [f"https://example.invalid/{sha}"]}],
                            }}]}}
                return 404, {"code": 404}

            def open_download_stream(self, url: str, **_kw: Any) -> Any:
                return io.BytesIO(blobs[url.rsplit("/", 1)[-1]])

        def seed_legacy_shared_task(
            svc: service.MiCloudBackupService,
            pool: Path,
            aid: str,
            name: str,
            extra_nodes: list[dict[str, Any]],
        ) -> tuple[str, Path]:
            target = pool / "u100" / "data" / name
            tid = svc.save_task({
                "name": name, "accountId": aid, "taskType": "drive",
                "targetDir": f"/nas/pool0/u100/data/{name}",
                "driveScope": "all", "driveSyncMode": "smart", "schedule": "manual",
            })["task"]["id"]
            svc._tasks[tid].pop("targetDirPendingEmptyCheck", None)
            (target / "Docs").mkdir(parents=True, exist_ok=True)
            (target / "Docs" / "note.txt").write_bytes(b"note-a-bytes")
            book = svc._get_ledger(aid)
            book.upsert_drive_nodes(tid, [d_docs, f_note_a, f_note_b, *extra_nodes])
            book.set_cursor(tid, service.DRIVE_SYNC_CURSOR_KEY, "tok_legacy")
            for fid, fname, raw in (
                ("f_note_a", "note.txt", b"note-a-bytes"),
                ("f_note_b", "Note.txt", b"note-b-bytes"),
            ):
                sha = hashlib.sha1(raw).hexdigest()
                book.record_synced_item(
                    task_id=tid, item_id=fid, album_id="d_docs", is_shared=False,
                    file_name=fname, rel_path="Docs/note.txt", size_bytes=len(raw),
                    sha1=sha, disk_sha1=sha, media_type="file", mime_type="", date_taken_ms=0,
                )
            return tid, target

        def assert_split_and_fast_path(
            svc: service.MiCloudBackupService,
            book: service.AccountLedger,
            tid: str,
            target: Path,
        ) -> None:
            # First empty-delta normal sync splits the shared Docs/note.txt records.
            svc.enqueue_task(tid, mode="sync", trigger_type="manual")
            self.assertTrue(svc.run_next_job_sync())
            row_a = book.get_synced_item(tid, "f_note_a")
            row_b = book.get_synced_item(tid, "f_note_b")
            self.assertIsNotNone(row_a)
            self.assertIsNotNone(row_b)
            self.assertNotEqual(row_a["relPath"].lower(), row_b["relPath"].lower())
            self.assertEqual((target / row_a["relPath"]).read_bytes(), b"note-a-bytes")
            self.assertEqual((target / row_b["relPath"]).read_bytes(), b"note-b-bytes")
            self.assertEqual(book.get_drive_local_reconcile_token(tid), "")

            # Subsequent empty-delta normal sync must hit the O(1) fast path.
            sql_log: list[str] = []
            book._conn.set_trace_callback(sql_log.append)
            try:
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
            finally:
                book._conn.set_trace_callback(None)
            self.assertFalse([s for s in sql_log if "FROM synced_items" in s], sql_log)
            self.assertFalse([s for s in sql_log if "FROM drive_nodes" in s], sql_log)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u100" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state", sandbox,
                client_factory=lambda *_a: _MigrationClient(),
                start_scheduler=False, start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_mig"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "mig", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                book = svc._get_ledger(aid)

                # --- Order A: repair unrelated file first, then empty-delta normal sync ---
                tid_rep, target_rep = seed_legacy_shared_task(svc, pool, aid, "mig_repair", [f_other])
                other_sha = hashlib.sha1(b"other-bytes").hexdigest()
                book.record_synced_item(
                    task_id=tid_rep, item_id="f_other", album_id="0", is_shared=False,
                    file_name="other.txt", rel_path="other.txt", size_bytes=len(b"other-bytes"),
                    sha1=other_sha, disk_sha1=other_sha, media_type="file", mime_type="", date_taken_ms=0,
                )
                self.assertFalse(book.has_drive_path_segments(tid_rep))

                svc.enqueue_repair(tid_rep, [{"itemId": "f_other", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((target_rep / "other.txt").read_bytes(), b"other-bytes")
                self.assertTrue(book.has_drive_path_segments(tid_rep))
                self.assertTrue(bool(book.get_drive_local_reconcile_token(tid_rep)))

                assert_split_and_fast_path(svc, book, tid_rep, target_rep)

                # --- Order B: retry_failed unrelated ordinary file first, then empty-delta normal sync ---
                tid_ret, target_ret = seed_legacy_shared_task(svc, pool, aid, "mig_retry", [f_fail])
                book.record_failed_item(
                    task_id=tid_ret, item_id="f_fail", album_id="0", is_shared=False,
                    file_name="failed.txt", error_code="HTTP_502", error_message="temporary",
                    attempts=1, item_json=json.dumps(f_fail),
                )
                self.assertFalse(book.has_drive_path_segments(tid_ret))

                svc.enqueue_task(tid_ret, mode="retry_failed", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((target_ret / "failed.txt").read_bytes(), b"failed-bytes")
                self.assertEqual(book.count_failed(tid_ret), 0)
                self.assertTrue(book.has_drive_path_segments(tid_ret))
                self.assertTrue(bool(book.get_drive_local_reconcile_token(tid_ret)))

                assert_split_and_fast_path(svc, book, tid_ret, target_ret)

                # --- Order C: pre-upgrade DB with already-initialized segments & unsplit shared paths ---
                tid_upg, target_upg = seed_legacy_shared_task(svc, pool, aid, "mig_preinit", [])
                # Initialize segments without reconcile mark and set user_version = 1 to simulate pre-fix DB.
                book.reserve_drive_path_segments(
                    tid_upg,
                    [
                        ("0", "d_docs", "docs", "Docs"),
                        ("d_docs", "f_note_a", "note.txt", "note.txt"),
                        ("d_docs", "f_note_b", "note.txt", "Note (f_note_b).txt"),
                    ],
                )
                with book._lock:
                    book._conn.execute("PRAGMA user_version = 1")
                    book._conn.commit()
                self.assertEqual(book.get_drive_local_reconcile_token(tid_upg), "")
                book.close()
                svc._ledgers.pop(aid, None)

                reopened = svc._get_ledger(aid)
                with reopened._lock:
                    ver = int(reopened._conn.execute("PRAGMA user_version").fetchone()[0])
                self.assertEqual(ver, 2)
                self.assertTrue(bool(reopened.get_drive_local_reconcile_token(tid_upg)))

                assert_split_and_fast_path(svc, reopened, tid_upg, target_upg)
            finally:
                svc.close()

    def _make_text_e2ee_payload(self, plaintext: str, app_key_bytes: bytes, app_key_ver: int = 100) -> tuple[str, dict[str, Any]]:
        import zlib

        rk = os.urandom(32)
        iv = os.urandom(16)
        wrapped_rk = e2ee.aes_256_gcm_encrypt(app_key_bytes, iv, rk, b"") + struct.pack(">I", zlib.crc32(rk) & 0xFFFFFFFF)
        ct = e2ee.TEXT_E2EE_HEADER + e2ee.aes_256_gcm_encrypt(rk, iv, plaintext.encode("utf-8"), b"")
        return e2ee.b64u_encode(ct), {
            "appKeyVersion": app_key_ver,
            "encryptedRecordKey": e2ee.b64u_encode(wrapped_rk),
            "recordIV": e2ee.b64u_encode(iv),
        }

    def test_e2ee_text_decryption_header_missing_key_and_tamper(self) -> None:
        app_key = os.urandom(32)
        keys = {100: e2ee.b64u_encode(app_key)}
        cipher_b64, enc_info = self._make_text_e2ee_payload("你好，小米云 E2EE 文本", app_key, 100)
        self.assertEqual(e2ee.decrypt_e2ee_text(cipher_b64, enc_info, keys), "你好，小米云 E2EE 文本")
        # Plaintext passthrough when encryptInfo is absent
        self.assertEqual(e2ee.decrypt_e2ee_text("plain text", None, keys), "plain text")
        # Missing key raises E2EE_UNLOCK_REQUIRED
        with self.assertRaises(e2ee.E2eeError) as ctx_miss:
            e2ee.decrypt_e2ee_text(cipher_b64, enc_info, {})
        self.assertEqual(ctx_miss.exception.code, "E2EE_UNLOCK_REQUIRED")
        # Tampered magic-header ciphertext must raise (never silently fallback)
        bad_raw = bytearray(e2ee.b64u_decode(cipher_b64))
        bad_raw[-1] ^= 0xFF
        with self.assertRaises(e2ee.E2eeError) as ctx_bad:
            e2ee.decrypt_e2ee_text(e2ee.b64u_encode(bytes(bad_raw)), enc_info, keys)
        self.assertEqual(ctx_bad.exception.code, "E2EE_DECRYPT_FAILED")
        # Malformed base64 in encryptInfo must raise E2eeError instead of binascii.Error
        with self.assertRaises(e2ee.E2eeError) as ctx_b64:
            e2ee.unwrap_record_key(
                {"appKeyVersion": 100, "encryptedRecordKey": "a", "recordIV": enc_info["recordIV"]},
                keys,
            )
        self.assertEqual(ctx_b64.exception.code, "E2EE_METADATA_INVALID")

    def test_note_lists_reject_malformed_active_rows_and_preserve_explicit_tombstones(self) -> None:
        import notes as notes_mod

        class _ListClient:
            def __init__(self, data: dict[str, Any]) -> None:
                self.data = data

            def get_json(self, _path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                return 200, {"code": 0, "data": self.data}

        normal = notes_mod.list_notes_and_folders
        private = notes_mod.list_private_notes
        todo = lambda c: notes_mod.list_todos(c, {})
        for load_list, page in (
            (normal, {"lastPage": True, "entries": [None]}),
            (normal, {"lastPage": True, "entries": [{"subject": "no id"}]}),
            (normal, {"lastPage": True, "entries": [], "folders": [None]}),
            (normal, {"lastPage": True, "entries": [], "folders": [{"name": "no id"}]}),
            (private, {"lastPage": True, "entries": [None]}),
            (private, {"lastPage": True, "entries": [{"id": False}]}),
            (todo, {"hasMore": False, "records": [None]}),
            (todo, {"hasMore": False, "records": [{"contentJson": {"content": "no id"}}]}),
            (todo, {"hasMore": False, "records": [{"id": "t", "contentJson": None}]}),
            (todo, {"hasMore": False, "records": [{"id": "t", "contentJson": {"entity": []}}]}),
        ):
            with self.subTest(page=page):
                with self.assertRaises(auth.MiCloudError) as err:
                    load_list(_ListClient(page))
                self.assertEqual(err.exception.code, "PAGINATION_INCOMPLETE")

        entries, folders = normal(_ListClient({
            "lastPage": True,
            "entries": [
                {"id": "n", "folderId": "4"},
                {"id": "gone", "folderId": "0"},
                {"id": "gone", "status": "deleted"},
                {"folderId": "2"},  # private row is outside the ordinary list
                {"status": "deleted"},
            ],
            "folders": [{"id": "4", "name": "work"}, {"status": "deleted"}, {"id": "2"}],
        }))
        self.assertEqual([e["id"] for e in entries], ["n"])
        self.assertEqual(folders["4"], "work")
        self.assertNotIn("2", folders)
        self.assertEqual(private(_ListClient({
            "lastPage": True, "entries": [{"id": "gone"}, {"id": "gone", "status": "deleted"}],
        })), [])
        records = todo(_ListClient({
            "hasMore": False,
            "records": [
                {"id": "inactive", "contentJson": {"content": "old"}},
                {"id": "inactive", "status": "deleted"},
                {"status": "deleted"},
                {"id": "direct", "contentJson": {"content": "direct"}},
                {"id": "nested", "contentJson": {"entity": {"content": "nested"}}},
            ],
        }))
        self.assertEqual({r["id"]: r["content"] for r in records}, {"direct": "direct", "nested": "nested"})
        self.assertEqual(todo(_ListClient({"hasMore": False, "records": []})), [])

    def test_note_malformed_todo_snapshot_and_shared_attachment_repair(self) -> None:
        att_bytes = b"\x89PNG\r\n\x1a\nshared-note-fixture"
        att_sha = hashlib.sha1(att_bytes).hexdigest()

        class _NoteClient:
            malformed_todo = False

            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if path.startswith("/note/full/page"):
                    return 200, {"code": 0, "data": {
                        "lastPage": True,
                        "folders": [{"id": "4", "subject": "work"}],
                        "entries": [{"id": nid, "folderId": "4"} for nid in ("n1", "n2")],
                    }}
                if path.startswith("/note/note/"):
                    nid = path.split("/")[3]
                    return 200, {"code": 0, "data": {"entry": {
                        "id": nid, "folderId": "4", "subject": f"note-{nid}", "content": "fixture",
                        "setting": {"data": [{"fileId": "shared", "mimeType": "image/png", "digest": att_sha}]},
                    }}}
                if path.startswith("/file/full/v2"):
                    return 200, {"code": 0, "data": {"kss": {
                        "secure_key": "", "blocks": [{"sha1": att_sha, "urls": ["https://example.invalid/att.png"]}],
                    }}}
                if path.startswith("/todo/v1/user/records"):
                    recs = [None] if self.malformed_todo else [{"id": "t1", "contentJson": {"content": "keep me"}}]
                    return 200, {"code": 0, "data": {"hasMore": False, "records": recs}}
                return 404, {"code": 404}

            def open_download_stream(self, _url: str, **_kw: Any) -> Any:
                return io.BytesIO(att_bytes)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            data_dir = pool / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            client = _NoteClient()
            svc = service.MiCloudBackupService(root / "state", sandbox, client_factory=lambda *_a: client, start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0)  # type: ignore[arg-type,return-value]
            try:
                aid = "acct_note_shared"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "Note", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                svc._e2ee_keys[aid] = {"micloud": [{"appKeyVersion": 100, "appKey": e2ee.b64u_encode(b"\0" * 32)}]}
                tid = svc.save_task({
                    "name": "note fixtures", "accountId": aid, "taskType": "note",
                    "targetDir": "/nas/pool0/u100/data/notes", "schedule": "manual",
                    "includeTodo": True, "noteArchiveHistory": False,
                })["task"]["id"]
                lgr = svc._get_ledger(aid)
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")

                todo_dir = data_dir / "notes" / "todos"
                initial_todos = {p.name: p.read_bytes() for p in todo_dir.iterdir() if p.is_file()}
                self.assertEqual(json.loads(initial_todos["todos.json"])["count"], 1)
                client.malformed_todo = True
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "failed")
                svc.enqueue_repair(tid, [{"itemId": "todo:json", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "failed")
                self.assertEqual({p.name: p.read_bytes() for p in todo_dir.iterdir() if p.is_file()}, initial_todos)
                client.malformed_todo = False

                ids = ["note_att:n1:shared", "note_att:n2:shared"]
                records = [lgr.get_synced_item(tid, iid) for iid in ids]
                self.assertTrue(all(records))
                rel = records[0]["relPath"]
                self.assertEqual(records[1]["relPath"], rel)
                p = data_dir / "notes" / rel
                self.assertEqual(p.read_bytes(), att_bytes)

                # Equal-length corruption is not repaired by a simple skip-on-size sync.
                p.write_bytes(b"x" * len(att_bytes))
                svc.enqueue_verify(tid, verify_mode="deep")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual({it["itemId"] for it in svc.get_verify_report(tid)["report"]["items"]}, set(ids))
                svc.enqueue_repair(tid, [{"itemId": ids[0], "action": "copy"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(lgr.get_synced_item(tid, ids[0])["relPath"], rel)
                self.assertNotEqual(p.read_bytes(), att_bytes)
                self.assertEqual({it["itemId"] for it in svc.get_verify_report(tid)["report"]["items"]}, set(ids))
                svc.enqueue_repair(tid, [{"itemId": ids[0], "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")
                self.assertEqual(p.read_bytes(), att_bytes)
                self.assertEqual(svc.get_verify_report(tid)["report"]["items"], [])

                # Both aliases also recover when their physical file is missing.
                p.unlink()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                svc.enqueue_repair(tid, [{"itemId": ids[1], "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(p.read_bytes(), att_bytes)
                self.assertEqual(svc.get_verify_report(tid)["report"]["items"], [])
                svc.enqueue_verify(tid, verify_mode="deep")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.get_verify_report(tid)["report"]["items"], [])

                # A different attachment identity sharing the path remains a legacy conflict.
                lgr.record_synced_item(task_id=tid, item_id="note_att:n3:other", album_id="4", is_shared=False,
                    file_name=p.name, rel_path=rel, size_bytes=len(att_bytes), sha1=att_sha, disk_sha1=att_sha,
                    media_type="attachment", mime_type="image/png", date_taken_ms=0)
                p.write_bytes(b"another fixture")
                svc.enqueue_verify(tid, verify_mode="deep")
                self.assertTrue(svc.run_next_job_sync())
                svc.enqueue_repair(tid, [{"itemId": ids[0], "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "failed")
                self.assertEqual(p.read_bytes(), b"another fixture")
            finally:
                svc.close()

    def test_note_service_markdown_mindmap_attachment_todo_private_history_verify_and_repair(self) -> None:
        import io

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

            app_key = os.urandom(32)
            app_key_b64 = e2ee.b64u_encode(app_key)
            png_bytes = b"\x89PNG\r\n\x1a\n" + b"note-img-data" * 5
            png_sha = hashlib.sha1(png_bytes).hexdigest()
            state = {"note1_rev": 1}

            n1_ct_v1, n1_enc_v1 = self._make_text_e2ee_payload(
                '<text>第一版笔记内容</text><input type="checkbox" checked="true">已完成事项</input><bullet>要点一</bullet>',
                app_key,
            )
            n1_ct_v2, n1_enc_v2 = self._make_text_e2ee_payload(
                '<text>第二版已修改内容</text>',
                app_key,
            )
            priv_ct, priv_enc = self._make_text_e2ee_payload("<text>机密私密笔记</text>", app_key)
            todo_ct, todo_enc = self._make_text_e2ee_payload("买牛奶", app_key)

            class _FakeNoteClient:
                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if path.startswith("/note/full/page"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "lastPage": True,
                                "syncTag": "nt1",
                                "folders": [{"id": "4", "subject": "工作", "status": "normal"}],
                                "entries": [
                                    {"id": "n1", "folderId": "4", "status": "normal", "subject": "项目笔记"},
                                    {"id": "n_mind", "folderId": "0", "status": "normal", "subject": "导图"},
                                ],
                            },
                        }
                    if path.startswith("/note/full/folder"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "lastPage": True,
                                "lastNoteId": "np1",
                                "entries": [{"id": "np1", "folderId": "2", "status": "normal", "subject": "私密日记"}],
                            },
                        }
                    if path.startswith("/note/note/n1/"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "entry": {
                                    "id": "n1",
                                    "folderId": "4",
                                    "subject": "项目笔记",
                                    "createDate": 1700000000000,
                                    "modifyDate": 1700000100000 if state["note1_rev"] == 1 else 1700000200000,
                                    "content": n1_ct_v1 if state["note1_rev"] == 1 else n1_ct_v2,
                                    "snippet": "摘要",
                                    "encryptInfo": n1_enc_v1 if state["note1_rev"] == 1 else n1_enc_v2,
                                    "setting": {
                                        "data": [{"fileId": "att1", "mimeType": "image/png", "digest": png_sha}]
                                    },
                                }
                            },
                        }
                    if path.startswith("/note/note/n_mind/"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "entry": {
                                    "id": "n_mind",
                                    "folderId": "0",
                                    "subject": "架构导图",
                                    "content": "",
                                    "extraInfo": json.dumps(
                                        {
                                            "note_content_type": "mind",
                                            "mind_content": {
                                                "text": "中心主题",
                                                "children": [{"text": "分支A"}, {"text": "分支B"}],
                                            },
                                        },
                                        ensure_ascii=False,
                                    ),
                                }
                            },
                        }
                    if path.startswith("/note/note/np1/"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "entry": {
                                    "id": "np1",
                                    "folderId": "2",
                                    "subject": "私密日记",
                                    "content": priv_ct,
                                    "snippet": priv_ct,
                                    "encryptInfo": priv_enc,
                                    "setting": {
                                        "data": [{"fileId": "att_priv", "mimeType": "image/png", "digest": png_sha}]
                                    },
                                }
                            },
                        }
                    if path.startswith("/file/full/v2"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "kss": {
                                    "secure_key": "",
                                    "blocks": [{"sha1": png_sha, "urls": ["https://example.invalid/att1.png"]}],
                                }
                            },
                        }
                    if path.startswith("/todo/v1/user/records"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "hasMore": False,
                                "syncToken": "td1",
                                "records": [
                                    {
                                        "id": "t1",
                                        "status": "normal",
                                        "contentJson": {
                                            "entity": {
                                                "id": "t1",
                                                "content": todo_ct,
                                                "plainText": todo_ct,
                                                "isFinish": 0,
                                                "encryptInfo": todo_enc,
                                            }
                                        },
                                    }
                                ],
                            },
                        }
                    return 404, {"code": 404}

                def open_download_stream(self, _url: str, **_kw: Any) -> Any:
                    return io.BytesIO(png_bytes)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda _s, _cb: _FakeNoteClient(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_note"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "Note", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                svc._e2ee_keys[aid] = {"micloud": [{"appKeyVersion": 100, "appKey": app_key_b64}]}

                summary = svc.get_note_summary(aid)
                self.assertEqual(summary["noteCount"], 2)
                self.assertEqual(summary["privateNoteCount"], 1)
                self.assertEqual(summary["todoCount"], 1)

                # Private notes require confirmation & dot-forbidden validation
                with self.assertRaises(service.MiCloudError) as ctx_conf:
                    svc.save_task(
                        {
                            "name": "云笔记",
                            "accountId": aid,
                            "taskType": "note",
                            "targetDir": "/nas/pool0/u100/data/notes",
                            "includePrivateNotes": True,
                            "privateNotesConfirmed": False,
                            "privateFolderName": "私密笔记",
                        }
                    )
                self.assertEqual(ctx_conf.exception.code, "PRIVATE_CONFIRM_REQUIRED")
                with self.assertRaises(SecurityBoundaryError) as ctx_dot:
                    svc.save_task(
                        {
                            "name": "云笔记",
                            "accountId": aid,
                            "taskType": "note",
                            "targetDir": "/nas/pool0/u100/data/notes",
                            "includePrivateNotes": True,
                            "privateNotesConfirmed": True,
                            "privateFolderName": ".hidden",
                        }
                    )
                self.assertEqual(ctx_dot.exception.code, "PRIVATE_FOLDER_DOT_FORBIDDEN")

                tid = svc.save_task(
                    {
                        "name": "云笔记完整备份",
                        "accountId": aid,
                        "taskType": "note",
                        "targetDir": "/nas/pool0/u100/data/notes",
                        "includeTodo": True,
                        "noteArchiveHistory": True,
                        "includePrivateNotes": True,
                        "privateNotesConfirmed": True,
                        "privateParentPath": "/nas/pool0/u100/data/notes_priv_parent",
                        "privateFolderName": "私密笔记",
                        "privateHideDot": True,
                        "schedule": "manual",
                    }
                )["task"]["id"]

                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())

                notes_root = data_dir / "notes"
                priv_root = data_dir / "notes_priv_parent" / ".私密笔记"
                work_mds = list((notes_root / "工作").glob("*.md"))
                self.assertEqual(len(work_mds), 1)
                md_text = work_mds[0].read_text(encoding="utf-8")
                self.assertIn("第一版笔记内容", md_text)
                self.assertIn("- [x] 已完成事项", md_text)
                self.assertIn("- 要点一", md_text)
                self.assertIn("attachments/att1.png", md_text)
                self.assertEqual((notes_root / "工作" / "attachments" / "att1.png").read_bytes(), png_bytes)
                # Raw JSON must NOT contain encryptInfo
                work_json = list((notes_root / "工作").glob("*.json"))[0].read_text(encoding="utf-8")
                self.assertNotIn("encryptInfo", work_json)
                # Mindmap rendered
                mind_md = list((notes_root / "未分类").glob("*.md"))[0].read_text(encoding="utf-8")
                self.assertIn("## 中心主题", mind_md)
                self.assertIn("- 分支A", mind_md)
                # Todos rendered
                todo_md = (notes_root / "todos" / "todos.md").read_text(encoding="utf-8")
                self.assertIn("买牛奶", todo_md)
                # Private note isolated under .私密笔记
                priv_mds = list(priv_root.glob("*.md"))
                self.assertEqual(len(priv_mds), 1)
                self.assertIn("机密私密笔记", priv_mds[0].read_text(encoding="utf-8"))
                self.assertEqual(list(notes_root.rglob("*私密日记*")), [])

                # Edit n1 -> old version archived to _history/
                state["note1_rev"] = 2
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertIn("第二版已修改内容", work_mds[0].read_text(encoding="utf-8"))
                hist_mds = list((notes_root / paths.DRIVE_HISTORY_DIR_NAME).rglob("*.md"))
                self.assertEqual(len(hist_mds), 1)
                self.assertIn("第一版笔记内容", hist_mds[0].read_text(encoding="utf-8"))

                # Unchanged sync must download 0 files and must NOT bloat _history/todos/
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                latest_note_run = svc.list_runs(task_id=tid, limit=1)[0]
                self.assertEqual(latest_note_run["downloadedCount"], 0)
                todos_hist_dir = notes_root / paths.DRIVE_HISTORY_DIR_NAME / "todos"
                self.assertFalse(todos_hist_dir.exists())

                # Verify & repair private note attachment (with missing attachments dir)
                priv_att = priv_root / "attachments" / "att_priv.png"
                self.assertEqual(priv_att.read_bytes(), png_bytes)
                priv_att.unlink()
                (priv_root / "attachments").rmdir()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                rep_priv = svc.get_verify_report(tid)["report"]
                self.assertEqual(rep_priv["missingCount"], 1)
                self.assertEqual(rep_priv["items"][0]["itemId"], "note_att:np1:att_priv")
                svc.enqueue_repair(tid, [{"itemId": "note_att:np1:att_priv", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(priv_att.read_bytes(), png_bytes)

                # Remove todo md -> quick verify detects missing -> repair restores
                (notes_root / "todos" / "todos.md").unlink()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                rep = svc.get_verify_report(tid)["report"]
                self.assertEqual(rep["missingCount"], 1)
                self.assertEqual(rep["items"][0]["itemId"], "todo:md")
                svc.enqueue_repair(tid, [{"itemId": "todo:md", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertIn("买牛奶", (notes_root / "todos" / "todos.md").read_text(encoding="utf-8"))

                # Reserved folder disambiguation (`_history`, `todos`/`TODOS`), XML <quote> & comparison operators,
                # exact attachment ID precedence, and single corrupt E2EE note isolation
                import notes as _notes_mod
                import structured_io as _sio_mod

                self.assertNotEqual(
                    _sio_mod.sanitize_structured_name("_history", "123456", reserved_names=frozenset({"_history", "todos"})).lower(),
                    "_history",
                )
                self.assertNotEqual(
                    _sio_mod.sanitize_structured_name("TODOS", "123456", reserved_names=frozenset({"_history", "todos"})).lower(),
                    "todos",
                )
                quote_md = _notes_mod.note_xml_to_markdown(
                    {"id": "q1", "content": "<quote>引用文本</quote>"},
                    "未分类",
                )
                self.assertIn("> 引用文本", quote_md)
                bold_md = _notes_mod.note_xml_to_markdown(
                    {"id": "b1", "content": "<b>Bold text</b>"},
                    "未分类",
                )
                self.assertIn("**Bold text**", bold_md)
                cmp_md = _notes_mod.note_xml_to_markdown(
                    {"id": "c1", "content": "<text>if x < 5 then ok\nand y > 3"},
                    "未分类",
                )
                self.assertIn("if x < 5 then ok", cmp_md)
                self.assertIn("and y > 3", cmp_md)
                used_att_keys: set[str] = set()
                replaced = _notes_mod._replace_smiley_attachments(
                    "☺ 12345678",
                    {"1234567890": "attachments/long.png", "12345678": "attachments/exact.png"},
                    used_att_keys,
                )
                self.assertIn("attachments/exact.png", replaced)
                self.assertNotIn("long.png", replaced)

                # Corrupt E2EE note must be recorded individually without aborting sibling notes
                bad_ct_raw = bytearray(e2ee.b64u_decode(n1_ct_v2))
                bad_ct_raw[-1] ^= 0xFF
                orig_get_json = _FakeNoteClient.get_json

                def _corrupt_note_get_json(self_c: Any, path: str, **kw: Any) -> tuple[int, dict[str, Any]]:
                    if path.startswith("/note/note/n1/"):
                        st, payload = orig_get_json(self_c, path, **kw)
                        payload["data"]["entry"]["content"] = e2ee.b64u_encode(bytes(bad_ct_raw))
                        return st, payload
                    return orig_get_json(self_c, path, **kw)

                _FakeNoteClient.get_json = _corrupt_note_get_json  # type: ignore[method-assign]
                try:
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    # Repair batch containing corrupt note + healthy todo must isolate corrupt note
                    (notes_root / "todos" / "todos.md").unlink()
                    svc.enqueue_repair(
                        tid,
                        [
                            {"itemId": "note_md:n1", "action": "overwrite"},
                            {"itemId": "todo:md", "action": "redownload"},
                        ],
                    )
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "partial")
                    self.assertTrue((notes_root / "todos" / "todos.md").is_file())
                finally:
                    _FakeNoteClient.get_json = orig_get_json  # type: ignore[method-assign]
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "partial")
                self.assertTrue(any(it["itemId"] == "note:n1" for it in svc.list_failed_items(tid)["items"]))
                # note-summary cache works and invalidates on refresh=True / refresh_account
                self.assertTrue(svc.get_note_summary(aid, refresh=False)["cached"])
                self.assertFalse(svc.get_note_summary(aid, refresh=True)["cached"])
                # 409 TASK_RUNNING when changing targetDir while task is active
                with svc._queue_cond:
                    svc._active_job = {"taskId": tid, "accountId": aid, "cancel": threading.Event(), "progress": {}}
                try:
                    with self.assertRaises(service.MiCloudError) as ctx_run:
                        svc.save_task(
                            {
                                "id": tid,
                                "name": "云笔记完整备份",
                                "accountId": aid,
                                "taskType": "note",
                                "targetDir": "/nas/pool0/u100/data/notes_moved",
                                "schedule": "manual",
                            }
                        )
                    self.assertEqual(ctx_run.exception.code, "TASK_RUNNING")
                finally:
                    with svc._queue_cond:
                        svc._active_job = None
            finally:
                svc.close()

    def test_contact_service_initdata_vcard_avatar_fallback_snapshots_retention_verify_and_repair(self) -> None:
        import io

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

            vcf_v1 = (
                "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:张三\r\nTEL;TYPE=CELL:13800001111\r\nEND:VCARD\r\n"
            ).encode("utf-8")
            vcf_v2 = (
                "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:张三\r\nTEL;TYPE=CELL:13800001111\r\nEND:VCARD\r\n"
                "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:李四\r\nTEL;TYPE=CELL:13900002222\r\nEND:VCARD\r\n"
            ).encode("utf-8")
            avatar_jpg = b"\xff\xd8\xff\xe0avatar-bytes"
            state = {"step": 1, "initdata_fail": False}

            class _FakeContactClient:
                origin = "https://i.mi.com"

                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if path.startswith("/contacts/initdata"):
                        if state["initdata_fail"]:
                            return 200, {"code": 10016, "description": "error"}
                        return 200, {
                            "code": 0,
                            "data": {
                                "lastPage": True,
                                "syncTag": "1",
                                "syncIgnoreTag": "1",
                                "group": [{"id": "g1", "name": "家人"}],
                                "content": {
                                    "c1": {
                                        "id": "c1",
                                        "content": {
                                            "displayName": "张三",
                                            "phoneNumbers": [{"value": "13800001111", "type": "mobile"}],
                                            "photo": [{"type": "photo", "value": "av_123"}],
                                        },
                                    }
                                },
                            },
                        }
                    return 404, {"code": 404}

                def open_download_stream(self, url: str, **_kw: Any) -> Any:
                    if "/contacts/export" in url:
                        return io.BytesIO(vcf_v2 if state["step"] >= 2 else vcf_v1)
                    if "fileid=av_123" in url:
                        return io.BytesIO(avatar_jpg)
                    return io.BytesIO(b"")

                def open_session_stream(self, path_and_query: str, **_kw: Any) -> Any:
                    return self.open_download_stream(path_and_query)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda _s, _cb: _FakeContactClient(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_ct"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "Ct", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                tid = svc.save_task(
                    {
                        "name": "通讯录",
                        "accountId": aid,
                        "taskType": "contact",
                        "targetDir": "/nas/pool0/u100/data/contacts",
                        "contactSnapshotRetention": 1,
                        "schedule": "manual",
                    }
                )["task"]["id"]

                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                cdir = data_dir / "contacts"
                self.assertEqual((cdir / "contacts_latest.vcf").read_bytes(), vcf_v1)
                j1 = json.loads((cdir / "contacts_latest.json").read_text(encoding="utf-8"))
                self.assertEqual(j1["source"], "initdata")
                self.assertEqual(len(list((cdir / "avatars").glob("*.jpg"))), 1)
                self.assertEqual(len(list((cdir / "snapshots").glob("*.vcf"))), 1)

                # Unchanged sync must skip avatar/vcf/json and keep snapshot count at 1
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["downloadedCount"], 0)
                self.assertEqual(len(list((cdir / "snapshots").glob("*.vcf"))), 1)

                # Step 2: initdata fails -> fallback to parsing vCard; retention=1 prunes older snapshot
                state["step"] = 2
                state["initdata_fail"] = True
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((cdir / "contacts_latest.vcf").read_bytes(), vcf_v2)
                j2 = json.loads((cdir / "contacts_latest.json").read_text(encoding="utf-8"))
                self.assertEqual(j2["source"], "vcard_fallback")
                self.assertEqual(j2["contactCount"], 2)
                self.assertEqual(len(list((cdir / "snapshots").glob("*.vcf"))), 1)

                # Verify & repair missing vcf
                (cdir / "contacts_latest.vcf").unlink()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                rep = svc.get_verify_report(tid)["report"]
                self.assertEqual(rep["missingCount"], 1)
                self.assertEqual(rep["items"][0]["itemId"], "contact:vcf")
                svc.enqueue_repair(tid, [{"itemId": "contact:vcf", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((cdir / "contacts_latest.vcf").read_bytes(), vcf_v2)

                # Strict contactSnapshotRetention validation rejects bool & fractional float
                for bad_ret in (True, 10.9, "abc"):
                    with self.assertRaises(service.MiCloudError) as ctx_ret:
                        svc.save_task(
                            {
                                "id": tid,
                                "name": "通讯录",
                                "accountId": aid,
                                "taskType": "contact",
                                "targetDir": "/nas/pool0/u100/data/contacts",
                                "contactSnapshotRetention": bad_ret,
                                "schedule": "manual",
                            }
                        )
                    self.assertEqual(ctx_ret.exception.code, "TASK_INVALID_RETENTION")

                # Lowering retention prunes older snapshots even when content is unchanged
                snap_dir = cdir / "snapshots"
                for idx in (1, 2, 10):
                    (snap_dir / f"contacts_20260101_000000_{idx}.vcf").write_bytes(vcf_v1)
                    (snap_dir / f"contacts_20260101_000000_{idx}.json").write_text(
                        json.dumps({"contacts": [{"displayName": "张三"}]}), encoding="utf-8"
                    )
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(len(list(snap_dir.glob("*.vcf"))), 1)

                # vCard QP decoding (with soft line break), group prefix, multi-TYPE, escaping & semicolon split
                import contacts as _contacts_mod

                qp_vcf = (
                    "BEGIN:VCARD\r\n"
                    "VERSION:2.1\r\n"
                    "FN;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:=E5=BC=A0=\r\n"
                    "=E4=B8=89\r\n"
                    "item1.TEL;TYPE=CELL;TYPE=PREF:13800009999\r\n"
                    "ORG:研发\\;一部;二组\r\n"
                    "NOTE:C:\\\\notes\r\n"
                    "END:VCARD\r\n"
                ).encode("utf-8")
                parsed_qp = _contacts_mod.parse_vcard_contacts(qp_vcf)
                self.assertEqual(len(parsed_qp), 1)
                self.assertEqual(parsed_qp[0]["displayName"], "张三")
                self.assertEqual(parsed_qp[0]["phoneNumbers"], [{"value": "13800009999", "type": "CELL,PREF"}])
                self.assertEqual(parsed_qp[0]["organizations"][0]["value"], "研发;一部 / 二组")
                self.assertEqual(parsed_qp[0]["note"], "C:\\notes")

                # QP trailing '=' before END:VCARD must NOT swallow END:VCARD; mixed UTF-8 preserved
                edge_vcf = (
                    "BEGIN:VCARD\r\n"
                    "VERSION:2.1\r\n"
                    "FN;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:Alice=\r\n"
                    "END:VCARD\r\n"
                    "BEGIN:VCARD\r\n"
                    "VERSION:2.1\r\n"
                    "FN;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:张=E4=B8=89\r\n"
                    "END:VCARD\r\n"
                ).encode("utf-8")
                parsed_edge = _contacts_mod.parse_vcard_contacts(edge_vcf)
                self.assertEqual([c["displayName"] for c in parsed_edge], ["Alice", "张三"])
            finally:
                svc.close()

    def test_sms_and_calllog_service_e2ee_contact_lookup_append_only_exports_verify_and_repair(self) -> None:
        import io

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

            app_key = os.urandom(32)
            app_key_b64 = e2ee.b64u_encode(app_key)
            sms_body_1, sms_enc_1 = self._make_text_e2ee_payload("验证码 123456", app_key)
            sms_body_locked, sms_enc_locked = self._make_text_e2ee_payload("重要收藏短信", app_key)
            call_num_1, call_enc_1 = self._make_text_e2ee_payload("+8613800001111", app_key)
            state = {"cloud_has_m1": True, "cloud_has_c1": True}

            vcf = "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:王五\r\nTEL;TYPE=CELL:13800001111\r\nEND:VCARD\r\n".encode("utf-8")

            class _FakeSmsCallClient:
                origin = "https://i.mi.com"

                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if path.startswith("/contacts/initdata"):
                        return 200, {"code": 10016}
                    if path.startswith("/sms/full/thread?"):
                        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
                        entries = [] if query.get("syncTag") == ["1"] else [
                            {"operation": "add", "entry": {"threadId": "th1", "snippet": sms_body_1}}
                        ]
                        return 200, {
                            "code": 0,
                            "data": {
                                "watermark": {"syncTag": "1", "syncThreadTag": "1"},
                                "entries": entries,
                            },
                        }
                    if "/pagination?" in path:
                        msgs = []
                        if state["cloud_has_m1"]:
                            msgs.append(
                                {
                                    "id": "m1",
                                    "threadId": "th1",
                                    "address": "13800001111",
                                    "body": sms_body_1,
                                    "folder": 0,
                                    "localTime": 1700000000000,
                                    "locked": False,
                                    "encryptInfo": sms_enc_1,
                                }
                            )
                        return 200, {"code": 0, "data": {"nodata": True, "syncTag": "p1", "entries": msgs}}
                    if path.startswith("/sms/locked?"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "watermark": {"syncTag": "", "syncSmsTag": ""},
                                "hasMore": False,
                                "entries": [
                                    {
                                        "id": "m_lock",
                                        "threadId": "th1",
                                        "address": "13800001111",
                                        "body": sms_body_locked,
                                        "folder": 0,
                                        "localTime": 1700000100000,
                                        "encryptInfo": sms_enc_locked,
                                    }
                                ],
                            },
                        }
                    if path.startswith("/phonecall/full?"):
                        recs = []
                        if state["cloud_has_c1"]:
                            recs.append(
                                {
                                    "id": "cl1",
                                    "number": call_num_1,
                                    "type": "incoming",
                                    "duration": 125,
                                    "date": 1700000200000,
                                    "channel": 1,
                                    "encryptInfo": call_enc_1,
                                }
                            )
                        return 200, {"code": 0, "data": {"lastPage": True, "syncTag": "ct1", "entries": recs}}
                    return 404, {"code": 404}

                def open_download_stream(self, url: str, **_kw: Any) -> Any:
                    if "/contacts/export" in url:
                        return io.BytesIO(vcf)
                    return io.BytesIO(b"")

                def open_session_stream(self, path_and_query: str, **_kw: Any) -> Any:
                    return self.open_download_stream(path_and_query)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda _s, _cb: _FakeSmsCallClient(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_sc"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "SC", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                svc._e2ee_keys[aid] = {"micloud": [{"appKeyVersion": 100, "appKey": app_key_b64}]}

                t_sms = svc.save_task(
                    {
                        "name": "短信归档",
                        "accountId": aid,
                        "taskType": "sms",
                        "targetDir": "/nas/pool0/u100/data/sms",
                        "smsIncludeLocked": True,
                        "smsExportMarkdown": True,
                        "smsExportCsv": True,
                        "smsLookupContacts": True,
                        "realtimeEnabled": True,
                        "schedule": "manual",
                    }
                )["task"]["id"]
                t_call_resp = svc.save_task(
                    {
                        "name": "通话记录归档",
                        "accountId": aid,
                        "taskType": "calllog",
                        "targetDir": "/nas/pool0/u100/data/calllog",
                        "calllogExportCsv": True,
                        "calllogLookupContacts": True,
                        "realtimeEnabled": True,
                        "schedule": "manual",
                    }
                )
                # calllog has no official MiPush watermark -> backend forces realtimeEnabled=False
                self.assertFalse(t_call_resp["task"]["realtimeEnabled"])
                t_call = t_call_resp["task"]["id"]

                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                sms_dir = data_dir / "sms"
                sms_json = json.loads((sms_dir / "sms_archive.json").read_text(encoding="utf-8"))
                self.assertEqual(sms_json["count"], 2)
                self.assertEqual(sms_json["messages"][0]["contactName"], "王五")
                self.assertEqual(sms_json["messages"][0]["body"], "验证码 123456")
                self.assertTrue(sms_json["messages"][1]["locked"])
                self.assertNotIn("encryptInfo", (sms_dir / "sms_archive.json").read_text(encoding="utf-8"))
                conv_md = list((sms_dir / "conversations").glob("*.md"))[0].read_text(encoding="utf-8")
                self.assertIn("# 王五 (13800001111)", conv_md)
                self.assertIn("重要收藏短信", conv_md)

                svc.enqueue_task(t_call, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                call_dir = data_dir / "calllog"
                call_json = json.loads((call_dir / "calllog_archive.json").read_text(encoding="utf-8"))
                self.assertEqual(call_json["count"], 1)
                self.assertEqual(call_json["records"][0]["contactName"], "王五")
                self.assertEqual(call_json["records"][0]["number"], "+8613800001111")
                self.assertIn("王五", (call_dir / "calllog_archive.csv").read_bytes().decode("utf-8-sig"))

                # Cloud deletes m1 and cl1 -> append-only merge MUST retain historical records locally
                state["cloud_has_m1"] = False
                state["cloud_has_c1"] = False
                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(json.loads((sms_dir / "sms_archive.json").read_text(encoding="utf-8"))["count"], 2)
                svc.enqueue_task(t_call, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(json.loads((call_dir / "calllog_archive.json").read_text(encoding="utf-8"))["count"], 1)

                # Verify & repair CSV for calllog
                (call_dir / "calllog_archive.csv").unlink()
                svc.enqueue_verify(t_call, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                rep = svc.get_verify_report(t_call)["report"]
                self.assertEqual(rep["missingCount"], 1)
                self.assertEqual(rep["items"][0]["itemId"], "calllog:csv")
                svc.enqueue_repair(t_call, [{"itemId": "calllog:csv", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue((call_dir / "calllog_archive.csv").is_file())

                # Multi-watermark dispatch: note (includeTodo on/off), contact, sms
                t_note_no_todo = svc.save_task(
                    {
                        "name": "仅笔记",
                        "accountId": aid,
                        "taskType": "note",
                        "targetDir": "/nas/pool0/u100/data/note_only",
                        "includeTodo": False,
                        "realtimeEnabled": True,
                        "schedule": "manual",
                    }
                )["task"]["id"]
                t_note_todo = svc.save_task(
                    {
                        "name": "笔记加待办",
                        "accountId": aid,
                        "taskType": "note",
                        "targetDir": "/nas/pool0/u100/data/note_todo",
                        "includeTodo": True,
                        "realtimeEnabled": True,
                        "schedule": "manual",
                    }
                )["task"]["id"]
                t_ct = svc.save_task(
                    {
                        "name": "通讯录实时",
                        "accountId": aid,
                        "taskType": "contact",
                        "targetDir": "/nas/pool0/u100/data/ct_rt",
                        "realtimeEnabled": True,
                        "schedule": "manual",
                    }
                )["task"]["id"]
                svc._handle_realtime_trigger(aid, frozenset({mipush.TODO_WATERMARK_NAME}))
                with svc._queue_cond:
                    q_todo = [j["taskId"] for j in svc._queue]
                    svc._queue.clear()
                self.assertEqual(q_todo, [t_note_todo])
                self.assertNotIn(t_note_no_todo, q_todo)

                svc._handle_realtime_trigger(aid, frozenset({mipush.CONTACT_WATERMARK_NAME}))
                with svc._queue_cond:
                    q_ct = [j["taskId"] for j in svc._queue]
                    svc._queue.clear()
                self.assertEqual(q_ct, [t_ct])

                svc._handle_realtime_trigger(aid, frozenset({mipush.SMS_WATERMARK_NAME}))
                with svc._queue_cond:
                    q_sms = [j["taskId"] for j in svc._queue]
                    svc._queue.clear()
                self.assertEqual(q_sms, [t_sms])

                # Colliding sanitized SMS conversation filenames must stay distinct
                import calllog as _calllog_mod
                import sms as _sms_mod
                import structured_io as _sio_mod

                coll_mds = _sms_mod.build_sms_conversation_markdowns(
                    [
                        {"id": "x1", "address": "10086:1", "body": "a", "folder": 0, "localTime": 1700000000000},
                        {"id": "x2", "address": "10086/1", "body": "b", "folder": 0, "localTime": 1700000001000},
                    ],
                    {},
                )
                self.assertEqual(len(coll_mds), 2)
                self.assertNotEqual(coll_mds[0][1].lower(), coll_mds[1][1].lower())

                # Fallback thread_<tid> must NOT match contact phone map, recipients list & multiline body format cleanly
                fb_mds = _sms_mod.build_sms_conversation_markdowns(
                    [
                        {"id": "x3", "threadId": "13800001111", "body": "第一行\n第二行", "folder": 0, "localTime": "bad"},
                    ],
                    {"13800001111": "王五"},
                )
                self.assertEqual(fb_mds[0][0], "thread_13800001111")
                self.assertTrue(fb_mds[0][2].startswith("# thread_13800001111\n"))
                self.assertNotIn("王五", fb_mds[0][2])
                self.assertIn("第一行\n  第二行", fb_mds[0][2])

                # Empty/whitespace IDs do not overwrite each other; CSV neutralizes formula injection
                merged_empty = _sms_mod.merge_sms_records(
                    [],
                    [
                        {"id": "", "recipients": ["10086", "10010"], "body": "=1+1", "localTime": "not-a-num"},
                        {"id": "  ", "address": "+8613800001111", "body": "@SUM(A1)", "localTime": 1700000000000},
                    ],
                    {},
                )
                self.assertEqual(len(merged_empty), 2)
                csv_text = _sms_mod.render_sms_csv(merged_empty, {}).decode("utf-8-sig")
                self.assertIn("'=1+1", csv_text)
                self.assertIn("'@SUM(A1)", csv_text)
                self.assertIn("+8613800001111", csv_text)
                self.assertNotIn("'+8613800001111", csv_text)
                self.assertEqual(_sio_mod._neutralize_csv_cell("\n=SUM(1,2)"), "'\n=SUM(1,2)")
                self.assertEqual(_sio_mod._neutralize_csv_cell(" =SUM(1,2)"), "' =SUM(1,2)")

                # Anonymous SMS with same timestamp/peer/body but different folder must not collide
                merged_anon_dir = _sms_mod.merge_sms_records(
                    [],
                    [
                        {"id": "", "address": "10086", "body": "same", "folder": 0, "localTime": 1700000000000},
                        {"id": "", "address": "10086", "body": "same", "folder": 1, "localTime": 1700000000000},
                    ],
                    {},
                )
                self.assertEqual(len(merged_anon_dir), 2)

                merged_calls_empty = _calllog_mod.merge_calllog_records(
                    [],
                    [
                        {"id": "", "number": "10086", "type": "incoming", "duration": "12.5", "date": "bad"},
                        {"id": " ", "number": "10010", "type": "outgoing", "duration": 30, "date": 1700000000000},
                    ],
                    {},
                )
                self.assertEqual(len(merged_calls_empty), 2)
                self.assertIn("12", _calllog_mod.render_calllog_csv(merged_calls_empty, {}).decode("utf-8-sig"))
                self.assertFalse(_sio_mod.safe_bool("false", True))

                # Corrupt sms_archive.json must abort sync rather than silently wiping local history
                sms_archive_path = sms_dir / "sms_archive.json"
                sms_csv_path = sms_dir / "sms_archive.csv"
                orig_csv_bytes = sms_csv_path.read_bytes()
                sms_archive_path.write_bytes(b'{"count": 2, "messages": [')
                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_sms, limit=1)[0]["status"], "failed")
                self.assertEqual(sms_archive_path.read_bytes(), b'{"count": 2, "messages": [')
                # Batch repair with sms:json(copy) + sms:csv(overwrite) must NOT overwrite existing CSV
                # and must keep the original corrupt sms_archive.json intact
                svc.enqueue_repair(
                    t_sms,
                    [
                        {"itemId": "sms:json", "action": "copy"},
                        {"itemId": "sms:csv", "action": "overwrite"},
                    ],
                )
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_sms, limit=1)[0]["status"], "partial")
                self.assertEqual(sms_archive_path.read_bytes(), b'{"count": 2, "messages": [')
                self.assertEqual(sms_csv_path.read_bytes(), orig_csv_bytes)
                # Explicit repair(overwrite) backs up corrupt file to _history/ before writing
                svc.enqueue_repair(t_sms, [{"itemId": "sms:json", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue(list((sms_dir / paths.DRIVE_HISTORY_DIR_NAME).rglob("*.json")))
                self.assertEqual(json.loads(sms_archive_path.read_text(encoding="utf-8"))["count"], 1)

                # Corrupt calllog_archive.json must also abort sync
                cl_archive_path = call_dir / "calllog_archive.json"
                cl_archive_path.write_bytes(b'{"broken":')
                svc.enqueue_task(t_call, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_call, limit=1)[0]["status"], "failed")
                self.assertEqual(cl_archive_path.read_bytes(), b'{"broken":')
            finally:
                svc.close()

    def test_cross_type_dir_isolation_and_case_insensitive_overlap(self) -> None:
        import drive

        self.assertTrue(service._paths_overlap("/nas/pool0/u100/data/Backup", "/nas/pool0/u100/data/backup"))
        self.assertTrue(service._paths_overlap("/nas/pool0/u100/data/Café", "/nas/pool0/u100/data/Cafe\u0301/sub"))

        drv_bytes = b"drive-original-contacts-bytes-must-not-be-overwritten-123"
        drv_sha = hashlib.sha1(drv_bytes).hexdigest()
        vcf_bytes = b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Alice\r\nTEL:13800001111\r\nEND:VCARD\r\n"

        class _Client:
            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if "/drive/v2/user/records/sync" in path:
                    return 200, {
                        "code": 0,
                        "data": {
                            "hasMore": False,
                            "syncToken": "t1",
                            "list": [
                                {
                                    "id": "f1",
                                    "parentId": "0",
                                    "type": "file",
                                    "name": "contacts_latest.vcf",
                                    "status": "normal",
                                    "privacyStatus": "NORMAL",
                                    "size": len(drv_bytes),
                                    "sha1": drv_sha,
                                }
                            ],
                        },
                    }
                if "/files/download" in path:
                    return 200, {
                        "code": 0,
                        "data": {
                            "downLoads": [
                                {"kss": {"secure_key": "", "blocks": [{"sha1": drv_sha, "urls": ["https://example.invalid/c"]}]}}
                            ]
                        },
                    }
                if "/contacts/initdata" in path:
                    return 200, {"code": 10016}
                return 404, {"code": 404}

            def open_download_stream(self, _url: str, **_kw: Any) -> Any:
                return io.BytesIO(drv_bytes)

            def open_session_stream(self, path_and_query: str, **_kw: Any) -> Any:
                if "/contacts/export" in path_and_query:
                    return io.BytesIO(vcf_bytes)
                raise auth.MiCloudError("HTTP_NOT_FOUND", "not found", 404)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u100" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda *_a: _Client(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                for aid in ("acct_a", "acct_b"):
                    svc._accounts_meta[aid] = {"userId": "100", "nickname": aid, "status": "ok"}
                    svc._sessions[aid] = {"userId": "100", "deviceId": "d", "cloudCookies": {"serviceToken": "s"}}

                t_drv = svc.save_task(
                    {
                        "name": "云盘",
                        "accountId": "acct_a",
                        "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/Shared",
                        "driveScope": "all",
                        "schedule": "manual",
                    }
                )["task"]["id"]
                svc.enqueue_task(t_drv, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                drv_file = pool / "u100" / "data" / "Shared" / "contacts_latest.vcf"
                self.assertEqual(drv_file.read_bytes(), drv_bytes)

                # Same dir, nested child, case-folded alias, cross-account, and private path crossover all blocked
                for bad_target, acct in (
                    ("/nas/pool0/u100/data/Shared", "acct_a"),
                    ("/nas/pool0/u100/data/shared/sub", "acct_a"),
                    ("/nas/pool0/u100/data/SHARED", "acct_b"),
                ):
                    with self.assertRaises(service.MiCloudError) as ctx:
                        svc.save_task(
                            {
                                "name": "冲突通讯录",
                                "accountId": acct,
                                "taskType": "contact",
                                "targetDir": bad_target,
                                "schedule": "manual",
                            }
                        )
                    self.assertEqual(ctx.exception.code, "TASK_DIR_CONFLICT")

                with self.assertRaises(service.MiCloudError) as ctx_priv:
                    svc.save_task(
                        {
                            "name": "冲突私密笔记",
                            "accountId": "acct_a",
                            "taskType": "note",
                            "targetDir": "/nas/pool0/u100/data/NoteOnly",
                            "includePrivateNotes": True,
                            "privateNotesConfirmed": True,
                            "privateParentPath": "/nas/pool0/u100/data/shared",
                            "privateFolderName": "私密",
                            "privateHideDot": True,
                            "schedule": "manual",
                        }
                    )
                self.assertEqual(ctx_priv.exception.code, "TASK_DIR_CONFLICT")

                # Legacy overlapping config injected directly must refuse sync & non-forget repair
                t_legacy = svc.save_task(
                    {
                        "name": "历史通讯录",
                        "accountId": "acct_a",
                        "taskType": "contact",
                        "targetDir": "/nas/pool0/u100/data/ContactsOK",
                        "schedule": "manual",
                    }
                )["task"]["id"]
                with svc._lock:
                    svc._tasks[t_legacy]["targetDir"] = "/nas/pool0/u100/data/Shared"
                with self.assertRaises(service.MiCloudError) as ctx_enq:
                    svc.enqueue_task(t_legacy, mode="sync", trigger_type="manual")
                self.assertEqual(ctx_enq.exception.code, "TASK_DIR_CONFLICT")
                with self.assertRaises(service.MiCloudError) as ctx_rep:
                    svc.enqueue_repair(t_legacy, [{"itemId": "contact:vcf", "action": "overwrite"}])
                self.assertEqual(ctx_rep.exception.code, "TASK_DIR_CONFLICT")
                # Direct queue bypass inside _execute_job also refuses to touch Drive file
                with svc._queue_cond:
                    svc._queue.append(
                        {
                            "taskId": t_legacy,
                            "taskName": "历史通讯录",
                            "taskType": "contact",
                            "accountId": "acct_a",
                            "mode": "sync",
                            "triggerType": "manual",
                            "extra": {},
                        }
                    )
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_legacy, limit=1)[0]["status"], "failed")
                self.assertEqual(drv_file.read_bytes(), drv_bytes)

                # Separate dir succeeds cleanly
                svc.save_task(
                    {
                        "id": t_legacy,
                        "name": "历史通讯录",
                        "accountId": "acct_a",
                        "taskType": "contact",
                        "targetDir": "/nas/pool0/u100/data/ContactsOK",
                        "schedule": "manual",
                    }
                )
                svc.enqueue_task(t_legacy, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((pool / "u100" / "data" / "ContactsOK" / "contacts_latest.vcf").read_bytes(), vcf_bytes)
                self.assertEqual(drv_file.read_bytes(), drv_bytes)
            finally:
                svc.close()

    def test_contact_stream_renew_failure_only_expires_accounts_on_rejection(self) -> None:
        for raises_http_error in (False, True):
            for renew_status, run_status, account_status in ((503, "failed", "ok"), (403, "auth_expired", "auth_expired")):
                with self.subTest(raises_http_error=raises_http_error, renew_status=renew_status):
                    def open_stream(req, _timeout):
                        self.assertEqual(urllib.parse.urlsplit(req.full_url).path, "/contacts/export")
                        if raises_http_error:
                            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)
                        return _make_fake_response(b"", 401)

                    def http(url, **_kwargs):
                        if "/contacts/initdata" in url:
                            return 200, {}, b'{"code":0,"data":{"lastPage":true,"content":[],"group":[]}}'
                        if "/pass/serviceLogin" in url or "/api/user/login" in url:
                            return renew_status, {}, b""
                        return 200, {}, b'{"code":0}'

                    client = auth.MiCloudClient(
                        {"userId": "100", "accountCookies": {"passToken": "fixture"}},
                        http_fn=http, stream_open_fn=open_stream,
                    )
                    with _isolated_micloud_fixture(lambda *_: client) as (svc, _, _, aid):
                        tid = svc.save_task({
                            "accountId": aid, "name": "通讯录", "taskType": "contact",
                            "targetDir": "/nas/pool0/u100/data/contacts", "schedule": "manual",
                        })["task"]["id"]
                        svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                        self.assertTrue(svc.run_next_job_sync())
                        self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], run_status)
                        self.assertEqual(svc.get_state()["accounts"][0]["status"], account_status)

    def test_real_micloud_client_session_stream_auth_and_redirect_isolation(self) -> None:
        import contacts as _contacts_mod
        import notes as _notes_mod

        class _FakeResp:
            def __init__(self, body: bytes, status: int = 200, headers: dict[str, str] | None = None) -> None:
                self._buf = io.BytesIO(body)
                self.status = status
                self.headers = headers or {}

            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)

            def close(self) -> None:
                pass

        seen_reqs: list[tuple[str, dict[str, str]]] = []
        state = {"renew_called": 0, "step": "ok"}

        def _fake_stream_open(req: urllib.request.Request, _timeout: float) -> Any:
            hdrs = {k.lower(): v for k, v in req.header_items()}
            seen_reqs.append((req.full_url, hdrs))
            if "/contacts/export" in req.full_url:
                if state["step"] == "401_then_ok" and state["renew_called"] == 0:
                    raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", hdrs=None, fp=None)  # type: ignore[arg-type]
                if state["step"] == "401_fail":
                    raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", hdrs=None, fp=None)  # type: ignore[arg-type]
                if state["step"] == "404":
                    raise urllib.error.HTTPError(req.full_url, 404, "Not Found", hdrs=None, fp=None)  # type: ignore[arg-type]
                return _FakeResp(b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Real\r\nEND:VCARD\r\n")
            if "/file/full?" in req.full_url:
                if "fileid=gone" in req.full_url:
                    raise urllib.error.HTTPError(req.full_url, 404, "Not Found", hdrs=None, fp=None)  # type: ignore[arg-type]
                if "fileid=bad_redir" in req.full_url:
                    return _FakeResp(b"", status=302, headers={"Location": "http://127.0.0.1/secret"})
                return _FakeResp(b"", status=302, headers={"Location": "https://cdn.example.com/file.png"})
            if req.full_url == "https://cdn.example.com/file.png":
                return _FakeResp(b"\x89PNG\r\n\x1a\nfallback")
            raise AssertionError(req.full_url)

        def _fake_http(url: str, **_kw: Any) -> tuple[int, dict[str, str], bytes]:
            if "/file/full/v2" in url:
                return 200, {}, json.dumps({"code": 0, "data": {}}).encode("utf-8")
            return 404, {}, b"{}"

        real_client = auth.MiCloudClient(
            {
                "origin": "https://i.mi.com",
                "userId": "100",
                "cloudCookies": {"serviceToken": "tok_secret"},
                "accountCookies": {"passToken": "pt", "userId": "100"},
            },
            http_fn=_fake_http,
            stream_open_fn=_fake_stream_open,
        )
        real_client.silent_renew = lambda **_kw: (state.__setitem__("renew_called", state["renew_called"] + 1) or {"ok": True})  # type: ignore[method-assign]

        self.assertEqual(real_client.origin, "https://i.mi.com")
        state["step"] = "401_then_ok"
        vcf = _contacts_mod.fetch_contacts_vcard(real_client)
        self.assertIn(b"FN:Real", vcf)
        self.assertEqual(state["renew_called"], 1)
        self.assertIn("serviceToken=tok_secret", seen_reqs[0][1].get("cookie", ""))
        self.assertIn("https://i.mi.com/contact/h5", seen_reqs[0][1].get("referer", ""))

        # 401 failure surfaces AUTH_EXPIRED
        real_client.silent_renew = lambda **_kw: {"ok": False, "kind": "auth_expired"}  # type: ignore[method-assign]
        state["step"] = "401_fail"
        with self.assertRaises(auth.MiCloudError) as ctx_401:
            _contacts_mod.fetch_contacts_vcard(real_client)
        self.assertEqual(ctx_401.exception.code, "AUTH_EXPIRED")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            dest = pool / "u100" / "data" / "n"
            dest.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)

            # 404 avatar -> ItemDeletedOnCloudError
            with self.assertRaises(gallery.ItemDeletedOnCloudError):
                _contacts_mod.download_contact_avatar(
                    real_client, file_id="gone", sandbox=sandbox,
                    dest_logical_dir="/nas/pool0/u100/data/n", stem="a",
                )
            # Legacy note attachment fallback strips Cookie/Referer on cross-origin 302
            seen_reqs.clear()
            raw_att = b"\x89PNG\r\n\x1a\nfallback"
            res = _notes_mod.download_note_attachment(
                real_client,
                file_id="legacy_ok",
                mime_type="image/png",
                digest=hashlib.sha1(raw_att).hexdigest(),
                micloud_keys={},
                sandbox=sandbox,
                dest_dir=dest,
                dest_logical_dir="/nas/pool0/u100/data/n",
                final_filename="legacy.png",
            )
            self.assertEqual(res["status"], "downloaded")
            self.assertIn("serviceToken=tok_secret", seen_reqs[0][1].get("cookie", ""))
            self.assertEqual(seen_reqs[1][0], "https://cdn.example.com/file.png")
            self.assertNotIn("cookie", seen_reqs[1][1])
            self.assertNotIn("referer", seen_reqs[1][1])
            # Cross-origin redirect to private IP is rejected
            with self.assertRaises(auth.MiCloudError) as ctx_ssrf:
                _notes_mod.download_note_attachment(
                    real_client,
                    file_id="bad_redir",
                    mime_type="image/png",
                    digest="",
                    micloud_keys={},
                    sandbox=sandbox,
                    dest_dir=dest,
                    dest_logical_dir="/nas/pool0/u100/data/n",
                    final_filename="bad.png",
                )
            self.assertEqual(ctx_ssrf.exception.code, "NOTE_ATTACHMENT_HTTP")

    def test_note_classification_isolation_collisions_history_moves_and_device_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            data_dir = pool / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            png_bytes = b"\x89PNG\r\n\x1a\n" + b"move-att" * 4
            png_sha = hashlib.sha1(png_bytes).hexdigest()

            state = {
                "n_reclass_fid": "10",
                "np_same_fid": "2",
                "n_move_fid": "10",
                "n_rev": 1,
                "include_unknown": False,
                "reverse_list": False,
            }

            class _Client:
                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if path.startswith("/note/full/page"):
                        entries = [
                            {"id": "100123456", "folderId": "10", "status": "normal"},
                            {"id": "200123456", "folderId": "10", "status": "normal"},
                            {"id": "n_move", "folderId": state["n_move_fid"], "status": "normal"},
                            {"id": "n_con", "folderId": "f_con", "status": "normal"},
                            {"id": "n_zw", "folderId": "f_zw", "status": "normal"},
                        ]
                        if state["n_reclass_fid"] == "10":
                            entries.append({"id": "n_reclass", "folderId": "10", "status": "normal"})
                        if state["include_unknown"]:
                            entries.append({"id": "n_unk", "folderId": "10", "status": "normal"})
                        if state["reverse_list"]:
                            entries.reverse()
                        return 200, {
                            "code": 0,
                            "data": {
                                "lastPage": True,
                                "syncTag": "s1",
                                "folders": [
                                    {"id": "10", "subject": "家庭", "status": "normal"},
                                    {"id": "20", "subject": "家庭", "status": "normal"},
                                    {"id": "f_con", "subject": "CON.abc", "status": "normal"},
                                    {"id": "f_zw", "subject": "工作\u200b", "status": "normal"},
                                ],
                                "entries": entries,
                            },
                        }
                    if path.startswith("/note/full/folder"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "lastPage": True,
                                "lastNoteId": "np_same",
                                "entries": [{"id": "np_same", "folderId": "2", "status": "normal"}],
                            },
                        }
                    if path.startswith("/note/note/100123456/"):
                        return 200, {"code": 0, "data": {"entry": {"id": "100123456", "folderId": "10", "subject": "同名笔记", "content": f"alpha-v{state['n_rev']}"}}}
                    if path.startswith("/note/note/200123456/"):
                        return 200, {"code": 0, "data": {"entry": {"id": "200123456", "folderId": "20", "subject": "同名笔记", "content": "beta"}}}
                    if path.startswith("/note/note/np_same/"):
                        return 200, {"code": 0, "data": {"entry": {"id": "np_same", "folderId": state["np_same_fid"], "subject": "私密内容", "content": "top-secret"}}}
                    if path.startswith("/note/note/n_reclass/"):
                        return 200, {"code": 0, "data": {"entry": {"id": "n_reclass", "folderId": state["n_reclass_fid"], "subject": "迁移笔记", "content": f"reclass-{state['n_reclass_fid']}"}}}
                    if path.startswith("/note/note/n_unk/"):
                        return 200, {"code": 0, "data": {"entry": {"id": "n_unk", "subject": "缺分类", "content": "x"}}}
                    if path.startswith("/note/note/n_move/"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "entry": {
                                    "id": "n_move",
                                    "folderId": state["n_move_fid"],
                                    "subject": "移动带附件",
                                    "content": "<text>图</text><img fileid=\"att_m\"/>",
                                    "setting": {"data": [{"fileId": "att_m", "mimeType": "image/png", "digest": png_sha}]},
                                }
                            },
                        }
                    if path.startswith("/note/note/n_con/"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "entry": {
                                    "id": "n_con",
                                    "folderId": "f_con",
                                    "subject": "设备名",
                                    "content": "<text>x</text><img fileid=\"att_c\"/>",
                                    "setting": {"data": [{"fileId": "att_c", "mimeType": "image/png", "digest": png_sha}]},
                                }
                            },
                        }
                    if path.startswith("/note/note/n_zw/"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "entry": {
                                    "id": "n_zw",
                                    "folderId": "f_zw",
                                    "subject": "零宽",
                                    "content": "<text>z</text><img fileid=\"att_z\"/>",
                                    "setting": {"data": [{"fileId": "att_z", "mimeType": "image/png", "digest": png_sha}]},
                                }
                            },
                        }
                    if path.startswith("/file/full/v2"):
                        return 200, {
                            "code": 0,
                            "data": {"kss": {"secure_key": "", "blocks": [{"sha1": png_sha, "urls": ["https://example.invalid/a.png"]}]}},
                        }
                    return 404, {"code": 404}

                def open_download_stream(self, _url: str, **_kw: Any) -> Any:
                    return io.BytesIO(png_bytes)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda *_a: _Client(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_n2"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "N2", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "d", "cloudCookies": {"serviceToken": "s"}}

                # Item 16: reject string "false" for private flags
                with self.assertRaises(service.MiCloudError) as ctx_bool:
                    svc.save_task(
                        {
                            "name": "非法布尔",
                            "accountId": aid,
                            "taskType": "note",
                            "targetDir": "/nas/pool0/u100/data/notes_x",
                            "includePrivateNotes": "false",
                            "privateNotesConfirmed": "false",
                        }
                    )
                self.assertEqual(ctx_bool.exception.code, "TASK_INVALID_PARAM")

                # Item 4: intra-task private root equal/ancestor or reserved _history/todos rejected
                for bad_parent, bad_name, hide in (
                    ("/nas/pool0/u100/data", "notes_main", False),
                    ("/nas/pool0/u100/data/notes_main", "todos", False),
                    ("/nas/pool0/u100/data/notes_main", "_history", False),
                ):
                    with self.assertRaises(service.MiCloudError) as ctx_ip:
                        svc.save_task(
                            {
                                "name": "自冲突",
                                "accountId": aid,
                                "taskType": "note",
                                "targetDir": "/nas/pool0/u100/data/notes_main",
                                "includePrivateNotes": True,
                                "privateNotesConfirmed": True,
                                "privateParentPath": bad_parent,
                                "privateFolderName": bad_name,
                                "privateHideDot": hide,
                            }
                        )
                    self.assertEqual(ctx_ip.exception.code, "PRIVATE_DIR_CONFLICT")

                # Item 4: non-hidden private folder "家庭" inside targetDir + two same-named regular folders
                tid = svc.save_task(
                    {
                        "name": "笔记全隔离",
                        "accountId": aid,
                        "taskType": "note",
                        "targetDir": "/nas/pool0/u100/data/notes_main",
                        "includeTodo": False,
                        "noteArchiveHistory": True,
                        "includePrivateNotes": True,
                        "privateNotesConfirmed": True,
                        "privateParentPath": "/nas/pool0/u100/data/notes_main",
                        "privateFolderName": "家庭",
                        "privateHideDot": False,
                        "schedule": "manual",
                    }
                )["task"]["id"]
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                nroot = data_dir / "notes_main"
                book = svc._get_ledger(aid)
                r10 = book.get_synced_item(tid, "note_md:100123456")
                r20 = book.get_synced_item(tid, "note_md:200123456")
                rp = book.get_synced_item(tid, "note_md:np_same")
                self.assertIsNotNone(r10)
                self.assertIsNotNone(r20)
                self.assertIsNotNone(rp)
                dirs = {
                    Path(r10["relPath"]).parts[0],  # type: ignore[index]
                    Path(r20["relPath"]).parts[0],  # type: ignore[index]
                    Path(rp["relPath"]).name if not str(rp["relPath"]).startswith("/") else Path(str(rp["relPath"])).parent.name,  # type: ignore[index]
                }
                self.assertEqual(len(dirs), 3, f"expected 3 isolated folders, got {dirs}")

                # Item 13: moving note from folder 10 -> 20 materializes attachment in new folder
                state["n_move_fid"] = "20"
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                moved_md = book.get_synced_item(tid, "note_md:n_move")
                moved_att = book.get_synced_item(tid, "note_att:n_move:att_m")
                self.assertIsNotNone(moved_md)
                self.assertIsNotNone(moved_att)
                self.assertEqual(
                    Path(str(moved_md["relPath"])).parent,  # type: ignore[index]
                    Path(str(moved_att["relPath"])).parent.parent,  # type: ignore[index]
                )
                self.assertEqual((nroot / str(moved_att["relPath"])).read_bytes(), png_bytes)  # type: ignore[index]

                # D1: CON.abc & 工作\u200b sync -> delete attachment -> repair(redownload) succeeds
                for att_id in ("note_att:n_con:att_c", "note_att:n_zw:att_z"):
                    arow = book.get_synced_item(tid, att_id)
                    self.assertIsNotNone(arow)
                    apath = nroot / str(arow["relPath"])  # type: ignore[index]
                    self.assertTrue(apath.is_file())
                    for seg in Path(str(arow["relPath"])).parts:  # type: ignore[index]
                        self.assertNotEqual(seg.split(".", 1)[0].upper(), "CON")
                        self.assertNotIn("\u200b", seg)
                    apath.unlink()
                    apath.parent.rmdir()
                    svc.enqueue_repair(tid, [{"itemId": att_id, "action": "redownload"}])
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")
                    self.assertEqual(apath.read_bytes(), png_bytes)

                # Item 6: _history replaced by regular file fails item & keeps old version A intact
                old_alpha_path = nroot / str(r10["relPath"])  # type: ignore[index]
                old_alpha_text = old_alpha_path.read_text(encoding="utf-8")
                hist_blocker = nroot / paths.DRIVE_HISTORY_DIR_NAME
                hist_blocker.write_text("not-a-dir", encoding="utf-8")
                state["n_rev"] = 2
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "partial")
                self.assertEqual(old_alpha_path.read_text(encoding="utf-8"), old_alpha_text)
                hist_blocker.unlink()

                # Item 16: running note task rejects includeTodo toggle with 409; idle toggle preserves ledger
                with svc._queue_cond:
                    svc._active_job = {"taskId": tid, "accountId": aid, "cancel": threading.Event(), "progress": {}}
                try:
                    with self.assertRaises(service.MiCloudError) as ctx_run:
                        svc.save_task(
                            {
                                "id": tid,
                                "name": "笔记全隔离",
                                "accountId": aid,
                                "taskType": "note",
                                "targetDir": "/nas/pool0/u100/data/notes_main",
                                "includeTodo": True,
                                "includePrivateNotes": True,
                                "privateParentPath": "/nas/pool0/u100/data/notes_main",
                                "privateFolderName": "家庭",
                                "privateHideDot": False,
                            }
                        )
                    self.assertEqual(ctx_run.exception.code, "TASK_RUNNING")
                finally:
                    with svc._queue_cond:
                        svc._active_job = None
                before_cnt = book.count_synced(tid)
                t_off = svc.save_task(
                    {
                        "id": tid,
                        "name": "笔记全隔离",
                        "accountId": aid,
                        "taskType": "note",
                        "targetDir": "/nas/pool0/u100/data/notes_main",
                        "includeTodo": True,
                        "includePrivateNotes": False,
                    }
                )
                self.assertFalse(t_off["cursorReset"])
                self.assertEqual(book.count_synced(tid), before_cnt)

                # Item 3: note moved regular -> private while disabled is skipped on sync & rejected on repair
                reclass_row = book.get_synced_item(tid, "note_md:n_reclass")
                self.assertIsNotNone(reclass_row)
                reclass_path = nroot / str(reclass_row["relPath"])  # type: ignore[index]
                orig_reclass_text = reclass_path.read_text(encoding="utf-8")
                state["n_reclass_fid"] = "2"
                state["include_unknown"] = True
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(reclass_path.read_text(encoding="utf-8"), orig_reclass_text)
                self.assertTrue(any(it["itemId"] == "note:n_unk" for it in svc.list_failed_items(tid)["items"]))
                reclass_path.unlink()
                svc.enqueue_repair(tid, [{"itemId": "note_md:n_reclass", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "failed")
                self.assertFalse(reclass_path.exists())
                # Also private -> regular repair rejected with NOTE_SCOPE_CHANGED
                np_same_rel = str(rp["relPath"])  # type: ignore[index]
                np_same_host = data_dir / np_same_rel.removeprefix("/nas/pool0/u100/data/")
                np_same_host.unlink()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                state["np_same_fid"] = "10"
                svc.enqueue_repair(tid, [{"itemId": "note_md:np_same", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "failed")
                np_rep_items = [it for it in svc.get_verify_report(tid)["report"]["items"] if it["itemId"] == "note_md:np_same"]
                self.assertEqual(len(np_rep_items), 1)
                self.assertIn("NOTE_SCOPE_CHANGED", np_rep_items[0].get("error", ""))
                self.assertFalse(np_same_host.exists())
                state["np_same_fid"] = "2"
                state["n_reclass_fid"] = "10"
            finally:
                svc.close()

        # Item 5: Two same-title notes with same last-6-digits in SAME folder, both orders
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u100" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            order = {"rev": False}

            class _CollClient:
                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if path.startswith("/note/full/page"):
                        es = [
                            {"id": "100123456", "folderId": "0", "status": "normal"},
                            {"id": "200123456", "folderId": "0", "status": "normal"},
                        ]
                        if order["rev"]:
                            es.reverse()
                        return 200, {"code": 0, "data": {"lastPage": True, "syncTag": "1", "folders": [], "entries": es}}
                    if path.startswith("/note/note/100123456/"):
                        return 200, {"code": 0, "data": {"entry": {"id": "100123456", "folderId": "0", "subject": "重复标题", "content": "one"}}}
                    if path.startswith("/note/note/200123456/"):
                        return 200, {"code": 0, "data": {"entry": {"id": "200123456", "folderId": "0", "subject": "重复标题", "content": "two"}}}
                    return 404, {"code": 404}

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda *_a: _CollClient(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_c5"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "C5", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "d", "cloudCookies": {"serviceToken": "s"}}
                tid = svc.save_task(
                    {
                        "name": "同名笔记",
                        "accountId": aid,
                        "taskType": "note",
                        "targetDir": "/nas/pool0/u100/data/same_notes",
                        "includeTodo": False,
                        "noteArchiveHistory": False,
                        "schedule": "manual",
                    }
                )["task"]["id"]
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                book = svc._get_ledger(aid)
                p1 = book.get_synced_item(tid, "note_md:100123456")["relPath"]  # type: ignore[index]
                p2 = book.get_synced_item(tid, "note_md:200123456")["relPath"]  # type: ignore[index]
                self.assertNotEqual(p1, p2)
                order["rev"] = True
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(book.get_synced_item(tid, "note_md:100123456")["relPath"], p1)  # type: ignore[index]
                self.assertEqual(book.get_synced_item(tid, "note_md:200123456")["relPath"], p2)  # type: ignore[index]
            finally:
                svc.close()

    def test_contacts_full_response_integrity_preserves_prior_backup(self) -> None:
        import http.client
        import contacts as _contacts_mod
        import notes as _notes_mod

        vcf1 = b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:One\r\nEND:VCARD\r\n"
        vcf2 = b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Two\r\nEND:VCARD\r\n"
        good_vcf = vcf1 + vcf2
        good_avatar = b"\xff\xd8\xff\xe0synthetic-avatar"
        good_content = {
            "c1": {"content": {"displayName": "One", "photo": [{"type": "photo", "value": "avatar1abcdefgh"}]}},
            "c2": {"content": {"displayName": "Two"}},
        }
        state: dict[str, Any] = {
            "content": good_content,
            "groups": {"g1": {"name": "Family"}},
            "init_status": 200,
            "init_body": None,
            "vcf": good_vcf,
            "vcf_status": 200,
            "vcf_headers": {},
            "avatar": good_avatar,
            "avatar_status": 200,
        }

        def _http(url: str, **_kw: Any) -> tuple[int, dict[str, str], bytes]:
            if "/contacts/initdata" in url:
                if state["init_body"] is not None:
                    return state["init_status"], {}, state["init_body"]
                return state["init_status"], {}, json.dumps({
                    "code": 0, "data": {"lastPage": True, "content": state["content"], "group": state["groups"]},
                }).encode("utf-8")
            if "/file/full/v2" in url:
                return 200, {}, b'{"code":0,"data":{}}'
            raise AssertionError(url)

        def _response(body: bytes, status: int, extra_headers: dict[str, str]) -> Any:
            headers = {"Content-Length": str(len(body)), **extra_headers}
            raw_response = (
                f"HTTP/1.1 {status} Synthetic\r\n"
                + "".join(f"{key}: {value}\r\n" for key, value in headers.items())
                + "\r\n"
            ).encode("latin-1") + body

            class _Socket:
                def makefile(self, *_args: Any) -> Any:
                    return io.BytesIO(raw_response)

            resp = http.client.HTTPResponse(_Socket())  # type: ignore[arg-type]
            resp.begin()
            return resp

        def _open(req: urllib.request.Request, _timeout: float) -> Any:
            if "/contacts/export" in req.full_url:
                return _response(state["vcf"], state["vcf_status"], state["vcf_headers"])
            if "/file/full?" in req.full_url:
                return _response(state["avatar"], state["avatar_status"], {})
            raise AssertionError(req.full_url)

        padded_vcf = b"BEGIN:VCARD  \r\nVERSION:3.0\r\nFN:Bob\r\nEND:VCARD  \r\n"
        self.assertEqual(len(_contacts_mod.validate_vcard_export(padded_vcf)), 1)
        real_client = auth.MiCloudClient(
            {"origin": "https://i.mi.com", "userId": "1"},
            http_fn=_http, stream_open_fn=_open,
        )
        real_client.send_auto_renewal = lambda: True  # type: ignore[method-assign]
        with _isolated_micloud_fixture(lambda *_: real_client, aid="acct_synthetic", user_id="1") as (svc, _, data_dir, aid):
            tid = svc.save_task({
                "name": "通讯录完整性",
                "accountId": aid,
                "taskType": "contact",
                "targetDir": "/nas/pool0/u100/data/contacts",
                "contactSnapshotRetention": 1,
                "schedule": "manual",
            })["task"]["id"]
            dest = data_dir / "contacts"

            def _sync() -> str:
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                return svc.list_runs(task_id=tid, limit=1)[0]["status"]

            def _disk_state() -> dict[str, bytes]:
                return {str(p.relative_to(dest)): p.read_bytes() for p in dest.rglob("*") if p.is_file()}

            def _ledger_state() -> dict[str, tuple[Any, ...]]:
                return {
                    row["itemId"]: (row["relPath"], row["sha1"], row["diskSha1"], row["sizeBytes"])
                    for row in svc._get_ledger(aid).iter_synced_items(tid)
                }

            self.assertEqual(_sync(), "succeeded")
            initial_json = json.loads((dest / "contacts_latest.json").read_text(encoding="utf-8"))
            self.assertEqual(initial_json["source"], "initdata")
            self.assertEqual(initial_json["groups"], [{"id": "g1", "name": "Family"}])
            self.assertTrue(any(p.suffix == ".jpg" for p in (dest / "avatars").iterdir()))
            old_disk = _disk_state()
            old_ledger = _ledger_state()

            # A terminal page with a malformed nonempty collection must not confirm an empty export.
            for bad_content in ({"c1": None}, ["bad"], [{}], [{"id": False}]):
                with self.subTest(content=bad_content):
                    state.update(content=bad_content, vcf=b"")
                    with self.assertRaises(auth.MiCloudError) as ctx:
                        _contacts_mod.fetch_contacts_initdata(real_client)
                    self.assertEqual(ctx.exception.code, "CONTACT_INITDATA_FAILED")
                    self.assertEqual(_sync(), "failed")
                    self.assertEqual(_disk_state(), old_disk)
                    self.assertEqual(_ledger_state(), old_ledger)

            for bad_groups in ([None], {"g1": None}):
                state.update(content=good_content, groups=bad_groups, vcf=b"")
                self.assertEqual(_sync(), "failed")
                self.assertEqual(_disk_state(), old_disk)
                self.assertEqual(_ledger_state(), old_ledger)
            state.update(groups={"g1": {"name": "Family"}})

            # Invalid initdata or an invalid export cannot confirm a valid archive replacement.
            for init_body, init_status, vcf in (
                (b"<html>maintenance</html>", 200, b""),
                (None, 503, b"<html>maintenance</html>"),
                (None, 503, b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Cut"),
            ):
                state.update(init_body=init_body, init_status=init_status, vcf=vcf)
                self.assertEqual(_sync(), "failed")
                self.assertEqual(_disk_state(), old_disk)
                self.assertEqual(_ledger_state(), old_ledger)
            state.update(init_body=None)

            # Real HTTP response reader: a complete-looking card can still be just a slice.
            content_range = f"bytes 0-{len(vcf1) - 1}/{len(good_vcf)}"
            for status, headers, body in (
                (206, {}, vcf1),
                (206, {"Content-Range": content_range}, vcf1),
                (200, {"content-range": content_range}, vcf1),
                (200, {"Content-Length": "²"}, vcf1),
                (200, {"Content-Length": ""}, vcf1),
                (200, {"Content-Length": str(len(good_vcf))}, vcf1),
                # A truncated chunk produces an actual HTTPResponse IncompleteRead.
                (200, {"Transfer-Encoding": "chunked"}, b"5\r\nab"),
            ):
                with self.subTest(status=status, headers=headers):
                    state.update(init_status=503, vcf=body, vcf_status=status, vcf_headers=headers)
                    with self.assertRaises(auth.MiCloudError) as ctx:
                        _contacts_mod.fetch_contacts_vcard(real_client)
                    self.assertEqual(ctx.exception.code, "CONTACT_EXPORT_INCOMPLETE")
                    self.assertEqual(_sync(), "failed")
                    self.assertEqual(_disk_state(), old_disk)
                    self.assertEqual(_ledger_state(), old_ledger)

            # Neither an HTML error page nor a partial image may replace the valid avatar.
            for avatar, status in ((b"<html>error page</html>", 200), (good_avatar[:8], 206)):
                state.update(content=good_content, init_status=200, vcf=good_vcf, vcf_status=200, vcf_headers={},
                             avatar=avatar, avatar_status=status)
                self.assertEqual(_sync(), "partial")
                self.assertEqual(_disk_state(), old_disk)
                self.assertEqual(_ledger_state(), old_ledger)

            # The note legacy full-file fallback shares the same integrity check, not KSS range downloads.
            note_dir = data_dir / "notes_fixture"
            note_dir.mkdir()
            with self.assertRaises(auth.MiCloudError) as ctx:
                _notes_mod.download_note_attachment(
                    real_client, file_id="legacy", mime_type="image/jpeg", digest="",
                    micloud_keys={}, sandbox=svc.sandbox, dest_dir=note_dir,
                    dest_logical_dir="/nas/pool0/u100/data/notes_fixture", final_filename="legacy.jpg",
                )
            self.assertEqual(ctx.exception.code, "NOTE_ATTACHMENT_INCOMPLETE")
            self.assertFalse((note_dir / "legacy.jpg").exists())

            # An older orphan must not be revived and immediately pruned instead of saving the current version.
            snap_dir = dest / "snapshots"
            (snap_dir / "contacts_20000101_000000.vcf").write_bytes(vcf1)
            state.update(content={"c1": good_content["c1"]}, vcf=vcf1, avatar=good_avatar, avatar_status=200)
            self.assertEqual(_sync(), "succeeded")
            complete, _ = _contacts_mod.inspect_contact_snapshots(snap_dir)
            self.assertEqual(len(complete), 1)
            self.assertEqual(complete[0][1].read_bytes(), vcf1)
            self.assertNotEqual(complete[0][0][0], "20000101_000000")

            # A newer matching incomplete snapshot can be completed without evicting the previous good pair too early.
            (snap_dir / "contacts_20990101_000000.vcf").write_bytes(vcf2)
            self.assertEqual(_contacts_mod.prune_contact_snapshots(snap_dir, 1), 0)
            self.assertEqual(len(_contacts_mod.inspect_contact_snapshots(snap_dir)[0]), 1)
            second_avatar = b"\xff\xd8\xff\xe0second-avatar"
            state.update(content={"c1": {"content": {"displayName": "Two", "photo": [
                {"type": "photo", "value": "avatar2abcdefgh"},
            ]}}}, vcf=vcf2, avatar=second_avatar)
            self.assertEqual(_sync(), "succeeded")
            complete, incomplete = _contacts_mod.inspect_contact_snapshots(snap_dir)
            self.assertEqual(len(complete), 1)
            self.assertFalse(incomplete)
            self.assertEqual(complete[0][1].read_bytes(), vcf2)
            # Distinct avatar IDs sharing their last eight characters remain verifiable.
            self.assertEqual(sorted(p.read_bytes() for p in (dest / "avatars").glob("*.jpg")),
                             sorted([good_avatar, second_avatar]))
            svc.enqueue_verify(tid, verify_mode="deep")
            self.assertTrue(svc.run_next_job_sync())
            self.assertEqual(svc.get_verify_report(tid)["report"]["mismatchCount"], 0)

            # Explicit empty collections and explicit deletion records remain valid empty address books.
            for empty_content in ({}, [], {"c1": {"status": "deleted"}}, [{"id": "c1", "status": "deleted"}]):
                with self.subTest(content=empty_content):
                    state.update(content=empty_content, groups={"g1": {"status": "deleted"}}, vcf=b"",
                                 avatar=good_avatar, avatar_status=200)
                    self.assertEqual(_sync(), "succeeded")
                    self.assertEqual((dest / "contacts_latest.vcf").read_bytes(), b"")
                    current_json = json.loads((dest / "contacts_latest.json").read_text(encoding="utf-8"))
                    self.assertEqual(current_json["contactCount"], 0)
                    self.assertEqual(current_json["groups"], [])




    def test_pagination_completeness_across_all_eight_list_apis(self) -> None:
        import calllog as _calllog_mod
        import contacts as _contacts_mod
        import notes as _notes_mod
        import sms as _sms_mod

        class _TwoPageClient:
            def __init__(self, mode: str = "advance") -> None:
                self.mode = mode
                self.calls = 0

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                self.calls += 1
                second = self.calls >= 2
                if path.startswith("/note/full/page"):
                    return 200, {"code": 0, "data": {"lastPage": second if self.mode == "advance" else False, "syncTag": "t2" if self.mode == "advance" else "", "entries": [{"id": f"n{self.calls}", "folderId": "0"}], "folders": []}}
                if path.startswith("/note/full/folder"):
                    return 200, {"code": 0, "data": {"lastPage": second if self.mode == "advance" else False, "lastNoteId": "p2" if self.mode == "advance" else "", "entries": [{"id": f"p{self.calls}", "folderId": "2"}]}}
                if path.startswith("/todo/v1/user/records"):
                    return 200, {"code": 0, "data": {"hasMore": (not second) if self.mode == "advance" else True, "syncToken": "tok2" if self.mode == "advance" else "", "records": [{"id": f"td{self.calls}", "status": "normal", "contentJson": {"entity": {"content": "x"}}}]}}
                if path.startswith("/contacts/initdata"):
                    return 200, {"code": 0, "data": {"lastPage": second if self.mode == "advance" else False, "syncTag": "c2" if self.mode == "advance" else "0", "syncIgnoreTag": "i2" if self.mode == "advance" else "0", "content": {f"c{self.calls}": {"id": f"c{self.calls}"}}}}
                if path.startswith("/sms/full/thread?"):
                    return 200, {"code": 0, "data": {"watermark": {"syncTag": "w2" if self.mode == "advance" else "0", "syncThreadTag": "tw2" if self.mode == "advance" else "0"}, "hasMore": (not second) if self.mode == "advance" else True, "entries": [{"operation": "add", "entry": {"threadId": f"th{self.calls}"}}]}}
                if "/pagination?" in path:
                    return 200, {"code": 0, "data": {"nodata": second if self.mode == "advance" else False, "syncTag": "m2" if self.mode == "advance" else "", "entries": [{"id": f"m{self.calls}", "address": "10086", "body": "hi"}]}}
                if path.startswith("/sms/locked?"):
                    return 200, {"code": 0, "data": {"watermark": {"syncTag": "l2" if self.mode == "advance" else "", "syncSmsTag": "ls2" if self.mode == "advance" else ""}, "hasMore": (not second) if self.mode == "advance" else True, "entries": [{"id": f"lk{self.calls}", "address": "10086", "body": "lk"}]}}
                if path.startswith("/phonecall/full?"):
                    return 200, {"code": 0, "data": {"lastPage": second if self.mode == "advance" else False, "syncTag": "cl2" if self.mode == "advance" else "", "entries": [{"id": f"cl{self.calls}", "number": "10086", "type": "incoming", "date": 1700000000000}]}}
                raise AssertionError(path)

        checks = [
            lambda c, mp: _notes_mod.list_notes_and_folders(c, max_pages=mp),
            lambda c, mp: _notes_mod.list_private_notes(c, max_pages=mp),
            lambda c, mp: _notes_mod.list_todos(c, {}, max_pages=mp),
            lambda c, mp: _contacts_mod.fetch_contacts_initdata(c, max_pages=mp),
            lambda c, mp: _sms_mod.list_sms_threads(c, max_pages=mp),
            lambda c, mp: _sms_mod.list_thread_messages(c, "th1", {}, max_pages=mp),
            lambda c, mp: _sms_mod.list_locked_sms(c, {}, max_pages=mp),
            lambda c, mp: _calllog_mod.list_calllogs(c, {}, max_pages=mp),
        ]
        for fn in checks:
            with self.assertRaises(auth.MiCloudError) as ctx_b:
                fn(_TwoPageClient("advance"), 1)
            self.assertEqual(ctx_b.exception.code, "PAGINATION_INCOMPLETE")
            with self.assertRaises(auth.MiCloudError) as ctx_s:
                fn(_TwoPageClient("stalled"), 3)
            self.assertEqual(ctx_s.exception.code, "PAGINATION_INCOMPLETE")
            # Reaching known end succeeds
            fn(_TwoPageClient("advance"), 3)

    def test_sms_calllog_missing_null_capacity_anon_ids_enospc_and_copy_report(self) -> None:
        import structured_io as _sio_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            data_dir = pool / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            state = {"cloud_body": "live-msg", "include_anon": True}

            class _Client:
                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if path.startswith("/sms/full/thread?"):
                        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
                        es = [] if query.get("syncTag") == ["1"] else [{"operation": "add", "entry": {"threadId": "th1"}}]
                        return 200, {"code": 0, "data": {"watermark": {"syncTag": "1", "syncThreadTag": "1"}, "entries": es}}
                    if "/pagination?" in path:
                        es = [{"id": "m_live", "threadId": "th1", "address": "10086", "body": state["cloud_body"], "folder": 0, "localTime": 1700000001000}]
                        if state["include_anon"]:
                            es.append({"id": "", "threadId": "th1", "address": "10086", "body": "anon-same", "folder": 0, "localTime": 1700000002000})
                            es.append({"id": "  ", "threadId": "th1", "address": "10010", "body": "anon-other", "folder": 1, "localTime": 1700000003000})
                        return 200, {"code": 0, "data": {"nodata": True, "syncTag": "p1", "entries": es}}
                    if path.startswith("/sms/locked?"):
                        es = [{"id": "", "threadId": "th1", "address": "10086", "body": "anon-same", "folder": 0, "localTime": 1700000002000}] if state["include_anon"] else []
                        return 200, {"code": 0, "data": {"watermark": {"syncTag": "", "syncSmsTag": ""}, "hasMore": False, "entries": es}}
                    if path.startswith("/phonecall/full?"):
                        es = [
                            {"id": "", "number": "10086", "type": "incoming", "duration": 5, "date": 1700000001000},
                            {"id": " ", "number": "10010", "type": "outgoing", "duration": 9, "date": 1700000002000},
                        ]
                        return 200, {"code": 0, "data": {"lastPage": True, "syncTag": "1", "entries": es}}
                    return 404, {"code": 404}

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda *_a: _Client(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_sc2"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "SC2", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "d", "cloudCookies": {"serviceToken": "s"}}
                t_sms = svc.save_task(
                    {
                        "name": "短信容灾",
                        "accountId": aid,
                        "taskType": "sms",
                        "targetDir": "/nas/pool0/u100/data/sms2",
                        "smsLookupContacts": False,
                        "schedule": "manual",
                    }
                )["task"]["id"]
                t_cl = svc.save_task(
                    {
                        "name": "通话容灾",
                        "accountId": aid,
                        "taskType": "calllog",
                        "targetDir": "/nas/pool0/u100/data/cl2",
                        "calllogLookupContacts": False,
                        "schedule": "manual",
                    }
                )["task"]["id"]

                # Item 12: anonymous messages & locked dedup wired at real fetch entrypoints
                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                sms_dir = data_dir / "sms2"
                sms_j = json.loads((sms_dir / "sms_archive.json").read_text(encoding="utf-8"))
                self.assertEqual(sms_j["count"], 3)
                anon_locked = [m for m in sms_j["messages"] if m["body"] == "anon-same"]
                self.assertEqual(len(anon_locked), 1)
                self.assertTrue(anon_locked[0]["locked"])
                svc.enqueue_task(t_cl, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                cl_dir = data_dir / "cl2"
                self.assertEqual(json.loads((cl_dir / "calllog_archive.json").read_text(encoding="utf-8"))["count"], 2)

                # Item 7: JSON `null` and missing primary archive both abort normal sync leaving CSV/MD untouched
                sms_archive = sms_dir / "sms_archive.json"
                sms_csv = sms_dir / "sms_archive.csv"
                orig_sms_csv = sms_csv.read_bytes()
                sms_archive.write_text("null", encoding="utf-8")
                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_sms, limit=1)[0]["status"], "failed")
                self.assertEqual(sms_csv.read_bytes(), orig_sms_csv)

                sms_archive.unlink()
                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_sms, limit=1)[0]["status"], "failed")
                self.assertEqual(sms_csv.read_bytes(), orig_sms_csv)
                # Explicit repair(redownload) restores missing sms_archive.json
                svc.enqueue_repair(t_sms, [{"itemId": "sms:json", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue(sms_archive.is_file())

                # Item 15: corrupt archive repair(copy) keeps canonical anomaly in verify report
                sms_archive.write_bytes(b"{corrupt")
                svc.enqueue_verify(t_sms, verify_mode="deep")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.get_verify_report(t_sms)["report"]["mismatchCount"], 1)
                svc.enqueue_repair(t_sms, [{"itemId": "sms:json", "action": "copy"}])
                self.assertTrue(svc.run_next_job_sync())
                rep_after_copy = svc.get_verify_report(t_sms)["report"]
                self.assertEqual(rep_after_copy["mismatchCount"], 1)
                self.assertIn("已另存云端副本", rep_after_copy["items"][0]["error"])
                self.assertEqual(sms_archive.read_bytes(), b"{corrupt")

                # Item 6: ENOSPC during corrupt archive overwrite publish must NOT leave canonical vanished
                with unittest.mock.patch.object(_sio_mod, "_publish_verified_file", side_effect=OSError(28, "No space left on device")):
                    svc.enqueue_repair(t_sms, [{"itemId": "sms:json", "action": "overwrite"}])
                    self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(sms_archive.read_bytes(), b"{corrupt")

                # Item 11: unified write capacity check blocks publish before touching previous archive
                svc.enqueue_repair(t_sms, [{"itemId": "sms:json", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                good_bytes = sms_archive.read_bytes()
                orig_limit = _sio_mod.MAX_STRUCTURED_JSON_BYTES
                try:
                    _sio_mod.MAX_STRUCTURED_JSON_BYTES = 128
                    svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(svc.list_runs(task_id=t_sms, limit=1)[0]["status"], "failed")
                    self.assertEqual(sms_archive.read_bytes(), good_bytes)
                    _sio_mod.MAX_STRUCTURED_JSON_BYTES = len(good_bytes) + 1024
                    svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(svc.list_runs(task_id=t_sms, limit=1)[0]["status"], "succeeded")
                finally:
                    _sio_mod.MAX_STRUCTURED_JSON_BYTES = orig_limit
            finally:
                svc.close()

    def test_realtime_directory_conflict_catches_up_once_after_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u100" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u100", require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state", sandbox, start_scheduler=False, start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_demo"
                svc._accounts_meta[aid] = {"userId": "100", "status": "ok"}
                base = sandbox.default_logical_root
                note_config = {
                    "name": "笔记", "accountId": aid, "taskType": "note",
                    "targetDir": f"{base}/notes", "schedule": "manual", "realtimeEnabled": True,
                }
                drive_config = {
                    "name": "云盘", "accountId": aid, "taskType": "drive",
                    "targetDir": f"{base}/drive", "schedule": "manual",
                }
                note_id = svc.save_task(note_config)["task"]["id"]
                drive_id = svc.save_task(drive_config)["task"]["id"]
                with svc._lock:
                    svc._tasks[drive_id]["targetDir"] = note_config["targetDir"]
                with self.assertRaises(service.MiCloudError) as blocked:
                    svc.enqueue_task(note_id, trigger_type="schedule")
                svc._record_auto_trigger_block(note_id, "schedule", blocked.exception)
                # The schedule warning and both pushes have the same error.
                # Debouncing the warning must not discard the missed push.
                for _ in range(2):
                    svc._handle_realtime_trigger(aid, frozenset({mipush.NOTE_WATERMARK_NAME}))
                self.assertEqual(len(svc.list_runs(task_id=note_id, limit=10)), 1)
                self.assertEqual(svc.get_state()["queue"]["queuedTaskIds"], [])

                svc.save_task({**drive_config, "id": drive_id})
                svc._clear_resolved_block_alerts()
                self.assertEqual(svc.get_state()["queue"]["queuedTaskIds"], [note_id])
                self.assertEqual(svc._queue[0]["triggerType"], "realtime")
                self.assertEqual(svc._queue[0]["mode"], "sync")

                # A task that was switched off meanwhile must not catch up.
                svc.stop_task(note_id)
                with svc._lock:
                    svc._tasks[drive_id]["targetDir"] = note_config["targetDir"]
                svc._handle_realtime_trigger(aid, frozenset({mipush.NOTE_WATERMARK_NAME}))
                with svc._lock:
                    svc._tasks[note_id]["enabled"] = False
                svc.save_task({**drive_config, "id": drive_id})
                self.assertEqual(svc.get_state()["queue"]["queuedTaskIds"], [])
            finally:
                svc.close()

    def test_round4_dir_exclusivity_empty_guard_running_snapshot_and_hist_private(self) -> None:
        class _DummyClient:
            def __init__(self, on_renew: Callable[[], None] | None = None, *, notes_mode: int = 1) -> None:
                self._on_renew = on_renew
                self.notes_mode = notes_mode

            def send_auto_renewal(self) -> bool:
                if self._on_renew is not None:
                    self._on_renew()
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if "/gallery/user/album/list" in path:
                    return 200, {"code": 0, "data": {"albums": [{"albumId": "1", "name": "相机", "mediaCount": 0}], "isLastPage": True}}
                if "/gallery/allitems" in path:
                    return 200, {"code": 0, "data": {"content": [], "syncTag": "0", "lastPage": True}}
                if "/sfs/ns/recorder/dir/0/list" in path:
                    return 200, {"code": 0, "data": {"list": [], "last_page": True}}
                if "/drive/v2/user/records/sync" in path:
                    return 200, {"code": 0, "data": {"list": [], "hasMore": False, "syncToken": "t1"}}
                if path.startswith("/note/full/page"):
                    entries = [{"id": "n_reg", "folderId": "4", "status": "normal", "subject": "普通"}]
                    return 200, {"code": 0, "data": {"lastPage": True, "syncTag": "t1", "folders": [{"id": "4", "subject": "A", "status": "normal"}], "entries": entries}}
                if path.startswith("/note/full/folder"):
                    entries = [{"id": "n_priv", "folderId": "2", "status": "normal", "subject": "私密"}] if self.notes_mode == 1 else []
                    return 200, {"code": 0, "data": {"lastPage": True, "lastNoteId": "n_priv", "entries": entries}}
                if path.startswith("/note/note/n_reg/"):
                    return 200, {"code": 0, "data": {"entry": {"id": "n_reg", "folderId": "4", "subject": "普通", "content": "reg-body"}}}
                if path.startswith("/note/note/n_priv/"):
                    return 200, {"code": 0, "data": {"entry": {"id": "n_priv", "folderId": "2", "subject": "私密", "content": "priv-body"}}}
                if path.startswith("/todo/v1/user/records"):
                    return 200, {"code": 0, "data": {"hasMore": False, "syncToken": "td1", "records": []}}
                if path.startswith("/contacts/initdata"):
                    return 200, {"code": 0, "data": {"lastPage": True, "content": {}}}
                if path.startswith("/sms/full/thread"):
                    return 200, {"code": 0, "data": {"watermark": {"syncTag": "0", "syncThreadTag": "0"}, "entries": []}}
                if path.startswith("/sms/locked"):
                    return 200, {"code": 0, "data": {"watermark": {"syncTag": "", "syncSmsTag": ""}, "entries": []}}
                if path.startswith("/phonecall/full"):
                    return 200, {"code": 0, "data": {"lastPage": True, "syncTag": "c1", "entries": []}}
                return 404, {"code": 404}

            def open_session_stream(self, path_and_query: str, **_kw: Any) -> Any:
                if "/contacts/export" in path_and_query:
                    return io.BytesIO(b"")
                raise auth.MiCloudError("HTTP_NOT_FOUND", "not found", 404)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            data_dir = pool / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)

            entered = threading.Event()
            release = threading.Event()
            state = {"pause": False, "notes_mode": 1}

            def _on_renew() -> None:
                if state["pause"]:
                    entered.set()
                    release.wait(timeout=3.0)

            def _factory(*_a: Any) -> Any:
                return _DummyClient(_on_renew, notes_mode=state["notes_mode"])

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=_factory,  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_r4"
                aid2 = "acct_r4_b"
                for a in (aid, aid2):
                    svc._accounts_meta[a] = {"userId": "100", "nickname": a, "status": "ok"}
                    svc._sessions[a] = {"userId": "100", "deviceId": "d", "cloudCookies": {"serviceToken": "s"}}

                # 1. All 7 task types: accept empty/missing target; reject non-empty target.
                nonempty = data_dir / "nonempty_dir"
                nonempty.mkdir()
                (nonempty / "existing.txt").write_bytes(b"keep")
                type_specs: list[tuple[str, dict[str, Any]]] = [
                    ("gallery", {"selectedAlbumIds": ["1"]}),
                    ("recorder", {"selectedCategories": ["recorder"]}),
                    ("drive", {"driveScope": "all"}),
                    ("note", {"includeTodo": True}),
                    ("contact", {}),
                    ("sms", {}),
                    ("calllog", {}),
                ]
                created_ids: dict[str, str] = {}
                for tt, extra in type_specs:
                    with self.assertRaises(service.MiCloudError) as ctx_ne:
                        svc.save_task({"name": f"ne_{tt}", "accountId": aid, "taskType": tt, "targetDir": f"/nas/pool0/u100/data/nonempty_dir", **extra})
                    self.assertEqual(ctx_ne.exception.code, "TASK_DIR_NOT_EMPTY")
                    created_ids[tt] = svc.save_task({"name": f"ok_{tt}", "accountId": aid, "taskType": tt, "targetDir": f"/nas/pool0/u100/data/d_{tt}", **extra})["task"]["id"]

                # Same-type, cross-account, and nested overlap all return 409 TASK_DIR_CONFLICT
                for bad_acct, bad_dir in ((aid, "/nas/pool0/u100/data/d_gallery"), (aid2, "/nas/pool0/u100/data/d_gallery"), (aid, "/nas/pool0/u100/data/d_gallery/sub")):
                    with self.assertRaises(service.MiCloudError) as ctx_cf:
                        svc.save_task({"name": "cf", "accountId": bad_acct, "taskType": "gallery", "targetDir": bad_dir, "selectedAlbumIds": ["1"]})
                    self.assertEqual(ctx_cf.exception.code, "TASK_DIR_CONFLICT")

                # Migrating an existing task to a non-empty directory rejects without clearing ledger
                t_gal = created_ids["gallery"]
                lgr = svc._get_ledger(aid)
                lgr.record_synced_item(task_id=t_gal, item_id="keep1", album_id="1", is_shared=False, file_name="k.jpg", rel_path="相机/k.jpg", size_bytes=3, sha1=hashlib.sha1(b"abc").hexdigest(), media_type="image", date_taken_ms=0)
                with self.assertRaises(service.MiCloudError) as ctx_mig:
                    svc.save_task({"id": t_gal, "name": "ok_gallery", "accountId": aid, "taskType": "gallery", "targetDir": "/nas/pool0/u100/data/nonempty_dir", "selectedAlbumIds": ["1"]})
                self.assertEqual(ctx_mig.exception.code, "TASK_DIR_NOT_EMPTY")
                self.assertIsNotNone(lgr.get_synced_item(t_gal, "keep1"))

                # External file dropped after save before first write blocks initial sync
                t_drv = created_ids["drive"]
                (data_dir / "d_drive").mkdir()
                (data_dir / "d_drive" / "stranger.txt").write_bytes(b"stranger")
                svc.enqueue_task(t_drv, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_drv, limit=1)[0]["status"], "failed")
                self.assertIn("非空", svc.list_runs(task_id=t_drv, limit=1)[0]["message"])

                # 2. Reviewer A #2: running Gallery and Recorder block targetDir/private edits & seizing active roots
                for run_tid, run_type, extra in (
                    (t_gal, "gallery", {"selectedAlbumIds": ["1"], "includePrivateAlbum": True, "privateAlbumConfirmed": True, "privateParentPath": "/nas/pool0/u100/data/d_gal_priv", "privateFolderName": "sec", "privateHideDot": True}),
                    (created_ids["recorder"], "recorder", {"selectedCategories": ["recorder"]}),
                ):
                    state["pause"] = True
                    entered.clear()
                    release.clear()
                    svc.enqueue_task(run_tid, mode="sync", trigger_type="manual")
                    th = threading.Thread(target=svc.run_next_job_sync, daemon=True)
                    th.start()
                    self.assertTrue(entered.wait(timeout=3.0))
                    try:
                        with self.assertRaises(service.MiCloudError) as ctx_run:
                            svc.save_task({"id": run_tid, "name": "mv", "accountId": aid, "taskType": run_type, "targetDir": f"/nas/pool0/u100/data/mv_{run_type}", **extra})
                        self.assertEqual(ctx_run.exception.code, "TASK_RUNNING")
                        with self.assertRaises(service.MiCloudError) as ctx_seize:
                            svc.save_task({"name": "seize", "accountId": aid2, "taskType": "contact", "targetDir": f"/nas/pool0/u100/data/d_{run_type}"})
                        self.assertEqual(ctx_seize.exception.code, "TASK_DIR_CONFLICT")
                    finally:
                        state["pause"] = False
                        release.set()
                        th.join(timeout=3.0)

                # 3. Reviewer A #1: historical private root repair blocked when seized by Drive
                old_priv_root = data_dir / "OutsidePrivate" / ".OldSec"
                old_priv_root.mkdir(parents=True)
                drv_file = old_priv_root / "secret.jpg"
                drv_file.write_bytes(b"drive-31-bytes-untouched-123456")
                lgr.record_synced_item(
                    task_id=t_gal,
                    item_id="p_hist",
                    album_id=gallery.PRIVATE_ALBUM_ID,
                    is_shared=False,
                    file_name="secret.jpg",
                    rel_path="/nas/pool0/u100/data/OutsidePrivate/.OldSec/secret.jpg",
                    size_bytes=10,
                    sha1=hashlib.sha1(b"old-secret").hexdigest(),
                    media_type="image",
                    date_taken_ms=0,
                )
                with svc._lock:
                    svc._tasks[t_drv]["targetDir"] = "/nas/pool0/u100/data/OutsidePrivate/.OldSec"
                svc.enqueue_repair(t_gal, [{"itemId": "p_hist", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                rep_hist = svc.list_runs(task_id=t_gal, limit=1)[0]
                self.assertEqual(rep_hist["failedCount"], 1)
                self.assertEqual(drv_file.read_bytes(), b"drive-31-bytes-untouched-123456")

                # 4. Reviewer A #4: blockedCode/blockedReason exposed + deduplicated auto-trigger alert + auto-clear
                with svc._lock:
                    svc._tasks[t_drv]["targetDir"] = "/nas/pool0/u100/data/d_gallery"
                t_drv_view = [t for t in svc.get_state()["tasks"] if t["id"] == t_drv][0]
                self.assertEqual(t_drv_view["blockedCode"], "TASK_DIR_CONFLICT")
                self.assertIn("重叠", t_drv_view["blockedReason"])
                with self.assertRaises(service.MiCloudError) as ctx_blk:
                    svc.enqueue_task(t_drv, mode="sync", trigger_type="schedule")
                svc._record_auto_trigger_block(t_drv, "schedule", ctx_blk.exception)
                svc._record_auto_trigger_block(t_drv, "schedule", ctx_blk.exception)
                blk_runs = [r for r in svc.list_runs(task_id=t_drv, limit=10) if r["triggerType"] == "schedule"]
                self.assertEqual(len(blk_runs), 1)
                svc.save_task({"id": t_drv, "name": "ok_drive", "accountId": aid, "taskType": "drive", "targetDir": "/nas/pool0/u100/data/d_drive_fixed", "driveScope": "all"})
                self.assertEqual([t for t in svc.get_state()["tasks"] if t["id"] == t_drv][0]["blockedCode"], "")

                # 5. Reviewer A #3: disabling private notes preserves old private root reservation
                t_note = created_ids["note"]
                svc.save_task({
                    "id": t_note,
                    "name": "ok_note",
                    "accountId": aid,
                    "taskType": "note",
                    "targetDir": "/nas/pool0/u100/data/d_note",
                    "includeTodo": False,
                    "includePrivateNotes": True,
                    "privateNotesConfirmed": True,
                    "privateParentPath": "/nas/pool0/u100/data/d_note",
                    "privateFolderName": "A",
                    "privateHideDot": False,
                })
                svc.enqueue_task(t_note, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                priv_row = lgr.get_synced_item(t_note, "note_md:n_priv")
                reg_row = lgr.get_synced_item(t_note, "note_md:n_reg")
                self.assertIsNotNone(priv_row)
                self.assertIsNotNone(reg_row)
                self.assertTrue(str(priv_row["relPath"]).startswith("/nas/pool0/u100/data/d_note/A/"))
                self.assertFalse(str(reg_row["relPath"]).startswith("A/"))
                # Disable private notes and re-sync: regular folder A must STILL stay isolated!
                state["notes_mode"] = 2
                svc._clients.pop(aid, None)
                svc.save_task({
                    "id": t_note,
                    "name": "ok_note",
                    "accountId": aid,
                    "taskType": "note",
                    "targetDir": "/nas/pool0/u100/data/d_note",
                    "includeTodo": False,
                    "includePrivateNotes": False,
                })
                svc.enqueue_task(t_note, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                reg_row2 = lgr.get_synced_item(t_note, "note_md:n_reg")
                self.assertIsNotNone(reg_row2)
                self.assertFalse(str(reg_row2["relPath"]).startswith("A/"))
                self.assertIn("priv-body", (data_dir / "d_note" / "A" / str(priv_row["fileName"])).read_text(encoding="utf-8"))
            finally:
                svc.close()

    def test_pagination_empty_envelopes_and_malformed_session_redirects(self) -> None:
        import calllog as _calllog_mod
        import contacts as _contacts_mod
        import notes as _notes_mod
        import sms as _sms_mod

        # Reviewer B M1 / L3: real MiCloudClient rejects malformed ports & whitespace Location as MiCloudError
        for bad_loc in ("https://evil.example:99999/boom", "https://i.mi.com:abc/x", "   "):
            def _bad_stream(req: Any, _timeout: float, loc: str = bad_loc) -> Any:
                hdrs = {"Location": loc}
                raise urllib.error.HTTPError(req.full_url, 302, "Found", hdrs, io.BytesIO(b""))  # type: ignore[arg-type]

            mc = auth.MiCloudClient(
                {"origin": "https://i.mi.com", "userId": "1", "cloudCookies": {"serviceToken": "tok"}},
                http_fn=lambda *_a, **_kw: (200, {}, b"{}"),
                allow_xiaomi_url=lambda u: "i.mi.com" in u,
                allow_download_url=lambda u: True,
                stream_open_fn=_bad_stream,
            )
            with self.assertRaises(auth.MiCloudError):
                mc.open_session_stream("/contacts/export")

        # Reviewer A #5: empty envelope {"code":0,"data":{}} fails on all 8 list APIs
        class _EmptyEnvClient:
            def get_json(self, _path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                return 200, {"code": 0, "data": {}}

        for fn in (
            lambda c: _notes_mod.list_notes_and_folders(c),
            lambda c: _notes_mod.list_private_notes(c),
            lambda c: _notes_mod.list_todos(c, {}),
            lambda c: _contacts_mod.fetch_contacts_initdata(c),
            lambda c: _sms_mod.list_sms_threads(c),
            lambda c: _sms_mod.list_thread_messages(c, "th1", {}),
            lambda c: _sms_mod.list_locked_sms(c, {}),
            lambda c: _calllog_mod.list_calllogs(c, {}),
        ):
            with self.assertRaises(auth.MiCloudError) as ctx_p:
                fn(_EmptyEnvClient())
            self.assertIn(ctx_p.exception.code, ("PAGINATION_INCOMPLETE", "CONTACT_INITDATA_FAILED"))

    def test_round4_history_eio_corrupt_archive_derived_repair_and_forget_cycle(self) -> None:
        import sms as _sms_mod

        # Reviewer B M2: anonymous SMS matches across normal thread (with threadId) and /sms/locked (no threadId)
        m_norm = {"id": "", "threadId": "th9", "address": "10086", "body": "anon-dup", "folder": 0, "localTime": 1700000009000}
        m_lock = {"id": "", "address": "10086", "body": "anon-dup", "folder": 0, "localTime": 1700000009000, "locked": True}
        id_norm = _sms_mod._fallback_sms_id(m_norm)
        id_lock = _sms_mod._fallback_sms_id(m_lock)
        # Keep the raw thread-aware identity separate; merge only after finding
        # an unambiguous candidate, not by deleting threadId from every key.
        self.assertNotEqual(id_norm, id_lock)
        merged_anon = _sms_mod.merge_sms_records([], [m_norm, m_lock], {})
        self.assertEqual(len(merged_anon), 1)
        self.assertEqual(merged_anon[0]["threadId"], "th9")
        self.assertTrue(merged_anon[0]["locked"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            data_dir = pool / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            state = {"msgs": [{"id": "m1", "threadId": "th1", "address": "10086", "body": "first", "folder": 0, "localTime": 1700000001000}]}

            class _SmsClient:
                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if path.startswith("/sms/full/thread?"):
                        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
                        es = [] if query.get("syncTag") == ["1"] else [{"operation": "add", "entry": {"threadId": "th1"}}]
                        return 200, {"code": 0, "data": {"watermark": {"syncTag": "1", "syncThreadTag": "1"}, "entries": es}}
                    if "/pagination?" in path:
                        return 200, {"code": 0, "data": {"nodata": True, "syncTag": "p1", "entries": list(state["msgs"])}}
                    if path.startswith("/sms/locked?"):
                        return 200, {"code": 0, "data": {"watermark": {"syncTag": "", "syncSmsTag": ""}, "entries": []}}
                    return 404, {"code": 404}

            svc = service.MiCloudBackupService(root / "state", sandbox, client_factory=lambda *_a: _SmsClient(), start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0)  # type: ignore[arg-type,return-value]
            try:
                aid = "acct_sr4"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "sr4", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "d", "cloudCookies": {"serviceToken": "s"}}
                t_sms = svc.save_task({"name": "sms4", "accountId": aid, "taskType": "sms", "targetDir": "/nas/pool0/u100/data/sms4", "smsLookupContacts": False, "schedule": "manual"})["task"]["id"]
                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())

                sms_json = data_dir / "sms4" / "sms_archive.json"
                sms_csv = data_dir / "sms4" / "sms_archive.csv"

                # Reviewer A #9: existing file EIO must NOT silently skip history archiving
                t_note_path = data_dir / "eio_test.json"
                t_note_path.write_bytes(b'{"v":1}')
                orig_open = os.open

                def _eio_open(path_arg: Any, *args: Any, **kwargs: Any) -> int:
                    if Path(path_arg) == t_note_path:
                        raise OSError(5, "Input/output error")
                    return orig_open(path_arg, *args, **kwargs)

                with unittest.mock.patch.object(os, "open", side_effect=_eio_open):
                    with self.assertRaises(service.MiCloudError) as ctx_eio:
                        svc._inspect_existing_structured_file(t_note_path)
                    self.assertEqual(ctx_eio.exception.code, "STRUCTURED_EXISTING_UNREADABLE")

                # Reviewer A #10: non-object element and bad count rejected
                good_json = sms_json.read_bytes()
                bad_elem = json.loads(good_json.decode("utf-8"))
                bad_elem["messages"].append(None)
                bad_elem["count"] = len(bad_elem["messages"])
                sms_json.write_bytes(json.dumps(bad_elem).encode("utf-8"))
                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_sms, limit=1)[0]["status"], "failed")

                bad_cnt = json.loads(good_json.decode("utf-8"))
                bad_cnt["count"] = 99
                sms_json.write_bytes(json.dumps(bad_cnt).encode("utf-8"))
                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_sms, limit=1)[0]["status"], "failed")
                sms_json.write_bytes(good_json)

                # Reviewer A #11: derived-only repair of sms:csv does NOT export unpersisted cloud message m2
                sms_csv.unlink()
                state["msgs"].append({"id": "m2", "threadId": "th1", "address": "10086", "body": "unpersisted-m2", "folder": 0, "localTime": 1700000002000})
                svc.enqueue_repair(t_sms, [{"itemId": "sms:csv", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertNotIn("unpersisted-m2", sms_csv.read_text(encoding="utf-8-sig"))
                self.assertIn("first", sms_csv.read_text(encoding="utf-8-sig"))

                # Reviewer A #11: batch [sms:json overwrite ENOSPC fail, sms:csv overwrite] must NOT leak m2 into CSV
                import structured_io as _sio_mod
                with unittest.mock.patch.object(_sio_mod, "_publish_verified_file", side_effect=OSError(28, "No space left on device")):
                    svc.enqueue_repair(
                        t_sms,
                        [
                            {"itemId": "sms:json", "action": "overwrite"},
                            {"itemId": "sms:csv", "action": "overwrite"},
                        ],
                    )
                    self.assertTrue(svc.run_next_job_sync())
                self.assertNotIn("unpersisted-m2", sms_csv.read_text(encoding="utf-8-sig"))
                self.assertNotIn("unpersisted-m2", sms_json.read_text(encoding="utf-8"))

                # Reviewer A #12: missing master -> verify -> forget -> verify still reports missing -> repair restores
                sms_json.unlink()
                svc.enqueue_verify(t_sms, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.get_verify_report(t_sms)["report"]["missingCount"], 1)
                svc.enqueue_repair(t_sms, [{"itemId": "sms:json", "action": "forget"}])
                self.assertTrue(svc.run_next_job_sync())
                svc.enqueue_verify(t_sms, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                rep_after_forget = svc.get_verify_report(t_sms)["report"]
                self.assertEqual(rep_after_forget["missingCount"], 1)
                self.assertEqual(rep_after_forget["items"][0]["itemId"], "sms:json")
                svc.enqueue_repair(t_sms, [{"itemId": "sms:json", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue(sms_json.is_file())
                self.assertIn("unpersisted-m2", sms_json.read_text(encoding="utf-8"))

                # Reviewer A #12: empty ledger + CSV-only legacy directory triggers missing -> verify -> repair
                csv_only_dir = data_dir / "sms_csv_only"
                csv_only_dir.mkdir()
                (csv_only_dir / "sms_archive.csv").write_text("时间,方向,号码,联系人,是否收藏,会话ID,内容\r\n", encoding="utf-8-sig")
                t_csv_only = "task_sms_csv_only"
                with svc._lock:
                    svc._tasks[t_csv_only] = {
                        "id": t_csv_only,
                        "name": "sms_csv_only",
                        "accountId": aid,
                        "taskType": "sms",
                        "targetDir": "/nas/pool0/u100/data/sms_csv_only",
                        "targetDirPendingEmptyCheck": False,
                        "smsLookupContacts": False,
                        "schedule": "manual",
                        "enabled": True,
                    }
                    svc._save_config_locked()
                svc.enqueue_task(t_csv_only, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                run_csv_only = svc.list_runs(task_id=t_csv_only, limit=1)[0]
                self.assertEqual(run_csv_only["status"], "failed")
                self.assertIn("sms_archive.json", run_csv_only["message"])
                svc.enqueue_verify(t_csv_only, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                rep_csv_only = svc.get_verify_report(t_csv_only)["report"]
                self.assertEqual(rep_csv_only["missingCount"], 1)
                self.assertEqual(rep_csv_only["items"][0]["itemId"], "sms:json")
                svc.enqueue_repair(t_csv_only, [{"itemId": "sms:json", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue((csv_only_dir / "sms_archive.json").is_file())
            finally:
                svc.close()

    def test_shared_legacy_repair_and_note_case_rename(self) -> None:
        # Reviewer A #13 & #15: shared legacy note path refuses overwrite/redownload; note_att copy keeps verify anomaly
        # Reviewer A #14: folder A -> a rename materializes attachment via single-fd read and updates ledger
        att_bytes = b"\x89PNG\r\n\x1a\natt-round4"
        att_sha = hashlib.sha1(att_bytes).hexdigest()
        av_a = b"\xff\xd8\xff\xe0avatar-A"
        av_b = b"\xff\xd8\xff\xe0avatar-B-kept"
        note_state = {"folder_name": "A"}

        class _NoteClient:
            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if path.startswith("/note/full/page"):
                    return 200, {
                        "code": 0,
                        "data": {
                            "lastPage": True,
                            "syncTag": "nt_r4",
                            "folders": [{"id": "4", "subject": note_state["folder_name"], "status": "normal"}],
                            "entries": [{"id": "nMove", "folderId": "4", "status": "normal", "subject": "MoveNote"}],
                        },
                    }
                if path.startswith("/note/note/nMove/"):
                    return 200, {"code": 0, "data": {"entry": {"id": "nMove", "folderId": "4", "subject": "MoveNote", "content": "move-body", "setting": {"data": [{"fileId": "attMove", "mimeType": "image/png", "digest": att_sha}]}}}}
                if path.startswith("/note/note/nA/") or path.startswith("/note/note/nB/"):
                    nid = "nA" if "nA" in path else "nB"
                    return 200, {"code": 0, "data": {"entry": {"id": nid, "folderId": "0", "subject": "Same", "content": f"body-{nid}", "setting": {"data": [{"fileId": "attR4", "mimeType": "image/png", "digest": att_sha}]}}}}
                if path.startswith("/file/full/v2"):
                    return 200, {"code": 0, "data": {"kss": {"secure_key": "", "blocks": [{"sha1": att_sha, "urls": ["https://example.invalid/att.png"]}]}}}
                return 404, {"code": 404}

            def open_download_stream(self, _url: str, **_kw: Any) -> Any:
                return io.BytesIO(att_bytes)

            def open_session_stream(self, path_and_query: str, **_kw: Any) -> Any:
                if "av_shared_a" in path_and_query:
                    return io.BytesIO(av_a)
                if "av_shared_b" in path_and_query:
                    return io.BytesIO(av_b)
                raise auth.MiCloudError("HTTP_NOT_FOUND", "404", 404)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            data_dir = pool / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(root / "state", sandbox, client_factory=lambda *_a: _NoteClient(), start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0)  # type: ignore[arg-type,return-value]
            try:
                aid = "acct_nr4"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "nr4", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "d", "cloudCookies": {"serviceToken": "s"}}
                tid = svc.save_task({"name": "nr4", "accountId": aid, "taskType": "note", "targetDir": "/nas/pool0/u100/data/nr4", "includeTodo": False, "schedule": "manual"})["task"]["id"]
                # Already-initialized legacy path claims, not a new unchecked root.
                svc._tasks[tid].pop("targetDirPendingEmptyCheck", None)
                lgr = svc._get_ledger(aid)
                shared_dir = data_dir / "nr4" / "未分类"
                (shared_dir / "attachments").mkdir(parents=True)
                shared_json = shared_dir / "Same.json"
                shared_json.write_bytes(b'{"owner":"B"}')
                for nid in ("nA", "nB"):
                    lgr.record_synced_item(task_id=tid, item_id=f"note_json:{nid}", album_id="0", is_shared=False, file_name="Same.json", rel_path="未分类/Same.json", size_bytes=len(b'{"owner":"B"}'), sha1=hashlib.sha1(b'{"owner":"B"}').hexdigest(), media_type="document", date_taken_ms=0)
                svc.enqueue_repair(tid, [{"itemId": "note_json:nA", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(shared_json.read_bytes(), b'{"owner":"B"}')
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["failedCount"], 1)

                # Attachment copy keeps canonical anomaly & original file untouched
                att_file = shared_dir / "attachments" / "attR4.png"
                att_file.write_bytes(b"corrupt")
                lgr.record_synced_item(task_id=tid, item_id="note_att:nA:attR4", album_id="0", is_shared=False, file_name="attR4.png", rel_path="未分类/attachments/attR4.png", size_bytes=len(att_bytes), sha1=att_sha, disk_sha1=att_sha, media_type="attachment", mime_type="image/png", date_taken_ms=0)
                svc.enqueue_verify(tid, verify_mode="deep")
                self.assertTrue(svc.run_next_job_sync())
                svc.enqueue_repair(tid, [{"itemId": "note_att:nA:attR4", "action": "copy"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(att_file.read_bytes(), b"corrupt")
                rep = svc.get_verify_report(tid)["report"]
                att_issue = next((it for it in rep["items"] if it["itemId"] == "note_att:nA:attR4"), None)
                self.assertIsNotNone(att_issue)
                self.assertIn("已另存云端副本", att_issue["error"])

                # Reviewer A #14: folder A -> a rename materializes attachment & updates ledger relPath
                t_move = svc.save_task({"name": "nmove", "accountId": aid, "taskType": "note", "targetDir": "/nas/pool0/u100/data/nmove", "includeTodo": False, "schedule": "manual"})["task"]["id"]
                svc.enqueue_task(t_move, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                att_row_1 = lgr.get_synced_item(t_move, "note_att:nMove:attMove")
                self.assertIsNotNone(att_row_1)
                self.assertTrue(str(att_row_1["relPath"]).startswith("A/attachments/"))
                note_state["folder_name"] = "a"
                with unittest.mock.patch.object(os.path, "samefile", return_value=False):
                    svc.enqueue_task(t_move, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                att_row_2 = lgr.get_synced_item(t_move, "note_att:nMove:attMove")
                self.assertIsNotNone(att_row_2)
                self.assertTrue(str(att_row_2["relPath"]).startswith("a/attachments/"))
                self.assertEqual(att_row_2["sha1"], att_sha)

                # Reviewer A #13: shared legacy contact avatar refuses in-place overwrite
                t_ct = svc.save_task({"name": "ct_shared", "accountId": aid, "taskType": "contact", "targetDir": "/nas/pool0/u100/data/ct_shared", "schedule": "manual"})["task"]["id"]
                av_dir = data_dir / "ct_shared" / "avatars"
                av_dir.mkdir(parents=True)
                legacy_av = av_dir / "legacy.jpg"
                legacy_av.write_bytes(av_b)
                av_b_sha = hashlib.sha1(av_b).hexdigest()
                for afid in ("av_shared_a", "av_shared_b"):
                    lgr.record_synced_item(
                        task_id=t_ct,
                        item_id=f"contact_avatar:{afid}",
                        album_id="contact",
                        is_shared=False,
                        file_name="legacy.jpg",
                        rel_path="avatars/legacy.jpg",
                        size_bytes=len(av_b),
                        sha1=av_b_sha,
                        disk_sha1=av_b_sha,
                        media_type="image",
                        mime_type="image/jpeg",
                        date_taken_ms=0,
                    )
                svc.enqueue_repair(t_ct, [{"itemId": "contact_avatar:av_shared_a", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_ct, limit=1)[0]["failedCount"], 1)
                self.assertEqual(legacy_av.read_bytes(), av_b)
            finally:
                svc.close()

    def test_run_retention_preserves_running_and_same_second_display_order(self) -> None:
        with _isolated_micloud_fixture(lambda *_: self.fail("offline")) as (svc, _, _, aid):
            other = "zz_fixture"
            svc._accounts_meta[other] = {"userId": "101", "status": "ok"}
            a, b = svc._get_ledger(aid), svc._get_ledger(other)
            with mock.patch.object(time, "time", return_value=1700000000):
                a.record_run_start(run_id="old_running", task_id="t1", account_id=aid, task_name="T1", trigger_type="manual")
            def complete(book, account, run, retain=100):
                book.record_run_start(run_id=run, task_id="t1", account_id=account, task_name="T1", trigger_type="manual")
                book.record_run_finish(run_id=run, status="succeeded", downloaded_count=1, skipped_count=0,
                                       failed_count=0, bytes_transferred=1, message="ok", retain_limit=retain)
            with mock.patch.object(time, "time", return_value=1700000001):
                complete(a, aid, "a_first", retain=1)
                self.assertEqual({r["runId"]: r["status"] for r in a.list_runs()}["old_running"], "running")
                complete(a, aid, "a_last")
                complete(b, other, "b_first")
                complete(b, other, "b_last")
            self.assertEqual(a.delete_runs_by_ids(["old_running"]), 0)
            self.assertEqual([r["runId"] for r in svc.list_runs(limit=5)],
                             ["b_last", "b_first", "a_last", "a_first", "old_running"])
            keep = [r["runId"] for r in svc.list_runs(limit=2)]
            self.assertEqual(svc._prune_runs_to_limit(2), 2)
            self.assertEqual([r["runId"] for r in svc.list_runs(limit=5)], [*keep, "old_running"])

    def test_run_history_limit_validation_pruning_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u100" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(root / "state", sandbox, start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0)
            try:
                self.assertEqual(svc.get_state()["runHistoryLimit"], 30)
                for bad in (0, 20, 40, 200, "30", True, None):
                    with self.assertRaises(auth.MiCloudError) as ctx:
                        svc.set_run_history_limit(bad)
                    self.assertEqual(ctx.exception.code, "INVALID_RUN_HISTORY_LIMIT")
                    self.assertEqual(ctx.exception.status, 400)

                svc._accounts_meta["acct_a1"] = {"userId": "101", "nickname": "A1", "status": "ok"}
                svc._accounts_meta["acct_a2"] = {"userId": "102", "nickname": "A2", "status": "ok"}
                svc._save_config_locked()
                l1 = svc._get_ledger("acct_a1")
                l2 = svc._get_ledger("acct_a2")
                self.assertEqual(int(l1._conn.execute("PRAGMA synchronous;").fetchone()[0]), 1)
                self.assertEqual(int(l2._conn.execute("PRAGMA synchronous;").fetchone()[0]), 1)
                base_ts = 1700000000
                for idx in range(60):
                    aid = "acct_a1" if idx % 2 == 0 else "acct_a2"
                    lgr = l1 if aid == "acct_a1" else l2
                    run_id = f"r_{idx:03d}"
                    lgr.record_run_start(run_id=run_id, task_id="t1", account_id=aid, task_name="T1", trigger_type="manual")
                    lgr._conn.execute("UPDATE sync_runs SET started_at = ? WHERE run_id = ?", (base_ts + idx, run_id))
                    lgr._conn.commit()
                    lgr.record_run_finish(
                        run_id=run_id,
                        status="succeeded",
                        downloaded_count=1,
                        skipped_count=0,
                        failed_count=0,
                        bytes_transferred=10,
                        message="ok",
                        retain_limit=100,
                    )

                res50 = svc.set_run_history_limit(50)
                self.assertEqual(res50["runHistoryLimit"], 50)
                self.assertEqual(res50["deletedCount"], 10)
                self.assertEqual(len(res50["recentRuns"]), 50)

                res100 = svc.set_run_history_limit(100)
                self.assertEqual(res100["runHistoryLimit"], 100)
                self.assertEqual(res100["deletedCount"], 0)
                self.assertEqual(len(res100["recentRuns"]), 50)

                res30 = svc.set_run_history_limit(30)
                self.assertEqual(res30["runHistoryLimit"], 30)
                self.assertEqual(res30["deletedCount"], 20)
                self.assertEqual(len(res30["recentRuns"]), 30)
                self.assertEqual(res30["recentRuns"][0]["runId"], "r_059")
                self.assertEqual(res30["recentRuns"][-1]["runId"], "r_030")

                # Finishing one more run while limit=30 keeps total capped at 30 across accounts
                l1.record_run_start(run_id="r_060", task_id="t1", account_id="a1", task_name="T1", trigger_type="manual")
                l1._conn.execute("UPDATE sync_runs SET started_at = ? WHERE run_id = ?", (base_ts + 60, "r_060"))
                l1._conn.commit()
                l1.record_run_finish(
                    run_id="r_060",
                    status="succeeded",
                    downloaded_count=1,
                    skipped_count=0,
                    failed_count=0,
                    bytes_transferred=10,
                    message="ok",
                    retain_limit=svc.get_run_history_limit(),
                )
                svc._prune_runs_to_limit(svc.get_run_history_limit())
                self.assertEqual(len(svc.list_runs()), 30)
                self.assertEqual(svc.list_runs()[0]["runId"], "r_060")
            finally:
                svc.close()

            # Persistence across service reload
            svc2 = service.MiCloudBackupService(root / "state", sandbox, start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0)
            try:
                self.assertEqual(int(svc2._get_ledger("acct_a1")._conn.execute("PRAGMA synchronous;").fetchone()[0]), 1)
                self.assertEqual(svc2.get_state()["runHistoryLimit"], 30)
                self.assertEqual(len(svc2.get_state()["recentRuns"]), 30)

                tasks_resp = mcb_app._dispatch_get(svc2, "/api/tasks", {})
                self.assertIn("tasks", tasks_resp)
                self.assertIn("queue", tasks_resp)
                self.assertIn("defaultDataRoot", tasks_resp)
                self.assertNotIn("accounts", tasks_resp)
                self.assertNotIn("recentRuns", tasks_resp)

                accounts_resp = mcb_app._dispatch_get(svc2, "/api/accounts", {})
                self.assertIn("accounts", accounts_resp)
                self.assertNotIn("tasks", accounts_resp)
                self.assertNotIn("recentRuns", accounts_resp)

                runs_resp = mcb_app._dispatch_get(svc2, "/api/runs", {})
                self.assertEqual(runs_resp["runHistoryLimit"], 30)
                self.assertEqual(len(runs_resp["runs"]), 30)
            finally:
                svc2.close()

    def test_gallery_save_prunes_and_retry_failed_filters_scope_and_private_album(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            def _make_entry(iid: str, group_id: str, fname: str, mtype: str = "image", mime: str = "image/jpeg") -> dict[str, Any]:
                payload = f"payload-{iid}".encode("utf-8")
                sha = hashlib.sha1(payload).hexdigest()
                return {
                    "item": {
                        "id": iid,
                        "groupId": group_id,
                        "type": mtype,
                        "mimeType": mime,
                        "fileName": fname,
                        "size": len(payload),
                        "sha1": sha,
                        "dateTaken": 1700000000000,
                    },
                    "wire_blocks": [payload],
                    "storage": {"kss": {"blocks": [{"sha1": sha, "urls": [f"mock://{iid}/0"], "size": len(payload)}]}},
                }

            media_store = {
                "keep_img": _make_entry("keep_img", "1", "keep.jpg"),
                "keep_fail": _make_entry("keep_fail", "1", "keep_fail.jpg"),
                "drop_album": _make_entry("drop_album", "2", "drop_album.jpg"),
                "drop_shared": _make_entry("drop_shared", "sh_2", "drop_shared.jpg"),
                "drop_video": _make_entry("drop_video", "1", "drop_video.mp4", mtype="video", mime="video/mp4"),
                "drop_priv": _make_entry("drop_priv", "1000", "secret.jpg"),
            }
            client_holder: dict[str, _FakeMiCloudClient] = {}

            class _ScopedGalleryClient(_FakeMiCloudClient):
                def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True) -> tuple[int, dict[str, Any]]:
                    parsed = urllib.parse.urlsplit(path_and_query)
                    q = urllib.parse.parse_qs(parsed.query)
                    if parsed.path == "/gallery/user/album/list":
                        if q.get("isShared", ["false"])[0] == "true":
                            return 200, {
                                "code": 0,
                                "data": {
                                    "albums": [{"albumId": "sh_1", "name": "共享一"}, {"albumId": "sh_2", "name": "共享二"}],
                                    "isLastPage": True,
                                },
                            }
                        return 200, {
                            "code": 0,
                            "data": {
                                "albums": [
                                    {"albumId": "1", "name": "相机", "mediaCount": 3},
                                    {"albumId": "2", "name": "截图", "mediaCount": 1},
                                    {"albumId": "1000", "name": "私密相册", "mediaCount": 1},
                                ],
                                "isLastPage": True,
                            },
                        }
                    return super().get_json(path_and_query, timeout=timeout, retry_auth=retry_auth)

            def _factory(s: dict[str, Any], cb: Any):
                c = _ScopedGalleryClient(s, cb, app_key_b64, media_store)
                c.fail_always.add("keep_fail")
                client_holder["c"] = c
                return c

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=_factory,
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                tid = svc.save_task({
                    "name": "g_scope",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiGallery",
                    "selectedAlbumIds": ["1", "2"],
                    "selectedSharedAlbumIds": ["sh_1", "sh_2"],
                    "includePrivateAlbum": True,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivRoot",
                    "privateFolderName": "vault",
                    "privateAlbumConfirmed": True,
                    "mediaFilter": "all",
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]

                # Simulate an already-synced local file that must not be deleted on save pruning.
                synced_local = pool_mount / "u10001" / "data" / "MiGallery" / "截图" / "existing.jpg"
                synced_local.parent.mkdir(parents=True, exist_ok=True)
                synced_local.write_bytes(b"already-synced")
                svc._tasks[tid]["targetDirPendingEmptyCheck"] = False

                book = svc._get_ledger(aid)

                def _seed_failures(include_keep: bool = True) -> None:
                    rows = [
                        ("drop_album", "2", False, media_store["drop_album"]["item"]),
                        ("drop_shared", "sh_2", True, media_store["drop_shared"]["item"]),
                        ("drop_video", "1", False, media_store["drop_video"]["item"]),
                        ("drop_priv", "1000", False, media_store["drop_priv"]["item"]),
                    ]
                    if include_keep:
                        rows.append(("keep_img", "1", False, media_store["keep_img"]["item"]))
                    for iid, alb, shared, item in rows:
                        book.record_failed_item(
                            task_id=tid,
                            item_id=iid,
                            album_id=alb,
                            is_shared=shared,
                            file_name=item["fileName"],
                            error_code="DOWNLOAD_FAILED",
                            error_message="transient",
                            attempts=1,
                            item_json=json.dumps(item, ensure_ascii=False),
                        )

                _seed_failures(include_keep=True)
                # Add a pending_conflict row (in excluded album "2") and a REBUILD_LOCAL_RETAINED row; both must be preserved.
                book.record_rebuild_conflict(
                    task_id=tid,
                    item_id="conflict_in_drop_album",
                    album_id="2",
                    is_shared=False,
                    file_name="conflict.jpg",
                    rel_path="截图/conflict.jpg",
                    error_code="REBUILD_CONFLICT",
                    error_message="conflict",
                    item_json=json.dumps({"id": "conflict_in_drop_album", "fileName": "conflict.jpg"}),
                    cloud_sha1="a" * 40,
                )
                book.record_failed_item(
                    task_id=tid,
                    item_id="retained_local",
                    album_id="2",
                    is_shared=False,
                    file_name="retained.jpg",
                    error_code="REBUILD_LOCAL_RETAINED",
                    error_message="retained",
                    attempts=0,
                    item_json="{}",
                )

                # Narrow scope on save: drop album "2", drop shared "sh_2", image-only, disable private album.
                svc.save_task({
                    "id": tid,
                    "name": "g_scope",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiGallery",
                    "selectedAlbumIds": ["1"],
                    "selectedSharedAlbumIds": ["sh_1"],
                    "includePrivateAlbum": False,
                    "mediaFilter": "image",
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                remaining_after_save = {r["itemId"] for r in svc.list_failed_items(tid)["items"]}
                self.assertEqual(remaining_after_save, {"keep_img", "conflict_in_drop_album", "retained_local"})
                self.assertTrue(synced_local.is_file(), "pruning failures must not delete synced local files")

                # Re-inject residual stale out-of-scope rows (simulating rows present before retry_failed).
                _seed_failures(include_keep=False)
                # Remove retained_local temporarily so we can verify clean "succeeded" on keep_img.
                book.remove_failed_item(tid, "retained_local")

                svc.enqueue_task(tid, mode="retry_failed", trigger_type="retry")
                self.assertTrue(svc.run_next_job_sync())

                c = client_holder["c"]
                self.assertEqual(c.storage_calls, ["keep_img"])
                runs = svc.list_runs(task_id=tid, limit=1)
                self.assertEqual(runs[0]["status"], "succeeded")
                self.assertEqual(runs[0]["downloadedCount"], 1)
                self.assertEqual(runs[0]["skippedCount"], 0)
                self.assertEqual(runs[0]["failedCount"], 0)
                self.assertEqual({r["itemId"] for r in svc.list_failed_items(tid)["items"]}, {"conflict_in_drop_album"})

                # Verify status when only stale out-of-scope rows + 1 failing in-scope row exist -> "failed" (not "partial").
                c.storage_calls.clear()
                _seed_failures(include_keep=False)
                book.record_failed_item(
                    task_id=tid,
                    item_id="keep_fail",
                    album_id="1",
                    is_shared=False,
                    file_name="keep_fail.jpg",
                    error_code="DOWNLOAD_FAILED",
                    error_message="transient",
                    attempts=1,
                    item_json=json.dumps(media_store["keep_fail"]["item"], ensure_ascii=False),
                )
                svc.enqueue_task(tid, mode="retry_failed", trigger_type="retry")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(set(c.storage_calls), {"keep_fail"})
                runs = svc.list_runs(task_id=tid, limit=1)
                self.assertEqual(runs[0]["status"], "failed")
                self.assertEqual(runs[0]["downloadedCount"], 0)
                self.assertEqual(runs[0]["skippedCount"], 0)
                self.assertEqual(runs[0]["failedCount"], 1)
                self.assertEqual(
                    {r["itemId"] for r in svc.list_failed_items(tid)["items"]},
                    {"keep_fail", "conflict_in_drop_album"},
                )

                # Verify status when ONLY stale out-of-scope rows exist -> "succeeded" with zero counts.
                book.remove_failed_item(tid, "keep_fail")
                _seed_failures(include_keep=False)
                c.storage_calls.clear()
                svc.enqueue_task(tid, mode="retry_failed", trigger_type="retry")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(c.storage_calls, [])
                runs = svc.list_runs(task_id=tid, limit=1)
                self.assertEqual(runs[0]["status"], "succeeded")
                self.assertEqual(runs[0]["downloadedCount"], 0)
                self.assertEqual(runs[0]["skippedCount"], 0)
                self.assertEqual(runs[0]["failedCount"], 0)
                self.assertEqual({r["itemId"] for r in svc.list_failed_items(tid)["items"]}, {"conflict_in_drop_album"})
            finally:
                svc.close()

    def test_recorder_save_prunes_and_retry_failed_filters_categories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)

            rec_bytes = b"recorder-audio-bytes"
            rec_sha = hashlib.sha1(rec_bytes).hexdigest()
            call_bytes = b"call-audio-bytes"
            call_sha = hashlib.sha1(call_bytes).hexdigest()
            requested_ids: list[str] = []

            class _FakeRecClient:
                def __init__(self, session: dict[str, Any], _cb: Any = None) -> None:
                    self.session = session

                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if "/sfs/ns/recorder/file/rec_keep/block/storage" in path:
                        requested_ids.append("rec_keep")
                        return 200, {
                            "code": 0,
                            "data": {"kss": {"blocks": [{"sha1": rec_sha, "size": len(rec_bytes), "urls": ["https://example.invalid/rec_keep"]}]}},
                        }
                    if "/sfs/ns/recorder/file/rec_call/block/storage" in path:
                        requested_ids.append("rec_call")
                        return 200, {
                            "code": 0,
                            "data": {"kss": {"blocks": [{"sha1": call_sha, "size": len(call_bytes), "urls": ["https://example.invalid/rec_call"]}]}},
                        }
                    raise AssertionError(f"unexpected path: {path}")

                def open_download_stream(self, url: str, **_kw: Any) -> Any:
                    import io

                    return io.BytesIO(rec_bytes if url.endswith("/rec_keep") else call_bytes)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=_FakeRecClient,  # type: ignore[arg-type]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_rec_scope"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "RecTest", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev1", "cloudCookies": {"serviceToken": "tok"}}
                tid = svc.save_task({
                    "name": "r_scope",
                    "accountId": aid,
                    "taskType": "recorder",
                    "targetDir": "/nas/pool0/u10001/data/MiRec",
                    "selectedCategories": ["recorder", "phonecall"],
                    "dirPreset": "category_ym",
                    "schedule": "manual",
                })["task"]["id"]

                book = svc._get_ledger(aid)
                rec_keep_item = {
                    "id": "rec_keep",
                    "category": "recorder",
                    "fileName": "voice.m4a",
                    "mimeType": "audio/mp4",
                    "size": len(rec_bytes),
                    "sha1": rec_sha,
                    "recordedAtMs": 1700000000000,
                }
                rec_call_item = {
                    "id": "rec_call",
                    "category": "phonecall",
                    "fileName": "call.m4a",
                    "mimeType": "audio/mp4",
                    "size": len(call_bytes),
                    "sha1": call_sha,
                    "recordedAtMs": 1700000000000,
                }
                for item in (rec_keep_item, rec_call_item):
                    book.record_failed_item(
                        task_id=tid,
                        item_id=item["id"],
                        album_id=item["category"],
                        is_shared=False,
                        file_name=item["fileName"],
                        error_code="DOWNLOAD_FAILED",
                        error_message="transient",
                        attempts=1,
                        item_json=json.dumps(item, ensure_ascii=False),
                    )
                book.record_rebuild_conflict(
                    task_id=tid,
                    item_id="rec_conflict",
                    album_id="phonecall",
                    is_shared=False,
                    file_name="conflict.m4a",
                    rel_path="通话录音/conflict.m4a",
                    error_code="REBUILD_CONFLICT",
                    error_message="conflict",
                    item_json=json.dumps({"id": "rec_conflict", "category": "phonecall", "fileName": "conflict.m4a"}),
                    cloud_sha1="b" * 40,
                )

                # Narrow to recorder only -> phonecall ordinary failure must be pruned immediately.
                svc.save_task({
                    "id": tid,
                    "name": "r_scope",
                    "accountId": aid,
                    "taskType": "recorder",
                    "targetDir": "/nas/pool0/u10001/data/MiRec",
                    "selectedCategories": ["recorder"],
                    "dirPreset": "category_ym",
                    "schedule": "manual",
                })
                self.assertEqual(
                    {r["itemId"] for r in svc.list_failed_items(tid)["items"]},
                    {"rec_keep", "rec_conflict"},
                )

                # Re-inject stale phonecall failure and run retry_failed.
                book.record_failed_item(
                    task_id=tid,
                    item_id="rec_call",
                    album_id="phonecall",
                    is_shared=False,
                    file_name="call.m4a",
                    error_code="DOWNLOAD_FAILED",
                    error_message="stale",
                    attempts=1,
                    item_json=json.dumps(rec_call_item, ensure_ascii=False),
                )
                svc.enqueue_task(tid, mode="retry_failed", trigger_type="retry")
                self.assertTrue(svc.run_next_job_sync())

                self.assertEqual(requested_ids, ["rec_keep"])
                runs = svc.list_runs(task_id=tid, limit=1)
                self.assertEqual(runs[0]["status"], "succeeded")
                self.assertEqual(runs[0]["downloadedCount"], 1)
                self.assertEqual(runs[0]["skippedCount"], 0)
                self.assertEqual(runs[0]["failedCount"], 0)
                self.assertEqual({r["itemId"] for r in svc.list_failed_items(tid)["items"]}, {"rec_conflict"})
            finally:
                svc.close()

    def test_drive_save_prunes_and_retry_failed_filters_scope_and_preserves_orphans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u100" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

            keep_bytes = b"drive-keep-bytes"
            keep_sha = hashlib.sha1(keep_bytes).hexdigest()
            drop_bytes = b"drive-drop-bytes"
            drop_sha = hashlib.sha1(drop_bytes).hexdigest()
            root_bytes = b"drive-root-bytes"
            root_sha = hashlib.sha1(root_bytes).hexdigest()
            downloaded_ids: list[str] = []

            class _FakeDriveScopeClient:
                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if "/drive/v2/user/files/download" in path:
                        for fid, sha in (("f_keep", keep_sha), ("f_drop", drop_sha), ("f_root", root_sha)):
                            if fid in path:
                                downloaded_ids.append(fid)
                                return 200, {
                                    "code": 0,
                                    "data": {"downLoads": [{"kss": {"secure_key": "", "blocks": [{"sha1": sha, "urls": [f"https://example.invalid/{fid}"]}]}}]},
                                }
                    raise AssertionError(f"unexpected path: {path}")

                def open_download_stream(self, url: str, **_kw: Any) -> Any:
                    import io

                    if url.endswith("/f_keep"):
                        return io.BytesIO(keep_bytes)
                    if url.endswith("/f_drop"):
                        return io.BytesIO(drop_bytes)
                    return io.BytesIO(root_bytes)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda _s, _cb: _FakeDriveScopeClient(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_drv_scope"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "DrvTest", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev1", "cloudCookies": {"serviceToken": "tok"}}
                tid = svc.save_task({
                    "name": "d_scope",
                    "accountId": aid,
                    "taskType": "drive",
                    "targetDir": "/nas/pool0/u100/data/MiDrive",
                    "driveScope": "all",
                    "schedule": "manual",
                })["task"]["id"]

                book = svc._get_ledger(aid)
                nodes = [
                    {"id": "d_keep", "parentId": "0", "type": "folder", "name": "保留", "status": "normal", "privacyStatus": "NORMAL"},
                    {"id": "d_drop", "parentId": "0", "type": "folder", "name": "排除", "status": "normal", "privacyStatus": "NORMAL"},
                    {"id": "f_keep", "parentId": "d_keep", "type": "file", "name": "keep.txt", "size": len(keep_bytes), "sha1": keep_sha, "status": "normal", "privacyStatus": "NORMAL"},
                    {"id": "f_drop", "parentId": "d_drop", "type": "file", "name": "drop.txt", "size": len(drop_bytes), "sha1": drop_sha, "status": "normal", "privacyStatus": "NORMAL"},
                    {"id": "f_root", "parentId": "0", "type": "file", "name": "root.txt", "size": len(root_bytes), "sha1": root_sha, "status": "normal", "privacyStatus": "NORMAL"},
                    {"id": "unknown_parent_file", "parentId": "absent_parent", "type": "file", "name": "orphan.txt", "size": 3, "sha1": hashlib.sha1(b"123").hexdigest(), "status": "normal", "privacyStatus": "NORMAL"},
                ]
                book.upsert_drive_nodes(tid, nodes)

                def _seed_drive_failures(include_keep: bool = True, include_orphans: bool = True) -> None:
                    ids = ["f_drop", "f_root"]
                    if include_keep:
                        ids.append("f_keep")
                    if include_orphans:
                        ids.extend(["unknown", "unknown_parent_file"])
                    for fid in ids:
                        book.record_failed_item(
                            task_id=tid,
                            item_id=fid,
                            album_id="0",
                            is_shared=False,
                            file_name=f"{fid}.txt",
                            error_code="DOWNLOAD_FAILED",
                            error_message="transient",
                            attempts=1,
                            item_json=json.dumps({"id": fid}),
                        )

                _seed_drive_failures(include_keep=True, include_orphans=True)
                book.record_rebuild_conflict(
                    task_id=tid,
                    item_id="drv_conflict",
                    album_id="0",
                    is_shared=False,
                    file_name="conflict.txt",
                    rel_path="排除/conflict.txt",
                    error_code="REBUILD_CONFLICT",
                    error_message="conflict",
                    item_json=json.dumps({"id": "drv_conflict"}),
                    cloud_sha1="c" * 40,
                )

                # Narrow to selected folder d_keep only (exclude d_drop and root files).
                svc.save_task({
                    "id": tid,
                    "name": "d_scope",
                    "accountId": aid,
                    "taskType": "drive",
                    "targetDir": "/nas/pool0/u100/data/MiDrive",
                    "driveScope": "selected",
                    "selectedDriveFolderIds": ["d_keep"],
                    "includeDriveRootFiles": False,
                    "schedule": "manual",
                })
                self.assertEqual(
                    {r["itemId"] for r in svc.list_failed_items(tid)["items"]},
                    {"f_keep", "unknown", "unknown_parent_file", "drv_conflict"},
                )

                # Re-inject stale out-of-scope f_drop and f_root failures and run retry_failed.
                _seed_drive_failures(include_keep=False, include_orphans=False)
                svc.enqueue_task(tid, mode="retry_failed", trigger_type="retry")
                self.assertTrue(svc.run_next_job_sync())

                self.assertEqual(downloaded_ids, ["f_keep"])
                runs = svc.list_runs(task_id=tid, limit=1)
                self.assertEqual(runs[0]["status"], "succeeded")
                self.assertEqual(runs[0]["downloadedCount"], 1)
                self.assertEqual(runs[0]["failedCount"], 0)
                self.assertEqual(
                    {r["itemId"] for r in svc.list_failed_items(tid)["items"]},
                    {"unknown", "unknown_parent_file", "drv_conflict"},
                )
            finally:
                svc.close()

    def test_gallery_recheck_album_and_private_recovers_pruned_failures_incrementally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            def _make_entry(iid: str, group_id: str, fname: str) -> dict[str, Any]:
                payload = f"payload-{iid}".encode("utf-8")
                sha = hashlib.sha1(payload).hexdigest()
                return {
                    "item": {
                        "id": iid,
                        "groupId": group_id,
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": fname,
                        "size": len(payload),
                        "sha1": sha,
                        "dateTaken": 1700000000000,
                    },
                    "wire_blocks": [payload],
                    "storage": {"kss": {"blocks": [{"sha1": sha, "urls": [f"mock://{iid}/0"], "size": len(payload)}]}},
                }

            media_store = {
                "p1_ok": _make_entry("p1_ok", "1", "cam.jpg"),
                "p2_ok": _make_entry("p2_ok", "2", "shot_ok.jpg"),
                "p2_fail": _make_entry("p2_fail", "2", "shot_fail.jpg"),
                "priv_fail": _make_entry("priv_fail", "1000", "vault_fail.jpg"),
            }
            album_tags = {"1": "5", "2": "7", "1000": "9"}
            gallery_requests: list[tuple[str, str]] = []
            client_holder: dict[str, _FakeMiCloudClient] = {}

            class _IncrementalGalleryClient(_FakeMiCloudClient):
                def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True) -> tuple[int, dict[str, Any]]:
                    parsed = urllib.parse.urlsplit(path_and_query)
                    q = urllib.parse.parse_qs(parsed.query)
                    if parsed.path == "/gallery/user/album/list":
                        if q.get("isShared", ["false"])[0] == "true":
                            return 200, {"code": 0, "data": {"albums": [], "isLastPage": True}}
                        return 200, {
                            "code": 0,
                            "data": {
                                "albums": [
                                    {"albumId": "1", "name": "相机", "mediaCount": 1},
                                    {"albumId": "2", "name": "截图", "mediaCount": 2},
                                    {"albumId": "1000", "name": "私密相册", "mediaCount": 1},
                                ],
                                "isLastPage": True,
                            },
                        }
                    if parsed.path == "/gallery/allitems":
                        alb_id = q.get("groupId", ["1"])[0]
                        sync_tag = q.get("tag", ["0"])[0]
                        gallery_requests.append((alb_id, sync_tag))
                        next_tag = album_tags.get(alb_id, "1")
                        if sync_tag != "0":
                            # Incremental-only cloud stub: no new events after cursor advances.
                            return 200, {"code": 0, "data": {"content": [], "syncTag": next_tag, "lastPage": True}}
                        items = [
                            v["item"]
                            for v in self._media_store.values()
                            if str(v["item"].get("groupId") or "") == alb_id
                        ]
                        return 200, {"code": 0, "data": {"content": items, "syncTag": next_tag, "lastPage": True}}
                    return super().get_json(path_and_query, timeout=timeout, retry_auth=retry_auth)

            def _factory(s: dict[str, Any], cb: Any):
                c = _IncrementalGalleryClient(s, cb, app_key_b64, media_store)
                c.fail_always.update({"p2_fail", "priv_fail"})
                client_holder["c"] = c
                return c

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=_factory,
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                tid = svc.save_task({
                    "name": "g_recheck",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiGallery",
                    "selectedAlbumIds": ["1", "2"],
                    "includePrivateAlbum": True,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivRoot",
                    "privateFolderName": "vault",
                    "privateHideDot": False,
                    "privateAlbumConfirmed": True,
                    "mediaFilter": "all",
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]

                # Step 1: Initial sync succeeds for p1_ok & p2_ok, fails for p2_fail & priv_fail,
                # while cursors advance to 5 / 7 / 9.
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())

                book = svc._get_ledger(aid)
                self.assertEqual(book.get_cursor(tid, "1"), "5")
                self.assertEqual(book.get_cursor(tid, "2"), "7")
                self.assertEqual(book.get_cursor(tid, "1000"), "9")
                self.assertEqual(
                    {r["itemId"] for r in svc.list_failed_items(tid)["items"]},
                    {"p2_fail", "priv_fail"},
                )
                p1_path = pool_mount / "u10001" / "data" / "MiGallery" / "相机" / "cam.jpg"
                p2_ok_path = pool_mount / "u10001" / "data" / "MiGallery" / "屏幕截图" / "shot_ok.jpg"
                p2_fail_path = pool_mount / "u10001" / "data" / "MiGallery" / "屏幕截图" / "shot_fail.jpg"
                priv_fail_path = pool_mount / "u10001" / "data" / "PrivRoot" / "vault" / "vault_fail.jpg"
                self.assertTrue(p1_path.is_file())
                self.assertTrue(p2_ok_path.is_file())
                self.assertFalse(p2_fail_path.exists())
                self.assertFalse(priv_fail_path.exists())

                # Step 2: Uncheck album "2" and disable private album.
                # Failures are pruned and only excluded albums' cursors are invalidated; album "1" stays at 5.
                svc.save_task({
                    "id": tid,
                    "name": "g_recheck",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiGallery",
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": False,
                    "mediaFilter": "all",
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                self.assertEqual(svc.list_failed_items(tid)["items"], [])
                self.assertEqual(book.get_cursor(tid, "1"), "5")
                self.assertEqual(book.get_cursor(tid, "2"), "0")
                self.assertEqual(book.get_cursor(tid, "1000"), "0")
                self.assertTrue(p2_ok_path.is_file(), "synced files must remain untouched")

                # Step 3: Restore download condition, re-check album "2" and private album, and run normal sync.
                c = client_holder["c"]
                c.fail_always.clear()
                c.storage_calls.clear()
                gallery_requests.clear()

                svc.save_task({
                    "id": tid,
                    "name": "g_recheck",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiGallery",
                    "selectedAlbumIds": ["1", "2"],
                    "includePrivateAlbum": True,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivRoot",
                    "privateFolderName": "vault",
                    "privateHideDot": False,
                    "privateAlbumConfirmed": True,
                    "mediaFilter": "all",
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())

                # Unchanged album "1" stays incremental (tag=5), re-enabled "2" and "1000" enumerate from tag=0.
                self.assertIn(("1", "5"), gallery_requests)
                self.assertIn(("2", "0"), gallery_requests)
                self.assertIn(("1000", "0"), gallery_requests)
                self.assertNotIn(("1", "0"), gallery_requests)
                # Previously failed items are recovered without re-downloading already-synced items.
                self.assertEqual(set(c.storage_calls), {"p2_fail", "priv_fail"})
                self.assertTrue(p2_fail_path.is_file())
                self.assertEqual(p2_fail_path.read_bytes(), b"payload-p2_fail")
                self.assertTrue(priv_fail_path.is_file())
                self.assertEqual(priv_fail_path.read_bytes(), b"payload-priv_fail")
                self.assertEqual(svc.list_failed_items(tid)["items"], [])
                run = svc.list_runs(task_id=tid, limit=1)[0]
                self.assertEqual(run["status"], "succeeded")
                self.assertEqual(run["downloadedCount"], 2)
                self.assertEqual(run["skippedCount"], 1)
                self.assertEqual(run["failedCount"], 0)

                # Step 4: Even when an unchecked album had no pruned failure (cursor stayed at "7"),
                # re-checking it resets only that newly added album's cursor while preserving album "1".
                svc.save_task({
                    "id": tid,
                    "name": "g_recheck",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiGallery",
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": False,
                    "mediaFilter": "all",
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                self.assertEqual(book.get_cursor(tid, "1"), "5")
                self.assertEqual(book.get_cursor(tid, "2"), "7")

                re_added = svc.save_task({
                    "id": tid,
                    "name": "g_recheck",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiGallery",
                    "selectedAlbumIds": ["1", "2"],
                    "includePrivateAlbum": False,
                    "mediaFilter": "all",
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                self.assertTrue(re_added["cursorReset"])
                self.assertEqual(book.get_cursor(tid, "1"), "5")
                self.assertEqual(book.get_cursor(tid, "2"), "0")
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()
