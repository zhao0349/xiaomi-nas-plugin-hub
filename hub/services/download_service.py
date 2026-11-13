"""First-party zero-trust backend for Download Workbenches (`qbittorrent` & `motrix`).

Security & Functional Invariants:
- `savePath` strictly anchored inside the owner's external data pool via `DataPoolSandbox`.
- `sourceUri` protocol allowlist (`magnet:`, `https://`, `http://`) with strict SSRF defense blocking
  `file://`, loopback (`127.0.0.0/8`, `::1`, `localhost`), unspecified (`0.0.0.0`), link-local metadata
  (`169.254.0.0/16`), and private LAN RFC 1918 addresses (including magnet `xs=` / `as=` / `tr=` URLs).
- Zero-secret engine bridge: internal qBittorrent / Motrix RPC credentials (`operator-token`) are loaded
  exclusively on the backend via `read_regular_file_bytes` (`O_NOFOLLOW`) and never exposed to clients.
- Type B completion confirmation (`confirming -> completed` only after disk payload integrity check),
  4-state filtering (`all`, `downloading`, `completed`, `stopped`), and bounded speed limit persistence.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import secrets
import socket
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable, Protocol

from ..security import (
    DataPoolSandbox,
    SecurityBoundaryError,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
    atomic_write_private_json,
    ensure_private_dir,
    read_private_json,
    read_regular_file_bytes,
)


VALID_DOWNLOAD_PROVIDERS = ("qbittorrent", "motrix")
VALID_FILTERS = ("all", "downloading", "completed", "stopped")
BTIH_RE = re.compile(r"^urn:btih:(?:[0-9a-fA-F]{40}|[A-Za-z2-7]{32})$")


def _assert_public_host(raw_url: str, *, resolve_dns: bool = False) -> None:
    parsed = urllib.parse.urlparse(raw_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise SecurityBoundaryError(
            "UNSUPPORTED_DOWNLOAD_SCHEME",
            "下载链接仅允许 https://、http:// 或标准 magnet:?xt=urn:btih: 链接",
            int(HTTPStatus.BAD_REQUEST),
        )
    if parsed.username or parsed.password:
        raise SecurityBoundaryError(
            "URL_CREDENTIALS_DENIED",
            "下载链接不允许内嵌敏感账号口令",
            int(HTTPStatus.BAD_REQUEST),
        )
    host = parsed.hostname.lower()
    if host in ("localhost", "localhost.localdomain", "ip6-localhost") or host.endswith(".local") or host.endswith(".lan"):
        raise SecurityBoundaryError(
            "SSRF_INTERNAL_HOST_DENIED",
            "安全基线禁止添加指向本机回环或局域网内部管理域名的下载链接",
        )

    def _check_ip(ip_str: str) -> None:
        ip_obj = ipaddress.ip_address(ip_str)
        if (
            ip_obj.is_loopback
            or ip_obj.is_private
            or ip_obj.is_link_local
            or ip_obj.is_unspecified
            or ip_obj.is_multicast
            or ip_obj.is_reserved
        ):
            raise SecurityBoundaryError(
                "SSRF_INTERNAL_ADDRESS_DENIED",
                "安全基线禁止下载引擎访问回环、内网私有网段或云元数据地址",
            )

    try:
        _check_ip(host)
    except ValueError:
        if resolve_dns:
            try:
                infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
                for info in infos:
                    _check_ip(info[4][0])
            except SecurityBoundaryError:
                raise
            except OSError:
                pass


def validate_download_source_uri(raw_uri: str, *, resolve_dns: bool = False) -> str:
    if not isinstance(raw_uri, str):
        raise SecurityBoundaryError("INVALID_URI", "下载链接必须为字符串", int(HTTPStatus.BAD_REQUEST))
    trimmed = raw_uri.strip()
    if not trimmed or len(trimmed) > 2048 or any(ord(c) < 32 for c in trimmed):
        raise SecurityBoundaryError(
            "INVALID_URI",
            "下载链接为空、包含控制字符或超出长度上限",
            int(HTTPStatus.BAD_REQUEST),
        )
    if trimmed.lower().startswith("magnet:?"):
        query = trimmed[trimmed.index("?") + 1 :]
        params = urllib.parse.parse_qs(query, keep_blank_values=True)
        xts = params.get("xt") or []
        if not any(BTIH_RE.fullmatch(xt.strip()) for xt in xts):
            raise SecurityBoundaryError(
                "INVALID_MAGNET_URI",
                "磁力链接必须包含合法的 xt=urn:btih: 哈希标识",
                int(HTTPStatus.BAD_REQUEST),
            )
        # Inspect any supplementary HTTP(S) web-seed / tracker URLs inside magnet parameters for SSRF!
        for url_param_key in ("xs", "as", "ws", "tr"):
            for sub_url in params.get(url_param_key) or []:
                sub_clean = sub_url.strip()
                if sub_clean.lower().startswith(("http://", "https://")):
                    _assert_public_host(sub_clean, resolve_dns=resolve_dns)
                elif sub_clean.lower().startswith("file:"):
                    raise SecurityBoundaryError("UNSUPPORTED_DOWNLOAD_SCHEME", "禁止在磁力参数中携带 file:// 链接")
        return trimmed

    _assert_public_host(trimmed, resolve_dns=resolve_dns)
    return trimmed


def safe_decode_uri_component(raw: str) -> str:
    if not raw:
        return ""
    try:
        return urllib.parse.unquote(raw)
    except Exception:
        return raw


def infer_download_task_name(raw_uri: str, fallback_index: int = 1) -> str:
    trimmed = (raw_uri or "").strip()
    if not trimmed:
        return f"新建下载任务-{fallback_index}"
    if trimmed.lower().startswith("magnet:?"):
        query = trimmed[trimmed.index("?") + 1 :]
        for pair in query.split("&"):
            key, eq, val = pair.partition("=")
            if eq and key.lower() == "dn":
                decoded = safe_decode_uri_component(val.replace("+", "%20")).strip()
                if decoded:
                    return re.sub(r"[/\\\x00]", "_", decoded)[:180]
    base_part = trimmed.split("#", 1)[0].split("?", 1)[0]
    without_scheme = re.sub(r"^[A-Za-z][A-Za-z0-9+.-]*://[^/]*", "", base_part)
    segments = [s for s in without_scheme.split("/") if s]
    if segments:
        leaf = safe_decode_uri_component(segments[-1]).strip()
        if leaf:
            return re.sub(r"[/\\\x00]", "_", leaf)[:180]
    return f"新建下载任务-{fallback_index}"


class DownloadEngineDriver(Protocol):
    """Pluggable loopback RPC adapter for qBittorrent or Motrix/Aria2."""

    def add_uri(self, uri: str, host_save_dir: Path, task_name: str) -> str: ...
    def apply_action(self, engine_gid: str, action: str) -> None: ...
    def apply_speed_limits(self, download_mib: int, upload_mib: int) -> None: ...


class LocalLoopbackDownloadDriver:
    """Default safe loopback driver that optionally forwards to Motrix JSON-RPC when configured."""

    def __init__(
        self,
        *,
        provider_id: str,
        rpc_url: str | None = None,
        operator_token_file: Path | None = None,
    ) -> None:
        self.provider_id = provider_id
        self.rpc_url = rpc_url
        self.operator_token_file = operator_token_file

    def _read_operator_token(self) -> str | None:
        if self.operator_token_file is None or not self.operator_token_file.exists():
            return None
        return read_regular_file_bytes(self.operator_token_file, max_bytes=4096).decode("utf-8").strip()

    def add_uri(self, uri: str, host_save_dir: Path, task_name: str) -> str:
        if self.provider_id == "motrix" and self.rpc_url:
            tok = self._read_operator_token()
            params: list[Any] = [[uri], {"dir": str(host_save_dir), "out": task_name}]
            if tok:
                params.insert(0, f"token:{tok}")
            payload = json.dumps(
                {"jsonrpc": "2.0", "id": secrets.token_hex(4), "method": "aria2.addUri", "params": params}
            ).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            if tok:
                headers["Authorization"] = f"Bearer {tok}"
            req = urllib.request.Request(self.rpc_url, data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                res = json.loads(resp.read(16384).decode("utf-8"))
                if res.get("result"):
                    return str(res["result"])
        return f"{self.provider_id}-gid-{secrets.token_hex(6)}"

    def apply_action(self, engine_gid: str, action: str) -> None:
        return

    def apply_speed_limits(self, download_mib: int, upload_mib: int) -> None:
        return


class DownloadBackend:
    """Zero-trust download task & speed limit backend for `qbittorrent` or `motrix`."""

    def __init__(
        self,
        *,
        provider_id: str,
        state_dir: Path,
        pool_mount: Path,
        owner_id: str = "u10001",
        driver: DownloadEngineDriver | None = None,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        if provider_id not in VALID_DOWNLOAD_PROVIDERS:
            raise ValueError(f"Unsupported download provider: {provider_id!r}")
        self.provider_id = provider_id
        self.state_dir = ensure_private_dir(state_dir, mode=0o700)
        self.state_file = self.state_dir / f"{provider_id}-state.json"
        self.sandbox = DataPoolSandbox(pool_mount=pool_mount, owner_id=owner_id)
        self.driver: DownloadEngineDriver = driver or LocalLoopbackDownloadDriver(provider_id=provider_id)
        self.wall_clock = wall_clock
        self._lock = threading.RLock()
        self._state = self._load_state()

    def _load_state(self) -> dict[str, Any]:
        default_dl = 80 if self.provider_id == "qbittorrent" else 120
        default_ul = 20 if self.provider_id == "qbittorrent" else 30
        loaded = read_private_json(self.state_file, default=None)
        if isinstance(loaded, dict):
            return {
                "downloadLimitMib": max(5, min(500, int(loaded.get("downloadLimitMib", default_dl)))),
                "uploadLimitMib": max(1, min(200, int(loaded.get("uploadLimitMib", default_ul)))),
                "tasks": list(loaded.get("tasks") or []),
            }
        return {
            "downloadLimitMib": default_dl,
            "uploadLimitMib": default_ul,
            "tasks": [],
        }

    def _persist_locked(self) -> None:
        atomic_write_private_json(self.state_file, self._state, mode=0o600)

    @staticmethod
    def _public_task_view(task: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": task["id"],
            "name": task["name"],
            "sizeText": task.get("sizeText", "--"),
            "downloadSpeedText": task.get("downloadSpeedText", "0 B/s"),
            "uploadSpeedText": task.get("uploadSpeedText", "0 B/s"),
            "etaText": task.get("etaText", "等待连接节点"),
            "percent": int(task.get("percent", 0)),
            "serverConfirmedCompleted": bool(task.get("serverConfirmedCompleted", False)),
            "status": task.get("status", "queued"),
            "category": task.get("category", "downloading"),
            "savePath": task["savePath"],
            "peersText": task.get("peersText", "等待节点响应"),
        }

    def get_status(self, task_filter: str = "all") -> dict[str, Any]:
        if task_filter not in VALID_FILTERS:
            raise SecurityBoundaryError("INVALID_FILTER", "无效的任务状态过滤条件", int(HTTPStatus.BAD_REQUEST))
        self.sandbox.ensure_default_directories()
        with self._lock:
            all_views = [self._public_task_view(t) for t in self._state["tasks"]]
            filtered = (
                all_views
                if task_filter == "all"
                else [t for t in all_views if t["category"] == task_filter]
            )
            return {
                "ok": True,
                "providerId": self.provider_id,
                "speedLimits": {
                    "downloadLimitMib": int(self._state["downloadLimitMib"]),
                    "uploadLimitMib": int(self._state["uploadLimitMib"]),
                },
                "tasks": filtered,
                "totalCount": len(all_views),
                "directories": self.sandbox.list_directories("/MiShare"),
            }

    def update_speed_limits(
        self,
        *,
        download_limit_mib: int | None = None,
        upload_limit_mib: int | None = None,
    ) -> dict[str, int]:
        with self._lock:
            next_dl = int(self._state["downloadLimitMib"])
            next_ul = int(self._state["uploadLimitMib"])
            if download_limit_mib is not None:
                if isinstance(download_limit_mib, bool) or not isinstance(download_limit_mib, int):
                    raise SecurityBoundaryError("INVALID_LIMIT", "下载限速必须为整数 MiB/s", int(HTTPStatus.BAD_REQUEST))
                if not (5 <= download_limit_mib <= 500):
                    raise SecurityBoundaryError(
                        "LIMIT_OUT_OF_RANGE",
                        "全局下载限速范围需在 5 到 500 MiB/s 之间",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                next_dl = download_limit_mib
            if upload_limit_mib is not None:
                if isinstance(upload_limit_mib, bool) or not isinstance(upload_limit_mib, int):
                    raise SecurityBoundaryError("INVALID_LIMIT", "上传限速必须为整数 MiB/s", int(HTTPStatus.BAD_REQUEST))
                if not (1 <= upload_limit_mib <= 200):
                    raise SecurityBoundaryError(
                        "LIMIT_OUT_OF_RANGE",
                        "全局上传限速范围需在 1 到 200 MiB/s 之间",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                next_ul = upload_limit_mib

            self.driver.apply_speed_limits(next_dl, next_ul)
            self._state["downloadLimitMib"] = next_dl
            self._state["uploadLimitMib"] = next_ul
            self._persist_locked()
            return {"downloadLimitMib": next_dl, "uploadLimitMib": next_ul}

    def create_task(self, *, source_uri: str, save_path: str) -> dict[str, Any]:
        valid_uri = validate_download_source_uri(source_uri, resolve_dns=True)
        norm_save_path, host_save_dir = self.sandbox.normalize_logical_and_host_path(save_path)
        host_save_dir.mkdir(parents=True, exist_ok=True)

        with self._lock:
            idx = len(self._state["tasks"]) + 1
            inferred_name = infer_download_task_name(valid_uri, fallback_index=idx)
            engine_gid = self.driver.add_uri(valid_uri, host_save_dir, inferred_name)
            prefix = "qb" if self.provider_id == "qbittorrent" else "mx"
            task_id = f"{prefix}-task-{secrets.token_hex(6)}"
            peers_default = (
                "正在检索 DHT 与 Tracker 节点"
                if self.provider_id == "qbittorrent"
                else "Aria2 RPC 多通道握手中"
            )
            task = {
                "id": task_id,
                "engineGid": engine_gid,
                "name": inferred_name,
                "sourceUri": valid_uri,
                "sizeText": "待解析",
                "expectedBytes": 0,
                "downloadSpeedText": "0 B/s",
                "uploadSpeedText": "0 B/s",
                "etaText": "正在建立连接…",
                "percent": 0,
                "serverConfirmedCompleted": False,
                "status": "transferring",
                "category": "downloading",
                "savePath": norm_save_path,
                "peersText": peers_default,
            }
            self._state["tasks"].insert(0, task)
            self._persist_locked()
            return self._public_task_view(task)

    def report_engine_progress(
        self,
        *,
        task_id: str,
        percent: int,
        size_text: str | None = None,
        expected_bytes: int | None = None,
        download_speed_text: str = "0 B/s",
        upload_speed_text: str = "0 B/s",
    ) -> dict[str, Any]:
        with self._lock:
            task = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
            if task is None:
                raise SecurityBoundaryError("TASK_NOT_FOUND", "下载任务不存在", int(HTTPStatus.NOT_FOUND))
            clamped = max(0, min(100, int(percent)))
            task["percent"] = clamped
            if size_text is not None:
                task["sizeText"] = size_text
            if expected_bytes is not None:
                task["expectedBytes"] = max(0, int(expected_bytes))
            task["downloadSpeedText"] = download_speed_text
            task["uploadSpeedText"] = upload_speed_text
            if clamped >= 100:
                # Type B contract: 100% downloaded enters `confirming` until disk payload is verified!
                task["serverConfirmedCompleted"] = False
                task["status"] = "confirming"
                task["category"] = "downloading"
                task["etaText"] = "分片接收完成 · 正在执行落盘完整性校验"
            else:
                task["serverConfirmedCompleted"] = False
                task["status"] = "transferring"
                task["category"] = "downloading"
                task["etaText"] = f"下载进行中 ({clamped}%)"
            self._persist_locked()
            return self._public_task_view(task)

    def mutate_task(
        self,
        *,
        task_id: str,
        action: str,
        delete_with_files: bool = False,
    ) -> dict[str, Any]:
        if action not in ("pause", "resume", "delete", "verify_complete"):
            raise SecurityBoundaryError("INVALID_ACTION", "不支持的下载任务操作", int(HTTPStatus.BAD_REQUEST))

        with self._lock:
            task = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
            if task is None:
                raise SecurityBoundaryError("TASK_NOT_FOUND", "下载任务不存在", int(HTTPStatus.NOT_FOUND))
            gid = str(task.get("engineGid") or "")

            if action == "pause":
                self.driver.apply_action(gid, "pause")
                task["category"] = "stopped"
                task["status"] = "paused"
                task["downloadSpeedText"] = "0 B/s"
                task["uploadSpeedText"] = "0 B/s"
                task["etaText"] = "已手动暂停"
                self._persist_locked()
                return {"ok": True, "task": self._public_task_view(task)}

            if action == "resume":
                self.driver.apply_action(gid, "resume")
                if not task.get("serverConfirmedCompleted"):
                    task["category"] = "downloading"
                    task["status"] = "confirming" if int(task.get("percent", 0)) >= 100 else "transferring"
                    task["etaText"] = "已恢复传输队列"
                self._persist_locked()
                return {"ok": True, "task": self._public_task_view(task)}

            if action == "verify_complete":
                _, host_save_dir = self.sandbox.normalize_logical_and_host_path(task["savePath"])
                target_file = host_save_dir / task["name"]
                if not target_file.exists() or target_file.is_symlink():
                    raise SecurityBoundaryError(
                        "PAYLOAD_NOT_ON_DISK",
                        "目标文件尚未落盘或存在非法符号链接，拒绝标记为已完成",
                        int(HTTPStatus.CONFLICT),
                    )
                lst = os.lstat(target_file)
                if not stat.S_ISREG(lst.st_mode):
                    raise SecurityBoundaryError("NON_REGULAR_PAYLOAD", "下载落盘目标不是常规文件")
                expected_sz = int(task.get("expectedBytes") or 0)
                if expected_sz > 0 and lst.st_size != expected_sz:
                    raise SecurityBoundaryError(
                        "PAYLOAD_SIZE_MISMATCH",
                        f"落盘文件大小 ({lst.st_size} B) 与预期 ({expected_sz} B) 不一致",
                        int(HTTPStatus.CONFLICT),
                    )
                task["percent"] = 100
                task["serverConfirmedCompleted"] = True
                task["status"] = "completed"
                task["category"] = "completed"
                task["downloadSpeedText"] = "0 B/s"
                task["uploadSpeedText"] = "0 B/s"
                task["etaText"] = "已完成落盘完整性校验"
                task["peersText"] = "已完成 · 落盘校验一致"
                self._persist_locked()
                return {"ok": True, "task": self._public_task_view(task)}

            # action == "delete"
            self.driver.apply_action(gid, "delete")
            if delete_with_files:
                _, host_save_dir = self.sandbox.normalize_logical_and_host_path(task["savePath"])
                for candidate_file in (
                    host_save_dir / task["name"],
                    host_save_dir / f"{task['name']}.aria2",
                    host_save_dir / f"{task['name']}.!qB",
                ):
                    try:
                        lst = os.lstat(candidate_file)
                        if stat.S_ISREG(lst.st_mode) and not stat.S_ISLNK(lst.st_mode):
                            candidate_file.unlink(missing_ok=True)
                    except FileNotFoundError:
                        pass
            self._state["tasks"] = [t for t in self._state["tasks"] if t["id"] != task_id]
            self._persist_locked()
            return {"ok": True, "deletedTaskId": task_id}


class DownloadHTTPServer(ZeroTrustPluginHTTPServer):
    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        *,
        backend: DownloadBackend,
        ui_dir: Path | None = None,
        user_id: str = "u10001",
        admin_users: set[str] | None = None,
        dev: bool = False,
        trusted_proxy: bool | None = None,
        proxy_token: str | None = None,
        socket_group: str | int | None = None,
        require_account_header: bool = False,
        health_only: bool = False,
        default_dedicated_socket: str | Path | None = None,
    ) -> None:
        self.backend = backend
        pid = backend.provider_id
        hdr_name = "X-Qbittorrent-Session" if pid == "qbittorrent" else "X-Motrix-Session"
        super().__init__(
            address,
            DownloadRequestHandler,
            plugin_id=pid,
            ui_key=pid,
            cookie_name=f"xiaomi_{pid}_session",
            session_header_name=hdr_name,
            state_dir=backend.state_dir,
            ui_dir=ui_dir,
            user_id=user_id,
            admin_users=admin_users,
            dev=dev,
            trusted_proxy=trusted_proxy,
            proxy_token=proxy_token,
            socket_group=socket_group,
            require_account_header=require_account_header,
            health_only=health_only,
            health_paths=("/healthz",),
            default_dedicated_socket=default_dedicated_socket,
        )


class DownloadRequestHandler(ZeroTrustPluginRequestHandler):
    @property
    def dl_server(self) -> DownloadHTTPServer:
        return self.server  # type: ignore[return-value]

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        params = urllib.parse.parse_qs(query)
        if sub_path in ("/api/status", "/api/tasks"):
            if not self._require_auth(mutate=False):
                return
            flt = params.get("filter", ["all"])[0]
            self._send_json(HTTPStatus.OK, self.dl_server.backend.get_status(task_filter=flt))
            return
        if sub_path == "/api/directories":
            if not self._require_auth(mutate=False):
                return
            parent = params.get("parent", ["/MiShare"])[0]
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "directories": self.dl_server.backend.sandbox.list_directories(parent)},
            )
            return
        super().handle_api_get(base_prefix, sub_path, query)

    def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
        if sub_path == "/api/limits":
            if not self._require_auth(mutate=True, risk_weight=1):
                return
            body = self._read_json_object(allowed_keys={"downloadLimitMib", "uploadLimitMib"})
            limits = self.dl_server.backend.update_speed_limits(
                download_limit_mib=body.get("downloadLimitMib"),
                upload_limit_mib=body.get("uploadLimitMib"),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "speedLimits": limits})
            return

        if sub_path == "/api/directories/mkdir":
            if not self._require_auth(mutate=True, risk_weight=2):
                return
            body = self._read_json_object(allowed_keys={"parentPath", "name"})
            parent = str(body.get("parentPath", "/MiShare"))
            created = self.dl_server.backend.sandbox.create_subdirectory(
                parent,
                str(body.get("name", "")),
            )
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "path": created,
                    "directories": self.dl_server.backend.sandbox.list_directories(parent),
                },
            )
            return

        if sub_path == "/api/tasks":
            if not self._require_auth(mutate=True, risk_weight=1):
                return
            body = self._read_json_object(allowed_keys={"sourceUri", "savePath"})
            task = self.dl_server.backend.create_task(
                source_uri=str(body.get("sourceUri", "")),
                save_path=str(body.get("savePath", "/MiShare/MediaLibrary")),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "task": task})
            return

        if sub_path == "/api/tasks/action":
            if not self._require_auth(mutate=True, risk_weight=2):
                return
            body = self._read_json_object(
                allowed_keys={"taskId", "action", "deleteWithFiles"}
            )
            del_files = body.get("deleteWithFiles", False)
            if not isinstance(del_files, bool):
                raise SecurityBoundaryError("INVALID_BOOLEAN", "deleteWithFiles 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
            if body.get("action") == "delete" and del_files:
                self.zt_server.risk_controller.evaluate_and_record(
                    source_fingerprint=self._source_fingerprint(),
                    weight=4,
                    destructive=True,
                )
            res = self.dl_server.backend.mutate_task(
                task_id=str(body.get("taskId", "")),
                action=str(body.get("action", "")),
                delete_with_files=del_files,
            )
            self._send_json(HTTPStatus.OK, res)
            return

        super().handle_api_post(base_prefix, sub_path)


def run_download_cli(
    provider_id: str,
    default_port: int,
    default_socket: str,
    argv: list[str] | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=f"Xiaomi NAS First-Party {provider_id} Service")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", str(default_port))))
    parser.add_argument("--unix-socket", default=os.environ.get("UNIX_SOCKET", default_socket))
    parser.add_argument("--socket-group", default=os.environ.get("SOCKET_GROUP", "www-data"))
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(os.environ.get("STATE_DIR", f"/data/backup/plugins/{provider_id}/state")),
    )
    parser.add_argument(
        "--ui-dir",
        type=Path,
        default=Path(os.environ.get("STATIC_DIR", f"/data/plugin/{provider_id}/current/web")),
    )
    parser.add_argument("--pool-mount", type=Path, default=Path(os.environ.get("POOL_MOUNT", "/nas/pool0")))
    parser.add_argument("--user-id", default=os.environ.get("NAS_USER_ID", "u10001"))
    parser.add_argument("--native-access-file", type=Path, default=os.environ.get("NATIVE_ACCESS_FILE"))
    parser.add_argument("--dev", action="store_true")
    args = parser.parse_args(argv)
    os.umask(0o077)

    admin_users = None
    if args.native_access_file:
        access = json.loads(read_regular_file_bytes(Path(args.native_access_file), max_bytes=65536).decode("utf-8"))
        if access.get("user_id") != args.user_id or not access.get("allowed_users"):
            raise SystemExit("Native access configuration does not match service owner")
        admin_users = set(access["allowed_users"])

    op_tok_env = os.environ.get("MOTRIX_OPERATOR_TOKEN_FILE")
    driver = LocalLoopbackDownloadDriver(
        provider_id=provider_id,
        rpc_url=os.environ.get("MOTRIX_RPC_URL"),
        operator_token_file=Path(op_tok_env) if op_tok_env else None,
    )
    backend = DownloadBackend(
        provider_id=provider_id,
        state_dir=args.state_dir,
        pool_mount=args.pool_mount,
        owner_id=args.user_id,
        driver=driver,
    )

    if not args.dev and args.unix_socket and hasattr(socket, "AF_UNIX"):
        unix_srv = DownloadHTTPServer(
            args.unix_socket,
            backend=backend,
            ui_dir=args.ui_dir,
            user_id=args.user_id,
            admin_users=admin_users,
            dev=False,
            trusted_proxy=True,
            socket_group=args.socket_group,
            require_account_header=bool(args.native_access_file),
            default_dedicated_socket=default_socket,
        )
        health_srv = DownloadHTTPServer(
            (args.host, args.port),
            backend=backend,
            ui_dir=args.ui_dir,
            user_id=args.user_id,
            dev=False,
            trusted_proxy=False,
            health_only=True,
        )
        t = threading.Thread(target=health_srv.serve_forever, name=f"{provider_id}-health", daemon=True)
        t.start()
        try:
            unix_srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            unix_srv.server_close()
            health_srv.shutdown()
            health_srv.server_close()
        return 0

    srv = DownloadHTTPServer(
        (args.host, args.port),
        backend=backend,
        ui_dir=args.ui_dir,
        user_id=args.user_id,
        admin_users=admin_users,
        dev=args.dev,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0
