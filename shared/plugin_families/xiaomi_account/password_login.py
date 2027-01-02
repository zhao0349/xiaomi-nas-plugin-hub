"""Xiaomi account password, captcha, and two-factor login flow manager."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import logging
import socket
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable
from typing import Any

from .common import (
    ACCOUNT_BASE,
    MAX_CONCURRENT_FLOWS,
    MAX_QR_IMAGE_BYTES,
    PASSWORD_FLOW_TTL_SEC,
    XiaomiAuthError,
    _IDENTITY_FLAG_SMS,
    _cookie_reference_timestamp,
    _is_account_host,
    _is_expired_set_cookie,
    _millis,
    _raw_set_cookie_headers,
    default_http_request,
    follow_redirects_collecting_cookies,
    format_cookie_header,
    is_allowed_xiaomi_https_url,
    log_login_stage,
    login_mi_code,
    strip_xiaomi_prefix,
)
from .twofa import (
    PasswordTwoFactorMixin,
    _TWOFA_COMPLETED_TTL_SEC,
    _TicketSendRefused,
    _format_identity_error,
    _identity_method_candidates,
)


def _format_password_login_error(res: dict[str, Any]) -> tuple[str, str, int]:
    """Map Xiaomi /pass/serviceLoginAuth2 error codes using official zh-CN copy."""
    code = login_mi_code(res.get("code"))
    if code == 70016:
        return "LOGIN_FAILED", "账号或密码错误，请检查后重试", 401
    if code == 20003:
        return "LOGIN_FAILED", "小米账号不存在，请检查账号拼写", 401
    if code == 70002:
        return "LOGIN_FAILED", "该账号未设置登录密码，请改用扫码登录或先在小米官网设置密码", 401
    if code in (350008, 410081000):
        return "LOGIN_FAILED", "此小米账号已被冻结或封禁，暂时无法登录", 403
    if code in (87001, 70014, 1200212):
        return "LOGIN_FAILED", "图形验证码错误或已过期，请重新登录", 400
    if code in (20024, 10027, 85005, 100001):
        return "LOGIN_FAILED", "登录尝试过于频繁，请稍后再试或改用扫码登录", 429
    if code in (70006, 88205):
        return "LOGIN_FAILED", "邮箱格式错误，请检查后重试", 400
    if code in (70008, 200001, 200004):
        return "LOGIN_FAILED", "手机号格式不正确，请确认填写的号码正确无误", 400
    if code == 70009:
        return "LOGIN_FAILED", "请输入手机号、邮箱或小米 ID", 400
    if code == 66109:
        return "LOGIN_FAILED", "手机号不支持物联卡", 400
    if code == 21301:
        return "LOGIN_FAILED", "登录页面停留时间过长，请重新提交账号密码登录", 401
    if code in (21314, 21317, 21327, 24017):
        return "LOGIN_FAILED", "登录验证信息已过期，请重新登录", 401
    if code == 10009:
        return "LOGIN_FAILED", "小米登录服务繁忙，请稍后再试", 502
    if code == 10012:
        return "LOGIN_FAILED", "登录请求无效，请重新提交登录", 400
    if code in (10017, 20014, 110045011, 66108, 1200258):
        return "LOGIN_FAILED", "登录参数无效，请重新提交登录", 400
    if code in (10001, 550015011, 550025000, 550035000, 5200605):
        return "LOGIN_FAILED", f"小米登录服务暂时异常（code={code}），请稍后再试", 502
    if code == 70084:
        return "LOGIN_FAILED", "小米账号服务提示客户端版本受限，请改用扫码登录", 400
    desc = str(res.get("desc") or "").strip()
    if desc and code is not None:
        return "LOGIN_FAILED", f"登录失败：{desc}（code={code}）", 401
    if desc:
        return "LOGIN_FAILED", f"登录失败：{desc}", 401
    return "LOGIN_FAILED", f"登录失败（code={code}）", 401


class PasswordLoginManager(PasswordTwoFactorMixin):
    """Stateful Xiaomi password + captcha + 2FA login helper."""

    def __init__(
        self,
        *,
        sid: str,
        on_completed: Callable[[dict[str, Any], str | None], dict[str, Any]],
        http_fn: Callable[..., tuple[int, Any, bytes]] = default_http_request,
        allow_url_fn: Callable[[str], bool] = is_allowed_xiaomi_https_url,
        account_base: str = ACCOUNT_BASE,
        logger: logging.Logger | None = None,
        default_origin: str = "",
        service_login_query: str = "",
        require_pass_token: bool = False,
        follow_service_redirects: bool | None = None,
        thread_prefix: str = "xiaomi-2fa",
    ) -> None:
        self._sid = str(sid or "").strip()
        if not self._sid:
            raise ValueError("sid is required")
        self._logger = logger
        self._on_completed = on_completed
        self._http_fn = http_fn
        self._allow_url_fn = allow_url_fn
        self._account_base = account_base.rstrip("/")
        self._default_origin = default_origin
        self._service_login_query = str(service_login_query or "").strip().lstrip("?&").rstrip("&")
        self._require_pass_token = bool(require_pass_token)
        self._follow_service_redirects = (
            bool(default_origin) if follow_service_redirects is None else bool(follow_service_redirects)
        )
        self._thread_prefix = str(thread_prefix or "xiaomi-2fa").strip() or "xiaomi-2fa"
        self._lock = threading.Lock()
        self._flows: dict[str, dict[str, Any]] = {}

    def _service_login_url(self) -> str:
        prefix = f"{self._service_login_query}&" if self._service_login_query else ""
        return f"{self._account_base}/pass/serviceLogin?{prefix}sid={urllib.parse.quote(self._sid, safe='')}&_json=true&_locale=zh_CN"

    @staticmethod
    def _flow_not_found() -> XiaomiAuthError:
        return XiaomiAuthError("LOGIN_FLOW_NOT_FOUND", "登录验证码会话不存在、已过期或已失效，请重新提交账号密码登录", 404)

    def _prune_locked(self) -> None:
        now = time.monotonic()
        for fid, value in list(self._flows.items()):
            if value.get("busy"):
                continue
            ttl = _TWOFA_COMPLETED_TTL_SEC if value.get("phase") == "completed_push" else PASSWORD_FLOW_TTL_SEC
            if now - value["updatedAt"] > ttl:
                push_cancel = value.get("pushCancel")
                if push_cancel is not None:
                    push_cancel.set()
                self._flows.pop(fid, None)

    def cancel(self, flow_id: str) -> None:
        fid = str(flow_id or "").strip()
        if not fid:
            return
        with self._lock:
            flow = self._flows.pop(fid, None)
            if flow is not None:
                push_cancel = flow.get("pushCancel")
                if push_cancel is not None:
                    push_cancel.set()
                if pending := flow.get("pushRequestDone"):
                    pending["done"].set()

    def close(self) -> None:
        with self._lock:
            for flow in self._flows.values():
                push_cancel = flow.get("pushCancel")
                if push_cancel is not None:
                    push_cancel.set()
                if pending := flow.get("pushRequestDone"):
                    pending["done"].set()
            self._flows.clear()

    def _claim_flow(
        self, flow_id: str, phase: str, *, account: str | None = None,
        relogin_account_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._prune_locked()
            flow = self._flows.get(flow_id)
            if (
                flow is None or flow.get("phase") != phase
                or (account is not None and (
                    flow.get("account") != account or flow.get("reloginAccountId") != relogin_account_id
                ))
            ):
                raise self._flow_not_found()
            if flow.get("busy"):
                raise XiaomiAuthError("LOGIN_FLOW_BUSY", "该登录会话正在处理另一请求，请稍候重试", 409)
            flow["busy"] = True
            return flow

    def _new_flow(self, account: str, relogin_account_id: str | None, device_id: str | None) -> dict[str, Any]:
        with self._lock:
            self._prune_locked()
            if len(self._flows) >= MAX_CONCURRENT_FLOWS:
                idle = [(fid, flow) for fid, flow in self._flows.items() if not flow.get("busy")]
                if not idle:
                    raise XiaomiAuthError("LOGIN_TOO_MANY_FLOWS", "正在处理的登录请求过多，请稍候重试", 429)
                oldest_id, _ = min(idle, key=lambda entry: entry[1]["updatedAt"])
                evicted = self._flows.pop(oldest_id)
                evicted_cancel = evicted.get("pushCancel")
                if evicted_cancel is not None:
                    evicted_cancel.set()
            flow_id = uuid.uuid4().hex
            flow: dict[str, Any] = {
                "flowId": flow_id,
                "account": account,
                "deviceId": device_id or f"wb_{uuid.uuid4()}",
                "reloginAccountId": relogin_account_id,
                "phase": "starting",
                "busy": True,
                "updatedAt": time.monotonic(),
            }
            self._flows[flow_id] = flow
            return flow

    def _release_flow(self, flow: dict[str, Any], *, keep: bool) -> None:
        with self._lock:
            flow_id = flow["flowId"]
            if self._flows.get(flow_id) is not flow:
                return
            if keep:
                flow["busy"] = False
            else:
                self._flows.pop(flow_id, None)

    def _require_current_flow(self, flow: dict[str, Any]) -> None:
        with self._lock:
            if self._flows.get(flow["flowId"]) is not flow:
                raise self._flow_not_found()

    def _set_challenge(
        self,
        flow: dict[str, Any],
        phase: str,
        ac: dict[str, str],
        sp: dict[str, Any],
        **fields: Any,
    ) -> None:
        with self._lock:
            if self._flows.get(flow["flowId"]) is not flow:
                raise self._flow_not_found()
            prev_cancel = flow.get("pushCancel")
            if prev_cancel is not None and fields.get("pushCancel") is not prev_cancel:
                prev_cancel.set()
            for key in (
                "captchaUrl",
                "twofaKey",
                "twofaFlag",
                "twofaChannel",
                "twofaOptions",
                "twofaOrder",
                "twofaSent",
                "twofaTrustSelected",
                "pushCancel",
                "pushRequestDone",
                "pushState",
            ):
                flow.pop(key, None)
            flow.update(phase=phase, ac=ac, sp=sp, updatedAt=time.monotonic(), **fields)

    @staticmethod
    def _apply_login_cookies(cookies: dict[str, str], headers: Any) -> None:
        # Apply Set-Cookie in response order, including explicit clears. In
        # particular, do not keep a previous ick after Xiaomi has cleared it.
        reference_ts = _cookie_reference_timestamp(headers)
        for raw in _raw_set_cookie_headers(headers):
            fields = raw.split(";", 1)
            pair = fields[0].strip()
            attrs = fields[1] if len(fields) > 1 else ""
            if "=" not in pair:
                continue
            name, value = (part.strip() for part in pair.split("=", 1))
            if _is_expired_set_cookie(name, value, attrs, now_ts=reference_ts):
                cookies.pop(name, None)
            else:
                cookies[name] = value

    @staticmethod
    def _parse_login_json(body: bytes, error_code: str, message: str) -> dict[str, Any]:
        try:
            obj = json.loads(strip_xiaomi_prefix(body))
        except (ValueError, TypeError, UnicodeError) as exc:
            raise XiaomiAuthError(error_code, message, 502) from exc
        if not isinstance(obj, dict):
            raise XiaomiAuthError(error_code, message, 502)
        return obj

    def _validated_captcha_url(self, raw_url: str) -> str:
        # Only the server-issued account-origin URL is used; never accept an
        # image address from the frontend or forward account cookies cross-origin.
        if not raw_url.strip() or any(ord(ch) < 32 or ch == "\\" for ch in raw_url):
            raise XiaomiAuthError("UNTRUSTED_ENDPOINT", "验证码地址不在受信任的小米账号登录域名内", 502)
        try:
            url = urllib.parse.urljoin(f"{self._account_base}/", raw_url.strip())
            parsed = urllib.parse.urlsplit(url)
            origin = urllib.parse.urlsplit(self._account_base)
            same_origin = (
                parsed.scheme == origin.scheme
                and parsed.hostname == origin.hostname
                and (parsed.port if parsed.port is not None else 443) == (
                    origin.port if origin.port is not None else 443
                )
            )
            allowed = self._allow_url_fn(url)
        except (TypeError, ValueError):
            allowed = False
            same_origin = False
        if not same_origin or not allowed or parsed.username is not None or parsed.password is not None:
            raise XiaomiAuthError("UNTRUSTED_ENDPOINT", "验证码地址不在受信任的小米账号登录域名内", 502)
        return url

    def _load_captcha(self, cap_url: str, ac: dict[str, str]) -> str:
        cap_url = self._validated_captcha_url(cap_url)
        try:
            st, headers, body = self._http_fn(
                cap_url,
                headers={
                    "Cookie": format_cookie_header(ac),
                    "Cache-Control": "no-cache, no-store, max-age=0",
                    "Pragma": "no-cache",
                },
                timeout=10.0,
            )
        except (OSError, urllib.error.URLError, TimeoutError, http.client.HTTPException) as exc:
            if self._logger is not None:
                log_login_stage(self._logger, mode="password", stage="captcha_image",
                                image_present=False, outcome="failed", err_code="LOGIN_CAPTCHA_FETCH_FAILED")
            raise XiaomiAuthError("LOGIN_CAPTCHA_FETCH_FAILED", "获取图形验证码失败，请重新登录", 502) from exc
        had_ick = bool(ac.get("ick"))
        self._apply_login_cookies(ac, headers)
        if had_ick and not ac.get("ick"):
            # A server response explicitly cleared the challenge binding. Even a
            # picture in that response cannot safely reuse the old binding.
            raise XiaomiAuthError("LOGIN_CAPTCHA_FETCH_FAILED", "图形验证码会话已失效，请重新登录", 502)
        if st != 200 or not isinstance(body, bytes) or not body or len(body) > MAX_QR_IMAGE_BYTES:
            if self._logger is not None:
                log_login_stage(self._logger, mode="password", stage="captcha_image", http=st,
                                headers=headers, image_present=False, outcome="failed",
                                err_code="LOGIN_CAPTCHA_FETCH_FAILED")
            raise XiaomiAuthError("LOGIN_CAPTCHA_FETCH_FAILED", "未取得有效图形验证码，请重新登录", 502)
        if body.startswith(b"\x89PNG\r\n\x1a\n"):
            mime = "image/png"
        elif body.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        elif body.startswith((b"GIF87a", b"GIF89a")):
            mime = "image/gif"
        else:
            if self._logger is not None:
                log_login_stage(self._logger, mode="password", stage="captcha_image", http=st,
                                headers=headers, image_present=False, outcome="failed",
                                err_code="LOGIN_CAPTCHA_FETCH_FAILED")
            raise XiaomiAuthError("LOGIN_CAPTCHA_FETCH_FAILED", "小米登录服务未返回验证码图片，请重新登录", 502)
        if self._logger is not None:
            log_login_stage(self._logger, mode="password", stage="captcha_image", http=st,
                            headers=headers, image_present=True, outcome="ok")
        return f"data:{mime};base64,{base64.b64encode(body).decode('ascii')}"

    def refresh_captcha(self, flow_id: str) -> dict[str, Any]:
        """Request a new image from Xiaomi; the user must still solve it manually."""
        flow = self._claim_flow(str(flow_id or "").strip(), "captcha")
        keep = False
        try:
            ac = dict(flow["ac"])
            cap_url = str(flow["captchaUrl"])
            image = self._load_captcha(cap_url, ac)
            self._set_challenge(flow, "captcha", ac, dict(flow["sp"]), captchaUrl=cap_url)
            keep = True
            if self._logger is not None:
                log_login_stage(self._logger, mode="password", stage="captcha_refresh",
                                image_present=True, reused_flow=True, outcome="ok")
            return {"flowId": flow["flowId"], "captchaDataUrl": image}
        except XiaomiAuthError as exc:
            if self._logger is not None:
                log_login_stage(self._logger, mode="password", stage="captcha_refresh",
                                reused_flow=True, outcome="failed", err_code=exc.code)
            reason = exc.__cause__
            if isinstance(reason, urllib.error.URLError):
                reason = reason.reason
            if exc.code == "LOGIN_CAPTCHA_FETCH_FAILED" and isinstance(reason, (socket.gaierror, ConnectionRefusedError)):
                # No connection was established. Xiaomi could not have rotated
                # this challenge; allow another explicit image refresh.
                keep = True
                raise XiaomiAuthError("LOGIN_CAPTCHA_FETCH_FAILED", "暂时无法连接小米登录服务，请再次刷新验证码", 502) from exc
            # A response may already have changed the challenge cookie even if
            # the image could not be delivered (e.g. a timeout while reading).
            # Do not expose a stale challenge when the outcome is unknown.
            if exc.__cause__ is not None and exc.code == "LOGIN_CAPTCHA_FETCH_FAILED":
                raise XiaomiAuthError("LOGIN_FLOW_NOT_FOUND", "无法确认验证码刷新结果，请重新提交账号密码登录", 404) from exc
            raise self._flow_not_found() from exc
        finally:
            self._release_flow(flow, keep=keep)

    def start(
        self,
        account: str,
        password: str,
        *,
        captcha_code: str = "",
        flow_id: str | None = None,
        relogin_account_id: str | None = None,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        user = str(account or "").strip()
        pw = str(password or "")
        flow_id = str(flow_id or "").strip()
        if not user or not pw:
            raise XiaomiAuthError("LOGIN_INVALID_INPUT", "请输入小米账号和密码", 400)
        if flow_id:
            flow = self._claim_flow(
                flow_id, "captcha", account=user, relogin_account_id=relogin_account_id
            )
            if not captcha_code.strip():
                self._release_flow(flow, keep=True)
                raise XiaomiAuthError("LOGIN_INVALID_CODE", "请输入图形验证码", 400)
        else:
            if captcha_code.strip():
                raise self._flow_not_found()
            flow = self._new_flow(user, relogin_account_id, device_id)
        keep = False
        try:
            result = self._start_attempt(user, pw, captcha_code, flow)
            keep = result.get("status") in ("captcha_required", "twofa_required")
            return result
        except (OSError, http.client.HTTPException) as exc:
            raise XiaomiAuthError("NETWORK_ERROR", "连接小米登录服务失败，请重试", 502) from exc
        finally:
            self._release_flow(flow, keep=keep)

    def _start_attempt(
        self, user: str, pw: str, captcha_code: str, flow: dict[str, Any]
    ) -> dict[str, Any]:
        dev_id = str(flow["deviceId"])
        relogin_id = flow.get("reloginAccountId")
        cur_flow_id = str(flow["flowId"])
        if flow["phase"] == "captcha":
            ac = dict(flow["ac"])
            sp = dict(flow["sp"])
        else:
            ac = {"deviceId": dev_id, "sdkVersion": "4.2.29"}
            try:
                st, h, b = self._http_fn(
                    self._service_login_url(),
                    headers={"Cookie": format_cookie_header(ac)},
                    timeout=20.0,
                )
            except (OSError, urllib.error.URLError, TimeoutError) as exc:
                raise XiaomiAuthError("NETWORK_ERROR", f"连接小米登录服务失败：{type(exc).__name__}", 502) from exc
            self._apply_login_cookies(ac, h)
            sp = self._parse_login_json(b, "LOGIN_INIT_FAILED", "初始化密码登录参数失败")
            params_present = bool(sp.get("_sign") and "callback" in sp and "qs" in sp)
            if self._logger is not None:
                log_login_stage(self._logger, mode="password", stage="init", http=st,
                                mi_code=sp.get("code"), headers=h, params_present=params_present,
                                outcome="ok" if st == 200 and params_present else "failed")
            if st != 200 or not params_present:
                raise XiaomiAuthError("LOGIN_INIT_FAILED", "初始化密码登录参数失败", 502)

        pw_hash = hashlib.md5(pw.encode("utf-8")).hexdigest().upper()
        form: dict[str, str] = {
            "_json": "true",
            "sid": str(sp.get("sid") or self._sid),
            "callback": str(sp["callback"]),
            "_sign": str(sp["_sign"]),
            "qs": str(sp["qs"]),
            "user": user,
            "hash": pw_hash,
        }
        if captcha_code.strip():
            form["captCode"] = captcha_code.strip()

        try:
            st2, h2, b2 = self._http_fn(
                f"{self._account_base}/pass/serviceLoginAuth2",
                method="POST",
                headers={
                    "Cookie": format_cookie_header(ac),
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                },
                data=urllib.parse.urlencode(form).encode("utf-8"),
                timeout=20.0,
            )
        except (OSError, urllib.error.URLError, TimeoutError) as exc:
            raise XiaomiAuthError("NETWORK_ERROR", f"提交登录请求失败：{type(exc).__name__}", 502) from exc

        self._apply_login_cookies(ac, h2)
        res = self._parse_login_json(b2, "LOGIN_RESPONSE_INVALID", "小米登录服务返回无效响应")
        if self._logger is not None:
            challenge = bool(res.get("captchaUrl") or res.get("notificationUrl"))
            log_login_stage(self._logger, mode="password", stage="submit", http=st2,
                            mi_code=res.get("code"), headers=h2,
                            captcha_present=bool(captcha_code.strip()), challenge_present=challenge,
                            identity_present=bool(res.get("userId")),
                            pass_credential_present=bool(res.get("passToken")),
                            location_present=bool(res.get("location")),
                            outcome="challenge" if st2 == 200 and challenge else (
                                "ok" if st2 == 200 and res.get("code") == 0 else "failed"))
        if st2 != 200:
            raise XiaomiAuthError("LOGIN_RESPONSE_INVALID", "小米密码登录请求未正常完成，请重试", 502)

        if res.get("captchaUrl"):
            cap_url = self._validated_captcha_url(str(res["captchaUrl"]))
            cap_data_url = self._load_captcha(cap_url, ac)
            self._set_challenge(flow, "captcha", ac, sp, captchaUrl=cap_url)
            return {
                "status": "captcha_required",
                "flowId": cur_flow_id,
                "captchaDataUrl": cap_data_url,
            }

        if res.get("notificationUrl"):
            notification_url = self._resolve_allowed_xiaomi_url(
                str(res["notificationUrl"]),
                "二次验证地址不在小米官方域名白名单内",
            )
            parsed = urllib.parse.urlsplit(notification_url)
            id_list_url = parsed._replace(
                path=parsed.path.replace("/fe/service/identity/authStart", "/identity/list")
            ).geturl()
            log_login_stage(self._logger, mode="password", stage="identity_list", outcome="started")
            stl, hl, bl = self._http_fn(id_list_url, headers={"Cookie": format_cookie_header(ac)}, timeout=20.0)
            self._apply_login_cookies(ac, hl)
            jl = self._parse_identity_json(bl, stage="identity_list", status=stl, headers=hl)
            list_code = login_mi_code(jl.get("code"))
            # Xiaomi /identity/list returns code=0 when already satisfied (follow location)
            # and code=2 when additional verification factors are required.
            list_ok = stl == 200 and ("code" not in jl or list_code in (0, 2))
            direct_location = list_ok and list_code == 0 and bool(jl.get("location"))
            candidates, identity_facts = _identity_method_candidates(jl)
            if direct_location:
                reason_code = login_mi_code(jl.get("reason"))
                if reason_code == 2:
                    log_login_stage(
                        self._logger,
                        mode="password",
                        stage="identity_list",
                        http=stl,
                        mi_code=jl.get("code"),
                        headers=hl,
                        location_present=True,
                        outcome="failed",
                        err_code="LOGIN_2FA_UNSUPPORTED",
                        identity_selected=None,
                        **identity_facts,
                    )
                    raise XiaomiAuthError("LOGIN_2FA_UNSUPPORTED", "小米账号要求额外网页校验，请改用扫码登录", 400)
                log_login_stage(
                    self._logger,
                    mode="password",
                    stage="identity_list",
                    http=stl,
                    mi_code=jl.get("code"),
                    headers=hl,
                    location_present=True,
                    outcome="ok",
                    identity_selected=None,
                    **identity_facts,
                )
                self._require_current_flow(flow)
                return self._complete_verified_2fa(flow, ac, jl)

            primary_flag = candidates[0] if (list_ok and candidates) else None
            err_code = (
                "LOGIN_RESPONSE_INVALID"
                if not list_ok
                else ("LOGIN_2FA_UNSUPPORTED" if primary_flag is None else None)
            )
            log_login_stage(
                self._logger,
                mode="password",
                stage="identity_list",
                http=stl,
                mi_code=jl.get("code"),
                headers=hl,
                outcome="ok" if err_code is None else "failed",
                err_code=err_code,
                identity_selected=primary_flag,
                **identity_facts,
            )
            if not list_ok:
                raise XiaomiAuthError(*_format_identity_error(list_code, stage="list", values=jl.get("values")))
            return self._prepare_twofa_challenge(
                flow, ac, sp, candidates, jl, auto_send_single=True
            )

        if res.get("code") != 0:
            err_code, err_msg, err_status = _format_password_login_error(res)
            raise XiaomiAuthError(err_code, err_msg, err_status)

        self._require_current_flow(flow)
        return self._finish_login(res, ac, {}, dev_id, relogin_id)

    def _prepare_twofa_challenge(
        self,
        flow: dict[str, Any],
        ac: dict[str, str],
        sp: dict[str, Any],
        candidates: list[int],
        payload: dict[str, Any],
        *,
        auto_send_single: bool,
        publish_push: bool = False,
    ) -> dict[str, Any]:
        if not candidates:
            raise XiaomiAuthError(
                "LOGIN_2FA_UNSUPPORTED",
                "当前小米身份验证要求无法使用已支持的小米设备、手机短信或邮箱验证完成，请改用扫码登录",
                400,
            )

        prepared_list: list[dict[str, Any]] = []
        first_preflight_err: XiaomiAuthError | None = None
        for cand_flag in candidates:
            self._require_current_flow(flow)
            try:
                prepared_list.append(self._preflight_identity_flag(ac, cand_flag))
            except XiaomiAuthError as exc:
                if len(candidates) == 1:
                    raise
                if first_preflight_err is None:
                    first_preflight_err = exc
        if not prepared_list:
            assert first_preflight_err is not None
            raise first_preflight_err

        active = prepared_list[0]
        trust_selected = payload.get("trustCheckBoxSelected", flow.get("twofaTrustSelected", True))
        challenge = self._twofa_payload(flow["flowId"], active, prepared_list, challenge_sent=False)
        push_state: dict[str, Any] = {"status": "idle", "error": None, "account": None}
        if publish_push:
            push_state.update(status="twofa_required", challenge=challenge)
        self._set_challenge(
            flow,
            "twofa",
            ac,
            sp,
            twofaKey=active["key"],
            twofaFlag=active["flag"],
            twofaChannel=active["channel"],
            twofaOptions={opt["channel"]: opt for opt in prepared_list},
            twofaOrder=[opt["channel"] for opt in prepared_list],
            twofaSent=False,
            twofaTrustSelected=trust_selected is True or trust_selected == "true",
            pushCancel=None,
            pushState=push_state,
        )
        # A chained challenge never replays a previous ticket or sends a new
        # challenge before the user explicitly selects its new method.
        if auto_send_single and len(prepared_list) == 1:
            self._activate_twofa_channel(flow, ac, active)
            with self._lock:
                if self._flows.get(flow["flowId"]) is not flow:
                    raise self._flow_not_found()
                flow["ac"] = ac
                flow["twofaSent"] = True
            return self._twofa_payload(flow["flowId"], active, prepared_list, challenge_sent=True)
        return challenge

    def select_2fa_channel(self, flow_id: str, channel: str) -> dict[str, Any]:
        fid = str(flow_id or "").strip()
        target = str(channel or "").strip()
        flow = self._claim_flow(fid, "twofa")
        keep = True
        try:
            options = dict(flow.get("twofaOptions") or {})
            order = list(flow.get("twofaOrder") or [])
            if target not in options:
                raise XiaomiAuthError("LOGIN_INVALID_INPUT", "所选二次验证方式不可用", 400)
            active = options[target]
            self._await_inflight_push(flow)
            with self._lock:
                if self._flows.get(fid) is not flow:
                    raise self._flow_not_found()
                ac = dict(flow["ac"])
                prev_cancel = flow.get("pushCancel")
                if prev_cancel is not None:
                    prev_cancel.set()
                previous_channel = flow.get("twofaChannel")
                previous = (options.get(previous_channel) if previous_channel in ("phone", "email")
                            and flow.get("twofaSent") is True else None)
                flow["twofaKey"] = active["key"]
                flow["twofaFlag"] = active["flag"]
                flow["twofaChannel"] = active["channel"]
                flow["twofaSent"] = previous is active
                # Even a same-channel push restart cancels the previous worker.
                flow["pushCancel"] = None
                flow.pop("pushRequestDone", None)
                flow["pushState"] = {"status": "idle", "error": None, "account": None}
            send_error = ""
            try:
                self._activate_twofa_channel(flow, ac, active)
            except (XiaomiAuthError, OSError, http.client.HTTPException) as exc:
                retryable = isinstance(exc, (_TicketSendRefused, OSError, http.client.HTTPException))
                if previous is None or not retryable:
                    with self._lock:
                        if self._flows.get(fid) is flow:
                            flow["ac"] = ac
                            flow["twofaSent"] = False
                    raise
                # No new ticket has been confirmed. Restore only the
                # previously-current, acknowledged phone/email challenge.
                # Never resurrect a method after a successful switch or reuse
                # an already consumed code from an earlier factor.
                active = previous
                send_error = (exc.message if isinstance(exc, _TicketSendRefused)
                              else "本次发送结果未知，请勿连续重发")
                send_error += "。可尝试输入此前收到的验证码；是否仍有效以小米校验为准"
            with self._lock:
                if self._flows.get(fid) is not flow:
                    raise self._flow_not_found()
                flow["ac"] = ac
                flow["twofaKey"] = active["key"]
                flow["twofaFlag"] = active["flag"]
                flow["twofaChannel"] = active["channel"]
                flow["twofaSent"] = True
                flow["updatedAt"] = time.monotonic()
            prepared_list = [options[ch] for ch in order if ch in options]
            return self._twofa_payload(fid, active, prepared_list, challenge_sent=True, send_error=send_error)
        except XiaomiAuthError as exc:
            keep = exc.code in ("LOGIN_2FA_SEND_FAILED", "LOGIN_INVALID_INPUT", "LOGIN_FLOW_BUSY")
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise XiaomiAuthError("NETWORK_ERROR", "与小米验证服务通信失败，请重试", 502) from exc
        finally:
            self._release_flow(flow, keep=keep)

    def twofa_status(self, flow_id: str) -> dict[str, Any]:
        fid = str(flow_id or "").strip()
        with self._lock:
            self._prune_locked()
            flow = self._flows.get(fid)
            if flow is None or flow.get("phase") not in ("twofa", "completed_push"):
                raise self._flow_not_found()
            ps = dict(flow.get("pushState") or {"status": "idle", "error": None, "account": None})
            channel = flow.get("twofaChannel")
        result = {
            "flowId": fid,
            "channel": channel,
            "status": ps.get("status") or "idle",
            "error": ps.get("error"),
            "account": ps.get("account"),
        }
        if ps.get("status") == "twofa_required":
            result["challenge"] = ps["challenge"]
        if ps.get("terminal"):
            result["terminal"] = True
        return result

    def verify_2fa(self, flow_id: str, code: str) -> dict[str, Any]:
        ticket = str(code or "").strip()
        flow_id = str(flow_id or "").strip()
        if not ticket:
            raise XiaomiAuthError("LOGIN_INVALID_CODE", "请输入二次验证码", 400)
        flow = self._claim_flow(flow_id, "twofa")
        keep = False
        try:
            result = self._verify_2fa_attempt(flow_id, ticket, flow)
            keep = result.get("status") == "twofa_required"
            return result
        except XiaomiAuthError as exc:
            keep = exc.code in ("LOGIN_2FA_WRONG", "LOGIN_INVALID_CODE", "LOGIN_INVALID_INPUT")
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise XiaomiAuthError("NETWORK_ERROR", "与小米验证服务通信失败，无法确认验证码是否已使用，请重新登录", 502) from exc
        finally:
            self._release_flow(flow, keep=keep)

    def _complete_verified_2fa(
        self,
        flow: dict[str, Any],
        ac: dict[str, str],
        jv: dict[str, Any],
    ) -> dict[str, Any]:
        cc: dict[str, str] = {}
        if jv.get("location"):
            redirect_status, final_url, _ = follow_redirects_collecting_cookies(
                str(jv["location"]),
                account_cookies=ac,
                cloud_cookies=cc,
                http_fn=self._http_fn,
                allow_url_fn=self._allow_url_fn,
                stop_before_non_account=not self._follow_service_redirects,
            )
            # Cookies collected on an intermediate hop do not establish
            # authentication if the final response denies or fails the
            # login. If account.xiaomi.com already issued a fresh
            # passToken and only a downstream cloud host hop failed,
            # discard unconfirmed cloud cookies and let _finalize_login
            # cold-mint and verify serviceToken via silent_renew().
            if not 200 <= redirect_status < 300:
                has_account_pass = bool(
                    ac.get("userId")
                    and ac.get("passToken")
                    and str(ac.get("passToken")).upper() != "EXPIRED"
                )
                final_host = urllib.parse.urlsplit(final_url).hostname or ""
                stopped_at_service_redirect = (
                    not self._follow_service_redirects
                    and not _is_account_host(final_host)
                    and (redirect_status == 0 or 300 <= redirect_status < 400)
                )
                if (has_account_pass and not _is_account_host(final_host)) or stopped_at_service_redirect:
                    cc.clear()
                else:
                    if redirect_status in (401, 403):
                        error = self._flow_not_found()
                    else:
                        error = XiaomiAuthError("LOGIN_RESPONSE_INVALID", "小米二次验证登录跳转未完成，请重新登录", 502)
                    if self._logger is not None:
                        log_login_stage(
                            self._logger,
                            mode="password",
                            stage="identity_verify",
                            http=redirect_status,
                            location_present=True,
                            pass_credential_present=has_account_pass,
                            cloud_credential_present=bool(cc.get("serviceToken")),
                            outcome="failed",
                            err_code=error.code,
                            identity_selected=flow.get("twofaFlag"),
                        )
                    raise error

        res: dict[str, Any] = {}
        has_pass_token = bool(ac.get("passToken") and str(ac.get("passToken")).upper() != "EXPIRED")
        if not has_pass_token and (self._require_pass_token or not cc.get("serviceToken")):
            strenew, hr, br = self._http_fn(
                self._service_login_url(),
                headers={"Cookie": format_cookie_header(ac)},
                timeout=20.0,
            )
            self._apply_login_cookies(ac, hr)
            res = self._parse_login_json(br, "LOGIN_RESPONSE_INVALID", "小米登录服务返回无效响应")
            if strenew != 200:
                raise XiaomiAuthError("LOGIN_RESPONSE_INVALID", "小米登录服务未正常完成，请重试", 502)

        self._require_current_flow(flow)
        return self._finish_login(res, ac, cc, str(flow["deviceId"]), flow.get("reloginAccountId"))

    def _verify_2fa_attempt(
        self, flow_id: str, ticket: str, flow: dict[str, Any]
    ) -> dict[str, Any]:
        ac = dict(flow["ac"])
        key = str(flow["twofaKey"])
        flag = int(flow["twofaFlag"])
        active_channel = str(flow.get("twofaChannel") or ("phone" if flag == _IDENTITY_FLAG_SMS else "email"))
        if active_channel == "device_push":
            raise XiaomiAuthError("LOGIN_INVALID_INPUT", "请在其他小米设备上点击允许登录，或切换到其他验证方式", 400)
        if not flow.get("twofaSent"):
            raise XiaomiAuthError("LOGIN_INVALID_INPUT", "请先选择验证方式并发送验证码", 400)

        if active_channel == "device_code":
            ver_url = f"{self._account_base}/identity/auth/deviceAuth?_dc={_millis()}"
            raw_dev_type = str(
                ((flow.get("twofaOptions") or {}).get("device_code") or {}).get("rawDeviceType") or ""
            ).strip()
            form_data: dict[str, str] = {"_flag": str(flag), "ticket": ticket, "_json": "true"}
            if raw_dev_type:
                form_data["type"] = raw_dev_type
        else:
            ver_url = f"{self._account_base}/identity/auth/verify{key}?_dc={_millis()}"
            form_data = {
                "_flag": str(flag), "ticket": ticket,
                "trust": "true" if flow.get("twofaTrustSelected", True) else "false",
                "_json": "true",
            }

        stv, hv, bv = self._http_fn(
            ver_url,
            method="POST",
            headers={
                "Cookie": format_cookie_header(ac),
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            },
            data=urllib.parse.urlencode(form_data).encode("utf-8"),
            timeout=20.0,
        )
        self._apply_login_cookies(ac, hv)
        if stv != 200:
            if stv in (401, 403):
                error = self._flow_not_found()
            else:
                error = XiaomiAuthError("LOGIN_RESPONSE_INVALID", "小米二次验证请求未正常完成，请重新登录", 502)
            if self._logger is not None:
                log_login_stage(
                    self._logger,
                    mode="password",
                    stage="identity_verify",
                    http=stv,
                    headers=hv,
                    outcome="failed",
                    err_code=error.code,
                    identity_selected=flag,
                )
            raise error
        jv = self._parse_identity_json(bv, stage="identity_verify", status=stv, headers=hv, selected=flag)
        ver_code = login_mi_code(jv.get("code"))
        if self._logger is not None:
            log_login_stage(
                self._logger,
                mode="password",
                stage="identity_verify",
                http=stv,
                mi_code=jv.get("code"),
                headers=hv,
                location_present=bool(jv.get("location")),
                outcome="challenge" if ver_code == 2 else ("ok" if ver_code == 0 else "failed"),
                identity_selected=flag,
            )
        if ver_code == 2:
            candidates, _ = _identity_method_candidates(jv)
            try:
                return self._prepare_twofa_challenge(
                    flow, ac, dict(flow["sp"]), candidates, jv, auto_send_single=False
                )
            except XiaomiAuthError:
                # Never retain the already consumed previous challenge, even
                # for an error normally eligible for an in-place ticket retry.
                self._release_flow(flow, keep=False)
                raise
        if ver_code != 0:
            with self._lock:
                if self._flows.get(flow_id) is flow:
                    flow["ac"] = ac
            err_code, err_msg, err_status = _format_identity_error(
                ver_code, stage="verify", channel=active_channel, values=jv.get("values")
            )
            raise XiaomiAuthError(err_code, err_msg, err_status)

        return self._complete_verified_2fa(flow, ac, jv)

    def _finish_login(
        self,
        res: dict[str, Any],
        ac: dict[str, str],
        cc: dict[str, str],
        device_id: str,
        relogin_account_id: str | None,
    ) -> dict[str, Any]:
        user_id = str(res.get("userId") or ac.get("userId") or cc.get("userId") or "")
        c_user_id = str(res.get("cUserId") or ac.get("cUserId") or cc.get("cUserId") or "")
        pass_token = str(res.get("passToken") or ac.get("passToken") or "")
        if pass_token.upper() == "EXPIRED":
            pass_token = ""
        if not user_id or (not pass_token if self._require_pass_token else (not pass_token and not cc.get("serviceToken"))):
            raise XiaomiAuthError("LOGIN_INCOMPLETE", "登录未返回有效凭据，请重试", 502)
        clean_ac: dict[str, str] = {"deviceId": device_id, "userId": user_id}
        if c_user_id:
            clean_ac["cUserId"] = c_user_id
        if pass_token:
            clean_ac["passToken"] = pass_token
        session = {
            "origin": self._default_origin,
            "userId": user_id,
            "cUserId": c_user_id,
            "deviceId": device_id,
            "loginMethod": "password",
            "accountCookies": clean_ac,
            "cloudCookies": cc,
        }
        acct_summary = self._on_completed(session, relogin_account_id)
        return {"status": "completed", "account": acct_summary}
