"""Hub-private LAN authentication and compatibility re-exports of shared runtime security primitives.

Hub-private LAN auth (``LoginRateLimiter``, ``BoundedRevocationStore``,
``LanAuthManager``, ``load_or_create_plugin_secret``, ``derive_domain_key``)
remains exclusive to ``hub/security.py``. Plugin-consumed primitives live in
``shared/plugin_runtime/`` and are re-exported here for Hub core and legacy
callers until R2-R6 plugin migrations complete.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os as os
import secrets
import threading
import time
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import Any

from shared.plugin_runtime.http_handler import (
    ORIGIN_SCHEME_RE as ORIGIN_SCHEME_RE,
    ZeroTrustHttpHandlerMixin as ZeroTrustHttpHandlerMixin,
    ZeroTrustPluginRequestHandler as ZeroTrustPluginRequestHandler,
    check_mutation_origin_headers as check_mutation_origin_headers,
)
from shared.plugin_runtime.http_server import (
    ZeroTrustPluginHTTPServer as ZeroTrustPluginHTTPServer,
    _split_dn_tokens as _split_dn_tokens,
    _unescape_dn_value as _unescape_dn_value,
    is_authorized_admin_dn as is_authorized_admin_dn,
    prepare_unix_socket_path as prepare_unix_socket_path,
    reject_overloaded_http_request as reject_overloaded_http_request,
    resolve_socket_gid as resolve_socket_gid,
    sigterm_shutdown_context as sigterm_shutdown_context,
)
from shared.plugin_runtime.sandbox import DataPoolSandbox as DataPoolSandbox
from shared.plugin_runtime.security_io import (
    DEFAULT_CSP as DEFAULT_CSP,
    FORBIDDEN_CONTROL_OR_INVISIBLE_NAME_RE as FORBIDDEN_CONTROL_OR_INVISIBLE_NAME_RE,
    FORBIDDEN_SYSTEM_PREFIXES as FORBIDDEN_SYSTEM_PREFIXES,
    IPV4_THIS_NETWORK as IPV4_THIS_NETWORK,
    IPV6_COMPAT_NETWORK as IPV6_COMPAT_NETWORK,
    IPV6_LOCAL_NAT64_NETWORK as IPV6_LOCAL_NAT64_NETWORK,
    MAX_SUBFOLDER_NAME_CHARS as MAX_SUBFOLDER_NAME_CHARS,
    MAX_SUBFOLDER_NAME_UTF8_BYTES as MAX_SUBFOLDER_NAME_UTF8_BYTES,
    NON_ADMIN_ROLES as NON_ADMIN_ROLES,
    RESERVED_INTERNAL_DIR_NAMES as RESERVED_INTERNAL_DIR_NAMES,
    SAFE_SUBFOLDER_NAME_RE as SAFE_SUBFOLDER_NAME_RE,
    WINDOWS_FORBIDDEN_NAME_CHARS_RE as WINDOWS_FORBIDDEN_NAME_CHARS_RE,
    WINDOWS_RESERVED_DEVICE_NAMES as WINDOWS_RESERVED_DEVICE_NAMES,
    SecurityBoundaryError as SecurityBoundaryError,
    account_in_admin_users as account_in_admin_users,
    atomic_write_private_bytes as atomic_write_private_bytes,
    atomic_write_private_json as atomic_write_private_json,
    ensure_private_dir as ensure_private_dir,
    extract_cookie_value as extract_cookie_value,
    is_forbidden_ssrf_ip as is_forbidden_ssrf_ip,
    leaf_certificate_sha256 as leaf_certificate_sha256,
    load_native_access_and_proxy_token as load_native_access_and_proxy_token,
    normalize_admin_users as normalize_admin_users,
    read_private_json as read_private_json,
    read_regular_file_bytes as read_regular_file_bytes,
    read_stream_with_deadline as read_stream_with_deadline,
    resolve_data_owner_identity as resolve_data_owner_identity,
    resolve_data_owner_ids as resolve_data_owner_ids,
    safe_child_path as safe_child_path,
    unwrap_ip_addresses as unwrap_ip_addresses,
    validate_http_header_part as validate_http_header_part,
    validate_subfolder_name as validate_subfolder_name,
)


def load_or_create_plugin_secret(key_file: Path) -> bytes:
    """Load or create an isolated 32-byte per-plugin HMAC secret key (0600)."""
    if key_file.exists() or key_file.is_symlink():
        raw = read_regular_file_bytes(key_file, max_bytes=4096)
        if len(raw) >= 32:
            return raw[:64]
        raise SecurityBoundaryError(
            "CORRUPTED_SECRET_KEY",
            "插件会话签名密钥文件已损坏或长度不足，系统已拒绝静默重置",
            int(HTTPStatus.SERVICE_UNAVAILABLE),
        )
    secret = secrets.token_bytes(32)
    atomic_write_private_bytes(key_file, secret, mode=0o600)
    return secret


def derive_domain_key(master_material: str | bytes, domain: str) -> bytes:
    raw = (
        master_material.encode("utf-8")
        if isinstance(master_material, str)
        else bytes(master_material)
    )
    return hmac.new(raw, f"xiaomi-nas-plugin-hub:{domain}:v1".encode("utf-8"), hashlib.sha256).digest()



class LoginRateLimiter:
    """Monotonic-clock sliding-window login attempt rate limiter with atomic reservation & global budget."""

    def __init__(
        self,
        max_failures: int = 5,
        window_sec: float = 60.0,
        cooldown_sec: float = 30.0,
        max_buckets: int = 256,
        clock: Callable[[], float] = time.monotonic,
        global_max_failures: int = 20,
        trusted_sources_file: Path | None = None,
        trusted_source_ttl_sec: float = 7 * 24 * 3600.0,
        max_trusted_sources: int = 32,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.max_failures = max_failures
        self.window_sec = window_sec
        self.cooldown_sec = cooldown_sec
        self.max_buckets = max_buckets
        self.clock = clock
        self.global_max_failures = (
            max(int(global_max_failures), int(max_failures))
            if int(global_max_failures) > 0
            else 0
        )
        self.trusted_sources_file = trusted_sources_file
        self.trusted_source_ttl_sec = max(60.0, float(trusted_source_ttl_sec))
        self.max_trusted_sources = max(1, int(max_trusted_sources))
        self.wall_clock = wall_clock
        self._lock = threading.Lock()
        self._buckets: dict[str, tuple[list[tuple[float, int | None]], float]] = {}
        self._global_failures: list[tuple[float, int | None]] = []
        self._global_cooldown_until: float = 0.0
        self._next_reservation_id: int = 1
        self._trusted_bypass_rids: set[int] = set()
        self._trusted_sources: dict[str, int] = {}
        self._load_trusted_sources()

    @staticmethod
    def _trusted_digest(source_id: str) -> str:
        return hashlib.sha256(source_id.encode("utf-8", errors="replace")).hexdigest()

    def _load_trusted_sources(self) -> None:
        if self.trusted_sources_file is None:
            return
        if not self.trusted_sources_file.exists() and not self.trusted_sources_file.is_symlink():
            return
        try:
            raw = read_private_json(self.trusted_sources_file, default=None, max_bytes=65536)
            if not isinstance(raw, dict):
                return
            now_wall = int(self.wall_clock())
            loaded: dict[str, int] = {}
            for k, exp in raw.items():
                if isinstance(k, str) and type(exp) is int and exp >= now_wall:
                    loaded[k] = exp
            self._trusted_sources = loaded
        except Exception:
            self._trusted_sources = {}

    def _prune_trusted_locked(self, now_wall: int) -> None:
        expired = [k for k, exp in self._trusted_sources.items() if exp < now_wall]
        for k in expired:
            self._trusted_sources.pop(k, None)
        while len(self._trusted_sources) > self.max_trusted_sources:
            oldest_key = min(self._trusted_sources, key=lambda k: self._trusted_sources[k])
            self._trusted_sources.pop(oldest_key, None)

    def _persist_trusted_locked(self) -> None:
        if self.trusted_sources_file is None:
            return
        try:
            atomic_write_private_json(
                self.trusted_sources_file,
                dict(self._trusted_sources),
                mode=0o600,
            )
        except Exception:
            pass

    def _prune_window_locked(
        self,
        entries: list[tuple[float, int | None]],
        now: float,
    ) -> list[tuple[float, int | None]]:
        return [(ts, rid) for ts, rid in entries if (now - ts) <= self.window_sec]

    def _trim_after_cooldown_locked(
        self,
        entries: list[tuple[float, int | None]],
        limit: int,
    ) -> list[tuple[float, int | None]]:
        committed = [(ts, rid) for ts, rid in entries if rid is None]
        inflight = [(ts, rid) for ts, rid in entries if rid is not None]
        keep_committed = committed[-(limit - 1) :] if limit > 1 else []
        return keep_committed + inflight

    def _evict_buckets_locked(self, protect_key: str, now: float) -> None:
        if len(self._buckets) <= self.max_buckets:
            return
        expired_keys = [
            k
            for k, (f_list, cd_until) in self._buckets.items()
            if k != protect_key
            and cd_until <= now
            and not any((now - ts) <= self.window_sec for ts, _ in f_list)
        ]
        for ek in expired_keys:
            self._buckets.pop(ek, None)
        while len(self._buckets) > self.max_buckets:
            evict_key = next(
                (
                    k
                    for k, (_f_list, cd_until) in self._buckets.items()
                    if k != protect_key and cd_until <= now
                ),
                None,
            )
            if evict_key is None:
                evict_key = next(
                    (k for k in self._buckets if k != protect_key),
                    next(iter(self._buckets)),
                )
            self._buckets.pop(evict_key, None)

    def try_acquire_scoped(
        self,
        bucket_key: str,
        *,
        source_fingerprint: str | None = None,
    ) -> tuple[bool, int, int, str]:
        """Atomically reserve an attempt slot before slow password hashing, returning rate-limit scope."""
        now = self.clock()
        wall_now = int(self.wall_clock())
        key = (bucket_key or "default")[:128]
        trusted_raw = source_fingerprint if source_fingerprint is not None else key
        trusted_id = self._trusted_digest(trusted_raw)
        with self._lock:
            self._prune_trusted_locked(wall_now)
            is_trusted = self._trusted_sources.get(trusted_id, 0) >= wall_now

            self._global_failures = self._prune_window_locked(self._global_failures, now)
            if self._global_cooldown_until > 0.0 and self._global_cooldown_until <= now:
                self._global_cooldown_until = 0.0
                if self.global_max_failures > 0:
                    self._global_failures = self._trim_after_cooldown_locked(
                        self._global_failures,
                        self.global_max_failures,
                    )

            entry = self._buckets.get(key)
            failures: list[tuple[float, int | None]] = []
            cooldown_until = 0.0
            if entry is not None:
                failures, cooldown_until = entry
                if cooldown_until > now:
                    return False, max(1, int(cooldown_until - now + 0.999)), 0, "source"
                failures = self._prune_window_locked(failures, now)
                if cooldown_until > 0.0:
                    cooldown_until = 0.0
                    failures = self._trim_after_cooldown_locked(failures, self.max_failures)

            if len(failures) >= self.max_failures:
                cooldown_until = max(cooldown_until, now + self.cooldown_sec)
                self._buckets[key] = (failures, cooldown_until)
                return False, max(1, int(cooldown_until - now + 0.999)), 0, "source"

            global_cooldown_active = self._global_cooldown_until > now
            global_budget_full = (
                self.global_max_failures > 0
                and len(self._global_failures) >= self.global_max_failures
            )
            if global_cooldown_active or global_budget_full:
                if not is_trusted:
                    if not global_cooldown_active and global_budget_full:
                        self._global_cooldown_until = max(
                            self._global_cooldown_until,
                            now + self.cooldown_sec,
                        )
                    return (
                        False,
                        max(1, int(self._global_cooldown_until - now + 0.999)),
                        0,
                        "global",
                    )

            res_id = self._next_reservation_id
            self._next_reservation_id += 1
            failures.append((now, res_id))
            if global_cooldown_active or global_budget_full:
                self._trusted_bypass_rids.add(res_id)
            else:
                self._global_failures.append((now, res_id))
            self._buckets.pop(key, None)
            self._buckets[key] = (failures, cooldown_until)
            self._evict_buckets_locked(key, now)
            return True, 0, res_id, ""

    def try_acquire(
        self,
        bucket_key: str,
        *,
        source_fingerprint: str | None = None,
    ) -> tuple[bool, int, int]:
        """Atomically reserve an attempt slot before slow password hashing (prevents parallel bypass)."""
        allowed, retry_after, res_id, _scope = self.try_acquire_scoped(
            bucket_key,
            source_fingerprint=source_fingerprint,
        )
        return allowed, retry_after, res_id

    def commit_failure(self, bucket_key: str, reservation_id: int | None = None) -> int:
        now = self.clock()
        key = (bucket_key or "default")[:128]
        with self._lock:
            self._global_failures = self._prune_window_locked(self._global_failures, now)
            bypassed_global = (
                reservation_id is not None and reservation_id in self._trusted_bypass_rids
            )
            if reservation_id is not None:
                self._trusted_bypass_rids.discard(reservation_id)
            if not bypassed_global:
                if reservation_id is not None and reservation_id > 0:
                    matched_global = False
                    new_global: list[tuple[float, int | None]] = []
                    for ts, rid in self._global_failures:
                        if rid == reservation_id:
                            new_global.append((ts, None))
                            matched_global = True
                        else:
                            new_global.append((ts, rid))
                    if not matched_global:
                        new_global.append((now, None))
                    self._global_failures = new_global
                else:
                    self._global_failures.append((now, None))

                if (
                    self.global_max_failures > 0
                    and len(self._global_failures) >= self.global_max_failures
                ):
                    self._global_cooldown_until = max(
                        self._global_cooldown_until,
                        now + self.cooldown_sec,
                    )

            failures, cooldown_until = self._buckets.get(key, ([], 0.0))
            pruned = self._prune_window_locked(failures, now)
            if reservation_id is not None and reservation_id > 0:
                matched_bucket = False
                new_bucket: list[tuple[float, int | None]] = []
                for ts, rid in pruned:
                    if rid == reservation_id:
                        new_bucket.append((ts, None))
                        matched_bucket = True
                    else:
                        new_bucket.append((ts, rid))
                if not matched_bucket:
                    new_bucket.append((now, None))
                pruned = new_bucket
            else:
                pruned.append((now, None))
            if len(pruned) >= self.max_failures:
                cooldown_until = max(cooldown_until, now + self.cooldown_sec)
            self._buckets.pop(key, None)
            self._buckets[key] = (pruned, cooldown_until)
            self._evict_buckets_locked(key, now)
            effective_cd = max(cooldown_until, self._global_cooldown_until)
            return max(0, int(effective_cd - now + 0.999)) if effective_cd > now else 0

    def release_reservation(self, bucket_key: str, reservation_id: int) -> None:
        if reservation_id <= 0:
            return
        now = self.clock()
        key = (bucket_key or "default")[:128]
        with self._lock:
            self._trusted_bypass_rids.discard(reservation_id)
            self._global_failures = [
                (ts, rid)
                for ts, rid in self._prune_window_locked(self._global_failures, now)
                if rid != reservation_id
            ]
            entry = self._buckets.get(key)
            if entry is not None:
                failures, cooldown_until = entry
                cleaned = [
                    (ts, rid)
                    for ts, rid in self._prune_window_locked(failures, now)
                    if rid != reservation_id
                ]
                if cleaned or cooldown_until > now:
                    self._buckets[key] = (cleaned, cooldown_until)
                else:
                    self._buckets.pop(key, None)

    def check_allowed(self, bucket_key: str) -> tuple[bool, int]:
        now = self.clock()
        key = (bucket_key or "default")[:128]
        with self._lock:
            self._global_failures = self._prune_window_locked(self._global_failures, now)
            if self._global_cooldown_until > now:
                return False, max(1, int(self._global_cooldown_until - now + 0.999))
            entry = self._buckets.get(key)
            if entry is None:
                return True, 0
            failures, cooldown_until = entry
            if cooldown_until > now:
                return False, max(1, int(cooldown_until - now + 0.999))
            pruned = self._prune_window_locked(failures, now)
            if pruned:
                self._buckets[key] = (pruned, 0.0)
            else:
                self._buckets.pop(key, None)
            return True, 0

    def record_failure(self, bucket_key: str) -> int:
        return self.commit_failure(bucket_key, None)

    def record_success(
        self,
        bucket_key: str,
        reservation_id: int | None = None,
        *,
        source_fingerprint: str | None = None,
    ) -> None:
        key = (bucket_key or "default")[:128]
        wall_now = int(self.wall_clock())
        trusted_raw = source_fingerprint if source_fingerprint is not None else key
        trusted_id = self._trusted_digest(trusted_raw)
        with self._lock:
            self._buckets.pop(key, None)
            if reservation_id is not None and reservation_id > 0:
                self._trusted_bypass_rids.discard(reservation_id)
                self._global_failures = [
                    (ts, rid)
                    for ts, rid in self._global_failures
                    if rid != reservation_id
                ]
            self._trusted_sources.pop(trusted_id, None)
            self._trusted_sources[trusted_id] = wall_now + int(self.trusted_source_ttl_sec)
            self._prune_trusted_locked(wall_now)
            self._persist_trusted_locked()


def _extract_token_epoch(token: str) -> int:
    if "." not in token:
        return 0
    body = token.rsplit(".", 1)[0]
    parts = body.split(".")
    if len(parts) == 5 and parts[3].isdigit():
        return int(parts[3])
    return 0


class BoundedRevocationStore:
    """Bounded, optionally 0600-persisted session token revocation store."""

    def __init__(
        self,
        max_entries: int = 1024,
        backing_file: Path | None = None,
        wall_clock: Callable[[], float] = time.time,
        on_overflow: Callable[[], int | None] | None = None,
        epoch_provider: Callable[[], int] | None = None,
    ) -> None:
        self.max_entries = max_entries
        self.backing_file = backing_file
        self.wall_clock = wall_clock
        self._on_overflow = on_overflow
        self._epoch_provider = epoch_provider
        self._lock = threading.Lock()
        self._entries: dict[str, int] = {}
        self._epoch: int = 0
        self._corrupted = False
        self._load()

    @property
    def epoch(self) -> int:
        if self._epoch_provider is not None:
            return int(self._epoch_provider())
        with self._lock:
            return self._epoch

    @staticmethod
    def _digest(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _load(self) -> None:
        if self.backing_file is None:
            return
        if not self.backing_file.exists() and not self.backing_file.is_symlink():
            return
        try:
            raw = read_private_json(self.backing_file, default=None)
            if not isinstance(raw, dict):
                raise ValueError("revocations file must be a JSON object")
            now = int(self.wall_clock())
            loaded_entries: dict[str, int] = {}
            loaded_epoch = 0
            for k, exp in raw.items():
                if not isinstance(k, str) or type(exp) is not int:
                    raise ValueError("invalid revocation entry")
                if k == "__epoch__":
                    if exp < 0:
                        raise ValueError("invalid revocation epoch")
                    loaded_epoch = exp
                    continue
                if exp >= now:
                    loaded_entries[k] = exp
            self._entries = loaded_entries
            self._epoch = 0 if self._epoch_provider is not None else loaded_epoch
        except Exception:
            self._entries.clear()
            self._epoch = 0
            self._corrupted = True

    def _persist_locked(self) -> None:
        if self._corrupted:
            raise SecurityBoundaryError(
                "REVOCATION_STORE_CORRUPTED",
                "会话吊销状态文件已损坏，系统已锁定并拒绝静默覆盖，请通过宿主机恢复或清理后重试",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )
        if self.backing_file is None:
            return
        payload = dict(self._entries)
        if self._epoch_provider is None and self._epoch > 0:
            payload["__epoch__"] = self._epoch
        try:
            atomic_write_private_json(self.backing_file, payload, mode=0o600)
        except (OSError, SecurityBoundaryError) as exc:
            raise SecurityBoundaryError(
                "REVOCATION_PERSIST_FAILED",
                "会话吊销状态写入安全存储失败，请检查存储状态后重试退出",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            ) from exc

    def _prune_expired_locked(self, now: int) -> None:
        expired = [k for k, exp in self._entries.items() if exp < now]
        for k in expired:
            self._entries.pop(k, None)

    def revoke(self, token: str, expires: int) -> None:
        now = int(self.wall_clock())
        digest = self._digest(token)
        tok_epoch = _extract_token_epoch(token)
        with self._lock:
            self._prune_expired_locked(now)
            cur_epoch = (
                int(self._epoch_provider()) if self._epoch_provider is not None else self._epoch
            )
            if self.max_entries > 0:
                if digest not in self._entries and len(self._entries) >= self.max_entries:
                    bumped: int | None = None
                    if self._on_overflow is not None:
                        try:
                            bumped = self._on_overflow()
                        except (OSError, SecurityBoundaryError) as exc:
                            raise SecurityBoundaryError(
                                "REVOCATION_PERSIST_FAILED",
                                "会话吊销状态写入安全存储失败，请检查存储状态后重试退出",
                                int(HTTPStatus.SERVICE_UNAVAILABLE),
                            ) from exc
                    if self._epoch_provider is not None:
                        next_epoch = int(self._epoch_provider())
                    else:
                        next_epoch = max(
                            self._epoch + 1,
                            bumped if isinstance(bumped, int) else 0,
                        )
                    self._epoch = next_epoch
                    cur_epoch = next_epoch
                    self._entries.clear()
                if tok_epoch >= cur_epoch:
                    self._entries[digest] = int(expires)
            self._persist_locked()

    def require_healthy(self) -> None:
        with self._lock:
            if self._corrupted:
                raise SecurityBoundaryError(
                    "REVOCATION_STATE_CORRUPTED",
                    "会话吊销状态损坏，无法建立新会话；请通过 SSH 检查安全状态后重试。",
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                )

    def is_revoked(self, token: str) -> bool:
        return self.is_digest_revoked(self._digest(token), _extract_token_epoch(token))

    def is_digest_revoked(self, digest: str, tok_epoch: int) -> bool:
        """Check a signed child grant without carrying its parent bearer token."""
        now = int(self.wall_clock())
        with self._lock:
            if self._corrupted:
                return True
            self._prune_expired_locked(now)
            cur_epoch = (
                int(self._epoch_provider()) if self._epoch_provider is not None else self._epoch
            )
            if cur_epoch > 0 and tok_epoch < cur_epoch:
                return True
            return digest in self._entries


# ============================================================================
# 4. LAN Password Authentication & Session Epoch Manager
# ============================================================================


class LanAuthManager:
    """Separates session HMAC signing keys from LAN credentials and manages password & sessionEpoch."""

    PBKDF2_ITERATIONS = 200_000
    MAX_CONCURRENT_PBKDF2 = 2
    _PBKDF2_SEMAPHORE = threading.BoundedSemaphore(MAX_CONCURRENT_PBKDF2)

    def __init__(
        self,
        auth_file: Path | None,
        wall_clock: Callable[[], float] = time.time,
        pbkdf2_acquire_timeout_sec: float = 3.0,
    ) -> None:
        self.auth_file = auth_file
        self.wall_clock = wall_clock
        self.pbkdf2_acquire_timeout_sec = pbkdf2_acquire_timeout_sec
        self._lock = threading.Lock()
        self._corrupted_reason: str | None = None
        self._state = self._load_initial_state()

    def _ensure_healthy_locked(self) -> None:
        if self._corrupted_reason:
            raise SecurityBoundaryError(
                "AUTH_CONFIG_CORRUPTED",
                self._corrupted_reason,
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )

    def _load_initial_state(self) -> dict[str, Any]:
        default_state: dict[str, Any] = {
            "passwordHashHex": None,
            "passwordSaltHex": None,
            "sessionEpoch": secrets.randbits(120),
        }
        if self.auth_file is None:
            return default_state

        corrupted_msg = "管理密码记录损坏，请重新设置密码"
        try:
            raw = read_regular_file_bytes(self.auth_file)
        except FileNotFoundError:
            return default_state
        except SecurityBoundaryError as exc:
            if exc.code != "FILE_TOO_LARGE":
                raise
            self._corrupted_reason = corrupted_msg
            return default_state
        except OSError as exc:
            raise SecurityBoundaryError("AUTH_CONFIG_UNAVAILABLE", "暂时无法读取管理密码记录", 503) from exc
        try:
            loaded = json.loads(raw.decode("utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("auth config must be a JSON object")
            required_keys = {
                "passwordHashHex",
                "passwordSaltHex",
            }
            allowed_keys = {
                "passwordHashHex",
                "passwordSaltHex",
                "sessionEpoch",
                "recordSha256",
            }
            if not required_keys.issubset(loaded.keys()) or not set(loaded.keys()).issubset(allowed_keys):
                raise ValueError("auth config schema mismatch")

            pw_hash = loaded["passwordHashHex"]
            pw_salt = loaded["passwordSaltHex"]
            if (pw_hash is None) != (pw_salt is None):
                raise ValueError("incomplete password hash/salt pair")
            if pw_hash is not None:
                if not isinstance(pw_hash, str) or not isinstance(pw_salt, str):
                    raise ValueError("invalid password hash/salt types")
                if len(pw_hash) != 64 or len(bytes.fromhex(pw_hash)) != 32 or len(bytes.fromhex(pw_salt)) < 16:
                    raise ValueError("password hash/salt shorter than minimum")

            session_epoch = loaded.get("sessionEpoch", 0)
            if type(session_epoch) is not int or session_epoch < 0:
                raise ValueError("invalid sessionEpoch")

            merged = dict(default_state)
            merged["passwordHashHex"] = pw_hash.lower() if pw_hash is not None else None
            merged["passwordSaltHex"] = pw_salt
            merged["sessionEpoch"] = session_epoch
            if "recordSha256" in loaded and loaded["recordSha256"] != self._record_digest(merged):
                raise ValueError("password record checksum mismatch")
            return merged
        except (ValueError, RecursionError):
            self._corrupted_reason = corrupted_msg
            return default_state

    @staticmethod
    def _record_digest(state: dict[str, Any]) -> str:
        fields = [state["passwordHashHex"], state["passwordSaltHex"], state["sessionEpoch"]]
        return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode("ascii")).hexdigest()

    def _persist_locked(self, prev_state: dict[str, Any] | None = None) -> None:
        if self.auth_file is None:
            return
        to_save = {
            "passwordHashHex": self._state.get("passwordHashHex"),
            "passwordSaltHex": self._state.get("passwordSaltHex"),
            "sessionEpoch": int(self._state.get("sessionEpoch", 0)),
        }
        to_save["recordSha256"] = self._record_digest(to_save)
        try:
            atomic_write_private_json(self.auth_file, to_save, mode=0o600)
        except (OSError, SecurityBoundaryError) as exc:
            if prev_state is not None:
                self._state = prev_state
            raise SecurityBoundaryError(
                "AUTH_PERSIST_FAILED",
                "无法持久化认证安全配置，已回滚本次安全状态变更",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            ) from exc

    def _derive_pbkdf2_bounded(self, password_text: str, salt_bytes: bytes) -> str:
        """Bound concurrent PBKDF2 hashing to <= 2 threads so 4-core Cortex-A55 keeps headroom for NAS services."""
        if not self._PBKDF2_SEMAPHORE.acquire(timeout=self.pbkdf2_acquire_timeout_sec):
            raise SecurityBoundaryError(
                "AUTH_BUSY",
                "口令安全校验队列繁忙，请稍后重试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
            )
        try:
            return hashlib.pbkdf2_hmac(
                "sha256",
                password_text.encode("utf-8"),
                salt_bytes,
                self.PBKDF2_ITERATIONS,
            ).hex()
        finally:
            self._PBKDF2_SEMAPHORE.release()

    def _verify_password_material(
        self,
        candidate: str,
        pw_hash: str | None,
        pw_salt: str | None,
    ) -> bool:
        if not candidate:
            return False
        if isinstance(pw_hash, str) and isinstance(pw_salt, str) and pw_hash and pw_salt:
            salt_bytes = bytes.fromhex(pw_salt)
            derived = self._derive_pbkdf2_bounded(candidate, salt_bytes)
            return secrets.compare_digest(derived, pw_hash)
        return False

    def refresh_from_disk(self) -> None:
        """Check for missing or damaged credentials when the owner opens the LAN panel."""
        if self.auth_file is None:
            return
        with self._lock:
            self._corrupted_reason = None
            state = self._load_initial_state()
            if not self._state["passwordHashHex"] and not state["passwordHashHex"]:
                # All concurrent first visits must see the same setup generation.
                state["sessionEpoch"] = self._state["sessionEpoch"]
            self._state = state

    def session_guard_snapshot(self) -> tuple[bool, int]:
        """Return (password_setup_required, session_epoch) atomically."""
        with self._lock:
            return not self._state["passwordHashHex"], self._state["sessionEpoch"]

    @property
    def session_epoch(self) -> int:
        with self._lock:
            return int(self._state.get("sessionEpoch", 0))

    def bump_session_epoch(self) -> int:
        """Increment global sessionEpoch and persist to invalidate prior tokens across all channels."""
        with self._lock:
            self._ensure_healthy_locked()
            prev_state = dict(self._state)
            next_epoch = int(self._state.get("sessionEpoch", 0)) + 1
            self._state["sessionEpoch"] = next_epoch
            self._persist_locked(prev_state)
            return next_epoch

    def public_status(self) -> dict[str, Any]:
        with self._lock:
            if self._corrupted_reason:
                return {
                    "customPasswordConfigured": False,
                    "corrupted": True,
                    "error": self._corrupted_reason,
                }
            has_custom_pw = bool(self._state.get("passwordHashHex"))
        return {
            "customPasswordConfigured": has_custom_pw,
        }

    def authenticate_login(self, candidate_secret: str) -> tuple[bool, str]:
        """Verify primary LAN credential. Returns `(ok, error_code)`."""
        with self._lock:
            if not self._state["passwordHashHex"]:
                return False, "PASSWORD_RESET_REQUIRED"
            pw_hash = self._state.get("passwordHashHex")
            pw_salt = self._state.get("passwordSaltHex")
            snap_epoch = int(self._state.get("sessionEpoch", 0))
        if not self._verify_password_material(candidate_secret, pw_hash, pw_salt):
            return False, "INVALID_CREDENTIALS"
        with self._lock:
            if not self._state["passwordHashHex"]:
                return False, "PASSWORD_RESET_REQUIRED"
            if (
                self._state.get("passwordHashHex") != pw_hash
                or self._state.get("passwordSaltHex") != pw_salt
                or int(self._state.get("sessionEpoch", 0)) != snap_epoch
            ):
                return False, "INVALID_CREDENTIALS"
            return True, ""

    @staticmethod
    def validate_new_password(new_password: str) -> None:
        if not isinstance(new_password, str) or len(new_password.strip()) < 12:
            raise SecurityBoundaryError(
                "WEAK_PASSWORD",
                "新密码至少需要 12 个字符",
                int(HTTPStatus.BAD_REQUEST),
            )

    def reset_password(self, new_password: str, *, expected_epoch: int | None = None) -> int:
        self.validate_new_password(new_password)
        with self._lock:
            if expected_epoch is not None and expected_epoch != self._state["sessionEpoch"]:
                raise SecurityBoundaryError("SESSION_EXPIRED", "会话已过期，请刷新页面", int(HTTPStatus.UNAUTHORIZED))
            salt = secrets.token_bytes(16)
            digest = self._derive_pbkdf2_bounded(new_password, salt)
            prev_state = dict(self._state)
            # Recovery may have lost the original epoch. Never reissue an earlier generation.
            epoch = self._state["sessionEpoch"] + 1 if self._state["passwordHashHex"] else secrets.randbits(120)
            self._state.update(passwordSaltHex=salt.hex(), passwordHashHex=digest, sessionEpoch=epoch)
            self._persist_locked(prev_state)
            self._corrupted_reason = None
            return epoch
