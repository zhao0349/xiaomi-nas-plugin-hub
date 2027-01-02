"""Rebuild conflict preparation, resolution, and incomplete-item reclassification."""

from __future__ import annotations

import hashlib
import json
import logging
import tempfile
import os
import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from xmhub_micloudbackup.gallery import _apply_owner_mode, _publish_verified_file
from xmhub_micloudbackup.ledger import rebuild_scope
from xmhub_micloudbackup.paths import drive_smb_name_key
from xmhub_micloudbackup.rebuild import (
    RebuildError,
    _checked_path,
    _scan,
    valid_sha1,
)


class RebuildUserError(RebuildError):
    """A fixed, user-facing message that contains no file paths or provider details."""


REBUILD_WRITE_BATCH_SIZE = 250
# Checked after each completed item; a single item's own processing time is not bounded by this interval.
REBUILD_WRITE_FLUSH_INTERVAL_SEC = 1.0


def _index_decision(retained_owners: dict[str, set[str]], book, item_id: str, choice: Mapping[str, str]) -> None:
    action = choice.get("action", "")
    rel_path = choice.get("relPath", "")
    actual_path = choice.get("actualPath", "")
    if action != "track_sidecar" and rel_path:
        retained_owners.setdefault(book._choice_path_key(rel_path), set()).add(item_id)
    if actual_path:
        retained_owners.setdefault(book._choice_path_key(actual_path), set()).add(item_id)


def _build_retained_index(book, decisions_map: Mapping[str, Mapping[str, str]]) -> dict[str, set[str]]:
    retained_owners: dict[str, set[str]] = {}
    for item_id, choice in decisions_map.items():
        _index_decision(retained_owners, book, item_id, choice)
    return retained_owners


def _is_path_retained_by_other(
    retained_owners: Mapping[str, set[str]], book, path: str, *, item_id: str,
) -> bool:
    key = book._choice_path_key(path)
    prefixes = [key[:i] for i, c in enumerate(key) if c == "/" and i] + [key]
    return any(
        any(owner != item_id for owner in retained_owners.get(prefix, ()))
        for prefix in prefixes
    )


def prepare_conflict_actions(pending, selected):
    """Apply the same persisted family rules before enqueue and again before writing."""
    requested = dict(selected)
    paired = set()
    # A media file and its generated companion are one output family. An
    # explicit decision on either must be consistent with the other's
    # pending decision; otherwise a copied companion would detach from media.
    for iid, row in pending.items():
        anchor = row.get("anchorItemId")
        if not anchor or anchor not in pending:
            continue
        action = requested.get(iid) or requested.get(anchor)
        if not action:
            continue
        if ((iid in requested and requested[iid] != action) or
                (anchor in requested and requested[anchor] != action) or
                action not in row["allowedDecisions"] or action not in pending[anchor]["allowedDecisions"]):
            raise RebuildUserError("主文件和伴随文件的冲突处理方式须一致", code="REBUILD_CHANGED")
        requested[iid] = requested[anchor] = action
        paired.update((iid, anchor))
    # Keep-local protects even a missing or previously identical output.
    # A missing original can still have a local owner. Only use the original
    # name when it is writable and the output isn't part of a paired copy.
    for iid, action in tuple(requested.items()):
        if action == "keep_both" and iid not in paired and "keep_cloud" in pending[iid]["allowedDecisions"]:
            info = json.loads(pending[iid]["itemJson"])
            if info.get("status") == "cloud_only":
                requested[iid] = "keep_cloud"
    for iid, action in requested.items():
        if action != "keep_local" and any(dep in pending and dep not in requested
                                          for dep in pending[iid].get("dependsOnItemIds", ())):
            raise RebuildUserError("请先处理关联的附件冲突", code="REBUILD_CHANGED")
    return requested




def _file_progress(update, phase, total, stats=None):
    """Report completed items before starting the named file, across both roots."""
    processed = 0
    def report(path="", *, advance=True):
        nonlocal processed
        if update:
            update(phase=phase, processed=processed, totalItems=total,
                   percent=processed * 100 // total if total else None,
                   currentFile=path.rsplit("/", 1)[-1], **(stats or {}))
        if path and advance:
            processed += 1
    return report




def _close(source):
    # Cleanup cannot invalidate an already committed task. Log the type, not
    # staging paths or untrusted cloud names.
    close = getattr(source, "close", None)
    if close:
        try:
            close()
        except OSError as exc:
            logging.getLogger("micloudbackup").warning("rebuild_staging_cleanup_failed: %s", type(exc).__name__)



class TaskRebuildConflictsMixin:
    """Conflict classification, local-only report, resolution, and reclassification."""

    def _ordinary_failure(self, book, source, plan, entry, stats, exc=None):
        c = entry.cloud
        m = plan.context.snapshot.item_metadata.get(c.item_id, {})
        if m.get("anchor") and book.has_failed_item(plan.context.task_id, m["anchor"], "REBUILD_SIDECAR_PENDING"):
            # The primary's retry row already survives a failed sidecar publication.
            stats["failed"] += 1
            return True
        payload_getter = getattr(source, "failure_payload", None)
        payload = payload_getter(c, m) if callable(payload_getter) else None
        if payload is None:
            return False
        book.record_failed_item(task_id=plan.context.task_id, item_id=c.item_id, album_id=m["albumId"],
                                is_shared=m.get("isShared", False), file_name=entry.rel_path.rsplit("/", 1)[-1],
                                error_code=getattr(exc, "code", "DOWNLOAD_FAILED") if exc else "REBUILD_SOURCE_METADATA_INCOMPLETE",
                                error_message="重建下载失败，请重试" if exc else "云端缺少文件大小或摘要，未下载",
                                attempts=1, item_json=json.dumps(payload, ensure_ascii=False))
        stats["failed"] += 1
        return True

    @staticmethod
    def _requires_conflict(book, plan, root, entry):
        return (entry.status in ("different", "type_conflict")
                or (entry.status == "unknown" and entry.local is not None)
                or book.is_rebuild_path_retained_by_other(
                    plan.context.task_id, plan.key(root.logical_root, entry.rel_path), item_id=entry.cloud.item_id))

    def _conflict_spec(self, book, plan, root, entry, *, linked=False, refresh_pending=False, retained_owners=None):
        c = entry.cloud
        m = plan.context.snapshot.item_metadata.get(c.item_id, {})
        logical = plan.key(root.logical_root, entry.rel_path)
        tid = plan.context.task_id
        code = ("REBUILD_TYPE_CONFLICT" if entry.status == "type_conflict" else
                "REBUILD_UNKNOWN_DIGEST" if entry.status == "unknown" else "REBUILD_CONFLICT")
        def retained_by_other(path, item_id):
            if retained_owners is not None:
                return _is_path_retained_by_other(retained_owners, book, path, item_id=item_id)
            return book.is_rebuild_path_retained_by_other(tid, path, item_id=item_id)
        path_retained = retained_by_other(logical, c.item_id)
        # A paired decision must be executable for both paths, even on separate list pages.
        anchor = m.get("anchor")
        peer_id = anchor or f"sidecar:{c.item_id}"
        companion = m if anchor else plan.context.snapshot.item_metadata.get(peer_id, {})
        if not path_retained and (suffix := companion.get("suffix")):
            peer_path = logical.removesuffix(suffix) if anchor else logical + suffix
            path_retained = retained_by_other(peer_path, peer_id)
        if entry.status == "different" or (entry.status in ("identical", "cloud_only")
                                           and (linked or refresh_pending or path_retained)):
            actions = ["keep_local", "keep_cloud"]
            if entry.local or linked or path_retained:
                actions.append("keep_both")
        elif entry.local is not None or entry.status == "type_conflict":
            actions = ["keep_local"]
        else:
            actions = []
        parent_retained = (
            "/" in logical
            and retained_by_other(logical.rpartition("/")[0], c.item_id)
        )
        if parent_retained:
            actions = [a for a in actions if a == "keep_local"]
        elif path_retained:
            actions = [a for a in actions if a != "keep_cloud"]
        reason = ("目标路径已有仅本地保护记录，不能直接覆盖" if path_retained or parent_retained else
                  "关联的文件尚有冲突" if linked else "现有文件与云端内容不一致，未覆盖")
        payload = dict(itemId=c.item_id, relPath=logical, kind=c.kind, size=c.size,
                       cloudSha1=c.sha1, private=root.logical_root != plan.logical_root, allowedActions=actions,
                       linked=linked, status=entry.status, anchor=m.get("anchor"), dependsOn=list(m.get("dependsOn") or ()),
                       albumId=m.get("albumId") or "local", isShared=m.get("isShared", False),
                       revision=m.get("revision"), sourceSha1=m.get("sourceSha1") or c.sha1)
        return logical, code, reason, json.dumps(payload, ensure_ascii=False), (m.get("sourceSha1") or c.sha1 or "")

    def _conflict_record(self, book, plan, root, entry, *, linked=False, refresh_pending=False, retained_owners=None):
        c = entry.cloud
        m = plan.context.snapshot.item_metadata.get(c.item_id, {})
        logical, code, reason, item_json, cloud_sha1 = self._conflict_spec(
            book, plan, root, entry, linked=linked, refresh_pending=refresh_pending,
            retained_owners=retained_owners,
        )
        return {
            "item_id": c.item_id,
            "album_id": m.get("albumId") or "local",
            "is_shared": bool(m.get("isShared", False)),
            "file_name": entry.rel_path.rsplit("/", 1)[-1],
            "rel_path": logical,
            "error_code": code,
            "error_message": reason,
            "item_json": item_json,
            "cloud_sha1": cloud_sha1,
            "refresh_pending": refresh_pending,
        }

    def _defer(self, book, plan, root, entry, *, linked=False, refresh_pending=False):
        rec = self._conflict_record(book, plan, root, entry, linked=linked, refresh_pending=refresh_pending)
        book.record_rebuild_conflict(plan.context.task_id, rec["item_id"],
                                     rec["album_id"], rec["is_shared"],
                                     rec["file_name"], rec["rel_path"], rec["error_code"], rec["error_message"],
                                     rec["item_json"], rec["cloud_sha1"], refresh_pending=refresh_pending)

    @staticmethod
    def _old_local_id(plan, old_rel):
        logical = old_rel if old_rel.startswith("/") else f"{plan.logical_root}/{old_rel}"
        return "local:" + hashlib.sha256(logical.encode()).hexdigest()

    def _reclassify_moved_family(self, book, source, plan, by_id, pending, member_ids):
        snap = plan.context.snapshot
        tid = plan.context.task_id
        present = [mid for mid in sorted(member_ids) if mid in pending and mid in by_id]
        has_family_conflict = any(self._requires_conflict(book, plan, *by_id[mid]) for mid in present)
        payload_getter = getattr(source, "failure_payload", None)
        for mid in present:
            root, e = by_id[mid]
            m = snap.item_metadata.get(mid, {})
            previous = json.loads(pending[mid]["itemJson"])
            old_local_id = self._old_local_id(plan, previous["relPath"])
            album_id = m.get("albumId") or "local"
            is_shared = bool(m.get("isShared", False))
            file_name = e.rel_path.rsplit("/", 1)[-1]
            if e.status == "unknown" and e.local is None:
                payload = payload_getter(e.cloud, m) if callable(payload_getter) else None
                book.reclassify_rebuild_conflict(
                    tid, mid, old_local_id=old_local_id, album_id=album_id, is_shared=is_shared,
                    file_name=file_name, new_rel_path=None,
                    ordinary_error_code="REBUILD_SOURCE_METADATA_INCOMPLETE",
                    ordinary_error_message="云端缺少文件大小或摘要，未下载",
                    ordinary_payload_json=json.dumps(payload, ensure_ascii=False) if payload is not None else None,
                )
            elif has_family_conflict:
                logical, code, reason, item_json, cloud_sha1 = self._conflict_spec(
                    book, plan, root, e, linked=e.status in ("identical", "cloud_only"),
                )
                book.reclassify_rebuild_conflict(
                    tid, mid, old_local_id=old_local_id, album_id=album_id, is_shared=is_shared,
                    file_name=file_name, new_rel_path=logical, error_code=code, error_message=reason,
                    item_json=item_json, cloud_sha1=cloud_sha1,
                )
            else:
                if plan.context.scope.task_type == "drive":
                    node_segs = [s for s in snap.drive_segments if s[1] == mid]
                    if node_segs:
                        book.reserve_drive_path_segments(tid, node_segs)
                payload = payload_getter(e.cloud, m) if callable(payload_getter) else None
                book.reclassify_rebuild_conflict(
                    tid, mid, old_local_id=old_local_id, album_id=album_id, is_shared=is_shared,
                    file_name=file_name, new_rel_path=None,
                    ordinary_payload_json=json.dumps(payload, ensure_ascii=False) if payload is not None else None,
                )

    def _local_only_report(self, book, plan, *, cancel, check_ownership):
        paths = []
        managed = book.rebuild_managed_paths(plan.context.task_id)
        pending_local_only: list[tuple[str, str, str]] = []
        last_flush = time.monotonic()

        def flush_local_only():
            nonlocal last_flush
            if not pending_local_only:
                return
            book.record_rebuild_local_only_batch(plan.context.task_id, pending_local_only)
            pending_local_only.clear()
            last_flush = time.monotonic()

        try:
            for root in plan.roots:
                self._cancelled(cancel)
                check_ownership(root.logical_root)
                local, _, issues = _scan(self._sandbox, root.logical_root, root.host_root,
                                          cancel_event=cancel, excluded_subtree=root.excluded_subtree, skip_history=True)
                if issues:
                    raise RebuildUserError("本地文件清单未能完整读取", code="REBUILD_INCOMPLETE")
                cloud = {e.rel_path for e in root.entries if e.cloud}
                for rel, item in local.items():
                    if item.kind != "file" or rel in cloud or drive_smb_name_key(rel.split("/")[0]) == "_history":
                        continue
                    key = plan.key(root.logical_root, rel)
                    if key in managed:
                        continue
                    logical = root.logical_root + "/" + rel
                    iid = "local:" + hashlib.sha256(logical.encode()).hexdigest()
                    if not pending_local_only:
                        last_flush = time.monotonic()
                    pending_local_only.append((iid, "local", key))
                    paths.append(logical)
                    if (len(pending_local_only) >= self._write_batch_size
                            or (time.monotonic() - last_flush) >= self._write_flush_interval_sec):
                        flush_local_only()
                flush_local_only()
        except BaseException:
            try:
                flush_local_only()
            except Exception:
                logging.getLogger("micloudbackup").warning("rebuild_local_only_flush_failed", exc_info=True)
            raise
        if not paths:
            return ""
        root = plan.roots[0]
        check_ownership(root.logical_root)
        self._sandbox.ensure_pool_ready()
        self._sandbox.ensure_host_dir(root.logical_root + "/_history", validate_new_segments=False)
        folder = _checked_path(self._sandbox, root.host_root, root.logical_root, "_history")
        now = datetime.now()
        for offset in range(1000):
            name = "rebuild-local-only-" + (now + timedelta(seconds=offset)).strftime("%Y%m%d-%H%M%S") + ".txt"
            target = _checked_path(self._sandbox, root.host_root, root.logical_root, "_history/" + name)
            if not target.exists() and not target.is_symlink():
                break
        else:
            raise RebuildError("没有可用的本地文件清单名称")
        fd, temporary = tempfile.mkstemp(prefix=".xmhub-micloud-", suffix=".tmp", dir=folder)
        path = Path(temporary)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                for row in sorted(paths):
                    self._cancelled(cancel)
                    stream.write(row + "\n")
            _apply_owner_mode(path, self._sandbox.data_owner_ids(), is_dir=False)
            check_ownership(root.logical_root)
            _publish_verified_file(path, target, self._sandbox.data_owner_ids(), cancel, overwrite=False)
        finally:
            path.unlink(missing_ok=True)
        return root.logical_root + "/_history/" + name


    def resolve_conflicts(self, task, *, ledger, cancel, check_ownership, progress, stats, actions):
        tid = str(task["id"])
        pending = {row["itemId"]: row for row in ledger.list_rebuild_conflicts(tid)}
        requested = {}
        for row in actions:
            iid, action = row.get("itemId"), row.get("action")
            if iid in requested or iid not in pending or action not in pending[iid]["allowedDecisions"]:
                raise RebuildUserError("冲突或处理方式已变化，请刷新列表", code="REBUILD_CHANGED")
            requested[iid] = action
        if not requested:
            return "succeeded", "没有需要处理的冲突"
        requested = prepare_conflict_actions(pending, requested)
        for iid, action in requested.items():
            info = json.loads(pending[iid]["itemJson"])
            anchor = info.get("anchor")
            if anchor and action != "keep_local" and ledger.has_failed_item(
                tid, anchor, "REBUILD_SOURCE_METADATA_INCOMPLETE"
            ):
                raise RebuildUserError("主文件尚缺少云端摘要，请先重试失败项后再处理伴随文件冲突", code="REBUILD_CHANGED")
        # Related decisions must become durable together: a stopped run
        # between a copied primary and its companion must not strand the latter
        # at the old name. Independent conflict families still commit as soon
        # as their output is verified.
        groups = {iid: {iid} for iid in requested}
        for iid in requested:
            info = json.loads(pending[iid]["itemJson"])
            related = [info.get("anchor"), *info.get("dependsOn", ())]
            for other in related:
                if other in groups:
                    group = groups[iid] | groups[other]
                    for member in group:
                        groups[member] = group
        buffered = {}
        committed = set()
        def remember_resolution(iid, action, **kw):
            buffered[iid] = dict(item_id=iid, action=action, **kw)
            group = groups[iid]
            if group <= buffered.keys():
                self._cancelled(cancel)
                ledger.resolve_rebuild_conflicts(tid, [buffered[member] for member in sorted(group)])
                committed.update(group)
                for member in group:
                    del buffered[member]

        resolving = _file_progress(progress, "resolve_conflicts", len(requested), stats)
        # Local-only decisions have no need for a cloud re-list or another SHA-1.
        if all(a == "keep_local" for a in requested.values()):
            scope = rebuild_scope(task)
            for iid in requested:
                self._cancelled(cancel)
                check_ownership(scope.target_dir)
                if scope.private_dir:
                    check_ownership(scope.private_dir)
                resolving(pending[iid]["fileName"])
                remember_resolution(iid, "keep_local")
                stats["skipped"] += 1
            resolving()
            return "succeeded", f"冲突处理完成：已处理 {len(committed)} 项"
        book, source, plan = self._read(task, cancel, check_ownership, book=ledger, progress=progress,
                                        only_ids=set(requested))
        try:
            if not plan.complete:
                raise RebuildUserError("云端或本地清单不完整，未处理冲突", code="REBUILD_INCOMPLETE")
            snap = plan.context.snapshot
            by_id = {e.cloud.item_id: (root, e) for root in plan.roots for e in root.entries if e.cloud and e.cloud.item_id}
            segments = set(snap.drive_segments)
            relink = set()
            revision_changed = False
            path_changed = False
            moved_groups = set()
            for iid, action in requested.items():
                if action == "keep_local":
                    continue
                if iid not in by_id:
                    raise RebuildUserError("云端文件已不存在，请更改冲突处理方式", code="REBUILD_CHANGED")
                root, e = by_id[iid]
                previous = json.loads(pending[iid]["itemJson"])
                m = snap.item_metadata.get(iid, {})
                same_bytes = previous["size"] == e.cloud.size and previous["cloudSha1"] == e.cloud.sha1
                deps = list(m.get("dependsOn") or ())
                # An attachment can have been resolved in this batch or in a previous one.
                prior_links = any((book.get_rebuild_decision(tid, dep) or {}).get("action")
                                  in ("keep_both", "keep_local") for dep in deps)
                if prior_links or any(requested.get(dep) in ("keep_both", "keep_local") for dep in deps):
                    relink.add(iid)
                linked_render = (
                    iid.startswith("note_md:") and deps and previous.get("dependsOn") == deps
                    and valid_sha1(previous.get("revision")) and previous["revision"] == m.get("revision")
                    and valid_sha1(previous.get("sourceSha1"))
                    and prior_links
                )
                if (previous["kind"] != e.cloud.kind
                        or previous["albumId"] != m.get("albumId", "local")
                        or previous["isShared"] != m.get("isShared", False)):
                    raise RebuildUserError("云端冲突文件已变化，请重新核对", code="REBUILD_CHANGED")
                current_logical = plan.key(root.logical_root, e.rel_path)
                if previous["relPath"] != current_logical:
                    if (previous["relPath"].startswith("/") != current_logical.startswith("/")
                            or previous.get("anchor") != m.get("anchor")
                            or previous.get("dependsOn", []) != deps):
                        raise RebuildUserError("云端冲突文件已变化，请重新核对", code="REBUILD_CHANGED")
                    moved_groups.add(frozenset(groups[iid]))
                    path_changed = True
                    continue
                if not same_bytes and not linked_render:
                    # The existing decision was for an older version of the
                    # same item. Refresh the displayed evidence, but require
                    # confirmation again before touching any files.
                    if previous.get("anchor") != m.get("anchor") or previous.get("dependsOn", []) != deps:
                        raise RebuildUserError("云端关联文件已变化，请重新核对", code="REBUILD_CHANGED")
                    self._defer(book, plan, root, e, linked=bool(previous.get("linked")), refresh_pending=True)
                    revision_changed = True
                    continue
                if linked_render:
                    # The staged stream contains the current attachment links,
                    # but the ledger's cloud digest must still refer to the
                    # original canonical export rather than its local copy name.
                    m["sourceSha1"] = previous["sourceSha1"]
                linked_copy = m.get("anchor") and requested.get(m["anchor"]) == "keep_both"
                if e.status in ("unknown", "type_conflict") or (
                    action == "keep_both" and e.local is None and not linked_copy
                    and previous.get("status") != "cloud_only" and "keep_cloud" in pending[iid]["allowedDecisions"]
                ):
                    raise RebuildUserError("本地冲突文件已变化，请重新核对", code="REBUILD_CHANGED")
                if (action == "keep_cloud" and book.is_rebuild_path_retained_by_other(tid, current_logical, item_id=iid)) or (
                    action == "keep_both" and "/" in current_logical
                    and book.is_rebuild_path_retained_by_other(tid, current_logical.rpartition("/")[0], item_id=iid)
                ):
                    self._defer(book, plan, root, e, linked=bool(previous.get("linked")), refresh_pending=True)
                    raise RebuildUserError("目标路径已有仅本地保护记录，不能覆盖为云端版本，请刷新失败列表后选择其他方式", code="REBUILD_CHANGED")
                if any(dep in pending and dep not in requested for dep in m.get("dependsOn", ())):
                    raise RebuildUserError("请先处理关联的附件冲突", code="REBUILD_CHANGED")
            if path_changed:
                handled_moved = set()
                for group in sorted(moved_groups, key=lambda g: tuple(sorted(g))):
                    if not (group & handled_moved):
                        self._reclassify_moved_family(book, source, plan, by_id, pending, group)
                        handled_moved.update(group)
                raise RebuildUserError("云端冲突路径已变化，已更新为最新路径，请刷新失败列表后重新核对", code="REBUILD_CHANGED")
            if revision_changed:
                raise RebuildUserError("云端冲突版本已更新，请刷新失败列表后重新选择", code="REBUILD_CHANGED")
            omit = {iid for iid, action in requested.items() if action == "keep_local"}
            for iid in omit:
                self._cancelled(cancel)
                check_ownership(by_id[iid][0].logical_root if iid in by_id else plan.logical_root)
                resolving(pending[iid]["fileName"])
                remember_resolution(iid, "keep_local")
                stats["skipped"] += 1
            for root in plan.roots:
                selected = {iid for iid in requested if iid in by_id and by_id[iid][0] == root}
                writes = {iid for iid in selected if requested[iid] != "keep_local"}
                if not writes:
                    continue
                # A matching canonical export is not a substitute for an explicitly
                # requested copy, or for Markdown rendered with the final attachment paths.
                entries = tuple(replace(e, status="different") if e.cloud and e.cloud.item_id in writes
                                and ((e.status in ("identical", "cloud_only") and requested[e.cloud.item_id] == "keep_both")
                                     or (e.status == "identical" and e.cloud.item_id in relink))
                                else e for e in root.entries)
                active_root = replace(root, entries=entries)
                decisions = {e.rel_path: requested[e.cloud.item_id] for e in entries if e.cloud
                             and e.cloud.item_id in writes and e.status == "different"}
                def record(v, row, logical):
                    action = requested[v.item_id]
                    remember_resolution(v.item_id, action, actual_path=logical,
                                        cloud_sha1=(snap.item_metadata[v.item_id].get("sourceSha1") or v.cloud_sha1),
                                        disk_sha1=v.disk_sha1, synced_row=row)
                self._execute_root(source, task, plan, active_root, book=book, cancel=cancel,
                                   check_ownership=check_ownership, progress=resolving, stats=stats,
                                   decisions=decisions, selected_ids=writes, segments=segments, on_verified=record,
                                   omit_ids=omit)
            if committed != set(requested):
                raise RebuildUserError("关联冲突处理未完成，请重试", code="REBUILD_INCOMPLETE")
            resolving()
            return "succeeded", f"冲突处理完成：已处理 {len(committed)} 项"
        finally:
            _close(source)

    def reclassify_incomplete_items(self, task, *, ledger, item_ids, cancel, check_ownership, progress, stats):
        """Recheck recovered metadata and finish companion writes without downloading verified media again."""
        targets = {str(iid) for iid in item_ids if str(iid)}
        if not targets:
            return set()
        tid = str(task["id"])
        only_ids = targets | {f"sidecar:{iid}" for iid in targets}
        book, source, plan = self._read(task, cancel, check_ownership, book=ledger, progress=progress, only_ids=only_ids)
        try:
            if not plan.complete:
                raise RebuildUserError("云端或本地清单不完整，未完成重试核对", code="REBUILD_INCOMPLETE")
            snap = plan.context.snapshot
            by_id = {e.cloud.item_id: (root, e) for root in plan.roots for e in root.entries if e.cloud and e.cloud.item_id}
            segments = set(snap.drive_segments)
            has_bind_paths = callable(getattr(source, "bind_paths", None))
            synced_paths_by_root = None
            retrying = _file_progress(progress, "downloading", len(targets), stats)
            handled = set()
            for iid in sorted(targets):
                self._cancelled(cancel)
                if iid not in by_id:
                    book.remove_failed_item(tid, iid)
                    stats["skipped"] += 1
                    handled.add(iid)
                    continue
                root, e = by_id[iid]
                if e.status == "unknown" and e.local is None:
                    stats["failed"] += 1
                    handled.add(iid)
                    continue
                comp_id = f"sidecar:{iid}"
                comp_pair = by_id.get(comp_id)
                comp_e = comp_pair[1] if comp_pair and comp_pair[0] == root else None
                comp_choice = book.get_rebuild_decision(tid, comp_id) if comp_e else None
                primary_conflicts = self._requires_conflict(book, plan, root, e)
                comp_conflicts = bool(
                    comp_e and (
                        (comp_choice and comp_choice["action"] == "pending_conflict")
                        or (not comp_choice and self._requires_conflict(book, plan, root, comp_e))
                    )
                )
                if primary_conflicts or comp_conflicts:
                    self._defer(book, plan, root, e, linked=not primary_conflicts)
                    if comp_e and (not comp_choice or comp_choice["action"] == "pending_conflict"):
                        comp_logical = plan.key(root.logical_root, comp_e.rel_path)
                        if comp_choice and comp_choice["relPath"] != comp_logical:
                            m = snap.item_metadata.get(comp_id, {})
                            _, code, reason, item_json, cloud_sha1 = self._conflict_spec(
                                book, plan, root, comp_e, linked=comp_e.status in ("identical", "cloud_only"),
                            )
                            book.reclassify_rebuild_conflict(
                                tid, comp_id,
                                old_local_id=self._old_local_id(plan, comp_choice["relPath"]),
                                album_id=m.get("albumId") or "local",
                                is_shared=bool(m.get("isShared", False)),
                                file_name=comp_e.rel_path.rsplit("/", 1)[-1],
                                new_rel_path=comp_logical,
                                error_code=code, error_message=reason,
                                item_json=item_json, cloud_sha1=cloud_sha1,
                            )
                        else:
                            self._defer(
                                book, plan, root, comp_e,
                                linked=comp_e.status in ("identical", "cloud_only"),
                                refresh_pending=bool(comp_choice),
                            )
                    if synced_paths_by_root is not None:
                        synced_paths_by_root[root.logical_root].pop(iid, None)
                        if comp_e:
                            synced_paths_by_root[root.logical_root].pop(comp_id, None)
                    stats["failed"] += 1
                    handled.add(iid)
                    continue
                sel = {iid}
                side_path = ""
                if comp_e and not (comp_choice and comp_choice["action"] == "keep_local"):
                    sel.add(comp_id)
                    side_path = comp_e.rel_path
                def report(path, *, advance=True):
                    retrying(path, advance=advance and (not side_path or path == side_path))
                root_synced_paths = None
                if has_bind_paths:
                    if synced_paths_by_root is None:
                        synced_paths_by_root = self._synced_paths_by_root(book, tid, plan)
                    root_synced_paths = synced_paths_by_root[root.logical_root]
                self._execute_root(
                    source, task, plan, root, book=book, cancel=cancel,
                    check_ownership=check_ownership, progress=report, stats=stats,
                    selected_ids=sel, segments=segments,
                    retry_sidecar=side_path.rsplit("/", 1)[-1],
                    synced_paths=root_synced_paths,
                )
                if plan.context.scope.task_type == "drive":
                    node_segs = [s for s in segments if s[1] == iid]
                    if node_segs:
                        book.reserve_drive_path_segments(tid, node_segs)
                handled.add(iid)
            retrying()
            return handled
        finally:
            _close(source)
