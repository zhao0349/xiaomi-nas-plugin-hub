"""Motrix Server RPC driver and managed-engine spec."""

from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.request
from http import HTTPStatus
from pathlib import Path, PurePosixPath
from typing import Any

from shared.plugin_families.downloader.driver_protocol import register_download_provider
from shared.plugin_families.downloader.validation import (
    MAX_ENGINE_RESPONSE_BYTES,
    _container_path_to_host_path,
    _host_dir_to_container_path,
    _is_engine_unreachable_exc,
    _path_present,
    _safe_int,
    _sanitize_torrent_filename,
)
from shared.plugin_runtime.security_io import SecurityBoundaryError, read_regular_file_bytes

from .settings_config import probe_motrix_idle_io_hardening, sync_motrix_idle_settings

_ORIG_URLLIB_URLOPEN = urllib.request.urlopen

class MotrixServerRpcDriver:
    """Loopback driver for `motrix-server:2.0.0-beta.40` operator HTTP RPC (`/rpc/command/:channel`, `/rpc/query/:channel`).

    Authenticates with `Authorization: Bearer <operatorToken>` loaded via `O_NOFOLLOW` regular-file
    checks and never exposes raw Aria2 `/jsonrpc` credentials or fabricates task handles.
    """

    def __init__(
        self,
        *,
        api_url: str = "http://127.0.0.1:8080",
        operator_token_file: Path | None = None,
        timeout_sec: float = 8.0,
        host_data_root: Path | None = None,
        container_download_root: str = "/downloads",
    ) -> None:
        self.api_url = (api_url or "").strip().rstrip("/")
        self.operator_token_file = operator_token_file
        self.timeout_sec = timeout_sec
        self.host_data_root = host_data_root
        self.container_download_root = container_download_root
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _read_operator_token(self) -> str | None:
        if not _path_present(self.operator_token_file):
            return None
        assert self.operator_token_file is not None
        tok = read_regular_file_bytes(self.operator_token_file, max_bytes=4096).decode("utf-8").strip()
        return tok or None

    def _post_rpc(self, kind: str, channel: str, args: list[Any]) -> Any:
        if not self.api_url:
            raise SecurityBoundaryError(
                "ENGINE_UNCONFIGURED",
                "Motrix Server 控制面地址未配置",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )
        encoded_channel = urllib.parse.quote(channel, safe="")
        endpoint = f"{self.api_url}/rpc/{kind}/{encoded_channel}"
        payload = json.dumps({"args": list(args)}, ensure_ascii=False).encode("utf-8")
        # Non-browser operator callers omit Origin and authenticate via Bearer operatorToken.
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        tok = self._read_operator_token()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"

        req = urllib.request.Request(endpoint, data=payload, headers=headers, method="POST")
        try:
            open_cm = (
                urllib.request.urlopen(req, timeout=self.timeout_sec)
                if urllib.request.urlopen is not _ORIG_URLLIB_URLOPEN
                else self._opener.open(req, timeout=self.timeout_sec)
            )
            with open_cm as resp:
                raw_body = resp.read(MAX_ENGINE_RESPONSE_BYTES + 1)
                if len(raw_body) > MAX_ENGINE_RESPONSE_BYTES:
                    raise SecurityBoundaryError(
                        "ENGINE_RESPONSE_TOO_LARGE",
                        "Motrix Server 返回的控制面响应体积超出安全上限",
                        int(HTTPStatus.BAD_GATEWAY),
                    )
        except urllib.error.HTTPError as exc:
            code = exc.code
            try:
                exc.read(16384)
            finally:
                exc.close()
            if code in (401, 403):
                raise SecurityBoundaryError(
                    "ENGINE_RPC_ERROR",
                    f"Motrix Server 拒绝了控制面鉴权 (HTTP {code})",
                    int(HTTPStatus.BAD_GATEWAY),
                ) from exc
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                f"Motrix Server 控制面响应异常 (HTTP {code})",
                int(HTTPStatus.BAD_GATEWAY),
            ) from exc
        except SecurityBoundaryError:
            raise
        except Exception as exc:
            raise SecurityBoundaryError(
                "ENGINE_UNAVAILABLE",
                "无法连接本机 Motrix Server，请确认容器正在运行",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            ) from exc

        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                "Motrix Server 返回了无法解析的 JSON 响应",
                int(HTTPStatus.BAD_GATEWAY),
            ) from exc

        if isinstance(parsed, dict):
            if parsed.get("protocol") == "motrix-rpc-v1":
                if parsed.get("ok") is True and "value" in parsed:
                    return parsed["value"]
                raise SecurityBoundaryError(
                    "ENGINE_RPC_ERROR",
                    "Motrix Server 返回了协议层错误信封",
                    int(HTTPStatus.BAD_GATEWAY),
                )
            if "error" in parsed or parsed.get("ok") is False:
                raise SecurityBoundaryError(
                    "ENGINE_RPC_ERROR",
                    "Motrix Server 拒绝了该控制面调用",
                    int(HTTPStatus.BAD_GATEWAY),
                )
        return parsed

    def list_engine_tasks(self) -> list[dict[str, Any]]:
        return self._list_engine_tasks()

    def _list_engine_tasks(self) -> list[dict[str, Any]]:
        try:
            raw = self._call_query("query:listTasks", [])
        except SecurityBoundaryError as exc:
            if exc.code == "ENGINE_RPC_ERROR" and "HTTP 404" in exc.message:
                return []
            raise
        if not isinstance(raw, list):
            return []
        return [
            dict(item)
            for item in raw
            if isinstance(item, dict) and str(item.get("id") or "").strip()
        ]

    def _matches_save_dir(self, task_item: dict[str, Any], host_save_dir: Path | None) -> bool:
        if host_save_dir is None:
            return True
        expected_dir = (
            _host_dir_to_container_path(
                host_save_dir,
                self.host_data_root,
                self.container_download_root,
            )
            .replace("\\", "/")
            .rstrip("/")
        )
        if not expected_dir:
            return True
        for key in ("saveDir", "diskPath"):
            raw_val = task_item.get(key)
            if not isinstance(raw_val, str) or not raw_val.strip():
                continue
            norm_val = raw_val.replace("\\", "/").rstrip("/")
            if ".." in PurePosixPath(norm_val).parts:
                continue
            norm_val = str(PurePosixPath(norm_val))
            norm_expected = str(PurePosixPath(expected_dir))
            if norm_val == norm_expected or (key == "diskPath" and norm_val.startswith(norm_expected + "/")):
                return True
        return False

    def resolve_followed_task(
        self,
        engine_gid: str,
        *,
        info_hash: str | None = None,
        source_uri: str | None = None,
        host_save_dir: Path | None = None,
        exclude_task_ids: set[str] | None = None,
        prefetched_tasks: list[dict[str, Any]] | None = None,
    ) -> tuple[str, list[str]]:
        excluded = set(exclude_task_ids or ())
        listed = prefetched_tasks if prefetched_tasks is not None else self._list_engine_tasks()
        if not listed:
            return engine_gid, []

        norm_hash = (info_hash or "").strip().lower()
        if norm_hash:
            matched = [
                item
                for item in listed
                if str(item.get("infoHash") or "").strip().lower() == norm_hash
                and str(item.get("id") or "").strip() not in excluded
            ]
            live = [
                item
                for item in matched
                if str(item.get("status") or "").strip().lower() != "removed"
            ]
            if not live:
                return engine_gid, []

            def _rank(item: dict[str, Any]) -> tuple[int, int, int, int, int]:
                tid = str(item.get("id") or "").strip()
                t_type = str(item.get("type") or "").strip().lower()
                t_status = str(item.get("status") or "").strip().lower()
                return (
                    1 if t_type == "bt" else 0,
                    1 if t_status in ("downloading", "seeding", "paused", "queued", "finalizing") else 0,
                    max(0, _safe_int(item.get("totalBytes"), 0)),
                    max(0, _safe_int(item.get("downloadedBytes"), 0)),
                    1 if tid == engine_gid else 0,
                )

            best_item = max(live, key=_rank)
            best_id = str(best_item.get("id") or "").strip()
            superseded = [
                str(item.get("id") or "").strip()
                for item in matched
                if str(item.get("id") or "").strip() != best_id
                and (
                    str(item.get("id") or "").strip() == engine_gid
                    or str(item.get("type") or "").strip().lower() == "magnet"
                )
            ]
            return best_id, superseded

        clean_uri = (source_uri or "").strip()
        if clean_uri:
            if engine_gid and any(str(item.get("id") or "").strip() == engine_gid for item in listed):
                return engine_gid, []
            candidates = [
                item
                for item in listed
                if str(item.get("status") or "").strip().lower() != "removed"
                and str(item.get("id") or "").strip() not in excluded
                and clean_uri in [str(u) for u in (item.get("uris") or []) if isinstance(u, str)]
                and self._matches_save_dir(item, host_save_dir)
            ]
            if len(candidates) == 1:
                return str(candidates[0].get("id") or "").strip(), []
        return engine_gid, []

    def find_related_task_ids(
        self,
        engine_gid: str,
        *,
        info_hash: str | None = None,
        source_uri: str | None = None,
        host_save_dir: Path | None = None,
        exclude_task_ids: set[str] | None = None,
    ) -> list[str]:
        excluded = set(exclude_task_ids or ())
        listed = self._list_engine_tasks()
        related: list[str] = []
        norm_hash = (info_hash or "").strip().lower()
        clean_uri = (source_uri or "").strip()
        if norm_hash:
            matches = [
                item
                for item in listed
                if str(item.get("infoHash") or "").strip().lower() == norm_hash
                and str(item.get("id") or "").strip() not in excluded
                and str(item.get("status") or "").strip().lower() != "removed"
            ]
            # Stop real BT download tasks before retiring metadata/original handles.
            matches.sort(
                key=lambda item: (
                    0 if str(item.get("type") or "").strip().lower() == "bt" else 1,
                    0 if str(item.get("id") or "").strip() != engine_gid else 1,
                )
            )
            for item in matches:
                tid = str(item.get("id") or "").strip()
                if tid and tid not in related:
                    related.append(tid)
        elif clean_uri and (
            not engine_gid
            or not any(str(item.get("id") or "").strip() == engine_gid for item in listed)
        ):
            for item in listed:
                tid = str(item.get("id") or "").strip()
                if (
                    not tid
                    or tid in excluded
                    or str(item.get("status") or "").strip().lower() == "removed"
                ):
                    continue
                uris = [str(u) for u in (item.get("uris") or []) if isinstance(u, str)]
                if clean_uri in uris and self._matches_save_dir(item, host_save_dir) and tid not in related:
                    related.append(tid)

        if engine_gid and engine_gid not in excluded and engine_gid not in related:
            related.append(engine_gid)
        return related

    def _call_command(self, channel: str, args: list[Any]) -> Any:
        return self._post_rpc("command", channel, args)

    def _call_query(self, channel: str, args: list[Any]) -> Any:
        return self._post_rpc("query", channel, args)

    def add_uri(self, uri: str, host_save_dir: Path, task_name: str) -> str:
        effective_save_dir = _host_dir_to_container_path(
            host_save_dir,
            self.host_data_root,
            self.container_download_root,
        )
        if uri.lower().startswith("magnet:?"):
            req_payload: dict[str, Any] = {
                "type": "bt",
                "payload": {"kind": "magnet", "uri": uri},
                "selectedFiles": [],
                "saveDir": effective_save_dir,
                "displayName": task_name,
            }
        else:
            req_payload = {
                "type": "http",
                "uris": [uri],
                "saveDir": effective_save_dir,
                "filename": task_name,
                "headers": [],
            }
        res = self._call_command("command:createTask", [req_payload])
        if not isinstance(res, dict):
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                "Motrix Server 未返回有效的任务创建结果",
                int(HTTPStatus.BAD_GATEWAY),
            )
        outcome = str(res.get("outcome") or "").strip()
        task_id = str(res.get("taskId") or "").strip()
        if outcome not in ("created", "reused", "rechecked") or not task_id:
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                f"Motrix Server 未能接纳该下载任务 ({outcome or 'unknown'})",
                int(HTTPStatus.BAD_GATEWAY),
            )
        return task_id

    def add_torrent(self, torrent_bytes: bytes, filename: str, host_save_dir: Path, task_name: str) -> str:
        effective_save_dir = _host_dir_to_container_path(
            host_save_dir,
            self.host_data_root,
            self.container_download_root,
        )
        safe_filename = _sanitize_torrent_filename(filename)
        req_payload: dict[str, Any] = {
            "type": "bt",
            "payload": {
                "kind": "torrent",
                "torrentBase64": base64.b64encode(torrent_bytes).decode("ascii"),
                "filename": safe_filename,
            },
            "selectedFiles": [],
            "saveDir": effective_save_dir,
            "displayName": task_name,
        }
        res = self._call_command("command:createTask", [req_payload])
        if not isinstance(res, dict):
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                "Motrix Server 未返回有效的种子任务创建结果",
                int(HTTPStatus.BAD_GATEWAY),
            )
        outcome = str(res.get("outcome") or "").strip()
        task_id = str(res.get("taskId") or "").strip()
        if outcome not in ("created", "reused", "rechecked") or not task_id:
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                f"Motrix Server 未能接纳该种子任务 ({outcome or 'unknown'})",
                int(HTTPStatus.BAD_GATEWAY),
            )
        return task_id

    def apply_action(self, engine_gid: str, action: str) -> None:
        if not engine_gid:
            raise SecurityBoundaryError("ENGINE_RPC_ERROR", "任务缺少 Motrix 任务标识", int(HTTPStatus.CONFLICT))
        if action == "pause":
            res = self._call_command("command:pauseTask", [engine_gid])
        elif action == "resume":
            res = self._call_command("command:resumeTask", [engine_gid])
        elif action == "delete":
            res = self._call_command(
                "command:removeTask",
                [{"taskId": engine_gid, "deleteWithFiles": False}],
            )
        else:
            raise ValueError(f"Unsupported engine action: {action!r}")

        if not isinstance(res, dict) or res.get("ok") is not True:
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                f"Motrix Server 未确认执行动作 {action}",
                int(HTTPStatus.BAD_GATEWAY),
            )

    def apply_speed_limits(self, download_mib: int, upload_mib: int) -> None:
        res = self._call_command(
            "command:updateSettings",
            [
                {
                    "speedLimit": {
                        "turtle": "off",
                        "base": {
                            "download": int(download_mib) * 1024 * 1024,
                            "upload": int(upload_mib) * 1024 * 1024,
                        },
                    }
                }
            ],
        )
        if not isinstance(res, dict) or res.get("saved") is not True:
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                "Motrix Server 未确认保存全局速率上限",
                int(HTTPStatus.BAD_GATEWAY),
            )

    def query_task_completion(self, engine_gid: str) -> dict[str, Any]:
        if not engine_gid:
            return {"engineCompleted": False, "files": []}
        detail = self._call_query("query:getTaskDetail", [engine_gid])
        if not isinstance(detail, dict):
            return {"engineCompleted": False, "files": [], "engineMissing": detail is None}

        status_str = str(detail.get("status") or "").strip().lower()
        transition_phase = str(detail.get("transitionPhase") or "idle").strip().lower()
        detail_type = str(detail.get("type") or "").strip().lower()
        detail_kind = str(detail.get("kind") or "").strip().lower()
        info_hash = str(detail.get("infoHash") or "").strip().lower()
        total_bytes = max(0, _safe_int(detail.get("totalBytes"), 0))
        downloaded_bytes = max(0, _safe_int(detail.get("downloadedBytes"), 0))
        raw_save_dir = detail.get("saveDir")
        save_dir_raw = raw_save_dir if isinstance(raw_save_dir, str) and raw_save_dir.strip() else ""
        save_dir = (
            _container_path_to_host_path(save_dir_raw, self.host_data_root, self.container_download_root)
            if save_dir_raw
            else ""
        )
        raw_disk_path = detail.get("diskPath")
        disk_path_raw = raw_disk_path if isinstance(raw_disk_path, str) and raw_disk_path.strip() else ""
        disk_path = (
            _container_path_to_host_path(disk_path_raw, self.host_data_root, self.container_download_root)
            if disk_path_raw
            else ""
        )
        raw_final_path = detail.get("finalPath")
        final_path_raw = raw_final_path if isinstance(raw_final_path, str) and raw_final_path.strip() else ""
        final_path = (
            _container_path_to_host_path(final_path_raw, self.host_data_root, self.container_download_root)
            if final_path_raw
            else ""
        )
        raw_final_name = detail.get("finalName")
        final_name = raw_final_name if isinstance(raw_final_name, str) and raw_final_name.strip() else ""

        is_bt_detail = detail_kind == "bt" or detail_type in ("bt", "magnet")
        raw_files = self._call_query("query:getTaskFiles", [engine_gid])
        selected_files: list[dict[str, Any]] = []
        if isinstance(raw_files, list):
            for f_entry in raw_files:
                if not isinstance(f_entry, dict):
                    continue
                if f_entry.get("selected", True) is False:
                    continue
                raw_rel_or_abs = f_entry.get("path")
                rel_or_abs = str(raw_rel_or_abs) if raw_rel_or_abs is not None else ""
                if not rel_or_abs or not rel_or_abs.strip():
                    continue
                mapped_path = _container_path_to_host_path(
                    rel_or_abs,
                    self.host_data_root,
                    self.container_download_root,
                )
                f_path_obj = Path(mapped_path)
                if f_path_obj.is_absolute():
                    resolved_str = mapped_path
                elif (
                    is_bt_detail
                    and disk_path
                    and disk_path != save_dir
                    and not disk_path.endswith(".motrix")
                ):
                    dp_obj = Path(disk_path)
                    norm_mapped = mapped_path.replace("\\", "/").lstrip("/")
                    if dp_obj.name == norm_mapped and not dp_obj.is_dir():
                        resolved_str = disk_path
                    elif norm_mapped.startswith(dp_obj.name + "/"):
                        resolved_str = str(dp_obj.parent / mapped_path)
                    elif (dp_obj / mapped_path).exists():
                        resolved_str = str(dp_obj / mapped_path)
                    elif save_dir:
                        resolved_str = str(Path(save_dir) / mapped_path)
                    else:
                        resolved_str = str(dp_obj / mapped_path)
                elif save_dir:
                    resolved_str = str(Path(save_dir) / mapped_path)
                else:
                    resolved_str = mapped_path
                raw_sz = f_entry.get("size")
                parsed_sz = _safe_int(raw_sz, -1)
                has_valid_sz = parsed_sz >= 0
                selected_files.append(
                    {
                        "path": resolved_str,
                        "size": parsed_sz,
                        "hasValidSize": has_valid_sz,
                        "completedBytes": _safe_int(f_entry.get("completedBytes"), -1),
                    }
                )

        if (
            not selected_files
            and (detail_kind == "direct" or detail_type in ("http", "ftp"))
        ):
            direct_target = final_path or (str(Path(save_dir) / final_name) if (save_dir and final_name) else "")
            if direct_target:
                selected_files.append(
                    {
                        "path": direct_target,
                        "size": total_bytes,
                        "hasValidSize": total_bytes > 0,
                        "completedBytes": _safe_int(detail.get("downloadedBytes"), -1),
                    }
                )

        is_metadata_only_magnet = detail_type == "magnet" and (
            not selected_files
            or (
                len(selected_files) == 1
                and (
                    selected_files[0]["path"].lower().endswith(".torrent")
                    or "[metadata]" in Path(selected_files[0]["path"]).name.lower()
                )
            )
        )
        all_files_done = bool(selected_files) and all(
            f["hasValidSize"] and f["completedBytes"] >= f["size"] for f in selected_files
        )
        manifest_total = sum(max(0, f["size"]) for f in selected_files)
        effective_total = manifest_total if manifest_total > 0 else total_bytes
        result_doc: dict[str, Any] = {
            "engineCompleted": (
                not is_metadata_only_magnet
                and status_str == "completed"
                and transition_phase == "idle"
                and effective_total > 0
                and downloaded_bytes >= effective_total
                and all_files_done
            ),
            "status": status_str,
            "totalBytes": effective_total,
            "downloadedBytes": downloaded_bytes,
            "downloadSpeed": max(0, _safe_int(detail.get("downloadSpeed"), 0)),
            "uploadSpeed": max(0, _safe_int(detail.get("uploadSpeed"), 0)),
            "files": [
                {
                    "path": f["path"],
                    "size": f["size"],
                    "completedBytes": f["completedBytes"],
                }
                for f in selected_files
            ],
        }
        if save_dir:
            result_doc["saveDir"] = save_dir
        if disk_path:
            result_doc["diskPath"] = disk_path
        if info_hash:
            result_doc["infoHash"] = info_hash
        return result_doc

    def _build_lightweight_task_state(self, item: dict[str, Any]) -> dict[str, Any]:
        status_str = str(item.get("status") or "").strip().lower()
        total_bytes = max(0, _safe_int(item.get("totalBytes"), 0))
        downloaded_bytes = max(0, _safe_int(item.get("downloadedBytes"), 0))
        raw_save_dir = item.get("saveDir")
        save_dir_raw = raw_save_dir if isinstance(raw_save_dir, str) and raw_save_dir.strip() else ""
        save_dir = (
            _container_path_to_host_path(save_dir_raw, self.host_data_root, self.container_download_root)
            if save_dir_raw
            else ""
        )
        raw_disk_path = item.get("diskPath")
        disk_path_raw = raw_disk_path if isinstance(raw_disk_path, str) and raw_disk_path.strip() else ""
        disk_path = (
            _container_path_to_host_path(disk_path_raw, self.host_data_root, self.container_download_root)
            if disk_path_raw
            else ""
        )
        info_hash = str(item.get("infoHash") or "").strip().lower()
        result_doc: dict[str, Any] = {
            "engineCompleted": False,
            "status": status_str,
            "totalBytes": total_bytes,
            "downloadedBytes": downloaded_bytes,
            "downloadSpeed": max(0, _safe_int(item.get("downloadSpeed"), 0)),
            "uploadSpeed": max(0, _safe_int(item.get("uploadSpeed"), 0)),
            "files": [],
        }
        if save_dir:
            result_doc["saveDir"] = save_dir
        if disk_path:
            result_doc["diskPath"] = disk_path
        if info_hash:
            result_doc["infoHash"] = info_hash
        return result_doc

    def query_tasks_batch(
        self,
        engine_gids: list[str],
        *,
        prefetched_tasks: list[dict[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        if not engine_gids:
            return {}
        listed = prefetched_tasks if prefetched_tasks is not None else self._list_engine_tasks()
        by_id: dict[str, dict[str, Any]] = {}
        for item in listed:
            if isinstance(item, dict):
                tid = str(item.get("id") or "").strip()
                if tid:
                    by_id[tid] = item
        results: dict[str, dict[str, Any]] = {}
        seen: set[str] = set()
        detail_gids: list[str] = []
        for raw_gid in engine_gids:
            gid = str(raw_gid or "").strip()
            if not gid or gid in seen:
                continue
            seen.add(gid)
            item = by_id.get(gid)
            if item is None:
                detail_gids.append(gid)
                continue
            status_str = str(item.get("status") or "").strip().lower()
            if status_str == "completed":
                detail_gids.append(gid)
            else:
                results[gid] = self._build_lightweight_task_state(item)

        unreachable_exc: BaseException | None = None
        for gid in detail_gids:
            # Absent from listTasks or completion candidate: lazily query detail/files
            try:
                results[gid] = self.query_task_completion(gid)
            except Exception as exc:
                if _is_engine_unreachable_exc(exc):
                    unreachable_exc = exc
                    break
                continue
        if unreachable_exc is not None and not results:
            raise unreachable_exc
        return results


MOTRIX_ENGINE_SPEC: dict[str, Any] = {
    "containerName": "xiaomi-hub-motrix",
    "defaultImage": "ghcr.io/agalwood/motrix-server:2.0.0-beta.40",
    "recommendedImages": [
        "ghcr.io/agalwood/motrix-server:2.0.0-beta.40",
        "ghcr.io/agalwood/motrix-server:latest",
    ],
    "loopbackBind": "127.0.0.1:8080:8080",
    "port": 8080,
    "memoryLimit": "384m",
    "pidsLimit": "192",
    "readOnly": True,
    "tmpfs": "/tmp:rw,noexec,nosuid,size=64m",
    "capAdd": (),
    "extraEnv": ("TZ=Asia/Shanghai",),
    "configMountTarget": "/data",
    "downloadMountTarget": "/downloads",
    "matchHostDataOwner": True,
    "configDirMode": 0o750,
    "probeIdleIoHardening": probe_motrix_idle_io_hardening,
    "syncConfigBeforeRun": sync_motrix_idle_settings,
}


def build_motrix_driver(
    *,
    engine_config_dir: Path | None = None,
    state_dir: Path | None = None,
    host_data_root: Path | None = None,
) -> MotrixServerRpcDriver:
    del state_dir
    op_tok_env = os.environ.get("MOTRIX_OPERATOR_TOKEN_FILE", "").strip()
    if op_tok_env:
        tok_path: Path | None = Path(op_tok_env)
    elif engine_config_dir is not None:
        tok_path = engine_config_dir / "operator-token"
    else:
        tok_path = Path("/data/plugin/motrix/engine-config/operator-token")
    return MotrixServerRpcDriver(
        api_url=os.environ.get("MOTRIX_API_URL", "").strip() or "http://127.0.0.1:8080",
        operator_token_file=tok_path,
        host_data_root=host_data_root,
        container_download_root=str(MOTRIX_ENGINE_SPEC["downloadMountTarget"]),
    )


register_download_provider(
    "motrix",
    engine_spec=MOTRIX_ENGINE_SPEC,
    driver_factory=build_motrix_driver,
)
