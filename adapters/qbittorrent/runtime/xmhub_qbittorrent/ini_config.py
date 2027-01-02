"""qBittorrent INI configuration, PBKDF2 hashing, and managed credential sync."""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
from pathlib import Path
from typing import Any

from shared.plugin_families.downloader.validation import (
    MANAGED_IDLE_IO_PROFILE_VERSION,
    _atomic_write_json_0600_fsync,
    _path_present,
)
from shared.plugin_runtime.security_io import (
    SecurityBoundaryError,
    atomic_write_private_bytes,
    read_private_json,
    read_regular_file_bytes,
)

QB_IDLE_SAVE_PATH = "/var/empty-idle-save"
QB_IDLE_SAVE_TMPFS_SPEC = f"{QB_IDLE_SAVE_PATH}:ro,noexec,nosuid,size=1m"

def _hash_qbittorrent_pbkdf2(password: str) -> str:
    """Hash a qBittorrent v4.2+/v5 WebUI password in Qt `@ByteArray(salt:digest)` PBKDF2-SHA512 format."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha512", password.encode("utf-8"), salt, 100000, dklen=64)
    b64_salt = base64.b64encode(salt).decode("ascii")
    b64_dk = base64.b64encode(dk).decode("ascii")
    return f"@ByteArray({b64_salt}:{b64_dk})"


def _upsert_qbittorrent_ini(existing_text: str, *, password_hash: str | None, username: str = "admin") -> str:
    """Idempotently ensure LegalNotice, WebUI, and idle-IO defaults inside `qBittorrent.conf`."""
    lines = existing_text.splitlines() if existing_text else []
    required_by_section: dict[str, list[tuple[str, str, bool]]] = {
        "BitTorrent": [
            ("Session\\DefaultSavePath", QB_IDLE_SAVE_PATH, True),
            ("Session\\SaveStatisticsInterval", "0", True),
        ],
        "LegalNotice": [("Accepted", "true", True)],
        "Preferences": [
            ("Downloads\\SavePath", QB_IDLE_SAVE_PATH, True),
            ("WebUI\\Address", "*", True),
            ("WebUI\\Port", "18088", True),
            ("WebUI\\ServerDomains", "*", True),
            ("WebUI\\Username", username, True),
        ],
    }
    if password_hash is not None:
        required_by_section["Preferences"].append(
            ("WebUI\\Password_PBKDF2", f'"{password_hash}"', True)
        )

    out_lines: list[str] = []
    cur_section: str | None = None
    seen_sections: set[str] = set()
    seen_keys: dict[str, set[str]] = {sec: set() for sec in required_by_section}

    def _flush_missing(sec: str | None) -> None:
        if sec not in required_by_section:
            return
        for k, val, _force in required_by_section[sec]:
            if k not in seen_keys[sec]:
                out_lines.append(f"{k}={val}")
                seen_keys[sec].add(k)

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]") and len(stripped) > 2:
            _flush_missing(cur_section)
            cur_section = stripped[1:-1].strip()
            seen_sections.add(cur_section)
            out_lines.append(line)
            continue
        if cur_section in required_by_section and "=" in line and not stripped.startswith(("#", ";")):
            key_part, _, _ = line.partition("=")
            key_clean = key_part.strip()
            matched_rule = next(
                (r for r in required_by_section[cur_section] if r[0] == key_clean),
                None,
            )
            if matched_rule is not None:
                seen_keys[cur_section].add(key_clean)
                if matched_rule[2]:
                    out_lines.append(f"{key_clean}={matched_rule[1]}")
                    continue
        out_lines.append(line)

    _flush_missing(cur_section)
    for sec in ("BitTorrent", "LegalNotice", "Preferences"):
        if sec not in seen_sections:
            if out_lines and out_lines[-1].strip():
                out_lines.append("")
            out_lines.append(f"[{sec}]")
            for k, val, _force in required_by_section[sec]:
                out_lines.append(f"{k}={val}")
    return "\n".join(out_lines) + "\n"


def _parse_qbittorrent_ini_kv(ini_text: str) -> dict[str, dict[str, str]]:
    sections: dict[str, dict[str, str]] = {}
    cur_section: str | None = None
    for line in (ini_text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]") and len(stripped) > 2:
            cur_section = stripped[1:-1].strip()
            sections.setdefault(cur_section, {})
            continue
        if cur_section is not None and "=" in line and not stripped.startswith(("#", ";")):
            k, _, v = line.partition("=")
            sections[cur_section][k.strip()] = v.strip()
    return sections


def _qb_password_matches(ini_text: str, password: str) -> bool:
    raw = _parse_qbittorrent_ini_kv(ini_text).get("Preferences", {}).get("WebUI\\Password_PBKDF2", "").strip('"')
    if not raw.startswith("@ByteArray(") or not raw.endswith(")"):
        return False
    try:
        salt_text, digest_text = raw[11:-1].split(":", 1)
        salt = base64.b64decode(salt_text, validate=True)
        digest = base64.b64decode(digest_text, validate=True)
    except (ValueError, UnicodeError):
        return False
    if len(salt) != 16 or len(digest) != 64:
        return False
    expected = hashlib.pbkdf2_hmac("sha512", password.encode("utf-8"), salt, 100000, dklen=64)
    return secrets.compare_digest(digest, expected)


def _has_qbittorrent_idle_io_ini(ini_text: str) -> bool:
    sections = _parse_qbittorrent_ini_kv(ini_text)
    bt = sections.get("BitTorrent", {})
    prefs = sections.get("Preferences", {})
    bt_save = bt.get("Session\\DefaultSavePath", "").rstrip("/")
    pref_save = prefs.get("Downloads\\SavePath")
    return (
        bt_save == QB_IDLE_SAVE_PATH
        and bt.get("Session\\SaveStatisticsInterval") == "0"
        and (pref_save is None or pref_save.rstrip("/") == QB_IDLE_SAVE_PATH)
    )


def probe_qbittorrent_idle_io_hardening(
    *,
    engine_config_dir: Path,
    container: dict[str, Any],
    owned_exists: bool,
    label_ok: bool,
) -> dict[str, Any]:
    del label_ok
    tmpfs_mounts = container.get("tmpfsMounts") if isinstance(container.get("tmpfsMounts"), dict) else {}
    container_hardened = bool(QB_IDLE_SAVE_PATH in tmpfs_mounts)
    cfg_path = engine_config_dir / "qBittorrent" / "qBittorrent.conf"
    config_synced = False
    try:
        if _path_present(cfg_path):
            ini_text = read_regular_file_bytes(cfg_path, max_bytes=256 * 1024).decode("utf-8")
            config_synced = _has_qbittorrent_idle_io_ini(ini_text)
    except (OSError, SecurityBoundaryError, UnicodeDecodeError):
        config_synced = False
    applied = bool(owned_exists and container_hardened and config_synced)
    needs_redeploy = bool(owned_exists and not applied)
    if applied:
        summary = "已启用闲置降唤醒（空 tmpfs 默认路径 + 关闭统计周期写盘）"
    elif needs_redeploy:
        summary = "当前为旧版部署，点击「重新部署受管容器」即可无损启用闲置降唤醒（保留配置与数据）"
    else:
        summary = "首次部署将默认启用闲置降唤醒（只读空 tmpfs 默认路径 + 关闭统计周期写盘）"
    return {
        "profileVersion": MANAGED_IDLE_IO_PROFILE_VERSION,
        "applied": applied,
        "needsRedeploy": needs_redeploy,
        "configSynced": config_synced,
        "containerHardened": container_hardened,
        "summary": summary,
    }


def sync_qbittorrent_managed_credentials(cfg_dir: Path, state_dir: Path, driver: Any) -> None:
    driver_creds = getattr(driver, "credentials_file", None)
    creds_path = driver_creds if isinstance(driver_creds, Path) else (state_dir / "qbittorrent-webui-credentials.json")
    qb_dir = cfg_dir / "qBittorrent"
    qb_conf = qb_dir / "qBittorrent.conf"
    for p in (creds_path, cfg_dir, qb_dir, qb_conf):
        if p.is_symlink():
            raise SecurityBoundaryError("SYMLINK_FORBIDDEN", f"qBittorrent 配置路径不允许为符号链接: {p}")
    qb_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(qb_dir, 0o755)
    except OSError:
        pass

    existing_creds = read_private_json(creds_path, default=None) if _path_present(creds_path) else None
    creds_created = False
    if (
        isinstance(existing_creds, dict)
        and isinstance(existing_creds.get("password"), str)
        and existing_creds["password"].strip()
    ):
        username = str(existing_creds.get("username") or "admin").strip() or "admin"
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in username):
            raise SecurityBoundaryError("INVALID_ENGINE_CREDENTIALS", "已保存的引擎用户名格式无效", 400)
        password = str(existing_creds["password"])
    else:
        username = "admin"
        password = secrets.token_urlsafe(24)
        _atomic_write_json_0600_fsync(
            creds_path,
            {"username": username, "password": password},
        )
        creds_created = True

    existing_ini = qb_conf.read_text(encoding="utf-8") if _path_present(qb_conf) else ""
    pw_hash = (
        _hash_qbittorrent_pbkdf2(password)
        if (creds_created or not _qb_password_matches(existing_ini, password))
        else None
    )
    updated_ini = _upsert_qbittorrent_ini(existing_ini, password_hash=pw_hash, username=username)
    atomic_write_private_bytes(qb_conf, updated_ini.encode("utf-8"), mode=0o600)
