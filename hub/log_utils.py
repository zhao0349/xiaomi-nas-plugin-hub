"""Zero-dependency structured logging utilities for managed NAS services.

Design goals:
- Stdlib-only so services can vendor this single file via `vendorModules`.
- Dual-tier routing:
  1) All messages >= effective XMHUB_LOG_LEVEL go to stderr with systemd `<N>` priority
     prefixes so `systemd-journald` captures them in volatile `tmpfs` (zero eMMC wear).
  2) Only WARNING+ messages and explicit `persist=True` critical lifecycle events (never
     DEBUG) are written to per-service bounded rotating files under the configured `log_dir`
     (`XMHUB_LOG_DIR` env var or caller `default_log_dir`, 256 KiB * 2 max, 0700 dir / 0600 files).
- Emit-time redaction strips credentials, tokens, cookies, PEM blocks, query strings,
  and control characters while preserving local `/nas/pool0/...` error paths for root SSH
  debugging (Diagnostics v2 export applies a second fail-closed pass that strips pool paths).
"""

from __future__ import annotations

import logging
import os
import re
import stat
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

PERSISTENT_MAX_BYTES = 256 * 1024
PERSISTENT_BACKUP_COUNT = 1
MAX_FIELD_VALUE_CHARS = 160
MAX_LINE_MESSAGE_CHARS = 600
MAX_TRACEBACK_FRAMES = 8
MAX_TRACEBACK_CHARS = 1600
DEDUP_WINDOW_SECONDS = 60.0
DEDUP_MAX_SUPPRESSED_BEFORE_FLUSH = 50

SERVICE_LOG_FILENAMES: dict[str, str] = {
    "hub": "hub.log",
    "hub-restore": "hub-restore.log",
    "boot-restore": "boot-restore.log",
    "hub-update": "hub-update.log",
    "hub-deploy": "hub-deploy.log",
    "devicemanager": "devicemanager.log",
    "dockerctl": "dockerctl.log",
    "qbittorrent": "qbittorrent.log",
    "motrix": "motrix.log",
    "115sync": "115sync.log",
    "aliyundrivesync": "aliyundrivesync.log",
    "webdav": "webdav.log",
    "nvr": "nvr.log",
    "pcbackup": "pcbackup.log",
    "songloft": "songloft.log",
    "micloudbackup": "micloudbackup.log",
}

HUB_OWN_LOG_SERVICES: tuple[str, ...] = ("hub", "hub-update", "hub-deploy")
PLUGIN_LOG_SERVICE_IDS: tuple[str, ...] = (
    "devicemanager",
    "dockerctl",
    "qbittorrent",
    "motrix",
    "115sync",
    "aliyundrivesync",
    "webdav",
    "nvr",
    "pcbackup",
    "songloft",
    "micloudbackup",
)
ALLOWED_PERSISTENT_LOG_FILENAMES: frozenset[str] = frozenset(SERVICE_LOG_FILENAMES.values())

_SERVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_KEY_CLEAN_RE = re.compile(r"[^a-zA-Z0-9_.-]+")

_SYSLOG_PREFIX_BY_LEVEL: dict[int, str] = {
    logging.CRITICAL: "<3>",
    logging.ERROR: "<3>",
    logging.WARNING: "<4>",
    logging.INFO: "<6>",
    logging.DEBUG: "<7>",
}

_LEVEL_ALIASES: dict[str, int] = {
    "CRITICAL": logging.CRITICAL,
    "ERROR": logging.ERROR,
    "WARNING": logging.WARNING,
    "WARN": logging.WARNING,
    "INFO": logging.INFO,
    "DEBUG": logging.DEBUG,
}

_SECRET_FIELD = (
    r"password|passwd|secret|token|cookie|set-cookie|authorization|apikey|api_key|csrf|session|"
    r"refresh_token|access_token|client_secret|app_secret|admin_token|proxy_token|"
    r"pair_?code|device_?token|pairing_?bundle|private_?key|lan_?password"
)
_PEM_HEADER_KEYWORDS = ("private", "ec", "rsa", "openssh", "encrypted", "certificate")
_URL_QUERY_STOP_BEFORE = set(" \t\r\n\"'<>=")
_URL_QUERY_STOP_AFTER = set(" \t\r\n#\"'<>")
_URL_QUERY_REL_PREFIXES = ("/api/", "/plugin/", "/cgi-bin/", "/apps/")
_URL_QUERY_SCHEMES = ("http://", "https://", "rtsp://", "rtsps://")
_PAIR_BUNDLE_RE = re.compile(r"\bXMHUB-PAIR-V\d+:[A-Za-z0-9_-]{8,}", re.IGNORECASE)
_AUTH_SCHEME_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{4,}", re.IGNORECASE)
_INTERNAL_HEADER_VAL_RE = re.compile(
    r"(?i)\b(X-[A-Za-z0-9]{1,24}(?:-[A-Za-z0-9]{1,24}){0,4}-Session|X-Xiaomi-(?:LAN-)?Proxy-Token|X-CSRF-Token|"
    r"Set-Cookie|Cookie|Authorization)\s*([:=]\s*)"
    r"(?:\"[^\"]{0,512}\"|'[^']{0,512}'|(?:[^\"'\r\n,;}\[\]]|\[REDACTED(?:_[A-Z0-9_]+)?\]){1,512})"
)
_SESSION_COOKIE_RE = re.compile(
    r"(?i)\b(xiaomi_[a-z0-9_]*_session\s*=\s*)(?:\[REDACTED(?:_[A-Z0-9_]+)?\]|[^\s;,\"']+)"
)
_URL_CREDS_RE = re.compile(r"\b(https?|ftps?|socks5h?|rtsps?)://[^/\s@]+@", re.IGNORECASE)
_KV_SECRET_RE = re.compile(
    rf"""(?i)(?<![A-Za-z0-9_])(["']?(?:{_SECRET_FIELD})["']?\s*[:=]\s*)(?:"[^"]{{0,512}}"|'[^']{{0,512}}'|(?:\[REDACTED(?:_[A-Z0-9_]+)?\]|[^\s,;\"'}}\]<\[\]])+)"""
)
_TOKEN_PREFIX_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-(?:proj-)?[A-Za-z0-9_-]{20,})\b"
)
_ENV_SECRET_RE = re.compile(
    r"(?i)\b(ADMIN_TOKEN|SESSION_SECRET|GATEWAY_PROXY_TOKEN|REFRESH_TOKEN|ACCESS_TOKEN|"
    r"PRIVATE_KEY|PASSWORD|PASSWD)\s*=\s*(?:\[REDACTED(?:_[A-Z0-9_]+)?\]|[^\s,;\"']+)"
)


def _strip_controls(text: str) -> str:
    replaced = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("\t", " ")
    return "".join(ch for ch in replaced if ord(ch) >= 32 and ord(ch) != 127)


def _redact_pem_blocks(text: str) -> str:
    """Linear-time PEM block redaction without polynomial regex backtracking."""
    lower = text.lower()
    if "-----begin" not in lower:
        return text
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        start = lower.find("-----begin", pos)
        if start < 0:
            out.append(text[pos:])
            break
        hdr_close = lower.find("-----", start + 10)
        if hdr_close < 0 or hdr_close - start > 80:
            out.append(text[pos : start + 10])
            pos = start + 10
            continue
        header_words = set(lower[start + 10 : hdr_close].strip().split())
        if not any(kw in header_words for kw in _PEM_HEADER_KEYWORDS):
            out.append(text[pos : hdr_close + 5])
            pos = hdr_close + 5
            continue
        out.append(text[pos:start])
        out.append("[REDACTED_PEM]")
        end_marker = lower.find("-----end", hdr_close + 5)
        if end_marker < 0:
            pos = n
            break
        end_close = lower.find("-----", end_marker + 8)
        if end_close < 0 or end_close - end_marker > 80:
            pos = end_marker + 8
        else:
            pos = end_close + 5
    return "".join(out)


def _redact_url_queries(text: str) -> str:
    """Linear-time URL/route query string redaction without regex backtracking."""
    if "?" not in text:
        return text
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        q = text.find("?", pos)
        if q < 0:
            out.append(text[pos:])
            break
        left = q
        while left > pos and text[left - 1] not in _URL_QUERY_STOP_BEFORE:
            left -= 1
        prefix = text[left:q].lower()
        is_target = any(s in prefix for s in _URL_QUERY_SCHEMES) or any(
            prefix.startswith(p) for p in _URL_QUERY_REL_PREFIXES
        )
        if not is_target:
            out.append(text[pos : q + 1])
            pos = q + 1
            continue
        right = q + 1
        while right < n and text[right] not in _URL_QUERY_STOP_AFTER:
            right += 1
        if right > q + 1:
            out.append(text[pos : q + 1])
            out.append("[REDACTED]")
            pos = right
        else:
            out.append(text[pos : q + 1])
            pos = q + 1
    return "".join(out)


def redact_secrets(text: str) -> str:
    """Redact credentials, tokens, cookies, PEM material, URL auth, and query strings."""
    if not isinstance(text, str):
        text = str(text)
    if len(text) > 16384:
        text = text[:16384]
    cleaned = _redact_pem_blocks(text)
    cleaned = _PAIR_BUNDLE_RE.sub("XMHUB-PAIR-V1:[REDACTED]", cleaned)
    cleaned = _URL_CREDS_RE.sub(r"\1://[REDACTED]@", cleaned)
    cleaned = _redact_url_queries(cleaned)
    cleaned = _INTERNAL_HEADER_VAL_RE.sub(r"\1\2[REDACTED]", cleaned)
    cleaned = _AUTH_SCHEME_RE.sub(r"\1 [REDACTED]", cleaned)
    cleaned = _SESSION_COOKIE_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _ENV_SECRET_RE.sub(r"\1=[REDACTED]", cleaned)
    cleaned = _TOKEN_PREFIX_RE.sub("[REDACTED_TOKEN]", cleaned)
    return cleaned


def sanitize_inline_text(value: Any, *, max_chars: int = MAX_FIELD_VALUE_CHARS) -> str:
    """Normalize arbitrary values into a redacted single-line bounded string."""
    raw = value if isinstance(value, str) else str(value)
    cleaned = _strip_controls(redact_secrets(raw))
    cleaned = " ".join(cleaned.split())
    if max_chars > 1 and len(cleaned) > max_chars:
        return cleaned[: max_chars - 1] + "…"
    return cleaned


def sanitize_route_path(raw_path: str | None, *, max_chars: int = 160) -> str:
    """Return a query-free, control-char-free request path safe for logging."""
    if not isinstance(raw_path, str) or not raw_path:
        return "/"
    no_ctrl = _strip_controls(raw_path)
    try:
        parsed_path = urlsplit(no_ctrl).path or "/"
    except ValueError:
        parsed_path = no_ctrl.split("?", 1)[0].split("#", 1)[0] or "/"
    cleaned = sanitize_inline_text(parsed_path, max_chars=max_chars)
    return cleaned or "/"


def resolve_log_level(level: str | int | None = None) -> int:
    """Resolve effective log level from explicit argument, XMHUB_LOG_LEVEL, or INFO default."""
    if isinstance(level, int) and not isinstance(level, bool):
        if level in (logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR, logging.CRITICAL):
            return level
        return logging.INFO
    raw = level if isinstance(level, str) else os.environ.get("XMHUB_LOG_LEVEL", "")
    normalized = str(raw or "").strip().upper()
    return _LEVEL_ALIASES.get(normalized, logging.INFO)


def resolve_log_dir(
    log_dir: Path | None = None,
    *,
    default_log_dir: Path | None = None,
) -> Path | None:
    """Resolve persistent log directory from explicit arg, XMHUB_LOG_DIR env, or caller default."""
    if log_dir is not None:
        return Path(log_dir)
    env_dir = os.environ.get("XMHUB_LOG_DIR")
    if env_dir is not None:
        stripped = env_dir.strip()
        if not stripped or stripped.lower() in ("none", "off", "false", "0"):
            return None
        return Path(stripped)
    if default_log_dir is not None:
        return Path(default_log_dir)
    return None


def _resolve_stop_at(log_dir: Path, *, root: Path | None = None) -> Path | None:
    if root is not None:
        return Path(root)
    parts = log_dir.parts
    if len(parts) >= 4:
        return log_dir.parent.parent.parent
    if len(parts) >= 2:
        return log_dir.parent
    return None


def _is_valid_service_id(service_id: str) -> bool:
    return isinstance(service_id, str) and bool(_SERVICE_ID_RE.fullmatch(service_id))


def _has_symlink_component(target: Path, *, stop_at: Path | None = None) -> bool:
    cur = target
    while True:
        if cur.is_symlink():
            return True
        if stop_at is not None and cur == stop_at:
            return False
        if cur.parent == cur:
            return False
        cur = cur.parent


def _ensure_private_log_dir(log_dir: Path, *, stop_at: Path | None = None) -> Path | None:
    """Ensure log directory exists with 0700 permissions and no symlink traversal."""
    try:
        effective_stop = stop_at if stop_at is not None else _resolve_stop_at(log_dir)
        if _has_symlink_component(log_dir, stop_at=effective_stop):
            return None
        log_dir.mkdir(parents=True, exist_ok=True)
        if _has_symlink_component(log_dir, stop_at=effective_stop):
            return None
        if os.name == "posix":
            os.chmod(log_dir, 0o700)
        resolved = log_dir.resolve()
        if not resolved.is_dir():
            return None
        return resolved
    except OSError:
        return None


def _safe_contained_log_path(resolved_dir: Path, filename: str) -> Path | None:
    if "/" in filename or "\\" in filename or filename in ("", ".", ".."):
        return None
    candidate = resolved_dir / filename
    if candidate.is_symlink():
        return None
    try:
        real_candidate = Path(os.path.realpath(candidate))
        real_dir = Path(os.path.realpath(resolved_dir))
        if real_candidate.parent != real_dir or real_candidate.name != filename:
            return None
    except OSError:
        return None
    return candidate


def _format_traceback_bounded(exc_info: Any) -> tuple[str, str]:
    """Return (single_line_summary, bounded_multiline_trace) after redaction."""
    if not exc_info or not isinstance(exc_info, tuple) or len(exc_info) != 3:
        return "", ""
    exc_type, exc_val, exc_tb = exc_info
    type_name = getattr(exc_type, "__name__", str(exc_type)) if exc_type is not None else "Exception"
    val_text = sanitize_inline_text(str(exc_val) if exc_val is not None else "", max_chars=120)
    summary = f"{type_name}: {val_text}" if val_text else type_name

    try:
        tb_frames = traceback.extract_tb(exc_tb) if exc_tb is not None else []
        if len(tb_frames) > MAX_TRACEBACK_FRAMES:
            tb_frames = tb_frames[-MAX_TRACEBACK_FRAMES:]
        lines = traceback.format_list(tb_frames)
        exc_lines = traceback.format_exception_only(exc_type, exc_val)
        raw_trace = "".join(lines + exc_lines).strip()
    except Exception:
        raw_trace = summary

    safe_lines: list[str] = []
    for raw_line in raw_trace.splitlines():
        cleaned = _strip_controls(redact_secrets(raw_line)).rstrip()
        if cleaned:
            safe_lines.append(cleaned)
    trace_text = "\n".join(safe_lines)
    if len(trace_text) > MAX_TRACEBACK_CHARS:
        trace_text = "…\n" + trace_text[-(MAX_TRACEBACK_CHARS - 2) :]
    return summary, trace_text


class SecretRedactionFilter(logging.Filter):
    """Sanitize control characters, secrets, and exceptions before any handler emits."""

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "_xmhub_redacted", False):
            return True
        try:
            raw_msg = record.getMessage()
        except Exception:
            raw_msg = str(record.msg)
        cleaned = _strip_controls(redact_secrets(raw_msg))
        cleaned = " ".join(cleaned.split())
        if len(cleaned) > MAX_LINE_MESSAGE_CHARS:
            cleaned = cleaned[: MAX_LINE_MESSAGE_CHARS - 1] + "…"
        record.msg = cleaned
        record.args = ()

        if record.exc_info:
            summary, trace = _format_traceback_bounded(record.exc_info)
            record.xmhub_exc_summary = summary  # type: ignore[attr-defined]
            record.xmhub_exc_trace = trace  # type: ignore[attr-defined]
            record.exc_info = None
            record.exc_text = None
        else:
            record.xmhub_exc_summary = ""  # type: ignore[attr-defined]
            record.xmhub_exc_trace = ""  # type: ignore[attr-defined]
        record._xmhub_redacted = True  # type: ignore[attr-defined]
        return True


class JournalStreamHandler(logging.Handler):
    """Emit `<N>[service] ...` lines to stderr for systemd-journald ingestion."""

    def __init__(self, service_id: str, *, stream: Any = None) -> None:
        super().__init__()
        self.service_id = service_id
        self._stream = stream

    def emit(self, record: logging.LogRecord) -> None:
        try:
            stream = self._stream if self._stream is not None else sys.stderr
            if stream is None:
                return
            prefix = _SYSLOG_PREFIX_BY_LEVEL.get(record.levelno, "<6>")
            msg = str(record.msg or "")
            line = f"{prefix}[{self.service_id}] {msg}"
            trace = getattr(record, "xmhub_exc_trace", "")
            if trace:
                trace_prefixed = "\n".join(f"{prefix}[{self.service_id}]   {ln}" for ln in str(trace).splitlines())
                stream.write(line + "\n" + trace_prefixed + "\n")
            else:
                stream.write(line + "\n")
            stream.flush()
        except Exception:
            pass


class SafePersistentRotatingHandler(logging.Handler):
    """Persist only WARNING+ or explicit `persist=True` (>= INFO) entries into `/data` safely."""

    def __init__(
        self,
        service_id: str,
        log_dir: Path,
        *,
        stop_at: Path | None = None,
        max_bytes: int = PERSISTENT_MAX_BYTES,
        dedup_window_sec: float = DEDUP_WINDOW_SECONDS,
    ) -> None:
        super().__init__(level=logging.INFO)
        self.service_id = service_id
        self.filename = SERVICE_LOG_FILENAMES[service_id]
        self.backup_filename = f"{self.filename}.1"
        self.log_dir = Path(log_dir)
        self.stop_at = Path(stop_at) if stop_at is not None else _resolve_stop_at(self.log_dir)
        self.max_bytes = max(4096, int(max_bytes))
        self.dedup_window_sec = max(0.0, float(dedup_window_sec))
        self._io_lock = threading.Lock()
        self._dedup: dict[tuple[str, str], dict[str, Any]] = {}

    def _should_persist(self, record: logging.LogRecord) -> bool:
        if record.levelno < logging.INFO:
            return False
        if record.levelno >= logging.WARNING:
            return True
        return bool(getattr(record, "persist", False))

    def _format_persistent_line(self, record: logging.LogRecord, *, suffix: str = "") -> bytes:
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        level_name = record.levelname or "INFO"
        msg = str(record.msg or "")
        exc_summary = str(getattr(record, "xmhub_exc_summary", "") or "")
        parts = [f"{ts} [{level_name}] [{self.service_id}] {msg}"]
        if exc_summary:
            parts.append(f"exc={sanitize_inline_text(exc_summary, max_chars=180)}")
        if suffix:
            parts.append(suffix)
        line = " ".join(parts) + "\n"
        return line.encode("utf-8", errors="replace")

    def _write_bytes_locked(self, payload: bytes) -> None:
        resolved_dir = _ensure_private_log_dir(self.log_dir, stop_at=self.stop_at)
        if resolved_dir is None:
            return
        log_path = _safe_contained_log_path(resolved_dir, self.filename)
        backup_path = _safe_contained_log_path(resolved_dir, self.backup_filename)
        if log_path is None or backup_path is None:
            return

        flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW

        fd = os.open(log_path, flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return
            if os.name == "posix":
                os.fchmod(fd, 0o600)
            if st.st_size > 0 and st.st_size + len(payload) > self.max_bytes:
                os.close(fd)
                fd = -1
                if backup_path.is_symlink():
                    return
                if os.name == "posix" and log_path.is_symlink():
                    return
                os.replace(log_path, backup_path)
                if os.name == "posix" and backup_path.exists() and not backup_path.is_symlink():
                    os.chmod(backup_path, 0o600)
                fd = os.open(log_path, flags, 0o600)
                st2 = os.fstat(fd)
                if not stat.S_ISREG(st2.st_mode):
                    return
                if os.name == "posix":
                    os.fchmod(fd, 0o600)
            os.write(fd, payload)
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def emit(self, record: logging.LogRecord) -> None:
        if not self._should_persist(record):
            return
        is_explicit_lifecycle = bool(getattr(record, "persist", False))
        event_key = str(getattr(record, "xmhub_event", "") or record.msg[:64])
        exc_key = str(getattr(record, "xmhub_exc_summary", "") or "").split(":", 1)[0]
        dedup_key = (event_key, exc_key)

        try:
            with self._io_lock:
                if not is_explicit_lifecycle and self.dedup_window_sec > 0:
                    now = time.monotonic()
                    state = self._dedup.get(dedup_key)
                    if state is not None and (now - state["window_start"]) < self.dedup_window_sec:
                        state["suppressed"] += 1
                        state["last_record"] = record
                        if state["suppressed"] < DEDUP_MAX_SUPPRESSED_BEFORE_FLUSH:
                            return
                        suppressed = state["suppressed"]
                        state["suppressed"] = 0
                        state["window_start"] = now
                        payload = self._format_persistent_line(record, suffix=f"suppressed={suppressed}")
                        self._write_bytes_locked(payload)
                        return

                    flushed_prefix: bytes | None = None
                    if state is not None and state["suppressed"] > 0:
                        flushed_prefix = self._format_persistent_line(
                            state["last_record"],
                            suffix=f"suppressed={state['suppressed']}",
                        )
                    self._dedup[dedup_key] = {
                        "window_start": now,
                        "suppressed": 0,
                        "last_record": record,
                    }
                    if len(self._dedup) > 64:
                        oldest_key = min(self._dedup.items(), key=lambda kv: kv[1]["window_start"])[0]
                        if oldest_key != dedup_key:
                            self._dedup.pop(oldest_key, None)
                    if flushed_prefix is not None:
                        self._write_bytes_locked(flushed_prefix)

                payload = self._format_persistent_line(record)
                self._write_bytes_locked(payload)
        except OSError:
            pass
        except Exception:
            pass


def _close_handlers(logger: logging.Logger) -> None:
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass


def configure_service_logger(
    service_id: str,
    *,
    log_dir: Path | None = None,
    default_log_dir: Path | None = None,
    root: Path | None = None,
    enable_persistent: bool = True,
    level: str | int | None = None,
    stream: Any = None,
    max_bytes: int = PERSISTENT_MAX_BYTES,
    dedup_window_sec: float = DEDUP_WINDOW_SECONDS,
) -> logging.Logger:
    """Configure an idempotent service logger with journald stderr + safe `/data` persistence."""
    if not _is_valid_service_id(service_id):
        raise ValueError(f"Invalid service_id for logger: {service_id!r}")

    logger_name = f"xmhub.{service_id}"
    logger = logging.getLogger(logger_name)
    _close_handlers(logger)
    effective_level = resolve_log_level(level)
    logger.setLevel(effective_level)
    logger.propagate = False

    redaction_filter = SecretRedactionFilter()

    journal_handler = JournalStreamHandler(service_id, stream=stream)
    journal_handler.setLevel(effective_level)
    journal_handler.addFilter(redaction_filter)
    logger.addHandler(journal_handler)

    resolved_dir = resolve_log_dir(log_dir, default_log_dir=default_log_dir) if enable_persistent else None
    if enable_persistent and resolved_dir is not None and service_id in SERVICE_LOG_FILENAMES:
        stop_at = _resolve_stop_at(resolved_dir, root=root)
        persistent_handler = SafePersistentRotatingHandler(
            service_id,
            resolved_dir,
            stop_at=stop_at,
            max_bytes=max_bytes,
            dedup_window_sec=dedup_window_sec,
        )
        persistent_handler.addFilter(redaction_filter)
        logger.addHandler(persistent_handler)

    return logger


def get_service_logger(
    service_id: str,
    *,
    default_log_dir: Path | None = None,
    root: Path | None = None,
    enable_persistent: bool = True,
) -> logging.Logger:
    """Return a configured service logger, initializing defaults lazily if needed."""
    if not _is_valid_service_id(service_id):
        raise ValueError(f"Invalid service_id for logger: {service_id!r}")
    logger = logging.getLogger(f"xmhub.{service_id}")
    if logger.handlers:
        return logger
    return configure_service_logger(
        service_id,
        default_log_dir=default_log_dir,
        root=root,
        enable_persistent=enable_persistent,
    )


def _format_kv_value(val: Any) -> str:
    if type(val) is bool:
        return "true" if val else "false"
    if type(val) is int:
        return f"{int(val):d}"
    if type(val) is float:
        s = f"{float(val):.3f}"
        return s.rstrip("0").rstrip(".") if "." in s else s
    cleaned = sanitize_inline_text(val, max_chars=MAX_FIELD_VALUE_CHARS)
    if not cleaned:
        return '""'
    if any(ch.isspace() or ch in ('"', "=") for ch in cleaned):
        escaped = cleaned.replace('"', "'")
        return f'"{escaped}"'
    return cleaned


def format_kv_message(event: str, **fields: Any) -> str:
    """Build compact single-line `event=<name> k=v` payload."""
    clean_event = _KEY_CLEAN_RE.sub("_", _strip_controls(str(event or "unknown"))).strip("_") or "event"
    parts = [f"event={clean_event}"]
    for raw_k, raw_v in fields.items():
        if raw_v is None:
            continue
        clean_k = _KEY_CLEAN_RE.sub("_", _strip_controls(str(raw_k))).strip("_")
        if not clean_k:
            continue
        parts.append(f"{clean_k}={_format_kv_value(raw_v)}")
    msg = " ".join(parts)
    if len(msg) > MAX_LINE_MESSAGE_CHARS:
        msg = msg[: MAX_LINE_MESSAGE_CHARS - 1] + "…"
    return msg


def log_event(
    logger: logging.Logger | None,
    level: int,
    event: str,
    *,
    persist: bool = False,
    exc_info: Any = False,
    **fields: Any,
) -> None:
    """Safely emit a structured `event=...` log record without ever raising."""
    if logger is None:
        return
    try:
        clean_event = _KEY_CLEAN_RE.sub("_", _strip_controls(str(event or "event"))).strip("_") or "event"
        msg = format_kv_message(clean_event, **fields)
        safe_msg = msg.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
        logger.log(
            level,
            safe_msg,
            exc_info=exc_info,
            extra={
                "persist": bool(persist) and level >= logging.INFO,
                "xmhub_event": clean_event,
            },
        )
    except Exception:
        pass


def cleanup_service_logs(
    log_dir: Path,
    service_ids: Iterable[str],
    *,
    remove_empty_dir: bool = False,
    stop_at: Path | None = None,
) -> list[str]:
    """Safely delete allowlisted persistent log files (and optional empty dir) without following symlinks."""
    removed: list[str] = []
    target_dir = Path(log_dir)
    effective_stop = stop_at if stop_at is not None else _resolve_stop_at(target_dir)
    if _has_symlink_component(target_dir, stop_at=effective_stop) or not target_dir.is_dir():
        return removed
    try:
        resolved_dir = target_dir.resolve()
    except OSError:
        return removed

    for service_id in service_ids:
        base_name = SERVICE_LOG_FILENAMES.get(service_id)
        if not base_name or base_name not in ALLOWED_PERSISTENT_LOG_FILENAMES:
            continue
        for fname in (base_name, f"{base_name}.1"):
            candidate = resolved_dir / fname
            if candidate.is_symlink():
                continue
            try:
                real_candidate = Path(os.path.realpath(candidate))
                if real_candidate.parent != Path(os.path.realpath(resolved_dir)) or real_candidate.name != fname:
                    continue
                if candidate.is_file():
                    candidate.unlink()
                    removed.append(fname)
            except OSError:
                continue

    if remove_empty_dir:
        try:
            if not target_dir.is_symlink() and target_dir.is_dir() and not any(target_dir.iterdir()):
                target_dir.rmdir()
        except OSError:
            pass
    return removed
