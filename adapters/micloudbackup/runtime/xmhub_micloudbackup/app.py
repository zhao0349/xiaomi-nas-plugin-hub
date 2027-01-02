"""Owner-authenticated Xiaomi Cloud Backup WSGI entrypoint for Hub unix-http runtime."""

from __future__ import annotations

import atexit
import json
import logging
import os
import sys
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from wsgiref.util import FileWrapper

_mcb_resolved = Path(__file__).resolve()
_mcb_candidates = [_mcb_resolved.parents[1] / "_vendor"]
if len(_mcb_resolved.parents) > 4:
    _mcb_candidates.append(_mcb_resolved.parents[4])
for _mcb_cand in _mcb_candidates:
    if (_mcb_cand / "hub" / "security.py").is_file():
        if str(_mcb_cand) not in sys.path:
            sys.path.insert(0, str(_mcb_cand))
        break

from hub.security import DataPoolSandbox, SecurityBoundaryError

try:
    from hub import log_utils as _mcb_log_utils
except ImportError:  # pragma: no cover - isolated unit tests
    _mcb_log_utils = None  # type: ignore[assignment]

from xmhub_micloudbackup.auth import MiCloudError, log_login_stage
from shared.plugin_families.xiaomi_account.e2ee import E2eeError
from xmhub_micloudbackup.service import MiCloudBackupService

MAX_POST_BODY_BYTES = 65536
MANAGED_SHUTDOWN_SECONDS = 29.0  # Leave a little time to emit logs before systemd's 30s stop limit.


def _mcb_logger() -> logging.Logger | None:
    if _mcb_log_utils is None:
        return None
    return _mcb_log_utils.get_service_logger("micloudbackup")


def _mcb_log(level: int, event: str, *, persist: bool = False, exc_info: Any = False, **fields: Any) -> None:
    if _mcb_log_utils is not None:
        _mcb_log_utils.log_event(_mcb_logger(), level, event, persist=persist, exc_info=exc_info, **fields)


def _read_json_body(environ: dict[str, Any]) -> dict[str, Any]:
    ct = str(environ.get("CONTENT_TYPE") or "").split(";", 1)[0].strip().lower()
    if ct != "application/json":
        raise MiCloudError("UNSUPPORTED_MEDIA_TYPE", "请发送 JSON 对象", 415)
    raw_len = str(environ.get("CONTENT_LENGTH") or "").strip()
    if not raw_len:
        return {}
    try:
        length = int(raw_len)
    except ValueError as exc:
        raise MiCloudError("INVALID_BODY_LENGTH", "请求正文大小无效", 400) from exc
    if length < 0 or length > MAX_POST_BODY_BYTES:
        raise MiCloudError("BODY_TOO_LARGE", "请求正文过大（上限 64 KiB）", 413)
    if length == 0:
        return {}
    raw = environ["wsgi.input"].read(length)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise MiCloudError("INVALID_JSON", "请求正文不是有效的 JSON 对象", 400) from exc
    if not isinstance(data, dict):
        raise MiCloudError("INVALID_JSON", "请求正文必须是 JSON 对象", 400)
    return data


def _dispatch_get(svc: MiCloudBackupService, path: str, query: dict[str, str]) -> dict[str, Any]:
    if path == "/api/state":
        return svc.get_state()
    if path == "/api/tasks":
        return svc.get_tasks_state()
    if path == "/api/accounts":
        return svc.get_accounts_state()
    if path == "/api/accounts/login-qr/status":
        return svc.qr_login_status(query.get("flowId", "").strip())
    if path == "/api/accounts/login-password/twofa-status":
        return svc.password_login_twofa_status(query.get("flowId", "").strip())
    if path == "/api/accounts/albums":
        return svc.get_albums(
            query.get("accountId", "").strip(),
            refresh=(query.get("refresh", "0").strip() == "1"),
        )
    if path == "/api/accounts/recorder-summary":
        return svc.get_recorder_summary(
            query.get("accountId", "").strip(),
            refresh=(query.get("refresh", "0").strip() == "1"),
        )
    if path == "/api/accounts/drive-folders":
        return svc.get_drive_folders(
            query.get("accountId", "").strip(),
            refresh=(query.get("refresh", "0").strip() == "1"),
        )
    if path == "/api/accounts/note-summary":
        return svc.get_note_summary(
            query.get("accountId", "").strip(),
            refresh=(query.get("refresh", "0").strip() == "1"),
        )
    if path == "/api/storage/dirs":
        return svc.list_storage_dirs(query.get("parent", ""))
    if path == "/api/tasks/failed":
        try:
            offset = int(query.get("offset", "0").strip())
        except ValueError as exc:
            raise MiCloudError("INVALID_REQUEST", "失败项页码参数无效", 400) from exc
        return svc.list_failed_items(query.get("taskId", "").strip(), offset=offset)
    if path == "/api/tasks/verify-report":
        return svc.get_verify_report(query.get("taskId", "").strip())
    if path == "/api/runs":
        raw_lim = query.get("limit", "").strip()
        task_id = query.get("taskId", "").strip() or None
        run_limit = svc.get_run_history_limit()
        if not raw_lim:
            return {"runs": svc.list_runs(task_id=task_id), "runHistoryLimit": run_limit}
        try:
            lim = int(raw_lim)
        except ValueError:
            lim = run_limit
        return {"runs": svc.list_runs(task_id=task_id, limit=lim), "runHistoryLimit": run_limit}
    raise MiCloudError("NOT_FOUND", "未知的查询接口", 404)


def _dispatch_post(svc: MiCloudBackupService, path: str, body: dict[str, Any]) -> dict[str, Any]:
    if path == "/api/accounts/login-qr/start":
        relogin = str(body.get("reloginAccountId") or "").strip() or None
        return svc.qr_login_start(relogin_account_id=relogin)
    if path == "/api/accounts/login-qr/cancel":
        return svc.qr_login_cancel(str(body.get("flowId") or "").strip())
    if path == "/api/accounts/login-password/start":
        return svc.password_login_start(body)
    if path == "/api/accounts/login-password/captcha-refresh":
        return svc.password_login_captcha_refresh(body)
    if path == "/api/accounts/login-password/verify":
        return svc.password_login_verify(body)
    if path == "/api/accounts/login-password/twofa-select":
        return svc.password_login_twofa_select(body)
    if path == "/api/accounts/login-password/cancel":
        return svc.password_login_cancel(str(body.get("flowId") or "").strip())
    if path == "/api/accounts/import-credentials":
        return svc.import_credentials(body)
    if path == "/api/accounts/refresh":
        return svc.refresh_account(str(body.get("accountId") or "").strip())
    if path == "/api/accounts/delete":
        return svc.delete_account(
            str(body.get("accountId") or "").strip(),
            delete_tasks=bool(body.get("deleteTasks", True)),
        )
    if path == "/api/accounts/e2ee/push":
        return svc.e2ee_push(str(body.get("accountId") or "").strip())
    if path == "/api/accounts/e2ee/unlock":
        return svc.e2ee_unlock(
            str(body.get("accountId") or "").strip(),
            str(body.get("code") or "").strip(),
        )
    if path == "/api/storage/mkdir":
        return svc.create_storage_dir(str(body.get("parent") or ""), str(body.get("name") or ""))
    if path == "/api/tasks/save":
        return svc.save_task(body)
    if path == "/api/tasks/rebuild/start":
        return svc.start_rebuild(body)
    if path == "/api/tasks/resolve-conflicts":
        return svc.enqueue_resolve_conflicts(str(body.get("taskId") or "").strip(), body.get("actions"), body.get("defaultAction"))
    if path == "/api/tasks/delete":
        return svc.delete_task(str(body.get("taskId") or "").strip())
    if path == "/api/tasks/run":
        return svc.enqueue_task(str(body.get("taskId") or "").strip(), mode="sync", trigger_type="manual")
    if path == "/api/tasks/stop":
        return svc.stop_task(str(body.get("taskId") or "").strip())
    if path == "/api/tasks/retry-failed":
        return svc.enqueue_task(
            str(body.get("taskId") or "").strip(),
            mode="retry_failed",
            trigger_type="retry",
            retry_failed_only=body.get("retryFailedOnly") is True,
        )
    if path == "/api/tasks/clear-failed":
        return svc.clear_failed_items(str(body.get("taskId") or "").strip())
    if path == "/api/tasks/verify":
        return svc.enqueue_verify(
            str(body.get("taskId") or "").strip(),
            verify_mode=str(body.get("mode") or "quick").strip(),
        )
    if path == "/api/tasks/repair":
        raw_actions = body.get("actions")
        return svc.enqueue_repair(
            str(body.get("taskId") or "").strip(),
            raw_actions if isinstance(raw_actions, list) else [],
        )
    if path == "/api/runs/settings":
        return svc.set_run_history_limit(body.get("limit"))
    raise MiCloudError("NOT_FOUND", "未知的操作接口", 404)


# Map login endpoints to fixed diagnostic labels. Never log the route/query itself.
_LOGIN_API_STAGES = {
    "/api/accounts/login-qr/start": ("qr", "api_start"),
    "/api/accounts/login-qr/status": ("qr", "api_status"),
    "/api/accounts/login-qr/cancel": ("qr", "api_cancel"),
    "/api/accounts/login-password/start": ("password", "api_start"),
    "/api/accounts/login-password/verify": ("password", "api_verify"),
    "/api/accounts/login-password/captcha-refresh": ("password", "api_refresh"),
    "/api/accounts/login-password/twofa-select": ("password", "api_twofa_select"),
    "/api/accounts/login-password/twofa-status": ("password", "api_twofa_status"),
    "/api/accounts/login-password/cancel": ("password", "api_cancel"),
    "/api/accounts/import-credentials": ("import", "api_import"),
}


def create_application(svc: MiCloudBackupService):
    def application(environ: dict[str, Any], start_response):
        status = 200
        login_api_stage = _LOGIN_API_STAGES.get(str(environ.get("PATH_INFO") or ""))
        try:
            if environ.get("REMOTE_USER") != svc.sandbox.owner_id:
                raise MiCloudError("FORBIDDEN", "请从机主的插件市场打开小米云备份", 403)
            path = str(environ.get("PATH_INFO") or "/")
            method = str(environ.get("REQUEST_METHOD") or "GET").upper()
            if method == "GET":
                query = {k: v[0] for k, v in parse_qs(str(environ.get("QUERY_STRING") or "")).items()}
                if path == "/api/tasks/rebuild-report":
                    stream, size, name = svc.open_rebuild_report(query.get("taskId", "").strip(), query.get("runId", "").strip())
                    try:
                        start_response("200 OK", [
                            ("Content-Type", "text/plain; charset=utf-8"), ("Content-Length", str(size)),
                            ("Content-Disposition", f'attachment; filename="{name}"'),
                            ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                        ])
                    except BaseException:
                        stream.close()
                        raise
                    return FileWrapper(stream, 65536)
                result = _dispatch_get(svc, path, query)
            elif method == "POST":
                result = _dispatch_post(svc, path, _read_json_body(environ))
            else:
                raise MiCloudError("METHOD_NOT_ALLOWED", "此接口仅支持 GET 或 POST", 405)
            payload: dict[str, Any] = {"ok": True, **result}
        except (MiCloudError, E2eeError) as exc:
            status = exc.status
            payload = {"ok": False, "error": exc.message, "errorCode": exc.code}
            if login_api_stage is not None:
                mode, stage = login_api_stage
                log_login_stage(getattr(svc, "logger", None) or _mcb_logger(), mode=mode, stage=stage,
                                http=status, err_code=exc.code, outcome="failed")
            else:
                _mcb_log(
                    logging.ERROR if status >= 500 else logging.WARNING,
                    "http_api_error",
                    method=environ.get("REQUEST_METHOD", "GET"),
                    status=status,
                    error_code=exc.code,
                )
        except SecurityBoundaryError as exc:
            status = exc.status
            payload = {"ok": False, "error": str(exc), "errorCode": exc.code}
            if login_api_stage is not None:
                mode, stage = login_api_stage
                log_login_stage(getattr(svc, "logger", None) or _mcb_logger(), mode=mode, stage=stage,
                                http=status, err_code=exc.code, outcome="failed")
            else:
                _mcb_log(
                    logging.ERROR if status >= 500 else logging.WARNING,
                    "security_boundary_rejected",
                    method=environ.get("REQUEST_METHOD", "GET"),
                    status=status,
                    error_code=exc.code,
                )
        except Exception as exc:
            status = 500
            payload = {"ok": False, "error": "内部服务处理异常，请稍后重试", "errorCode": "INTERNAL_ERROR"}
            if login_api_stage is not None:
                mode, stage = login_api_stage
                # A login exception or its traceback may carry upstream credentials.
                log_login_stage(getattr(svc, "logger", None) or _mcb_logger(), mode=mode, stage=stage,
                                http=status, err_code="INTERNAL_ERROR", outcome="failed")
            else:
                _mcb_log(
                    logging.ERROR,
                    "http_unhandled_exception",
                    method=environ.get("REQUEST_METHOD", "GET"),
                    exc_type=type(exc).__name__,
                    exc_info=True,
                )

        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        start_response(
            f"{status} {HTTPStatus(status).phrase}",
            [
                ("Content-Type", "application/json; charset=utf-8"),
                ("Cache-Control", "no-store"),
                ("Content-Length", str(len(encoded))),
            ],
        )
        return [encoded]

    return application


if os.environ.get("XMHUB_PLUGIN_ID") == "micloudbackup":
    _logger = None
    if _mcb_log_utils is not None:
        _logger = _mcb_log_utils.configure_service_logger("micloudbackup")
    _pool_mount = Path(os.environ.get("XMHUB_POOL_MOUNT", "/nas/pool0"))
    _require_mount = os.environ.get("XMHUB_REQUIRE_POOL_MOUNT", "1") != "0"
    _sandbox = DataPoolSandbox(
        _pool_mount,
        os.environ["NAS_USER_ID"],
        require_ready=True,
        require_mount=_require_mount,
    )
    _service = MiCloudBackupService(
        Path(os.environ["XMHUB_STATE_DIR"]),
        _sandbox,
        logger=_logger,
        enable_notifications=True,
    )
    _shutdown_started = False
    _shutdown_result = False
    _shutdown_deadline: float | None = None

    def begin_shutdown() -> None:
        # Include time spent draining HTTP requests in the managed stop budget.
        global _shutdown_deadline
        if _shutdown_deadline is None:
            _shutdown_deadline = time.monotonic() + MANAGED_SHUTDOWN_SECONDS
        _service.begin_shutdown()

    def shutdown() -> bool:
        # Keep atexit for older installed SDK runtimes, without doing cleanup twice.
        global _shutdown_started, _shutdown_result
        if not _shutdown_started:
            _shutdown_started = True
            begin_shutdown()
            _shutdown_result = _service.close(timeout=max(0.0, _shutdown_deadline - time.monotonic()))
        return _shutdown_result

    atexit.register(shutdown)
    application = create_application(_service)
    defer_update = _service.defer_update
    _mcb_log(logging.INFO, "service_started", plugin="micloudbackup", persist=True)
