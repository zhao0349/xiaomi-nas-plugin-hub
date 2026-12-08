"""Owner-authenticated Songloft WSGI entry for the Hub's unix-http runtime."""
import atexit
import json
import os
import sys
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_vendor"))
from hub.security import DataPoolSandbox, SecurityBoundaryError
from engine import Engine
from dlna import DlnaError
from songloft_api import ApiError, Songloft


def read_body(environ):
    if environ.get("CONTENT_TYPE", "").split(";")[0].lower() != "application/json":
        raise ApiError("请发送 JSON 对象", 415)
    try:
        length = int(environ.get("CONTENT_LENGTH", ""))
        if not 0 < length <= 16384:
            raise ApiError("请求正文大小无效", 413)
        data = json.loads(environ["wsgi.input"].read(length))
    except (ValueError, UnicodeError):
        raise ApiError("请求正文不是有效的 JSON 对象") from None
    if not isinstance(data, dict):
        raise ApiError("请求正文必须是 JSON 对象")
    return data


def create_application(api):
    def application(environ, start_response):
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
                result = api.post(path, read_body(environ))
            else:
                raise ApiError("此接口仅支持 GET 或 POST", 405)
            status = 200
            payload = {"ok": True, **result}
        except ApiError as exc:
            status = exc.status
            payload = {"ok": False, "error": str(exc), **exc.extra}
            if exc.code:
                payload["errorCode"] = exc.code
        except SecurityBoundaryError as exc:
            status = exc.status
            payload = {"ok": False, "error": str(exc)}
        except DlnaError as exc:
            status = 502
            payload = {"ok": False, "error": str(exc)}
        except (OSError, RuntimeError):
            status = 503
            payload = {"ok": False, "error": "引擎操作未完成，请刷新状态查看原因"}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        start_response(f"{status} {HTTPStatus(status).phrase}", [
            ("Content-Type", "application/json; charset=utf-8"), ("Cache-Control", "no-store"),
            ("Content-Length", str(len(body))),
        ])
        return [body]
    return application


if os.environ.get("XMHUB_PLUGIN_ID") == "songloft":
    engine = Engine()
    sandbox = DataPoolSandbox(Path("/nas/pool0"), os.environ["NAS_USER_ID"], require_ready=True, require_mount=True)
    api = Songloft(engine, sandbox)
    application = create_application(api)
    defer_update = api.update_readiness
    atexit.register(engine.close)
    engine.restore()
