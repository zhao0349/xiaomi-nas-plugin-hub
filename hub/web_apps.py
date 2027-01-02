"""Custom third-party Docker / local Web app cards, discovery, probe, and signed proxy cookies."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import ssl as ssl
import stat
import threading
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from . import log_utils
from .installer import HubError
from .manifest import RESERVED_FIRST_PARTY_PROJECTION_IDS
from .native_entry import _norm_uid
from .registry import atomic_write_json
from .security import SecurityBoundaryError, derive_domain_key, read_regular_file_bytes
from .web_apps_docker import (
    _DockerUnixHTTPConnection as _DockerUnixHTTPConnection,
    _default_docker_api_get as _default_docker_api_get,
    _is_protected_or_managed_container as _is_protected_or_managed_container,
    _resolve_docker_socket as _resolve_docker_socket,
    discover_docker_candidates as discover_docker_candidates,
)
from .web_apps_icons import (
    _IMAGE_MIME_WHITELIST as _IMAGE_MIME_WHITELIST,
    _ROOT_ASSET_PREFIXES as _ROOT_ASSET_PREFIXES,
    _SAFE_COOKIE_EPOCH_RE as _SAFE_COOKIE_EPOCH_RE,
    DEFAULT_DOCKER_SOCKET_CANDIDATES as DEFAULT_DOCKER_SOCKET_CANDIDATES,
    register_web_app_error,
    DOCKER_ENGINE_API_VERSION as DOCKER_ENGINE_API_VERSION,
    ENTRY_PATH_RE as ENTRY_PATH_RE,
    HUB_RESERVED_PORTS as HUB_RESERVED_PORTS,
    HUB_SELF_APP_ID as HUB_SELF_APP_ID,
    MAX_FAVICON_BYTES as MAX_FAVICON_BYTES,
    MAX_ICON_BASE64_CHARS as MAX_ICON_BASE64_CHARS,
    MAX_ICON_UPLOAD_BYTES as MAX_ICON_UPLOAD_BYTES,
    MAX_PROBE_BODY_BYTES as MAX_PROBE_BODY_BYTES,
    MAX_WEB_APPS as MAX_WEB_APPS,
    MAX_WEB_APPS_FILE_BYTES as MAX_WEB_APPS_FILE_BYTES,
    OPEN_MODES as OPEN_MODES,
    RESERVED_PORTS_CACHE_TTL_SEC as RESERVED_PORTS_CACHE_TTL_SEC,
    SCHEMES as SCHEMES,
    WEB_APP_COOKIE_MAX_CHARS as WEB_APP_COOKIE_MAX_CHARS,
    WEB_APP_COOKIE_PREFIX as WEB_APP_COOKIE_PREFIX,
    WEB_APP_COOKIE_RENEW_THRESHOLD_SEC as WEB_APP_COOKIE_RENEW_THRESHOLD_SEC,
    WEB_APP_COOKIE_TTL_SEC as WEB_APP_COOKIE_TTL_SEC,
    WEB_APP_ID_MAX as WEB_APP_ID_MAX,
    WEB_APP_ID_MIN as WEB_APP_ID_MIN,
    WEB_APP_KEY_PREFIX as WEB_APP_KEY_PREFIX,
    WEB_APP_KEY_RE as WEB_APP_KEY_RE,
    WEB_APP_PRESETS as WEB_APP_PRESETS,
    WEB_APP_SCHEMA_VERSION as WEB_APP_SCHEMA_VERSION,
    WEB_APPS_FILENAME as WEB_APPS_FILENAME,
    WEBAPP_ICONS_DIRNAME as WEBAPP_ICONS_DIRNAME,
    _atomic_write_public_bytes as _atomic_write_public_bytes,
    _decode_icon_base64 as _decode_icon_base64,
    _ensure_safe_dir_chain as _ensure_safe_dir_chain,
    _has_control_chars as _has_control_chars,
    _match_preset as _match_preset,
    _mkdir_mode as _mkdir_mode,
    _png_chunk as _png_chunk,
    _remove_card_icon_files as _remove_card_icon_files,
    _safe_child_path as _safe_child_path,
    _validate_card_dict as _validate_card_dict,
    build_web_app_desktop_launcher as build_web_app_desktop_launcher,
    build_web_app_projection_descriptor as build_web_app_projection_descriptor,
    generate_default_icon_png as generate_default_icon_png,
    json_loads_dict as json_loads_dict,
    load_web_apps_document as load_web_apps_document,
    normalize_entry_path as normalize_entry_path,
    sync_card_icon_to_www as sync_card_icon_to_www,
    validate_png_bytes as validate_png_bytes,
    web_app_id_from_key as web_app_id_from_key,
    web_app_key_valid as web_app_key_valid,
)
from .web_apps_probe import (
    _LoopbackHttpConn as _LoopbackHttpConn,
    _LoopbackHttpsConn as _LoopbackHttpsConn,
    _ProbeHtmlParser as _ProbeHtmlParser,
    _build_loopback_ssl_context as _build_loopback_ssl_context,
    _detect_safe_image_mime as _detect_safe_image_mime,
    _is_safe_svg_bytes as _is_safe_svg_bytes,
    _loopback_fetch_once as _loopback_fetch_once,
    _read_bounded_http_response as _read_bounded_http_response,
    _resolve_same_loopback_redirect as _resolve_same_loopback_redirect,
    _safe_gunzip_bounded as _safe_gunzip_bounded,
    probe_loopback_target as probe_loopback_target,
)


class WebAppError(HubError):
    """Structured error raised for custom Web app store, probe, or validation failures."""


register_web_app_error(WebAppError)

_UNSET = object()
_SYMLINK_FILE_SIG = (-1, -1, -1, -1)
_STALE_FILE_SIG = (-2, -2, -2, -2)
_SYMLINK_DIR_SIG = (-1, -1, -1)


def _freeze_card(card: Mapping[str, Any]) -> Mapping[str, Any]:
    frozen = dict(card)
    target = frozen.get("target")
    if isinstance(target, Mapping):
        frozen["target"] = MappingProxyType(dict(target))
    container = frozen.get("container")
    if isinstance(container, Mapping):
        frozen["container"] = MappingProxyType(dict(container))
    return MappingProxyType(frozen)


def _thaw_card(card: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(card)
    target = out.get("target")
    if isinstance(target, Mapping):
        out["target"] = dict(target)
    container = out.get("container")
    if isinstance(container, Mapping):
        out["container"] = dict(container)
    return out


@dataclass(frozen=True, slots=True)
class _WebAppSnapshot:
    cards_by_key: Mapping[str, Mapping[str, Any]]
    cards_order: tuple[Mapping[str, Any], ...]
    file_signature: tuple[int, int, int, int] | None


@dataclass(frozen=True, slots=True)
class _ReservedPortsSnapshot:
    ports: frozenset[int]
    dir_signature: tuple[int, int, int] | None
    loaded_at: float


class WebAppStore:
    """Thread-safe atomic persistence and HMAC proxy cookie manager for custom Web app cards."""

    def __init__(
        self,
        *,
        hub_root: Path,
        nas_root: Path,
        user_id: str,
        allowed_users: Collection[str] | None = None,
        cookie_secret: bytes | None = None,
        state_dir: Path | None = None,
        registry_path: Path | None = None,
        extra_reserved_ports: Collection[int] = (),
        sync_projections_cb: Callable[[], Any] | None = None,
        reserved_ports_cache_ttl: float = RESERVED_PORTS_CACHE_TTL_SEC,
        logger: logging.Logger | None = None,
    ) -> None:
        self.hub_root = Path(hub_root)
        self.nas_root = Path(nas_root)
        self.user_id = _norm_uid(user_id) or "u10001"
        self.uid_num = self.user_id.lstrip("u") or "10001"
        base_allowed = {_norm_uid(str(u)) for u in (allowed_users or {self.user_id}) if str(u).strip()}
        self.allowed_users = base_allowed or {self.user_id}
        self.state_dir = Path(state_dir) if state_dir is not None else (self.hub_root / "state")
        self.registry_path = Path(registry_path) if registry_path is not None else (self.nas_root / "data" / "plugin" / f"{self.user_id}.list")
        self._extra_reserved_ports = frozenset(int(p) for p in extra_reserved_ports if isinstance(p, int))
        self._sync_projections_cb = sync_projections_cb
        self._logger = logger
        self._lock = threading.RLock()
        self._active_mutations = 0
        self._snapshot: _WebAppSnapshot | None = None
        self._reserved_ports_cache_ttl = max(0.0, float(reserved_ports_cache_ttl))
        self._reserved_ports_lock = threading.Lock()
        self._reserved_ports_snapshot: _ReservedPortsSnapshot | None = None
        key_material = cookie_secret if cookie_secret is not None else secrets.token_bytes(32)
        self._cookie_key = derive_domain_key(key_material, "hub-webapp-proxy-cookie")
        self._try_load_initial_snapshot()
        self.reserved_ports()

    @property
    def db_path(self) -> Path:
        return self.hub_root / WEB_APPS_FILENAME

    @property
    def icons_dir(self) -> Path:
        return self.hub_root / WEBAPP_ICONS_DIRNAME

    def _db_file_signature(self) -> tuple[int, int, int, int] | None:
        if self.hub_root.is_symlink():
            return _SYMLINK_FILE_SIG
        try:
            st = os.lstat(self.db_path)
        except FileNotFoundError:
            return None
        except OSError:
            return _SYMLINK_FILE_SIG
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return _SYMLINK_FILE_SIG
        return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

    def _state_dir_signature(self) -> tuple[int, int, int] | None:
        try:
            st = os.lstat(self.state_dir)
        except FileNotFoundError:
            return None
        except OSError:
            return _SYMLINK_DIR_SIG
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return _SYMLINK_DIR_SIG
        return (st.st_ino, st.st_mtime_ns, st.st_ctime_ns)

    def _publish_snapshot_unlocked(
        self,
        doc: Mapping[str, Any],
        *,
        file_signature: Any = _UNSET,
    ) -> _WebAppSnapshot:
        frozen_cards = tuple(_freeze_card(item) for item in doc["apps"])
        cards_by_key = MappingProxyType({str(card["key"]): card for card in frozen_cards})
        sig = self._db_file_signature() if file_signature is _UNSET else file_signature
        snap = _WebAppSnapshot(
            cards_by_key=cards_by_key,
            cards_order=frozen_cards,
            file_signature=sig,
        )
        self._snapshot = snap
        return snap

    def _refresh_snapshot_from_disk_unlocked(self) -> _WebAppSnapshot:
        sig_before = self._db_file_signature()
        doc = load_web_apps_document(self.hub_root)
        sig_after = self._db_file_signature()
        return self._publish_snapshot_unlocked(
            doc,
            file_signature=sig_after if sig_before == sig_after else sig_before,
        )

    def _try_load_initial_snapshot(self) -> None:
        try:
            with self._lock:
                self._refresh_snapshot_from_disk_unlocked()
        except WebAppError:
            self._snapshot = None

    def _get_snapshot(self) -> _WebAppSnapshot:
        snap = self._snapshot
        if snap is not None:
            if self._active_mutations > 0:
                return snap
            cur_sig = self._db_file_signature()
            if cur_sig == snap.file_signature:
                return snap
            if not self._lock.acquire(blocking=False):
                return snap
            try:
                latest = self._snapshot
                if self._active_mutations > 0 and latest is not None:
                    return latest
                sig_before = self._db_file_signature()
                if latest is not None and sig_before == latest.file_signature:
                    return latest
                return self._refresh_snapshot_from_disk_unlocked()
            finally:
                self._lock.release()

        with self._lock:
            latest = self._snapshot
            sig_before = self._db_file_signature()
            if latest is not None and sig_before == latest.file_signature:
                return latest
            return self._refresh_snapshot_from_disk_unlocked()

    def _scan_reserved_ports_unlocked(self) -> frozenset[int]:
        reserved = set(HUB_RESERVED_PORTS) | set(self._extra_reserved_ports)
        if self.state_dir.is_dir() and not self.state_dir.is_symlink():
            for state_file in sorted(self.state_dir.glob("*.json")):
                if state_file.is_symlink():
                    continue
                try:
                    raw = read_regular_file_bytes(state_file, max_bytes=256 * 1024)
                    state = json_loads_dict(raw)
                    if state.get("managed") is not True:
                        continue
                    manifest = state.get("manifest")
                    if isinstance(manifest, Mapping):
                        port = manifest.get("port")
                        if type(port) is int and 1024 <= port <= 65535:
                            reserved.add(port)
                except (SecurityBoundaryError, ValueError, OSError):
                    continue
        return frozenset(reserved)

    def reserved_ports(self) -> frozenset[int]:
        snap = self._reserved_ports_snapshot
        cur_sig = self._state_dir_signature()
        now = time.monotonic()
        if (
            snap is not None
            and snap.dir_signature == cur_sig
            and (now - snap.loaded_at) < self._reserved_ports_cache_ttl
        ):
            return snap.ports
        with self._reserved_ports_lock:
            snap = self._reserved_ports_snapshot
            sig_before = self._state_dir_signature()
            now = time.monotonic()
            if (
                snap is not None
                and snap.dir_signature == sig_before
                and (now - snap.loaded_at) < self._reserved_ports_cache_ttl
            ):
                return snap.ports
            ports = self._scan_reserved_ports_unlocked()
            sig_after = self._state_dir_signature()
            self._reserved_ports_snapshot = _ReservedPortsSnapshot(
                ports=ports,
                dir_signature=sig_after if sig_before == sig_after else sig_before,
                loaded_at=time.monotonic(),
            )
            return ports

    def _occupied_numeric_ids(self, current_apps: Iterable[Mapping[str, Any]]) -> set[int]:
        used = {HUB_SELF_APP_ID, *RESERVED_FIRST_PARTY_PROJECTION_IDS.values()}
        for app in current_apps:
            if type(app.get("id")) is int:
                used.add(int(app["id"]))
        if self.state_dir.is_dir() and not self.state_dir.is_symlink():
            for state_file in sorted(self.state_dir.glob("*.json")):
                if state_file.is_symlink():
                    continue
                try:
                    raw = read_regular_file_bytes(state_file, max_bytes=256 * 1024)
                    state = json_loads_dict(raw)
                    manifest = state.get("manifest")
                    if isinstance(manifest, Mapping) and type(manifest.get("pluginId")) is int:
                        used.add(int(manifest["pluginId"]))
                except (SecurityBoundaryError, ValueError, OSError):
                    continue
        if self.registry_path.is_file() and not self.registry_path.is_symlink():
            try:
                raw_reg = read_regular_file_bytes(self.registry_path, max_bytes=2 * 1024 * 1024)
                reg = json_loads_dict(raw_reg)
                for entry in reg.values():
                    if isinstance(entry, Mapping):
                        info = entry.get("info")
                        if isinstance(info, Mapping) and type(info.get("id")) is int:
                            used.add(int(info["id"]))
            except (SecurityBoundaryError, ValueError, OSError):
                pass
        return used

    def _allocate_id_unlocked(self, current_apps: list[dict[str, Any]]) -> int:
        if len(current_apps) >= MAX_WEB_APPS:
            raise WebAppError(
                f"自定义 Web 应用卡片已达上限（{MAX_WEB_APPS} 张），请先删除闲置卡片",
                code="WEB_APP_LIMIT_REACHED",
                status_code=409,
            )
        used = self._occupied_numeric_ids(current_apps)
        for cand in range(WEB_APP_ID_MIN, WEB_APP_ID_MAX + 1):
            if cand not in used:
                return cand
        raise WebAppError("12001–12999 原生卡片保留号段已耗尽", code="WEB_APP_LIMIT_REACHED", status_code=409)

    def _validate_payload(
        self,
        payload: Mapping[str, Any],
        *,
        existing_apps: list[dict[str, Any]],
        editing_key: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise WebAppError("请求体必须是 JSON 对象", code="INVALID_REQUEST", status_code=400)
        name_raw = payload.get("name")
        if not isinstance(name_raw, str) or _has_control_chars(name_raw):
            raise WebAppError("应用名称不能为空且不能包含控制字符", code="INVALID_NAME", status_code=400)
        name = name_raw.strip()
        if not (1 <= len(name) <= 40):
            raise WebAppError("应用名称长度须在 1 到 40 个字符之间", code="INVALID_NAME", status_code=400)

        summary_raw = payload.get("summary", "")
        if summary_raw is None:
            summary_raw = ""
        if not isinstance(summary_raw, str) or _has_control_chars(summary_raw):
            raise WebAppError("应用简介包含非法控制字符", code="INVALID_SUMMARY", status_code=400)
        summary = summary_raw.strip()
        if len(summary) > 120:
            raise WebAppError("应用简介不能超过 120 个字符", code="INVALID_SUMMARY", status_code=400)

        target_raw = payload.get("target")
        if not isinstance(target_raw, Mapping):
            raise WebAppError("缺少目标服务配置 target", code="INVALID_TARGET", status_code=400)
        host_raw = target_raw.get("host", "127.0.0.1")
        if host_raw not in (None, "", "127.0.0.1"):
            raise WebAppError("目标主机仅允许回环地址 127.0.0.1", code="SSRF_HOST_FORBIDDEN", status_code=400)
        scheme = target_raw.get("scheme")
        if scheme not in SCHEMES:
            raise WebAppError("目标协议仅支持 http 或 https", code="INVALID_SCHEME", status_code=400)
        port = target_raw.get("port")
        if type(port) is not int or not (1024 <= port <= 65535):
            raise WebAppError("目标端口必须是 1024 到 65535 之间的整数", code="INVALID_PORT", status_code=400)
        if port in self.reserved_ports():
            raise WebAppError(f"端口 {port} 已被系统或托管插件保留占用", code="RESERVED_PORT", status_code=409)
        entry_path = normalize_entry_path(target_raw.get("entryPath", "/"))
        tls_insecure_raw = target_raw.get("tlsInsecure", False)
        if type(tls_insecure_raw) is not bool:
            raise WebAppError("tlsInsecure 必须是布尔值", code="INVALID_TARGET", status_code=400)
        tls_insecure = tls_insecure_raw if scheme == "https" else False

        open_mode = payload.get("openMode")
        if open_mode not in OPEN_MODES:
            raise WebAppError("接入模式必须是 proxy_direct、proxy_rewrite_base 或 redirect", code="INVALID_OPEN_MODE", status_code=400)

        send_forwarded_prefix = payload.get("sendForwardedPrefix", False)
        if type(send_forwarded_prefix) is not bool:
            raise WebAppError("sendForwardedPrefix 必须是布尔值", code="INVALID_REQUEST", status_code=400)
        auto_redirect_on_lan = payload.get("autoRedirectOnLan", True)
        if type(auto_redirect_on_lan) is not bool:
            raise WebAppError("autoRedirectOnLan 必须是布尔值", code="INVALID_REQUEST", status_code=400)
        pinned = payload.get("pinned", True)
        if type(pinned) is not bool:
            raise WebAppError("pinned 必须是布尔值", code="INVALID_REQUEST", status_code=400)

        for other in existing_apps:
            if editing_key is not None and other["key"] == editing_key:
                continue
            ot = other["target"]
            if ot["scheme"] == scheme and ot["port"] == port and ot["entryPath"] == entry_path:
                raise WebAppError(
                    f"已存在指向 {scheme}://127.0.0.1:{port}{entry_path} 的 Web 应用卡片（{other['name']}）",
                    code="WEB_APP_TARGET_CONFLICT",
                    status_code=409,
                )

        container_out: dict[str, Any] | None = None
        if payload.get("container") is not None:
            c_raw = payload.get("container")
            if not isinstance(c_raw, Mapping):
                raise WebAppError("container 字段格式无效", code="INVALID_REQUEST", status_code=400)
            c_name = str(c_raw.get("name") or "").strip()
            c_image = str(c_raw.get("image") or "").strip()
            c_proj_raw = c_raw.get("composeProject")
            c_proj = str(c_proj_raw).strip() if isinstance(c_proj_raw, str) and c_proj_raw.strip() else None
            if any(_has_control_chars(s) for s in (c_name, c_image, c_proj or "")):
                raise WebAppError("容器信息包含非法控制字符", code="INVALID_REQUEST", status_code=400)
            if c_name or c_image or c_proj:
                container_out = {
                    "name": c_name[:128],
                    "image": c_image[:200],
                    "composeProject": c_proj[:128] if c_proj else None,
                }

        return {
            "name": name,
            "summary": summary,
            "target": {
                "host": "127.0.0.1",
                "scheme": scheme,
                "port": port,
                "entryPath": entry_path,
                "tlsInsecure": tls_insecure,
            },
            "openMode": open_mode,
            "sendForwardedPrefix": bool(send_forwarded_prefix),
            "autoRedirectOnLan": bool(auto_redirect_on_lan),
            "container": container_out,
            "pinned": bool(pinned),
        }

    def list_apps(self) -> list[dict[str, Any]]:
        snap = self._get_snapshot()
        return [_thaw_card(item) for item in snap.cards_order]

    def get_app(self, key: str) -> dict[str, Any] | None:
        if not web_app_key_valid(key):
            return None
        snap = self._get_snapshot()
        card = snap.cards_by_key.get(key)
        return _thaw_card(card) if card is not None else None

    def serialize_public_app(self, card: Mapping[str, Any], uid_num: str | None = None) -> dict[str, Any]:
        key = str(card["key"])
        icon_ver = int(card.get("iconVersion") or 1)
        target = dict(card["target"])
        entry_path = str(target.get("entryPath") or "/")
        pinned = bool(card.get("pinned", True))
        eff_uid = (uid_num or self.uid_num).lstrip("u") or self.uid_num
        open_mode = str(card["openMode"])
        return {
            "id": int(card["id"]),
            "key": key,
            "name": str(card["name"]),
            "summary": str(card.get("summary") or ""),
            "target": target,
            "openMode": open_mode,
            "sendForwardedPrefix": bool(card.get("sendForwardedPrefix", False)),
            "autoRedirectOnLan": bool(card.get("autoRedirectOnLan", True)),
            "container": dict(card["container"]) if isinstance(card.get("container"), Mapping) else None,
            "iconVersion": icon_ver,
            "pinned": pinned,
            "iconUrl": f"catalog/webapp-icons/{key}.png?v={icon_ver}",
            "nativeProjectionUrl": f"/plugin/{eff_uid}/{key}/index.html#/" if pinned else None,
            "lanProxyPreviewUrl": f"web-apps/{key}/app{entry_path}" if open_mode != "redirect" else None,
            "createdAt": int(card.get("createdAt") or 0),
            "updatedAt": int(card.get("updatedAt") or 0),
        }

    def _persist_document_with_projection_sync(
        self,
        previous_doc: dict[str, Any],
        next_doc: dict[str, Any],
        *,
        sync_card: dict[str, Any] | None = None,
        icon_bytes: bytes | None = None,
        removed_key: str | None = None,
    ) -> None:
        with self._lock:
            self._active_mutations += 1
            try:
                _mkdir_mode(self.hub_root, 0o755)
                old_icon_bytes: bytes | None = None
                if sync_card is not None and icon_bytes is not None:
                    _mkdir_mode(self.icons_dir, 0o755)
                    icon_file = _safe_child_path(self.icons_dir, f"{sync_card['key']}.png")
                    if icon_file.is_file():
                        old_icon_bytes = read_regular_file_bytes(icon_file, max_bytes=MAX_ICON_UPLOAD_BYTES)
                committed_document = False
                written_sig: tuple[int, int, int, int] | None = None
                try:
                    if sync_card is not None and icon_bytes is not None:
                        _atomic_write_public_bytes(icon_file, icon_bytes, mode=0o644)
                    if sync_card is not None:
                        sync_card_icon_to_www(self.hub_root, self.nas_root, sync_card)
                    atomic_write_json(self.db_path, next_doc, mode=0o600)
                    written_sig = self._db_file_signature()
                    committed_document = True
                    if self._sync_projections_cb is not None:
                        self._sync_projections_cb()
                except Exception:
                    if committed_document:
                        try:
                            atomic_write_json(self.db_path, previous_doc, mode=0o600)
                            rollback_sig = self._db_file_signature()
                            self._publish_snapshot_unlocked(previous_doc, file_signature=rollback_sig)
                        except Exception:
                            pass  # Keep original failure visible; continue restoring the icon.
                    if sync_card is not None:
                        try:
                            if old_icon_bytes is not None:
                                _atomic_write_public_bytes(
                                    _safe_child_path(self.icons_dir, f"{sync_card['key']}.png"),
                                    old_icon_bytes,
                                    mode=0o644,
                                )
                                sync_card_icon_to_www(self.hub_root, self.nas_root, sync_card)
                            elif icon_bytes is not None:
                                _remove_card_icon_files(self.hub_root, self.nas_root, sync_card["key"])
                        except Exception:
                            pass
                    raise

                if self._sync_projections_cb is not None:
                    try:
                        self._refresh_snapshot_from_disk_unlocked()
                    except WebAppError:
                        self._publish_snapshot_unlocked(next_doc, file_signature=_STALE_FILE_SIG)
                else:
                    self._publish_snapshot_unlocked(next_doc, file_signature=written_sig)
                if removed_key:
                    _remove_card_icon_files(self.hub_root, self.nas_root, removed_key)
            finally:
                self._active_mutations -= 1

    def create_app(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            previous_doc = load_web_apps_document(self.hub_root, for_update=True)
            existing = list(previous_doc["apps"])
            clean = self._validate_payload(payload, existing_apps=existing)
            new_id = self._allocate_id_unlocked(existing)
            key = f"{WEB_APP_KEY_PREFIX}{new_id}"
            icon_b64 = payload.get("iconPngBase64")
            icon_bytes = (
                _decode_icon_base64(icon_b64)
                if icon_b64 is not None
                else generate_default_icon_png(clean["name"], key=key)
            )
            now = int(time.time())
            card: dict[str, Any] = {
                "id": new_id,
                "key": key,
                **clean,
                "iconVersion": 1,
                "epoch": secrets.token_hex(16),
                "createdAt": now,
                "updatedAt": now,
            }
            next_doc = {
                "schemaVersion": WEB_APP_SCHEMA_VERSION,
                "apps": [*existing, card],
            }
            self._persist_document_with_projection_sync(
                previous_doc,
                next_doc,
                sync_card=card,
                icon_bytes=icon_bytes,
            )
            if self._logger is not None:
                log_utils.log_event(
                    self._logger,
                    logging.INFO,
                    "web_app_created",
                    web_app_key=key,
                    open_mode=card["openMode"],
                    port=card["target"]["port"],
                    pinned=card["pinned"],
                    persist=True,
                )
            return dict(card)

    def update_app(self, key: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if not web_app_key_valid(key):
            raise WebAppError("无效的自定义 Web 应用卡片标识", code="INVALID_WEB_APP_KEY", status_code=400)
        with self._lock:
            previous_doc = load_web_apps_document(self.hub_root, for_update=True)
            existing = list(previous_doc["apps"])
            idx = next((i for i, item in enumerate(existing) if item["key"] == key), -1)
            if idx < 0:
                raise WebAppError(f"未找到自定义 Web 应用卡片 {key}", code="WEB_APP_NOT_FOUND", status_code=404)
            prev_card = existing[idx]
            merged_input = {
                "name": payload.get("name", prev_card["name"]),
                "summary": payload.get("summary", prev_card["summary"]),
                "target": payload.get("target", prev_card["target"]),
                "openMode": payload.get("openMode", prev_card["openMode"]),
                "sendForwardedPrefix": payload.get("sendForwardedPrefix", prev_card["sendForwardedPrefix"]),
                "autoRedirectOnLan": payload.get("autoRedirectOnLan", prev_card["autoRedirectOnLan"]),
                "container": payload["container"] if "container" in payload else prev_card.get("container"),
                "pinned": payload.get("pinned", prev_card["pinned"]),
            }
            clean = self._validate_payload(merged_input, existing_apps=existing, editing_key=key)

            icon_bytes: bytes | None = None
            icon_ver = int(prev_card.get("iconVersion") or 1)
            if payload.get("iconPngBase64") is not None:
                icon_bytes = _decode_icon_base64(payload.get("iconPngBase64"))
                icon_ver += 1
            elif payload.get("resetIcon") is True:
                icon_bytes = generate_default_icon_png(clean["name"], key=key)
                icon_ver += 1

            now = int(time.time())
            updated_card: dict[str, Any] = {
                "id": prev_card["id"],
                "key": key,
                **clean,
                "iconVersion": icon_ver,
                "epoch": secrets.token_hex(16),
                "createdAt": int(prev_card.get("createdAt") or now),
                "updatedAt": now,
            }
            next_apps = list(existing)
            next_apps[idx] = updated_card
            next_doc = {"schemaVersion": WEB_APP_SCHEMA_VERSION, "apps": next_apps}
            self._persist_document_with_projection_sync(
                previous_doc,
                next_doc,
                sync_card=updated_card,
                icon_bytes=icon_bytes,
            )
            if self._logger is not None:
                log_utils.log_event(
                    self._logger,
                    logging.INFO,
                    "web_app_updated",
                    web_app_key=key,
                    open_mode=updated_card["openMode"],
                    port=updated_card["target"]["port"],
                    pinned=updated_card["pinned"],
                    persist=True,
                )
            return dict(updated_card)

    def set_pinned(self, key: str, pinned: bool) -> dict[str, Any]:
        if not web_app_key_valid(key):
            raise WebAppError("无效的自定义 Web 应用卡片标识", code="INVALID_WEB_APP_KEY", status_code=400)
        if type(pinned) is not bool:
            raise WebAppError("pinned 必须是布尔值", code="INVALID_REQUEST", status_code=400)
        with self._lock:
            previous_doc = load_web_apps_document(self.hub_root, for_update=True)
            existing = list(previous_doc["apps"])
            idx = next((i for i, item in enumerate(existing) if item["key"] == key), -1)
            if idx < 0:
                raise WebAppError(f"未找到自定义 Web 应用卡片 {key}", code="WEB_APP_NOT_FOUND", status_code=404)
            prev_card = existing[idx]
            updated_card = {
                **prev_card,
                "pinned": pinned,
                "epoch": secrets.token_hex(16),
                "updatedAt": int(time.time()),
            }
            next_apps = list(existing)
            next_apps[idx] = updated_card
            next_doc = {"schemaVersion": WEB_APP_SCHEMA_VERSION, "apps": next_apps}
            self._persist_document_with_projection_sync(
                previous_doc,
                next_doc,
                sync_card=updated_card if pinned else None,
            )
            if self._logger is not None:
                log_utils.log_event(
                    self._logger,
                    logging.INFO,
                    "web_app_pin_changed",
                    web_app_key=key,
                    pinned=pinned,
                    persist=True,
                )
            return dict(updated_card)

    def delete_app(self, key: str) -> dict[str, Any]:
        if not web_app_key_valid(key):
            raise WebAppError("无效的自定义 Web 应用卡片标识", code="INVALID_WEB_APP_KEY", status_code=400)
        with self._lock:
            previous_doc = load_web_apps_document(self.hub_root, for_update=True)
            existing = list(previous_doc["apps"])
            idx = next((i for i, item in enumerate(existing) if item["key"] == key), -1)
            if idx < 0:
                raise WebAppError(f"未找到自定义 Web 应用卡片 {key}", code="WEB_APP_NOT_FOUND", status_code=404)
            removed = existing[idx]
            next_apps = [item for item in existing if item["key"] != key]
            next_doc = {"schemaVersion": WEB_APP_SCHEMA_VERSION, "apps": next_apps}
            self._persist_document_with_projection_sync(
                previous_doc,
                next_doc,
                removed_key=key,
            )
            if self._logger is not None:
                log_utils.log_event(
                    self._logger,
                    logging.INFO,
                    "web_app_deleted",
                    web_app_key=key,
                    persist=True,
                )
            return {"deleted": True, "key": key, "id": int(removed["id"])}

    def read_icon_bytes(self, key: str) -> bytes | None:
        if not web_app_key_valid(key):
            return None
        with self._lock:
            card = self.get_app(key)
            if card is None:
                return None
            _mkdir_mode(self.icons_dir, 0o755)
            icon_path = _safe_child_path(self.icons_dir, f"{key}.png")
            if icon_path.is_file():
                try:
                    raw = read_regular_file_bytes(icon_path, max_bytes=MAX_ICON_UPLOAD_BYTES)
                    validate_png_bytes(raw)
                    return raw
                except (SecurityBoundaryError, WebAppError):
                    pass
            generated = generate_default_icon_png(card["name"], key=key)
            _atomic_write_public_bytes(icon_path, generated, mode=0o644)
            return generated

    def _cookie_sig(self, body: str) -> str:
        return hmac.new(self._cookie_key, body.encode("ascii"), hashlib.sha256).hexdigest()

    def mint_cookie_token(
        self,
        user_id: str,
        card: Mapping[str, Any],
        *,
        now: int | None = None,
    ) -> tuple[str, int]:
        owner_u = _norm_uid(user_id)
        if owner_u not in self.allowed_users:
            raise WebAppError("当前账号不在受信任机主白名单中", code="FORBIDDEN", status_code=403)
        issued = int(time.time() if now is None else now)
        expires = issued + WEB_APP_COOKIE_TTL_SEC
        body = f"v1.{issued}.{expires}.{owner_u}.{card['key']}.{card['epoch']}"
        token = f"{body}.{self._cookie_sig(body)}"
        return token, WEB_APP_COOKIE_TTL_SEC

    def verify_cookie_token(
        self,
        token: str | None,
        *,
        expected_key: str,
        expected_owner_u: str,
        require_pinned: bool = True,
        now: int | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        if not isinstance(token, str) or not token or len(token) > WEB_APP_COOKIE_MAX_CHARS or not token.isascii():
            return None, False
        if "." not in token:
            return None, False
        body, sig = token.rsplit(".", 1)
        if not hmac.compare_digest(self._cookie_sig(body), sig):
            return None, False
        parts = body.split(".")
        if len(parts) != 6 or parts[0] != "v1":
            return None, False
        try:
            issued = int(parts[1])
            expires = int(parts[2])
        except ValueError:
            return None, False
        token_owner_u = _norm_uid(parts[3])
        token_key = parts[4]
        token_epoch = parts[5]

        cur_now = int(time.time() if now is None else now)
        if issued > cur_now + 60 or expires <= cur_now:
            return None, False
        if token_owner_u not in self.allowed_users or token_owner_u != _norm_uid(expected_owner_u):
            return None, False
        if token_key != expected_key or not web_app_key_valid(expected_key):
            return None, False

        card = self.get_app(expected_key)
        if card is None or card["openMode"] == "redirect":
            return None, False
        if require_pinned and card["pinned"] is not True:
            return None, False
        if not hmac.compare_digest(str(card["epoch"]), token_epoch):
            return None, False
        needs_renew = (expires - cur_now) < WEB_APP_COOKIE_RENEW_THRESHOLD_SEC
        return card, needs_renew
