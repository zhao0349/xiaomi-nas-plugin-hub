"""Read-only full Drive inventory and verified streams for production task rebuilds."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from drive import (
    DRIVE_ROOT_FOLDER_ID, DRIVE_SYNC_CURSOR_KEY, MAX_DRIVE_TREE_DEPTH, _apply_mtime, _is_normal_active_node,
    allocate_drive_path_segments, download_drive_file, drive_parent_id,
    resolve_drive_tree_rel_path, sync_drive_records_ex,
)
from rebuild import DirectStageSource, RebuildError
from rebuild_provider import snapshot_from_allocated_rows


def _hidden_ancestor(node, nodes):
    """An explicit withdrawal/deletion is safe to skip; an incomplete tree is not."""
    parent = drive_parent_id(node)
    for _ in range(MAX_DRIVE_TREE_DEPTH):
        folder = nodes.get(parent)
        if parent == DRIVE_ROOT_FOLDER_ID or not folder:
            break
        if not _is_normal_active_node(folder):
            return True
        parent = drive_parent_id(folder)
    return False


def build_source(service, task, *, drive_segments, evidence, cancel, progress=None):
    client = service._get_client(task["accountId"])
    # Never reuse the live task cursor here: deltas cannot identify local-only paths.
    nodes, cursor, truncated = sync_drive_records_ex(
        client, sync_token="", cancel_event=cancel, require_full_metadata=True,
        on_page=(lambda pages, count: progress(phase="scanning", scannedPages=pages,
                                                processed=count, totalItems=None, percent=None)) if progress else None,
    )
    old = list(drive_segments)
    legacy = [
        {"itemId": e.item_id, "relPath": e.rel_path} if not isinstance(e, dict) else e
        for e in evidence
    ] if not old else []
    segments, new = allocate_drive_path_segments(nodes, old, legacy)
    node_map = {n["id"]: n for n in nodes}
    folder_map = {nid: n for nid, n in node_map.items() if n["type"] == "folder"}
    selected = task.get("driveScope", "all") == "selected"
    top_ids = set(task.get("selectedDriveFolderIds") or ())
    include_root = bool(task.get("includeDriveRootFiles", not selected))
    rows = []
    for node in nodes:
        if cancel is not None and cancel.is_set():
            raise RebuildError("云盘扫描已取消", code="REBUILD_CANCELLED")
        if not _is_normal_active_node(node):
            continue
        path, top = resolve_drive_tree_rel_path(node, folder_map, segments, include_folders=True)
        if path is None:
            if not _hidden_ancestor(node, node_map):
                truncated = True
            continue
        if selected and ((top and top not in top_ids) or (not top and not include_root)):
            continue
        row = {"itemId": node["id"], "relPath": "/".join(path)}
        if node["type"] == "folder":
            row["kind"] = "directory"
        else:
            row.update(size=node["size"], sha1=node["sha1"] or None,
                       parentId=drive_parent_id(node), albumId=top or DRIVE_ROOT_FOLDER_ID,
                       mediaType="file", dateTakenMs=node["modifyTimeMs"])
        rows.append(row)
    snapshot = snapshot_from_allocated_rows(rows, complete=not truncated, drive_segments=(*old, *new),
                                            drive_nodes=nodes, drive_cursor=(DRIVE_SYNC_CURSOR_KEY, cursor) if cursor else None)
    return _DriveSource(service, task, client, snapshot)


class _DriveSource:
    def __init__(self, service, task, client, snapshot):
        self.service, self.task, self.client, self.snapshot = service, task, client, snapshot
        self.nodes = {node["id"]: node for node in snapshot.drive_nodes}

    def failure_payload(self, entry, metadata):
        return dict(self.nodes[entry.item_id], _relSegs=entry.rel_path.split("/"), _topFolderId=metadata["albumId"])

    def stage_download(self, entry, *, metadata, cancel):
        return DirectStageSource(lambda staged_path: self._download_to_staging(entry, staged_path, metadata, cancel))

    def _download_to_staging(self, entry, staged_path: Path, metadata, cancel) -> tuple[int, str] | None:
        sandbox = self.service.sandbox
        if entry.kind != "file" or type(entry.size) is not int or entry.size < 0 or not entry.sha1:
            raise RebuildError("云端缺少有效的大小或摘要，不能下载并确认此条目")
        result = download_drive_file(
            self.client, file_id=entry.item_id, expected_sha1=entry.sha1 or "",
            expected_size=entry.size, modify_time_ms=metadata["dateTakenMs"],
            micloud_keys=self.service._micloud_key_map(self.task["accountId"]),
            sandbox=sandbox, dest_dir=staged_path.parent, final_filename=staged_path.name,
            force_target_path=staged_path, repair_mode="overwrite", resume_enabled=False,
            speed_limit_kbps=int(self.task.get("speedLimitKBps") or 0), cancel_event=cancel,
        )
        if isinstance(result, dict):
            if result.get("status") != "downloaded" or ("path" in result and Path(result["path"]) != staged_path):
                raise RebuildError("staged drive download did not write expected target")
            return int(result["fileSize"]), str(result["sha1"]).lower()
        return None

    @contextmanager
    def fetch(self, entry, *, metadata, cancel):
        # Keep all uncommitted source bytes outside the user-visible backup root
        # on the same data pool. Use the ordinary downloader/key provider without
        # allowing its duplicate handling to claim a user's existing path.
        sandbox = self.service.sandbox
        if entry.kind != "file" or type(entry.size) is not int or entry.size < 0 or not entry.sha1:
            raise RebuildError("云端缺少有效的大小或摘要，不能下载并确认此条目")
        stage = sandbox.ensure_pool_staging_dir("micloudbackup/rebuild")
        with TemporaryDirectory(prefix="drive-", dir=stage) as scratch:
            dest = Path(scratch) / "payload"
            download_drive_file(
                self.client, file_id=entry.item_id, expected_sha1=entry.sha1 or "",
                expected_size=entry.size, modify_time_ms=metadata["dateTakenMs"],
                micloud_keys=self.service._micloud_key_map(self.task["accountId"]),
                sandbox=sandbox, dest_dir=dest.parent, final_filename=dest.name, resume_enabled=False,
                speed_limit_kbps=int(self.task.get("speedLimitKBps") or 0), cancel_event=cancel,
            )
            with dest.open("rb") as fp:
                yield fp

    @staticmethod
    def prepare(entry, path, *, metadata, cancel) -> bool:
        _apply_mtime(path, metadata["dateTakenMs"])
        return False
