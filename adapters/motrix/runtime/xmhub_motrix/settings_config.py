"""Motrix settings.json idle-IO hardening helpers."""

from __future__ import annotations

import json
import os
from http import HTTPStatus
from pathlib import Path
from typing import Any

from shared.plugin_families.downloader.validation import (
    MANAGED_IDLE_IO_PROFILE_VERSION,
    _path_present,
)
from shared.plugin_runtime.security_io import (
    SecurityBoundaryError,
    atomic_write_private_bytes,
    read_regular_file_bytes,
)

MOTRIX_IDLE_SESSION_SAVE_INTERVAL_SEC = 3600

def _upsert_motrix_settings_json(existing_text: str) -> str:
    """Idempotently set Motrix `engine.sessionSaveInterval` while keeping all user settings intact."""
    cleaned = (existing_text or "").strip()
    if not cleaned:
        doc: dict[str, Any] = {"version": 13, "engine": {}}
    else:
        try:
            parsed = json.loads(cleaned)
        except ValueError as exc:
            raise SecurityBoundaryError(
                "CORRUPTED_ENGINE_CONFIG",
                "Motrix 引擎配置文件 settings.json 格式异常，请先排查后再重新部署",
                int(HTTPStatus.CONFLICT),
            ) from exc
        if not isinstance(parsed, dict):
            raise SecurityBoundaryError(
                "CORRUPTED_ENGINE_CONFIG",
                "Motrix 引擎配置文件 settings.json 结构异常，请先排查后再重新部署",
                int(HTTPStatus.CONFLICT),
            )
        doc = dict(parsed)
    raw_engine = doc.get("engine")
    if raw_engine is None:
        engine: dict[str, Any] = {}
    elif isinstance(raw_engine, dict):
        engine = dict(raw_engine)
    else:
        raise SecurityBoundaryError(
            "CORRUPTED_ENGINE_CONFIG",
            "Motrix 引擎配置字段 engine 类型异常，请先排查后再重新部署",
            int(HTTPStatus.CONFLICT),
        )
    engine["sessionSaveInterval"] = MOTRIX_IDLE_SESSION_SAVE_INTERVAL_SEC
    doc["engine"] = engine
    return json.dumps(doc, ensure_ascii=False, indent=2) + "\n"


def _has_motrix_idle_io_settings(settings_text: str) -> bool:
    cleaned = (settings_text or "").strip()
    if not cleaned:
        return False
    try:
        doc = json.loads(cleaned)
    except ValueError:
        return False
    if not isinstance(doc, dict) or not isinstance(doc.get("engine"), dict):
        return False
    val = doc["engine"].get("sessionSaveInterval")
    return (
        isinstance(val, int)
        and not isinstance(val, bool)
        and val >= MOTRIX_IDLE_SESSION_SAVE_INTERVAL_SEC
    )


def probe_motrix_idle_io_hardening(
    *,
    engine_config_dir: Path,
    container: dict[str, Any],
    owned_exists: bool,
    label_ok: bool,
) -> dict[str, Any]:
    del container
    container_hardened = bool(label_ok)
    cfg_path = engine_config_dir / "settings.json"
    config_synced = False
    try:
        if _path_present(cfg_path):
            settings_text = read_regular_file_bytes(cfg_path, max_bytes=1024 * 1024).decode("utf-8")
            config_synced = _has_motrix_idle_io_settings(settings_text)
    except (OSError, SecurityBoundaryError, UnicodeDecodeError):
        config_synced = False
    applied = bool(owned_exists and container_hardened and config_synced)
    needs_redeploy = bool(owned_exists and not applied)
    if applied:
        summary = "已启用闲置减写盘（aria2 会话保存间隔 3600 秒，保留任务切换与停机刷盘）"
    elif needs_redeploy:
        summary = "当前为旧版部署（默认 15 秒刷盘），点击「重新部署受管容器」即可无损切换（保留配置与数据）"
    else:
        summary = "首次部署将默认调整 aria2 会话保存间隔为 3600 秒以减少闲置 eMMC 写入"
    return {
        "profileVersion": MANAGED_IDLE_IO_PROFILE_VERSION,
        "applied": applied,
        "needsRedeploy": needs_redeploy,
        "configSynced": config_synced,
        "containerHardened": container_hardened,
        "summary": summary,
    }


def sync_motrix_idle_settings(cfg_dir: Path, state_dir: Path, driver: Any) -> None:
    del state_dir, driver
    settings_path = cfg_dir / "settings.json"
    for p in (cfg_dir, settings_path):
        if p.is_symlink():
            raise SecurityBoundaryError("SYMLINK_FORBIDDEN", f"Motrix 配置路径不允许为符号链接: {p}")
    existing_text = (
        read_regular_file_bytes(settings_path, max_bytes=1024 * 1024).decode("utf-8")
        if _path_present(settings_path)
        else ""
    )
    updated = _upsert_motrix_settings_json(existing_text)
    atomic_write_private_bytes(settings_path, updated.encode("utf-8"), mode=0o644)
    try:
        os.chmod(cfg_dir, 0o750)
    except OSError:
        pass
