"""Out-of-band root approval and timed web confirmation for privileged modes."""

from __future__ import annotations

import hmac
import json
import math
import os
import re
import secrets
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from http import HTTPStatus
from pathlib import Path
from typing import Any
from collections.abc import Callable, Iterator

from .security import SecurityBoundaryError, atomic_write_private_json, ensure_private_dir, read_regular_file_bytes


PENDING_TTL_SEC = 600
CHALLENGE_TTL_SEC = 300
MAX_TTL_HOURS = 8760.0
CODE_RE = re.compile(r"^[A-Z0-9]{6,32}$")


class RootApprovalStore:
    """Disk-backed out-of-band root SSH authorization store (`DISABLED -> PENDING -> ENABLED`)."""

    name: str
    label: str
    error_prefix: str
    status_key: str
    cli_command: str

    def __init__(
        self,
        state_dir: Path,
        *,
        wall_clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] = time.monotonic,
        euid_getter: Callable[[], int] | None = None,
    ) -> None:
        self.state_dir = Path(os.path.abspath(os.fspath(state_dir)))
        self.state_file = self.state_dir / f"{self.name}.json"
        self.wall_clock = wall_clock
        self.monotonic_clock = monotonic_clock
        self._challenge_lock = threading.Lock()
        self._active_challenge: dict[str, Any] | None = None
        self._euid_getter = euid_getter if euid_getter is not None else getattr(os, "geteuid", None)

    def _require_root_for_cli(self) -> None:
        if self._euid_getter is None or self._euid_getter() != 0:
            raise SecurityBoundaryError(
                "ROOT_REQUIRED",
                "此操作必须通过 root SSH 执行（需要 UID 0 权限）",
                int(HTTPStatus.FORBIDDEN),
            )

    def _normalize_ttl_hours(
        self,
        ttl_hours: float | int | None,
        *,
        now_ms: int,
    ) -> int | None:
        if ttl_hours is None:
            return None
        if isinstance(ttl_hours, bool) or not isinstance(ttl_hours, (int, float)):
            raise SecurityBoundaryError(
                "INVALID_TTL_HOURS",
                "授权有效期 (--ttl-hours) 必须为正数",
                int(HTTPStatus.BAD_REQUEST),
            )
        try:
            hrs = float(ttl_hours)
        except OverflowError:
            hrs = math.inf
        if not math.isfinite(hrs) or hrs <= 0 or hrs > MAX_TTL_HOURS:
            raise SecurityBoundaryError(
                "INVALID_TTL_HOURS",
                f"授权有效期 (--ttl-hours) 必须位于 (0, {int(MAX_TTL_HOURS)}] 小时之间",
                int(HTTPStatus.BAD_REQUEST),
            )
        ttl_ms = int(round(hrs * 3600 * 1000))
        if ttl_ms <= 0:
            raise SecurityBoundaryError("INVALID_TTL_HOURS", "授权有效期过短", int(HTTPStatus.BAD_REQUEST))
        return now_ms + ttl_ms

    def _read_raw_record(self) -> dict[str, Any]:
        # Always read fresh from disk and fail closed to DISABLED on symlink/permission/JSON corruption.
        try:
            if self.state_dir.is_symlink() or self.state_file.is_symlink():
                return {"state": "DISABLED"}
            if not self.state_file.exists():
                return {"state": "DISABLED"}
            lst = os.lstat(self.state_file)
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                return {"state": "DISABLED"}
            if os.name == "posix":
                allowed_uids = {0, os.geteuid()}
                if lst.st_uid not in allowed_uids or stat.S_IMODE(lst.st_mode) != 0o600:
                    return {"state": "DISABLED"}
            raw_bytes = read_regular_file_bytes(self.state_file, max_bytes=65536)
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (OSError, SecurityBoundaryError, ValueError, UnicodeDecodeError):
            return {"state": "DISABLED"}
        return parsed if isinstance(parsed, dict) else {"state": "DISABLED"}

    def _write_record(self, record: dict[str, Any]) -> dict[str, Any]:
        atomic_write_private_json(self.state_file, record, mode=0o600)
        return self.get_status()

    @contextmanager
    def _locked_update(self) -> Iterator[None]:
        # The SSH CLI and HTTP worker must serialize the whole read/modify/write transition.
        ensure_private_dir(self.state_dir, mode=0o700)
        lock_path = self.state_dir / f".{self.name}.lock"
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(lock_path, flags, 0o600), "r+b") as lock_file:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            yield

    def get_status(self) -> dict[str, Any]:
        now_ms = int(self.wall_clock() * 1000)
        raw = self._read_raw_record()
        raw_state = str(raw.get("state") or "DISABLED").strip().upper()

        state = "DISABLED"
        pending_code = ""
        pending_exp: int | None = None
        pending_remaining_sec = 0
        enabled_at: int | None = None
        expires_at: int | None = None
        enabled_via: str | None = None

        if raw_state == "PENDING":
            cand_code = str(raw.get("pendingCode") or "").strip().upper()
            cand_exp = raw.get("pendingExpiresAtMs")
            if (
                CODE_RE.fullmatch(cand_code)
                and type(cand_exp) is int
                and now_ms < cand_exp
            ):
                state = "PENDING"
                pending_code = cand_code
                pending_exp = cand_exp
                pending_remaining_sec = max(1, (cand_exp - now_ms + 999) // 1000)
        elif raw_state == "ENABLED":
            cand_exp = raw.get("expiresAtMs")
            cand_enabled_at = raw.get("enabledAtMs")
            cand_via = raw.get("enabledVia")
            exp_ok = "expiresAtMs" in raw and (cand_exp is None or (type(cand_exp) is int and now_ms < cand_exp))
            if exp_ok and type(cand_enabled_at) is int and cand_via == "ssh_approve":
                state = "ENABLED"
                enabled_at = cand_enabled_at
                expires_at = cand_exp if type(cand_exp) is int else None
                enabled_via = cand_via

        updated_at = raw.get("updatedAtMs")
        return {
            "state": state,
            "enabled": state == "ENABLED",
            "pendingCode": pending_code,
            "pendingExpiresAtMs": pending_exp,
            "pendingRemainingSec": pending_remaining_sec,
            "enabledAtMs": enabled_at,
            "expiresAtMs": expires_at,
            "enabledVia": enabled_via,
            "updatedAtMs": updated_at if type(updated_at) is int else 0,
            "sshApproveCommand": f"{self.cli_command} approve --code {pending_code or '<CODE>'}",
        }

    def is_enabled(self) -> bool:
        return bool(self.get_status()["enabled"])

    def _require_transition_state(self, kind: str) -> None:
        state = self.get_status()["state"]
        if kind == "request" and state == "ENABLED":
            raise SecurityBoundaryError(f"{self.error_prefix}_ALREADY_ENABLED", f"{self.label}已开启", 409)
        if kind == "request" and state == "PENDING":
            raise SecurityBoundaryError(f"{self.error_prefix}_ALREADY_PENDING", f"已有{self.label}申请等待批准", 409)
        if kind == "revoke" and state != "ENABLED":
            raise SecurityBoundaryError(f"{self.error_prefix}_NOT_ENABLED", f"{self.label}尚未开启", 409)

    def init_challenge(self, kind: str) -> dict[str, Any]:
        with self._challenge_lock:
            self._require_transition_state(kind)
            now_ms = int(self.wall_clock() * 1000)
            challenge = {
                "kind": kind,
                "challengeId": str(uuid.uuid4()),
                "nonce": secrets.token_hex(32),
                "issuedAtMs": now_ms,
                "expiresAtMs": now_ms + CHALLENGE_TTL_SEC * 1000,
                "ttlSec": CHALLENGE_TTL_SEC,
                "minDelaySec": 3 if kind == "request" else 1,
            }
            self._active_challenge = {
                **challenge, "issuedMonotonicSec": self.monotonic_clock(), "confirmed": False,
            }
            return challenge

    def _invalidate_challenge(self) -> SecurityBoundaryError:
        self._active_challenge = None
        return SecurityBoundaryError(f"{self.error_prefix}_CHALLENGE_INVALID", "确认凭证无效，请重新打开弹窗", 409)

    def _match_challenge(
        self, kind: str, body: dict[str, Any], now: float, *, cancelling: bool,
    ) -> dict[str, Any] | None:
        record = self._active_challenge
        if record is not None and (
            now - record["issuedMonotonicSec"] >= CHALLENGE_TTL_SEC
            or int(self.wall_clock() * 1000) >= record["expiresAtMs"]
        ):
            self._active_challenge = None
            if not cancelling:
                raise SecurityBoundaryError(f"{self.error_prefix}_CHALLENGE_EXPIRED", "确认凭证已过期，请重新打开弹窗", 409)
            record = None

        challenge_id, nonce, issued_at_ms = body.get("challengeId"), body.get("nonce"), body.get("issuedAtMs")
        if not (
            isinstance(challenge_id, str) and challenge_id.isascii() and challenge_id.strip()
            and isinstance(nonce, str) and nonce.isascii() and nonce.strip()
            and type(issued_at_ms) is int
        ):
            raise self._invalidate_challenge()
        if record is None and cancelling:
            return None
        if (
            record is None or kind != record["kind"] or issued_at_ms != record["issuedAtMs"]
            or not hmac.compare_digest(challenge_id, record["challengeId"])
            or not hmac.compare_digest(nonce, record["nonce"])
        ):
            raise self._invalidate_challenge()
        return record

    def respond_to_challenge(self, kind: str, action: str, body: dict[str, Any]) -> dict[str, Any]:
        with self._challenge_lock:
            now = self.monotonic_clock()
            record = self._match_challenge(kind, body, now, cancelling=action == "cancel")
            if action == "cancel":
                self._active_challenge = None
                return {"cancelled": True}
            assert record is not None
            if action == "confirm":
                if body.get("confirmed") is not True:
                    raise self._invalidate_challenge()
                record["confirmed"] = True
                return {"confirmed": True}
            if kind == "request" and not record["confirmed"]:
                raise SecurityBoundaryError(f"{self.error_prefix}_CONFIRMATION_REQUIRED", "请先勾选确认后再申请", 409)
            if now - record["issuedMonotonicSec"] < record["minDelaySec"]:
                raise SecurityBoundaryError(f"{self.error_prefix}_COUNTDOWN_NOT_ELAPSED", "请等待倒计时结束后重试", 409)
            self._active_challenge = None
            return {self.status_key: self._apply_transition(kind)}

    def _apply_transition(self, kind: str) -> dict[str, Any]:
        with self._locked_update():
            # An independent SSH process may have changed the state since init.
            self._require_transition_state(kind)
            if kind == "revoke":
                return self._write_disabled()
            now_ms = int(self.wall_clock() * 1000)
            code = secrets.token_hex(4).upper()
            record = {
                "state": "PENDING",
                "pendingCode": code,
                "pendingCreatedAtMs": now_ms,
                "pendingExpiresAtMs": now_ms + PENDING_TTL_SEC * 1000,
                "enabledAtMs": None,
                "expiresAtMs": None,
                "enabledVia": None,
                "updatedAtMs": now_ms,
            }
            return self._write_record(record)

    def _write_disabled(self) -> dict[str, Any]:
        now_ms = int(self.wall_clock() * 1000)
        record = {
            "state": "DISABLED",
            "pendingCode": "",
            "pendingCreatedAtMs": None,
            "pendingExpiresAtMs": None,
            "enabledAtMs": None,
            "expiresAtMs": None,
            "enabledVia": None,
            "updatedAtMs": now_ms,
        }
        return self._write_record(record)

    def cancel_pending(self) -> dict[str, Any]:
        with self._locked_update():
            status = self.get_status()
            if status["state"] == "ENABLED":
                raise SecurityBoundaryError(
                    f"{self.error_prefix}_ENABLED_REQUIRES_REVOKE", f"{self.label}已开启，请使用关闭确认弹窗", 409,
                )
            if status["state"] == "PENDING":
                return self._write_disabled()
            return status

    def approve_cli(self, code: str, *, ttl_hours: float | int | None = None) -> dict[str, Any]:
        self._require_root_for_cli()
        with self._locked_update():
            cur = self.get_status()
            if cur["state"] != "PENDING" or not cur["pendingCode"]:
                raise SecurityBoundaryError(
                    f"{self.error_prefix}_NOT_PENDING",
                    f"当前没有有效的{self.label}申请，请先发起申请",
                    int(HTTPStatus.CONFLICT),
                )
            provided = re.sub(r"[\s-]+", "", str(code or "")).upper()
            actual = str(cur["pendingCode"]).upper()
            if not CODE_RE.fullmatch(provided) or not hmac.compare_digest(actual, provided):
                raise SecurityBoundaryError(
                    f"{self.error_prefix}_CODE_MISMATCH",
                    "授权验证码不匹配，请核对本次申请的验证码",
                    int(HTTPStatus.FORBIDDEN),
                )
            now_ms = int(self.wall_clock() * 1000)
            exp_ms = self._normalize_ttl_hours(ttl_hours, now_ms=now_ms)
            record = {
                "state": "ENABLED",
                "pendingCode": "",
                "pendingCreatedAtMs": None,
                "pendingExpiresAtMs": None,
                "enabledAtMs": now_ms,
                "expiresAtMs": exp_ms,
                "enabledVia": "ssh_approve",
                "updatedAtMs": now_ms,
            }
            return self._write_record(record)

    def revoke_cli(self) -> dict[str, Any]:
        self._require_root_for_cli()
        with self._locked_update():
            return self._write_disabled()
