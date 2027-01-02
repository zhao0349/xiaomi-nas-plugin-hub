"""Xiaomi account QR code and redirect login flow manager."""

from __future__ import annotations

import http.client
import json
import logging
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable
from functools import partial
from typing import Any

from .common import (
    ACCOUNT_BASE,
    MAX_CONCURRENT_FLOWS,
    XiaomiAuthError,
    _apply_qr_cookies,
    _fetch_image_data_url,
    _millis,
    _raw_set_cookie_headers,
    _resolve_login_url,
    default_http_request,
    format_cookie_header,
    is_allowed_xiaomi_https_url,
    log_login_stage,
    log_poll_changes,
    login_mi_code,
    strip_xiaomi_prefix,
)


_QR_EXPIRED_CODES = (70008, 70024, 70031)


def _format_qr_poll_error(code: int) -> str:
    if code in _QR_EXPIRED_CODES:
        return "二维码已过期，请刷新后重新扫描"
    if code == 350008:
        return "此小米账号已被冻结，暂时无法登录"
    if code in (20024, 85005, 100001):
        return "操作过于频繁，请稍后再试"
    if code in (21314, 21317, 21327, 24017):
        return "扫码验证信息已过期，请刷新二维码重试"
    if code in (10001, 10003, 10011, 550025000):
        return f"小米登录服务暂时异常（code={code}），请稍后重试"
    return f"扫码登录未完成（code={code}）"


class QrLoginManager:
    """Non-blocking background Xiaomi QR login flow manager."""

    def __init__(
        self,
        *,
        sid: str,
        on_completed: Callable[[dict[str, Any], str | None], dict[str, Any]],
        http_fn: Callable[..., tuple[int, Any, bytes]] = default_http_request,
        allow_url_fn: Callable[[str], bool] = is_allowed_xiaomi_https_url,
        account_base: str = ACCOUNT_BASE,
        poll_interval_sec: float = 0.5,
        logger: logging.Logger | None = None,
        default_origin: str = "",
        allow_link_only: bool = False,
        qr_size: int = 480,
        thread_prefix: str = "xiaomi-qr",
    ) -> None:
        self._sid = str(sid or "").strip()
        if not self._sid:
            raise ValueError("sid is required")
        self._logger = logger
        self._on_completed = on_completed
        self._http_fn = http_fn
        self._allow_url_fn = allow_url_fn
        self._account_base = account_base.rstrip("/")
        self._poll_interval_sec = max(0.05, float(poll_interval_sec))
        self._default_origin = default_origin
        self._allow_link_only = bool(allow_link_only)
        self._qr_size = max(120, min(1024, int(qr_size)))
        self._thread_prefix = str(thread_prefix or "xiaomi-qr").strip() or "xiaomi-qr"
        self._lock = threading.Lock()
        self._flows: dict[str, dict[str, Any]] = {}

    def _log_stage(self, stage: str, **facts: Any) -> None:
        log_login_stage(self._logger, mode="qr", stage=stage, **facts)

    def _prune_locked(self) -> None:
        now = time.time()
        expired_ids = [
            fid
            for fid, item in self._flows.items()
            if item["status"] in ("completed", "expired", "error", "cancelled") and (now - item["updatedAt"]) > 180
        ]
        for fid in expired_ids:
            self._flows.pop(fid, None)
        if len(self._flows) >= MAX_CONCURRENT_FLOWS:
            oldest = min(self._flows.items(), key=lambda kv: kv[1]["createdAt"])[0]
            old_item = self._flows.pop(oldest, None)
            if old_item is not None:
                old_item["cancel"].set()

    def start(self, *, relogin_account_id: str | None = None, device_id: str | None = None) -> dict[str, Any]:
        dev_id = device_id or f"wb_{uuid.uuid4()}"
        ac: dict[str, str] = {"deviceId": dev_id, "sdkVersion": "3.4.1"}
        cookie_scopes: dict[str, tuple[str, str]] = {}
        sl_url = f"{self._account_base}/pass/serviceLogin?sid={urllib.parse.quote(self._sid, safe='')}&_json=true&_locale=zh_CN"
        try:
            st1, h1, b1 = self._http_fn(sl_url, headers={"Cookie": format_cookie_header(ac)}, timeout=20.0)
        except (OSError, http.client.HTTPException) as exc:
            raise XiaomiAuthError("NETWORK_ERROR", f"连接小米登录服务失败：{type(exc).__name__}", 502) from exc
        if st1 != 200:
            self._log_stage("init", outcome="failed", http=st1, headers=h1, err_code="QR_INIT_FAILED")
            raise XiaomiAuthError("QR_INIT_FAILED", f"小米登录接口请求失败（HTTP {st1}）", 502)
        _apply_qr_cookies(ac, cookie_scopes, sl_url, h1)
        try:
            j1 = json.loads(strip_xiaomi_prefix(b1))
        except json.JSONDecodeError as exc:
            raise XiaomiAuthError("QR_INIT_FAILED", f"小米登录接口返回异常（HTTP {st1}）", 502) from exc

        if not isinstance(j1, dict):
            raise XiaomiAuthError("QR_INIT_FAILED", "小米登录接口未返回有效扫码参数", 502)
        qs_val = str(j1.get("qs") or "")
        callback = str(j1.get("callback") or "")
        sign = str(j1.get("_sign") or "")
        service_param = str(j1.get("serviceParam") or "")
        params_present = bool(qs_val and callback and sign)
        self._log_stage("init", http=st1, headers=h1, mi_code=j1.get("code"),
                        outcome="ok" if params_present else "failed", params_present=params_present)
        if not params_present:
            raise XiaomiAuthError("QR_INIT_FAILED", "获取小米扫码参数失败，请稍后重试", 502)

        lp_q = urllib.parse.urlencode(
            {
                "_qrsize": str(self._qr_size),
                "qs": qs_val,
                "callback": callback,
                "_sign": sign,
                "sid": self._sid,
                "serviceParam": service_param,
                "_locale": "zh_CN",
                "_dc": str(_millis()),
                "needTheme": "false",
                "showActiveX": "false",
                "bizDeviceType": "",
            }
        )
        qr_init_url = f"{self._account_base}/longPolling/loginUrl?{lp_q}"
        try:
            st2, h2, b2 = self._http_fn(
                qr_init_url,
                headers={"Cookie": format_cookie_header(ac)},
                timeout=20.0,
            )
        except (OSError, http.client.HTTPException) as exc:
            raise XiaomiAuthError("NETWORK_ERROR", f"获取小米二维码失败：{type(exc).__name__}", 502) from exc
        if st2 != 200:
            self._log_stage("qr_url", outcome="failed", http=st2, headers=h2, err_code="QR_INIT_FAILED")
            raise XiaomiAuthError("QR_INIT_FAILED", f"小米二维码接口请求失败（HTTP {st2}）", 502)
        _apply_qr_cookies(ac, cookie_scopes, qr_init_url, h2)
        try:
            j2 = json.loads(strip_xiaomi_prefix(b2))
        except json.JSONDecodeError as exc:
            raise XiaomiAuthError("QR_INIT_FAILED", f"二维码接口返回异常（HTTP {st2}）", 502) from exc

        if not isinstance(j2, dict):
            raise XiaomiAuthError("QR_INIT_FAILED", "小米服务未返回有效二维码或轮询地址", 502)
        qr_url = str(j2.get("qr") or "")
        lp_url = str(j2.get("lp") or "")
        raw_login_url = str(j2.get("loginUrl") or "")
        login_url = ""
        if raw_login_url:
            try:
                login_url = _resolve_login_url(
                    raw_login_url, self._account_base, self._allow_url_fn,
                    "扫码授权地址不在小米官方域名白名单内", account_service_only=True,
                )
            except XiaomiAuthError:
                login_url = ""
        qr_ok = j2.get("code") == 0 and bool(lp_url and (qr_url or (self._allow_link_only and login_url)))
        self._log_stage("qr_url", http=st2, headers=h2, mi_code=j2.get("code"),
                        outcome="ok" if qr_ok else "failed", qr_present=bool(qr_url), poll_present=bool(lp_url))
        if not qr_ok:
            raise XiaomiAuthError("QR_INIT_FAILED", "小米服务未返回有效二维码或轮询地址", 502)
        try:
            timeout_sec = int(j2.get("timeout") or 300)
        except (TypeError, ValueError, OverflowError) as exc:
            raise XiaomiAuthError("QR_INIT_FAILED", "小米服务返回的二维码有效期异常", 502) from exc
        if timeout_sec <= 0:
            raise XiaomiAuthError("QR_INIT_FAILED", "小米服务返回的二维码有效期异常", 502)
        timeout_sec = min(timeout_sec, 300)
        lp_url = _resolve_login_url(
            lp_url, self._account_base, self._allow_url_fn,
            "扫码轮询地址不在小米官方域名白名单内",
        )

        image_http: int | None = None
        image_headers: Any = None

        def fetch_image(url: str, **kwargs: Any) -> tuple[int, Any, bytes]:
            nonlocal image_http, image_headers
            image_http, image_headers, body = self._http_fn(url, **kwargs)
            if not body.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")):
                body = b""
            return image_http, image_headers, body

        try:
            qr_data_url = _fetch_image_data_url(qr_url, ac, http_fn=fetch_image, allow_url_fn=self._allow_url_fn)
        except ValueError:
            qr_data_url = ""
        self._log_stage("qr_image", http=image_http, headers=image_headers, image_present=bool(qr_data_url),
                        outcome="ok" if qr_data_url else "failed",
                        state_header_present=bool(_raw_set_cookie_headers(image_headers)),
                        err_code=None if qr_data_url else "QR_IMAGE_FAILED")
        if not qr_data_url and not (self._allow_link_only and login_url):
            raise XiaomiAuthError("QR_INIT_FAILED", "无法取得有效的扫码二维码图像，请稍后重新获取", 502)
        flow_id = uuid.uuid4().hex
        cancel_ev = threading.Event()
        now = time.time()
        entry: dict[str, Any] = {
            "flowId": flow_id,
            "status": "waiting",
            "error": None,
            "errorCode": None,
            "confirming": False,
            "account": None,
            "qrDataUrl": qr_data_url,
            "loginUrl": login_url,
            "timeoutSec": timeout_sec,
            "createdAt": now,
            "updatedAt": now,
            "cancel": cancel_ev,
            "reloginAccountId": relogin_account_id,
        }
        with self._lock:
            self._prune_locked()
            self._flows[flow_id] = entry

        worker = threading.Thread(
            target=self._poll_loop,
            args=(flow_id, lp_url, ac, dev_id, timeout_sec, cancel_ev, relogin_account_id, cookie_scopes),
            daemon=True,
            name=f"{self._thread_prefix}-{flow_id[:8]}",
        )
        worker.start()
        return {
            "flowId": flow_id,
            "status": "waiting",
            "qrDataUrl": qr_data_url,
            "loginUrl": login_url,
            "timeoutSec": timeout_sec,
        }

    def _set_state(
        self,
        flow_id: str,
        status: str,
        *,
        error: str | None = None,
        error_code: str | None = None,
        confirming: bool | None = None,
        account: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            item = self._flows.get(flow_id)
            if not item:
                return
            item["status"] = status
            item["error"] = error
            item["errorCode"] = error_code
            if confirming is not None:
                item["confirming"] = confirming
            elif status != "scanned":
                item["confirming"] = False
            item["updatedAt"] = time.time()
            if account is not None:
                item["account"] = account
        outcome = {"completed": "ok", "expired": "expired", "error": "failed", "cancelled": "cancelled"}.get(status)
        if outcome:
            log_code = error_code or ("QR_EXPIRED" if status == "expired" else "QR_LOGIN_FAILED" if status == "error" else None)
            self._log_stage("terminal", outcome=outcome, err_code=log_code)

    def _poll_loop(
        self,
        flow_id: str,
        lp_url: str,
        ac: dict[str, str],
        device_id: str,
        timeout_sec: int,
        cancel_ev: threading.Event,
        relogin_account_id: str | None,
        cookie_scopes: dict[str, tuple[str, str]] | None = None,
    ) -> None:
        if cookie_scopes is None:
            cookie_scopes = {}
        deadline = time.monotonic() + timeout_sec + 10
        last_http_failure: int | None = None
        poll_event = log_poll_changes(partial(self._log_stage, "poll"))

        while not cancel_ev.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                st, headers, body = self._http_fn(
                    lp_url,
                    headers={"Cookie": format_cookie_header(ac)},
                    timeout=min(35.0, remaining),
                )
            except (TimeoutError, urllib.error.URLError) as exc:
                if "timed out" in str(exc).lower() or isinstance(exc, TimeoutError):
                    last_http_failure = None
                    poll_event(outcome="timeout")
                    cancel_ev.wait(self._poll_interval_sec)
                    continue
                self._set_state(flow_id, "error", error="轮询小米扫码状态时网络异常", error_code="QR_NETWORK")
                return
            except (OSError, http.client.HTTPException):
                self._set_state(flow_id, "error", error="轮询小米扫码状态时连接中断", error_code="QR_NETWORK")
                return

            if cancel_ev.is_set():
                return
            if st in (401, 403):
                poll_event(outcome="failed", http=st, headers=headers, err_code="QR_POLL_FAILED")
                self._set_state(flow_id, "error", error=f"小米扫码服务拒绝本次登录请求（HTTP {st}），请核实登录状态后重试", error_code=f"QR_HTTP_{st}")
                return
            if st == 408 or 500 <= st < 600:
                # Temporary upstream failure is not a QR expiry or confirmation.
                last_http_failure = st
                poll_event(outcome="failed", http=st, headers=headers, err_code="QR_POLL_FAILED")
                cancel_ev.wait(self._poll_interval_sec)
                continue
            if st != 200:
                poll_event(outcome="failed", http=st, headers=headers, err_code="QR_POLL_FAILED")
                self._set_state(flow_id, "error", error=f"小米扫码状态接口请求失败（HTTP {st}）", error_code="QR_POLL_FAILED")
                return
            last_http_failure = None
            _apply_qr_cookies(ac, cookie_scopes, lp_url, headers)
            try:
                payload = json.loads(strip_xiaomi_prefix(body))
            except json.JSONDecodeError:
                self._set_state(flow_id, "error", error="扫码确认接口返回了无法解析的响应", error_code="QR_INVALID")
                return

            if not isinstance(payload, dict):
                self._set_state(flow_id, "error", error="扫码确认接口返回了无效响应", error_code="QR_INVALID")
                return
            raw_code = payload.get("code")
            code = login_mi_code(raw_code)
            if raw_code is not None and code is None:
                poll_event(outcome="failed", http=st, headers=headers, err_code="INVALID_RESPONSE")
                self._set_state(flow_id, "error", error="扫码确认接口返回了无效状态", error_code="QR_INVALID")
                return
            challenge_present = bool(payload.get("notificationUrl"))
            identity_present = bool(payload.get("userId"))
            pass_credential_present = bool(payload.get("passToken") or ac.get("passToken"))
            location_present = bool(payload.get("location"))
            accepted = code in (0, None) and identity_present and bool(payload.get("passToken") or payload.get("location"))
            outcome = ("challenge" if challenge_present else "expired" if code in _QR_EXPIRED_CODES else
                       "ok" if accepted else "waiting" if code in (70016, 70002, 0, None) else "failed")
            poll_event(outcome=outcome, http=st, mi_code=code, headers=headers,
                       identity_present=identity_present, pass_credential_present=pass_credential_present,
                       challenge_present=challenge_present, location_present=location_present,
                       state_header_present=bool(_raw_set_cookie_headers(headers)))
            if challenge_present:
                self._set_state(flow_id, "error", error="小米账号要求额外安全验证，请按小米官方提示完成验证后重新登录", error_code="QR_CHALLENGE")
                return
            if code == 70016:
                cancel_ev.wait(self._poll_interval_sec)
                continue
            if code == 70002:
                self._set_state(flow_id, "scanned")
                cancel_ev.wait(self._poll_interval_sec)
                continue
            if code in _QR_EXPIRED_CODES:
                self._set_state(flow_id, "expired", error=_format_qr_poll_error(code), error_code="QR_EXPIRED")
                return
            if accepted:
                user_id = str(payload.get("userId") or "")
                c_user_id = str(payload.get("cUserId") or "")
                pass_token = str(payload.get("passToken") or ac.get("passToken") or "")
                if not pass_token or pass_token.upper() == "EXPIRED":
                    self._set_state(flow_id, "error", error="扫码成功但未取得有效 passToken，请重试", error_code="QR_INVALID")
                    return
                # Skip unsigned confirmed["location"]; let the owning adapter exchange serviceToken.
                if cancel_ev.is_set():
                    self._set_state(flow_id, "cancelled")
                    return
                session = {
                    "origin": self._default_origin,
                    "userId": user_id,
                    "cUserId": c_user_id,
                    "deviceId": device_id,
                    "loginMethod": "qr",
                    "accountCookies": {
                        "deviceId": device_id,
                        "userId": user_id,
                        **({"cUserId": c_user_id} if c_user_id else {}),
                        "passToken": pass_token,
                    },
                    "cloudCookies": {},
                }
                self._set_state(flow_id, "scanned", confirming=True)
                try:
                    acct_summary = self._on_completed(session, relogin_account_id)
                except XiaomiAuthError as exc:
                    self._set_state(flow_id, "error", error=str(exc) or "完成登录会话初始化失败", error_code=exc.code)
                    return
                except Exception as exc:
                    self._set_state(flow_id, "error", error=str(exc) or "完成登录会话初始化失败", error_code="QR_LOGIN_FAILED")
                    return
                if cancel_ev.is_set():
                    self._set_state(flow_id, "cancelled")
                    return
                self._set_state(flow_id, "completed", account=acct_summary)
                return
            if code not in (0, None):
                self._set_state(flow_id, "error", error=_format_qr_poll_error(code), error_code="QR_REJECTED")
                return
            cancel_ev.wait(self._poll_interval_sec)

        if cancel_ev.is_set():
            self._set_state(flow_id, "cancelled")
        elif last_http_failure is not None:
            self._set_state(flow_id, "error", error=f"小米扫码状态接口持续异常（HTTP {last_http_failure}），请稍后重试", error_code="QR_UNAVAILABLE")
        else:
            self._set_state(flow_id, "expired", error="等待扫码确认超时，请重新获取二维码", error_code="QR_TIMEOUT")

    def status(self, flow_id: str) -> dict[str, Any]:
        with self._lock:
            item = self._flows.get(flow_id)
            if not item:
                raise XiaomiAuthError("QR_FLOW_NOT_FOUND", "扫码会话不存在或已过期", 404)
            return {
                "flowId": item["flowId"],
                "status": item["status"],
                "error": item["error"],
                "account": item["account"],
            }

    def status_detail(self, flow_id: str) -> dict[str, Any]:
        with self._lock:
            item = self._flows.get(flow_id)
            if not item:
                raise XiaomiAuthError("QR_FLOW_NOT_FOUND", "扫码会话不存在或已过期", 404)
            return {
                "flowId": item["flowId"],
                "status": item["status"],
                "error": item["error"],
                "errorCode": item.get("errorCode"),
                "confirming": bool(item.get("confirming")),
                "account": item["account"],
            }

    def cancel(self, flow_id: str) -> None:
        with self._lock:
            item = self._flows.get(flow_id)
            if item:
                item["cancel"].set()
                item["status"] = "cancelled"
                item["updatedAt"] = time.time()

    def close(self) -> None:
        with self._lock:
            for item in self._flows.values():
                item["cancel"].set()
            self._flows.clear()
