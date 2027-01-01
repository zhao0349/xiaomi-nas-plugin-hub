"""Serve a packaged UI and optional WSGI application behind the Hub's per-plugin socket."""
from __future__ import annotations

import hmac
import importlib
import json
import mimetypes
import os
from pathlib import Path
import re
import signal
import socket
import socketserver
import stat
import sys
import threading
import time
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer
from wsgiref.util import FileWrapper

_EXT_CRED_RE = re.compile(r"\b(https?|ftps?|rtsps?)://[^/\s@]+@", re.IGNORECASE)
_EXT_AUTH_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{4,}", re.IGNORECASE)
_EXT_KV_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(password|passwd|secret|token|cookie|authorization|apikey|api_key)\s*([:=]\s*)(?:\"[^\"]{0,512}\"|'[^']{0,512}'|[^\s,;\"'}\]<]+)"
)
_EXT_QUERY_STOP_BEFORE = set(" \t\r\n\"'<>=")
_EXT_QUERY_STOP_AFTER = set(" \t\r\n#\"'<>")


def _load_http_delivery():
    """Load shared hub/http_delivery.py from runtime/_vendor or the repo root in development."""
    resolved = Path(__file__).resolve()
    candidates = [resolved.parent / "_vendor"]
    if len(resolved.parents) > 1:
        candidates.append(resolved.parents[1])
    for cand in candidates:
        if (cand / "hub" / "http_delivery.py").is_file():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            break
    try:
        from hub import http_delivery
    except ImportError:
        return None
    return http_delivery


_http_delivery = _load_http_delivery()


class _CloseableBody(list):
    """Lightweight WSGI body list exposing a no-op close() for callers expecting FileWrapper."""

    def close(self):
        return None


def _redact_ext_queries(text: str) -> str:
    """Linear-time route/URL query string redaction without regex backtracking."""
    if "?" not in text:
        return text
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        q = text.find("?", pos)
        if q < 0:
            out.append(text[pos:])
            break
        left = q
        while left > pos and text[left - 1] not in _EXT_QUERY_STOP_BEFORE:
            left -= 1
        if "/" not in text[left:q]:
            out.append(text[pos : q + 1])
            pos = q + 1
            continue
        right = q + 1
        while right < n and text[right] not in _EXT_QUERY_STOP_AFTER:
            right += 1
        if right > q + 1:
            out.append(text[pos : q + 1])
            out.append("[REDACTED]")
            pos = right
        else:
            out.append(text[pos : q + 1])
            pos = q + 1
    return "".join(out)


def _sanitize_ext_text(value: object, *, max_chars: int = 160) -> str:
    raw = value if isinstance(value, str) else str(value)
    if len(raw) > 4096:
        raw = raw[:4096]
    no_ctrl = "".join(ch for ch in raw.replace("\r", " ").replace("\n", " ").replace("\t", " ") if ord(ch) >= 32 and ord(ch) != 127)
    redacted = _EXT_CRED_RE.sub(r"\1://[REDACTED]@", no_ctrl)
    redacted = _redact_ext_queries(redacted)
    redacted = _EXT_AUTH_RE.sub(r"\1 [REDACTED]", redacted)
    redacted = _EXT_KV_RE.sub(r"\1\2[REDACTED]", redacted)
    collapsed = " ".join(redacted.split())
    if max_chars > 1 and len(collapsed) > max_chars:
        return collapsed[: max_chars - 1] + "…"
    return collapsed


def _safe_ext_route(raw_path: object) -> str:
    text = str(raw_path or "/")
    clean = "".join(ch for ch in text.replace("\r", "").replace("\n", "") if ord(ch) >= 32 and ord(ch) != 127)
    base = clean.split("?", 1)[0].split("#", 1)[0] or "/"
    return _sanitize_ext_text(base, max_chars=160)


def _emit_ext_log(level_prefix: str, plugin_id: str, event: str, **fields: object) -> None:
    safe_pid = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(plugin_id or "plugin"))[:40]
    safe_event = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(event or "event"))[:64]
    parts = [f"event={safe_event}"]
    for k, v in fields.items():
        if v is None:
            continue
        clean_k = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(k))
        if not clean_k:
            continue
        if isinstance(v, bool):
            val_s = "true" if v else "false"
        elif isinstance(v, int):
            val_s = str(v)
        else:
            val_s = _sanitize_ext_text(v, max_chars=160)
            if not val_s or any(ch.isspace() or ch in ('"', "=") for ch in val_s):
                val_s = f'"{val_s.replace(chr(34), chr(39))}"'
        parts.append(f"{clean_k}={val_s}")
    line = f"{level_prefix}[xmhub-{safe_pid}] {' '.join(parts)}"
    if len(line) > 512:
        line = line[:511] + "…"
    try:
        if sys.stderr is not None:
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
    except (OSError, ValueError):
        pass


class ThreadedWSGIServer(socketserver.ThreadingMixIn, WSGIServer):
    # Drain already accepted requests before Python runs backend atexit hooks.
    # systemd imposes the overall stop deadline if a request never finishes.
    daemon_threads = False
    timeout = 0.2
    stopping = False

    def set_app(self, application):
        if application is None:
            super().set_app(None)
            return

        def multithreaded_app(environ, start_response):
            # wsgiref.simple_server.WSGIRequestHandler hardcodes multithread=False.
            environ["wsgi.multithread"] = True
            return application(environ, start_response)

        super().set_app(multithreaded_app)

    def verify_request(self, request, client_address):
        return not self.stopping


class UnixServer(ThreadedWSGIServer):
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", 0
        self.setup_environ()

    def get_request(self):
        sock, _ = super().get_request()
        return sock, ("127.0.0.1", 0)


class Request(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass  # Application URLs may contain user data.


class _GuardedStream:
    """Keep the WSGI server's default traceback from exposing an author's exception text."""

    def __init__(self, stream, record):
        self.stream = stream
        self.iterator = None
        self.record = record

    def __iter__(self):
        return self

    def __next__(self):
        try:
            if self.iterator is None:
                self.iterator = iter(self.stream)
            return next(self.iterator)
        except StopIteration:
            raise
        except Exception as exc:
            self.record(exc)
            raise RuntimeError("Plugin response stream failed") from None

    def close(self):
        try:
            close = getattr(self.stream, "close", None)
            if close is not None:
                close()
        except Exception as exc:
            self.record(exc)
            raise RuntimeError("Plugin response close failed") from None


def response(start, status, body, content_type="text/plain; charset=utf-8"):
    start(status, [("Content-Type", content_type), ("Content-Length", str(len(body)))])
    return [body]


def _evaluate_defer_update(defer_update, *, plugin_id: str = "plugin"):
    if defer_update is None:
        return False, ""
    try:
        raw = defer_update()
    except Exception as exc:
        _emit_ext_log("<4>", plugin_id, "defer_update_check_failed", exc_type=type(exc).__name__)
        return True, "插件状态检查异常，暂推迟更新"
    if isinstance(raw, dict):
        defer = bool(raw.get("deferUpdate"))
        reason = str(raw.get("deferReason") or "") if defer else ""
        return defer, reason[:120]
    if isinstance(raw, tuple) and len(raw) >= 2:
        defer = bool(raw[0])
        reason = str(raw[1] or "") if defer else ""
        return defer, reason[:120]
    return bool(raw), ""


def _negotiate_wsgi_response(status_line, headers, result, accept_encoding):
    if _http_delivery is None:
        return headers, result
    try:
        status_code = int(str(status_line)[:3])
    except ValueError:
        return headers, result
    if not all(isinstance(chunk, (bytes, bytearray, memoryview)) for chunk in result):
        return headers, result
    raw_body = b"".join(result)
    content_type = ""
    extra_headers = {}
    vary_parts = []
    has_content_encoding = False
    for key, val in headers:
        lower = key.lower()
        if lower == "content-type" and not content_type:
            content_type = val
        elif lower == "vary":
            vary_parts.append(val)
        elif lower in ("set-cookie", "content-encoding"):
            extra_headers[key] = val
            if lower == "content-encoding":
                has_content_encoding = True
    if vary_parts:
        extra_headers["Vary"] = ", ".join(vary_parts)
    body_out, negotiated = _http_delivery.negotiate_payload_delivery(
        status_code,
        raw_body,
        content_type,
        extra_headers,
        accept_encoding,
    )
    out_headers = list(headers)
    negotiated_vary = None
    negotiated_encoding = None
    for key, val in negotiated.items():
        lower = key.lower()
        if lower == "vary":
            negotiated_vary = val
        elif lower == "content-encoding":
            negotiated_encoding = val
    if negotiated_vary is not None:
        replaced_vary = False
        updated_headers = []
        for key, val in out_headers:
            if key.lower() == "vary":
                if not replaced_vary:
                    updated_headers.append(("Vary", negotiated_vary))
                    replaced_vary = True
            else:
                updated_headers.append((key, val))
        if not replaced_vary:
            updated_headers.append(("Vary", negotiated_vary))
        out_headers = updated_headers
    if negotiated_encoding is not None and not has_content_encoding:
        out_headers.append(("Content-Encoding", negotiated_encoding))
        replaced_len = False
        updated_headers = []
        for key, val in out_headers:
            if key.lower() == "content-length":
                if not replaced_len:
                    updated_headers.append(("Content-Length", str(len(body_out))))
                    replaced_len = True
            else:
                updated_headers.append((key, val))
        if not replaced_len:
            updated_headers.append(("Content-Length", str(len(body_out))))
        out_headers = updated_headers
        return out_headers, [body_out]
    return out_headers, result


def plugin_application(plugin_id, owner, token, ui, backend, *, defer_update=None, resolve_media=None):
    prefix = "/plugin/" + owner + "/" + plugin_id + "/"
    ui_root = Path(ui).resolve()
    ui_root_norm = os.path.normpath(str(ui_root))
    ui_root_prefix = ui_root_norm if ui_root_norm.endswith(os.sep) else ui_root_norm + os.sep
    static_cache = _http_delivery.StaticAssetCache() if _http_delivery is not None else None
    activity_lock = threading.Lock()
    last_user_activity_at = [None]

    def application(environ, start):
        path = environ["PATH_INFO"]
        method = environ["REQUEST_METHOD"]
        if path == "/healthz" and method == "GET":
            defer, reason = _evaluate_defer_update(defer_update, plugin_id=plugin_id)
            with activity_lock:
                last_act = last_user_activity_at[0]
            payload = {
                "ok": True,
                "service": f"xmhub-{plugin_id}",
                "deferUpdate": defer,
                "lastUserActivityAt": int(last_act) if last_act is not None else None,
            }
            if defer and reason:
                payload["deferReason"] = reason
            return response(
                start,
                "200 OK",
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
            )
        # Both gateway paths authenticate the owner and supply only this plugin's token.
        if (environ.get("HTTP_X_XIAOMI_AUTHENTICATED_USER") != owner
                or not any(hmac.compare_digest(environ.get(header, ""), token) for header in
                           ("HTTP_X_XIAOMI_PROXY_TOKEN", "HTTP_X_XIAOMI_LAN_PROXY_TOKEN"))):
            _emit_ext_log(
                "<4>",
                plugin_id,
                "gateway_auth_rejected",
                method=_sanitize_ext_text(method, max_chars=16),
                path=_safe_ext_route(path),
            )
            return response(start, "403 Forbidden", b"Forbidden")
        # Deliberately outside the public /plugin/<owner>/<id>/ namespace.
        if path == "/_xmhub/resolve" and method == "POST" and callable(resolve_media):
            try:
                length = int(environ.get("CONTENT_LENGTH") or "0")
                if not 0 < length <= 128:
                    return response(start, "403 Forbidden", b"Forbidden")
                asset = environ["wsgi.input"].read(length).decode("ascii")
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", asset):
                    return response(start, "403 Forbidden", b"Forbidden")
            except (ValueError, UnicodeDecodeError):
                return response(start, "403 Forbidden", b"Forbidden")
            try:
                value = resolve_media(owner, asset)
            except Exception as exc:
                _emit_ext_log("<4>", plugin_id, "resolve_media_failed", exc_type=type(exc).__name__)
                return response(start, "403 Forbidden", b"Forbidden")
            if (
                not isinstance(value, dict)
                or set(value) != {"path", "version"}
                or not isinstance(value["path"], str)
                or not isinstance(value["version"], str)
            ):
                return response(start, "403 Forbidden", b"Forbidden")
            encoded = json.dumps(value, ensure_ascii=False).encode("utf-8")
            if len(encoded) > 4096:
                return response(start, "403 Forbidden", b"Forbidden")
            with activity_lock:
                last_user_activity_at[0] = time.time()
            return response(start, "200 OK", encoded, "application/json")
        if not path.startswith(prefix):
            return response(start, "404 Not Found", b"Not found")
        route = path[len(prefix):]
        if route in ("", "index.html") or route.startswith("api/"):
            with activity_lock:
                last_user_activity_at[0] = time.time()
        if route.startswith("api/") and backend:
            environ["SCRIPT_NAME"] = prefix.rstrip("/")
            environ["PATH_INFO"] = "/" + route
            environ["REMOTE_USER"] = owner
            accept_encoding = environ.get("HTTP_ACCEPT_ENCODING")
            for name in tuple(environ):
                if name.startswith("HTTP_") and name not in ("HTTP_ACCEPT", "HTTP_ACCEPT_LANGUAGE", "HTTP_ACCEPT_ENCODING"):
                    del environ[name]
            started = [False]
            flushed = [False]
            pending_start = [None]
            real_write = [None]
            error_response_logged = False

            def _flush_start(override_headers=None):
                if flushed[0] or pending_start[0] is None:
                    return real_write[0]
                status_line, hdrs, exc_info = pending_start[0]
                out_headers = hdrs if override_headers is None else override_headers
                flushed[0] = True
                writer = start(status_line, out_headers, exc_info) if exc_info is not None else start(status_line, out_headers)
                real_write[0] = writer
                return writer

            def _deferred_write(data):
                writer = _flush_start()
                if writer is not None:
                    return writer(data)
                return None

            def _tracked_start(status_line, headers, exc_info=None):
                nonlocal error_response_logged
                started[0] = True
                if flushed[0]:
                    result = start(status_line, headers, exc_info) if exc_info is not None else start(status_line, headers)
                    real_write[0] = result
                else:
                    pending_start[0] = (status_line, list(headers), exc_info)
                    result = _deferred_write
                # A handled 5xx is not an exception. Record only its status (not the
                # reason phrase, URL, headers, or body); the author owns business details.
                status_code = status_line[:3]
                if not error_response_logged and re.fullmatch(r"5[0-9]{2}", status_code):
                    error_response_logged = True
                    _emit_ext_log(
                        "<3>", plugin_id, "wsgi_error_response",
                        method=_sanitize_ext_text(method, max_chars=16), status=int(status_code),
                    )
                return result

            def _record_stream_error(exc):
                _emit_ext_log("<3>", plugin_id, "wsgi_stream_failed", exc_type=type(exc).__name__)

            try:
                result = backend(environ, _tracked_start)
                # Preserve normal single-block Content-Length handling for eager responses
                # and negotiate gzip without buffering streaming iterators.
                if type(result) in (list, tuple):
                    if not flushed[0] and pending_start[0] is not None:
                        status_line, hdrs, _ = pending_start[0]
                        if method != "HEAD":
                            hdrs, result = _negotiate_wsgi_response(status_line, hdrs, result, accept_encoding)
                        _flush_start(hdrs)
                    return result
                _flush_start()
                return _GuardedStream(result, _record_stream_error)
            except Exception as exc:
                if started[0]:
                    _record_stream_error(exc)
                    raise RuntimeError("Plugin response failed after start") from None
                _emit_ext_log(
                    "<3>",
                    plugin_id,
                    "wsgi_unhandled_exception",
                    method=_sanitize_ext_text(method, max_chars=16),
                    path=_safe_ext_route(route),
                    exc_type=type(exc).__name__,
                    error=str(exc),
                )
                return response(
                    start,
                    "500 Internal Server Error",
                    json.dumps({"ok": False, "error": "内部服务处理异常，请稍后重试"}, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
        if method not in ("GET", "HEAD"):
            return response(start, "405 Method Not Allowed", b"Method not allowed")
        rel_route = route or "index.html"
        if "\x00" in rel_route:
            return response(start, "404 Not Found", b"Not found")
        joined_norm = os.path.normpath(os.path.join(ui_root_norm, rel_route))
        if not joined_norm.startswith(ui_root_prefix):
            return response(start, "404 Not Found", b"Not found")
        try:
            file = Path(joined_norm).resolve()
            file_norm = os.path.normpath(str(file))
            if not file_norm.startswith(ui_root_prefix):
                return response(start, "404 Not Found", b"Not found")
            st = file.stat()
        except (OSError, ValueError):
            return response(start, "404 Not Found", b"Not found")
        if not stat.S_ISREG(st.st_mode):
            return response(start, "404 Not Found", b"Not found")
        override_ct = "image/png" if file.suffix.lower() == ".png" else None
        if override_ct is not None:
            mime_type = override_ct
        elif _http_delivery is not None:
            mime_type = _http_delivery.guess_static_mime(file)
        else:
            suffix = file.suffix.lower()
            if suffix == ".svg":
                mime_type = "image/svg+xml"
            else:
                mime_type = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
        mime_type = mime_type.replace("\r", "").replace("\n", "")
        tried_cache = False
        if static_cache is not None:
            cache_file_limit = (
                static_cache.max_bytes // 2
                if _http_delivery.is_compressible_content_type(mime_type)
                else static_cache.max_bytes
            )
            if st.st_size <= cache_file_limit:
                tried_cache = True
                asset = static_cache.get(
                    file,
                    content_type=override_ct,
                    max_file_bytes=cache_file_limit,
                )
                if asset is not None:
                    query_string = environ.get("QUERY_STRING", "")
                    raw_path = f"{path}?{query_string}" if query_string else path
                    cache_control = (
                        _http_delivery.IMMUTABLE_CACHE_CONTROL
                        if _http_delivery.version_query_matches(raw_path, asset.sha256_hex)
                        else _http_delivery.REVALIDATE_CACHE_CONTROL
                    )
                    use_gzip = (
                        asset.gzip_bytes is not None
                        and asset.gzip_etag is not None
                        and _http_delivery.accepts_gzip(environ.get("HTTP_ACCEPT_ENCODING"))
                    )
                    selected_etag = asset.gzip_etag if use_gzip else asset.etag
                    if_none_match = environ.get("HTTP_IF_NONE_MATCH")
                    if if_none_match and _http_delivery.etag_matches(if_none_match, selected_etag):
                        start(
                            "304 Not Modified",
                            [
                                ("Cache-Control", cache_control),
                                ("ETag", selected_etag),
                                ("Vary", "Accept-Encoding"),
                                ("X-Content-Type-Options", "nosniff"),
                            ],
                        )
                        return _CloseableBody()
                    body = asset.gzip_bytes if use_gzip else asset.raw_bytes
                    headers = [
                        ("Content-Type", asset.content_type),
                        ("Content-Length", str(len(body))),
                        ("Cache-Control", cache_control),
                        ("ETag", selected_etag),
                        ("Vary", "Accept-Encoding"),
                        ("X-Content-Type-Options", "nosniff"),
                    ]
                    if use_gzip:
                        headers.append(("Content-Encoding", "gzip"))
                    start("200 OK", headers)
                    return _CloseableBody() if method == "HEAD" else _CloseableBody((body,))
        cache_control = (
            _http_delivery.REVALIDATE_CACHE_CONTROL
            if _http_delivery is not None
            else "private, no-cache"
        )
        if method == "HEAD":
            head_st = st
            if tried_cache:
                try:
                    head_st = file.stat()
                except OSError:
                    return response(start, "404 Not Found", b"Not found")
                if not stat.S_ISREG(head_st.st_mode):
                    return response(start, "404 Not Found", b"Not found")
            start(
                "200 OK",
                [
                    ("Content-Type", mime_type),
                    ("Content-Length", str(head_st.st_size)),
                    ("Cache-Control", cache_control),
                    ("X-Content-Type-Options", "nosniff"),
                ],
            )
            return _CloseableBody()
        try:
            fp = file.open("rb")
        except OSError:
            return response(start, "404 Not Found", b"Not found")
        try:
            file_st = os.fstat(fp.fileno())
            if not stat.S_ISREG(file_st.st_mode):
                fp.close()
                return response(start, "404 Not Found", b"Not found")
        except OSError:
            fp.close()
            return response(start, "404 Not Found", b"Not found")
        start(
            "200 OK",
            [
                ("Content-Type", mime_type),
                ("Content-Length", str(file_st.st_size)),
                ("Cache-Control", cache_control),
                ("X-Content-Type-Options", "nosniff"),
            ],
        )
        return FileWrapper(fp)
    return application


def load_backend(root: Path):
    backend_dir = root / "backend"
    if not (backend_dir / "app.py").is_file():
        return None, None, None, None, None
    sys.path.insert(0, str(backend_dir))
    backend_mod = importlib.import_module("app")
    return (
        backend_mod.application,
        getattr(backend_mod, "defer_update", None),
        getattr(backend_mod, "begin_shutdown", None),
        getattr(backend_mod, "shutdown", None),
        getattr(backend_mod, "resolve_media", None),
    )


def run_server(
    plugin_id: str,
    backend_root: Path,
    server_factory,
    *,
    start_log_fields: dict[str, object] | None = None,
    on_started=None,
):
    stopping = False
    server = None

    def request_stop(_signum, _frame):
        # Runs on the serving thread. shutdown() or joining threads here would
        # deadlock. Keep repeated signals harmless while requests/atexit drain.
        nonlocal stopping
        stopping = True
        if server is not None:
            server.stopping = True

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, request_stop)
            except (OSError, ValueError):
                pass

    backend_begin_shutdown = None
    backend_shutdown = None
    began = False
    clean = True

    def begin_shutdown():
        # Called on the serving thread, outside the signal handler and before
        # server_close() joins requests. This hook must only signal cancellation.
        nonlocal began, clean
        if began:
            return
        began = True
        if callable(backend_begin_shutdown):
            try:
                backend_begin_shutdown()
            except Exception as exc:
                clean = False
                _emit_ext_log("<3>", plugin_id, "backend_begin_shutdown_failed", exc_type=type(exc).__name__)

    started = False
    try:
        loaded = load_backend(backend_root)
        backend, defer_update, backend_begin_shutdown, backend_shutdown = loaded[:4]
        resolve_media = loaded[4] if len(loaded) > 4 else None
        if stopping:
            return
        server_ctx = (
            server_factory(backend, defer_update, resolve_media=resolve_media)
            if resolve_media is not None
            else server_factory(backend, defer_update)
        )
        with server_ctx as server:
            try:
                if stopping:
                    return
                _emit_ext_log("<6>", plugin_id, "service_started", **(start_log_fields or {}))
                started = True
                if on_started is not None:
                    on_started(server)
                while not stopping:
                    server.handle_request()
            finally:
                server.stopping = True
                begin_shutdown()
    except KeyboardInterrupt:
        pass  # A platform without a usable signal handler still drains the server.
    finally:
        begin_shutdown()  # Also handles stop during backend initialization.
        # Requests have drained. Close backend state before Python itself waits
        # on executors during interpreter exit. Existing atexit hooks still run.
        if callable(backend_shutdown):
            try:
                if backend_shutdown() is False:
                    clean = False
            except Exception as exc:
                clean = False
                _emit_ext_log("<3>", plugin_id, "backend_shutdown_failed", exc_type=type(exc).__name__)
        if started:
            _emit_ext_log("<6>" if clean else "<4>", plugin_id, "service_stopped", clean=False if not clean else None)


def main():
    program = Path(__file__).resolve().parent
    plugin_id = os.environ["XMHUB_PLUGIN_ID"]
    root = Path(os.environ["XMHUB_PLUGIN_ROOT"])
    socket_path = Path(os.environ["XMHUB_PLUGIN_SOCKET"])
    token = (root / "gateway-proxy-token").read_text(encoding="ascii").strip()
    if not token:
        raise ValueError("Missing plugin gateway token")

    def create_server(backend, defer_update, *, resolve_media=None):
        app = plugin_application(
            plugin_id,
            os.environ["NAS_USER_ID"],
            token,
            program / "ui",
            backend,
            defer_update=defer_update,
            resolve_media=resolve_media,
        )
        if socket_path.is_socket():
            socket_path.unlink()
        UnixServer.address_family = socket.AF_UNIX
        srv = UnixServer(str(socket_path), Request)
        try:
            socket_path.chmod(0o600)
            srv.set_app(app)
        except BaseException:
            srv.server_close()
            raise
        return srv

    run_server(
        plugin_id,
        program,
        create_server,
        start_log_fields={"unix_socket": True},
    )


if __name__ == "__main__":
    main()
