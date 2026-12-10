"""Hub-owned persistent log locations."""

from __future__ import annotations

from pathlib import Path


DEFAULT_LOG_DIR = Path("/data/plugin/plugin-hub/logs")


def resolve_default_log_dir(root: Path | None = None) -> Path:
    if root is not None:
        resolved_root = Path(root)
        if resolved_root != Path("/"):
            return resolved_root / "data" / "plugin" / "plugin-hub" / "logs"
    return DEFAULT_LOG_DIR
