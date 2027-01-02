"""Xiaomi account two-factor identity verification and push polling helpers."""

from __future__ import annotations

import http.client
import json
import math
import re
import threading
import time
import urllib.parse
from functools import partial
from typing import Any

from .common import (
    XiaomiAuthError,
    _IDENTITY_FLAG_EMAIL,
    _IDENTITY_FLAG_SMS,
    _IDENTITY_FLAG_TRUST_DEVICE,
    _IDENTITY_MAX_OPTIONS,
    _IDENTITY_PREFERENCE_ORDER,
    _IDENTITY_SUPPORTED_FLAGS,
    _identity_factor_id,
    _millis,
    _resolve_login_url,
    format_cookie_header,
    log_login_stage,
    log_poll_changes,
    login_mi_code,
    strip_xiaomi_prefix,
)

_TWOFA_PUSH_TTL_SEC = 300.0
_TWOFA_PUSH_SWITCH_WAIT_SEC = 20.0
_TWOFA_COMPLETED_TTL_SEC = 120.0


def _identity_method_candidates(payload: dict[str, Any]) -> tuple[list[int], dict[str, Any]]:
    raw_flag = payload.get("flag")
    flag = _identity_factor_id(raw_flag)
    malformed = raw_flag is not None and flag is None
    raw_options = payload.get("options")
    options: set[int] = set()
    if raw_options is not None:
        if not isinstance(raw_options, list) or len(raw_options) > _IDENTITY_MAX_OPTIONS:
            malformed = True
        else:
            for value in raw_options:
                factor = _identity_factor_id(value)
                if factor is None:
                    malformed = True
                else:
                    options.add(factor)

    advertised = options | ({flag} if flag is not None else set())
    hide_sms = bool(payload.get("showFastUpdateEmailLink"))
    candidates: list[int] = []
    if not malformed:
        if flag in _IDENTITY_SUPPORTED_FLAGS and not (hide_sms and flag == _IDENTITY_FLAG_SMS):
            candidates.append(flag)
        for factor in _IDENTITY_PREFERENCE_ORDER:
            if hide_sms and factor == _IDENTITY_FLAG_SMS:
                continue
            if factor in options and factor not in candidates:
                candidates.append(factor)
    facts = {
        "identity_flag": flag,
        "identity_options": sorted(options),
        "identity_known_count": len(advertised & _IDENTITY_SUPPORTED_FLAGS),
        "identity_unknown_count": len(advertised - _IDENTITY_SUPPORTED_FLAGS),
        "identity_malformed": malformed,
    }
    return candidates, facts


def _extract_wait_seconds(values: Any) -> int | None:
    if not isinstance(values, dict):
        return None
    raw = values.get("wt")
    wt = login_mi_code(raw)
    if wt is not None and 0 < wt <= 86400:
        return wt
    return None


def _format_identity_error(
    code: int | None,
    *,
    stage: str,
    channel: str = "",
    values: Any = None,
) -> tuple[str, str, int]:
    """Map Xiaomi /identity/* error codes using official zh-CN copy."""
    if code in (20024, 1006):
        wt = _extract_wait_seconds(values)
        wait_hint = f"（约 {wt} 秒后可重试）" if wt else ""
        if stage == "send":
            return (
                "LOGIN_2FA_SEND_FAILED",
                f"验证码发送过于频繁，请稍后再试{wait_hint}（可切换其他验证方式或改用扫码登录，code={code}）",
                429,
            )
        return "LOGIN_RESPONSE_INVALID", f"操作过于频繁，请稍后再试{wait_hint}（code={code}）", 429
    if code == 70022:
        target = "邮件" if channel == "email" else "短信"
        err_code = "LOGIN_2FA_SEND_FAILED" if stage == "send" else "LOGIN_RESPONSE_INVALID"
        return (
            err_code,
            f"今天发送验证{target}的次数已达上限，请换用其他验证方式或改用扫码登录（code=70022）",
            429,
        )
    if code in (1200210, 20332):
        err_code = "LOGIN_2FA_SEND_FAILED" if stage == "send" else "LOGIN_RESPONSE_INVALID"
        return (
            err_code,
            f"发送验证信息次数已达今日上限，请次日再试或改用扫码登录（code={code}）",
            429,
        )
    if code == 10023:
        err_code = (
            "LOGIN_2FA_WRONG"
            if stage == "verify"
            else ("LOGIN_2FA_SEND_FAILED" if stage == "send" else "LOGIN_RESPONSE_INVALID")
        )
        return (
            err_code,
            "错误次数过多，为保护账号安全，请换用其他验证方式或一天后再试（code=10023）",
            429,
        )
    if stage == "verify" and code in (70014, 70016, 70001, 100005, 100006):
        return "LOGIN_2FA_WRONG", f"二次验证码错误或已过期，请核对后重试（code={code}）", 400
    if stage == "verify" and code == 70012:
        return "LOGIN_INVALID_CODE", "请输入二次验证码", 400
    if code in (87001, 20031):
        err_code = "LOGIN_2FA_SEND_FAILED" if stage == "send" else "LOGIN_RESPONSE_INVALID"
        return (
            err_code,
            f"小米身份验证要求额外人机校验（code={code}），请切换其他验证方式或改用扫码登录",
            400,
        )
    if code in (21307, 1007, 24017, 21317):
        return "LOGIN_FLOW_NOT_FOUND", f"验证会话或链接已过期，请重新提交账号密码登录（code={code}）", 404
    if code == 24018:
        return "LOGIN_FAILED", "验证失败，请确认登录的账号一致后重试（code=24018）", 400
    if code == 21301:
        return "LOGIN_RESPONSE_INVALID", "身份认证失败，请重新登录（code=21301）", 502
    if code == 21305:
        return "LOGIN_RESPONSE_INVALID", "身份验证缺少必要参数，请重新登录（code=21305）", 502
    if code in (10025, 10008, 10017):
        return "LOGIN_RESPONSE_INVALID", f"身份验证参数异常，请重新登录（code={code}）", 502
    if code == 10012:
        return "LOGIN_RESPONSE_INVALID", "身份验证请求无效，请重新登录（code=10012）", 502
    if code in (10001, 10003, 10011, 550025000):
        return "LOGIN_RESPONSE_INVALID", f"小米身份验证服务暂时异常（code={code}），请稍后重试", 502
    if code == 90003:
        return "LOGIN_RESPONSE_INVALID", "验证未通过，请稍后再试或切换其他验证方式（code=90003）", 400
    detail = f"（code={code}）" if code is not None else ""
    if stage == "send":
        return "LOGIN_2FA_SEND_FAILED", f"小米未确认已发送二次验证码{detail}，可切换其他验证方式或改用扫码登录", 502
    if stage == "verify":
        return "LOGIN_2FA_WRONG", f"二次验证码错误或已过期{detail}", 400
    if stage == "preflight":
        return "LOGIN_RESPONSE_INVALID", f"小米未完成此验证方式的准备{detail}，请重试或改用扫码登录", 502
    return "LOGIN_RESPONSE_INVALID", f"小米身份验证请求未正常完成{detail}，请重试", 502


class _TicketSendRefused(XiaomiAuthError):
    """A known sending restriction, not evidence of a consumed prior ticket."""



class PasswordTwoFactorMixin:
    """Identity verification channel preflight, activation, and device-push polling."""

    @staticmethod
    def _parse_jsonp_or_json(body: bytes) -> dict[str, Any] | None:
        text = strip_xiaomi_prefix(body)
        if not text:
            return None
        try:
            obj = json.loads(text)
            return obj if isinstance(obj, dict) else None
        except (ValueError, TypeError):
            pass
        # The official IVPush page registers this exact callback on window.
        match = re.fullmatch(r"\s*miAccFactorPushHandler\s*\(\s*(\{.*\})\s*\)\s*;?\s*", text, re.S)
        if not match:
            return None
        try:
            obj = json.loads(match.group(1))
        except (ValueError, TypeError):
            return None
        return obj if isinstance(obj, dict) else None

    def _parse_identity_json(
        self,
        body: bytes,
        *,
        stage: str,
        status: int,
        headers: Any,
        selected: int | None = None,
    ) -> dict[str, Any]:
        try:
            return self._parse_login_json(body, "LOGIN_RESPONSE_INVALID", "小米身份验证服务返回无效响应")
        except XiaomiAuthError as exc:
            log_login_stage(
                self._logger,
                mode="password",
                stage=stage,
                http=status,
                headers=headers,
                outcome="failed",
                err_code=exc.code,
                identity_selected=selected,
            )
            raise

    def _resolve_allowed_xiaomi_url(self, raw_url: str, err_msg: str) -> str:
        # These identity endpoints receive the account session cookie jar,
        # not the cloud-service jar. Use the same account-service boundary
        # as follow_redirects_collecting_cookies; captcha remains same-origin.
        return _resolve_login_url(
            raw_url, self._account_base, self._allow_url_fn, err_msg,
            account_service_only=True,
        )

    def _extract_device_names(self, payload: dict[str, Any]) -> list[str]:
        names: list[str] = []
        raw_devices = payload.get("devices")
        if isinstance(raw_devices, list):
            for item in raw_devices:
                if isinstance(item, str) and item.strip():
                    names.append(item.strip())
                elif isinstance(item, dict):
                    label = str(item.get("deviceName") or item.get("modelName") or item.get("name") or "").strip()
                    if label:
                        names.append(label)
                if len(names) >= 5:
                    return names
        if not names:
            raw_info = payload.get("deviceInfo")
            if isinstance(raw_info, list):
                for item in raw_info:
                    if isinstance(item, dict):
                        label = str(item.get("modelName") or item.get("deviceName") or "").strip()
                        if label:
                            names.append(label)
                    if len(names) >= 5:
                        break
        return names

    def _preflight_identity_flag(self, ac: dict[str, str], flag: int) -> dict[str, Any]:
        log_login_stage(
            self._logger,
            mode="password",
            stage="identity_preflight",
            outcome="started",
            identity_selected=flag,
        )
        if flag == _IDENTITY_FLAG_TRUST_DEVICE:
            url = f"{self._account_base}/identity/auth/deviceAuth?_flag={flag}&_json=true"
            channel_hint = "device_code"
        elif flag == _IDENTITY_FLAG_SMS:
            url = f"{self._account_base}/identity/auth/verifyPhone?_flag={flag}&_json=true"
            channel_hint = "phone"
        elif flag == _IDENTITY_FLAG_EMAIL:
            url = f"{self._account_base}/identity/auth/verifyEmail?_flag={flag}&_json=true"
            channel_hint = "email"
        else:
            raise XiaomiAuthError("LOGIN_2FA_UNSUPPORTED", "不支持的身份验证方式，请改用扫码登录", 400)

        stv, hv, bv = self._http_fn(url, headers={"Cookie": format_cookie_header(ac)}, timeout=20.0)
        self._apply_login_cookies(ac, hv)
        jv = self._parse_identity_json(bv, stage="identity_preflight", status=stv, headers=hv, selected=flag)
        code = login_mi_code(jv.get("code"))
        preflight_ok = stv == 200 and ("code" not in jv or code == 0)
        if not preflight_ok:
            log_login_stage(
                self._logger,
                mode="password",
                stage="identity_preflight",
                http=stv,
                mi_code=jv.get("code"),
                headers=hv,
                outcome="failed",
                err_code="LOGIN_RESPONSE_INVALID",
                identity_selected=flag,
            )
            raise XiaomiAuthError(*_format_identity_error(code, stage="preflight", channel=channel_hint, values=jv.get("values")))

        if flag == _IDENTITY_FLAG_TRUST_DEVICE:
            raw_type = str(jv.get("type") or "").strip()
            is_push = raw_type.lower() == "push"
            raw_push = str(jv.get("pushUrl") or "")
            try:
                push_url = (
                    self._resolve_allowed_xiaomi_url(raw_push, "设备验证推送地址不在小米官方域名白名单内")
                    if raw_push
                    else ""
                )
                lp_url = (
                    self._resolve_allowed_xiaomi_url(
                        str(jv.get("lp") or ""),
                        "设备验证轮询地址不在小米官方域名白名单内",
                    )
                    if is_push
                    else ""
                )
            except XiaomiAuthError as exc:
                log_login_stage(
                    self._logger,
                    mode="password",
                    stage="identity_preflight",
                    http=stv,
                    mi_code=jv.get("code"),
                    headers=hv,
                    outcome="failed",
                    err_code=exc.code,
                    identity_selected=flag,
                    poll_present=bool(jv.get("lp")),
                )
                raise
            log_login_stage(
                self._logger,
                mode="password",
                stage="identity_preflight",
                http=stv,
                mi_code=jv.get("code"),
                headers=hv,
                outcome="ok",
                identity_selected=flag,
                poll_present=bool(lp_url),
            )
            devices = self._extract_device_names(jv)
            return {
                "channel": "device_push" if is_push else "device_code",
                "flag": flag,
                "key": "DeviceAuth",
                "rawDeviceType": raw_type,
                "deviceType": "push" if is_push else (raw_type or "code"),
                "pushUrl": push_url,
                "lpUrl": lp_url,
                "devices": devices,
                "maskedTarget": "、".join(devices) if devices else "其他已登录的小米设备",
                "label": "其他小米设备确认" if is_push else "其他小米设备验证码",
            }
        log_login_stage(
            self._logger,
            mode="password",
            stage="identity_preflight",
            http=stv,
            mi_code=jv.get("code"),
            headers=hv,
            outcome="ok",
            identity_selected=flag,
        )
        if flag == _IDENTITY_FLAG_SMS:
            return {
                "channel": "phone",
                "flag": flag,
                "key": "Phone",
                "maskedTarget": str(jv.get("maskedPhone") or "手机"),
                "label": "手机短信验证码",
            }
        return {
            "channel": "email",
            "flag": flag,
            "key": "Email",
            "maskedTarget": str(jv.get("maskedEmail") or "邮箱"),
            "label": "邮箱验证码",
        }

    def _identity_send_error(self, status: int, code: int | None, channel: str,
                             values: Any) -> XiaomiAuthError:
        if status in (401, 403):
            return self._flow_not_found()
        # Only a recognized send restriction is an explicit refusal. An
        # account-level security lock (10023), expiry, or an unparseable
        # response must not be treated as mere send throttling.
        error_type = (_TicketSendRefused if status in (200, 429)
                      and code in (20024, 1006, 70022, 1200210, 20332) else XiaomiAuthError)
        return error_type(*_format_identity_error(code, stage="send", channel=channel, values=values))

    def _activate_twofa_channel(
        self,
        flow: dict[str, Any],
        ac: dict[str, str],
        option: dict[str, Any],
    ) -> None:
        flag = int(option["flag"])
        channel = str(option["channel"])
        prior_ticket = (channel in ("phone", "email") and flow.get("twofaChannel") == channel
                        and flow.get("twofaSent") is True)
        if channel in ("phone", "email"):
            limited = math.ceil(option.get("rateLimitedUntil", 0) - time.monotonic())
            if limited > 0:
                raise _TicketSendRefused(*_format_identity_error(20024, stage="send", channel=channel,
                                                                 values={"wt": limited}))
            cooling = math.ceil(option.get("resendAt", 0) - time.monotonic())
            if cooling > 0:
                if prior_ticket:
                    return
                raise _TicketSendRefused(*_format_identity_error(20024, stage="send", channel=channel,
                                                                 values={"wt": cooling}))
        log_login_stage(
            self._logger,
            mode="password",
            stage="identity_send",
            outcome="started",
            identity_selected=flag,
        )
        if channel in ("phone", "email"):
            key = str(option["key"])
            retry = option.get("sendRetryCount", 0)
            url = f"{self._account_base}/identity/auth/send{key}Ticket"
            if channel == "email":
                url += f"?_dc={int(time.time() * 1000)}"
            sts, hs, bs = self._http_fn(
                url,
                method="POST",
                headers={
                    "Cookie": format_cookie_header(ac),
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                },
                data=urllib.parse.urlencode({"retry": retry, "icode": "", "_json": "true"}).encode("utf-8"),
                timeout=20.0,
            )
            self._apply_login_cookies(ac, hs)
            js = self._parse_identity_json(bs, stage="identity_send", status=sts, headers=hs, selected=flag)
            send_code = login_mi_code(js.get("code"))
            sent_ok = sts == 200 and send_code == 0
            log_login_stage(
                self._logger,
                mode="password",
                stage="identity_send",
                http=sts,
                mi_code=js.get("code"),
                headers=hs,
                outcome="ok" if sent_ok else "failed",
                err_code=None if sent_ok else "LOGIN_2FA_SEND_FAILED",
                identity_selected=flag,
            )
            # Both official ticket pages advance retry on success or 20024,
            # not on arbitrary errors. Each newly prepared channel starts at 0.
            if sent_ok or send_code == 20024:
                option["sendRetryCount"] = retry + 1
            if not sent_ok:
                if send_code in (20024, 1006):
                    if wait := _extract_wait_seconds(js.get("values")):
                        option["rateLimitedUntil"] = time.monotonic() + wait
                raise self._identity_send_error(sts, send_code, channel, js.get("values"))
            wait = (_extract_wait_seconds(js.get("data")) or _extract_wait_seconds(js.get("values"))
                    or _extract_wait_seconds(js))
            if wait:
                option["resendAt"] = time.monotonic() + wait
            return

        # TRUST_DEVICE pushUrl (both device_code and device_push; optional per official IVCode/IVPush)
        raw_push = str(option.get("pushUrl") or "")
        if channel == "device_code":
            if not raw_push:
                log_login_stage(
                    self._logger,
                    mode="password",
                    stage="identity_send",
                    outcome="ok",
                    identity_selected=flag,
                )
                return
            push_url = self._resolve_allowed_xiaomi_url(
                raw_push,
                "设备验证推送地址不在小米官方域名白名单内",
            )
            sts, hs, bs = self._http_fn(
                push_url,
                headers={"Cookie": format_cookie_header(ac)},
                timeout=20.0,
            )
            self._apply_login_cookies(ac, hs)
            if bs and bs.strip():
                js = self._parse_identity_json(bs, stage="identity_send", status=sts, headers=hs, selected=flag)
                send_code = login_mi_code(js.get("code"))
                sent_ok = sts == 200 and send_code == 0
                logged_code = js.get("code")
                values = js.get("values")
            else:
                send_code = 0 if sts == 200 else None
                sent_ok = sts == 200
                logged_code = None
                values = None
            log_login_stage(
                self._logger,
                mode="password",
                stage="identity_send",
                http=sts,
                mi_code=logged_code,
                headers=hs,
                outcome="ok" if sent_ok else "failed",
                err_code=None if sent_ok else "LOGIN_2FA_SEND_FAILED",
                identity_selected=flag,
            )
            if not sent_ok:
                raise self._identity_send_error(sts, send_code, channel, values)
            return

        # device_push: accept only an empty HTTP 200 or an explicit successful JSON/JSONP object.
        if raw_push:
            push_url = self._resolve_allowed_xiaomi_url(
                raw_push,
                "设备验证推送地址不在小米官方域名白名单内",
            )
            sts, hs, bs = self._http_fn(
                push_url,
                headers={"Cookie": format_cookie_header(ac)},
                timeout=20.0,
            )
            self._apply_login_cookies(ac, hs)
            has_body = bool(bs and bs.strip())
            js_opt = self._parse_jsonp_or_json(bs) if has_body else None
            send_code = login_mi_code(js_opt.get("code")) if js_opt is not None else None
            sent_ok = sts == 200 and (not has_body or send_code == 0)
            log_login_stage(
                self._logger,
                mode="password",
                stage="identity_send",
                http=sts,
                mi_code=send_code if isinstance(js_opt, dict) and "code" in js_opt else None,
                headers=hs,
                outcome="ok" if sent_ok else "failed",
                err_code=None if sent_ok else "LOGIN_2FA_SEND_FAILED",
                identity_selected=flag,
            )
            if not sent_ok:
                values = js_opt.get("values") if isinstance(js_opt, dict) else None
                raise self._identity_send_error(sts, send_code, channel, values)
        else:
            log_login_stage(
                self._logger,
                mode="password",
                stage="identity_send",
                outcome="ok",
                identity_selected=flag,
            )

        lp_url = self._resolve_allowed_xiaomi_url(
            str(option.get("lpUrl") or ""),
            "设备验证轮询地址不在小米官方域名白名单内",
        )
        cancel_ev = threading.Event()
        with self._lock:
            if self._flows.get(flow["flowId"]) is not flow:
                raise self._flow_not_found()
            prev_cancel = flow.get("pushCancel")
            if prev_cancel is not None:
                prev_cancel.set()
            flow["pushCancel"] = cancel_ev
            flow["pushState"] = {"status": "waiting", "error": None, "account": None}

        worker = threading.Thread(
            target=self._push_poll_loop,
            args=(flow, lp_url, cancel_ev),
            daemon=True,
            name=f"{self._thread_prefix}-{str(flow['flowId'])[:8]}",
        )
        worker.start()

    @staticmethod
    def _twofa_payload(
        flow_id: str,
        active: dict[str, Any],
        prepared_list: list[dict[str, Any]],
        *,
        challenge_sent: bool = True,
        send_error: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": "twofa_required",
            "flowId": flow_id,
            "channel": active["channel"],
            "maskedTarget": active["maskedTarget"],
            "devices": list(active.get("devices") or []),
            "challengeSent": bool(challenge_sent),
            "availableChannels": [
                {
                    "channel": opt["channel"],
                    "label": opt["label"],
                    "maskedTarget": opt["maskedTarget"],
                    "devices": list(opt.get("devices") or []),
                }
                for opt in prepared_list
            ],
        }
        if challenge_sent:
            remaining = math.ceil(max(active.get("resendAt", 0), active.get("rateLimitedUntil", 0))
                                  - time.monotonic())
            if remaining > 0:
                payload["resendCooldownSec"] = remaining
        if send_error:
            payload["sendError"] = send_error
        return payload

    def _set_push_state(
        self,
        flow: dict[str, Any],
        cancel_ev: threading.Event,
        status: str,
        *,
        error: str | None = None,
        account: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            if (
                cancel_ev.is_set()
                or self._flows.get(flow["flowId"]) is not flow
                or flow.get("pushCancel") is not cancel_ev
            ):
                return
            flow["pushState"] = {"status": status, "error": error, "account": account}
            flow["updatedAt"] = time.monotonic()

    def _owns_push_locked(self, flow: dict[str, Any], cancel_ev: threading.Event) -> bool:
        return (not cancel_ev.is_set()
                and self._flows.get(flow["flowId"]) is flow
                and flow.get("phase") == "twofa"
                and flow.get("pushCancel") is cancel_ev)

    def _publish_push_cookies(self, flow: dict[str, Any], cancel_ev: threading.Event,
                              cookies: dict[str, str]) -> bool:
        with self._lock:
            if not self._owns_push_locked(flow, cancel_ev):
                return False
            flow["ac"] = dict(cookies)
            return True

    def _await_inflight_push(self, flow: dict[str, Any]) -> None:
        # select_2fa_channel already owns the flow's busy claim, so the
        # worker cannot start another poll or confirm the old challenge.
        # Wait for just this request within its original deadline and the
        # frontend's 45s select budget (leaving 20s for the actual send).
        with self._lock:
            pending = flow.get("pushRequestDone") if self._flows.get(flow["flowId"]) is flow else None
        if pending is None:
            return
        pending["done"].wait(min(_TWOFA_PUSH_SWITCH_WAIT_SEC,
                                 max(0.0, pending["deadline"] - time.monotonic())))
        with self._lock:
            if self._flows.get(flow["flowId"]) is not flow:
                raise self._flow_not_found()
            if not pending.get("published"):
                # A request still in flight or one that failed without
                # an accepted response cannot establish fresh state.
                # Keep the original activation; do not send using stale state.
                raise XiaomiAuthError("LOGIN_FLOW_BUSY", "设备确认状态尚未确定，请稍后重新选择验证方式，或取消后改用扫码登录", 409)

    def _push_poll_loop(
        self,
        flow: dict[str, Any],
        lp_url: str,
        cancel_ev: threading.Event,
    ) -> None:
        deadline = time.monotonic() + _TWOFA_PUSH_TTL_SEC
        emit_poll = log_poll_changes(partial(
            log_login_stage, self._logger, mode="password", stage="identity_push_poll",
            identity_selected=_IDENTITY_FLAG_TRUST_DEVICE,
        ))

        while not cancel_ev.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # The activation request may still be committing its cookie
            # updates; do not poll until its flow claim has been released.
            with self._lock:
                if not self._owns_push_locked(flow, cancel_ev):
                    return
                ac = None if flow.get("busy") else dict(flow["ac"])
                if ac is not None:
                    poll_timeout = min(35.0, remaining)
                    pending = {"done": threading.Event(), "deadline": time.monotonic() + poll_timeout}
                    flow["pushRequestDone"] = pending
            if ac is None:
                cancel_ev.wait(0.05)
                continue
            published = False
            try:
                try:
                    st, headers, body = self._http_fn(
                        lp_url,
                        headers={"Cookie": format_cookie_header(ac)},
                        timeout=poll_timeout,
                    )
                    if st == 200:
                        self._apply_login_cookies(ac, headers)
                        # Publish the current response before waking a
                        # waiting selector. The old cancel identity is
                        # invalid once the selection has taken its snapshot.
                        if not self._publish_push_cookies(flow, cancel_ev, ac):
                            return
                        published = True
                finally:
                    with self._lock:
                        pending["published"] = published
                        if flow.get("pushRequestDone") is pending:
                            flow.pop("pushRequestDone")
                        pending["done"].set()
            except (TimeoutError, urllib.error.URLError) as exc:
                if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower():
                    emit_poll("timeout")
                    cancel_ev.wait(0.5)
                    continue
                emit_poll("failed", err_code="NETWORK_ERROR")
                self._set_push_state(flow, cancel_ev, "error", error="轮询设备确认状态时网络异常，请点击「重新推送」或切换其他验证方式")
                return
            except (OSError, http.client.HTTPException):
                emit_poll("failed", err_code="NETWORK_ERROR")
                self._set_push_state(flow, cancel_ev, "error", error="轮询设备确认状态时连接中断，请点击「重新推送」或切换其他验证方式")
                return

            if cancel_ev.is_set():
                return
            if st in (401, 403):
                emit_poll("failed", http=st, headers=headers, err_code="LOGIN_FLOW_NOT_FOUND")
                self._set_push_state(flow, cancel_ev, "error", error=f"小米验证服务拒绝了设备确认请求（HTTP {st}），请重新登录")
                return
            if st == 408 or 500 <= st < 600:
                emit_poll("failed", http=st, headers=headers, err_code="LOGIN_RESPONSE_INVALID")
                cancel_ev.wait(0.5)
                continue
            if st != 200:
                emit_poll("failed", http=st, headers=headers, err_code="LOGIN_RESPONSE_INVALID")
                self._set_push_state(flow, cancel_ev, "error", error=f"查询设备确认状态失败（HTTP {st}），请重试或切换其他验证方式")
                return

            payload = self._parse_jsonp_or_json(body)
            if payload is None:
                emit_poll("failed", http=st, headers=headers, err_code="LOGIN_RESPONSE_INVALID")
                self._set_push_state(flow, cancel_ev, "error", error="设备确认服务返回了无法解析的响应")
                return

            code = login_mi_code(payload.get("code"))
            if code == 70016 or (code in (0, None) and not payload.get("confirmResult")):
                emit_poll("waiting", http=st, mi_code=code, headers=headers)
                cancel_ev.wait(0.5)
                continue
            if code in (70008, 70024, 21307, 24017):
                emit_poll("expired", http=st, mi_code=code, headers=headers)
                self._set_push_state(flow, cancel_ev, "expired", error="等待设备确认超时或已失效，请点击「重新推送」或切换其他验证方式")
                return
            if code == 0 and payload.get("confirmResult"):
                emit_poll("ok", http=st, mi_code=0, headers=headers)
                confirm_result = str(payload["confirmResult"])
                fid = str(flow["flowId"])
                acquired = False
                for _ in range(100):
                    with self._lock:
                        if not self._owns_push_locked(flow, cancel_ev):
                            return
                        if flow.get("busy"):
                            pass
                        elif flow.get("twofaChannel") != "device_push":
                            return
                        else:
                            flow["busy"] = True
                            submit_ac = dict(flow["ac"])
                            acquired = True
                            break
                    cancel_ev.wait(0.05)
                if not acquired:
                    return
                try:
                    ver_url = f"{self._account_base}/identity/auth/deviceAuth?_dc={_millis()}"
                    stv, hv, bv = self._http_fn(
                        ver_url,
                        method="POST",
                        headers={
                            "Cookie": format_cookie_header(submit_ac),
                            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                        },
                        data=urllib.parse.urlencode(
                            {
                                "_flag": str(_IDENTITY_FLAG_TRUST_DEVICE),
                                "confirmResult": confirm_result,
                                "type": str(
                                    ((flow.get("twofaOptions") or {}).get("device_push") or {}).get("rawDeviceType")
                                    or "push"
                                ).strip(),
                                "_json": "true",
                            }
                        ).encode("utf-8"),
                        timeout=20.0,
                    )
                    self._apply_login_cookies(submit_ac, hv)
                    # An unsuccessful confirmation can still rotate or clear
                    # session state needed for the next available method.
                    if not self._publish_push_cookies(flow, cancel_ev, submit_ac):
                        return
                    if stv != 200:
                        log_login_stage(
                            self._logger,
                            mode="password",
                            stage="identity_verify",
                            http=stv,
                            headers=hv,
                            outcome="failed",
                            err_code="LOGIN_RESPONSE_INVALID",
                            identity_selected=_IDENTITY_FLAG_TRUST_DEVICE,
                        )
                        self._set_push_state(flow, cancel_ev, "error", error="设备确认提交未正常完成，请点击「重新推送」或切换其他验证方式")
                        return
                    jv = self._parse_identity_json(
                        bv,
                        stage="identity_verify",
                        status=stv,
                        headers=hv,
                        selected=_IDENTITY_FLAG_TRUST_DEVICE,
                    )
                    ver_code = login_mi_code(jv.get("code"))
                    log_login_stage(
                        self._logger,
                        mode="password",
                        stage="identity_verify",
                        http=stv,
                        mi_code=jv.get("code"),
                        headers=hv,
                        location_present=bool(jv.get("location")),
                        outcome="challenge" if ver_code == 2 else ("ok" if ver_code == 0 else "failed"),
                        identity_selected=_IDENTITY_FLAG_TRUST_DEVICE,
                    )
                    if ver_code == 2:
                        candidates, _ = _identity_method_candidates(jv)
                        try:
                            self._prepare_twofa_challenge(
                                flow, submit_ac, dict(flow["sp"]), candidates, jv,
                                auto_send_single=False, publish_push=True,
                            )
                        except (XiaomiAuthError, OSError, http.client.HTTPException) as exc:
                            error = (exc.message if isinstance(exc, XiaomiAuthError)
                                     else "准备后续身份验证时网络异常，请重新登录")
                            # The confirmed device challenge has been consumed.
                            # Keep a terminal status for the polling UI, but
                            # invalidate all old methods and tickets.
                            self._set_challenge(
                                flow, "twofa", submit_ac, dict(flow["sp"]),
                                twofaChannel="device_push", twofaSent=False,
                                pushState={"status": "error", "error": error, "account": None, "terminal": True},
                            )
                        return
                    if ver_code != 0:
                        _, msg, _ = _format_identity_error(ver_code, stage="verify", channel="device_push", values=jv.get("values"))
                        self._set_push_state(flow, cancel_ev, "error", error=msg)
                        return
                    done = self._complete_verified_2fa(flow, submit_ac, jv)
                    with self._lock:
                        if self._flows.get(fid) is flow and flow.get("pushCancel") is cancel_ev:
                            flow["phase"] = "completed_push"
                            flow["pushState"] = {"status": "completed", "error": None, "account": done["account"]}
                            flow["updatedAt"] = time.monotonic()
                except XiaomiAuthError as exc:
                    self._set_push_state(flow, cancel_ev, "error", error=exc.message)
                except (OSError, http.client.HTTPException):
                    self._set_push_state(flow, cancel_ev, "error", error="提交设备确认时网络异常，请重试")
                finally:
                    with self._lock:
                        if self._flows.get(fid) is flow:
                            flow["busy"] = False
                return

            emit_poll("failed", http=st, mi_code=code, headers=headers, err_code="LOGIN_RESPONSE_INVALID")
            _, msg, _ = _format_identity_error(code, stage="push_poll", channel="device_push", values=payload.get("values"))
            self._set_push_state(flow, cancel_ev, "error", error=msg)
            return

        if not cancel_ev.is_set():
            emit_poll("expired")
            self._set_push_state(flow, cancel_ev, "expired", error="等待设备确认超时，请点击「重新推送」或切换其他验证方式")
