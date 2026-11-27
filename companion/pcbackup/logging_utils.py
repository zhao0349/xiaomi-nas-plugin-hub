"""Bounded rotating logging with mandatory token and pairing-bundle redaction."""

from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{4,}", re.IGNORECASE)
_PAIR_BUNDLE_RE = re.compile(r"XMHUB-PAIR-V\d+:[A-Za-z0-9_-]{8,}", re.IGNORECASE)
_KV_RE = re.compile(
    r"(?i)(pairCode|deviceToken|authorization|token|secret)\s*([:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;\"'}\]<]+)"
)


def redact_sensitive_text(text: str) -> str:
    cleaned = _BEARER_RE.sub(r"\1[REDACTED]", text)
    cleaned = _PAIR_BUNDLE_RE.sub("XMHUB-PAIR-V1:[REDACTED]", cleaned)
    cleaned = _KV_RE.sub(r"\1\2[REDACTED]", cleaned)
    return cleaned


class SecretRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = redact_sensitive_text(record.getMessage())
        record.msg = msg
        record.args = ()
        if record.exc_info:
            record.exc_text = redact_sensitive_text(
                logging.Formatter().formatException(record.exc_info)
            )
            record.exc_info = None
        return True


def setup_companion_logger(log_file: Path, *, level: int = logging.INFO) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger_name = f"xiaomi.pcbackup.companion.{abs(hash(str(log_file.resolve())))}"
    logger = logging.getLogger(logger_name)
    logger.setLevel(level)
    logger.propagate = False
    for h in list(logger.handlers):
        logger.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass
    handler = RotatingFileHandler(
        log_file,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setLevel(level)
    handler.addFilter(SecretRedactionFilter())
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(handler)
    return logger


def close_companion_logger(logger: logging.Logger) -> None:
    for h in list(logger.handlers):
        logger.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass


def read_recent_logs(log_file: Path, *, max_lines: int = 200) -> list[str]:
    if log_file.is_symlink() or not log_file.is_file():
        return []
    try:
        lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return [redact_sensitive_text(line) for line in lines[-max_lines:]]
