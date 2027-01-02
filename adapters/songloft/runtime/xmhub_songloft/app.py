"""Owner-authenticated Songloft WSGI entry for the Hub's unix-http runtime."""
import atexit
import json
import logging
import os
import sys
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs

_sl_resolved = Path(__file__).resolve()
_sl_candidates = [_sl_resolved.parents[1] / "_vendor"]
if len(_sl_resolved.parents) > 4:
    _sl_candidates.append(_sl_resolved.parents[4])
for _sl_cand in _sl_candidates:
    if (_sl_cand / "hub" / "security.py").is_file():
        if str(_sl_cand) not in sys.path:
            sys.path.insert(0, str(_sl_cand))
        break
from hub.security import DataPoolSandbox, SecurityBoundaryError
from shared.plugin_families.xiaomi_account import XiaomiAuthError, log_login_stage
try:
    from hub import log_utils as _songloft_log_utils
except ImportError:  # pragma: no cover - isolated backend test fallback
    _songloft_log_utils = None  # type: ignore[assignment]
from xmhub_songloft.engine import Engine
from xmhub_songloft.dlna import DlnaError
from xmhub_songloft.songloft_api import ApiError, Songloft


def _songloft_logger() -> logging.Logger | None:
    if _songloft_log_utils is None:
        return None
    return _songloft_log_utils.get_service_logger("songloft")


def _songloft_log(
    level: int,
    event: str,
    *,
    persist: bool = False,
    exc_info: object = False,
    **fields: object,
) -> None:
    if _songloft_log_utils is not None:
        _songloft_log_utils.log_event(_songloft_logger(), level, event, persist=persist, exc_info=exc_info, **fields)


def _songloft_safe_path(raw_path: object) -> str:
    if _songloft_log_utils is not None:
        return _songloft_log_utils.sanitize_route_path(str(raw_path or "/"))
    return "/"


def read_body(environ, *, max_bytes=16384):
    if environ.get("CONTENT_TYPE", "").split(";")[0].lower() != "application/json":
        raise ApiError("请发送 JSON 对象", 415)
    try:
        length = int(environ.get("CONTENT_LENGTH", ""))
        if not 0 < length <= max_bytes:
            raise ApiError("请求正文大小无效", 413)
        data = json.loads(environ["wsgi.input"].read(length))
    except (ValueError, UnicodeError):
        raise ApiError("请求正文不是有效的 JSON 对象") from None
    if not isinstance(data, dict):
        raise ApiError("请求正文必须是 JSON 对象")
    return data


# Fixed redacted diagnostic labels for auth endpoints; never log raw paths/payloads.
_LOGIN_API_STAGES = {
    "/api/auth/qrcode": ("qr", "api_start"),
    "/api/auth/poll": ("qr", "api_status"),
    "/api/auth/cancel": ("qr", "api_cancel"),
    "/api/auth/password/start": ("password", "api_start"),
    "/api/auth/password/captcha-refresh": ("password", "api_refresh"),
    "/api/auth/password/verify": ("password", "api_verify"),
    "/api/auth/password/twofa-select": ("password", "api_twofa_select"),
    "/api/auth/password/twofa-status": ("password", "api_twofa_status"),
    "/api/auth/password/cancel": ("password", "api_cancel"),
    "/api/auth/import": ("import", "api_import"),
    "/api/auth/logout": ("logout", "api_logout"),
}


def create_application(api):
    def application(environ, start_response):
        login_api_stage = _LOGIN_API_STAGES.get(str(environ.get("PATH_INFO") or ""))
        try:
            if environ.get("REMOTE_USER") != api.sandbox.owner_id:
                raise ApiError("请从机主的插件市场打开", 403)
            path = environ["PATH_INFO"]
            method = environ["REQUEST_METHOD"]
            if method == "GET":
                query = {k: v[0] for k, v in parse_qs(environ.get("QUERY_STRING", "")).items()}
                if path == "/api/cover":
                    mime, body = api.cover(query)
                    start_response("200 OK", [("Content-Type", mime), ("Content-Length", str(len(body))),
                                              ("X-Content-Type-Options", "nosniff"),
                                              ("Cache-Control", "private, max-age=60")])
                    return [body]
                result = api.get(path, query)
            elif method == "POST":
                body_limit = 65536 if path == "/api/auth/import" else 16384
                result = api.post(path, read_body(environ, max_bytes=body_limit))
                if (path == "/api/auth/poll" and result.get("state") == "error"
                        and result.get("errorCode") != "QR_GONE"):
                    # A poll arriving after normal session cleanup is not a login failure.
                    _songloft_log(logging.WARNING, "songloft_qr_failed", error_code=result["errorCode"])
            else:
                raise ApiError("此接口仅支持 GET 或 POST", 405)
            status = 200
            payload = {"ok": True, **result}
        except XiaomiAuthError as exc:
            status = exc.status
            payload = {"ok": False, "error": str(exc), "errorCode": exc.code}
            if login_api_stage is not None:
                mode, stage = login_api_stage
                log_login_stage(_songloft_logger(), mode=mode, stage=stage, http=status,
                                outcome="failed", err_code=exc.code)
        except ApiError as exc:
            status = exc.status
            payload = {"ok": False, "error": str(exc), **exc.extra}
            if exc.code:
                payload["errorCode"] = exc.code
            if login_api_stage is not None:
                mode, stage = login_api_stage
                log_login_stage(_songloft_logger(), mode=mode, stage=stage, http=status,
                                outcome="failed", err_code=exc.code)
            else:
                _songloft_log(
                    logging.ERROR if status >= 500 else logging.WARNING,
                    "http_api_error",
                    method=environ.get("REQUEST_METHOD", "GET"),
                    path=_songloft_safe_path(environ.get("PATH_INFO")),
                    status=status,
                    error_code=exc.code,
                )
        except SecurityBoundaryError as exc:
            status = exc.status
            payload = {"ok": False, "error": str(exc)}
            if exc.code:
                payload["errorCode"] = exc.code
            _songloft_log(
                logging.ERROR if status >= 500 else logging.WARNING,
                "request_rejected",
                method=environ.get("REQUEST_METHOD", "GET"),
                path=_songloft_safe_path(environ.get("PATH_INFO")),
                status=status,
                error_code=exc.code,
            )
        except DlnaError as exc:
            status = 502
            payload = {"ok": False, "error": str(exc)}
            _songloft_log(
                logging.WARNING,
                "dlna_error",
                method=environ.get("REQUEST_METHOD", "GET"),
                path=_songloft_safe_path(environ.get("PATH_INFO")),
                error=str(exc),
            )
        except (OSError, RuntimeError) as exc:
            status = 503
            payload = {"ok": False, "error": "引擎操作未完成，请刷新状态查看原因"}
            _songloft_log(
                logging.ERROR,
                "songloft_engine_error",
                method=environ.get("REQUEST_METHOD", "GET"),
                path=_songloft_safe_path(environ.get("PATH_INFO")),
                exc_type=type(exc).__name__,
                error=str(exc),
                exc_info=True,
            )
        except Exception as exc:
            status = 500
            payload = {"ok": False, "error": "内部服务处理异常，请稍后重试"}
            if login_api_stage is not None:
                mode, stage = login_api_stage
                log_login_stage(_songloft_logger(), mode=mode, stage=stage, http=status,
                                outcome="failed", err_code="INTERNAL_ERROR")
            else:
                _songloft_log(
                    logging.ERROR,
                    "http_unhandled_exception",
                    method=environ.get("REQUEST_METHOD", "GET"),
                    path=_songloft_safe_path(environ.get("PATH_INFO")),
                    exc_type=type(exc).__name__,
                    exc_info=True,
                )
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        start_response(f"{status} {HTTPStatus(status).phrase}", [
            ("Content-Type", "application/json; charset=utf-8"), ("Cache-Control", "no-store"),
            ("Content-Length", str(len(body))),
        ])
        return [body]
    return application


if os.environ.get("XMHUB_PLUGIN_ID") == "songloft":
    if _songloft_log_utils is not None:
        _songloft_log_utils.configure_service_logger("songloft")
    engine = Engine(log_event=_songloft_log)
    sandbox = DataPoolSandbox(Path("/nas/pool0"), os.environ["NAS_USER_ID"], require_ready=True, require_mount=True)
    api = Songloft(engine, sandbox, logger=_songloft_logger())
    application = create_application(api)
    defer_update = api.update_readiness
    begin_shutdown = engine.begin_shutdown

    def shutdown():
        api.close()
        engine.close()

    atexit.register(shutdown)
    engine.restore()
    _songloft_log(logging.INFO, "service_started", plugin="songloft", persist=True)
