"""Loopback HTTP server for the unified Xiaomi NAS Plugin Hub UI."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import secrets
import threading
import time
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .installer import HubError, HubInstaller


HUB_DIR = Path(__file__).resolve().parent
WEB_DIR = HUB_DIR / "web"
COOKIE_NAME = "xiaomi_plugin_hub_session"
SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
MUTATION_LOCK = threading.Lock()


class HubWebServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        installer: HubInstaller,
        admin_secret: str,
        dev: bool = False,
        base_path: str = "/",
    ) -> None:
        self.installer = installer
        self.dev = dev
        self.base_path = base_path
        self.secret_key = hashlib.sha256(admin_secret.encode("utf-8")).digest()
        super().__init__(address, HubRequestHandler)


class HubRequestHandler(BaseHTTPRequestHandler):
    server_version = "XiaomiNASPluginHub/1.0"

    @property
    def hub_server(self) -> HubWebServer:
        return self.server  # type: ignore[return-value]

    def log_message(self, format_str: str, *args: Any) -> None:
        return

    def _send_bytes(
        self,
        status: int,
        payload: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'",
        )
        for header_name, header_val in (extra_headers or {}).items():
            self.send_header(header_name, header_val)
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(
        self,
        status: int,
        data: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", extra_headers)

    def _sign_text(self, value: str) -> str:
        return hmac.new(self.hub_server.secret_key, value.encode("ascii"), hashlib.sha256).hexdigest()

    def _issue_session(self) -> tuple[str, str]:
        expires = int(time.time()) + SESSION_TTL_SECONDS
        body = f"{expires}.{secrets.token_urlsafe(24)}"
        token = f"{body}.{self._sign_text(body)}"
        csrf = self._sign_text(f"csrf:{token}")
        return token, csrf

    def _extract_session_token(self) -> str | None:
        hdr = self.headers.get("X-Hub-Session", "").strip()
        if hdr:
            return hdr
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        morsel = cookie.get(COOKIE_NAME)
        return morsel.value if morsel else None

    def _verify_session(self) -> dict[str, Any] | None:
        token = self._extract_session_token()
        if not token or len(token) > 256:
            return None
        try:
            body, sig = token.rsplit(".", 1)
            expires_str, _nonce = body.split(".", 1)
            expires = int(expires_str)
        except (ValueError, TypeError):
            return None
        if expires < int(time.time()):
            return None
        if not secrets.compare_digest(self._sign_text(body), sig):
            return None
        return {
            "token": token,
            "csrf": self._sign_text(f"csrf:{token}"),
            "expires": expires,
        }

    def _is_trusted_client(self) -> bool:
        if self.hub_server.dev:
            return True
        if self.headers.get("X-Xiaomi-Client-Verify", "").upper() == "SUCCESS":
            return True
        real_ip = self.headers.get("X-Real-IP", "").strip()
        if real_ip:
            try:
                return ipaddress.ip_address(real_ip).is_loopback
            except ValueError:
                return False
        try:
            return ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            return False

    def _require_auth(self, mutate: bool = False) -> dict[str, Any] | None:
        sess = self._verify_session()
        if sess is None:
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": "请从小米智能存储客户端重新打开插件中心"},
            )
            return None
        if mutate:
            provided_csrf = self.headers.get("X-CSRF-Token", "").strip()
            if not secrets.compare_digest(str(sess["csrf"]), provided_csrf):
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "error": "安全令牌已失效，请刷新页面后重试"},
                )
                return None
        return sess

    def _resolve_static(self, base_dir: Path, rel_url: str) -> Path | None:
        candidate = (base_dir / unquote(rel_url).lstrip("/")).resolve()
        try:
            candidate.relative_to(base_dir.resolve())
        except ValueError:
            return None
        return candidate if candidate.is_file() else None

    def _serve_index_html(self) -> None:
        sess = self._verify_session()
        new_token: str | None = None
        if sess is None and self._is_trusted_client():
            new_token, csrf = self._issue_session()
            sess = {"token": new_token, "csrf": csrf}
        csrf_val = str(sess["csrf"]) if sess else ""
        sess_val = str(sess["token"]) if sess else ""
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        html = html.replace("__CSRF_TOKEN__", csrf_val).replace("__SESSION_TOKEN__", sess_val)
        headers: dict[str, str] = {}
        if new_token:
            secure_flag = "" if self.hub_server.dev else "; Secure"
            cookie_path = "/" if self.hub_server.dev else self.hub_server.base_path
            headers["Set-Cookie"] = (
                f"{COOKIE_NAME}={new_token}; Path={cookie_path}; HttpOnly; SameSite=Strict{secure_flag}; Max-Age={SESSION_TTL_SECONDS}"
            )
        self._send_bytes(HTTPStatus.OK, html.encode("utf-8"), "text/html; charset=utf-8", headers)

    def do_GET(self) -> None:
        req_path = urlparse(self.path).path
        if req_path in ("/", "/index.html"):
            self._serve_index_html()
            return
        if req_path == "/healthz":
            self._send_json(HTTPStatus.OK, {"ok": True, "service": "xiaomi-nas-plugin-hub"})
            return
        if req_path == "/api/status":
            if not self._require_auth(mutate=False):
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "service": "xiaomi-nas-plugin-hub",
                    "mode": "preview" if self.hub_server.dev else "active",
                },
            )
            return
        if req_path == "/api/catalog":
            if not self._require_auth(mutate=False):
                return
            try:
                status_data = self.hub_server.installer.catalog_status()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "preview": self.hub_server.dev,
                        "catalog": status_data,
                    },
                )
            except HubError as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
            return

        if req_path.startswith("/catalog/icons/"):
            target = self._resolve_static(
                self.hub_server.installer.catalog_dir,
                req_path.removeprefix("/catalog/"),
            )
        else:
            target = self._resolve_static(WEB_DIR, req_path)

        if target is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self._send_bytes(HTTPStatus.OK, target.read_bytes(), mime)

    def do_POST(self) -> None:
        req_path = urlparse(self.path).path
        if req_path not in ("/api/install", "/api/uninstall"):
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        if not self._require_auth(mutate=True):
            return
        if self.hub_server.dev:
            self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "预览模式不执行安装或卸载"})
            return
        try:
            content_len = int(self.headers.get("Content-Length", "0"))
            if content_len <= 0 or content_len > 4096:
                raise HubError("Invalid request body length")
            body = json.loads(self.rfile.read(content_len))
            if not isinstance(body, dict) or not isinstance(body.get("id"), str):
                raise HubError("Request body must provide string field 'id'")
            pkg_id = body["id"].strip()
            if not MUTATION_LOCK.acquire(blocking=False):
                raise HubError("另一个插件操作正在进行，请稍候")
            try:
                if req_path == "/api/install":
                    res = self.hub_server.installer.install(pkg_id)
                else:
                    res = self.hub_server.installer.uninstall(pkg_id)
            finally:
                MUTATION_LOCK.release()
            self._send_json(HTTPStatus.OK, res)
        except HubError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": f"操作异常：{exc}"})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Xiaomi NAS Plugin Hub web service")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "18119")))
    parser.add_argument("--user-id", default=os.environ.get("NAS_USER_ID", "u10001"))
    parser.add_argument(
        "--catalog-dir",
        type=Path,
        default=Path(os.environ.get("CATALOG_DIR", "/data/plugin/plugin-hub/catalog")),
    )
    parser.add_argument(
        "--public-key",
        type=Path,
        default=Path(
            os.environ.get("PUBLIC_KEY", "/data/plugin/plugin-hub/catalog/repository-public.pem")
        ),
    )
    parser.add_argument("--root", type=Path, default=Path(os.environ.get("NAS_ROOT", "/")))
    parser.add_argument(
        "--admin-token-file",
        type=Path,
        default=Path(os.environ.get("ADMIN_TOKEN_FILE", "/data/plugin/plugin-hub/admin-token")),
    )
    parser.add_argument("--dev", action="store_true", help="Run in local read-only preview mode")
    args = parser.parse_args(argv)

    installer = HubInstaller(
        catalog_dir=args.catalog_dir,
        public_key=args.public_key,
        user_id=args.user_id,
        root=args.root,
        execute_system=not args.dev,
    )
    if args.dev:
        secret = "dev-preview-secret-do-not-use-in-production"
    else:
        secret = args.admin_token_file.read_text(encoding="utf-8").strip()
        if len(secret) < 20:
            raise SystemExit("Admin token file is too short")

    srv = HubWebServer((args.host, args.port), installer=installer, admin_secret=secret, dev=args.dev)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
