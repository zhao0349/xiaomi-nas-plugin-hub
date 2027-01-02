"""Owner-configured HTTPS WebDAV listener, independent of the management socket."""

from __future__ import annotations

import base64
import contextlib
import http.client
import ipaddress
import logging
import os
import re
import secrets
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from shared.plugin_runtime.security import (
    DataPoolSandbox, SecurityBoundaryError, atomic_write_private_json, read_private_json,
    resolve_data_owner_identity,
)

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
    return SecurityBoundaryError("INVALID_WEBDAV_SHARE", message, 400)


def _lan_host() -> str:
    # UDP connect performs a route lookup without sending a datagram.
    for family, destination in ((socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "2001:db8::1")):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as sock:
                sock.connect((destination, 9))
                return str(sock.getsockname()[0])
        except OSError:
            pass
    return socket.gethostname()


def _openssl(args: list[str], cwd: Path) -> None:
    binary = "/usr/bin/openssl" if os.name == "posix" else "openssl"
    result = subprocess.run([binary, *args], cwd=cwd, capture_output=True, timeout=20,
                            stdin=subprocess.DEVNULL, check=False)
    if result.returncode:
        raise _invalid("无法生成局域网 HTTPS 证书，请检查插件状态目录或导入自己的证书。")


def _lan_certificate(previous: dict, host: str, state_dir: Path) -> dict:
    if previous.get("host") == host and previous.get("renewAfter", 0) > time.time():
        return previous
    with tempfile.TemporaryDirectory(dir=state_dir) as temp:
        work = Path(temp)
        if previous.get("ca") and previous.get("caKey"):
            (work / "ca.pem").write_text(previous["ca"], encoding="ascii")
            (work / "ca.key").write_text(previous["caKey"], encoding="ascii")
        else:
            _openssl(["req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                      "-nodes", "-days", "3650", "-subj", "/CN=Xiaomi NAS WebDAV Local CA",
                      "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
                      "-addext", "subjectKeyIdentifier=hash",
                      "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-out", "ca.pem",
                      "-keyout", "ca.key"], work)
        entries = ["DNS:localhost", "IP:127.0.0.1", "IP:::1"]
        for candidate in dict.fromkeys([host, socket.gethostname()]):
            try:
                entries.append("IP:" + str(ipaddress.ip_address(candidate)))
            except ValueError:
                if re.fullmatch(r"[a-zA-Z0-9.-]{1,253}", candidate):
                    entries.append("DNS:" + candidate)
        (work / "extensions").write_text(
            "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
            "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n"
            "extendedKeyUsage=serverAuth\nsubjectAltName=" + ",".join(dict.fromkeys(entries)) + "\n",
            encoding="ascii",
        )
        _openssl(["req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                  "-nodes", "-subj", "/CN=Xiaomi NAS WebDAV", "-keyout", "server.key",
                  "-out", "request"], work)
        _openssl(["x509", "-req", "-in", "request", "-CA", "ca.pem", "-CAkey", "ca.key",
                  "-set_serial", "0x" + secrets.token_hex(16), "-days", "365", "-sha256",
                  "-extfile", "extensions", "-out", "server.pem"], work)
        return {
            "host": host, "renewAfter": time.time() + 330 * 86400,
            "ca": (work / "ca.pem").read_text("ascii"), "caKey": (work / "ca.key").read_text("ascii"),
            "cert": (work / "server.pem").read_text("ascii"), "key": (work / "server.key").read_text("ascii"),
        }


class WebdavShare:
    def __init__(self, state_dir: Path, sandbox: DataPoolSandbox, rclone_bin: str) -> None:
        self.state_dir = state_dir
        self.path = state_dir / "webdav-share.json"
        self.sandbox = sandbox
        self.rclone_bin = rclone_bin
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._error = ""
        self._host = ""
        self._retry_at = 0.0
        saved_config = read_private_json(self.path, default={}, max_bytes=128 * 1024)
        if not isinstance(saved_config, dict):
            saved_config = {}
            self._error = "共享配置损坏，请重新配置后启用。"
        self._config = {
            "enabled": False, "directory": "", "username": "", "password": "",
            "readOnly": True, "port": 5006, "certificateMode": "selfSigned",
            "customCert": "", "customKey": "", "localTLS": {},
            **saved_config,
        }

    def status(self) -> dict:
        with self._lock:
            c = self._config
            running = self._proc is not None and self._proc.poll() is None
            if self._proc is not None and not running:
                self._error = "共享服务已退出，请检查目录与端口后重新启用。"
            public = {k: c[k] for k in ("enabled", "directory", "username", "readOnly", "port", "certificateMode")}
            host = f"[{self._host}]" if ":" in self._host else self._host
            return {
                **public, "running": running, "error": self._error, "hasPassword": bool(c["password"]),
                "sandboxRoot": self.sandbox.default_logical_root,
                "address": f"https://{host}:{c['port']}/" if running else "",
                "certificatePem": c["customCert"] if c["certificateMode"] == "custom" else c["localTLS"].get("cert", ""),
                "trustCertificatePem": c["localTLS"].get("ca", "") if c["certificateMode"] == "selfSigned" else "",
            }

    def _settings(self, body: dict) -> dict:
        c = self._config.copy()
        for key in ("enabled", "readOnly"):
            if key in body:
                if type(body[key]) is not bool:
                    raise _invalid("启用和只读开关必须为布尔值。")
                c[key] = body[key]
        if "port" in body:
            if type(body["port"]) is not int or not 1024 <= body["port"] <= 65535:
                raise _invalid("端口必须是 1024 到 65535 之间的整数。")
            c["port"] = body["port"]
        for key in ("username", "password", "directory", "certificateMode", "certificatePem", "privateKeyPem"):
            if key in body and not isinstance(body[key], str):
                raise _invalid("共享账号、目录和证书必须使用文本。")
        if "username" in body:
            c["username"] = body["username"].strip()
        if body.get("password"):
            c["password"] = body["password"]
        if "directory" in body:
            c["directory"] = body["directory"].strip()
        if "certificateMode" in body:
            c["certificateMode"] = body["certificateMode"]
        if c["certificateMode"] not in ("custom", "selfSigned"):
            raise _invalid("请选择自动生成证书或导入域名证书。")
        if body.get("certificatePem") or body.get("privateKeyPem"):
            cert, key = body.get("certificatePem", "").strip(), body.get("privateKeyPem", "").strip()
            if (not cert.startswith("-----BEGIN CERTIFICATE-----") or not key or
                    not cert.isascii() or not key.isascii() or len(cert) + len(key) > 56000):
                raise _invalid("请同时填写 PEM 格式的证书链和未加密的私钥。")
            if not re.fullmatch(r"(?:-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+"
                                r"-----END CERTIFICATE-----\s*)+", cert):
                raise _invalid("证书链只可包含 PEM 证书，私钥请填入单独的私钥栏。")
            with tempfile.TemporaryDirectory(dir=self.state_dir) as temp:
                cert_path, key_path = Path(temp) / "cert", Path(temp) / "key"
                cert_path.write_text(cert, encoding="ascii")
                key_path.write_text(key, encoding="ascii")
                try:
                    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert_path, key_path, password=lambda: "")
                except (ssl.SSLError, ValueError, OSError) as exc:
                    raise _invalid("证书与私钥无效或不匹配，请导入配对的 PEM 证书链和未加密私钥。") from exc
            c["customCert"], c["customKey"] = cert, key
        if c["enabled"]:
            if not c["username"] or len(c["username"]) > 128 or ":" in c["username"] or any(
                    ord(ch) < 32 or ord(ch) == 127 for ch in c["username"]):
                raise _invalid("请输入有效的 WebDAV 用户名，不能包含冒号或控制字符。")
            if not c["password"] or len(c["password"]) > 1024 or "\x00" in c["password"]:
                raise _invalid("请设置独立的 WebDAV 密码（最多 1024 个字符）。")
            if not c["directory"]:
                raise _invalid("请选择机主数据区内已有的子目录。")
            if c["certificateMode"] == "custom" and not c["customKey"]:
                raise _invalid("请导入与访问域名匹配的证书链和私钥。")
        return c

    def _directory(self, c: dict) -> Path:
        logical, path = self.sandbox.require_existing_host_dir(c["directory"])
        if logical == self.sandbox.default_logical_root:
            raise _invalid("请选择机主数据区内的子目录。")
        c["directory"] = logical
        return path

    def _prepare_tls(self, c: dict) -> tuple[str, str]:
        self._host = _lan_host()
        if c["certificateMode"] == "selfSigned":
            c["localTLS"] = _lan_certificate(c["localTLS"], self._host, self.state_dir)
            return c["localTLS"]["cert"], c["localTLS"]["key"]
        return c["customCert"], c["customKey"]

    @staticmethod
    def _probe(port: int, cert: str, c: dict) -> bool:
        # Pin the exact leaf before sending credentials to a newly bound local listener.
        expected = ssl.PEM_cert_to_DER_cert(cert.split("-----END CERTIFICATE-----", 1)[0] + "-----END CERTIFICATE-----")
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.check_hostname = False
        tls.verify_mode = ssl.CERT_NONE
        conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=1, context=tls)
        try:
            conn.connect()
            if conn.sock.getpeercert(binary_form=True) != expected:
                return False
            userpass = (c["username"] + ":" + c["password"]).encode("utf-8")
            conn.request("PROPFIND", "/", headers={"Depth": "0", "Authorization":
                         "Basic " + base64.b64encode(userpass).decode("ascii")})
            return conn.getresponse().status == 207
        except (OSError, http.client.HTTPException):
            return False
        finally:
            conn.close()

    def _launch(self, c: dict, directory: Path, cert: str, key: str) -> None:
        kwargs: dict[str, Any] = {}
        owner = resolve_data_owner_identity(self.sandbox.data_root) if os.name == "posix" else None
        if os.name == "posix" and owner is None:
            raise SecurityBoundaryError("DATA_POOL_OWNER_UNKNOWN", "无法确定共享目录的机主账号与用户组。", 409)
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("RCLONE_", "LISTEN_"))}
        env.update(RCLONE_USER=c["username"], RCLONE_PASS=c["password"])
        with tempfile.TemporaryDirectory(dir=self.state_dir) as temp, contextlib.ExitStack() as handles:
            paths = [Path(temp) / "cert.pem", Path(temp) / "key.pem"]
            for p, pem in zip(paths, (cert, key)):
                p.write_bytes(pem.encode("ascii"))
            target = str(directory)
            args_paths = [str(p) for p in paths]
            if owner is not None:
                uid, gid, groups = owner
                # Keep private state untraversable to the file-service account. The inherited
                # read descriptors give it only the TLS pair and the selected directory inode.
                descriptors = []
                for p in paths:
                    fp = handles.enter_context(p.open("rb"))
                    os.fchown(fp.fileno(), uid, gid)
                    os.fchmod(fp.fileno(), 0o400)
                    descriptors.append(fp.fileno())
                args_paths = [f"/proc/self/fd/{fd}" for fd in descriptors]
                root_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                handles.callback(os.close, root_fd)
                target = f"/proc/self/fd/{root_fd}"
                kwargs.update(user=uid, group=gid, extra_groups=groups, umask=0o007,
                              pass_fds=(*descriptors, root_fd))
            args = [self.rclone_bin, "--config", "" if os.name == "nt" else os.devnull, "serve", "webdav", target,
                    "--addr", f":{c['port']}", "--cert", args_paths[0], "--key", args_paths[1],
                    "--min-tls-version", "tls1.2", "--dir-cache-time", "2s", "--disable-zip"]
            if c["readOnly"]:
                args.append("--read-only")
            with socket.socket() as port_check:
                port_check.settimeout(.3)
                if port_check.connect_ex(("127.0.0.1", c["port"])) == 0:
                    raise SecurityBoundaryError("WEBDAV_SHARE_PORT_BUSY", "所选 HTTPS 端口已被占用，请更换端口。", 409)
            self._proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL, env=env, **kwargs)
            deadline = time.monotonic() + 7
            while self._proc.poll() is None and time.monotonic() < deadline:
                if self._probe(c["port"], cert, c) and self._proc.poll() is None:
                    _log(
                        logging.INFO,
                        "webdav_share_started",
                        persist=True,
                        port=c["port"],
                        read_only=bool(c["readOnly"]),
                    )
                    return
                time.sleep(.1)
            raise SecurityBoundaryError("WEBDAV_SHARE_START_FAILED",
                                       "HTTPS 共享启动失败，请检查端口占用、目录权限和 rclone 安装。", 409)

    def _apply(self, c: dict) -> dict:
        self._retry_at = time.monotonic() + 30
        previous = self._config.copy()
        was_listening = self._proc is not None and self._proc.poll() is None
        if c["enabled"]:
            directory = self._directory(c)
            cert, key = self._prepare_tls(c)
        if c != self._config:
            atomic_write_private_json(self.path, c)
        was_running = self._proc is not None
        self.close()
        self._config = c
        self._error = ""
        if c["enabled"]:
            try:
                self._launch(c, directory, cert, key)
            except (SecurityBoundaryError, OSError, ValueError, subprocess.SubprocessError) as exc:
                fields = {}
                if getattr(exc, "code", None) == "WEBDAV_SHARE_START_FAILED" and self._proc is not None:
                    rc = self._proc.poll()  # Capture before close() terminates an unready child.
                    fields = {"reason": "child_exit" if rc is not None else "probe_timeout", "rc": rc}
                self.close()
                self._error = str(exc)
                _log(
                    logging.WARNING,
                    "webdav_share_error",
                    error_code=getattr(exc, "code", None),
                    exc_type=type(exc).__name__,
                    stage="start",
                    error=str(exc),
                    **fields,
                )
                if was_listening and c != previous:
                    failed_message = self._error
                    try:
                        # Restore the saved intent before checking a directory or TLS
                        # pair that may have become temporarily unavailable.
                        atomic_write_private_json(self.path, previous)
                    except (SecurityBoundaryError, OSError, ValueError) as rollback_exc:
                        self._error = failed_message + "；恢复原共享配置失败，请重新配置。"
                        _log(logging.WARNING, "webdav_share_rollback_save_failed",
                             exc_type=type(rollback_exc).__name__)
                    else:
                        self._config = previous
                        try:
                            self._apply(previous.copy())
                        except (SecurityBoundaryError, OSError, ValueError, subprocess.SubprocessError):
                            self._error = "新配置启动失败，原共享已恢复为待启动：" + failed_message
                        else:
                            if self._proc is not None and self._proc.poll() is None:
                                self._error = "新配置启动失败，已恢复原共享：" + failed_message
                            else:
                                self._error = "新配置启动失败，原共享已恢复为待启动：" + failed_message
        elif was_running:
            _log(logging.INFO, "webdav_share_stopped", persist=True)
        return self.status()

    def configure(self, body: dict) -> dict:
        with self._lock:
            return self._apply(self._settings(body))

    def restore(self) -> None:
        with self._lock:
            if self._config["enabled"]:
                try:
                    self._apply(self._settings({}))
                except (SecurityBoundaryError, OSError, ValueError, subprocess.SubprocessError) as exc:
                    self._error = str(exc)
                    _log(
                        logging.WARNING,
                        "webdav_share_restore_failed",
                        error_code=getattr(exc, "code", None),
                        exc_type=type(exc).__name__,
                    )

    def tick(self) -> None:
        # The pool can mount after the workbench starts. Preserve the owner's opt-in
        # and retry it without requiring someone to reopen the management UI.
        with self._lock:
            if not self._config["enabled"] or time.monotonic() < self._retry_at:
                return
            self._retry_at = time.monotonic() + 30
            if self._proc is None or self._proc.poll() is not None:
                self.restore()
                return
            if self._config["certificateMode"] == "selfSigned":
                tls = self._config["localTLS"]
                if tls.get("renewAfter", 0) <= time.time() or tls.get("host") != _lan_host():
                    self.restore()

    def close(self) -> None:
        with self._lock:
            if self._proc is not None:
                if self._proc.poll() is None:
                    self._proc.terminate()
                    try:
                        self._proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self._proc.kill()
                        self._proc.wait()
                self._proc = None
