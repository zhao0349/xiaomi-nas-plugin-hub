"""Deferred cancel and file-cleanup reconciliation mixin for DownloadBackend."""

from __future__ import annotations

import copy
import json
import logging
from http import HTTPStatus
from pathlib import Path
from typing import Any

from shared.plugin_runtime.security_io import (
    SecurityBoundaryError,
    atomic_write_private_bytes,
    read_private_json,
)

from .validation import (
    CANCEL_PAUSE_RETRY_SEC,
    MAX_CANCELLED_PENDING_ENTRIES,
    MAX_CLEANUP_MANIFEST_BYTES,
    MOTRIX_BTIH_WATCH_PREFIX,
    PENDING_TAG_PREFIX,
    SAFE_TASK_ID_RE,
    _cleanup_incomplete,
    _cleanup_manifest_rows,
    _dl_log,
    _extract_btih_hex,
    _is_engine_unreachable_exc,
    _path_present,
    _safe_finite_float,
    _safe_int,
)


class DownloadCancelReconcileMixin:
    """Deferred cancellation, cleanup manifest merging, and pending file cleanup."""

    @staticmethod
    def _merge_cleanup_manifests(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(base, dict) or not base:
            merged_out = dict(incoming) if isinstance(incoming, dict) else {}
        elif not isinstance(incoming, dict) or not incoming:
            merged_out = dict(base)
        else:
            merged_files: dict[str, dict[str, Any]] = {}
            order_keys: list[str] = []
            for src_manifest in (base, incoming):
                for f_ent in src_manifest.get("files") or []:
                    if not isinstance(f_ent, dict):
                        continue
                    fk = str(f_ent.get("path") if f_ent.get("path") is not None else (f_ent.get("relPath") or ""))
                    if not fk:
                        continue
                    prev_ent = merged_files.get(fk)
                    if prev_ent is None:
                        merged_files[fk] = dict(f_ent)
                        order_keys.append(fk)
                    else:
                        comb = {**prev_ent, **f_ent}
                        comb["cleanupIncomplete"] = (_cleanup_incomplete(prev_ent) and _cleanup_incomplete(f_ent))
                        comb["size"] = max(_safe_int(prev_ent.get("size"), 0), _safe_int(f_ent.get("size"), 0))
                        comb["completedBytes"] = max(
                            _safe_int(prev_ent.get("completedBytes"), 0),
                            _safe_int(f_ent.get("completedBytes"), 0),
                        )
                        comb["progress"] = max(
                            _safe_finite_float(prev_ent.get("progress"), 0.0, lo=0.0, hi=1.0),
                            _safe_finite_float(f_ent.get("progress"), 0.0, lo=0.0, hi=1.0),
                        )
                        merged_files[fk] = comb
            merged_out = {
                **base,
                **incoming,
                "engineCompleted": bool(base.get("engineCompleted")) or bool(incoming.get("engineCompleted")),
                "downloadedBytes": max(
                    _safe_int(base.get("downloadedBytes"), 0),
                    _safe_int(incoming.get("downloadedBytes"), 0),
                ),
                "progress": max(
                    _safe_finite_float(base.get("progress"), 0.0, lo=0.0, hi=1.0),
                    _safe_finite_float(incoming.get("progress"), 0.0, lo=0.0, hi=1.0),
                ),
                # Never adopt a replacement or a previously missing file on retry.
                "cleanupStats": ({**incoming["cleanupStats"], **base["cleanupStats"]}
                                 if isinstance(base.get("cleanupStats"), dict)
                                 and isinstance(incoming.get("cleanupStats"), dict) else None),
                "files": [merged_files[k] for k in order_keys],
            }

        disk_paths: list[str] = []
        for src in (base, incoming):
            if not isinstance(src, dict):
                continue
            candidates: list[Any] = []
            if isinstance(src.get("diskPaths"), list):
                candidates.extend(src["diskPaths"])
            if src.get("diskPath"):
                candidates.append(src["diskPath"])
            for dp in candidates:
                if isinstance(dp, str) and dp.strip() and dp not in disk_paths:
                    disk_paths.append(dp)
        if disk_paths:
            merged_out["diskPaths"] = disk_paths
            merged_out["diskPath"] = disk_paths[0]
        info_hash = ""
        for src in (incoming, base):
            if isinstance(src, dict) and isinstance(src.get("infoHash"), str) and src["infoHash"].strip():
                info_hash = src["infoHash"].strip().lower()
                break
        if info_hash:
            merged_out["infoHash"] = info_hash
        return merged_out

    @staticmethod
    def _narrow_cancel_scope(first: dict[str, Any], stopped: dict[str, Any]) -> dict[str, Any]:
        """Repeated reads of one GID can revoke cleanup rights, never grant more."""
        if stopped.get("engineMissing"):
            # A lost delete response is recoverable only from a *stopped* snapshot.
            return first if first.get("stopConfirmed") is True else {"files": [], "cleanupStats": {}}
        latest = {}
        for row in _cleanup_manifest_rows(stopped):
            if not isinstance(row, dict):
                continue
            path = str(row.get("path") or row.get("relPath") or "")
            if path not in latest or _cleanup_incomplete(row) is not True:
                latest[path] = row
        files = []
        first_paths = set()
        for row in first.get("files") or []:
            if not isinstance(row, dict):
                continue
            path = str(row.get("path") or row.get("relPath") or "")
            first_paths.add(path)
            current = latest.get(path)
            if _cleanup_incomplete(row) is True:
                row = current if current is not None else {**row, "cleanupIncomplete": False}
            files.append(row)
        # A newly selected payload may have the name (and fingerprint) of an inferred sidecar.
        files.extend({**row, "cleanupIncomplete": False}
                     for path, row in latest.items() if path not in first_paths)
        return {**first, "files": files, "stopConfirmed": True,
                "engineCompleted": bool(first.get("engineCompleted") or stopped.get("engineCompleted"))}

    def _task_cleanup_manifest_file(self, task_id: str) -> Path:
        if not SAFE_TASK_ID_RE.fullmatch(task_id):
            raise SecurityBoundaryError("INVALID_TASK_ID", "下载任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self.cleanup_manifests_dir / f"{task_id}.json"

    def _save_task_cleanup_manifest_locked(
        self,
        task_id: str,
        manifest: dict[str, Any],
    ) -> dict[str, Any]:
        if not SAFE_TASK_ID_RE.fullmatch(task_id) or not isinstance(manifest, dict) or not manifest:
            return {}
        files = list(manifest.get("files") or [])
        base_doc: dict[str, Any] = {
            "engineCompleted": bool(manifest.get("engineCompleted")),
            "downloadedBytes": max(0, _safe_int(manifest.get("downloadedBytes"), 0)),
            "progress": _safe_finite_float(manifest.get("progress"), 0.0, lo=0.0, hi=1.0),
            "files": files,
            "cleanupStats": manifest.get("cleanupStats"),
        }
        if manifest.get("stopConfirmed") is True:
            base_doc["stopConfirmed"] = True
        raw_dp = manifest.get("diskPath")
        if isinstance(raw_dp, str) and raw_dp.strip():
            base_doc["diskPath"] = raw_dp
        raw_dps = manifest.get("diskPaths")
        if isinstance(raw_dps, list):
            clean_dps = [p for p in raw_dps if isinstance(p, str) and p.strip()]
            if clean_dps:
                base_doc["diskPaths"] = list(dict.fromkeys(clean_dps))
        raw_ih = manifest.get("infoHash")
        if isinstance(raw_ih, str) and raw_ih.strip():
            base_doc["infoHash"] = raw_ih.strip().lower()
        encoded = (json.dumps(base_doc, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > MAX_CLEANUP_MANIFEST_BYTES:
            # Never keep an unbounded map (or relearn the identities that did not fit).
            base_doc["cleanupStats"] = None
            lo, hi = 0, len(files)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                cand_doc = {**base_doc, "files": files[:mid]}
                cand_enc = (
                    json.dumps(cand_doc, ensure_ascii=False, separators=(",", ":")) + "\n"
                ).encode("utf-8")
                if len(cand_enc) <= MAX_CLEANUP_MANIFEST_BYTES:
                    lo = mid
                else:
                    hi = mid - 1
            base_doc["files"] = files[:lo]
            encoded = (json.dumps(base_doc, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        atomic_write_private_bytes(self._task_cleanup_manifest_file(task_id), encoded, mode=0o600)
        return base_doc  # Only the scope that actually fit on disk can survive a retry.

    def _load_task_cleanup_manifest_locked(self, entry: dict[str, Any]) -> dict[str, Any]:
        task_id = str(entry.get("id") or "")
        if SAFE_TASK_ID_RE.fullmatch(task_id):
            cm_path = self._task_cleanup_manifest_file(task_id)
            if _path_present(cm_path):
                try:
                    loaded = read_private_json(cm_path, default=None, max_bytes=MAX_CLEANUP_MANIFEST_BYTES)
                    if isinstance(loaded, dict):
                        return loaded
                except SecurityBoundaryError:
                    inline_manifest = entry.get("preDeleteManifest")
                    return dict(inline_manifest) if isinstance(inline_manifest, dict) else {}
        inline_manifest = entry.get("preDeleteManifest")
        return dict(inline_manifest) if isinstance(inline_manifest, dict) else {}

    def _delete_task_cleanup_manifest_locked(self, task_id: str) -> None:
        if SAFE_TASK_ID_RE.fullmatch(task_id):
            self._task_cleanup_manifest_file(task_id).unlink(missing_ok=True)

    def _enqueue_pending_file_cleanup_locked(
        self,
        task: dict[str, Any],
        pre_delete_manifest: dict[str, Any],
    ) -> None:
        cleanup_list = list(self._state.get("pendingFileCleanup") or [])
        task_id = str(task.get("id") or "")
        if not task_id or any(str(f.get("id") or "") == task_id for f in cleanup_list):
            return
        if isinstance(pre_delete_manifest, dict) and pre_delete_manifest and not task.get("serverConfirmedCompleted"):
            self._save_task_cleanup_manifest_locked(task_id, pre_delete_manifest)
        cleanup_list.append(
            {
                "id": task_id,
                "name": str(task.get("name") or ""),
                "savePath": str(task.get("savePath") or ""),
                "createdAtNs": int(task.get("createdAtNs") or 0),
                "preexistingTarget": task.get("preexistingTarget"),
                "serverConfirmedCompleted": bool(task.get("serverConfirmedCompleted")),
                "percent": int(task.get("percent") or 0),
            }
        )
        self._state["pendingFileCleanup"] = cleanup_list
        self._wake_reconciler.set()

    def _reconcile_pending_file_cleanup_locked(self, *, cleanup_ids: set[str] | None = None) -> bool:
        cleanup_list = list(self._state.get("pendingFileCleanup") or [])
        if not cleanup_list:
            return False
        remaining: list[dict[str, Any]] = []
        dirty = False
        for item in cleanup_list:
            item_id = str(item.get("id") or "")
            manifest = self._load_task_cleanup_manifest_locked(item)
            if self._cleanup_task_files_locked(item, manifest) is not None:
                if cleanup_ids is not None:
                    if item_id:
                        cleanup_ids.add(item_id)
                else:
                    self._delete_task_artifacts_locked(item_id)
                dirty = True
            else:
                remaining.append(item)
        if dirty:
            self._state["pendingFileCleanup"] = remaining
        return dirty

    def _check_cancel_capacity_locked(self, *, replacing: str = "") -> None:
        def full() -> bool:
            pending = self._state["cancelledPending"]
            return len(pending) >= MAX_CANCELLED_PENDING_ENTRIES and (
                not replacing or sum(c.get("pendingGid") != replacing for c in pending) >= MAX_CANCELLED_PENDING_ENTRIES
            )

        if not full():
            return
        prev = copy.deepcopy(self._state)
        cleared: set[str] = set()
        try:
            if self._reconcile_cancelled_pending_locked(poll_unresolved=True, cleanup_ids=cleared):
                self._persist_locked()
        except Exception:
            self._state = prev
            raise
        self._purge_task_artifacts_locked(cleared)
        if full():
            raise SecurityBoundaryError("CANCEL_QUEUE_FULL", "待确认撤销的种子任务队列已满，请稍后重试", 409)

    def _reconcile_cancelled_pending_locked(
        self,
        *,
        poll_unresolved: bool = True,
        cleanup_ids: set[str],
        removed_engine_ids: set[str] | None = None,
    ) -> bool:
        pending_list = list(self._state.get("cancelledPending") or [])
        if not pending_list:
            return False
        resolver = getattr(self.driver, "resolve_pending_gid", None)
        remaining: list[dict[str, Any]] = []
        dirty = False
        # A pool can return just as a BT successor appears. While the watch owns
        # this cancellation, a separate disk retry must not unlink a live payload.
        watches = {entry.get("id"): entry for entry in pending_list if entry.get("deleteWithFiles")
                   and str(entry.get("pendingGid") or "").startswith(MOTRIX_BTIH_WATCH_PREFIX)}
        file_retries = self._state.get("pendingFileCleanup") or []
        for retry in file_retries:
            watch = watches.get(retry.get("id"))
            if watch is not None:
                watch["watchCleanupPending"] = True
                dirty = True
        if dirty:
            self._state["pendingFileCleanup"] = [retry for retry in file_retries if retry.get("id") not in watches]
        active_gids = {str(t.get("engineGid") or "") for t in self._state["tasks"]}
        pending_hashes = self._pending_source_hashes(self._state["tasks"])
        allow_network_poll = poll_unresolved or len(pending_list) <= 4

        def retry_pause_or_keep_files(record: dict[str, Any], engine_ids: list[str]) -> None:
            nonlocal dirty
            now = int(self.wall_clock())
            # Ordinary pending tags have no expiry while waiting for their GID.
            # Start their stop-confirmation budget only after a real refusal.
            if "expiresAt" not in record:
                record["expiresAt"] = now + CANCEL_PAUSE_RETRY_SEC
                dirty = True
            if now < _safe_int(record["expiresAt"], 0):
                remaining.append(record)
            else:
                dirty = True
                cleanup_ids.add(str(record.get("id") or ""))
                # Both drivers remove the engine record with file deletion disabled.
                # Only use IDs the caller already checked against active Hub tasks.
                unconfirmed = 0
                for engine_id in engine_ids:
                    try:
                        self.driver.apply_action(engine_id, "delete")
                        if removed_engine_ids is not None:
                            removed_engine_ids.add(engine_id)
                    except Exception as exc:
                        unconfirmed += 1
                        _dl_log(self.provider_id, logging.WARNING, "cancel_engine_record_unconfirmed",
                                persist=True, task_id=record.get("id"), exc_type=type(exc).__name__)
                _dl_log(self.provider_id, logging.WARNING, "cancel_scope_expired_files_kept",
                        persist=True, task_id=record.get("id"), unconfirmed=unconfirmed)

        for idx, item in enumerate(pending_list):
            pending_gid = str(item.get("pendingGid") or "")
            item_id = str(item.get("id") or "")
            if pending_gid.startswith(MOTRIX_BTIH_WATCH_PREFIX):
                watch_btih = pending_gid[len(MOTRIX_BTIH_WATCH_PREFIX) :].strip().lower()
                active_btihs = {
                    h
                    for h in (_extract_btih_hex(str(t.get("sourceUri") or "")) for t in self._state["tasks"])
                    if h
                }
                if not watch_btih or watch_btih in active_btihs:
                    cleanup_ids.add(item_id)
                    dirty = True
                    continue
                find_related = getattr(self.driver, "find_related_task_ids", None)
                if not callable(find_related):
                    cleanup_ids.add(item_id)
                    dirty = True
                    continue
                if not allow_network_poll:
                    remaining.append(item)
                    continue
                try:
                    stray_ids = [
                        sid
                        for sid in find_related("", info_hash=watch_btih, exclude_task_ids=active_gids)
                        if sid and sid not in active_gids
                    ]
                except Exception as exc:
                    remaining.append(item)
                    if _is_engine_unreachable_exc(exc):
                        remaining.extend(pending_list[idx + 1 :])
                        break
                    continue
                if stray_ids:
                    pre_delete_manifest = (
                        self._load_task_cleanup_manifest_locked(item) if item.get("deleteWithFiles") else {}
                    )
                    engine_unreachable = False
                    if item.get("deleteWithFiles") and not item.get("serverConfirmedCompleted"):
                        retry_pause = False
                        for stray_id in stray_ids:
                            try:
                                queried = self._cancel_manifest(item, stray_id)
                                pre_delete_manifest = self._merge_cleanup_manifests(pre_delete_manifest, queried)
                            except Exception as exc:
                                if isinstance(exc, SecurityBoundaryError) and exc.code == "DELETE_SCOPE_CHANGED":
                                    retry_pause = True
                                    break
                                if _is_engine_unreachable_exc(exc):
                                    remaining.append(item)
                                    remaining.extend(pending_list[idx + 1 :])
                                    engine_unreachable = True
                                    break
                        if retry_pause:
                            retry_pause_or_keep_files(item, stray_ids)
                            continue
                        if engine_unreachable:
                            break
                    if pre_delete_manifest and item.get("deleteWithFiles"):
                        self._save_task_cleanup_manifest_locked(item_id, pre_delete_manifest)
                    removed_any = False
                    remove_failed = False
                    for stray_id in stray_ids:
                        try:
                            self.driver.apply_action(stray_id, "delete")
                            removed_any = True
                            if removed_engine_ids is not None:
                                removed_engine_ids.add(stray_id)
                            _dl_log(
                                self.provider_id,
                                logging.INFO,
                                "orphan_engine_task_removed",
                                task_id=item_id,
                                engine_gid=stray_id,
                                info_hash=watch_btih,
                            )
                        except Exception as exc:
                            remove_failed = True
                            if _is_engine_unreachable_exc(exc):
                                remaining.append(item)
                                remaining.extend(pending_list[idx + 1 :])
                                engine_unreachable = True
                                break
                    if remove_failed and item.get("deleteWithFiles"):
                        item["watchCleanupPending"] = True
                        dirty = True
                    if engine_unreachable:
                        if removed_any:
                            dirty = True
                        break
                    if remove_failed:
                        remaining.append(item)
                        continue
                    if item.get("deleteWithFiles"):
                        item.pop("watchCleanupPending", None)
                        if self._cleanup_task_files_locked(item, pre_delete_manifest) is None:
                            self._enqueue_pending_file_cleanup_locked(item, pre_delete_manifest)
                    remaining.append(item)
                    if removed_any:
                        dirty = True
                    continue
                if item.pop("watchCleanupPending", False):
                    if item.get("deleteWithFiles"):
                        manifest = self._load_task_cleanup_manifest_locked(item)
                        if self._cleanup_task_files_locked(item, manifest) is None:
                            self._enqueue_pending_file_cleanup_locked(item, manifest)
                    dirty = True
                if int(self.wall_clock()) >= _safe_int(item.get("expiresAt"), 0):
                    cleanup_ids.add(item_id)
                    dirty = True
                    continue
                remaining.append(item)
                continue

            cached_resolved = str(item.get("resolvedGid") or "")
            if cached_resolved and not cached_resolved.startswith(PENDING_TAG_PREFIX):
                resolved_gid = cached_resolved
            elif allow_network_poll and callable(resolver):
                try:
                    resolved_gid = str(resolver(pending_gid) or "")
                except Exception as exc:
                    remaining.append(item)
                    if _is_engine_unreachable_exc(exc):
                        remaining.extend(pending_list[idx + 1 :])
                        break
                    continue
            else:
                remaining.append(item)
                continue
            if not resolved_gid or resolved_gid.startswith(PENDING_TAG_PREFIX):
                remaining.append(item)
                continue
            if resolved_gid in active_gids:
                cleanup_ids.add(item_id)
                dirty = True
                continue
            if cached_resolved != resolved_gid:
                item = {**item, "resolvedGid": resolved_gid}
                dirty = True
            pre_delete_manifest = {}
            observed = None
            if item.get("deleteWithFiles"):
                try:
                    pre_delete_manifest = self._load_task_cleanup_manifest_locked(item)
                except OSError as exc:
                    _dl_log(self.provider_id, logging.WARNING, "cancel_scope_unreadable_files_kept",
                            persist=True, task_id=item_id, exc_type=type(exc).__name__)
                    remaining.append(item)
                    continue
                if pre_delete_manifest.get("capturePending") is True:
                    try:
                        observed = self.driver.query_task_completion(resolved_gid)
                    except KeyError:
                        observed = {"engineMissing": True}
                    except Exception as exc:
                        remaining.append(item)
                        if _is_engine_unreachable_exc(exc):
                            remaining.extend(pending_list[idx + 1 :])
                            break
                        continue
                    try:
                        # Consume once and save the first read-only file scope before
                        # any stop. A later stop or retry can only narrow this scope.
                        self._task_cleanup_manifest_file(item_id).unlink()
                        pre_delete_manifest = self._save_task_cleanup_manifest_locked(
                            item_id, self._capture_cancel_manifest(item, observed))
                    except (OSError, SecurityBoundaryError) as exc:
                        # Persist the reduced consent before trying any engine action.
                        item["deleteWithFiles"] = False
                        _dl_log(self.provider_id, logging.WARNING, "cancel_scope_not_saved_files_kept",
                                persist=True, task_id=item_id, exc_type=type(exc).__name__)
                        remaining.append(item)
                        dirty = True
                        continue
            # A remote torrent URL may still resolve to this exact GID. Even
            # pausing it would interrupt its other owner; reading above is safe.
            if None in pending_hashes or resolved_gid.lower() in pending_hashes:
                remaining.append(item)
                continue
            if not item.get("serverConfirmedCompleted") and (item.get("deleteWithFiles") or pending_hashes):
                try:
                    stopped = self._stopped_cancel_state(resolved_gid, observed)
                except KeyError:
                    stopped = {"engineMissing": True}
                except Exception as exc:
                    if isinstance(exc, SecurityBoundaryError) and exc.code == "DELETE_SCOPE_CHANGED" and not pending_hashes:
                        retry_pause_or_keep_files(item, [resolved_gid])
                    else:
                        remaining.append(item)
                        if _is_engine_unreachable_exc(exc):
                            remaining.extend(pending_list[idx + 1 :])
                            break
                    continue
                if item.get("deleteWithFiles"):
                    final_scope = self._narrow_cancel_scope(pre_delete_manifest, stopped)
                    if final_scope != pre_delete_manifest:
                        try:
                            final_scope = self._save_task_cleanup_manifest_locked(item_id, final_scope)
                        except (OSError, SecurityBoundaryError) as exc:
                            # Commit record-only consent before we can remove the engine record.
                            item["deleteWithFiles"] = False
                            _dl_log(self.provider_id, logging.WARNING, "cancel_scope_not_saved_files_kept",
                                    persist=True, task_id=item_id, exc_type=type(exc).__name__)
                            remaining.append(item)
                            dirty = True
                            continue
                    pre_delete_manifest = final_scope
            if pending_hashes:
                remaining.append(item)
                continue
            try:
                self.driver.apply_action(resolved_gid, "delete")
                if removed_engine_ids is not None:
                    removed_engine_ids.add(resolved_gid)
            except Exception as exc:
                if _is_engine_unreachable_exc(exc):
                    remaining.append(item)
                    remaining.extend(pending_list[idx + 1 :])
                    break
                missing_in_engine = False
                try:
                    probe = self.driver.query_task_completion(resolved_gid)
                except KeyError:
                    missing_in_engine = True
                except Exception as probe_exc:
                    if _is_engine_unreachable_exc(probe_exc):
                        remaining.append(item)
                        remaining.extend(pending_list[idx + 1 :])
                        break
                    if (
                        isinstance(probe_exc, SecurityBoundaryError)
                        and probe_exc.code == "ENGINE_RPC_ERROR"
                        and "404" in probe_exc.message
                    ):
                        missing_in_engine = True
                else:
                    if isinstance(probe, dict) and not (
                        probe.get("status")
                        or probe.get("files")
                        or probe.get("resolvedGid")
                        or probe.get("engineCompleted")
                        or _safe_int(probe.get("totalBytes"), 0) > 0
                    ):
                        missing_in_engine = True
                if not missing_in_engine:
                    remaining.append(item)
                    continue
                if removed_engine_ids is not None:
                    removed_engine_ids.add(resolved_gid)
            if item.get("deleteWithFiles"):
                if self._cleanup_task_files_locked(item, pre_delete_manifest) is not None:
                    cleanup_ids.add(item_id)
                else:
                    self._enqueue_pending_file_cleanup_locked(item, pre_delete_manifest)
            else:
                cleanup_ids.add(item_id)
            dirty = True
        if dirty:
            self._state["cancelledPending"] = remaining
        return dirty

    def _enqueue_cancelled_pending_locked(
        self,
        *,
        task_id: str,
        pending_gid: str,
        norm_save_path: str,
        resolved_gid: str = "",
    ) -> None:
        enq_cleanup_ids: set[str] = set()
        self._reconcile_cancelled_pending_locked(poll_unresolved=False, cleanup_ids=enq_cleanup_ids)
        cancelled_list = list(self._state.get("cancelledPending") or [])
        if len(cancelled_list) >= MAX_CANCELLED_PENDING_ENTRIES:
            self._reconcile_cancelled_pending_locked(poll_unresolved=True, cleanup_ids=enq_cleanup_ids)
            cancelled_list = list(self._state.get("cancelledPending") or [])
        if (
            not any(str(c.get("pendingGid") or "") == pending_gid for c in cancelled_list)
            and len(cancelled_list) < MAX_CANCELLED_PENDING_ENTRIES
        ):
            entry: dict[str, Any] = {
                "id": task_id,
                "pendingGid": pending_gid,
                "savePath": norm_save_path,
                "deleteWithFiles": False,
                "cancelledAt": int(self.wall_clock()),
            }
            if resolved_gid and not resolved_gid.startswith(PENDING_TAG_PREFIX):
                entry["resolvedGid"] = resolved_gid
            cancelled_list.append(entry)
            self._state["cancelledPending"] = cancelled_list
        self._wake_reconciler.set()
        try:
            self._persist_locked()
        except Exception:
            self._needs_persist_flush = True
        else:
            self._purge_task_artifacts_locked(enq_cleanup_ids)
