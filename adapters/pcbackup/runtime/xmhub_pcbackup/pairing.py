"""Companion pairing bundle issuance, token exchange, authentication, heartbeat, and device revocation."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import logging
import secrets
import urllib.parse
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from hub.security import SecurityBoundaryError

from .constants import (
    MAX_DEVICES,
    MAX_PAIRINGS,
    PAIRING_TTL_SEC,
    PCBACKUP_PROTOCOL_VERSION,
    SAFE_STATE_ID_RE,
    SHA256_HEX_RE,
    _pcb_log,
    _safe_int,
)

if TYPE_CHECKING:
    from .backend import PcBackupBackend


class PairingService:
    """Companion pairing bundle issuance, token exchange, authentication, heartbeat, and device revocation."""

    def __init__(self, backend: PcBackupBackend) -> None:
        self._b = backend

    @staticmethod
    def _validate_nas_https_url(raw_url: str) -> str:
        cleaned = (raw_url or "").strip().rstrip("/")
        if not cleaned or len(cleaned) > 256 or any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
            raise SecurityBoundaryError(
                "INVALID_NAS_URL",
                "NAS HTTPS 地址格式无效",
                int(HTTPStatus.BAD_REQUEST),
            )
        try:
            parsed = urllib.parse.urlparse(cleaned)
        except ValueError as exc:
            raise SecurityBoundaryError("INVALID_NAS_URL", "NAS HTTPS 地址格式无效", int(HTTPStatus.BAD_REQUEST)) from exc
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or parsed.username
            or parsed.password
        ):
            raise SecurityBoundaryError(
                "INVALID_NAS_URL",
                "NAS 配对地址必须为纯 https://host[:port] 格式",
                int(HTTPStatus.BAD_REQUEST),
            )
        try:
            port = parsed.port
        except ValueError as exc:
            raise SecurityBoundaryError("INVALID_NAS_URL", "NAS HTTPS 端口无效", int(HTTPStatus.BAD_REQUEST)) from exc
        if port is not None and not (1 <= port <= 65535):
            raise SecurityBoundaryError("INVALID_NAS_URL", "NAS HTTPS 端口超出范围", int(HTTPStatus.BAD_REQUEST))
        host = parsed.hostname or ""
        if not host:
            raise SecurityBoundaryError("INVALID_NAS_URL", "NAS 主机名不能为空", int(HTTPStatus.BAD_REQUEST))
        return f"https://{parsed.netloc}"

    def create_pairing(
        self,
        *,
        nas_url: str,
        cert_sha256: str,
        label: str = "",
    ) -> dict[str, Any]:
        norm_url = self._b._validate_nas_https_url(nas_url)
        norm_cert = (cert_sha256 or "").strip().lower()
        if not SHA256_HEX_RE.fullmatch(norm_cert):
            raise SecurityBoundaryError(
                "LAN_TLS_CERT_UNAVAILABLE",
                "未检测到有效的 NAS 局域网 HTTPS 证书指纹，无法生成可信配对串",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )
        cleaned_label = (label or "").strip()[:80]
        if any(ord(c) < 32 or ord(c) == 127 for c in cleaned_label):
            raise SecurityBoundaryError("INVALID_LABEL", "配对备注不能包含控制字符", int(HTTPStatus.BAD_REQUEST))

        with self._b._lock:
            now_ts = int(self._b.wall_clock())
            expires_at = now_ts + PAIRING_TTL_SEC
            pairing_id = f"pair-{secrets.token_hex(6)}"
            pair_code = secrets.token_urlsafe(24)
            code_hash = hashlib.sha256(pair_code.encode("utf-8")).hexdigest()
            entry = {
                "pairingId": pairing_id,
                "codeHash": code_hash,
                "createdAt": now_ts,
                "expiresAt": expires_at,
                "consumedAt": None,
                "label": cleaned_label,
            }
            pairings = [
                p
                for p in (self._b._state.get("pairings") or [])
                if p.get("consumedAt") is None and int(p.get("expiresAt", 0)) > now_ts
            ]
            pairings.append(entry)
            self._b._state["pairings"] = pairings[-MAX_PAIRINGS:]
            self._b._persist_locked()

        bundle_payload = {
            "v": PCBACKUP_PROTOCOL_VERSION,
            "nasUrl": norm_url,
            "certSha256": norm_cert,
            "pairCode": pair_code,
            "expiresAt": expires_at,
        }
        raw_b64 = base64.urlsafe_b64encode(
            json.dumps(bundle_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).decode("ascii").rstrip("=")
        return {
            "ok": True,
            "pairingId": pairing_id,
            "nasUrl": norm_url,
            "certSha256": norm_cert,
            "expiresAt": expires_at,
            "ttlSec": PAIRING_TTL_SEC,
            "pairingBundle": f"XMHUB-PAIR-V1:{raw_b64}",
        }

    def exchange_pairing(
        self,
        *,
        pair_code: str,
        device_name: str,
        client_version: str = "0.1.0",
        protocol_version: int = PCBACKUP_PROTOCOL_VERSION,
        authorized_sources: Any = None,
    ) -> dict[str, Any]:
        cleaned_code = (pair_code or "").strip()
        if (
            len(cleaned_code) < 16
            or len(cleaned_code) > 256
            or not cleaned_code.isascii()
            or any(ord(c) <= 32 or ord(c) == 127 for c in cleaned_code)
        ):
            raise SecurityBoundaryError(
                "INVALID_PAIRING_CODE",
                "一次性配对凭据无效",
                int(HTTPStatus.UNAUTHORIZED),
            )
        if protocol_version != PCBACKUP_PROTOCOL_VERSION:
            raise SecurityBoundaryError(
                "UNSUPPORTED_PROTOCOL_VERSION",
                f"伴侣协议版本不兼容 (expected {PCBACKUP_PROTOCOL_VERSION})",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned_name = (device_name or "").strip()[:80]
        if not cleaned_name or any(ord(c) < 32 or ord(c) == 127 for c in cleaned_name):
            raise SecurityBoundaryError(
                "INVALID_DEVICE_NAME",
                "设备名称不能为空或包含控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned_ver = (client_version or "0.1.0").strip()[:40] or "0.1.0"
        if any(ord(c) < 32 or ord(c) == 127 for c in cleaned_ver):
            cleaned_ver = "0.1.0"
        norm_sources = self._b._normalize_authorized_sources(authorized_sources)
        cand_hash = hashlib.sha256(cleaned_code.encode("utf-8")).hexdigest()

        with self._b._lock:
            now_ts = int(self._b.wall_clock())
            pairings = self._b._state.setdefault("pairings", [])
            matched: dict[str, Any] | None = None
            for item in pairings:
                if secrets.compare_digest(str(item.get("codeHash") or ""), cand_hash):
                    matched = item
                    break
            if matched is None:
                raise SecurityBoundaryError(
                    "INVALID_PAIRING_CODE",
                    "一次性配对凭据无效或不存在",
                    int(HTTPStatus.UNAUTHORIZED),
                )
            if matched.get("consumedAt") is not None:
                raise SecurityBoundaryError(
                    "PAIRING_CODE_USED",
                    "该一次性配对串已被使用，请在 Hub 重新生成",
                    int(HTTPStatus.UNAUTHORIZED),
                )
            if now_ts > int(matched.get("expiresAt") or 0):
                raise SecurityBoundaryError(
                    "PAIRING_CODE_EXPIRED",
                    "该配对串已过期（10 分钟有效），请在 Hub 重新生成",
                    int(HTTPStatus.UNAUTHORIZED),
                )

            devices = self._b._state.setdefault("devices", {})
            if len([d for d in devices.values() if not d.get("revoked")]) >= MAX_DEVICES:
                raise SecurityBoundaryError(
                    "DEVICE_LIMIT_REACHED",
                    "已配对设备数量达到上限，请先吊销不再使用的旧设备",
                    int(HTTPStatus.CONFLICT),
                )

            device_id = f"pc-{secrets.token_hex(6)}"
            device_token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(device_token.encode("utf-8")).hexdigest()
            prev_consumed = matched.get("consumedAt")
            matched["consumedAt"] = now_ts
            devices[device_id] = {
                "deviceId": device_id,
                "deviceName": cleaned_name,
                "tokenHash": token_hash,
                "createdAt": now_ts,
                "lastSeenAt": now_ts,
                "clientVersion": cleaned_ver,
                "protocolVersion": PCBACKUP_PROTOCOL_VERSION,
                "revoked": False,
                "revokedAt": None,
                "authorizedSources": norm_sources,
            }
            try:
                self._b._persist_locked()
            except Exception:
                matched["consumedAt"] = prev_consumed
                devices.pop(device_id, None)
                raise
            self._b._device_last_seen_mem[device_id] = now_ts
            _pcb_log(
                logging.INFO,
                "pcbackup_device_paired",
                device_id=device_id,
                device_name=cleaned_name,
                persist=True,
            )
            return {
                "ok": True,
                "deviceId": device_id,
                "deviceToken": device_token,
                "deviceName": cleaned_name,
                "protocolVersion": PCBACKUP_PROTOCOL_VERSION,
                "ownerId": self._b.sandbox.owner_id,
                "pollIntervalSec": 30,
            }

    def authenticate_device_token(self, raw_token: str) -> dict[str, Any]:
        cleaned = (raw_token or "").strip()
        if (
            len(cleaned) < 16
            or len(cleaned) > 256
            or not cleaned.isascii()
            or any(ord(c) <= 32 or ord(c) == 127 for c in cleaned)
        ):
            raise SecurityBoundaryError(
                "INVALID_COMPANION_TOKEN",
                "伴侣同步令牌格式无效",
                int(HTTPStatus.UNAUTHORIZED),
            )
        cand_hash = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        with self._b._lock:
            devices = self._b._state.get("devices") or {}
            matched: dict[str, Any] | None = None
            for dev in devices.values():
                if secrets.compare_digest(str(dev.get("tokenHash") or ""), cand_hash):
                    matched = dev
                    break
            if matched is None:
                raise SecurityBoundaryError(
                    "INVALID_COMPANION_TOKEN",
                    "伴侣同步令牌无效",
                    int(HTTPStatus.UNAUTHORIZED),
                )
            if matched.get("revoked"):
                raise SecurityBoundaryError(
                    "DEVICE_REVOKED",
                    "该电脑设备授权已被吊销，请重新配对",
                    int(HTTPStatus.UNAUTHORIZED),
                )
            return self._b._public_device_view(matched)

    def companion_heartbeat(
        self,
        *,
        device_id: str,
        device_name: str | None = None,
        client_version: str | None = None,
        authorized_sources: Any = None,
    ) -> dict[str, Any]:
        with self._b._lock:
            devices = self._b._state.get("devices") or {}
            dev = devices.get(device_id)
            if not isinstance(dev, dict):
                raise SecurityBoundaryError("DEVICE_NOT_FOUND", "设备未注册", int(HTTPStatus.UNAUTHORIZED))
            if dev.get("revoked"):
                raise SecurityBoundaryError("DEVICE_REVOKED", "设备已吊销", int(HTTPStatus.UNAUTHORIZED))
            now_ts = int(self._b.wall_clock())
            self._b._device_last_seen_mem[device_id] = now_ts
            dirty = False
            if isinstance(device_name, str) and device_name.strip():
                cleaned_name = device_name.strip()[:80]
                if not any(ord(c) < 32 or ord(c) == 127 for c in cleaned_name) and dev.get("deviceName") != cleaned_name:
                    dev["deviceName"] = cleaned_name
                    dirty = True
            if isinstance(client_version, str) and client_version.strip():
                cleaned_ver = client_version.strip()[:40]
                if not any(ord(c) < 32 or ord(c) == 127 for c in cleaned_ver) and dev.get("clientVersion") != cleaned_ver:
                    dev["clientVersion"] = cleaned_ver
                    dirty = True
            if authorized_sources is not None:
                if not isinstance(authorized_sources, list):
                    raise SecurityBoundaryError(
                        "INVALID_SOURCES",
                        "authorizedSources 必须为数组",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                norm_sources = self._b._normalize_authorized_sources(authorized_sources)
                if norm_sources != (dev.get("authorizedSources") or []):
                    dev["authorizedSources"] = norm_sources
                    dirty = True
            if (_safe_int(dev.get("lastSeenAt"), 0) or 0) == 0 or (now_ts - (_safe_int(dev.get("lastSeenAt"), 0) or 0)) >= 300:
                dev["lastSeenAt"] = now_ts
                dirty = True
            if dirty:
                self._b._persist_locked()
        jobs = self._b.list_jobs_for_device(device_id)
        return {
            "ok": True,
            "serverTime": now_ts,
            "deviceId": device_id,
            "pollIntervalSec": 30,
            "jobs": jobs,
        }

    def revoke_device(self, *, device_id: str) -> dict[str, Any]:
        if not SAFE_STATE_ID_RE.fullmatch(device_id or ""):
            raise SecurityBoundaryError("DEVICE_NOT_FOUND", "找不到指定的电脑设备", int(HTTPStatus.NOT_FOUND))
        while True:
            with self._b._lock:
                devices = self._b._state.get("devices") or {}
                dev = devices.get(device_id)
                if not isinstance(dev, dict):
                    raise SecurityBoundaryError("DEVICE_NOT_FOUND", "找不到指定的电脑设备", int(HTTPStatus.NOT_FOUND))
                target_job_ids = sorted(
                    str(j["id"])
                    for j in self._b._state["jobs"]
                    if j.get("deviceId") == device_id and isinstance(j.get("id"), str)
                )
            with self._b._job_locks_ordered(target_job_ids):
                detached_sids: list[tuple[str, str | None]] = []
                with self._b._lock:
                    devices = self._b._state.get("devices") or {}
                    dev = devices.get(device_id)
                    if not isinstance(dev, dict):
                        raise SecurityBoundaryError("DEVICE_NOT_FOUND", "找不到指定的电脑设备", int(HTTPStatus.NOT_FOUND))
                    current_job_ids = sorted(
                        str(j["id"])
                        for j in self._b._state["jobs"]
                        if j.get("deviceId") == device_id and isinstance(j.get("id"), str)
                    )
                    if current_job_ids != target_job_ids:
                        continue
                    now_ts = int(self._b.wall_clock())
                    prev_dev = copy.deepcopy(dev)
                    previous_jobs = []
                    dev["revoked"] = True
                    dev["revokedAt"] = now_ts
                    affected_sids: list[tuple[str, str]] = []
                    seen_sids: set[str] = set()
                    for job in self._b._state["jobs"]:
                        if job.get("deviceId") != device_id:
                            continue
                        jid = str(job["id"])
                        target_tp = str(job.get("nasTargetPath") or "")
                        previous_jobs.append((job, dict(job)))
                        active_sid = job.get("activeSessionId")
                        if isinstance(active_sid, str) and active_sid and active_sid not in seen_sids:
                            seen_sids.add(active_sid)
                            affected_sids.append((active_sid, target_tp))
                        for sid, sdoc in self._b._sessions.items():
                            if sdoc.get("jobId") == jid and sid not in seen_sids:
                                seen_sids.add(sid)
                                affected_sids.append((sid, target_tp))
                        job["activeSessionId"] = None
                        job["pendingCommand"] = None
                        if not job.get("serverConfirmedCompleted") and job.get("status") != "paused":
                            job["status"] = "queued"
                            job["phase"] = "queued"
                        job["lastSyncAt"] = "设备授权已吊销 · 已提交的历史 NAS 备份文件完整保留"
                    try:
                        self._b._persist_locked()
                    except Exception:
                        dev.clear()
                        dev.update(prev_dev)
                        for job, previous in previous_jobs:
                            job.clear()
                            job.update(previous)
                        raise
                    for jid in current_job_ids:
                        self._b._live_job_overlay.pop(jid, None)
                    for sid, target_tp in affected_sids:
                        resolved_tp = self._b._detach_session_mem_locked(sid, nas_target_path=target_tp)
                        detached_sids.append((sid, resolved_tp))
                    dev_view = self._b._public_device_view(dev, now_ts=now_ts)
                for sid, resolved_tp in detached_sids:
                    self._b._finish_session_artifact_cleanup(sid, resolved_tp)
                _pcb_log(logging.INFO, "pcbackup_device_revoked", device_id=device_id, persist=True)
                return {"ok": True, "device": dev_view}
