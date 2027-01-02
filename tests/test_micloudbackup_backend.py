"""Core unit tests for `micloudbackup` crypto, E2EE, auth, paths, EXIF, and ledger.

Also re-exports shared test support symbols for sibling test modules.
"""

from __future__ import annotations

import email.message
import hashlib
import io
import json
import os
import sqlite3
import struct
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from typing import Any
from unittest import mock

try:
    from .micloudbackup_test_support import (
        BACKEND_DIR,
        DataPoolSandbox,
        REPO_ROOT,
        SecurityBoundaryError,
        _FakeMiCloudClient,
        _FastSqliteConnection,
        _FastSqliteCursor,
        _FastSqliteModuleProxy,
        _encrypt_record_key_be,
        _fast_sqlite_ledgers,
        _isolated_micloud_fixture,
        _load_mcb_modules,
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
        _FastSqliteConnection,
        _FastSqliteCursor,
        _FastSqliteModuleProxy,
        _encrypt_record_key_be,
        _fast_sqlite_ledgers,
        _isolated_micloud_fixture,
        _load_mcb_modules,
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



if __name__ == "__main__":
    unittest.main()
