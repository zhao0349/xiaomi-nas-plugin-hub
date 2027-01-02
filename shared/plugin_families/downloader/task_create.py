"""URI, batch, and torrent task creation mixin for DownloadBackend."""

from __future__ import annotations

import base64
import copy
import json
import logging
import secrets
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any

from shared.plugin_runtime.security_io import SecurityBoundaryError

from .manifest import _format_bytes_compact, _snapshot_preexisting_target, _snapshot_save_dir_entries
from .validation import (
    MAX_BATCH_ITEMS,
    MAX_DOWNLOAD_STATE_BYTES,
    MAX_TORRENT_FILE_BYTES,
    MOTRIX_BTIH_WATCH_PREFIX,
    PENDING_TAG_PREFIX,
    _dl_log,
    _extract_btih_hex,
    _parse_torrent_metadata,
    _safe_int,
    _sanitize_inferred_name,
    _sanitize_torrent_filename,
    infer_download_task_name,
    validate_download_source_uri,
)


class DownloadTaskCreateMixin:
    """Single/batch URI submission, torrent upload, rollback, and progress reporting."""

    def _rollback_newly_added_engine_task_locked(
        self,
        engine_gid: str,
        existing_engine_gids: set[str],
        task_id: str,
        norm_save_path: str,
    ) -> bool:
        if not engine_gid or engine_gid in existing_engine_gids:
            return True
        has_unresolved_active_pending = any(g.startswith(PENDING_TAG_PREFIX) for g in existing_engine_gids)
        if engine_gid.startswith(PENDING_TAG_PREFIX):
            resolver = getattr(self.driver, "resolve_pending_gid", None)
            resolved_gid = ""
            if callable(resolver):
                try:
                    resolved_gid = str(resolver(engine_gid) or "")
                except Exception:
                    resolved_gid = ""
            if resolved_gid and not resolved_gid.startswith(PENDING_TAG_PREFIX):
                if resolved_gid in existing_engine_gids:
                    return True
                if not has_unresolved_active_pending:
                    try:
                        self.driver.apply_action(resolved_gid, "delete")
                        self._record_engine_list_change_locked({resolved_gid})
                        return True
                    except Exception:
                        pass
            self._enqueue_cancelled_pending_locked(
                task_id=task_id,
                pending_gid=engine_gid,
                norm_save_path=norm_save_path,
                resolved_gid=resolved_gid,
            )
            return False
        if has_unresolved_active_pending:
            self._enqueue_cancelled_pending_locked(
                task_id=task_id,
                pending_gid=f"{PENDING_TAG_PREFIX}rollback-{task_id}",
                norm_save_path=norm_save_path,
                resolved_gid=engine_gid,
            )
            return False
        try:
            self.driver.apply_action(engine_gid, "delete")
            self._record_engine_list_change_locked({engine_gid})
            return True
        except Exception:
            self._enqueue_cancelled_pending_locked(
                task_id=task_id,
                pending_gid=f"{PENDING_TAG_PREFIX}rollback-{task_id}",
                norm_save_path=norm_save_path,
                resolved_gid=engine_gid,
            )
            return False

    def create_task(self, *, source_uri: str, save_path: str) -> dict[str, Any]:
        valid_uri = validate_download_source_uri(source_uri, resolve_dns=True)
        norm_save_path, host_save_dir = self.sandbox.normalize_logical_and_host_path(save_path)

        with self._lock:
            self._reconcile_live_tasks_locked(poll_cancelled=False)
            candidate_btih = _extract_btih_hex(valid_uri)
            if candidate_btih is not None:
                for existing in self._state["tasks"]:
                    existing_gid = str(existing.get("engineGid") or "").lower()
                    existing_btih = _extract_btih_hex(str(existing.get("sourceUri") or ""))
                    if existing_gid == candidate_btih or existing_btih == candidate_btih:
                        raise SecurityBoundaryError(
                            "DUPLICATE_DOWNLOAD_TASK",
                            "相同的种子任务已在下载队列中，请勿重复添加",
                            int(HTTPStatus.CONFLICT),
                        )

            self._check_cancel_capacity_locked()

            idx = len(self._state["tasks"]) + 1
            inferred_name = infer_download_task_name(valid_uri, fallback_index=idx)
            preexisting_target = _snapshot_preexisting_target(host_save_dir / inferred_name)
            created_at_ns = time.time_ns()
            prefix = "qb" if self.provider_id == "qbittorrent" else "mx"
            task_id = f"{prefix}-task-{secrets.token_hex(6)}"
            peers_default = (
                "正在检索 DHT 与 Tracker 节点"
                if self.provider_id == "qbittorrent"
                else "Motrix Server 多通道握手中"
            )
            task = {
                "id": task_id,
                "engineGid": f"{PENDING_TAG_PREFIX}{'0' * 40}",
                "name": inferred_name,
                "sourceUri": valid_uri,
                "sizeText": "待解析",
                "expectedBytes": 0,
                "totalBytes": 0,
                "downloadedBytes": 0,
                "downloadedSizeText": "0 B",
                "createdAtNs": created_at_ns,
                "preexistingTarget": preexisting_target,
                "downloadSpeedText": "0 B/s",
                "uploadSpeedText": "0 B/s",
                "etaText": "引擎已接单 · 正在拉取远端种子元数据",
                "percent": 0,
                "serverConfirmedCompleted": False,
                "status": "transferring",
                "category": "downloading",
                "engineStatus": "",
                "savePath": norm_save_path,
                "peersText": peers_default,
            }
            projected_state = {
                **self._state,
                "tasks": [task, *self._state["tasks"]],
            }
            projected_encoded = (
                json.dumps(projected_state, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            if len(projected_encoded) > MAX_DOWNLOAD_STATE_BYTES:
                raise SecurityBoundaryError(
                    "STATE_CAPACITY_EXCEEDED",
                    "下载任务状态超出单文件安全存储上限，请先清理历史任务",
                    int(HTTPStatus.CONFLICT),
                )

            self.sandbox.ensure_pool_ready()
            _, pre_host_target = self.sandbox.normalize_logical_and_host_path(norm_save_path)
            rel_save_segs = pre_host_target.relative_to(self.sandbox.data_root).parts
            probe_dir = self.sandbox.data_root
            created_save_dirs: list[Path] = []
            for seg in rel_save_segs:
                probe_dir = probe_dir / seg
                if not probe_dir.exists() and not probe_dir.is_symlink():
                    created_save_dirs.append(probe_dir)

            def _rollback_created_save_dirs() -> None:
                for created_dir in reversed(created_save_dirs):
                    try:
                        if not created_dir.is_symlink():
                            created_dir.rmdir()
                    except OSError:
                        pass

            cleared_watch_ids: set[str] = set()
            prev_cancelled_before_watch_clear: list[dict[str, Any]] | None = None
            if candidate_btih is not None:
                watch_gid = f"{MOTRIX_BTIH_WATCH_PREFIX}{candidate_btih}"
                cur_cancelled = list(self._state.get("cancelledPending") or [])
                kept_cancelled = [
                    c for c in cur_cancelled if str(c.get("pendingGid") or "") != watch_gid
                ]
                if len(kept_cancelled) != len(cur_cancelled):
                    prev_cancelled_before_watch_clear = cur_cancelled
                    cleared_watch_ids = {
                        str(c.get("id") or "")
                        for c in cur_cancelled
                        if str(c.get("pendingGid") or "") == watch_gid and str(c.get("id") or "")
                    }
                    self._state["cancelledPending"] = kept_cancelled

            try:
                norm_save_path, host_save_dir = self.sandbox.ensure_host_dir(norm_save_path)
                task["savePath"] = norm_save_path
                preexisting_entries, snapshot_complete = _snapshot_save_dir_entries(host_save_dir)

                existing_engine_gids = {
                    str(t.get("engineGid") or "")
                    for t in self._state["tasks"]
                    if str(t.get("engineGid") or "")
                }
                supports_corr = bool(getattr(self.driver, "supports_correlation_tag", False))
                corr_tag = f"xmhub-{secrets.token_hex(8)}" if supports_corr else ""
                pre_pending_gid = f"{PENDING_TAG_PREFIX}{corr_tag}" if supports_corr else ""
                if supports_corr:
                    prev_subs = list(self._state.get("pendingSubmissions") or [])
                    self._state["pendingSubmissions"] = [
                        *prev_subs,
                        {
                            "id": task_id,
                            "pendingGid": pre_pending_gid,
                            "savePath": norm_save_path,
                            "cancelledAt": int(self.wall_clock()),
                        },
                    ]
                    try:
                        self._persist_locked()
                    except Exception:
                        if prev_subs:
                            self._state["pendingSubmissions"] = prev_subs
                        else:
                            self._state.pop("pendingSubmissions", None)
                        raise

                try:
                    if supports_corr:
                        engine_gid = str(
                            self.driver.add_uri(
                                valid_uri,
                                host_save_dir,
                                inferred_name,
                                correlation_tag=corr_tag,
                            )
                            or ""
                        )
                    else:
                        engine_gid = str(self.driver.add_uri(valid_uri, host_save_dir, inferred_name) or "")
                except SecurityBoundaryError as add_exc:
                    _dl_log(
                        self.provider_id,
                        logging.WARNING,
                        "engine_rpc_failed",
                        op="add_uri",
                        task_id=task_id,
                        error_code=add_exc.code,
                    )
                    if supports_corr:
                        rem_subs = [
                            s for s in (self._state.get("pendingSubmissions") or []) if s.get("id") != task_id
                        ]
                        if rem_subs:
                            self._state["pendingSubmissions"] = rem_subs
                        else:
                            self._state.pop("pendingSubmissions", None)
                        if not getattr(add_exc, "add_rejected", False) and add_exc.code != "ENGINE_UNCONFIGURED":
                            self._enqueue_cancelled_pending_locked(
                                task_id=task_id,
                                pending_gid=pre_pending_gid,
                                norm_save_path=norm_save_path,
                            )
                        else:
                            try:
                                self._persist_locked()
                            except Exception:
                                self._needs_persist_flush = True
                    raise
                except Exception as add_exc:
                    _dl_log(
                        self.provider_id,
                        logging.WARNING,
                        "engine_rpc_failed",
                        op="add_uri",
                        task_id=task_id,
                        exc_type=type(add_exc).__name__,
                    )
                    if supports_corr:
                        rem_subs = [
                            s for s in (self._state.get("pendingSubmissions") or []) if s.get("id") != task_id
                        ]
                        if rem_subs:
                            self._state["pendingSubmissions"] = rem_subs
                        else:
                            self._state.pop("pendingSubmissions", None)
                        self._enqueue_cancelled_pending_locked(
                            task_id=task_id,
                            pending_gid=pre_pending_gid,
                            norm_save_path=norm_save_path,
                        )
                    raise

                if supports_corr:
                    rem_subs = [
                        s for s in (self._state.get("pendingSubmissions") or []) if s.get("id") != task_id
                    ]
                    if rem_subs:
                        self._state["pendingSubmissions"] = rem_subs
                    else:
                        self._state.pop("pendingSubmissions", None)

                engine_gid = engine_gid.strip()
                if not engine_gid:
                    if supports_corr:
                        self._enqueue_cancelled_pending_locked(
                            task_id=task_id,
                            pending_gid=pre_pending_gid,
                            norm_save_path=norm_save_path,
                        )
                    raise SecurityBoundaryError(
                        "ENGINE_RPC_ERROR",
                        "下载引擎未返回有效的任务标识",
                        int(HTTPStatus.BAD_GATEWAY),
                    )

                if not engine_gid.startswith(PENDING_TAG_PREFIX):
                    if engine_gid in existing_engine_gids:
                        if supports_corr:
                            try:
                                self._persist_locked()
                            except Exception:
                                self._needs_persist_flush = True
                        raise SecurityBoundaryError(
                            "DUPLICATE_DOWNLOAD_TASK",
                            "该下载任务已存在于引擎队列中，请勿重复添加",
                            int(HTTPStatus.CONFLICT),
                        )
                task["engineGid"] = engine_gid
                task["etaText"] = (
                    "引擎已接单 · 正在拉取远端种子元数据"
                    if engine_gid.startswith(PENDING_TAG_PREFIX)
                    else "正在建立连接…"
                )
                try:
                    self._save_task_snapshot_locked(task_id, preexisting_entries, snapshot_complete)
                    self._state["tasks"].insert(0, task)
                    self._persist_locked()
                    self._bump_task_mutation_locked(task_id)
                except Exception:
                    self._state["tasks"] = [t for t in self._state["tasks"] if t["id"] != task_id]
                    self._delete_task_artifacts_locked(task_id)
                    deleted_immediately = self._rollback_newly_added_engine_task_locked(
                        engine_gid, existing_engine_gids, task_id, norm_save_path
                    )
                    if supports_corr and deleted_immediately:
                        try:
                            self._persist_locked()
                        except Exception:
                            self._needs_persist_flush = True
                    raise
                if cleared_watch_ids:
                    self._purge_task_artifacts_locked(cleared_watch_ids)
                _dl_log(self.provider_id, logging.INFO, "download_task_created", task_id=task_id, kind=task.get("kind"))
                return self._public_task_view(task)
            except Exception:
                if prev_cancelled_before_watch_clear is not None:
                    self._state["cancelledPending"] = prev_cancelled_before_watch_clear
                    if supports_corr:
                        self._needs_persist_flush = True
                _rollback_created_save_dirs()
                raise

    def create_tasks_batch(self, *, source_uris: list[Any], save_path: str) -> dict[str, Any]:
        if not isinstance(source_uris, list) or len(source_uris) == 0:
            raise SecurityBoundaryError("INVALID_BATCH_SIZE", "批量下载链接列表不能为空", int(HTTPStatus.BAD_REQUEST))
        if len(source_uris) > MAX_BATCH_ITEMS:
            raise SecurityBoundaryError(
                "BATCH_LIMIT_EXCEEDED",
                f"单次最多支持批量添加 {MAX_BATCH_ITEMS} 条下载链接",
                int(HTTPStatus.BAD_REQUEST),
            )
        # Validate save_path upfront so forbidden paths fail immediately.
        self.sandbox.normalize_logical_and_host_path(save_path)
        results: list[dict[str, Any]] = []
        created_tasks: list[dict[str, Any]] = []
        for idx, raw_uri in enumerate(source_uris):
            uri_str = raw_uri if isinstance(raw_uri, str) else ""
            if not isinstance(raw_uri, str) or not raw_uri.strip():
                results.append(
                    {
                        "index": idx,
                        "sourceUri": uri_str,
                        "ok": False,
                        "error": "下载链接必须为非空字符串",
                        "errorCode": "INVALID_DOWNLOAD_URI",
                    }
                )
                continue
            try:
                task = self.create_task(source_uri=uri_str, save_path=save_path)
            except SecurityBoundaryError as exc:
                results.append(
                    {
                        "index": idx,
                        "sourceUri": uri_str.strip(),
                        "ok": False,
                        "error": exc.message,
                        "errorCode": exc.code,
                    }
                )
            else:
                created_tasks.append(task)
                results.append({"index": idx, "sourceUri": uri_str.strip(), "ok": True, "task": task})
        return {
            "ok": True,
            "createdCount": len(created_tasks),
            "failedCount": len(results) - len(created_tasks),
            "tasks": created_tasks,
            "results": results,
        }

    def _create_single_torrent_task(
        self,
        *,
        torrent_bytes: bytes,
        filename: str,
        save_path: str,
        fallback_index: int = 1,
    ) -> dict[str, Any]:
        info_hash, embedded_name = _parse_torrent_metadata(torrent_bytes)
        norm_save_path, host_save_dir = self.sandbox.normalize_logical_and_host_path(save_path)
        safe_filename = _sanitize_torrent_filename(filename, fallback_index=fallback_index)
        stem_fallback = safe_filename[:-8] if safe_filename.lower().endswith(".torrent") else safe_filename
        inferred_name = _sanitize_inferred_name(embedded_name or stem_fallback, fallback_index)
        synthetic_uri = f"magnet:?xt=urn:btih:{info_hash}" if info_hash else ""

        add_torrent_fn = getattr(self.driver, "add_torrent", None)
        if not callable(add_torrent_fn):
            raise SecurityBoundaryError(
                "ENGINE_UNSUPPORTED",
                "当前下载引擎驱动不支持上传 .torrent 种子文件",
                int(HTTPStatus.NOT_IMPLEMENTED),
            )

        with self._lock:
            self._reconcile_live_tasks_locked(poll_cancelled=False)
            if info_hash is not None:
                for existing in self._state["tasks"]:
                    existing_gid = str(existing.get("engineGid") or "").lower()
                    existing_btih = _extract_btih_hex(str(existing.get("sourceUri") or ""))
                    if existing_gid == info_hash or existing_btih == info_hash:
                        raise SecurityBoundaryError(
                            "DUPLICATE_DOWNLOAD_TASK",
                            "相同的种子任务已在下载队列中，请勿重复添加",
                            int(HTTPStatus.CONFLICT),
                        )

            self._check_cancel_capacity_locked()
            preexisting_target = _snapshot_preexisting_target(host_save_dir / inferred_name)
            created_at_ns = time.time_ns()
            prefix = "qb" if self.provider_id == "qbittorrent" else "mx"
            task_id = f"{prefix}-task-{secrets.token_hex(6)}"
            peers_default = (
                "正在检索 DHT 与 Tracker 节点"
                if self.provider_id == "qbittorrent"
                else "Motrix Server 多通道握手中"
            )
            task = {
                "id": task_id,
                "engineGid": f"{PENDING_TAG_PREFIX}{'0' * 40}",
                "name": inferred_name,
                "sourceUri": synthetic_uri,
                "sizeText": "待解析",
                "expectedBytes": 0,
                "totalBytes": 0,
                "downloadedBytes": 0,
                "downloadedSizeText": "0 B",
                "createdAtNs": created_at_ns,
                "preexistingTarget": preexisting_target,
                "downloadSpeedText": "0 B/s",
                "uploadSpeedText": "0 B/s",
                "etaText": "种子文件已提交 · 正在连接节点",
                "percent": 0,
                "serverConfirmedCompleted": False,
                "status": "transferring",
                "category": "downloading",
                "engineStatus": "",
                "savePath": norm_save_path,
                "peersText": peers_default,
            }
            projected_state = {**self._state, "tasks": [task, *self._state["tasks"]]}
            projected_encoded = (
                json.dumps(projected_state, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            if len(projected_encoded) > MAX_DOWNLOAD_STATE_BYTES:
                raise SecurityBoundaryError(
                    "STATE_CAPACITY_EXCEEDED",
                    "下载任务状态超出单文件安全存储上限，请先清理历史任务",
                    int(HTTPStatus.CONFLICT),
                )

            self.sandbox.ensure_pool_ready()
            _, pre_host_target = self.sandbox.normalize_logical_and_host_path(norm_save_path)
            rel_save_segs = pre_host_target.relative_to(self.sandbox.data_root).parts
            probe_dir = self.sandbox.data_root
            created_save_dirs: list[Path] = []
            for seg in rel_save_segs:
                probe_dir = probe_dir / seg
                if not probe_dir.exists() and not probe_dir.is_symlink():
                    created_save_dirs.append(probe_dir)

            def _rollback_created_save_dirs() -> None:
                for created_dir in reversed(created_save_dirs):
                    try:
                        if not created_dir.is_symlink():
                            created_dir.rmdir()
                    except OSError:
                        pass

            try:
                norm_save_path, host_save_dir = self.sandbox.ensure_host_dir(norm_save_path)
                task["savePath"] = norm_save_path
                preexisting_entries, snapshot_complete = _snapshot_save_dir_entries(host_save_dir)
                existing_engine_gids = {
                    str(t.get("engineGid") or "")
                    for t in self._state["tasks"]
                    if str(t.get("engineGid") or "")
                }
                supports_corr = bool(getattr(self.driver, "supports_correlation_tag", False))
                corr_tag = f"xmhub-{secrets.token_hex(8)}" if supports_corr else ""
                pre_pending_gid = f"{PENDING_TAG_PREFIX}{corr_tag}" if supports_corr else ""
                if supports_corr:
                    prev_subs = list(self._state.get("pendingSubmissions") or [])
                    self._state["pendingSubmissions"] = [
                        *prev_subs,
                        {
                            "id": task_id,
                            "pendingGid": pre_pending_gid,
                            "savePath": norm_save_path,
                            "cancelledAt": int(self.wall_clock()),
                        },
                    ]
                    try:
                        self._persist_locked()
                    except Exception:
                        if prev_subs:
                            self._state["pendingSubmissions"] = prev_subs
                        else:
                            self._state.pop("pendingSubmissions", None)
                        raise

                try:
                    if supports_corr:
                        engine_gid = str(
                            add_torrent_fn(
                                torrent_bytes,
                                safe_filename,
                                host_save_dir,
                                inferred_name,
                                correlation_tag=corr_tag,
                                info_hash=info_hash,
                            )
                            or ""
                        )
                    else:
                        engine_gid = str(
                            add_torrent_fn(torrent_bytes, safe_filename, host_save_dir, inferred_name) or ""
                        )
                except SecurityBoundaryError as add_exc:
                    _dl_log(
                        self.provider_id,
                        logging.WARNING,
                        "engine_rpc_failed",
                        op="add_torrent",
                        task_id=task_id,
                        error_code=add_exc.code,
                    )
                    if supports_corr:
                        rem_subs = [
                            s for s in (self._state.get("pendingSubmissions") or []) if s.get("id") != task_id
                        ]
                        if rem_subs:
                            self._state["pendingSubmissions"] = rem_subs
                        else:
                            self._state.pop("pendingSubmissions", None)
                        if not getattr(add_exc, "add_rejected", False) and add_exc.code != "ENGINE_UNCONFIGURED":
                            self._enqueue_cancelled_pending_locked(
                                task_id=task_id,
                                pending_gid=pre_pending_gid,
                                norm_save_path=norm_save_path,
                            )
                        else:
                            try:
                                self._persist_locked()
                            except Exception:
                                self._needs_persist_flush = True
                    raise
                except Exception as add_exc:
                    _dl_log(
                        self.provider_id,
                        logging.WARNING,
                        "engine_rpc_failed",
                        op="add_torrent",
                        task_id=task_id,
                        exc_type=type(add_exc).__name__,
                    )
                    if supports_corr:
                        rem_subs = [
                            s for s in (self._state.get("pendingSubmissions") or []) if s.get("id") != task_id
                        ]
                        if rem_subs:
                            self._state["pendingSubmissions"] = rem_subs
                        else:
                            self._state.pop("pendingSubmissions", None)
                        self._enqueue_cancelled_pending_locked(
                            task_id=task_id,
                            pending_gid=pre_pending_gid,
                            norm_save_path=norm_save_path,
                        )
                    raise

                if supports_corr:
                    rem_subs = [
                        s for s in (self._state.get("pendingSubmissions") or []) if s.get("id") != task_id
                    ]
                    if rem_subs:
                        self._state["pendingSubmissions"] = rem_subs
                    else:
                        self._state.pop("pendingSubmissions", None)

                engine_gid = engine_gid.strip()
                if not engine_gid:
                    if supports_corr:
                        self._enqueue_cancelled_pending_locked(
                            task_id=task_id,
                            pending_gid=pre_pending_gid,
                            norm_save_path=norm_save_path,
                        )
                    raise SecurityBoundaryError(
                        "ENGINE_RPC_ERROR",
                        "下载引擎未返回有效的种子任务标识",
                        int(HTTPStatus.BAD_GATEWAY),
                    )
                if not engine_gid.startswith(PENDING_TAG_PREFIX) and engine_gid in existing_engine_gids:
                    if supports_corr:
                        try:
                            self._persist_locked()
                        except Exception:
                            self._needs_persist_flush = True
                    raise SecurityBoundaryError(
                        "DUPLICATE_DOWNLOAD_TASK",
                        "该种子任务已存在于引擎队列中，请勿重复添加",
                        int(HTTPStatus.CONFLICT),
                    )
                task["engineGid"] = engine_gid
                task["etaText"] = (
                    "引擎已接单 · 正在解析种子文件"
                    if engine_gid.startswith(PENDING_TAG_PREFIX)
                    else "正在建立连接…"
                )
                try:
                    self._save_task_snapshot_locked(task_id, preexisting_entries, snapshot_complete)
                    self._state["tasks"].insert(0, task)
                    self._persist_locked()
                except Exception:
                    self._state["tasks"] = [t for t in self._state["tasks"] if t["id"] != task_id]
                    self._delete_task_artifacts_locked(task_id)
                    deleted_immediately = self._rollback_newly_added_engine_task_locked(
                        engine_gid, existing_engine_gids, task_id, norm_save_path
                    )
                    if supports_corr and deleted_immediately:
                        try:
                            self._persist_locked()
                        except Exception:
                            self._needs_persist_flush = True
                    raise
                _dl_log(self.provider_id, logging.INFO, "download_torrent_task_created", task_id=task_id)
                return self._public_task_view(task)
            except Exception:
                _rollback_created_save_dirs()
                raise

    def create_torrent_tasks(self, *, torrents: list[Any], save_path: str) -> dict[str, Any]:
        if not isinstance(torrents, list) or len(torrents) == 0:
            raise SecurityBoundaryError("INVALID_BATCH_SIZE", "请至少上传一个 .torrent 种子文件", int(HTTPStatus.BAD_REQUEST))
        if len(torrents) > MAX_BATCH_ITEMS:
            raise SecurityBoundaryError(
                "BATCH_LIMIT_EXCEEDED",
                f"单次最多支持上传 {MAX_BATCH_ITEMS} 个 .torrent 种子文件",
                int(HTTPStatus.BAD_REQUEST),
            )
        self.sandbox.normalize_logical_and_host_path(save_path)
        max_b64_len = (MAX_TORRENT_FILE_BYTES * 4 // 3) + 16
        results: list[dict[str, Any]] = []
        created_tasks: list[dict[str, Any]] = []
        for idx, item in enumerate(torrents):
            if not isinstance(item, dict):
                results.append(
                    {
                        "index": idx,
                        "filename": "",
                        "ok": False,
                        "error": "种子文件条目格式无效",
                        "errorCode": "INVALID_TORRENT_FILE",
                    }
                )
                continue
            raw_fname = item.get("filename")
            fname = str(raw_fname).strip() if isinstance(raw_fname, str) else ""
            raw_b64 = item.get("contentBase64")
            if not isinstance(raw_b64, str) or not raw_b64.strip():
                results.append(
                    {
                        "index": idx,
                        "filename": fname,
                        "ok": False,
                        "error": "缺少种子文件 Base64 内容",
                        "errorCode": "INVALID_TORRENT_FILE",
                    }
                )
                continue
            compact_b64 = "".join(raw_b64.split())
            if len(compact_b64) > max_b64_len:
                results.append(
                    {
                        "index": idx,
                        "filename": fname,
                        "ok": False,
                        "error": "单个 .torrent 文件超出 2 MiB 大小限制",
                        "errorCode": "TORRENT_TOO_LARGE",
                    }
                )
                continue
            try:
                torrent_bytes = base64.b64decode(compact_b64, validate=True)
            except Exception:
                results.append(
                    {
                        "index": idx,
                        "filename": fname,
                        "ok": False,
                        "error": "种子文件 Base64 编码无效",
                        "errorCode": "INVALID_TORRENT_FILE",
                    }
                )
                continue
            try:
                task = self._create_single_torrent_task(
                    torrent_bytes=torrent_bytes,
                    filename=fname,
                    save_path=save_path,
                    fallback_index=idx + 1,
                )
            except SecurityBoundaryError as exc:
                results.append(
                    {
                        "index": idx,
                        "filename": fname,
                        "ok": False,
                        "error": exc.message,
                        "errorCode": exc.code,
                    }
                )
            else:
                created_tasks.append(task)
                results.append({"index": idx, "filename": fname, "ok": True, "task": task})
        return {
            "ok": True,
            "createdCount": len(created_tasks),
            "failedCount": len(results) - len(created_tasks),
            "tasks": created_tasks,
            "results": results,
        }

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
            prev_task = copy.deepcopy(task)
            clamped = max(0, min(100, int(percent)))
            task["percent"] = clamped
            if size_text is not None:
                task["sizeText"] = size_text
            if expected_bytes is not None:
                task["expectedBytes"] = max(0, int(expected_bytes))
                task["totalBytes"] = max(0, int(expected_bytes))
            eff_total = max(0, _safe_int(task.get("totalBytes"), _safe_int(task.get("expectedBytes"), 0)))
            if eff_total > 0:
                dl_bytes = eff_total if clamped >= 100 else int(round((clamped / 100.0) * eff_total))
                task["downloadedBytes"] = dl_bytes
                task["downloadedSizeText"] = _format_bytes_compact(dl_bytes)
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
                task["etaText"] = "传输中"
            try:
                self._persist_locked()
                self._bump_task_mutation_locked(task_id)
            except Exception:
                task.clear()
                task.update(prev_task)
                raise
            return self._public_task_view(task)
