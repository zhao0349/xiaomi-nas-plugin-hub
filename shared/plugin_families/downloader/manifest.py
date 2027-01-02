"""Save-directory snapshotting, manifest verification, and byte/speed formatters."""

from __future__ import annotations

import os
import stat
from http import HTTPStatus
from pathlib import Path
from typing import Any

from shared.plugin_runtime.security_io import SecurityBoundaryError

from .validation import _safe_int

def _format_bytes_compact(num_bytes: int) -> str:
    n = max(0, int(num_bytes))
    if n < 1024:
        return f"{n} B"
    units = ("KiB", "MiB", "GiB", "TiB")
    val = float(n)
    for u in units:
        val /= 1024.0
        if val < 1024.0 or u == units[-1]:
            return f"{val:.1f} {u}"
    return f"{n} B"


def _format_speed_compact(bps: int) -> str:
    if int(bps) <= 0:
        return "0 B/s"
    return f"{_format_bytes_compact(int(bps))}/s"


def _snapshot_preexisting_target(target_path: Path) -> dict[str, int] | None:
    try:
        lst = os.lstat(target_path)
    except OSError:
        return None
    if not stat.S_ISREG(lst.st_mode) or stat.S_ISLNK(lst.st_mode):
        return None
    return {
        "size": int(lst.st_size),
        "mtimeNs": int(lst.st_mtime_ns),
        "ino": int(lst.st_ino),
    }


def _snapshot_save_dir_entries(
    save_dir: Path,
    *,
    max_entries: int = 2048,
    max_depth: int = 4,
) -> tuple[dict[str, list[int]], bool]:
    snap: dict[str, list[int]] = {}
    complete = True
    try:
        save_st = os.lstat(save_dir)
    except FileNotFoundError:
        return snap, True
    except OSError:
        return snap, False
    if stat.S_ISLNK(save_st.st_mode) or not stat.S_ISDIR(save_st.st_mode):
        return snap, True
    try:
        root = save_dir.resolve()
        root_st = os.lstat(root)
    except OSError:
        return snap, False
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        return snap, True

    def _walk(cur: Path, depth: int) -> None:
        nonlocal complete
        if len(snap) >= max_entries:
            complete = False
            return
        try:
            with os.scandir(cur) as it:
                for dent in it:
                    if len(snap) >= max_entries:
                        complete = False
                        return
                    try:
                        if dent.is_symlink():
                            continue
                        if dent.is_file(follow_symlinks=False):
                            st = os.lstat(dent.path)
                            rel = Path(dent.path).relative_to(root).as_posix()
                            snap[rel] = [int(st.st_size), int(st.st_mtime_ns), int(st.st_ino)]
                        elif dent.is_dir(follow_symlinks=False):
                            if depth < max_depth:
                                _walk(Path(dent.path), depth + 1)
                            else:
                                complete = False
                    except FileNotFoundError:
                        continue
                    except OSError:
                        complete = False
                        continue
        except OSError:
            complete = False
            return

    _walk(root, 0)
    return snap, complete


def _is_unmodified_preexisting_entry(
    rel_posix: str,
    lst: os.stat_result,
    *,
    preexisting_entries: dict[str, Any],
    snapshot_complete: bool,
    legacy_preexisting_target: dict[str, Any] | None,
    task_name: str,
    created_at_ns: int,
) -> bool:
    rec = preexisting_entries.get(rel_posix) if isinstance(preexisting_entries, dict) else None
    if rec is None and isinstance(legacy_preexisting_target, dict) and rel_posix == task_name:
        rec = legacy_preexisting_target
    if isinstance(rec, (list, tuple)) and len(rec) == 3:
        try:
            return (
                int(lst.st_size) == int(rec[0])
                and int(lst.st_mtime_ns) == int(rec[1])
                and int(lst.st_ino) == int(rec[2])
            )
        except (TypeError, ValueError):
            return False
    if isinstance(rec, dict):
        try:
            return (
                int(lst.st_size) == _safe_int(rec.get("size"), -1)
                and int(lst.st_mtime_ns) == _safe_int(rec.get("mtimeNs"), -1)
                and int(lst.st_ino) == _safe_int(rec.get("ino"), -1)
            )
        except (TypeError, ValueError):
            return False
    if snapshot_complete:
        return False
    if created_at_ns > 0:
        # Allow 20ms coarse kernel filesystem clock lag relative to high-precision time_ns()
        coarse_cutoff_ns = max(0, created_at_ns - 20_000_000)
        ctime_ns = int(getattr(lst, "st_ctime_ns", lst.st_mtime_ns))
        if int(lst.st_mtime_ns) < coarse_cutoff_ns and ctime_ns < coarse_cutoff_ns:
            return True
    return False


def _verify_engine_manifest_on_disk(
    host_save_dir: Path,
    manifest_files: list[dict[str, Any]],
) -> tuple[int, list[str]]:
    if not isinstance(manifest_files, list) or not manifest_files:
        raise SecurityBoundaryError(
            "ENGINE_MANIFEST_INVALID",
            "下载引擎未返回有效的文件清单，拒绝确认完成",
            int(HTTPStatus.CONFLICT),
        )
    save_root = host_save_dir.resolve()
    if not save_root.exists() or save_root.is_symlink():
        raise SecurityBoundaryError(
            "PAYLOAD_NOT_ON_DISK",
            "下载保存目录不存在或存在非法符号链接",
            int(HTTPStatus.CONFLICT),
        )

    total_verified_bytes = 0
    verified_rel_paths: list[str] = []
    verified_set: set[str] = set()
    for entry in manifest_files:
        if not isinstance(entry, dict):
            raise SecurityBoundaryError(
                "ENGINE_MANIFEST_INVALID",
                "下载引擎文件清单项格式非法",
                int(HTTPStatus.CONFLICT),
            )
        raw_path_val = entry.get("path") if entry.get("path") is not None else entry.get("relPath")
        raw_path_str = str(raw_path_val) if raw_path_val is not None else ""
        if not raw_path_str or not raw_path_str.strip() or "\x00" in raw_path_str:
            raise SecurityBoundaryError(
                "ENGINE_MANIFEST_INVALID",
                "下载引擎返回了空文件路径",
                int(HTTPStatus.CONFLICT),
            )
        raw_sz = entry.get("size")
        if raw_sz is None or isinstance(raw_sz, bool):
            raise SecurityBoundaryError(
                "ENGINE_MANIFEST_INVALID",
                "下载引擎文件清单项缺少有效的预期大小",
                int(HTTPStatus.CONFLICT),
            )
        try:
            expected_file_sz = int(raw_sz)
        except (TypeError, ValueError) as exc:
            raise SecurityBoundaryError(
                "ENGINE_MANIFEST_INVALID",
                "下载引擎文件清单项大小格式非法",
                int(HTTPStatus.CONFLICT),
            ) from exc
        if expected_file_sz < 0:
            raise SecurityBoundaryError(
                "ENGINE_MANIFEST_INVALID",
                "下载引擎返回的文件预期大小无效 (< 0 B)",
                int(HTTPStatus.CONFLICT),
            )

        raw_p = Path(raw_path_str)
        cand = raw_p if raw_p.is_absolute() else (save_root / raw_p)
        cand_in_parent = cand
        try:
            rel_to_save = cand_in_parent.relative_to(save_root)
        except ValueError as exc:
            raise SecurityBoundaryError(
                "SANDBOX_VIOLATION",
                "下载引擎报告的文件路径超出任务保存目录沙箱",
                int(HTTPStatus.FORBIDDEN),
            ) from exc
        if not rel_to_save.parts or ".." in rel_to_save.parts:
            raise SecurityBoundaryError(
                "SANDBOX_VIOLATION",
                "下载引擎报告的文件相对路径非法",
                int(HTTPStatus.FORBIDDEN),
            )

        walk_cur = save_root
        for part in rel_to_save.parts[:-1]:
            walk_cur = walk_cur / part
            try:
                dir_st = os.lstat(walk_cur)
            except FileNotFoundError as exc:
                raise SecurityBoundaryError(
                    "PAYLOAD_NOT_ON_DISK",
                    "下载子目录尚未落盘",
                    int(HTTPStatus.CONFLICT),
                ) from exc
            if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
                raise SecurityBoundaryError(
                    "NON_REGULAR_PAYLOAD",
                    "下载子目录包含符号链接或非常规目录节点",
                    int(HTTPStatus.CONFLICT),
                )

        leaf_target = walk_cur / rel_to_save.parts[-1]
        try:
            lst = os.lstat(leaf_target)
        except FileNotFoundError as exc:
            raise SecurityBoundaryError(
                "PAYLOAD_NOT_ON_DISK",
                "目标文件尚未落盘，拒绝标记为已完成",
                int(HTTPStatus.CONFLICT),
            ) from exc
        if stat.S_ISLNK(lst.st_mode):
            raise SecurityBoundaryError(
                "PAYLOAD_NOT_ON_DISK",
                "目标文件存在非法符号链接，拒绝标记为已完成",
                int(HTTPStatus.CONFLICT),
            )
        if not stat.S_ISREG(lst.st_mode):
            raise SecurityBoundaryError(
                "NON_REGULAR_PAYLOAD",
                "下载落盘目标不是常规文件",
                int(HTTPStatus.CONFLICT),
            )
        if lst.st_size != expected_file_sz:
            raise SecurityBoundaryError(
                "PAYLOAD_SIZE_MISMATCH",
                f"落盘文件大小 ({lst.st_size} B) 与引擎清单预期 ({expected_file_sz} B) 不一致",
                int(HTTPStatus.CONFLICT),
            )
        rel_name = rel_to_save.as_posix()
        if rel_name in verified_set:
            raise SecurityBoundaryError("ENGINE_MANIFEST_INVALID", "引擎文件清单包含重复路径", int(HTTPStatus.CONFLICT))
        verified_set.add(rel_name)
        total_verified_bytes += lst.st_size
        verified_rel_paths.append(rel_name)

    if total_verified_bytes <= 0:
        raise SecurityBoundaryError(
            "ENGINE_MANIFEST_INVALID",
            "下载引擎返回的文件清单总大小无效 (<= 0 B)",
            int(HTTPStatus.CONFLICT),
        )
    return total_verified_bytes, verified_rel_paths
