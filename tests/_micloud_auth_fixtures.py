"""Shared offline fake passport and response helpers for micloudbackup auth tests."""

from __future__ import annotations

import email.message
import json
import threading
import urllib.parse
from collections.abc import Iterable
from typing import Any

IDENTITY_FLAGS: dict[str, int] = {
    "phone": 4,
    "email": 8,
    "device_code": 33554432,
    "device_push": 33554432,
}

ACCOUNT_ORIGIN = "https://account.xiaomi.com"


def passport_json(payload: dict[str, Any]) -> bytes:
    """Encode a synthetic Xiaomi passport JSON body with the &&&START&&& prefix."""
    return ("&&&START&&&" + json.dumps(payload)).encode("utf-8")


def passport_headers(
    *cookies: str,
    content_type: str | None = None,
    location: str = "",
) -> email.message.Message:
    """Build synthetic HTTP response headers with optional Set-Cookie/Content-Type/Location."""
    result = email.message.Message()
    if content_type:
        result["Content-Type"] = content_type
    for cookie in cookies:
        result.add_header("Set-Cookie", cookie)
    if location:
        result["Location"] = location
    return result


def passport_response(
    status: int,
    payload: Any = None,
    *,
    content_type: str | None = None,
    body: bytes | None = None,
    cookies: Iterable[str] = (),
    location: str = "",
    prefix: bool = False,
) -> tuple[int, email.message.Message, bytes]:
    """Build a synthetic `(status, headers, raw_bytes)` tuple for auth HTTP stubs."""
    headers = passport_headers(*cookies, content_type=content_type, location=location)
    if body is not None:
        raw = body
    elif prefix:
        raw = passport_json(payload if isinstance(payload, dict) else {})
    else:
        raw = json.dumps(payload or {}).encode("utf-8")
    return status, headers, raw


class FakePassport:
    """Configurable offline fake Xiaomi passport HTTP endpoint.

    Supports five test profiles via `mode`:
    - `"captcha"`: password login + captcha image fetch/refresh + cookie rotation.
    - `"chain"`: consecutive MFA identity challenges (phone, email, device_code, device_push).
    - `"ticket"`: ticket send/resend retention, rate-limit, and push-restart flows.
    - `"push"`: device-push long-polling, switch synchronization, and endpoint validation.
    - `"qr"`: QR login initialization, image fetch, and scripted long-poll events.
    """

    def __init__(
        self,
        *,
        mode: str = "captcha",
        # Chain-mode parameters
        first: str = "phone",
        continuation: dict[str, Any] | None = None,
        # Ticket-mode parameters
        options: Iterable[int] = (4, 8),
        trust: Any = None,
        # Push-mode parameters
        notification: str = "/fe/service/identity/authStart",
        push_url: str = "/identity/auth/pushStart",
        lp: str = "https://lp.account.xiaomi.com/identity/lp",
        flags: Iterable[int] = (33554432, 4),
        # QR-mode parameters
        qr_url: str = ACCOUNT_ORIGIN + "/qr",
        qr_lp: str = "/poll",
        qr_init_reply: Any = None,
        qr_login_url_reply: Any = None,
        qr_image_reply: Any = None,
        qr_poll_replies: Iterable[Any] = (),
        qr_strict_no_poll: bool = False,
    ) -> None:
        self.mode = mode
        # Shared observation
        self.urls: list[str] = []
        self.requests: list[tuple[str, str]] = []

        # Captcha-mode state
        self.captcha_url = "/pass/getCode?style=login"
        self.image_count = 0
        self.init_count = 0
        self.submit_count = 0
        self.images_ok = True
        self.invalid_submit = False
        self.initial_image_response: tuple[int, bytes] | None = None
        self.refresh_started: threading.Event | None = None
        self.refresh_release: threading.Event | None = None
        self.challenge_cookies: list[str] = []
        self.submit_cookies: list[str] = []
        self.codes: list[str] = []

        # Chain-mode state
        self.first = first
        self.continuation: dict[str, Any] = continuation if continuation is not None else {"code": 0}
        self.trust = trust
        self.chained = False
        self.sent: list[str] = []
        self.submissions: list[tuple[str, dict[str, list[str]], str]] = []
        self.preflight_started: threading.Event | None = None
        self.preflight_release: threading.Event | None = None

        # Ticket-mode state
        self.options: list[int] = list(options)
        self.responses: dict[str, list[Any]] = {"phone": [], "email": []}
        self.verify_responses: list[dict[str, Any]] = [{"code": 0}]
        self.sends: list[tuple[str, str]] = []
        self.verifies: list[tuple[str, dict[str, list[str]], str]] = []
        self.push_count = 0
        self.poll_started = threading.Event()
        self.poll_release = threading.Event()

        # Push-mode state
        self.notification = notification
        self.push_url = push_url
        self.lp = lp
        self.flags: list[int] = list(flags)
        self.send_reply: Any = (200, b"")
        self.poll_reply: Any = (200, passport_json({"code": 70016}))
        self.verify_reply: Any = (200, passport_json({"code": 70014}))
        self.polls = 0
        self.poll_cookies: list[str] = []
        self.send_cookies: list[str] = []
        self.second_poll = threading.Event()
        self.release_poll = threading.Event()
        self.hold_first_poll = False
        self.first_poll = threading.Event()
        self.phone_sent = threading.Event()
        self.confirm_posts = 0

        # QR-mode state
        self.qr_url = qr_url
        self.qr_lp = qr_lp
        self.qr_init_reply = qr_init_reply
        self.qr_login_url_reply = qr_login_url_reply
        self.qr_image_reply = qr_image_reply
        self.qr_poll_replies: list[Any] = list(qr_poll_replies)
        self.qr_strict_no_poll = qr_strict_no_poll
        self.qr_polled = threading.Event()

    def http(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        timeout: float = 30.0,
    ) -> tuple[int, Any, bytes]:
        del timeout
        headers = headers or {}
        cookie = headers.get("Cookie", "")
        path = urllib.parse.urlsplit(url).path
        self.urls.append(url)
        self.requests.append((method, path))

        if self.mode == "captcha":
            return self._http_captcha(path, headers, cookie, data)
        if self.mode == "chain":
            return self._http_chain(path, method, cookie, data)
        if self.mode == "ticket":
            return self._http_ticket(path, method, cookie, data)
        if self.mode == "push":
            return self._http_push(path, method, cookie)
        if self.mode == "qr":
            return self._http_qr(path)
        raise AssertionError(f"unknown FakePassport mode: {self.mode}")

    def _http_captcha(
        self, path: str, headers: dict[str, str], cookie: str, data: bytes | None,
    ) -> tuple[int, Any, bytes]:
        if path == "/pass/serviceLogin":
            self.init_count += 1
            return 200, passport_headers("init=fixture; Path=/"), passport_json({
                "sid": "i.mi.com", "callback": "https://i.mi.com/sts", "_sign": "fixture", "qs": "fixture",
            })
        if path == "/pass/serviceLoginAuth2":
            self.submit_count += 1
            self.submit_cookies.append(cookie)
            form = urllib.parse.parse_qs((data or b"").decode("utf-8"))
            self.codes.append(form.get("captCode", [""])[0])
            if self.invalid_submit and form.get("captCode"):
                return 200, passport_headers("ick=; Max-Age=0"), passport_json({"code": 1, "desc": "challenge rejected"})
            if form.get("captCode"):
                return 200, passport_headers(), passport_json({"code": 0, "userId": "100", "passToken": "fixture"})
            return 200, passport_headers("session=fixture; Path=/"), passport_json({"captchaUrl": self.captcha_url})
        if path == "/pass/getCode":
            self.image_count += 1
            self.challenge_cookies.append(cookie)
            if self.image_count >= 2 and self.refresh_started is not None:
                self.refresh_started.set()
                assert self.refresh_release is not None
                if not self.refresh_release.wait(3):
                    raise AssertionError("refresh was not released")
            if self.initial_image_response is not None:
                status, body = self.initial_image_response
                return status, passport_headers("ick=fixture"), body
            if not self.images_ok:
                return 502, passport_headers("ick=; Max-Age=0"), b"error page"
            assert "no-cache" in headers["Cache-Control"]
            if self.image_count == 1:
                out = passport_headers("ick=first; Path=/", "stale=fixture; Path=/")
            else:
                out = passport_headers("ick=next; Path=/", "stale=; Max-Age=0")
            return 200, out, b"\x89PNG\r\n\x1a\n" + bytes([self.image_count]) * 16
        raise AssertionError(f"unexpected fixture path: {path}")

    def _http_chain(
        self, path: str, method: str, cookie: str, data: bytes | None,
    ) -> tuple[int, Any, bytes]:
        form = urllib.parse.parse_qs((data or b"").decode("utf-8"))
        if path == "/pass/serviceLogin":
            return 200, passport_headers(), passport_json(
                {"sid": "i.mi.com", "callback": "https://i.mi.com/sts", "_sign": "s", "qs": "q"}
            )
        if path == "/pass/serviceLoginAuth2":
            return 200, passport_headers(), passport_json({"notificationUrl": "/fe/service/identity/authStart"})
        if path == "/identity/list":
            challenge: dict[str, Any] = {"code": 2, "options": [IDENTITY_FLAGS[self.first]]}
            if self.trust is not None:
                challenge["trustCheckBoxSelected"] = self.trust
            return 200, passport_headers("stage=first"), passport_json(challenge)
        if path == "/identity/auth/pushStart":
            self.sent.append(self.first)
            return 200, passport_headers(), b""
        if path == "/identity/lp":
            return 200, passport_headers("stage=poll"), passport_json({"code": 0, "confirmResult": "fixture-confirm"})
        if path == "/identity/auth/sendPhoneTicket":
            self.sent.append("phone")
            return 200, passport_headers(), passport_json({"code": 0})
        if path == "/identity/auth/sendEmailTicket":
            self.sent.append("email")
            return 200, passport_headers(), passport_json({"code": 0})

        if path == "/identity/auth/verifyPhone":
            channel = "phone"
        elif path == "/identity/auth/verifyEmail":
            channel = "email"
        elif path == "/identity/auth/deviceAuth":
            channel = self.first if self.first.startswith("device_") else "device_code"
        else:
            raise AssertionError(f"unexpected fixture path: {path}")

        if method == "GET":
            if self.chained and self.preflight_started is not None:
                self.preflight_started.set()
                assert self.preflight_release is not None
                assert self.preflight_release.wait(2)
            if channel.startswith("device_"):
                body: dict[str, Any] = {
                    "code": 0,
                    "type": "push" if channel == "device_push" else "code",
                    "pushUrl": "https://account.xiaomi.com/identity/auth/pushStart",
                }
                if channel == "device_push":
                    body["lp"] = "https://lp.account.xiaomi.com/identity/lp"
                return 200, passport_headers(), passport_json(body)
            return 200, passport_headers(), passport_json({"code": 0, "maskedPhone": "***", "maskedEmail": "***"})

        self.submissions.append((channel, form, cookie))
        if form.get("ticket") == ["000000"]:
            return 200, passport_headers("stage=retry"), passport_json({"code": 42})
        if not self.chained:
            self.chained = True
            return 200, passport_headers("stage=second"), passport_json(self.continuation)
        return 200, passport_headers("userId=300", "passToken=fixture-pass"), passport_json({"code": 0})

    def _http_ticket(
        self, path: str, method: str, cookie: str, data: bytes | None,
    ) -> tuple[int, Any, bytes]:
        form = urllib.parse.parse_qs((data or b"").decode("utf-8"))
        if path == "/pass/serviceLogin":
            return 200, passport_headers(), passport_json({"_sign": "fixture", "qs": "fixture", "callback": "https://i.mi.com/sts"})
        if path == "/pass/serviceLoginAuth2":
            return 200, passport_headers(), passport_json({"notificationUrl": "/fe/service/identity/authStart"})
        if path == "/identity/list":
            result: dict[str, Any] = {"code": 2, "options": self.options}
            if self.trust is not None:
                result["trustCheckBoxSelected"] = self.trust
            return 200, passport_headers(), passport_json(result)
        if path == "/identity/auth/deviceAuth" and method == "GET":
            return 200, passport_headers(), passport_json({
                "code": 0,
                "type": "push",
                "pushUrl": "https://account.xiaomi.com/identity/auth/pushStart",
                "lp": "https://lp.account.xiaomi.com/identity/lp",
            })
        if path == "/identity/auth/pushStart":
            self.push_count += 1
            return 200, passport_headers(), passport_json({"code": 0 if self.push_count == 1 else 20024})
        if path == "/identity/lp":
            self.poll_started.set()
            self.poll_release.wait(2)
            return 200, passport_headers(), passport_json({"code": 70016})
        for channel, suffix in (("phone", "Phone"), ("email", "Email")):
            if path == f"/identity/auth/send{suffix}Ticket":
                self.sends.append((channel, form["retry"][0]))
                reply = self.responses[channel].pop(0)
                if isinstance(reply, Exception):
                    raise reply
                status, body = reply if isinstance(reply, tuple) else (200, reply)
                return status, passport_headers(f"session=send{len(self.sends)}"), passport_json(body)
            if path == f"/identity/auth/verify{suffix}":
                if method == "GET":
                    return 200, passport_headers(), passport_json({"code": 0})
                self.verifies.append((channel, form, cookie))
                reply = self.verify_responses.pop(0)
                hdrs = passport_headers("userId=100", "passToken=fixture") if reply["code"] == 0 else passport_headers()
                return 200, hdrs, passport_json(reply)
        raise AssertionError(f"unexpected fixture path: {path}")

    def _http_push(self, path: str, method: str, cookie: str) -> tuple[int, Any, bytes]:
        if path == "/pass/serviceLogin":
            return 200, passport_headers(), passport_json({"sid": "i.mi.com", "callback": "fixture", "_sign": "s", "qs": "q"})
        if path == "/pass/serviceLoginAuth2":
            return 200, passport_headers(), passport_json({"notificationUrl": self.notification})
        if path == "/identity/list":
            return 200, passport_headers("stage=identity"), passport_json({"code": 2, "options": self.flags})
        if path == "/identity/auth/deviceAuth" and method == "GET":
            return 200, passport_headers(), passport_json({"code": 0, "type": "push", "pushUrl": self.push_url, "lp": self.lp})
        if path == "/identity/auth/verifyPhone":
            return 200, passport_headers(), passport_json({"code": 0, "maskedPhone": "***"})
        if path == "/identity/auth/pushStart":
            status, body = self.send_reply
            return status, passport_headers("stage=activation"), body
        if path == "/identity/lp":
            self.polls += 1
            self.poll_cookies.append(cookie)
            if self.polls == 1 and self.hold_first_poll:
                self.first_poll.set()
                if not self.release_poll.wait(3):
                    raise TimeoutError()
            if self.polls == 2:
                self.second_poll.set()
                if not self.release_poll.wait(3):
                    raise TimeoutError()
                return 200, passport_headers("stage=late"), passport_json({"code": 70016})
            if isinstance(self.poll_reply, Exception):
                raise self.poll_reply
            status, body = self.poll_reply
            return status, passport_headers("stage=polled"), body
        if path == "/identity/auth/deviceAuth" and method == "POST":
            self.confirm_posts += 1
            if isinstance(self.verify_reply, Exception):
                raise self.verify_reply
            status, body = self.verify_reply
            return status, passport_headers("stage=confirmed"), body
        if path == "/identity/auth/sendPhoneTicket":
            self.send_cookies.append(cookie)
            self.phone_sent.set()
            return 200, passport_headers("stage=phone"), passport_json({"code": 0})
        raise AssertionError(f"unexpected fixture route: {path}")

    def _http_qr(self, path: str) -> tuple[int, Any, bytes]:
        if path == "/pass/serviceLogin":
            return self._resolve_qr_reply(
                self.qr_init_reply,
                passport_response(200, {"qs": "fixture", "callback": "fixture", "_sign": "fixture"}, prefix=True),
            )
        if path == "/longPolling/loginUrl":
            return self._resolve_qr_reply(
                self.qr_login_url_reply,
                passport_response(200, {"code": 0, "qr": self.qr_url, "lp": self.qr_lp}, prefix=True),
            )
        if path in ("/qr", "/image"):
            return self._resolve_qr_reply(
                self.qr_image_reply,
                passport_response(200, content_type="image/png", body=b"\x89PNG\r\n\x1a\nfixture"),
            )
        if path == "/poll":
            if self.qr_strict_no_poll:
                raise AssertionError("an unsuccessful initialization must not start a poll")
            self.qr_polled.set()
            if not self.qr_poll_replies:
                raise AssertionError("no QR poll reply configured")
            event = self.qr_poll_replies.pop(0)
            if isinstance(event, Exception):
                raise event
            if isinstance(event, tuple) and len(event) == 3:
                return event
            status, payload = event
            return passport_response(status, payload)
        raise AssertionError(f"unexpected fixture route: {path}")

    @staticmethod
    def _resolve_qr_reply(override: Any, default: tuple[int, Any, bytes]) -> tuple[int, Any, bytes]:
        if override is None:
            return default
        if isinstance(override, Exception):
            raise override
        return override
