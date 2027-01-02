"""Verified file cleanup, sibling protection, and orphan task cleanup mixin."""

from __future__ import annotations

import copy
import logging
import os
import re
import secrets
import stat
from pathlib import Path
from typing import Any

from shared.plugin_runtime.security_io import SecurityBoundaryError

from .manifest import _is_unmodified_preexisting_entry
from .validation import (
    MAX_CANCELLED_PENDING_ENTRIES,
    MOTRIX_BTIH_WATCH_PREFIX,
    MOTRIX_FOLLOWUP_WATCH_TTL_SEC,
    PENDING_TAG_PREFIX,
    _cleanup_identity,
    _cleanup_incomplete,
    _cleanup_manifest_rows,
    _dl_log,
    _extract_btih_hex,
    _host_dirs_overlap,
    _is_engine_unreachable_exc,
    _safe_finite_float,
    _safe_int,
)


class DownloadCleanupMixin:
    """Cleanup file planning, sibling protection, and orphan detection/removal."""

    @staticmethod
    def _pending_source_hashes(tasks: list[dict[str, Any]]) -> set[str | None]:
        return {_extract_btih_hex(str(t.get("sourceUri") or "")) for t in tasks
                if str(t.get("engineGid") or "").startswith(PENDING_TAG_PREFIX)}

    def _cleanup_file_plan(
        self, task: dict[str, Any], pre_delete_manifest: dict[str, Any], save_root: Path, verified_files_raw: list,
    ) -> tuple[list[tuple[Path, bool, bool]], dict[Path, bool]]:
        confirmed_done = bool(task.get("serverConfirmedCompleted"))
        engine_done = bool(pre_delete_manifest.get("engineCompleted"))
        # Collect (candidate_path, task_wrote_hint, is_temp_sidecar) strictly inside `save_root`
        delete_plan: list[tuple[Path, bool, bool]] = []
        manifest_files_raw = list(pre_delete_manifest.get("files") or [])

        manifest_disk_paths: list[str] = []
        raw_dps = pre_delete_manifest.get("diskPaths")
        if isinstance(raw_dps, list):
            for dp_val in raw_dps:
                if isinstance(dp_val, str) and dp_val.strip() and dp_val not in manifest_disk_paths:
                    manifest_disk_paths.append(dp_val)
        raw_dp_single = pre_delete_manifest.get("diskPath")
        if isinstance(raw_dp_single, str) and raw_dp_single.strip() and raw_dp_single not in manifest_disk_paths:
            manifest_disk_paths.append(raw_dp_single)

        manifest_info_hash = ""
        raw_ih = pre_delete_manifest.get("infoHash")
        if isinstance(raw_ih, str) and raw_ih.strip():
            manifest_info_hash = raw_ih.strip().lower()
        if not manifest_info_hash:
            manifest_info_hash = _extract_btih_hex(str(task.get("sourceUri") or "")) or ""

        def _append_temp_variants(path: Path, eligible: bool = True) -> None:
            if not path.name:
                return
            if self.provider_id == "motrix":
                suffixes = (".aria2",) if path.name.endswith(".motrix") else (".aria2", ".motrix", ".motrix.aria2")
            else:
                suffixes = () if path.name.endswith(".!qB") else (".!qB",)
            delete_plan.extend((path.with_name(path.name + ext), eligible, True) for ext in suffixes)

        if (
            not confirmed_done
            and not engine_done
            and not pre_delete_manifest.get("stopConfirmed")
            and not manifest_files_raw
            and not verified_files_raw
            and not manifest_disk_paths
        ):
            raw_tname = str(task.get("name") or "").strip()
            if raw_tname and "\x00" not in raw_tname and raw_tname not in (".", ".."):
                _append_temp_variants(save_root / raw_tname)

        protected_payloads: dict[Path, bool] = {}  # True = unknown progress, False = known complete
        if not confirmed_done:
            for f_entry in manifest_files_raw:
                if not isinstance(f_entry, dict):
                    continue
                raw_f_val = f_entry.get("path") if f_entry.get("path") is not None else f_entry.get("relPath")
                raw_f = str(raw_f_val) if raw_f_val is not None else ""
                if not raw_f or not raw_f.strip() or "\x00" in raw_f:
                    continue
                raw_p = Path(raw_f)
                cand = raw_p if raw_p.is_absolute() else (save_root / raw_p)
                f_done_b = _safe_int(f_entry.get("completedBytes"), 0)
                f_prog = _safe_finite_float(f_entry.get("progress"), 0.0, lo=0.0, hi=1.0)
                is_temp_file = not engine_done and cand.name.endswith((".motrix", ".aria2", ".!qB"))
                wrote_hint = engine_done or f_done_b > 0 or f_prog > 0.0 or is_temp_file
                incomplete = _cleanup_incomplete(f_entry)
                if incomplete is not True:
                    protected_payloads[cand] = protected_payloads.get(cand, True) and incomplete is None
                    if incomplete is None:
                        delete_plan.append((cand, False, False))  # count only if present and not pre-existing
                    continue
                delete_plan.append((cand, wrote_hint, False))
                _append_temp_variants(cand)

            for raw_dp in manifest_disk_paths:
                if "\x00" in raw_dp:
                    continue
                dp_raw_p = Path(raw_dp)
                dp_cand = dp_raw_p if dp_raw_p.is_absolute() else (save_root / dp_raw_p)
                if not dp_cand.is_relative_to(save_root) or ".." in dp_cand.parts or dp_cand == save_root:
                    continue
                try:
                    mode = dp_cand.lstat().st_mode if dp_cand.parent.resolve() == dp_cand.parent else 0
                except (OSError, RuntimeError):
                    mode = 0
                # Reserve even the absent variants: a later type change must not grant ownership.
                if dp_cand.name.endswith((".motrix", ".aria2", ".!qB")):
                    delete_plan.append((dp_cand, stat.S_ISREG(mode), True))
                if not engine_done:
                    _append_temp_variants(dp_cand, stat.S_ISREG(mode))
                if manifest_info_hash:
                    for ext in (".torrent", ".torrent.aria2"):
                        delete_plan.append((dp_cand / (manifest_info_hash + ext), stat.S_ISDIR(mode), True))
            if manifest_info_hash:
                if self.provider_id == "motrix":
                    delete_plan.append((save_root / f"{manifest_info_hash}.torrent", True, True))
                    delete_plan.append((save_root / f"{manifest_info_hash}.torrent.aria2", True, True))
                else:
                    delete_plan.append((save_root / f".{manifest_info_hash}.parts", True, True))

        for rel_verified in verified_files_raw:
            rel_p = Path(str(rel_verified))
            if not rel_p.is_absolute() and ".." not in rel_p.parts and rel_p.parts:
                cand_v = save_root / rel_p
                delete_plan.append((cand_v, True, False))

        return delete_plan, protected_payloads

    def _cancel_manifest(self, task: dict[str, Any], gid: str) -> dict[str, Any]:
        """Capture scope while the engine still has a record, never on deferred unlink."""
        return self._capture_cancel_manifest(task, self._stopped_cancel_state(gid))

    def _stopped_cancel_state(self, gid: str, doc: dict[str, Any] | None = None) -> dict[str, Any]:
        if doc is None:
            doc = self.driver.query_task_completion(gid)
        idle = {"paused", "stopped", "pauseddl", "stoppeddl", "pausedup", "stoppedup",
                "error", "missingfiles", "completed", "failed"}
        def needs_stop(state: dict[str, Any]) -> bool:
            return not (state.get("engineMissing") or state.get("engineCompleted")
                        or str(state.get("status")).lower() in idle)

        if needs_stop(doc):
            try:
                self.driver.apply_action(gid, "pause")
                doc = self.driver.query_task_completion(gid)
            except Exception as exc:
                if _is_engine_unreachable_exc(exc):
                    raise
                raise SecurityBoundaryError("DELETE_SCOPE_CHANGED", "无法确认引擎已停写，请等待引擎停止后重试", 409) from exc
            if needs_stop(doc):
                raise SecurityBoundaryError("DELETE_SCOPE_CHANGED", "引擎尚未确认停写，请等待引擎停止后重试", 409)
        return doc

    def _capture_cancel_manifest(self, task: dict[str, Any], doc: dict[str, Any]) -> dict[str, Any]:
        doc = dict(doc)
        if "unselectedPaths" in doc:
            doc["files"] = _cleanup_manifest_rows(doc)
            del doc["unselectedPaths"]
        if doc.get("engineMissing"):
            return {**doc, "cleanupStats": {}}
        try:
            self.sandbox.ensure_pool_ready()
            _, root = self.sandbox.normalize_logical_and_host_path(task["savePath"])
        except (OSError, SecurityBoundaryError):
            doc["cleanupStats"] = None
            return doc
        captured = {}
        candidates, protected = self._cleanup_file_plan(task, doc, root, [])
        for path, wrote_hint, is_sidecar in candidates:
            try:
                rel = path.relative_to(root)
                if not rel.parts or ".." in rel.parts or path in protected:
                    continue
                key = rel.as_posix()
                if captured.get(key) is not None:
                    continue
                captured[key] = None
                if (not is_sidecar or wrote_hint) and path.parent.resolve() == path.parent:
                    st = path.lstat()
                    if stat.S_ISREG(st.st_mode):
                        captured[key] = _cleanup_identity(st)
            except (ValueError, OSError, RuntimeError):
                continue
        doc["cleanupStats"] = captured
        return doc

    def _cleanup_task_files_locked(self, task: dict[str, Any], pre_delete_manifest: dict[str, Any]) -> int | None:
        """Number of unverifiable files retained, or None when disk cleanup must be retried."""
        cur_task_id = str(task.get("id") or "")
        try:
            self.sandbox.ensure_pool_ready()
        except SecurityBoundaryError as exc:
            _dl_log(self.provider_id, logging.WARNING, "task_file_cleanup_failed", task_id=cur_task_id, reason=exc.code)
            return None
        try:
            _, host_save_dir = self.sandbox.normalize_logical_and_host_path(task["savePath"])
        except SecurityBoundaryError as exc:
            if exc.code == "SYMLINK_ESCAPE_DENIED":
                return 0
            _dl_log(self.provider_id, logging.WARNING, "task_file_cleanup_failed", task_id=cur_task_id, reason=exc.code)
            return None
        try:
            lst_save_dir = os.lstat(host_save_dir)
        except (FileNotFoundError, NotADirectoryError):
            return 0
        except OSError as exc:
            _dl_log(self.provider_id, logging.WARNING, "task_file_cleanup_failed", task_id=cur_task_id, exc_type=type(exc).__name__)
            return None
        if stat.S_ISLNK(lst_save_dir.st_mode) or not stat.S_ISDIR(lst_save_dir.st_mode):
            return 0
        try:
            save_root = host_save_dir.resolve()
        except OSError:
            return None
        created_at_ns = int(task.get("createdAtNs") or 0)
        preexisting = task.get("preexistingTarget")
        preexisting_map, snapshot_complete = self._load_task_snapshot_locked(task)
        confirmed_done = bool(task.get("serverConfirmedCompleted"))
        engine_done = bool(pre_delete_manifest.get("engineCompleted"))
        if engine_done and not confirmed_done:
            # A deferred cancellation may learn the transfer finished only after
            # the record was removed. Its temporary-file consent is not permission
            # to unlink a finished payload. Leave it (and any sidecars) in place.
            return 0

        own_sidecar_ext = ".!qB" if self.provider_id == "qbittorrent" else ".aria2"

        def _norm_host_leaf(p: Path) -> str:
            return os.path.normcase(str(p.parent.resolve(strict=False) / p.name))

        sibling_protected_paths, has_overlapping_unknown_sibling = self._collect_sibling_protected_paths_locked(
            save_root=save_root,
            exclude_task_id=cur_task_id,
        )

        verified_stats_raw, _ = self._load_task_verified_manifest_locked(task)
        verified_files = list(verified_stats_raw) or list(task.get("verifiedFiles") or [])
        delete_plan, protected_payloads = self._cleanup_file_plan(task, pre_delete_manifest, save_root, verified_files)
        explicit_payloads = set(protected_payloads) | {p for p, _, sidecar in delete_plan if not sidecar}
        captured = pre_delete_manifest.get("cleanupStats") or {}
        seen_resolved: set[Path] = set()
        touched_dirs: set[Path] = set()
        had_unlink_error = False
        unverified_files = 0
        for candidate_file, wrote_hint, _is_sidecar in delete_plan:
            if _is_sidecar and (not wrote_hint or candidate_file in explicit_payloads):
                continue
            try:
                cand_parent = candidate_file.parent
                rel_parent = cand_parent.relative_to(save_root)
                if ".." in rel_parent.parts:
                    continue
                # Ensure no symlink ancestor between `save_root` and `candidate_file`
                walk_dir = save_root
                symlink_ancestor = False
                for seg in rel_parent.parts:
                    walk_dir = walk_dir / seg
                    if walk_dir.is_symlink():
                        symlink_ancestor = True
                        break
                if symlink_ancestor:
                    continue

                target_file = walk_dir / candidate_file.name
                if target_file in seen_resolved:
                    continue
                seen_resolved.add(target_file)

                lst = os.lstat(target_file)
                if not stat.S_ISREG(lst.st_mode) or stat.S_ISLNK(lst.st_mode):
                    continue

                rel_target_posix = target_file.relative_to(save_root).as_posix()
                if _norm_host_leaf(target_file) in sibling_protected_paths:
                    continue
                # Never delete ANY unmodified pre-existing file OR sidecar (.!qB/.aria2)
                # that existed before task creation, even after confirmed_done=True!
                if _is_unmodified_preexisting_entry(
                    rel_target_posix,
                    lst,
                    preexisting_entries=preexisting_map,
                    snapshot_complete=snapshot_complete,
                    legacy_preexisting_target=preexisting if isinstance(preexisting, dict) else None,
                    task_name=str(task.get("name") or ""),
                    created_at_ns=created_at_ns,
                ):
                    continue
                if target_file in protected_payloads:
                    unverified_files += int(protected_payloads[target_file])
                    continue
                if not _is_sidecar and not confirmed_done:
                    # The snapshot is a boundary on our knowledge, not proof
                    # of ownership when it is absent or incomplete.
                    if not snapshot_complete and rel_target_posix not in verified_stats_raw:
                        unverified_files += 1
                        continue
                    if not wrote_hint:
                        # Engines can create empty placeholders before reporting
                        # progress. Retain ordinary payloads, but clean a known
                        # new empty placeholder with corroborating sidecar evidence.
                        sidecar = target_file.with_name(target_file.name + own_sidecar_ext)
                        try:
                            control = os.lstat(sidecar)
                        except OSError:
                            unverified_files += 1
                            continue
                        if (sidecar in explicit_payloads or _norm_host_leaf(sidecar) in sibling_protected_paths
                                or not snapshot_complete or rel_target_posix in preexisting_map
                                or lst.st_size != 0 or not stat.S_ISREG(control.st_mode)
                                or captured.get(sidecar.relative_to(save_root).as_posix()) != _cleanup_identity(control)):
                            unverified_files += 1
                            continue
                if confirmed_done and not _is_sidecar:
                    rec_stat = verified_stats_raw.get(rel_target_posix)
                    if not isinstance(rec_stat, list) or len(rec_stat) != 3:
                        unverified_files += 1
                        continue
                    try:
                        expected_vec = [int(rec_stat[0]), int(rec_stat[1]), int(rec_stat[2])]
                    except (TypeError, ValueError):
                        unverified_files += 1
                        continue
                    if [int(lst.st_size), int(lst.st_mtime_ns), int(lst.st_ino)] != expected_vec:
                        unverified_files += 1
                        continue

                if has_overlapping_unknown_sibling:
                    had_unlink_error = True
                    break

                try:
                    if not confirmed_done and captured.get(rel_target_posix) != _cleanup_identity(target_file.lstat()):
                        unverified_files += 1
                        continue
                    target_file.unlink(missing_ok=True)
                except OSError:
                    had_unlink_error = True
                    continue
                if walk_dir != save_root:
                    touched_dirs.add(walk_dir)
            except (FileNotFoundError, NotADirectoryError, ValueError):
                pass
            except OSError:
                had_unlink_error = True

        if unverified_files:
            _dl_log(self.provider_id, logging.INFO, "task_cleanup_unverified_files_kept",
                    task_id=cur_task_id, count=unverified_files)
        # Best-effort prune empty task subdirectories under `save_root` (deepest first)
        for sub_dir in sorted(touched_dirs, key=lambda p: len(p.parts), reverse=True):
            cur = sub_dir
            while cur != save_root:
                try:
                    cur.rmdir()
                except OSError:
                    break
                cur = cur.parent
        return None if had_unlink_error else unverified_files

    def _collect_sibling_protected_paths_locked(
        self,
        *,
        save_root: Path,
        exclude_task_id: str = "",
    ) -> tuple[set[str], bool]:
        own_sidecar_ext = ".!qB" if self.provider_id == "qbittorrent" else ".aria2"

        def _norm_host_leaf(p: Path) -> str:
            return os.path.normcase(str(p.parent.resolve(strict=False) / p.name))

        sibling_protected_paths: set[str] = set()
        has_overlapping_unknown_sibling = False
        for other in self._state.get("tasks") or []:
            if not isinstance(other, dict):
                continue
            if exclude_task_id and str(other.get("id") or "") == exclude_task_id:
                continue
            try:
                _, other_host_dir = self.sandbox.normalize_logical_and_host_path(
                    str(other.get("savePath") or "")
                )
                other_save_root = other_host_dir.resolve(strict=False)
            except Exception:
                continue
            if not _host_dirs_overlap(save_root, other_save_root):
                continue
            if bool(other.get("serverConfirmedCompleted")):
                verified_stats, excluded = self._load_task_verified_manifest_locked(other)
                other_verified = [*(verified_stats or other.get("verifiedFiles") or []), *excluded]
                if other_verified:
                    for rel_ov in other_verified:
                        rel_op = Path(str(rel_ov))
                        if not rel_op.is_absolute() and ".." not in rel_op.parts and rel_op.parts:
                            try:
                                sibling_protected_paths.add(_norm_host_leaf(other_save_root / rel_op))
                            except Exception:
                                pass
                else:
                    raw_other_name = other.get("name")
                    other_name = str(raw_other_name) if raw_other_name is not None else ""
                    if other_name and other_name.strip() and "\x00" not in other_name:
                        try:
                            sibling_protected_paths.add(_norm_host_leaf(other_save_root / other_name))
                        except Exception:
                            pass
                if not other.get("needsLiveExclusions"):
                    continue
            raw_other_name = other.get("name")
            other_name = str(raw_other_name) if raw_other_name is not None else ""
            if other_name and other_name.strip() and "\x00" not in other_name and other_name not in (".", ".."):
                oname_cand = other_save_root / other_name
                sibling_protected_paths.add(_norm_host_leaf(oname_cand))
                sibling_protected_paths.add(
                    _norm_host_leaf(oname_cand.with_name(f"{oname_cand.name}{own_sidecar_ext}"))
                )
                if self.provider_id == "motrix":
                    sibling_protected_paths.add(
                        _norm_host_leaf(oname_cand.with_name(f"{oname_cand.name}.motrix"))
                    )
                    sibling_protected_paths.add(
                        _norm_host_leaf(oname_cand.with_name(f"{oname_cand.name}.motrix.aria2"))
                    )
            other_gid = str(other.get("engineGid") or "")
            if not other_gid or other_gid.startswith(PENDING_TAG_PREFIX):
                has_overlapping_unknown_sibling = True
                continue
            try:
                other_manifest = self.driver.query_task_completion(other_gid)
            except Exception:
                has_overlapping_unknown_sibling = True
                continue
            other_rows = _cleanup_manifest_rows(other_manifest) if isinstance(other_manifest, dict) else []
            if not other_rows:
                has_overlapping_unknown_sibling = True
                continue
            for of_entry in other_rows:
                if not isinstance(of_entry, dict):
                    continue
                for key_name in ("path", "relPath"):
                    raw_oval = of_entry.get(key_name)
                    oraw = str(raw_oval) if raw_oval is not None else ""
                    if not oraw or not oraw.strip() or "\x00" in oraw:
                        continue
                    op = Path(oraw)
                    ocand = op if op.is_absolute() else (other_save_root / op)
                    try:
                        sibling_protected_paths.add(_norm_host_leaf(ocand))
                        sibling_protected_paths.add(
                            _norm_host_leaf(ocand.with_name(f"{ocand.name}{own_sidecar_ext}"))
                        )
                        if self.provider_id == "motrix":
                            sibling_protected_paths.add(
                                _norm_host_leaf(ocand.with_name(f"{ocand.name}.motrix"))
                            )
                            sibling_protected_paths.add(
                                _norm_host_leaf(ocand.with_name(f"{ocand.name}.motrix.aria2"))
                            )
                    except Exception:
                        pass
            if self.provider_id == "motrix":
                raw_odps: list[Any] = []
                if isinstance(other_manifest.get("diskPaths"), list):
                    raw_odps.extend(other_manifest["diskPaths"])
                if other_manifest.get("diskPath"):
                    raw_odps.append(other_manifest["diskPath"])
                for raw_odp in raw_odps:
                    odp_s = raw_odp if isinstance(raw_odp, str) else ""
                    if not odp_s or "\x00" in odp_s:
                        continue
                    odp_p = Path(odp_s)
                    odp_cand = odp_p if odp_p.is_absolute() else (other_save_root / odp_p)
                    try:
                        sibling_protected_paths.add(_norm_host_leaf(odp_cand))
                        sibling_protected_paths.add(
                            _norm_host_leaf(odp_cand.with_name(f"{odp_cand.name}.aria2"))
                        )
                    except Exception:
                        pass
            else:
                other_ih = str(other_manifest.get("infoHash") or "").strip().lower()
                if not other_ih and re.fullmatch(r"[0-9a-fA-F]{40}", other_gid):
                    other_ih = other_gid.lower()
                if other_ih:
                    try:
                        sibling_protected_paths.add(_norm_host_leaf(other_save_root / f".{other_ih}.parts"))
                    except Exception:
                        pass
        return sibling_protected_paths, has_overlapping_unknown_sibling

    def _detect_orphan_engine_tasks_locked(
        self,
        *,
        raise_on_error: bool = False,
        prefetched_tasks: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        if prefetched_tasks is not None:
            listed = prefetched_tasks
        else:
            list_tasks = getattr(self.driver, "list_engine_tasks", None)
            if not callable(list_tasks):
                return []
            try:
                listed = list_tasks()
            except Exception:
                if raise_on_error:
                    raise
                return []
        if not isinstance(listed, list):
            return []

        tracked_gids = {
            str(t.get("engineGid") or "").strip()
            for t in (self._state.get("tasks") or [])
            if isinstance(t, dict) and str(t.get("engineGid") or "").strip()
        }
        tracked_btihs = {
            h
            for h in (
                _extract_btih_hex(str(t.get("sourceUri") or ""))
                for t in (self._state.get("tasks") or [])
                if isinstance(t, dict)
            )
            if h
        }
        orphans: list[dict[str, Any]] = []
        for item in listed:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("id") or "").strip()
            if not tid or tid in tracked_gids:
                continue
            status_val = str(item.get("status") or "").strip().lower()
            if status_val == "removed":
                continue
            ih = str(item.get("infoHash") or "").strip().lower()
            if ih and ih in tracked_btihs:
                continue
            t_type = str(item.get("type") or "").strip().lower()
            raw_name = item.get("finalName") or item.get("name") or ""
            display_name = str(raw_name).strip() if isinstance(raw_name, str) else ""
            if not display_name:
                display_name = f"BT 任务 ({ih[:8]})" if ih else tid
            orphans.append(
                {
                    "engineTaskId": tid,
                    "name": display_name,
                    "status": status_val or "unknown",
                    "type": t_type,
                    "totalBytes": max(0, _safe_int(item.get("totalBytes"), 0)),
                    "downloadedBytes": max(0, _safe_int(item.get("downloadedBytes"), 0)),
                    "downloadSpeed": max(0, _safe_int(item.get("downloadSpeed"), 0)),
                    "infoHash": ih,
                }
            )
        orphans.sort(
            key=lambda row: (
                0 if row["type"] == "bt" else 1,
                0 if row["status"] != "completed" else 1,
                row["engineTaskId"],
            )
        )
        return orphans

    def _cleanup_orphan_temp_files_locked(self, orphan_manifests: list[dict[str, Any]]) -> tuple[int, bool]:
        if not orphan_manifests:
            return 0, False
        try:
            self.sandbox.ensure_pool_ready()
            data_root = self.sandbox.data_root.resolve()
        except (SecurityBoundaryError, OSError):
            return 0, True

        def _norm_host_leaf(p: Path) -> str:
            return os.path.normcase(str(p.parent.resolve(strict=False) / p.name))

        def _resolve_no_symlink(candidate: Path) -> Path | None:
            try:
                cand_parent = candidate.parent
                rel_parent = cand_parent.relative_to(data_root)
            except (OSError, ValueError):
                return None
            if ".." in rel_parent.parts:
                return None
            walk_dir = data_root
            for seg in rel_parent.parts:
                walk_dir = walk_dir / seg
                if walk_dir.is_symlink():
                    return None
            return walk_dir / candidate.name

        cleaned_count = 0
        temp_cleanup_skipped = False
        seen_unlinked: set[Path] = set()
        touched_dirs: list[tuple[Path, Path]] = []

        for manifest in orphan_manifests:
            raw_ih = str(manifest.get("infoHash") or "").strip().lower()
            manifest_ih = raw_ih if re.fullmatch(r"[0-9a-f]{40}", raw_ih) else ""

            def _is_temp_artifact(name: str) -> bool:
                if name.endswith((".motrix", ".motrix.aria2", ".aria2")):
                    return True
                if manifest_ih and name.lower() in (
                    f"{manifest_ih}.torrent",
                    f"{manifest_ih}.torrent.aria2",
                ):
                    return True
                return False

            save_root = None
            raw_save_dir = manifest.get("saveDir")
            if isinstance(raw_save_dir, str) and raw_save_dir.strip() and "\x00" not in raw_save_dir:
                resolved_sd = _resolve_no_symlink(Path(raw_save_dir) / ".probe")
                if resolved_sd is not None:
                    sd_dir = resolved_sd.parent
                    try:
                        sd_st = os.lstat(sd_dir)
                        if not stat.S_ISLNK(sd_st.st_mode) and stat.S_ISDIR(sd_st.st_mode):
                            save_root = sd_dir
                    except OSError:
                        pass

            if save_root is None:
                temp_cleanup_skipped = True
                continue
            protected_paths, has_unknown_sibling = self._collect_sibling_protected_paths_locked(
                save_root=save_root,
                exclude_task_id="",
            )
            if has_unknown_sibling:
                temp_cleanup_skipped = True
                continue

            delete_candidates: list[Path] = []
            for f_entry in manifest.get("files") or []:
                if not isinstance(f_entry, dict):
                    continue
                raw_f_val = f_entry.get("path") if f_entry.get("path") is not None else f_entry.get("relPath")
                raw_f = str(raw_f_val) if raw_f_val is not None else ""
                if not raw_f or not raw_f.strip() or "\x00" in raw_f:
                    continue
                raw_p = Path(raw_f)
                cand = raw_p if raw_p.is_absolute() else (save_root / raw_p)
                safe_cand = _resolve_no_symlink(cand)
                if safe_cand is None:
                    continue
                if _is_temp_artifact(safe_cand.name):
                    delete_candidates.append(safe_cand)
                direct_aria2 = safe_cand.with_name(f"{safe_cand.name}.aria2")
                try:
                    da_st = os.lstat(direct_aria2)
                    if stat.S_ISREG(da_st.st_mode) and not stat.S_ISLNK(da_st.st_mode):
                        delete_candidates.append(direct_aria2)
                except OSError:
                    pass
                for m_side_name in (f"{safe_cand.name}.motrix", f"{safe_cand.name}.motrix.aria2"):
                    mp = safe_cand.with_name(m_side_name)
                    try:
                        mst = os.lstat(mp)
                        if stat.S_ISREG(mst.st_mode) and not stat.S_ISLNK(mst.st_mode):
                            delete_candidates.append(mp)
                    except OSError:
                        pass
                # An orphan control file alone does not prove the adjacent
                # payload is owned by the orphaned job. Preserve that payload.

            raw_dps: list[str] = []
            if isinstance(manifest.get("diskPaths"), list):
                for dp_v in manifest["diskPaths"]:
                    if isinstance(dp_v, str) and dp_v.strip():
                        raw_dps.append(dp_v)
            if isinstance(manifest.get("diskPath"), str) and manifest["diskPath"].strip():
                raw_dps.append(manifest["diskPath"])
            for raw_dp in raw_dps:
                if "\x00" in raw_dp:
                    continue
                dp_p = Path(raw_dp)
                safe_dp = _resolve_no_symlink(dp_p if dp_p.is_absolute() else (save_root / dp_p))
                if safe_dp is None or safe_dp in (save_root, data_root):
                    continue
                try:
                    dp_st = os.lstat(safe_dp)
                except OSError:
                    continue
                if stat.S_ISLNK(dp_st.st_mode):
                    continue
                if stat.S_ISREG(dp_st.st_mode):
                    if _is_temp_artifact(safe_dp.name):
                        delete_candidates.append(safe_dp)
                    dp_aria2 = safe_dp.with_name(f"{safe_dp.name}.aria2")
                    try:
                        a_st = os.lstat(dp_aria2)
                        if stat.S_ISREG(a_st.st_mode) and not stat.S_ISLNK(a_st.st_mode):
                            delete_candidates.append(dp_aria2)
                    except OSError:
                        pass
                elif stat.S_ISDIR(dp_st.st_mode) and manifest_ih and safe_dp.name.lower() == manifest_ih:
                    touched_dirs.append((safe_dp, save_root))
                    delete_candidates.append(safe_dp / f"{manifest_ih}.torrent")
                    delete_candidates.append(safe_dp / f"{manifest_ih}.torrent.aria2")

            if manifest_ih:
                delete_candidates.append(save_root / f"{manifest_ih}.torrent")
                delete_candidates.append(save_root / f"{manifest_ih}.torrent.aria2")
                hash_dir = _resolve_no_symlink(save_root / manifest_ih)
                if hash_dir is not None and hash_dir not in (save_root, data_root):
                    try:
                        hd_st = os.lstat(hash_dir)
                        if not stat.S_ISLNK(hd_st.st_mode) and stat.S_ISDIR(hd_st.st_mode):
                            touched_dirs.append((hash_dir, save_root))
                    except OSError:
                        pass

            for cand in delete_candidates:
                safe_target = _resolve_no_symlink(cand)
                if safe_target is None or not safe_target.is_relative_to(save_root) or safe_target in seen_unlinked:
                    continue
                seen_unlinked.add(safe_target)
                try:
                    lst = os.lstat(safe_target)
                except (FileNotFoundError, NotADirectoryError, OSError):
                    continue
                if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                    continue
                if _norm_host_leaf(safe_target) in protected_paths:
                    continue
                try:
                    safe_target.unlink(missing_ok=True)
                    cleaned_count += 1
                    if safe_target.parent not in (save_root, data_root):
                        touched_dirs.append((safe_target.parent, save_root))
                except OSError:
                    continue

        for sub_dir, boundary_root in sorted(
            {(d, b) for d, b in touched_dirs if d not in (b, data_root)},
            key=lambda item: len(item[0].parts),
            reverse=True,
        ):
            cur = sub_dir
            while cur != boundary_root and cur != data_root:
                try:
                    cur.rmdir()
                except OSError:
                    break
                cur = cur.parent
        return cleaned_count, temp_cleanup_skipped

    def clear_orphan_tasks(self, *, delete_temp_files: bool = False) -> dict[str, Any]:
        with self._lock:
            self._reconcile_live_tasks_locked()
            orphans = self._detect_orphan_engine_tasks_locked(raise_on_error=True)
            if not orphans:
                return {
                    "ok": True,
                    "clearedCount": 0,
                    "cleanedFilesCount": 0,
                    "tempCleanupSkipped": False,
                    "orphanTasks": [],
                }

            removed_ids: set[str] = set()
            removed_hashes: set[str] = set()
            orphan_manifests: list[dict[str, Any]] = []
            max_passes = 2
            pending_batch = list(orphans)
            partial_failure = None
            try:
                for _ in range(max_passes):
                    if not pending_batch:
                        break
                    for item in pending_batch:
                        gid = str(item.get("engineTaskId") or "").strip()
                        if not gid or gid in removed_ids:
                            continue
                        ih = str(item.get("infoHash") or "").strip().lower()
                        if delete_temp_files and str(item.get("status") or "").lower() != "completed":
                            try:
                                queried = self.driver.query_task_completion(gid)
                            except Exception as exc:
                                if _is_engine_unreachable_exc(exc):
                                    raise
                                queried = None
                            if isinstance(queried, dict) and not queried.get("engineCompleted"):
                                manifest_entry = dict(queried)
                                if ih and not manifest_entry.get("infoHash"):
                                    manifest_entry["infoHash"] = ih
                                orphan_manifests.append(manifest_entry)
                            elif ih:
                                orphan_manifests.append({"infoHash": ih, "files": []})
                        self.driver.apply_action(gid, "delete")
                        removed_ids.add(gid)
                        if re.fullmatch(r"[0-9a-f]{40}", ih):
                            removed_hashes.add(ih)
                    pending_batch = [
                        row
                        for row in self._detect_orphan_engine_tasks_locked(raise_on_error=True)
                        if str(row.get("engineTaskId") or "").strip() not in removed_ids
                    ]
            except Exception as exc:
                if not removed_ids:
                    raise
                partial_failure = exc
            if removed_ids:
                self._record_engine_list_change_locked(removed_ids)

            if removed_hashes:
                tracked_btihs = {
                    h
                    for h in (
                        _extract_btih_hex(str(t.get("sourceUri") or ""))
                        for t in (self._state.get("tasks") or [])
                        if isinstance(t, dict)
                    )
                    if h
                }
                watch_candidates = sorted(removed_hashes - tracked_btihs)
                if watch_candidates:
                    prev_state = copy.deepcopy(self._state)
                    try:
                        del_cleanup_ids: set[str] = set()
                        cancelled_list = list(self._state.get("cancelledPending") or [])
                        now_watch = int(self.wall_clock())
                        added_watch = False
                        for btih in watch_candidates:
                            watch_gid = f"{MOTRIX_BTIH_WATCH_PREFIX}{btih}"
                            if any(str(c.get("pendingGid") or "") == watch_gid for c in cancelled_list):
                                continue
                            if len(cancelled_list) >= MAX_CANCELLED_PENDING_ENTRIES:
                                self._reconcile_cancelled_pending_locked(
                                    poll_unresolved=True, cleanup_ids=del_cleanup_ids
                                )
                                cancelled_list = list(self._state.get("cancelledPending") or [])
                            if len(cancelled_list) >= MAX_CANCELLED_PENDING_ENTRIES:
                                break
                            cancelled_list.append(
                                {
                                    "id": f"mx-orphan-{secrets.token_hex(4)}",
                                    "pendingGid": watch_gid,
                                    # Engine-only watcher: never infer a filesystem owner.
                                    "savePath": "",
                                    "name": btih,
                                    "createdAtNs": 0,
                                    "preexistingTarget": None,
                                    "serverConfirmedCompleted": False,
                                    "percent": 0,
                                    "deleteWithFiles": False,
                                    "cancelledAt": now_watch,
                                    "expiresAt": now_watch + MOTRIX_FOLLOWUP_WATCH_TTL_SEC,
                                }
                            )
                            added_watch = True
                        if added_watch:
                            self._state["cancelledPending"] = cancelled_list
                            self._persist_locked()
                            self._purge_task_artifacts_locked(del_cleanup_ids)
                            self._wake_reconciler.set()
                    except Exception:
                        self._state = prev_state
                        raise

            cleaned_files_count = 0
            temp_cleanup_skipped = False
            if partial_failure is not None:
                # Keep all local files until the engine inventory is complete.
                raise SecurityBoundaryError("ORPHAN_CLEAR_PARTIAL",
                    f"已清除 {len(removed_ids)} 个引擎任务；其余任务状态未确认，已保留临时文件，请刷新后重试。",
                    409) from partial_failure
            if delete_temp_files and orphan_manifests:
                cleaned_files_count, temp_cleanup_skipped = self._cleanup_orphan_temp_files_locked(
                    orphan_manifests
                )

            remaining_orphans = self._detect_orphan_engine_tasks_locked(raise_on_error=False)
            _dl_log(
                self.provider_id,
                logging.INFO,
                "orphan_tasks_cleared",
                cleared_count=len(removed_ids),
                cleaned_files_count=cleaned_files_count,
                delete_temp_files=bool(delete_temp_files),
            )
            return {
                "ok": True,
                "clearedCount": len(removed_ids),
                "cleanedFilesCount": cleaned_files_count,
                "tempCleanupSkipped": temp_cleanup_skipped,
                "orphanTasks": remaining_orphans,
            }
