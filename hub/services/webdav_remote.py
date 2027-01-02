"""Publish an owner-enabled HTTPS WebDAV share through DDNS or a single frp TCP proxy."""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from collections.abc import Callable

from shared.plugin_runtime.security import SecurityBoundaryError, atomic_write_private_bytes, atomic_write_private_json, read_private_json

try:
    from shared.plugin_runtime import log_utils as _log_utils
except ImportError:  # pragma: no cover - isolated tests without hub.log_utils
    _log_utils = None


def _log(level: int, event: str, *, persist: bool = False, **fields: Any) -> None:
    if _log_utils is None:
        return
    try:
        logger = _log_utils.get_service_logger("webdav")
        _log_utils.log_event(logger, level, event, persist=persist, **fields)
    except Exception:
        pass


def _invalid(message: str) -> SecurityBoundaryError:
    return SecurityBoundaryError("INVALID_WEBDAV_REMOTE", message, 400)


def _host(value: Any) -> str:
    if not isinstance(value, str):
        raise _invalid("请输入域名或 IP 地址。")
    value = value.strip().lower().rstrip(".")
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        pass
    if not value or len(value) > 253 or not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in value.split(".")
    ):
        raise _invalid("域名只能包含有效的 DNS 标签，请去掉协议、端口和路径。")
    return value


def _port(value: Any) -> int:
    if type(value) is not int or not 1 <= value <= 65535:
        raise _invalid("端口必须是 1 到 65535 之间的整数。")
    return value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request(url: str, *, token: str = "", method: str = "GET", data: dict | None = None) -> bytes:
    headers = {"User-Agent": "Xiaomi-NAS-WebDAV"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, headers=headers, method=method,
                                     data=json.dumps(data).encode() if data is not None else None)
    with urllib.request.build_opener(_NoRedirect).open(request, timeout=8) as response:
        return response.read(65536)


def _public_ip(family: str) -> str:
    if family == "ipv4":
        addr = ipaddress.IPv4Address(_request("https://api.ipify.org").decode().strip())
    else:
        # A route lookup selects the NAS address actually used on its IPv6 uplink.
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as sock:
            sock.connect(("2606:4700:4700::1111", 53))
            addr = ipaddress.IPv6Address(sock.getsockname()[0])
    if not addr.is_global:
        raise RuntimeError("没有可用于该记录的公网地址，请检查 NAS 的网络和地址类型。")
    return str(addr)


def _update_ddns(cfg: dict) -> None:
    address = _public_ip(cfg["family"])
    host = cfg["publicHost"]
    token = cfg["token"]
    if cfg["provider"] == "duckdns":
        query = urllib.parse.urlencode({"domains": host.split(".")[0], "token": token, "ip": address})
        if _request("https://www.duckdns.org/update?" + query).strip() != b"OK":
            raise RuntimeError("Duck DNS 拒绝更新，请核对已注册的子域名和令牌。")
        return

    base = f"https://api.cloudflare.com/client/v4/zones/{cfg['zoneId']}/dns_records"
    record_type = "A" if cfg["family"] == "ipv4" else "AAAA"
    query = urllib.parse.urlencode({"type": record_type, "name": host})
    listing = json.loads(_request(base + "?" + query, token=token))
    if listing.get("success") is not True:
        raise RuntimeError("Cloudflare 拒绝读取 DNS 记录，请检查区域 ID 和令牌权限。")
    records = listing["result"]
    if len(records) > 1 or (records and records[0].get("proxied")):
        raise RuntimeError("请为 WebDAV 使用独立的 DNS only 域名，同一类型最多保留一条记录。")
    if records and records[0]["content"] == address:
        return
    if records:
        url, method, body = base + "/" + records[0]["id"], "PATCH", {"content": address}
    else:
        url, method, body = base, "POST", {"type": record_type, "name": host, "content": address, "proxied": False, "ttl": 1}
    if json.loads(_request(url, token=token, method=method, data=body)).get("success") is not True:
        raise RuntimeError("Cloudflare 拒绝写入 DNS 记录，请核对令牌的 DNS 编辑权限。")


def _verify_share_certificate(share: dict, host: str) -> None:
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_verify_locations(cadata=share.get("trustCertificatePem") or share["certificatePem"])
    ctx.verify_flags |= getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)
    with socket.create_connection(("127.0.0.1", share["port"]), timeout=2) as sock:
        with ctx.wrap_socket(sock, server_hostname=host):
            pass


class WebdavRemote:
    def __init__(self, state_dir: Path, frpc_bin: str, share_status: Callable[[], dict]):
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / "webdav-remote.json"
        self.frpc_bin = str(frpc_bin)
        self.share_status = share_status
        self._lock = threading.RLock()
        self._cfg = {
            "mode": "off", "provider": "duckdns", "family": "ipv4", "publicHost": "", "publicPort": 443,
            "zoneId": "", "serverHost": "", "serverPort": 7000, "token": "", "tokenScope": [],
            **read_private_json(self.path, default={}, max_bytes=16 * 1024),
        }
        self._status = "off" if self._cfg["mode"] == "off" else "waiting"
        self._message = ""
        self._updated = 0
        self._epoch = 0
        self._retry_at = 0.0
        self._closed = False
        self._publishing = False
        self._local_port = 0
        self._proc: subprocess.Popen | None = None

    def status(self) -> dict:
        with self._lock:
            public = {k: v for k, v in self._cfg.items() if k not in ("token", "tokenScope")}
            host = public["publicHost"]
            if ":" in host:
                host = f"[{host}]"
            port = public["publicPort"]
            return {**public, "hasToken": bool(self._cfg["token"]), "status": self._status,
                    "message": self._message, "updatedAt": self._updated,
                    "url": (f"https://{host}" + (f":{port}" if port != 443 else "") + "/")
                           if public["mode"] != "off" and host else ""}

    def configure(self, body: dict) -> dict:
        mode = body.get("mode")
        if mode not in ("off", "ddns", "frp"):
            raise _invalid("请选择关闭、DDNS 或 frp。")
        with self._lock:
            cfg = {**self._cfg, "mode": mode}
            if mode != "off":
                cfg["publicHost"] = _host(body.get("publicHost", cfg["publicHost"]))
                cfg["publicPort"] = _port(body.get("publicPort", cfg["publicPort"]))
                if mode == "ddns":
                    cfg["provider"] = body.get("provider", cfg["provider"])
                    cfg["family"] = body.get("family", cfg["family"])
                    if cfg["family"] not in ("ipv4", "ipv6") or cfg["provider"] not in ("duckdns", "cloudflare"):
                        raise _invalid("请选择支持的 DDNS 服务商和地址类型。")
                    if cfg["provider"] == "duckdns":
                        if not re.fullmatch(r"[a-z0-9-]+\.duckdns\.org", cfg["publicHost"]):
                            raise _invalid("请输入在 Duck DNS 注册的完整子域名。")
                    else:
                        zone = body.get("zoneId", cfg["zoneId"])
                        if not isinstance(zone, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", zone):
                            raise _invalid("请输入 Cloudflare 区域的 32 位 Zone ID。")
                        cfg["zoneId"] = zone.lower()
                    scope = [mode, cfg["provider"], cfg["publicHost"]]
                else:
                    cfg["serverHost"] = _host(body.get("serverHost", cfg["serverHost"]))
                    cfg["serverPort"] = _port(body.get("serverPort", cfg["serverPort"]))
                    scope = [mode, cfg["serverHost"], cfg["serverPort"]]
                token = body.get("token", "")
                if not isinstance(token, str) or len(token) > 4096 or any(ord(ch) < 32 for ch in token):
                    raise _invalid("令牌格式无效。")
                if not token and (scope != cfg["tokenScope"] or not cfg["token"]):
                    raise _invalid("请填写当前服务的令牌。")
                cfg.update(token=token or cfg["token"], tokenScope=scope)
            atomic_write_private_json(self.path, cfg)
            self.suspend()
            self._cfg = cfg
            self._status = "off" if mode == "off" else "waiting"
            self._message = ""
            self._updated = 0
        self.tick()
        return self.status()

    def suspend(self) -> None:
        with self._lock:
            self._epoch += 1
            self._retry_at = 0.0
            self._publishing = False
            self._local_port = 0
            proc, self._proc = self._proc, None
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
            if self._cfg["mode"] != "off":
                self._status, self._message = "waiting", "等待局域网 HTTPS 共享启动。"

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self.suspend()

    def tick(self) -> None:
        with self._lock:
            if self._closed or self._cfg["mode"] == "off":
                return
            share = self.share_status()
            if not share.get("running"):
                if self._local_port:
                    self.suspend()
                self._status, self._message = "waiting", "请先在局域网共享中启用 HTTPS 服务。"
                return
            if self._local_port and self._local_port != share["port"]:
                self.suspend()
            self._local_port = share["port"]
            if self._proc is not None:
                if self._proc.poll() is None:
                    return
                self._proc = None
                self._status, self._message = "error", "frpc 已退出，30 秒后重试。请检查 frps 地址、端口和令牌。"
                self._retry_at = time.monotonic() + 30
            if self._publishing or time.monotonic() < self._retry_at:
                return
            self._publishing = True
            self._status = "updating" if self._cfg["mode"] == "ddns" else "connecting"
            self._message = ""
            try:
                threading.Thread(target=self._publish, args=(self._epoch, self._cfg.copy(), share),
                                 daemon=True, name="webdav-remote").start()
            except (RuntimeError, OSError):
                self._publishing = False
                self._status, self._message = "error", "远程发布暂时无法启动，30 秒后重试。"
                self._retry_at = time.monotonic() + 30

    def _publish(self, epoch: int, cfg: dict, share: dict) -> None:
        try:
            _verify_share_certificate(share, cfg["publicHost"])
            with self._lock:
                if epoch != self._epoch:
                    return
                if cfg["mode"] == "frp":
                    self._start_frpc(cfg, share["port"])
                    return
            _update_ddns(cfg)
            with self._lock:
                if epoch == self._epoch:
                    self._status, self._message = "published", "DNS 记录已更新，约 5 分钟后再次检查。"
                    self._retry_at = time.monotonic() + 300
                    self._updated = int(time.time())
        except (ValueError, KeyError, OSError, RuntimeError) as exc:
            if isinstance(exc, ssl.SSLError):
                message = "HTTPS 证书验证失败，请在局域网共享中导入匹配对外域名的有效证书链和私钥。"
            elif isinstance(exc, urllib.error.HTTPError):
                message = f"DDNS 服务返回 HTTP {exc.code}，请检查账户权限与网络。"
            elif isinstance(exc, RuntimeError):
                message = str(exc)
            else:
                message = "远程访问启动失败，请检查本地 HTTPS 服务、外网连接、所选地址类型及插件安装。"
            with self._lock:
                if epoch == self._epoch:
                    self._status, self._message = "error", message
                    self._retry_at = time.monotonic() + 30
            _log(
                logging.WARNING,
                "webdav_remote_error",
                mode=cfg.get("mode"),
                exc_type=type(exc).__name__,
                http_status=exc.code if isinstance(exc, urllib.error.HTTPError) else None,
            )
        finally:
            with self._lock:
                if epoch == self._epoch:
                    self._publishing = False

    def _start_frpc(self, cfg: dict, local_port: int) -> None:
        token_path = self.state_dir / "webdav-frpc.token"
        config_path = self.state_dir / "webdav-frpc.json"
        atomic_write_private_bytes(token_path, cfg["token"].encode())
        atomic_write_private_json(config_path, {
            "serverAddr": cfg["serverHost"], "serverPort": cfg["serverPort"], "loginFailExit": True,
            "auth": {"method": "token", "tokenSource": {"type": "file", "file": {"path": str(token_path)}}},
            "transport": {"tls": {"enable": True}}, "log": {"to": "console", "disablePrintColor": True},
            "proxies": [{"name": f"nas-webdav-{cfg['publicPort']}", "type": "tcp", "localIP": "127.0.0.1",
                         "localPort": local_port, "remotePort": cfg["publicPort"]}],
        })
        proc = subprocess.Popen([self.frpc_bin, "-c", str(config_path)], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self._proc = proc
        _log(logging.INFO, "webdav_frpc_started", persist=True, public_port=cfg["publicPort"])
        threading.Thread(target=self._read_frpc, args=(proc,), name="webdav-frpc-status", daemon=True).start()

    def _read_frpc(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        with proc.stdout as logs:
            for line in logs:
                log_payload: tuple[int, str, bool, dict[str, Any]] | None = None
                with self._lock:
                    if proc is not self._proc:
                        return
                    if b"start proxy success" in line:
                        self._status, self._message = "connected", "frps 已接受文件服务端口。"
                        self._updated = int(time.time())
                        log_payload = (logging.INFO, "webdav_frpc_connected", True, {})
                    elif b"start error" in line:
                        self._status, self._message = "error", "frps 拒绝开放端口，请检查端口占用和允许范围。"
                        log_payload = (logging.WARNING, "webdav_frpc_error", False, {"reason": "port_rejected"})
                    elif b"try to connect" in line or b"reconnect" in line or b"control writer is closing" in line:
                        self._status, self._message = "connecting", "正在连接 frps。"
                        log_payload = (logging.WARNING, "webdav_frpc_reconnecting", False, {})
                if log_payload is not None:
                    _log(log_payload[0], log_payload[1], persist=log_payload[2], **log_payload[3])
