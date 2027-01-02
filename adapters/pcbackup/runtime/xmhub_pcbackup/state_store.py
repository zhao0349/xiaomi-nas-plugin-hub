"""Persistent state loading, tombstone normalization, public views, and stale command reconciliation."""

from __future__ import annotations

import copy
import errno
import logging
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hub.security import (
    SecurityBoundaryError,
)

from .constants import (
    DEVICE_ONLINE_WINDOW_SEC,
    MAX_AUTHORIZED_SOURCES,
    MAX_PAIRINGS,
    PCBACKUP_PROTOCOL_VERSION,
    SAFE_STATE_ID_RE,
    SCHEDULE_LABELS,
    SHA256_HEX_RE,
    _pcb_log,
    _safe_int,
    format_bytes_human,
    format_retention_label,
    normalize_retention_policy,
)

if TYPE_CHECKING:
    from .backend import PcBackupBackend


class StateStore:
    """Persistent state loading, tombstone normalization, public views, and stale command reconciliation."""

    def __init__(self, backend: PcBackupBackend) -> None:
        self._b = backend

    def _load_state(self) -> dict[str, Any]:
        loaded = self._b._read_bounded_json(self._b.state_file, default=None)
        jobs_out: list[dict[str, Any]] = []

        if isinstance(loaded, dict) and isinstance(loaded.get("jobs"), list):
            for raw_job in loaded["jobs"]:
                if not isinstance(raw_job, dict) or not SAFE_STATE_ID_RE.fullmatch(str(raw_job.get("id") or "")):
                    continue
                job_copy = dict(raw_job)
                jid = str(job_copy["id"])
                manifest, base_sha = self._b._read_manifest_snapshot_with_hash(jid)
                self._b._manifest_base_hash[jid] = base_sha
                delta_entries, delta_bytes = self._b._replay_manifest_delta(
                    jid, manifest, cur_base_sha=base_sha
                )
                self._b._manifests[jid] = manifest
                if delta_entries > 0 or delta_bytes > 0:
                    self._b._manifest_delta_entries[jid] = delta_entries
                    self._b._manifest_delta_bytes[jid] = delta_bytes
                disk_tombs = self._b._read_bounded_json(self._b._tombstones_file(jid), default={})
                self._b._tombstones[jid] = self._b._normalize_tombstones_doc(disk_tombs)
                disk_vers = self._b._read_bounded_json(self._b._versions_file(jid), default={})
                norm_vers = self._b._normalize_versions_doc(disk_vers)
                self._b._versions[jid] = norm_vers
                job_copy["retentionPolicy"] = normalize_retention_policy(job_copy.get("retentionPolicy"))
                ver_bytes, ver_count = self._b._compute_versions_totals(norm_vers)
                job_copy["versionArchiveBytes"] = ver_bytes
                job_copy["versionArchiveCount"] = ver_count
                jobs_out.append(job_copy)

        # Load active split sessions from `sessions/`
        jobs_by_id = {str(j["id"]): j for j in jobs_out}
        orphan_staging_targets: dict[str, str] = {}
        for plan_path in sorted(self._b.sessions_dir.glob("*-plan.json")):
            sid = plan_path.name[: -len("-plan.json")]
            if not SAFE_STATE_ID_RE.fullmatch(sid):
                continue
            plan_doc = self._b._read_bounded_json(plan_path, default=None)
            if not isinstance(plan_doc, dict):
                continue
            p_job_id = str(plan_doc.get("jobId") or "")
            p_job = jobs_by_id.get(p_job_id)
            job_gen = _safe_int(p_job.get("manifestGeneration", 0), None) if p_job is not None else None
            plan_gen = _safe_int(plan_doc.get("baseGeneration", 0), None)
            is_orphan_session = p_job is None or (
                sid in (p_job.get("supersededSessionIds") or [])
                or p_job.get("activeSessionId") != sid
                or job_gen is None
                or plan_gen is None
                or job_gen > plan_gen
            )
            if is_orphan_session:
                orphan_target = plan_doc.get("nasTargetPath")
                if isinstance(orphan_target, str) and orphan_target.strip():
                    orphan_staging_targets[sid] = orphan_target.strip()
                elif p_job is not None and isinstance(p_job.get("nasTargetPath"), str):
                    orphan_staging_targets[sid] = str(p_job["nasTargetPath"])
                for p_clean in (
                    plan_path,
                    self._b._session_offsets_file(sid),
                    self._b._session_commit_file(sid),
                ):
                    if p_clean.is_file() and not p_clean.is_symlink():
                        p_clean.unlink(missing_ok=True)
                continue
            offsets_doc = self._b._read_bounded_json(self._b._session_offsets_file(sid), default={})
            offsets_clean = offsets_doc if isinstance(offsets_doc, dict) else {}
            plan_doc["uploadedOffsets"] = offsets_clean
            commit_path = self._b._session_commit_file(sid)
            commit_doc = self._b._read_commit_journal_json(commit_path, default=None)
            if isinstance(commit_doc, dict):
                for ck, cv in self._b._extract_session_commit_doc(commit_doc).items():
                    plan_doc[ck] = cv
            self._b._sessions[sid] = plan_doc
            flushed_sum = sum(int(v) for v in offsets_clean.values() if isinstance(v, int))
            self._b._session_flush_meta[sid] = (flushed_sum, float(self._b.wall_clock()))

        if isinstance(loaded, dict):
            for m_path in sorted(self._b.manifests_dir.iterdir()):
                if m_path.is_symlink() or not m_path.is_file():
                    continue
                if m_path.name.endswith("-versions.json") or m_path.name.endswith("-restore.json"):
                    continue
                if m_path.name.endswith("-tombstones.json"):
                    m_jid = m_path.name[: -len("-tombstones.json")]
                elif m_path.name.endswith("-delta.jsonl"):
                    m_jid = m_path.name[: -len("-delta.jsonl")]
                elif m_path.name.endswith(".json"):
                    m_jid = m_path.stem
                else:
                    continue
                if SAFE_STATE_ID_RE.fullmatch(m_jid) and m_jid not in jobs_by_id:
                    m_path.unlink(missing_ok=True)

        for suffix in ("-offsets.json", "-commit.json"):
            for stray_path in sorted(self._b.sessions_dir.glob(f"*{suffix}")):
                if stray_path.is_symlink() or not stray_path.is_file():
                    continue
                sid = stray_path.name[: -len(suffix)]
                if SAFE_STATE_ID_RE.fullmatch(sid) and sid not in self._b._sessions:
                    stray_path.unlink(missing_ok=True)

        pending_cleanup: list[str] = []
        if isinstance(loaded, dict) and isinstance(loaded.get("pendingStagingCleanup"), list):
            for raw_sid in loaded["pendingStagingCleanup"]:
                if isinstance(raw_sid, str) and SAFE_STATE_ID_RE.fullmatch(raw_sid) and raw_sid not in pending_cleanup:
                    pending_cleanup.append(raw_sid)
        pending_targets: dict[str, str] = {}
        if isinstance(loaded, dict) and isinstance(loaded.get("pendingStagingTargets"), dict):
            for raw_sid, raw_tp in loaded["pendingStagingTargets"].items():
                if (
                    isinstance(raw_sid, str)
                    and SAFE_STATE_ID_RE.fullmatch(raw_sid)
                    and isinstance(raw_tp, str)
                    and raw_tp.strip()
                ):
                    pending_targets[raw_sid] = raw_tp.strip()
        for orphan_sid, orphan_tp in orphan_staging_targets.items():
            if orphan_sid not in pending_cleanup:
                pending_cleanup.append(orphan_sid)
            pending_targets.setdefault(orphan_sid, orphan_tp)

        pairings: list[dict[str, Any]] = []
        if isinstance(loaded, dict) and isinstance(loaded.get("pairings"), list):
            for raw_p in loaded["pairings"]:
                if (
                    isinstance(raw_p, dict)
                    and SAFE_STATE_ID_RE.fullmatch(str(raw_p.get("pairingId") or ""))
                    and SHA256_HEX_RE.fullmatch(str(raw_p.get("codeHash") or ""))
                ):
                    pairings.append(
                        {
                            "pairingId": str(raw_p["pairingId"]),
                            "codeHash": str(raw_p["codeHash"]),
                            "createdAt": _safe_int(raw_p.get("createdAt"), 0) or 0,
                            "expiresAt": _safe_int(raw_p.get("expiresAt"), 0) or 0,
                            "consumedAt": _safe_int(raw_p.get("consumedAt"), None),
                            "label": str(raw_p.get("label") or "")[:80],
                        }
                    )

        devices: dict[str, dict[str, Any]] = {}
        if isinstance(loaded, dict) and isinstance(loaded.get("devices"), dict):
            for did, raw_d in loaded["devices"].items():
                if (
                    not isinstance(did, str)
                    or not SAFE_STATE_ID_RE.fullmatch(did)
                    or not isinstance(raw_d, dict)
                    or not SHA256_HEX_RE.fullmatch(str(raw_d.get("tokenHash") or ""))
                ):
                    continue
                devices[did] = {
                    "deviceId": did,
                    "deviceName": str(raw_d.get("deviceName") or "Windows-PC")[:80],
                    "tokenHash": str(raw_d["tokenHash"]),
                    "createdAt": _safe_int(raw_d.get("createdAt"), 0) or 0,
                    "lastSeenAt": _safe_int(raw_d.get("lastSeenAt"), 0) or 0,
                    "clientVersion": str(raw_d.get("clientVersion") or "0.1.0")[:40],
                    "protocolVersion": _safe_int(raw_d.get("protocolVersion"), PCBACKUP_PROTOCOL_VERSION)
                    or PCBACKUP_PROTOCOL_VERSION,
                    "revoked": bool(raw_d.get("revoked", False)),
                    "revokedAt": _safe_int(raw_d.get("revokedAt"), None),
                    "authorizedSources": self._b._normalize_authorized_sources(raw_d.get("authorizedSources")),
                }

        return {
            "jobs": jobs_out,
            "pairings": pairings[-MAX_PAIRINGS:],
            "devices": devices,
            "pendingStagingCleanup": pending_cleanup,
            "pendingStagingTargets": pending_targets,
        }

    @staticmethod
    def _normalize_tombstones_doc(raw: Any) -> dict[str, Any]:
        files_out: dict[str, dict[str, Any]] = {}
        dirs_out: dict[str, list[int]] = {}
        if isinstance(raw, dict):
            raw_files = raw.get("files")
            if isinstance(raw_files, dict):
                for k, v in raw_files.items():
                    if (
                        isinstance(k, str)
                        and isinstance(v, dict)
                        and isinstance(v.get("path"), str)
                        and isinstance(v.get("stat"), list)
                        and len(v["stat"]) == 3
                    ):
                        try:
                            files_out[k] = {
                                "path": str(v["path"]),
                                "stat": [int(v["stat"][0]), int(v["stat"][1]), int(v["stat"][2])],
                            }
                        except (TypeError, ValueError):
                            continue
            raw_dirs = raw.get("dirs")
            if isinstance(raw_dirs, dict):
                for k, v in raw_dirs.items():
                    if isinstance(k, str) and isinstance(v, list) and len(v) == 2:
                        try:
                            dirs_out[k] = [int(v[0]), int(v[1])]
                        except (TypeError, ValueError):
                            continue
        return {"files": files_out, "dirs": dirs_out}

    @staticmethod
    def _lstat_file_triple(path: Path | None) -> list[int] | None:
        if path is None:
            return None
        try:
            lst = os.lstat(path)
        except OSError:
            return None
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
            return None
        return [int(lst.st_size), int(lst.st_mtime_ns), int(lst.st_ino)]

    @staticmethod
    def _write_zero_byte_part_file(part_file: Path) -> None:
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_TRUNC
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        if hasattr(os, "O_BINARY"):
            flags |= getattr(os, "O_BINARY")
        if part_file.is_symlink():
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝覆盖符号链接")
        try:
            fd = os.open(part_file, flags, 0o600)
        except OSError as exc:
            if exc.errno == getattr(errno, "ELOOP", -1):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝覆盖符号链接") from exc
            raise
        os.close(fd)

    @staticmethod
    def _lstat_matches_file_tombstone(path: Path, expected_stat: Any) -> bool:
        if not isinstance(expected_stat, list) or len(expected_stat) != 3:
            return False
        try:
            expected = [int(expected_stat[0]), int(expected_stat[1]), int(expected_stat[2])]
        except (TypeError, ValueError):
            return False
        try:
            lst = os.lstat(path)
        except OSError:
            return False
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
            return False
        return [int(lst.st_size), int(lst.st_mtime_ns), int(lst.st_ino)] == expected

    @staticmethod
    def _lstat_matches_dir_tombstone(path: Path, expected_stat: Any) -> bool:
        if not isinstance(expected_stat, list) or len(expected_stat) != 2:
            return False
        try:
            expected = [int(expected_stat[0]), int(expected_stat[1])]
        except (TypeError, ValueError):
            return False
        try:
            lst = os.lstat(path)
        except OSError:
            return False
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            return False
        return [int(lst.st_mtime_ns), int(lst.st_ino)] == expected

    def _persist_locked(self) -> None:
        self._b._write_bounded_json(self._b.state_file, self._b._state)

    @staticmethod
    def _normalize_authorized_sources(raw: Any) -> list[dict[str, Any]]:
        if not isinstance(raw, list):
            return []
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            sid = str(entry.get("sourceId") or "").strip()
            if not SAFE_STATE_ID_RE.fullmatch(sid) or sid in seen:
                continue
            disp_name = str(entry.get("displayName") or entry.get("label") or "").strip()[:120]
            disp_path = str(entry.get("displayPath") or "").strip()[:512]
            if not disp_name or any(ord(c) < 32 or ord(c) == 127 for c in disp_name + disp_path):
                continue
            seen.add(sid)
            out.append(
                {
                    "sourceId": sid,
                    "displayName": disp_name,
                    "displayPath": disp_path,
                    "available": bool(entry.get("available", True)),
                    "revoked": bool(entry.get("revoked", False)),
                    "updatedAt": _safe_int(entry.get("updatedAt"), 0) or 0,
                }
            )
            if len(out) >= MAX_AUTHORIZED_SOURCES:
                break
        return out

    def _public_device_view(self, dev: dict[str, Any], *, now_ts: int | None = None) -> dict[str, Any]:
        now = int(self._b.wall_clock()) if now_ts is None else int(now_ts)
        did = str(dev["deviceId"])
        persisted_seen = _safe_int(dev.get("lastSeenAt"), 0) or 0
        mem_seen = _safe_int(self._b._device_last_seen_mem.get(did), 0) or 0
        last_seen = max(persisted_seen, mem_seen)
        revoked = bool(dev.get("revoked", False))
        online = (not revoked) and last_seen > 0 and (now - last_seen) <= DEVICE_ONLINE_WINDOW_SEC
        return {
            "deviceId": did,
            "deviceName": str(dev.get("deviceName") or "Windows-PC"),
            "clientVersion": str(dev.get("clientVersion") or "0.1.0"),
            "protocolVersion": _safe_int(dev.get("protocolVersion"), PCBACKUP_PROTOCOL_VERSION)
            or PCBACKUP_PROTOCOL_VERSION,
            "createdAt": _safe_int(dev.get("createdAt"), 0) or 0,
            "lastSeenAt": last_seen,
            "online": online,
            "revoked": revoked,
            "revokedAt": _safe_int(dev.get("revokedAt"), None),
            "authorizedSources": copy.deepcopy(dev.get("authorizedSources") or []),
        }

    def _public_job_view(self, job: dict[str, Any]) -> dict[str, Any]:
        jid = str(job["id"])
        overlay = self._b._live_job_overlay.get(jid)
        merged = {**job, **overlay} if overlay else job
        did = merged.get("deviceId")
        devices = self._b._state.get("devices") if isinstance(self._b._state.get("devices"), dict) else {}
        dev_obj = devices.get(did) if isinstance(did, str) else None
        device_revoked = bool(isinstance(dev_obj, dict) and dev_obj.get("revoked"))
        policy = normalize_retention_policy(merged.get("retentionPolicy"))
        archive_bytes = max(0, _safe_int(merged.get("versionArchiveBytes", 0), 0) or 0)
        archive_count = max(0, _safe_int(merged.get("versionArchiveCount", 0), 0) or 0)
        return {
            "id": jid,
            "deviceId": did,
            "sourceId": merged.get("sourceId"),
            "sourceName": str(merged.get("sourceName") or ""),
            "pcName": merged["pcName"],
            "sourcePath": merged["sourcePath"],
            "nasTargetPath": merged["nasTargetPath"],
            "schedule": merged.get("schedule", "6h"),
            "scheduleLabel": SCHEDULE_LABELS.get(merged.get("schedule"), merged["scheduleLabel"]),
            "retentionPolicy": policy,
            "retentionLabel": format_retention_label(policy),
            "versionArchiveBytes": archive_bytes,
            "versionArchiveBytesText": format_bytes_human(archive_bytes),
            "versionArchiveCount": archive_count,
            "addedFiles": _safe_int(merged.get("addedFiles", 0), 0) or 0,
            "modifiedFiles": _safe_int(merged.get("modifiedFiles", 0), 0) or 0,
            "unchangedFiles": _safe_int(merged.get("unchangedFiles", 0), 0) or 0,
            "deletedMarkedFiles": _safe_int(merged.get("deletedMarkedFiles", 0), 0) or 0,
            "transferredBytesText": merged.get("transferredBytesText", "0 B / 0 B"),
            "percent": _safe_int(merged.get("percent", 0), 0) or 0,
            "serverConfirmedCompleted": bool(merged.get("serverConfirmedCompleted", False)),
            "status": merged.get("status", "queued"),
            "phase": merged.get("phase", merged.get("status", "queued")),
            "localPaused": bool(merged.get("localPaused", False)),
            "pendingCommand": copy.deepcopy(merged.get("pendingCommand")),
            "reportSummary": copy.deepcopy(merged.get("reportSummary")),
            "runId": merged.get("runId"),
            "deviceRevoked": device_revoked,
            "lastSyncAt": merged.get("lastSyncAt", "等待首次增量扫描"),
            "manifestGeneration": _safe_int(merged.get("manifestGeneration", 0), 0) or 0,
        }

    def _command_is_expired_locked(
        self,
        job: dict[str, Any],
        *,
        now_ts: float,
        last_transfer_at: float | None,
    ) -> tuple[bool, dict[str, Any] | None, dict[str, Any]]:
        jid = str(job["id"])
        overlay = self._b._live_job_overlay.get(jid)
        merged = {**job, **overlay} if overlay else job
        pending_cmd = merged.get("pendingCommand")
        if not isinstance(pending_cmd, dict) or pending_cmd.get("status") not in ("dispatched", "running"):
            return False, None, merged
        cmd_ts = _safe_int(pending_cmd.get("updatedAt"), None)
        if cmd_ts is None:
            cmd_ts = _safe_int(pending_cmd.get("requestedAt"), 0) or 0
        last_activity = float(cmd_ts)
        if last_transfer_at is not None and last_transfer_at > last_activity:
            last_activity = last_transfer_at
        return (now_ts - last_activity) > self._b.command_idle_ttl_sec, pending_cmd, merged

    def _reconcile_stale_commands(self, *, device_id: str | None = None) -> None:
        with self._b._transfer_guard_lock:
            active_by_job = dict(self._b._active_transfer_calls_by_job)
            last_transfer_by_job = dict(self._b._last_transfer_activity_by_job)
        now_ts = float(self._b.wall_clock())
        candidate_ids: list[str] = []
        with self._b._lock:
            for job in self._b._state.get("jobs") or []:
                if not isinstance(job, dict):
                    continue
                if device_id is not None and job.get("deviceId") != device_id:
                    continue
                jid = str(job["id"])
                if active_by_job.get(jid, 0) > 0:
                    continue
                expired, _, _ = self._b._command_is_expired_locked(
                    job, now_ts=now_ts, last_transfer_at=last_transfer_by_job.get(jid)
                )
                if expired:
                    candidate_ids.append(jid)
        if not candidate_ids:
            return

        for jid in sorted(set(candidate_ids)):
            with self._b._job_lock(jid):
                with self._b._transfer_guard_lock:
                    job_active_calls = self._b._active_transfer_calls_by_job.get(jid, 0)
                    job_last_transfer_at = self._b._last_transfer_activity_by_job.get(jid)
                if job_active_calls > 0:
                    continue
                cleanup_item: tuple[str, str | None] | None = None
                with self._b._lock:
                    job = next((j for j in self._b._state.get("jobs") or [] if j.get("id") == jid), None)
                    if job is None:
                        continue
                    now_inner = float(self._b.wall_clock())
                    expired, pending_cmd, merged = self._b._command_is_expired_locked(
                        job, now_ts=now_inner, last_transfer_at=job_last_transfer_at
                    )
                    if not expired or pending_cmd is None:
                        continue
                    prev_job = copy.deepcopy(job)
                    eff_status = str(merged.get("status") or "")
                    stalled_non_terminal = eff_status not in (
                        "completed",
                        "completed_with_warnings",
                        "failed",
                        "paused",
                    )
                    job["pendingCommand"] = {
                        **pending_cmd,
                        "status": "rejected",
                        "updatedAt": int(now_inner),
                    }
                    detach_sid: str | None = None
                    if stalled_non_terminal:
                        job["status"] = "failed"
                        job["phase"] = "failed"
                        job["serverConfirmedCompleted"] = False
                        job["lastSyncAt"] = "备份指令超时未响应，已自动标记失败"
                        active_sid = str(job.get("activeSessionId") or "")
                        if active_sid:
                            sess = self._b._sessions.get(active_sid)
                            if (
                                isinstance(sess, dict)
                                and sess.get("jobId") == jid
                                and not sess.get("commitStarted")
                            ):
                                job["activeSessionId"] = None
                                detach_sid = active_sid
                    else:
                        job["lastSyncAt"] = "备份指令超时未响应，已自动取消"
                    self._b._live_job_overlay.pop(jid, None)
                    try:
                        self._b._persist_locked()
                    except Exception:
                        job.clear()
                        job.update(prev_job)
                        raise
                    if detach_sid is not None:
                        resolved_tp = self._b._detach_session_mem_locked(
                            detach_sid, nas_target_path=str(job.get("nasTargetPath") or "")
                        )
                        cleanup_item = (detach_sid, resolved_tp)
                    _pcb_log(
                        logging.WARNING,
                        "pcbackup_command_expired",
                        job_id=jid,
                        command_id=str(pending_cmd.get("id") or ""),
                        stalled=stalled_non_terminal,
                        persist=True,
                    )
                if cleanup_item is not None:
                    self._b._finish_session_artifact_cleanup(cleanup_item[0], cleanup_item[1])

    def list_jobs(self) -> list[dict[str, Any]]:
        self._b._reconcile_stale_commands()
        if self._b._orphan_cleanup_lock.acquire(blocking=False):
            try:
                cleaned_pending = self._b._reclaim_orphan_staging_unlocked()
                if cleaned_pending:
                    with self._b._lock:
                        prev_pending = list(self._b._state.get("pendingStagingCleanup") or [])
                        prev_pending_targets = dict(self._b._state.get("pendingStagingTargets") or {})
                        new_pending = [sid for sid in prev_pending if sid not in cleaned_pending]
                        new_targets = {
                            sid: tp
                            for sid, tp in prev_pending_targets.items()
                            if sid not in cleaned_pending
                        }
                        if new_pending != prev_pending or new_targets != prev_pending_targets:
                            self._b._state["pendingStagingCleanup"] = new_pending
                            self._b._state["pendingStagingTargets"] = new_targets
                            try:
                                self._b._persist_locked()
                            except Exception:
                                self._b._state["pendingStagingCleanup"] = prev_pending
                                self._b._state["pendingStagingTargets"] = prev_pending_targets
                                raise
            finally:
                self._b._orphan_cleanup_lock.release()
        with self._b._lock:
            return [self._b._public_job_view(j) for j in self._b._state["jobs"]]

    def list_jobs_for_device(self, device_id: str) -> list[dict[str, Any]]:
        self._b._reconcile_stale_commands(device_id=device_id)
        with self._b._lock:
            return [
                self._b._public_job_view(j)
                for j in self._b._state["jobs"]
                if j.get("deviceId") == device_id
            ]

    def list_devices(self) -> list[dict[str, Any]]:
        with self._b._lock:
            now_ts = int(self._b.wall_clock())
            devices = self._b._state.get("devices") or {}
            views = [self._b._public_device_view(d, now_ts=now_ts) for d in devices.values()]
            views.sort(key=lambda item: (item["revoked"], -item["lastSeenAt"], -item["createdAt"]))
            return views
