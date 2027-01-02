"""Task configuration constants, scope rules, and path/staging guards for MiCloudBackup."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import time
import uuid
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError

from auth import MiCloudError
from drive import resolve_drive_tree_rel_path
from gallery import (
    PRIVATE_ALBUM_ID,
    cleanup_stale_staging_dirs,
    item_matches_media_filter as _item_matches_media_filter,
    purge_staging_parts,
)
from notes import PRIVATE_NOTE_FOLDER_ID
from paths import (
    DRIVE_HISTORY_DIR_NAME,
    VALID_RECORDER_CATEGORIES,
    drive_smb_name_key,
)

VALID_TASK_TYPES = ("gallery", "recorder", "drive", "note", "contact", "sms", "calllog")
STRUCTURED_TASK_TYPES = frozenset({"note", "contact", "sms", "calllog"})
VALID_SCHEDULES = ("manual", "1h", "6h", "12h", "24h", "daily")
SCHEDULE_SECONDS = {
    "1h": 3600,
    "6h": 21600,
    "12h": 43200,
    "24h": 86400,
}
VALID_MEDIA_FILTERS = ("all", "image", "video")
_MEDIA_FILTER_SETS = {
    "all": frozenset({"image", "video"}),
    "image": frozenset({"image"}),
    "video": frozenset({"video"}),
}
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")


def _now_ts() -> int:
    return int(time.time())


def _media_filter_expands(old_filter: str, new_filter: str) -> bool:
    old_set = _MEDIA_FILTER_SETS.get(old_filter, _MEDIA_FILTER_SETS["all"])
    new_set = _MEDIA_FILTER_SETS.get(new_filter, _MEDIA_FILTER_SETS["all"])
    return bool(new_set - old_set)


def _parse_failed_item_json(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _is_preserved_rebuild_failure_row(row: dict[str, Any], *, drive_item_missing: bool = False) -> bool:
    if row.get("isRebuildConflict"):
        return True
    err_code = row.get("errorCode")
    if err_code == "REBUILD_LOCAL_RETAINED":
        return True
    if err_code == "REBUILD_COPY_CHANGED":
        if drive_item_missing or row.get("itemJson") in (None, "", "{}"):
            return True
    return False


def _drive_top_folder_in_scope(task: dict[str, Any], top_fid: str) -> bool:
    drive_scope = str(task.get("driveScope") or "all")
    if drive_scope != "selected":
        return True
    clean_top = str(top_fid or "").strip()
    if not clean_top:
        return bool(task.get("includeDriveRootFiles", False))
    selected_fids = {
        str(fid).strip() for fid in (task.get("selectedDriveFolderIds") or []) if str(fid).strip()
    }
    return clean_top in selected_fids


def _gallery_personal_scope_ids(task: dict[str, Any]) -> set[str]:
    ids = {
        str(aid).strip()
        for aid in (task.get("selectedAlbumIds") or [])
        if str(aid).strip()
    }
    ids.discard(PRIVATE_ALBUM_ID)
    if bool(task.get("includePrivateAlbum", False)):
        ids.add(PRIVATE_ALBUM_ID)
    return ids


def _failed_item_in_scope(
    task: dict[str, Any],
    row: dict[str, Any],
    *,
    parsed_item: dict[str, Any] | None = None,
    drive_top_folder_id: str | None = None,
) -> bool:
    task_type = str(task.get("taskType") or "gallery")
    if task_type == "gallery":
        album_id = str(row.get("albumId") or "").strip()
        is_shared = bool(row.get("isShared"))
        if is_shared:
            selected_shared = {
                str(sid).strip() for sid in (task.get("selectedSharedAlbumIds") or []) if str(sid).strip()
            }
            if album_id not in selected_shared:
                return False
        elif album_id == PRIVATE_ALBUM_ID:
            if not bool(task.get("includePrivateAlbum", False)):
                return False
        else:
            selected_personal = {
                str(aid).strip() for aid in (task.get("selectedAlbumIds") or []) if str(aid).strip()
            }
            selected_personal.discard(PRIVATE_ALBUM_ID)
            if album_id not in selected_personal:
                return False
        media_filter = str(task.get("mediaFilter") or "all")
        if media_filter != "all":
            item = parsed_item if parsed_item is not None else _parse_failed_item_json(row.get("itemJson"))
            if item:
                return _item_matches_media_filter(item, media_filter)
        return True
    if task_type == "recorder":
        selected_cats = set(task.get("selectedCategories") or VALID_RECORDER_CATEGORIES)
        item = parsed_item if parsed_item is not None else _parse_failed_item_json(row.get("itemJson"))
        raw_cat = (item.get("category") if isinstance(item, dict) else None) or row.get("albumId")
        category = str(raw_cat or "").strip()
        if not category:
            return True
        return category in selected_cats
    if task_type == "drive":
        if drive_top_folder_id is None:
            return True
        return _drive_top_folder_in_scope(task, drive_top_folder_id)
    return True


def _normalize_logical_dir(path: str) -> str:
    clean = re.sub(r"/+", "/", str(path or "").strip())
    if not clean:
        return ""
    if clean == "/":
        return "/"
    return clean.rstrip("/")


def _smb_path_segments_key(path: str) -> tuple[str, ...]:
    norm = _normalize_logical_dir(path).replace("\\", "/")
    if not norm or norm == "/":
        return ()
    return tuple(drive_smb_name_key(seg) for seg in norm.split("/") if seg)


def _keys_overlap(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    if not a or not b:
        return False
    n = min(len(a), len(b))
    return a[:n] == b[:n]


def _samefile_if_present(path: Path, other: Path) -> bool:
    """Physical identity for existing paths; a real I/O error is not absence."""
    try:
        return os.path.samefile(path, other)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _is_strict_subpath(child_path: str, parent_path: str) -> bool:
    child_k = _smb_path_segments_key(child_path)
    parent_k = _smb_path_segments_key(parent_path)
    return bool(parent_k) and len(child_k) > len(parent_k) and child_k[: len(parent_k)] == parent_k


def _paths_overlap(path_a: str, path_b: str) -> bool:
    a = _normalize_logical_dir(path_a)
    b = _normalize_logical_dir(path_b)
    if not a or not b:
        return False
    if a == "/" or b == "/":
        return True
    return _keys_overlap(_smb_path_segments_key(a), _smb_path_segments_key(b))


def _task_limit(value: Any, maximum: int, code: str, label: str) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, str):
        value = value.strip()
        valid = bool(re.fullmatch(r"[+-]?\d+", value))
    else:
        valid = type(value) is int or (isinstance(value, float) and value.is_integer())
    if valid:
        try:
            limit = int(value)
            if 0 <= limit <= maximum:
                return limit
        except ValueError:
            pass
    raise MiCloudError(code, f"{label}须为 0 至 {maximum} 的整数", 400)


def _parse_strict_bool(payload: dict[str, Any], key: str, *, default: bool = False, label: str = "") -> bool:
    if key not in payload or payload.get(key) is None:
        return default
    val = payload.get(key)
    if isinstance(val, bool):
        return val
    raise MiCloudError("TASK_INVALID_PARAM", f"{label or key} 必须为布尔值（true/false）", 400)


def _task_root_paths(task: dict[str, Any]) -> list[str]:
    roots: list[str] = []
    t_dir = str(task.get("targetDir") or "").strip()
    if t_dir:
        roots.append(t_dir)
    if task.get("includePrivateAlbum") or task.get("includePrivateNotes"):
        p_dir = str(task.get("privateEffectivePath") or "").strip()
        if p_dir:
            roots.append(p_dir)
    return roots




class TaskPathGuard:
    """Path validation, cross-task conflict, pending-root, and staging guard methods."""

    def __init__(self, service: Any) -> None:
        self._service = service

    def resolve_path_keys(self, logical_path: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        logical_key = _smb_path_segments_key(logical_path)
        try:
            norm_logical, host_path = self._service.sandbox.normalize_logical_and_host_path(logical_path)
            logical_key = _smb_path_segments_key(norm_logical)
            real_parts = Path(os.path.realpath(str(host_path))).parts
            real_key = tuple(drive_smb_name_key(p) for p in real_parts if p and p not in ("/", "\\"))
        except (SecurityBoundaryError, OSError):
            real_key = logical_key
        return logical_key, real_key

    def logical_paths_differ(self, path_a: str, path_b: str) -> bool:
        """Compare destination identity, not the conservative SMB collision key."""
        a = str(path_a or "").strip()
        b = str(path_b or "").strip()
        if a == b:
            return False
        if not a or not b:
            return True
        try:
            _, host_a = self._service.sandbox.normalize_logical_and_host_path(a)
            _, host_b = self._service.sandbox.normalize_logical_and_host_path(b)
        except (SecurityBoundaryError, OSError):
            return True
        if host_a == host_b:
            return False
        try:
            # Equivalent names may refer to different directories on Linux.
            # Only an actual same-file identity proves that the root is unchanged.
            return not _samefile_if_present(host_a, host_b)
        except OSError:
            return True

    def task_has_synced_private_under(
        self,
        account_id: str,
        task_id: str,
        private_eff: str,
        private_album_id: str,
    ) -> bool:
        if account_id not in self._service._accounts_meta or not private_eff:
            return False
        try:
            ledger = self._service._get_ledger(account_id)
            for row in ledger.iter_synced_items(task_id):
                if str(row.get("albumId") or "") != private_album_id:
                    continue
                rel = str(row.get("relPath") or "").strip()
                if not rel.startswith("/"):
                    continue
                # Gallery media and note documents live directly in the private
                # root. Note attachments have exactly one additional directory.
                row_root = rel.rsplit("/", 1)[0]
                if private_album_id == PRIVATE_NOTE_FOLDER_ID and str(row.get("itemId") or "").startswith("note_att:"):
                    if not row_root.endswith("/attachments"):
                        continue
                    row_root = row_root.rsplit("/", 1)[0]
                if not self.logical_paths_differ(row_root, private_eff):
                    return True
        except Exception:
            return False
        return False

    def prune_out_of_scope_failed_items_locked(self, task: dict[str, Any]) -> int:
        task_type = str(task.get("taskType") or "gallery")
        if task_type not in ("gallery", "recorder", "drive"):
            return 0
        if task_type == "drive" and str(task.get("driveScope") or "all") != "selected":
            return 0
        task_id = str(task["id"])
        account_id = str(task["accountId"])
        ledger = self._service._get_ledger(account_id)
        rows = ledger.list_non_conflict_failed_items(task_id, include_payload=True)
        if not rows:
            return 0
        node_map: dict[str, dict[str, Any]] = {}
        folder_map: dict[str, dict[str, Any]] = {}
        if task_type == "drive":
            all_nodes = ledger.list_drive_nodes(task_id)
            node_map = {str(n["id"]): n for n in all_nodes}
            folder_map = {str(n["id"]): n for n in all_nodes if n.get("type") == "folder"}
        pruned_ids: list[str] = []
        invalidate_albums: set[str] = set()
        gallery_personal_scope = _gallery_personal_scope_ids(task) if task_type == "gallery" else set()
        for row in rows:
            if task_type == "drive":
                item = node_map.get(str(row["itemId"]))
                if _is_preserved_rebuild_failure_row(row, drive_item_missing=(item is None)):
                    continue
                if item is None:
                    continue
                rel_segs, top_fid = resolve_drive_tree_rel_path(item, folder_map, {})
                if not rel_segs:
                    continue
                in_scope = _failed_item_in_scope(task, row, drive_top_folder_id=top_fid)
            else:
                if _is_preserved_rebuild_failure_row(row):
                    continue
                in_scope = _failed_item_in_scope(task, row)
            if not in_scope:
                pruned_ids.append(str(row["itemId"]))
                if task_type == "gallery" and not row.get("isShared"):
                    alb_id = str(row.get("albumId") or "").strip()
                    if alb_id and alb_id not in gallery_personal_scope:
                        invalidate_albums.add(alb_id)
        if not pruned_ids:
            return 0
        return ledger.prune_failed_items(
            task_id,
            pruned_ids,
            invalidate_cursor_albums=sorted(invalidate_albums),
        )


    def assert_rebuild_root_readable(self, logical_path: str, label: str) -> None:
        _, host_path = self._service.sandbox.normalize_logical_and_host_path(logical_path)
        try:
            st = os.lstat(host_path)
            if not stat.S_ISDIR(st.st_mode):
                raise MiCloudError("TASK_DIR_UNSAFE", f"{label}不是普通目录", 400)
            with os.scandir(host_path):
                pass
        except FileNotFoundError:
            # A private destination may not exist yet; the worker can create it.
            return
        except OSError as exc:
            raise MiCloudError("TASK_DIR_UNSAFE", f"无法读取{label}，请检查目录状态与权限", 400) from exc

    def assert_dir_empty_or_missing(self, logical_path: str, label: str = "目标目录") -> None:
        """Require that a newly assigned or migrated destination is missing or strictly empty."""
        _, host_path = self._service.sandbox.normalize_logical_and_host_path(logical_path)
        try:
            st = os.lstat(host_path)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise MiCloudError(
                "TASK_DIR_UNSAFE",
                f"无法访问{label}，请检查目录状态与权限：{logical_path}",
                400,
            ) from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise MiCloudError(
                "TASK_DIR_UNSAFE",
                f"{label}为符号链接或非目录，已拒绝使用：{logical_path}",
                400,
            )
        try:
            with os.scandir(host_path) as it:
                for _ in it:
                    raise MiCloudError(
                        "TASK_DIR_NOT_EMPTY",
                        f"{label}非空，新建任务或更改目录时须选择空目录或尚未创建的目录（不会自动删除现有文件）：{logical_path}",
                        409,
                    )
        except MiCloudError:
            raise
        except OSError as exc:
            raise MiCloudError(
                "TASK_DIR_UNSAFE",
                f"无法读取{label}内容，请检查目录权限：{logical_path}",
                400,
            ) from exc

    @staticmethod
    def pending_empty_roots(task: dict[str, Any]) -> list[tuple[str, str, str]]:
        roots: list[tuple[str, str, str]] = []
        if task.get("targetDirPendingEmptyCheck") and task.get("targetDir"):
            roots.append(("targetDirPendingEmptyCheck", str(task["targetDir"]), "目标目录"))
        if (
            task.get("privateDirPendingEmptyCheck")
            and (task.get("includePrivateAlbum") or task.get("includePrivateNotes"))
            and task.get("privateEffectivePath")
        ):
            roots.append(("privateDirPendingEmptyCheck", str(task["privateEffectivePath"]), "私密目录"))
        return roots

    def prepare_pending_root_for_write(
        self,
        task: dict[str, Any],
        logical_path: str,
        *,
        consume: bool = True,
    ) -> None:
        """Check and persist first-use acceptance for this write's actual root(s).

        A private root outside the normal root remains pending until a private write
        is attempted. A nested private root consumes both pending ancestors together,
        before creating a directory or staging file. Neither unrelated ledger rows nor
        a failed first publication can change this decision.
        """
        pending_roots = self.pending_empty_roots(task)
        if not pending_roots:
            return
        with self._service._lock:
            _, dest_host = self._service.sandbox.normalize_logical_and_host_path(logical_path)
            dest_ancestors = (dest_host, *dest_host.parents)
            relevant: list[tuple[str, str, str]] = []
            for flag, root, label in pending_roots:
                _, root_host = self._service.sandbox.normalize_logical_and_host_path(root)
                # SMB-equivalent names need not be the same physical directory.
                if root_host in dest_ancestors or any(_samefile_if_present(p, root_host) for p in dest_ancestors):
                    relevant.append((flag, root, label))
            if not relevant:
                return
            live_task = self._service._tasks.get(str(task["id"]))
            if live_task is None:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            pending_flags: list[str] = []
            for flag, root, label in relevant:
                path_key = "targetDir" if flag == "targetDirPendingEmptyCheck" else "privateEffectivePath"
                if str(live_task.get(path_key) or "") != root:
                    raise MiCloudError("TASK_DIR_CONFLICT", "备份任务目录已变更，请重新运行任务", 409)
                if live_task.get(flag):
                    self.assert_dir_empty_or_missing(root, label)
                    pending_flags.append(flag)
            if not consume:
                return
            # Consume before touching the filesystem. If the state write fails, no
            # writer may proceed, and the in-memory pending flags must be restored.
            if pending_flags:
                for flag in pending_flags:
                    live_task[flag] = False
                try:
                    self._service._save_config_locked()
                except Exception:
                    for flag in pending_flags:
                        live_task[flag] = True
                    raise
            for flag, _, _ in relevant:
                task[flag] = False

    def staging_cleanup_touches_pending_root(
        self, task: dict[str, Any], logical_path: str
    ) -> bool:
        pending = self.pending_empty_roots(task)
        if not pending:
            return False
        logical_key, host_key = self.resolve_path_keys(logical_path)
        for _, root, _ in pending:
            root_l, root_h = self.resolve_path_keys(root)
            if _keys_overlap(logical_key, root_l) or _keys_overlap(host_key, root_h):
                return True
        return False

    def assert_not_running_root_change_locked(
        self,
        task_id: str,
        *,
        target_changed: bool,
        priv_changed: bool,
        extra_scope_changed: bool,
    ) -> None:
        """Caller MUST hold self._service._lock."""
        if not (target_changed or priv_changed or extra_scope_changed):
            return
        with self._service._queue_cond:
            is_running = (
                self._service._active_job is not None
                and str(self._service._active_job.get("taskId") or "") == task_id
            )
        if is_running:
            raise MiCloudError(
                "TASK_RUNNING",
                "任务正在运行，请先停止后再修改目标目录、私密目录或备份范围",
                409,
            )

    def find_cross_type_dir_conflict_locked(
        self,
        *,
        task_id: str,
        task_type: str,
        target_dir: str,
        private_eff: str,
    ) -> dict[str, Any] | None:
        """Unified exclusivity check: NO two distinct tasks may share or nest any root."""
        _ = task_type
        cand_roots = [p for p in (target_dir, private_eff) if str(p or "").strip()]
        if not cand_roots:
            return None
        cand_keys = [self.resolve_path_keys(p) for p in cand_roots]
        for other_id, other in self._service._tasks.items():
            if task_id and other_id == task_id:
                continue
            for other_root in _task_root_paths(other):
                ol, oh = self.resolve_path_keys(other_root)
                for cl, ch in cand_keys:
                    if _keys_overlap(cl, ol) or _keys_overlap(ch, oh):
                        return other
        with self._service._queue_cond:
            active_job = self._service._active_job
            active_tid = str(active_job.get("taskId") or "") if active_job is not None else ""
            active_roots = tuple(active_job.get("activeRoots") or ()) if active_job is not None else ()
            active_name = str(active_job.get("taskName") or active_tid) if active_job is not None else ""
            active_type = str(active_job.get("taskType") or "gallery") if active_job is not None else "gallery"
        if active_job is not None and (not task_id or active_tid != task_id):
            for other_root in active_roots:
                ol, oh = self.resolve_path_keys(other_root)
                for cl, ch in cand_keys:
                    if _keys_overlap(cl, ol) or _keys_overlap(ch, oh):
                        return {"id": active_tid, "name": active_name, "taskType": active_type}
        return None

    def assert_no_cross_type_dir_conflict_locked(
        self,
        *,
        task_id: str,
        task_type: str,
        target_dir: str,
        private_eff: str,
    ) -> None:
        conflict = self.find_cross_type_dir_conflict_locked(
            task_id=task_id,
            task_type=task_type,
            target_dir=target_dir,
            private_eff=private_eff,
        )
        if conflict is not None:
            raise MiCloudError(
                "TASK_DIR_CONFLICT",
                f"目标目录或私密目录与任务「{conflict.get('name') or conflict.get('id')}」存在路径重叠，"
                "所有备份任务均须使用互不嵌套的独立目录（不会自动移动或删除历史文件）",
                409,
            )

    def compute_task_block_locked(self, task_id: str) -> tuple[str, str]:
        """Derive live blocking state for legacy overlapping configs. Caller MUST hold self._service._lock."""
        task = self._service._tasks.get(task_id)
        if not task:
            return "", ""
        if task.get("rebuildReviewRequired"):
            return "REBUILD_REVIEW_REQUIRED", "这是旧版离线样板留下的任务，不能启动或编辑。请保留本地文件并重新创建任务。"
        priv_eff = (
            str(task.get("privateEffectivePath") or "")
            if (task.get("includePrivateAlbum") or task.get("includePrivateNotes"))
            else ""
        )
        conflict = self.find_cross_type_dir_conflict_locked(
            task_id=task_id,
            task_type=str(task.get("taskType") or "gallery"),
            target_dir=str(task.get("targetDir") or ""),
            private_eff=priv_eff,
        )
        if conflict is not None:
            return (
                "TASK_DIR_CONFLICT",
                f"目录与任务「{conflict.get('name') or conflict.get('id')}」存在重叠，已暂停自动与写入型备份；"
                "请修改为互不嵌套的独立目录后自动恢复（不会自动移动或删除历史文件）",
            )
        return "", ""

    def clear_resolved_block_alerts(self) -> None:
        cleared: list[str] = []
        catchup: list[str] = []
        with self._service._lock:
            for tid in list(self._service._blocked_alert_state.keys()):
                task = self._service._tasks.get(tid)
                if not task:
                    self._service._blocked_alert_state.pop(tid, None)
                    self._service._blocked_realtime_tasks.discard(tid)
                    cleared.append(tid)
                    continue
                meta = self._service._accounts_meta.get(str(task.get("accountId") or ""))
                if (
                    not meta
                    or str(meta.get("status") or "ok") == "auth_expired"
                    or not bool(task.get("enabled", True))
                    or not bool(task.get("realtimeEnabled", False))
                    or bool(task.get("rebuildPending", False))
                ):
                    self._service._blocked_realtime_tasks.discard(tid)
                bcode, _ = self.compute_task_block_locked(tid)
                if not bcode:
                    self._service._blocked_alert_state.pop(tid, None)
                    cleared.append(tid)
                    if tid in self._service._blocked_realtime_tasks:
                        self._service._blocked_realtime_tasks.discard(tid)
                        catchup.append(tid)
        for tid in cleared:
            self._service._notify_remove(tid, "sync")
        # A received push that could not enqueue because of directory conflict
        # is still actionable after the user resolves it. Coalesce all such
        # events into one ordinary realtime run; use existing queue deduplication.
        for tid in catchup:
            self._service._enqueue_realtime_task(tid)

    def record_auto_trigger_block(self, task_id: str, trigger_type: str, exc: MiCloudError) -> None:
        """Record a deduplicated run/notification when schedule/realtime trigger is blocked."""
        sig = f"{exc.code}:{exc.message}"
        with self._service._lock:
            task = self._service._tasks.get(task_id)
            if self._service._stop_event.is_set() or not task:
                return
            account_id = str(task.get("accountId") or "")
            task_name = str(task.get("name") or "")
            task_type = str(task.get("taskType") or "gallery")
            if account_id not in self._service._accounts_meta:
                return
            if trigger_type == "realtime" and exc.code == "TASK_DIR_CONFLICT":
                self._service._blocked_realtime_tasks.add(task_id)
            if self._service._blocked_alert_state.get(task_id) == sig:
                return
            self._service._blocked_alert_state[task_id] = sig
            try:
                ledger = self._service._get_ledger(account_id)
                run_id = f"run_{uuid.uuid4().hex[:12]}"
                ledger.record_run_start(
                    run_id=run_id,
                    task_id=task_id,
                    account_id=account_id,
                    task_name=task_name,
                    trigger_type=trigger_type,
                )
                ledger.record_run_finish(
                    run_id=run_id,
                    status="failed",
                    downloaded_count=0,
                    skipped_count=0,
                    failed_count=0,
                    bytes_transferred=0,
                    message=str(exc),
                )
            except sqlite3.Error:
                pass
        self._service._notify_terminal(
            task_id,
            task_name,
            "sync",
            trigger_type,
            task_type=task_type,
            status="failed",
            downloaded=0,
            failed=1,
            message=str(exc),
        )

    def validate_intra_task_private_root(
        self,
        *,
        task_type: str,
        target_dir: str,
        private_effective_path: str,
    ) -> None:
        if not private_effective_path:
            return
        priv_l, priv_h = self.resolve_path_keys(private_effective_path)
        tgt_l, tgt_h = self.resolve_path_keys(target_dir)
        same_or_ancestor = (
            not self.logical_paths_differ(private_effective_path, target_dir)
            or (bool(priv_l) and len(priv_l) <= len(tgt_l) and tgt_l[: len(priv_l)] == priv_l)
            or (bool(priv_h) and len(priv_h) <= len(tgt_h) and tgt_h[: len(priv_h)] == priv_h)
        )
        if same_or_ancestor:
            raise MiCloudError(
                "PRIVATE_DIR_CONFLICT",
                "私密目录不能与主备份目录相同或位于其上级目录，请更换目录位置或名称",
                400,
            )
        if task_type == "note":
            for reserved in (DRIVE_HISTORY_DIR_NAME, "todos"):
                rl, rh = self.resolve_path_keys(f"{target_dir.rstrip('/')}/{reserved}")
                if _keys_overlap(priv_l, rl) or _keys_overlap(priv_h, rh):
                    raise MiCloudError(
                        "PRIVATE_DIR_CONFLICT",
                        f"私密笔记目录不能与主目录内的保留目录（{reserved}）重叠，请更换目录位置或名称",
                        400,
                    )

    def active_job_dirs_locked(self) -> tuple[str, ...]:
        """Return immutable logical roots of the active job. Caller MUST hold self._service._lock and self._service._queue_cond."""
        if self._service._active_job is None:
            return ()
        snap_roots = self._service._active_job.get("activeRoots")
        if snap_roots:
            return tuple(str(p) for p in snap_roots if str(p).strip())
        active_task = self._service._tasks.get(str(self._service._active_job.get("taskId") or ""))
        if not active_task:
            return ()
        return tuple(_task_root_paths(active_task))

    def safe_purge_task_staging(
        self,
        target_dir: str,
        private_eff: str,
        *,
        failed_ids: set[str],
        shared_normal: bool,
        shared_private: bool,
        task: dict[str, Any] | None = None,
    ) -> None:
        for logical, is_shared in ((target_dir, shared_normal), (private_eff, shared_private)):
            if not logical or (task is not None and self.staging_cleanup_touches_pending_root(task, logical)):
                continue
            try:
                _, host_dir = self._service.sandbox.normalize_logical_and_host_path(logical)
                purge_staging_parts(
                    host_dir,
                    item_ids=(failed_ids if is_shared else None),
                    include_active_tmp=(not is_shared),
                )
            except (SecurityBoundaryError, OSError):
                continue

    def safe_cleanup_stale_staging(
        self, target_dir: str, private_eff: str, *, task: dict[str, Any] | None = None
    ) -> None:
        for logical in (target_dir, private_eff):
            if not logical or (task is not None and self.staging_cleanup_touches_pending_root(task, logical)):
                continue
            try:
                _, host_dir = self._service.sandbox.normalize_logical_and_host_path(logical)
                cleanup_stale_staging_dirs(host_dir)
            except (SecurityBoundaryError, OSError):
                continue

