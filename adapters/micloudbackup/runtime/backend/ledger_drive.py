"""Drive node index, path segment allocation, and structured SMS cache queries for AccountLedger."""

from __future__ import annotations

import collections
import json
import sqlite3
import time
from collections.abc import Collection, Iterable
from typing import Any

from ledger_schema import DRIVE_LOCAL_RECONCILE_KEY
from paths import drive_smb_name_key


class _LedgerDriveMixin:
    """Mixin providing drive tree, path reservation, and structured SMS cache ledger methods."""

    def _mark_drive_local_reconcile_locked(self, task_id: str) -> str:
        row = self._conn.execute(
            "SELECT sync_tag FROM task_cursors WHERE task_id = ? AND album_id = ?",
            (task_id, DRIVE_LOCAL_RECONCILE_KEY),
        ).fetchone()
        cur_val = int(row["sync_tag"]) if (row and str(row["sync_tag"]).isdigit()) else 0
        next_val = str(cur_val + 1)
        self._set_cursor_locked(task_id, DRIVE_LOCAL_RECONCILE_KEY, next_val)
        return next_val

    def get_drive_local_reconcile_token(self, task_id: str) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT sync_tag FROM task_cursors WHERE task_id = ? AND album_id = ?",
                (task_id, DRIVE_LOCAL_RECONCILE_KEY),
            ).fetchone()
            val = str(row["sync_tag"]) if row else ""
            return "" if val in ("", "0") else val

    def consume_drive_local_reconcile(self, task_id: str, token: str) -> None:
        if not token:
            return
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM task_cursors WHERE task_id = ? AND album_id = ? AND sync_tag = ?",
                (task_id, DRIVE_LOCAL_RECONCILE_KEY, str(token)),
            )

    def _drive_node_row_to_dict(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(r["node_id"]),
            "parentId": str(r["parent_id"]),
            "type": str(r["node_type"]),
            "name": str(r["name"]),
            "status": str(r["status"] or "normal"),
            "privacyStatus": str(r["privacy_status"] or "NORMAL"),
            "size": int(r["size_bytes"] or 0),
            "sha1": str(r["sha1"] or ""),
            "createTimeMs": int(r["create_time_ms"] or 0),
            "modifyTimeMs": int(r["modify_time_ms"] or 0),
            "revision": str(r["revision"] or ""),
            "updatedAt": int(r["updated_at"] or 0),
        }

    def _prepare_drive_node_rows(self, task_id: str, nodes: Iterable[dict[str, Any]]) -> list[tuple[Any, ...]]:
        rows_to_write: list[tuple[Any, ...]] = []
        now = int(time.time())
        for n in nodes:
            if not isinstance(n, dict):
                continue
            nid = str(n.get("id") or "").strip()
            if not nid:
                continue
            raw_parent = n.get("parentId")
            parent_id = str(raw_parent if raw_parent is not None else "0").strip() or "0"
            rows_to_write.append(
                (
                    task_id,
                    nid,
                    parent_id,
                    str(n.get("type") or "file").lower(),
                    str(n.get("name") or ""),
                    str(n.get("status") or "normal").lower(),
                    str(n.get("privacyStatus") or "NORMAL").upper(),
                    max(0, int(n.get("size") or 0)),
                    str(n.get("sha1") or "").lower(),
                    max(0, int(n.get("createTimeMs") or 0)),
                    max(0, int(n.get("modifyTimeMs") or 0)),
                    str(n.get("revision") or ""),
                    now,
                )
            )
        return rows_to_write

    def upsert_drive_nodes(self, task_id: str, nodes: Iterable[dict[str, Any]]) -> int:
        rows_to_write = self._prepare_drive_node_rows(task_id, nodes)
        if not rows_to_write:
            return 0
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO drive_nodes (
                    task_id, node_id, parent_id, node_type, name, status, privacy_status,
                    size_bytes, sha1, create_time_ms, modify_time_ms, revision, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id, node_id) DO UPDATE SET
                    parent_id = excluded.parent_id,
                    node_type = excluded.node_type,
                    name = excluded.name,
                    status = excluded.status,
                    privacy_status = excluded.privacy_status,
                    size_bytes = excluded.size_bytes,
                    sha1 = excluded.sha1,
                    create_time_ms = excluded.create_time_ms,
                    modify_time_ms = excluded.modify_time_ms,
                    revision = excluded.revision,
                    updated_at = excluded.updated_at
                """,
                rows_to_write,
            )
            self._conn.commit()
        return len(rows_to_write)

    def replace_drive_nodes(self, task_id: str, nodes: Iterable[dict[str, Any]]) -> int:
        rows_to_write = self._prepare_drive_node_rows(task_id, nodes)
        with self._lock, self._conn:
            self._replace_drive_nodes_locked(task_id, rows_to_write)
        return len(rows_to_write)

    def _replace_drive_nodes_locked(self, task_id: str, rows_to_write: list[tuple[Any, ...]]) -> None:
        self._conn.execute("DELETE FROM drive_nodes WHERE task_id = ?", (task_id,))
        if rows_to_write:
            self._conn.executemany(
                """
                INSERT INTO drive_nodes (
                    task_id, node_id, parent_id, node_type, name, status, privacy_status,
                    size_bytes, sha1, create_time_ms, modify_time_ms, revision, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id, node_id) DO UPDATE SET
                    parent_id = excluded.parent_id,
                    node_type = excluded.node_type,
                    name = excluded.name,
                    status = excluded.status,
                    privacy_status = excluded.privacy_status,
                    size_bytes = excluded.size_bytes,
                    sha1 = excluded.sha1,
                    create_time_ms = excluded.create_time_ms,
                    modify_time_ms = excluded.modify_time_ms,
                    revision = excluded.revision,
                    updated_at = excluded.updated_at
                """,
                rows_to_write,
            )

    def list_drive_nodes(self, task_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM drive_nodes WHERE task_id = ? ORDER BY node_type DESC, node_id ASC",
                (task_id,),
            ).fetchall()
        return [self._drive_node_row_to_dict(r) for r in rows]

    def get_drive_node(self, task_id: str, node_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM drive_nodes WHERE task_id = ? AND node_id = ?",
                (task_id, str(node_id)),
            ).fetchone()
        return self._drive_node_row_to_dict(row) if row is not None else None

    def get_drive_nodes_by_ids(self, task_id: str, node_ids: Iterable[str]) -> list[dict[str, Any]]:
        ids = sorted({str(nid or "").strip() for nid in node_ids if str(nid or "").strip()})
        if not ids:
            return []
        out: list[dict[str, Any]] = []
        with self._lock:
            for i in range(0, len(ids), 500):
                chunk = ids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT * FROM drive_nodes WHERE task_id = ? AND node_id IN ({placeholders})",
                    [task_id, *chunk],
                ).fetchall()
                out.extend(self._drive_node_row_to_dict(r) for r in rows)
        return out

    def list_drive_node_descendants(self, task_id: str, folder_ids: Iterable[str]) -> list[dict[str, Any]]:
        frontier = sorted({str(fid or "").strip() for fid in folder_ids if str(fid or "").strip()})
        if not frontier:
            return []
        visited_folders: set[str] = set(frontier)
        seen_nodes: set[str] = set()
        out: list[dict[str, Any]] = []
        with self._lock:
            while frontier:
                next_frontier: list[str] = []
                for i in range(0, len(frontier), 500):
                    chunk = frontier[i : i + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = self._conn.execute(
                        f"SELECT * FROM drive_nodes WHERE task_id = ? AND parent_id IN ({placeholders})",
                        [task_id, *chunk],
                    ).fetchall()
                    for r in rows:
                        node = self._drive_node_row_to_dict(r)
                        nid = node["id"]
                        if nid in seen_nodes:
                            continue
                        seen_nodes.add(nid)
                        out.append(node)
                        if node.get("type") == "folder" and nid not in visited_folders:
                            visited_folders.add(nid)
                            next_frontier.append(nid)
                frontier = next_frontier
        return out

    def has_drive_path_segments(self, task_id: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM drive_path_segments WHERE task_id = ? LIMIT 1",
                (task_id,),
            ).fetchone() is not None

    def _drive_path_segments_locked(
        self, task_id: str, parent_ids: Collection[str] | None = None
    ) -> list[tuple[str, str, str, str]]:
        if parent_ids is None:
            rows = self._conn.execute(
                "SELECT parent_id, node_id, base_key, segment FROM drive_path_segments WHERE task_id = ? "
                "ORDER BY parent_id, node_id, base_key",
                (task_id,),
            ).fetchall()
        else:
            pids = sorted({str(pid) for pid in parent_ids})
            if not pids:
                return []
            rows = []
            for i in range(0, len(pids), 500):
                chunk = pids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows.extend(
                    self._conn.execute(
                        f"SELECT parent_id, node_id, base_key, segment FROM drive_path_segments "
                        f"WHERE task_id = ? AND parent_id IN ({placeholders}) "
                        f"ORDER BY parent_id, node_id, base_key",
                        [task_id, *chunk],
                    ).fetchall()
                )
        occupied = {}
        result = []
        for row in rows:
            parent, nid, base, segment = tuple(row)
            slot = (parent, drive_smb_name_key(segment))
            if slot in occupied and occupied[slot] != nid:
                # Return only the deterministic winner. Keep the invalid
                # assignment on disk until a replacement is written atomically.
                continue
            occupied[slot] = nid
            result.append((parent, nid, base, segment))
        return result

    def list_drive_path_segments(
        self, task_id: str, *, parent_ids: Collection[str] | None = None
    ) -> list[tuple[str, str, str, str]]:
        with self._lock:
            return self._drive_path_segments_locked(task_id, parent_ids=parent_ids)

    def reserve_drive_path_segments(
        self,
        task_id: str,
        rows: Iterable[tuple[str, str, str, str]],
        *,
        mark_local_reconcile: bool = False,
    ) -> None:
        row_list = list(rows)
        if not row_list and not mark_local_reconcile:
            return
        with self._lock, self._conn:
            if row_list:
                self._reserve_drive_path_segments_locked(task_id, row_list)
            if mark_local_reconcile:
                self._mark_drive_local_reconcile_locked(task_id)

    def _reserve_drive_path_segments_locked(self, task_id: str, rows: Iterable[tuple[str, str, str, str]]) -> None:
        row_list = list(rows)
        if not row_list:
            return
        affected_parents = {parent for parent, _, _, _ in row_list}
        existing = self._drive_path_segments_locked(task_id, parent_ids=affected_parents)
        occupied = {(parent, drive_smb_name_key(segment)): nid for parent, nid, _, segment in existing}
        valid_keys = {(parent, nid, base) for parent, nid, base, _ in existing}
        for parent, nid, base, segment in row_list:
            slot = (parent, drive_smb_name_key(segment))
            if slot in occupied and occupied[slot] != nid:
                raise ValueError("conflicting Drive sibling name reservation")
            key = (parent, nid, base)
            if key in valid_keys:
                continue
            # Only invalid/missing keys can be replaced. A conflicting
            # row's removal and fresh assignment share one transaction.
            self._conn.execute(
                "INSERT OR REPLACE INTO drive_path_segments "
                "(task_id, parent_id, node_id, base_key, segment) VALUES (?, ?, ?, ?, ?)",
                (task_id, parent, nid, base, segment),
            )
            valid_keys.add(key)
            occupied[slot] = nid

    def get_sms_thread_cache_meta(self, task_id: str) -> dict[str, tuple[str, bool, bool]]:
        """Return `{thread_id: (fingerprint, published, has_messages)}` without loading blobs."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT thread_id, fingerprint, published, LENGTH(messages_json) > 0 AS has_msgs "
                "FROM sms_thread_cache WHERE task_id = ?",
                (task_id,),
            ).fetchall()
        return {
            str(r["thread_id"]): (str(r["fingerprint"]), bool(r["published"]), bool(r["has_msgs"]))
            for r in rows
        }

    def save_sms_thread_checkpoints(
        self,
        task_id: str,
        rows: Iterable[tuple[str, str, list[dict[str, Any]]]],
    ) -> None:
        now_ts = int(time.time())
        payload = [
            (task_id, str(tid), str(fp), json.dumps(msgs, ensure_ascii=False, separators=(",", ":")), now_ts)
            for tid, fp, msgs in rows
            if tid and fp
        ]
        if not payload:
            return
        with self._lock, self._conn:
            self._conn.executemany(
                """
                INSERT INTO sms_thread_cache (task_id, thread_id, fingerprint, messages_json, published, updated_at)
                VALUES (?, ?, ?, ?, 0, ?)
                ON CONFLICT(task_id, thread_id) DO UPDATE SET
                    fingerprint = excluded.fingerprint,
                    messages_json = excluded.messages_json,
                    published = 0,
                    updated_at = excluded.updated_at
                """,
                payload,
            )

    def load_sms_thread_checkpoint_messages(
        self,
        task_id: str,
        thread_ids: Iterable[str],
    ) -> list[dict[str, Any]]:
        ids = list(dict.fromkeys(str(tid) for tid in thread_ids if tid))
        if not ids:
            return []
        out: list[dict[str, Any]] = []
        with self._lock:
            for off in range(0, len(ids), 400):
                chunk = ids[off : off + 400]
                placeholders = ",".join("?" * len(chunk))
                rows = self._conn.execute(
                    f"SELECT messages_json FROM sms_thread_cache "
                    f"WHERE task_id = ? AND thread_id IN ({placeholders}) AND published = 0 AND LENGTH(messages_json) > 0",
                    [task_id, *chunk],
                ).fetchall()
                if len(rows) != len(chunk):
                    raise ValueError("SMS checkpoint missing")
                for r in rows:
                    parsed = json.loads(str(r["messages_json"]))
                    if not isinstance(parsed, list) or any(not isinstance(m, dict) for m in parsed):
                        raise ValueError("SMS checkpoint invalid")
                    out.extend(parsed)
        return out

    def mark_sms_threads_published(self, task_id: str, thread_fps: dict[str, str]) -> None:
        """Persist published fingerprints, wipe cached message blobs, and prune deleted threads."""
        now_ts = int(time.time())
        with self._lock, self._conn:
            existing_rows = self._conn.execute(
                "SELECT thread_id FROM sms_thread_cache WHERE task_id = ?",
                (task_id,),
            ).fetchall()
            to_delete = [str(r["thread_id"]) for r in existing_rows if str(r["thread_id"]) not in thread_fps]
            if to_delete:
                for off in range(0, len(to_delete), 400):
                    chunk = to_delete[off : off + 400]
                    placeholders = ",".join("?" * len(chunk))
                    self._conn.execute(
                        f"DELETE FROM sms_thread_cache WHERE task_id = ? AND thread_id IN ({placeholders})",
                        [task_id, *chunk],
                    )
            if thread_fps:
                self._conn.executemany(
                    """
                    INSERT INTO sms_thread_cache (task_id, thread_id, fingerprint, messages_json, published, updated_at)
                    VALUES (?, ?, ?, '', 1, ?)
                    ON CONFLICT(task_id, thread_id) DO UPDATE SET
                        fingerprint = excluded.fingerprint,
                        messages_json = '',
                        published = 1,
                        updated_at = excluded.updated_at
                    """,
                    [(task_id, str(tid), str(fp), now_ts) for tid, fp in thread_fps.items() if tid and fp],
                )

    def clear_sms_thread_cache(self, task_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM sms_thread_cache WHERE task_id = ?", (task_id,))
            self._conn.commit()

    def delete_drive_nodes(self, task_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM drive_nodes WHERE task_id = ?", (task_id,))
            self._conn.commit()
