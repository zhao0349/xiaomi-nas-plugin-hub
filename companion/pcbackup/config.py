"""Persistent companion configuration, pairing bundle parser, and local directory authority."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import secrets
import socket
import stat
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from collections.abc import Callable, Iterator
from urllib.parse import urlparse

from . import PROTOCOL_VERSION
from .paths import LocalPathSecurityError, atomic_write_bytes, canonicalize_directory, ensure_private_dir, is_reparse_or_symlink

SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")

DEFAULT_TEMP_EXCLUDE_PATTERNS: list[str] = [
    "*.tmp",
    "~$*",
    "*.crdownload",
    "*.part",
    "Thumbs.db",
    "desktop.ini",
]


class PairingBundleError(ValueError):
    """Raised when a pairing bundle string is malformed, expired, or insecure."""


def validate_https_nas_url(raw_url: str) -> str:
    cleaned = (raw_url or "").strip().rstrip("/")
    if not cleaned or len(cleaned) > 256 or any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
        raise PairingBundleError("NAS HTTPS 地址格式无效")
    try:
        parsed = urlparse(cleaned)
    except ValueError as exc:
        raise PairingBundleError("NAS HTTPS 地址格式无效") from exc
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
    ):
        raise PairingBundleError("NAS 连接地址必须使用纯 https://host[:port]（禁止明文 HTTP）")
    try:
        port = parsed.port
    except ValueError as exc:
        raise PairingBundleError("NAS 端口无效") from exc
    if port is not None and not (1 <= port <= 65535):
        raise PairingBundleError("NAS 端口超出有效范围")
    if not parsed.hostname:
        raise PairingBundleError("NAS 主机名不能为空")
    return f"https://{parsed.netloc}"


def parse_pairing_bundle(raw_bundle: str) -> dict[str, Any]:
    text = (raw_bundle or "").strip()
    if not text.startswith("XMHUB-PAIR-V1:"):
        raise PairingBundleError("配对串格式无效（应以 XMHUB-PAIR-V1: 开头）")
    b64_part = text.split(":", 1)[1].strip()
    if not b64_part or len(b64_part) > 4096:
        raise PairingBundleError("配对串内容为空或长度异常")
    padded = b64_part + ("=" * (-len(b64_part) % 4))
    try:
        raw_json = base64.urlsafe_b64decode(padded.encode("ascii"))
        doc = json.loads(raw_json.decode("utf-8"))
    except Exception as exc:
        raise PairingBundleError("配对串解码失败，请确认已完整复制") from exc
    if not isinstance(doc, dict):
        raise PairingBundleError("配对串结构无效")
    if doc.get("v") != PROTOCOL_VERSION:
        raise PairingBundleError(f"不支持的配对协议版本: {doc.get('v')!r}")
    nas_url = validate_https_nas_url(str(doc.get("nasUrl") or ""))
    cert_sha = str(doc.get("certSha256") or "").strip().lower()
    if not SHA256_HEX_RE.fullmatch(cert_sha):
        raise PairingBundleError("配对串缺少有效的 64 位 TLS 证书 SHA-256 指纹")
    pair_code = str(doc.get("pairCode") or "").strip()
    if len(pair_code) < 16 or any(ord(c) <= 32 or ord(c) == 127 for c in pair_code):
        raise PairingBundleError("配对串缺少有效的一次性配对凭据")
    expires_at = doc.get("expiresAt")
    if not isinstance(expires_at, int) or isinstance(expires_at, bool):
        raise PairingBundleError("配对串缺少有效过期时间")
    return {
        "v": PROTOCOL_VERSION,
        "nasUrl": nas_url,
        "certSha256": cert_sha,
        "pairCode": pair_code,
        "expiresAt": expires_at,
    }


@dataclass
class AuthorizedSource:
    sourceId: str
    rootPath: str
    label: str
    createdAt: int
    revoked: bool = False

    def is_available(self) -> bool:
        if self.revoked:
            return False
        try:
            p = Path(self.rootPath)
            return p.is_dir() and not is_reparse_or_symlink(p)
        except OSError:
            return False

    def to_heartbeat_metadata(self) -> dict[str, Any]:
        return {
            "sourceId": self.sourceId,
            "displayName": self.label,
            "displayPath": self.rootPath,
            "available": self.is_available(),
            "revoked": self.revoked,
            "updatedAt": int(time.time()),
        }


@dataclass
class CompanionConfig:
    nasUrl: str = ""
    certSha256: str = ""
    deviceId: str = ""
    credentialRevision: str = ""
    deviceName: str = ""
    ownerId: str = ""
    protocolVersion: int = PROTOCOL_VERSION
    authorizedSources: list[AuthorizedSource] = field(default_factory=list)
    localPausedJobs: list[str] = field(default_factory=list)
    globalLocalPaused: bool = False
    filterPatterns: list[str] = field(default_factory=lambda: list(DEFAULT_TEMP_EXCLUDE_PATTERNS))
    autostartEnabled: bool = False
    firstCloseNotified: bool = False

    def resolve_authorized_source(self, source_id: str) -> AuthorizedSource:
        for src in self.authorizedSources:
            if src.sourceId == source_id:
                if src.revoked:
                    raise LocalPathSecurityError("SOURCE_REVOKED", f"目录 {src.label} 在本机已撤销授权")
                return src
        raise LocalPathSecurityError("SOURCE_NOT_AUTHORIZED", f"目录标识 {source_id} 未在本机授权")


@contextlib.contextmanager
def _config_file_lock(config_file: Path) -> Iterator[None]:
    # Use a stable sibling, not the JSON inode that atomic writes replace.
    lock_file = config_file.with_name(config_file.name + ".lock")
    ensure_private_dir(lock_file.parent)
    try:
        lock_stat = lock_file.lstat()
    except FileNotFoundError:
        lock_stat = None
    if lock_stat is not None and (not stat.S_ISREG(lock_stat.st_mode) or is_reparse_or_symlink(lock_file, lock_stat)):
        raise LocalPathSecurityError("SYMLINK_DENIED", f"Refusing symlink configuration lock: {lock_file}")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(lock_file, flags, 0o600)
    try:
        # Windows has no O_NOFOLLOW. Lock the checked regular file, not a
        # different object opened during replacement (including first use).
        opened = os.fstat(fd)
        named = lock_file.lstat()
        if (not stat.S_ISREG(opened.st_mode) or is_reparse_or_symlink(lock_file, named)
                or not os.path.samestat(opened, named)
                or (lock_stat is not None and not os.path.samestat(opened, lock_stat))):
            raise LocalPathSecurityError("PATH_RACE_DETECTED", "配置锁在打开时已变更")
        if os.name == "nt":
            import msvcrt
            # The lock covers one byte at offset zero, even for an empty file.
            # LK_LOCK retries contention for up to ten seconds.
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        # Closing the OS handle releases its lock on both platforms.
        os.close(fd)


class CompanionConfigStore:
    """Atomic JSON persistence for companion settings and local directory authority."""

    def __init__(self, config_file: Path) -> None:
        self.config_file = Path(config_file)
        self._lock = threading.RLock()
        self._revision = self._file_revision()
        self._config = self._load()

    def _file_revision(self) -> tuple[int, int, int] | None:
        try:
            st = self.config_file.stat()
        except FileNotFoundError:
            return None
        return st.st_ino, st.st_mtime_ns, st.st_size

    @property
    def config(self) -> CompanionConfig:
        # The GUI, daemon and CLI share one atomically replaced configuration.
        with self._lock:
            revision = self._file_revision()
            if revision != self._revision:
                self._config = self._load()
                self._revision = revision
            return self._config

    def _default_device_name(self) -> str:
        try:
            name = socket.gethostname().strip()
            if name:
                return name[:80]
        except OSError:
            pass
        return "Windows-PC"

    def _load(self, *, for_edit: bool = False) -> CompanionConfig:
        cfg = CompanionConfig(deviceName=self._default_device_name())
        try:
            st = self.config_file.lstat()
        except FileNotFoundError:
            return cfg  # First-use configuration is the only fallback safe to write.
        except OSError:
            if for_edit:
                raise
            return cfg
        try:
            if not stat.S_ISREG(st.st_mode) or is_reparse_or_symlink(self.config_file, st):
                raise ValueError("本机配置不是常规文件")
            raw = json.loads(self.config_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("本机配置必须是 JSON 对象")
        except (OSError, ValueError):
            if for_edit:
                raise
            return cfg
        cfg.nasUrl = str(raw.get("nasUrl") or "")
        cfg.certSha256 = str(raw.get("certSha256") or "").strip().lower()
        cfg.deviceId = str(raw.get("deviceId") or "")
        cfg.credentialRevision = str(raw.get("credentialRevision") or "")
        cfg.deviceName = str(raw.get("deviceName") or cfg.deviceName)[:80] or cfg.deviceName
        cfg.ownerId = str(raw.get("ownerId") or "")
        cfg.globalLocalPaused = bool(raw.get("globalLocalPaused", False))
        cfg.autostartEnabled = bool(raw.get("autostartEnabled", False))
        cfg.firstCloseNotified = bool(raw.get("firstCloseNotified", False))
        raw_paused = raw.get("localPausedJobs")
        if isinstance(raw_paused, list):
            cfg.localPausedJobs = [str(j) for j in raw_paused if isinstance(j, str) and SAFE_ID_RE.fullmatch(j)]
        raw_pats = raw.get("filterPatterns")
        if isinstance(raw_pats, list):
            cfg.filterPatterns = [str(p).strip()[:64] for p in raw_pats if isinstance(p, str) and p.strip()]
        raw_sources = raw.get("authorizedSources")
        if for_edit and "authorizedSources" in raw and not isinstance(raw_sources, list):
            raise ValueError("本机配置的授权目录列表格式无效")
        if isinstance(raw_sources, list):
            sources: list[AuthorizedSource] = []
            seen: set[str] = set()
            for entry in raw_sources:
                if not isinstance(entry, dict):
                    if for_edit:
                        raise ValueError("本机配置的授权目录记录格式无效")
                    continue
                sid = str(entry.get("sourceId") or "").strip()
                rpath = str(entry.get("rootPath") or "").strip()
                label = str(entry.get("label") or "").strip()[:120]
                if not SAFE_ID_RE.fullmatch(sid) or sid in seen or not rpath:
                    if for_edit:
                        raise ValueError("本机配置的授权目录标识或路径无效")
                    continue
                seen.add(sid)
                sources.append(
                    AuthorizedSource(
                        sourceId=sid,
                        rootPath=rpath,
                        label=label or Path(rpath).name or rpath,
                        createdAt=int(entry.get("createdAt") or 0),
                        revoked=bool(entry.get("revoked", False)),
                    )
                )
            cfg.authorizedSources = sources
        return cfg

    @contextlib.contextmanager
    def edit(self, *, after_commit: Callable[[], None] | None = None) -> Iterator[CompanionConfig]:
        """Serialize a read-modify-write across GUI, daemon and CLI instances."""
        with self._lock, _config_file_lock(self.config_file):
            cfg = self._load(for_edit=True)
            before = asdict(cfg)
            yield cfg
            doc = asdict(cfg)
            if doc != before:
                encoded = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                atomic_write_bytes(self.config_file, encoded, mode=0o600)
            self._config = cfg
            self._revision = self._file_revision()
            if after_commit is not None:
                after_commit()  # Still under the interprocess lock.

    def authorize_directory(self, raw_path: str | Path, *, label: str | None = None) -> AuthorizedSource:
        canonical = canonicalize_directory(raw_path)
        norm_key = os.path.normcase(str(canonical))
        clean_label = (label or "").strip()[:120] or canonical.name or str(canonical)
        with self.edit() as cfg:
            for existing in cfg.authorizedSources:
                if os.path.normcase(existing.rootPath) == norm_key:
                    existing.rootPath = str(canonical)
                    existing.label = clean_label
                    existing.revoked = False
                    return existing
            new_src = AuthorizedSource(
                sourceId=f"src-{secrets.token_hex(6)}",
                rootPath=str(canonical),
                label=clean_label,
                createdAt=int(time.time()),
                revoked=False,
            )
            cfg.authorizedSources.append(new_src)
            return new_src

    def revoke_directory(self, source_id: str) -> AuthorizedSource:
        with self.edit() as cfg:
            for src in cfg.authorizedSources:
                if src.sourceId == source_id:
                    src.revoked = True
                    return src
        raise LocalPathSecurityError("SOURCE_NOT_FOUND", f"未找到已授权目录 {source_id}")

    def resolve_authorized_source(self, source_id: str) -> AuthorizedSource:
        return self.config.resolve_authorized_source(source_id)
