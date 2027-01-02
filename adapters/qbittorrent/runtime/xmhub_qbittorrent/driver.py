"""qBittorrent Web API v2 driver and managed-engine spec."""

from __future__ import annotations

import http.cookiejar
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from pathlib import Path
from typing import Any

from shared.plugin_families.downloader.driver_protocol import register_download_provider
from shared.plugin_families.downloader.validation import (
    ENGINE_TASK_ERRORS,
    MAX_ENGINE_RESPONSE_BYTES,
    PENDING_TAG_PREFIX,
    _container_path_to_host_path,
    _extract_btih_hex,
    _host_dir_to_container_path,
    _is_engine_unreachable_exc,
    _is_pre_connect_network_error,
    _path_present,
    _safe_finite_float,
    _safe_int,
    _sanitize_torrent_filename,
)
from shared.plugin_runtime.security_io import SecurityBoundaryError, read_regular_file_bytes

from .ini_config import (
    QB_IDLE_SAVE_TMPFS_SPEC,
    probe_qbittorrent_idle_io_hardening,
    sync_qbittorrent_managed_credentials,
)

class QbittorrentWebApiDriver:
    """Real loopback qBittorrent Web API v2 driver; propagates errors and never fakes success."""

    supports_correlation_tag = True

    def __init__(
        self,
        *,
        api_url: str = "http://127.0.0.1:18088",
        credentials_file: Path | None = None,
        timeout_sec: float = 8.0,
        poll_attempts: int = 16,
        poll_interval_sec: float = 0.15,
        host_data_root: Path | None = None,
        container_download_root: str = "/nas-data",
    ) -> None:
        self.api_url = (api_url or "").strip().rstrip("/")
        self.credentials_file = credentials_file
        self.timeout_sec = timeout_sec
        self.poll_attempts = max(1, int(poll_attempts))
        self.poll_interval_sec = max(0.0, float(poll_interval_sec))
        self.host_data_root = host_data_root
        self.container_download_root = container_download_root
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(self._jar),
        )
        self._auth_lock = threading.RLock()
        self._authenticated = False
        self._login_gen = 0

    def _login_if_configured(self) -> None:
        if not _path_present(self.credentials_file):
            return
        assert self.credentials_file is not None
        with self._auth_lock:
            try:
                creds = json.loads(read_regular_file_bytes(self.credentials_file, max_bytes=8192).decode("utf-8"))
            except SecurityBoundaryError:
                raise
            except Exception as exc:
                raise SecurityBoundaryError(
                    "ENGINE_RPC_ERROR",
                    "本机 qBittorrent Web API 凭据文件读取或解析失败",
                    int(HTTPStatus.BAD_GATEWAY),
                ) from exc
            username = str(creds.get("username") or "admin")
            password = str(creds.get("password") or "")
            form = urllib.parse.urlencode({"username": username, "password": password}).encode("utf-8")
            req = urllib.request.Request(
                f"{self.api_url}/api/v2/auth/login",
                data=form,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Referer": self.api_url,
                },
                method="POST",
            )
            try:
                with self._opener.open(req, timeout=self.timeout_sec) as resp:
                    resp_status = int(getattr(resp, "status", 200) or 200)
                    txt = resp.read(1024).decode("utf-8", errors="replace").strip()
            except Exception as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                raise SecurityBoundaryError(
                    "ENGINE_UNAVAILABLE",
                    "无法登录本机 qBittorrent Web API，请确认容器已启动",
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                ) from exc
            # qBittorrent v5.2+ returns HTTP 204 No Content with Set-Cookie on valid login;
            # older versions return HTTP 200 "Ok." while invalid credentials return HTTP 200 "Fails.".
            if not (resp_status == 204 or txt.lower() == "ok."):
                raise SecurityBoundaryError(
                    "ENGINE_RPC_ERROR",
                    "本机 qBittorrent Web API 凭据校验未通过",
                    int(HTTPStatus.BAD_GATEWAY),
                )
            self._login_gen += 1
            self._authenticated = True

    def _request(
        self,
        method: str,
        path: str,
        form_fields: dict[str, Any] | None = None,
        *,
        raw_body: bytes | None = None,
        content_type: str | None = None,
        allow_404_fallback: bool = False,
        mark_add_rejected: bool = False,
    ) -> tuple[int, bytes]:
        if not self.api_url:
            err = SecurityBoundaryError(
                "ENGINE_UNCONFIGURED",
                "qBittorrent Web API 地址未配置",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )
            if mark_add_rejected:
                setattr(err, "add_rejected", True)
            raise err
        with self._auth_lock:
            if not self._authenticated and _path_present(self.credentials_file):
                try:
                    self._login_if_configured()
                except Exception as exc:
                    if mark_add_rejected:
                        setattr(exc, "add_rejected", True)
                    raise
            auth_gen = self._login_gen

        if raw_body is not None:
            data: bytes | None = raw_body
        elif form_fields is not None:
            data = urllib.parse.urlencode(form_fields).encode("utf-8")
        else:
            data = b"" if method == "POST" else None
        headers = {"Referer": self.api_url}
        if content_type is not None:
            headers["Content-Type"] = content_type
        elif form_fields is not None or method == "POST":
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(f"{self.api_url}{path}", data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout_sec) as resp:
                raw_body = resp.read(MAX_ENGINE_RESPONSE_BYTES + 1)
                if len(raw_body) > MAX_ENGINE_RESPONSE_BYTES:
                    raise SecurityBoundaryError(
                        "ENGINE_RESPONSE_TOO_LARGE",
                        "qBittorrent 引擎返回的响应体积超出安全上限",
                        int(HTTPStatus.BAD_GATEWAY),
                    )
                return resp.status, raw_body
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code == 404 and allow_404_fallback:
                return 404, b""
            if code == 403 and _path_present(self.credentials_file):
                try:
                    with self._auth_lock:
                        if self._login_gen == auth_gen:
                            self._authenticated = False
                            self._login_if_configured()
                except Exception as login_exc:
                    if mark_add_rejected:
                        setattr(login_exc, "add_rejected", True)
                    raise
                req_retry = urllib.request.Request(f"{self.api_url}{path}", data=data, headers=headers, method=method)
                try:
                    with self._opener.open(req_retry, timeout=self.timeout_sec) as resp2:
                        raw_body2 = resp2.read(MAX_ENGINE_RESPONSE_BYTES + 1)
                        if len(raw_body2) > MAX_ENGINE_RESPONSE_BYTES:
                            raise SecurityBoundaryError(
                                "ENGINE_RESPONSE_TOO_LARGE",
                                "qBittorrent 引擎返回的响应体积超出安全上限",
                                int(HTTPStatus.BAD_GATEWAY),
                            )
                        return resp2.status, raw_body2
                except urllib.error.HTTPError as exc2:
                    exc2.close()
                    err2 = SecurityBoundaryError(
                        "ENGINE_RPC_ERROR",
                        f"qBittorrent 引擎拒绝了请求 (HTTP {exc2.code})",
                        int(HTTPStatus.BAD_GATEWAY),
                    )
                    if mark_add_rejected:
                        setattr(err2, "add_rejected", True)
                    raise err2 from exc2
                except SecurityBoundaryError:
                    raise
                except Exception as exc2:
                    err2 = SecurityBoundaryError(
                        "ENGINE_UNAVAILABLE",
                        "无法连接本机 qBittorrent 下载引擎，请确认容器正在运行",
                        int(HTTPStatus.SERVICE_UNAVAILABLE),
                    )
                    if mark_add_rejected and _is_pre_connect_network_error(exc2):
                        setattr(err2, "add_rejected", True)
                    raise err2 from exc2
            err = SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                f"qBittorrent 引擎响应异常 (HTTP {code})",
                int(HTTPStatus.BAD_GATEWAY),
            )
            if mark_add_rejected:
                setattr(err, "add_rejected", True)
            raise err from exc
        except SecurityBoundaryError:
            raise
        except Exception as exc:
            err = SecurityBoundaryError(
                "ENGINE_UNAVAILABLE",
                "无法连接本机 qBittorrent 下载引擎，请确认容器正在运行",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )
            if mark_add_rejected and _is_pre_connect_network_error(exc):
                setattr(err, "add_rejected", True)
            raise err from exc

    @staticmethod
    def _parse_json_response(raw_bytes: bytes, default_empty: str = "[]") -> Any:
        try:
            return json.loads(raw_bytes.decode("utf-8") or default_empty)
        except Exception as exc:
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                "qBittorrent 引擎返回了无法解析的 JSON 响应",
                int(HTTPStatus.BAD_GATEWAY),
            ) from exc

    def _resolve_tag_to_hash(self, corr_tag: str) -> str | None:
        if not corr_tag:
            return None
        info_path = f"/api/v2/torrents/info?tag={urllib.parse.quote(corr_tag)}"
        _, raw_after = self._request("GET", info_path)
        parsed = self._parse_json_response(raw_after, "[]")
        if not isinstance(parsed, list):
            return None
        for item in parsed:
            if not isinstance(item, dict) or not item.get("hash"):
                continue
            item_tags = {
                t.strip()
                for t in str(item.get("tags") or "").split(",")
                if t.strip()
            }
            if corr_tag in item_tags:
                return str(item["hash"]).lower()
        return None

    def resolve_pending_gid(self, engine_gid: str) -> str:
        if not engine_gid.startswith(PENDING_TAG_PREFIX):
            return engine_gid
        corr_tag = engine_gid[len(PENDING_TAG_PREFIX) :].strip()
        resolved = self._resolve_tag_to_hash(corr_tag)
        return resolved if resolved else engine_gid

    def _check_add_response(self, body: bytes) -> tuple[bool, list[str]]:
        legacy_reply = body.strip().lower()
        if legacy_reply == b"ok.":
            return False, []
        if legacy_reply != b"fails.":
            # qBittorrent 5.2 reports accepted and asynchronous additions separately.
            result = self._parse_json_response(body)
            if isinstance(result, dict):
                succ = _safe_int(result.get("success_count"))
                pend = _safe_int(result.get("pending_count"))
                if succ > 0 or pend > 0:
                    raw_ids = result.get("added_torrent_ids")
                    added_ids = [
                        str(item).strip().lower()
                        for item in (raw_ids if isinstance(raw_ids, list) else [])
                        if isinstance(item, str) and item.strip()
                    ]
                    return (succ <= 0 and pend > 0), added_ids
            if not isinstance(result, dict) or _safe_int(result.get("failure_count")) <= 0:
                # Keep the submission tag available for reconciliation after an ambiguous reply.
                raise SecurityBoundaryError(
                    "ENGINE_RPC_ERROR", "qBittorrent 引擎未确认添加结果", int(HTTPStatus.BAD_GATEWAY)
                )
        err = SecurityBoundaryError(
            "ENGINE_RPC_ERROR", "qBittorrent 引擎拒绝添加该下载链接", int(HTTPStatus.BAD_GATEWAY)
        )
        setattr(err, "add_rejected", True)
        raise err

    def add_uri(
        self,
        uri: str,
        host_save_dir: Path,
        task_name: str,
        *,
        correlation_tag: str | None = None,
    ) -> str:
        btih = _extract_btih_hex(uri)
        corr_tag = (correlation_tag or "").strip() or f"xmhub-{secrets.token_hex(8)}"

        effective_save_path = _host_dir_to_container_path(
            host_save_dir,
            self.host_data_root,
            self.container_download_root,
        )
        _, body = self._request(
            "POST",
            "/api/v2/torrents/add",
            {
                "urls": uri,
                "savepath": effective_save_path,
                "rename": task_name,
                "tags": corr_tag,
            },
            mark_add_rejected=True,
        )
        is_pending, added_ids = self._check_add_response(body)
        if added_ids:
            return added_ids[0]
        if btih is not None and not is_pending:
            return btih

        for attempt in range(self.poll_attempts):
            resolved = self._resolve_tag_to_hash(corr_tag)
            if resolved:
                return resolved
            if btih is not None:
                _, raw_by_hash = self._request(
                    "GET", f"/api/v2/torrents/info?hashes={urllib.parse.quote(btih)}"
                )
                parsed_h = self._parse_json_response(raw_by_hash, "[]")
                if isinstance(parsed_h, list) and any(
                    isinstance(item, dict) and str(item.get("hash") or "").strip().lower() == btih.lower()
                    for item in parsed_h
                ):
                    return btih.lower()
            if attempt + 1 < self.poll_attempts and self.poll_interval_sec > 0:
                time.sleep(self.poll_interval_sec)

        # The engine accepted the URL, but the torrent may not have arrived yet.
        return f"{PENDING_TAG_PREFIX}{corr_tag}"

    def add_torrent(
        self,
        torrent_bytes: bytes,
        filename: str,
        host_save_dir: Path,
        task_name: str,
        *,
        correlation_tag: str | None = None,
        info_hash: str | None = None,
    ) -> str:
        corr_tag = (correlation_tag or "").strip() or f"xmhub-{secrets.token_hex(8)}"
        safe_filename = _sanitize_torrent_filename(filename)
        effective_save_path = _host_dir_to_container_path(
            host_save_dir,
            self.host_data_root,
            self.container_download_root,
        )
        boundary = f"----xmhub-torrent-{secrets.token_hex(12)}"
        parts: list[bytes] = []
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="torrents"; filename="{safe_filename}"\r\n'
            f"Content-Type: application/x-bittorrent\r\n\r\n".encode("utf-8")
            + torrent_bytes
            + b"\r\n"
        )
        for field_name, field_value in (
            ("savepath", effective_save_path),
            ("rename", task_name),
            ("tags", corr_tag),
        ):
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{field_name}"\r\n\r\n'
                f"{field_value}\r\n".encode("utf-8")
            )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        multipart_body = b"".join(parts)

        _, body = self._request(
            "POST",
            "/api/v2/torrents/add",
            raw_body=multipart_body,
            content_type=f"multipart/form-data; boundary={boundary}",
            mark_add_rejected=True,
        )
        is_pending, added_ids = self._check_add_response(body)
        if added_ids:
            return added_ids[0]
        clean_hash = (info_hash or "").strip().lower() or None
        if clean_hash is not None and not is_pending:
            return clean_hash

        for attempt in range(self.poll_attempts):
            resolved = self._resolve_tag_to_hash(corr_tag)
            if resolved:
                return resolved
            if clean_hash is not None:
                _, raw_by_hash = self._request(
                    "GET", f"/api/v2/torrents/info?hashes={urllib.parse.quote(clean_hash)}"
                )
                parsed_h = self._parse_json_response(raw_by_hash, "[]")
                if isinstance(parsed_h, list) and any(
                    isinstance(item, dict) and str(item.get("hash") or "").strip().lower() == clean_hash
                    for item in parsed_h
                ):
                    return clean_hash
            if attempt + 1 < self.poll_attempts and self.poll_interval_sec > 0:
                time.sleep(self.poll_interval_sec)

        return f"{PENDING_TAG_PREFIX}{corr_tag}"

    def apply_action(self, engine_gid: str, action: str) -> None:
        if not engine_gid:
            raise SecurityBoundaryError("ENGINE_RPC_ERROR", "任务缺少种子哈希标识", int(HTTPStatus.CONFLICT))
        resolved_gid = self.resolve_pending_gid(engine_gid)
        if resolved_gid.startswith(PENDING_TAG_PREFIX):
            raise SecurityBoundaryError(
                "ENGINE_TASK_PENDING",
                "qBittorrent 正在拉取远端种子文件，待哈希生成后即可操作",
                int(HTTPStatus.CONFLICT),
            )
        engine_gid = resolved_gid
        if action == "pause":
            st, _ = self._request(
                "POST", "/api/v2/torrents/stop", {"hashes": engine_gid}, allow_404_fallback=True
            )
            if st == 404:
                self._request("POST", "/api/v2/torrents/pause", {"hashes": engine_gid})
            return
        if action == "resume":
            st, _ = self._request(
                "POST", "/api/v2/torrents/start", {"hashes": engine_gid}, allow_404_fallback=True
            )
            if st == 404:
                self._request("POST", "/api/v2/torrents/resume", {"hashes": engine_gid})
            return
        if action == "delete":
            self._request(
                "POST",
                "/api/v2/torrents/delete",
                {"hashes": engine_gid, "deleteFiles": "false"},
            )
            return
        raise ValueError(f"Unsupported engine action: {action!r}")

    def apply_speed_limits(self, download_mib: int, upload_mib: int) -> None:
        self._request(
            "POST",
            "/api/v2/transfer/setDownloadLimit",
            {"limit": int(download_mib) * 1024 * 1024},
        )
        self._request(
            "POST",
            "/api/v2/transfer/setUploadLimit",
            {"limit": int(upload_mib) * 1024 * 1024},
        )

    def _build_qb_task_state(
        self,
        engine_gid: str,
        t_info: dict[str, Any],
        *,
        fetch_files: bool,
    ) -> dict[str, Any]:
        progress = _safe_finite_float(t_info.get("progress"), 0.0, lo=0.0, hi=1.0)
        amount_left = _safe_int(t_info.get("amount_left"), -1)
        total_size = max(0, _safe_int(t_info.get("size") or t_info.get("total_size"), 0))
        raw_save_root = t_info.get("save_path")
        save_root_raw = raw_save_root if isinstance(raw_save_root, str) and raw_save_root.strip() else ""
        save_root = (
            _container_path_to_host_path(save_root_raw, self.host_data_root, self.container_download_root)
            if save_root_raw
            else ""
        )

        files_out: list[dict[str, Any]] = []
        unselected_paths: list[str] = []
        if fetch_files:
            _, raw_files = self._request(
                "GET",
                f"/api/v2/torrents/files?hash={urllib.parse.quote(engine_gid)}",
            )
            f_items = self._parse_json_response(raw_files, "[]")
            if isinstance(f_items, list):
                for f_entry in f_items:
                    if isinstance(f_entry, dict) and f_entry.get("name"):
                        rel_name = str(f_entry["name"]).lstrip("/")
                        full_p = str(Path(save_root) / rel_name) if save_root else rel_name
                        raw_prio = f_entry.get("priority")
                        if not isinstance(raw_prio, bool) and _safe_int(raw_prio, -1) == 0:
                            unselected_paths.append(full_p)
                            continue
                        f_sz = _safe_int(f_entry.get("size"), -1)
                        f_prog = _safe_finite_float(f_entry.get("progress"), -1.0)
                        files_out.append(
                            {
                                "path": full_p,
                                "relPath": rel_name,
                                "size": f_sz,
                                "progress": f_prog,
                                "completedBytes": int(round(f_prog * f_sz)) if 0 <= f_prog <= 1 and f_sz >= 0 else -1,
                            }
                        )
        all_files_done = bool(files_out) and all(
            f["size"] >= 0 and f.get("progress", 0.0) >= 1.0 for f in files_out
        )
        selected_total = sum(max(0, f["size"]) for f in files_out if f["size"] >= 0)
        effective_total = selected_total if selected_total > 0 else total_size
        downloaded_bytes = (
            max(0, effective_total - amount_left)
            if effective_total > 0 and amount_left >= 0
            else int(round(progress * effective_total))
        )
        engine_status = str(t_info.get("state") or "").strip()
        qb_result: dict[str, Any] = {
            "resolvedGid": engine_gid,
            "engineCompleted": (
                fetch_files
                and engine_status.lower() not in ENGINE_TASK_ERRORS
                and progress >= 1.0
                and amount_left == 0
                and effective_total > 0
                and all_files_done
            ),
            "status": engine_status,
            "progress": progress,
            "totalBytes": effective_total,
            "downloadedBytes": downloaded_bytes,
            "downloadSpeed": max(0, _safe_int(t_info.get("dlspeed"), 0)),
            "uploadSpeed": max(0, _safe_int(t_info.get("upspeed"), 0)),
            "files": files_out,
        }
        if unselected_paths:
            qb_result["unselectedPaths"] = unselected_paths
        if re.fullmatch(r"[0-9a-fA-F]{40}", engine_gid):
            qb_result["infoHash"] = engine_gid.lower()
        return qb_result

    def query_task_completion(self, engine_gid: str) -> dict[str, Any]:
        if not engine_gid:
            return {"engineCompleted": False, "files": []}
        resolved_gid = self.resolve_pending_gid(engine_gid)
        if resolved_gid.startswith(PENDING_TAG_PREFIX):
            return {"engineCompleted": False, "status": "fetching_metadata", "files": []}
        engine_gid = resolved_gid
        _, raw_info = self._request(
            "GET",
            f"/api/v2/torrents/info?hashes={urllib.parse.quote(engine_gid)}",
        )
        items = self._parse_json_response(raw_info, "[]")
        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
            return {"engineCompleted": False, "files": [], "engineMissing": bool(raw_info.strip()) and items == []}
        return self._build_qb_task_state(engine_gid, items[0], fetch_files=True)

    def query_tasks_batch(self, engine_gids: list[str]) -> dict[str, dict[str, Any]]:
        if not engine_gids:
            return {}
        results: dict[str, dict[str, Any]] = {}
        concrete_gids: list[str] = []
        seen_concrete: set[str] = set()
        original_to_resolved: dict[str, str] = {}
        unreachable_exc: BaseException | None = None
        for raw_gid in engine_gids:
            gid = str(raw_gid or "").strip()
            if not gid or gid in original_to_resolved:
                continue
            if gid.startswith(PENDING_TAG_PREFIX):
                if unreachable_exc is not None:
                    continue
                try:
                    resolved_gid = self.resolve_pending_gid(gid)
                except Exception as exc:
                    if _is_engine_unreachable_exc(exc):
                        unreachable_exc = exc
                    continue
                if resolved_gid.startswith(PENDING_TAG_PREFIX):
                    results[gid] = {"engineCompleted": False, "status": "fetching_metadata", "files": []}
                    continue
                original_to_resolved[gid] = resolved_gid
            else:
                resolved_gid = gid
                original_to_resolved[gid] = resolved_gid
            low = resolved_gid.lower()
            if low not in seen_concrete:
                seen_concrete.add(low)
                concrete_gids.append(resolved_gid)

        if unreachable_exc is not None:
            if not results:
                raise unreachable_exc
            return results

        if not concrete_gids:
            return results

        # Chunk at 100 hashes to keep URL query lengths well within HTTP server limits.
        chunk_size = 100
        by_hash: dict[str, dict[str, Any]] = {}
        queried_hashes: set[str] = set()
        valid_list_by_hash: dict[str, bool] = {}
        for start in range(0, len(concrete_gids), chunk_size):
            chunk = concrete_gids[start : start + chunk_size]
            hashes_param = urllib.parse.quote("|".join(chunk), safe="|")
            try:
                _, raw_info = self._request("GET", f"/api/v2/torrents/info?hashes={hashes_param}")
                items = self._parse_json_response(raw_info, "[]")
            except Exception as exc:
                if _is_engine_unreachable_exc(exc):
                    unreachable_exc = exc
                    break
                continue
            if not isinstance(items, list) or not raw_info.strip():
                continue
            for c_gid in chunk:
                c_low = c_gid.lower()
                queried_hashes.add(c_low)
                valid_list_by_hash[c_low] = True
            for item in items:
                if isinstance(item, dict):
                    h_val = str(item.get("hash") or "").strip().lower()
                    if h_val:
                        by_hash[h_val] = item

        # Pass 1: Build all non-completion states from already-fetched batch info (zero extra I/O).
        completion_candidates: list[tuple[str, str, dict[str, Any]]] = []
        for orig_gid, resolved_gid in original_to_resolved.items():
            low = resolved_gid.lower()
            if low not in queried_hashes:
                continue
            t_info = by_hash.get(low)
            if t_info is None:
                results[orig_gid] = {
                    "engineCompleted": False,
                    "files": [],
                    "engineMissing": bool(valid_list_by_hash.get(low, False)),
                }
                continue
            progress = _safe_finite_float(t_info.get("progress"), 0.0, lo=0.0, hi=1.0)
            amount_left = _safe_int(t_info.get("amount_left"), -1)
            engine_status = str(t_info.get("state") or "").strip()
            is_completion_candidate = (
                engine_status.lower() not in ENGINE_TASK_ERRORS
                and progress >= 1.0
                and amount_left == 0
            )
            if is_completion_candidate:
                completion_candidates.append((orig_gid, resolved_gid, t_info))
            else:
                try:
                    results[orig_gid] = self._build_qb_task_state(
                        resolved_gid,
                        t_info,
                        fetch_files=False,
                    )
                except Exception:
                    continue

        # Pass 2: Lazily fetch /torrents/files for completion candidates; stop on unreachable engine
        # without discarding already-succeeded task states.
        if unreachable_exc is None:
            for orig_gid, resolved_gid, t_info in completion_candidates:
                try:
                    results[orig_gid] = self._build_qb_task_state(
                        resolved_gid,
                        t_info,
                        fetch_files=True,
                    )
                except Exception as exc:
                    if _is_engine_unreachable_exc(exc):
                        unreachable_exc = exc
                        break
                    continue

        if unreachable_exc is not None and not results:
            raise unreachable_exc
        return results


def _qb_owner_env_args(owner_ids: tuple[int, int]) -> list[str]:
    return ["-e", f"PUID={owner_ids[0]}", "-e", f"PGID={owner_ids[1]}", "-e", "UMASK=007"]


QBITTORRENT_ENGINE_SPEC: dict[str, Any] = {
    "containerName": "xiaomi-hub-qbittorrent",
    "defaultImage": "lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474",
    "recommendedImages": [
        "lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474",
        "lscr.io/linuxserver/qbittorrent:latest",
    ],
    "loopbackBind": "127.0.0.1:18088:18088",
    "port": 18088,
    "memoryLimit": "512m",
    "pidsLimit": "256",
    "readOnly": False,
    "tmpfs": QB_IDLE_SAVE_TMPFS_SPEC,
    "capAdd": ("CHOWN", "SETUID", "SETGID", "DAC_OVERRIDE"),
    "extraEnv": ("WEBUI_PORT=18088", "TZ=Asia/Shanghai"),
    "configMountTarget": "/config",
    "downloadMountTarget": "/nas-data",
    "matchHostDataOwner": False,
    "configDirMode": 0o755,
    "probeIdleIoHardening": probe_qbittorrent_idle_io_hardening,
    "syncConfigBeforeRun": sync_qbittorrent_managed_credentials,
    "ownerEnvArgs": _qb_owner_env_args,
}


def build_qbittorrent_driver(
    *,
    engine_config_dir: Path | None = None,
    state_dir: Path | None = None,
    host_data_root: Path | None = None,
) -> QbittorrentWebApiDriver:
    del engine_config_dir
    cred_env = os.environ.get("QBITTORRENT_CREDENTIALS_FILE", "").strip()
    if cred_env:
        cred_path: Path | None = Path(cred_env)
    elif state_dir is not None:
        cred_path = state_dir / "qbittorrent-webui-credentials.json"
    else:
        cred_path = None
    return QbittorrentWebApiDriver(
        api_url=os.environ.get("QBITTORRENT_API_URL", "").strip() or "http://127.0.0.1:18088",
        credentials_file=cred_path,
        host_data_root=host_data_root,
        container_download_root=str(QBITTORRENT_ENGINE_SPEC["downloadMountTarget"]),
    )


register_download_provider(
    "qbittorrent",
    engine_spec=QBITTORRENT_ENGINE_SPEC,
    driver_factory=build_qbittorrent_driver,
)
