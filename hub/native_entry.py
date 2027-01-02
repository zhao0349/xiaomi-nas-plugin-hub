"""Single native entry, composed after firmware authentication, outside its registry."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import stat
import sys
from html.parser import HTMLParser
from http.cookies import CookieError, SimpleCookie
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, NamedTuple
from collections.abc import Mapping, Sequence
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from shared.plugin_runtime.log_utils import HUB_CORE_LOG_FILENAMES, HUB_OWN_LOG_SERVICES, cleanup_service_logs
from .manifest import (
    LEGACY_V16_MANIFEST_FALLBACKS,
    MAX_PACKAGE_BYTES,
    PLUGIN_ID_RE,
    RESERVED_FIRST_PARTY_PROJECTION_IDS,
    RESERVED_FIRST_PARTY_PROJECTION_KEYS,
    resolve_manifest_bridge,
    resolve_manifest_lan_routing,
    resolve_manifest_lifecycle,
)
from .registry import atomic_write_json
from shared.plugin_runtime.security import SecurityBoundaryError, check_mutation_origin_headers, read_regular_file_bytes, leaf_certificate_sha256
from .version import HUB_VERSION

BASE = PurePosixPath('/data/plugin/plugin-hub')
ACCESS_FILE = Path(BASE / 'native-access.json')


def hub_log_dir(root: Path = Path('/')) -> Path:
    resolved = Path(root)
    if resolved == Path('/'):
        return Path(BASE / 'logs')
    return resolved / 'data' / 'plugin' / 'plugin-hub' / 'logs'


def hub_log_settings_path(root: Path = Path('/')) -> Path:
    """One Hub-owned setting, passed explicitly to managed loggers."""
    return hub_log_dir(root).parent / 'security' / 'log-settings.json'

PROXY_TOKEN_FILE = Path(BASE / 'gateway-proxy-token')
TRUSTED_PUBLIC_KEY_FILE = 'trusted-repository-public.pem'
TRUSTED_PUBLIC_KEY = Path(BASE / TRUSTED_PUBLIC_KEY_FILE)
HUB_CLEAN_SECURITY_FILES = (
    'developer-mode.json',
    'lan-auth.json',
    'revoked-sessions.json',
    'trusted-login-sources.json',
    'log-settings.json',
    'risk-freeze.json',
)
HUB_SESSION_SIGNING_KEY_FILE = 'session-signing.key'
SOCKET = '/run/xiaomi-plugin-hub/http.sock'
API_NAMES = ('plugin_list', 'plugin_control', 'get_app_list', 'get_open_history')
SOURCE = Path(__file__).resolve().parents[1]

DEFAULT_MAX_BODY_BYTES = 65536
ROUTE_MAX_BODY_BYTES: dict[tuple[str | None, str], int] = {
    (None, '/api/install/preview'): MAX_PACKAGE_BYTES,
    (None, '/api/web-apps/create'): 1024 * 1024,
    (None, '/api/web-apps/update'): 1024 * 1024,
}
ALLOWED_BRIDGE_QUERY_KEYS: frozenset[str] = frozenset({
    'target',
    'connectionId',
    'parent',
    'filter',
    'sort',
    'id',
    'jobId',
    'tail',
    'channel',
    'category',
    'q',
    'workbench',
    'mode',
    'tab',
    'seq',
    'clientId',
    'cameraId', 'month', 'date', 'from', 'to',
    'v',
})
MAX_EXTENSION_QUERY_BYTES = 8192
FIRMWARE_QUERY_CREDENTIALS = frozenset({'token', 'stok'})


def _is_valid_gateway_token(token: str) -> bool:
    return len(token) >= 20 and all(0x20 < ord(ch) < 0x7F for ch in token)


def _sanitize_forwarded_query(
    raw_query: str,
    *,
    app_id: str | None = None,
    bridge_cfg: Mapping[str, Any] | None = None,
) -> str:
    if not raw_query:
        return ''
    pairs = parse_qsl(raw_query, keep_blank_values=True)
    if app_id is not None and bridge_cfg is None:
        bridge_cfg = resolve_manifest_bridge(None, app_id=app_id)
    if app_id is not None and not bridge_cfg.get('isLegacyFirstPartyBridge'):
        # page_request has already resolved this app from the installed Unix HTTP entry.
        pairs = [
            (k, v) for k, v in pairs
            if k and not _has_control_chars(k) and k.strip().lower() not in FIRMWARE_QUERY_CREDENTIALS
        ]
    else:
        extra_keys = bridge_cfg.get('extraQueryKeys', frozenset()) if bridge_cfg else frozenset()
        allowed = ALLOWED_BRIDGE_QUERY_KEYS | extra_keys
        pairs = [(k, v) for k, v in pairs if k in allowed]
    return urlencode([(k, v) for k, v in pairs if not _has_control_chars(v)])

# RP05's plugin_control HTTP handler accepts only alphanumeric plugin keys.
NATIVE_PROJECTION_PREFIX = 'xmhub'
NATIVE_PROJECTION_FILE = Path(BASE / 'native-projections.json')
PROJECTION_KEY_TO_APP_ID: dict[str, str] = {
    proj_key: app_id for app_id, proj_key in RESERVED_FIRST_PARTY_PROJECTION_KEYS.items()
}


EXTERNAL_PROJECTION_PATTERN = r'xmhubapp[0-9]+'
WEB_APP_PROJECTION_PATTERN = r'xmhubweb[0-9]+'
WEBAPP_PROXY_SOCKET = '/run/xiaomi-plugin-hub/webapp-proxy.sock'


def socket_bridge_enabled(manifest: Mapping[str, Any]) -> bool:
    pid = manifest.get('id')
    if not isinstance(pid, str) or not PLUGIN_ID_RE.fullmatch(pid):
        return False
    if manifest.get('firstPartySocketBridge') is True:
        return True
    return manifest.get('entry') == {'type': 'unix-http'}


def plugin_socket_path(app_id: str, manifest: Mapping[str, Any] | None = None) -> str:
    if not PLUGIN_ID_RE.fullmatch(app_id):
        raise ValueError('Invalid plugin ID for Unix socket')
    sock = resolve_manifest_bridge(manifest, app_id=app_id)['socketPath']
    if not sock:
        raise ValueError('Invalid plugin ID for Unix socket')
    return sock


def plugin_projection_key(app_id: str, manifest: Mapping[str, Any] | None = None) -> str | None:
    if manifest and manifest.get('id') and manifest.get('id') != app_id:
        return None
    return resolve_manifest_bridge(manifest, app_id=app_id)['projectionKey']


def build_plugin_projection_descriptor(manifest: Mapping[str, Any]) -> dict[str, Any]:
    app_id = str(manifest.get('id') or '').strip()
    bridge_cfg = resolve_manifest_bridge(manifest, app_id=app_id)
    proj_key = bridge_cfg['projectionKey']
    proj_id = bridge_cfg['projectionId'] if bridge_cfg['projectionId'] is not None else manifest.get('pluginId')
    if not proj_key or proj_id is None:
        raise ValueError(f'Unsupported projection plugin id: {app_id!r}')
    name = str(manifest.get('name') or app_id).strip()[:40] or app_id
    version = str(manifest.get('version') or '1.0.0').strip()[:40] or '1.0.0'
    paths_obj = manifest.get('paths') if isinstance(manifest.get('paths'), Mapping) else {}
    icon_name = str(paths_obj.get('iconName') or f'{app_id}.icon').strip() or f'{app_id}.icon'
    port_raw = manifest.get('port')
    port_str = str(port_raw) if isinstance(port_raw, int) and not isinstance(port_raw, bool) else '0'
    reg_obj = manifest.get('registry') if isinstance(manifest.get('registry'), Mapping) else {}
    reg_info = reg_obj.get('info') if isinstance(reg_obj.get('info'), Mapping) else {}
    reg_frontend = reg_obj.get('frontend') if isinstance(reg_obj.get('frontend'), Mapping) else {}
    desc_text = str(
        manifest.get('summary') or reg_info.get('desc') or reg_frontend.get('desc') or name
    ).strip()
    raw_tags = reg_info.get('tags') if isinstance(reg_info.get('tags'), list) else []
    tags = [str(t).strip()[:32] for t in raw_tags if isinstance(t, str) and t.strip()]
    if 'community' not in tags:
        tags.append('community')
    return {
        'status': 'running',
        'install': True,
        'enable': True,
        'upgrade': False,
        'icon': f'/icon/{icon_name}?v={quote(version)}',
        'frontend': {
            'title': name,
            'desc': desc_text[:120],
            'type': 'url',
            'permission': ['admin'],
            'dev_type': [1, 2, 3, 4],
            'url': [{'dev_type': [1, 2, 3, 4], 'url': '/index.html#/'}],
            'sortid': proj_id,
            'widget': [],
        },
        'info': {
            'plugin': proj_key,
            'name': name,
            'id': proj_id,
            'version': version,
            'tags': tags,
            'desc': desc_text[:200],
            'developer': manifest.get('extension', {}).get('author', 'Xiaomi NAS Plugin Hub'),
            'publisher': 'community',
            'system': False,
            'port': port_str,
            'type': 'standard',
            'ext': {'admin': True, **({'packageId': app_id} if manifest.get('entry') else {})},
        },
    }


def _resolve_plugin_proxy_token_file(
    state_dir: Path,
    release_root_posix: str,
    nas_root: Path | None = None,
) -> Path | None:
    if not isinstance(release_root_posix, str) or not re.fullmatch(r'/data/plugin/[a-z0-9-]+', release_root_posix):
        return None
    plugin_dir_name = release_root_posix.removeprefix('/data/plugin/')
    plugins_root: Path | None = None
    if nas_root is not None:
        plugins_root = nas_root / 'data' / 'plugin'
    else:
        norm_tail = tuple(p.lower() for p in state_dir.parts[-4:])
        if len(state_dir.parts) >= 4 and norm_tail == ('data', 'plugin', 'plugin-hub', 'state'):
            plugins_root = state_dir.parents[3] / 'data' / 'plugin'
    if plugins_root is None:
        return None
    plugins_base = os.path.normpath(str(plugins_root))
    plugins_prefix = plugins_base if plugins_base.endswith(os.sep) else plugins_base + os.sep
    token_norm = os.path.normpath(os.path.join(plugins_base, plugin_dir_name, 'gateway-proxy-token'))
    if not token_norm.startswith(plugins_prefix):
        return None
    return Path(token_norm)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _clean_single_line(value: str | None, max_len: int = 256) -> str:
    raw = (value or '').strip()
    if not raw or _has_control_chars(raw):
        return ''
    return raw[:max_len]


def _verify_gateway_origin_headers(
    env: Mapping[str, str],
    method: str,
    *,
    is_app_proxy: bool = False,
) -> tuple[bool, dict[str, str]]:
    raw_host = env.get('HTTP_HOST', '')
    raw_origin = env.get('HTTP_ORIGIN', '')
    raw_sec_site = env.get('HTTP_SEC_FETCH_SITE', '')
    if _has_control_chars(raw_host) or _has_control_chars(raw_origin) or _has_control_chars(raw_sec_site):
        return False, {}

    effective_host = _clean_single_line(raw_host, 255)
    if not effective_host:
        srv_name = _clean_single_line(env.get('SERVER_NAME'), 255)
        srv_port = _clean_single_line(env.get('SERVER_PORT'), 16)
        if srv_name:
            effective_host = (
                f'{srv_name}:{srv_port}'
                if srv_port and srv_port not in ('80', '443')
                else srv_name
            )

    origin = _clean_single_line(raw_origin, 512)
    sec_site = _clean_single_line(raw_sec_site, 64)
    if method == 'POST':
        origin_ok = check_mutation_origin_headers(
            [origin] if origin else [],
            [effective_host] if effective_host else [],
            sec_site,
            allow_app_host_origin=is_app_proxy,
        )
        if not origin_ok:
            return False, {}

    verified_headers: dict[str, str] = {}
    if effective_host:
        verified_headers['Host'] = effective_host
    if origin:
        verified_headers['Origin'] = origin
    if sec_site:
        verified_headers['Sec-Fetch-Site'] = sec_site
    remote_addr = _clean_single_line(env.get('REMOTE_ADDR'), 128)
    if remote_addr:
        verified_headers['X-Real-IP'] = remote_addr
    user_agent = _clean_single_line(env.get('HTTP_USER_AGENT'), 128)
    if user_agent:
        verified_headers['User-Agent'] = user_agent
    return True, verified_headers


def _log_redacted_origin_denial(
    env: Mapping[str, str],
    method: str,
    *,
    is_app_proxy: bool,
) -> None:
    """Emit a single-line, zero-secret stderr diagnostic when gateway rejects a mutating origin."""
    channel = 'app_proxy' if is_app_proxy else 'lan_direct'
    raw_host = env.get('HTTP_HOST', '')
    raw_origin = env.get('HTTP_ORIGIN', '')
    raw_sec = env.get('HTTP_SEC_FETCH_SITE', '')

    if _has_control_chars(raw_host):
        effective_host = ''
        has_host = 'control_chars'
    else:
        effective_host = _clean_single_line(raw_host, 255)
        if not effective_host:
            srv_name = _clean_single_line(env.get('SERVER_NAME'), 255)
            srv_port = _clean_single_line(env.get('SERVER_PORT'), 16)
            if srv_name:
                effective_host = (
                    f'{srv_name}:{srv_port}'
                    if srv_port and srv_port not in ('80', '443')
                    else srv_name
                )
        has_host = 'true' if effective_host else 'false'

    origin_host_match = 'na'
    if _has_control_chars(raw_origin):
        origin_state = 'control_chars'
    else:
        stripped_origin = raw_origin.strip()
        if not stripped_origin:
            origin_state = 'absent'
        elif stripped_origin.lower() == 'null':
            origin_state = 'null'
        else:
            try:
                parsed = urlsplit(stripped_origin)
            except ValueError:
                origin_state = 'malformed'
            else:
                scheme = re.sub(r'[^a-z0-9+.-]', '?', (parsed.scheme or '').lower())[:24]
                if scheme:
                    origin_state = f'scheme={scheme}'
                    if scheme in ('http', 'https') and effective_host and parsed.netloc:
                        origin_host_match = (
                            'true' if parsed.netloc.lower() == effective_host.lower() else 'false'
                        )
                else:
                    origin_state = 'no_scheme'

    if _has_control_chars(raw_sec):
        sec_state = 'control_chars'
    else:
        stripped_sec = raw_sec.strip().lower()
        sec_state = re.sub(r'[^a-z0-9_-]', '?', stripped_sec)[:32] if stripped_sec else 'absent'

    safe_method = re.sub(r'[^A-Z0-9_-]', '?', (method or '').upper())[:16] or 'UNKNOWN'
    try:
        sys.stderr.write(
            f"<4>[native_entry] CROSS_ORIGIN_DENIED channel={channel} method={safe_method} "
            f"origin_state={origin_state} origin_host_match={origin_host_match} "
            f"has_host={has_host} sec_fetch_site={sec_state}\n"
        )
    except OSError:
        pass


def entry_descriptor(version: str = HUB_VERSION) -> dict:
    return {
        'status': 'running', 'install': True, 'enable': True, 'upgrade': False,
        'icon': '/icon/pluginhub.icon?v=2',
        'frontend': {
            'title': '社区插件市场', 'desc': '管理社区插件', 'type': 'url',
            'permission': ['admin'], 'dev_type': [1, 2, 3, 4],
            'url': [{'dev_type': [1, 2, 3, 4], 'url': '/index.html#/'}],
            'sortid': 11002, 'widget': [],
        },
        'info': {
            'plugin': 'pluginhub', 'name': '社区插件市场', 'id': 11002,
            'version': version, 'tags': ['store', 'community'],
            'desc': '安装和管理经过签名验证的社区插件',
            'developer': 'Xiaomi NAS Plugin Hub', 'publisher': 'community',
            'system': False, 'port': '18119', 'type': 'standard',
            'ext': {'admin': True},
        },
    }


def _load_installed_manifests(state_dir: Path | None) -> list[dict[str, Any]]:
    """Load installed plugin manifests from Hub state directory, sorted by plugin ID."""
    if state_dir is None or state_dir.is_symlink() or not state_dir.is_dir():
        return []
    manifests: list[dict[str, Any]] = []
    for st_path in sorted(state_dir.glob('*.json')):
        if st_path.is_symlink() or not st_path.is_file():
            continue
        try:
            raw = read_regular_file_bytes(st_path, max_bytes=262144)
            st_data = json.loads(raw.decode('utf-8'))
        except (OSError, UnicodeDecodeError, ValueError, SecurityBoundaryError):
            continue
        if not isinstance(st_data, dict) or st_data.get('managed') is not True:
            continue
        st_manifest = st_data.get('manifest')
        if isinstance(st_manifest, dict) and isinstance(st_manifest.get('id'), str):
            manifests.append(st_manifest)
    manifests.sort(key=lambda m: str(m.get('id') or ''))
    return manifests


def _derive_media_session_cookie(session_cookie: str, app_id: str) -> str:
    if session_cookie.endswith('_session'):
        return session_cookie[: -len('_session')] + '_media_session'
    if session_cookie:
        return f'{session_cookie}_media'
    safe_id = re.sub(r'[^a-z0-9_]', '_', app_id.lower())
    return f'xiaomi_{safe_id}_media_session'


def render_nginx(
    user_id: str,
    *,
    state_dir: Path | None = None,
    manifests: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    if not re.fullmatch(r'u[0-9]+', user_id):
        raise ValueError('Expected a NAS user ID in u<number> form')
    runtime = f'{BASE}/current/adapters/hub-store'
    blocks = []
    for name in API_NAMES:
        blocks.append(f'''location = /cgi-bin/luci/plugincenter/{name} {{
    include /etc/nginx/fastcgi_params;
    fastcgi_param PATH_INFO /plugincenter/{name};
    fastcgi_param SCRIPT_FILENAME {runtime}/native-api.cgi;
    fastcgi_param NAS_AUTH_METHOD "3";
    fastcgi_param NAS_SET_USER "0";
    fastcgi_pass unix:/var/run/fcgi.sock;
}}''')
    keys_alt = '|'.join((
        'pluginhub',
        *RESERVED_FIRST_PARTY_PROJECTION_KEYS.values(),
        EXTERNAL_PROJECTION_PATTERN,
        WEB_APP_PROJECTION_PATTERN,
    ))
    installed_manifests = (
        sorted(
            (dict(m) for m in manifests if isinstance(m, Mapping)),
            key=lambda m: str(m.get('id') or ''),
        )
        if manifests is not None
        else _load_installed_manifests(state_dir)
    )
    extra_timeout_routes: list[tuple[str, int]] = []
    for manifest in installed_manifests:
        app_id = str(manifest.get('id') or '').strip()
        if not app_id or not PLUGIN_ID_RE.fullmatch(app_id):
            continue
        bridge = resolve_manifest_bridge(manifest, app_id=app_id)
        lan = resolve_manifest_lan_routing(manifest, app_id=app_id)
        proj_key = bridge.get('projectionKey') if isinstance(bridge, dict) else None
        prefix_alt = (
            f'pluginhub/apps/{app_id}|{proj_key}'
            if isinstance(proj_key, str) and proj_key
            else f'pluginhub/apps/{app_id}'
        )
        media_relay = lan.get('mediaRelay') if isinstance(lan, dict) else None
        socket_path = bridge.get('socketPath') if isinstance(bridge, dict) else None
        if isinstance(media_relay, dict) and isinstance(socket_path, str) and socket_path:
            path_prefix = str(media_relay.get('pathPrefix') or '')
            if path_prefix.startswith('/') and path_prefix.endswith('/'):
                var_prefix = re.sub(r'[^a-z0-9_]', '_', app_id.lower())
                sess_cookie = str(bridge.get('sessionCookie') or '')
                media_cookie = _derive_media_session_cookie(sess_cookie, app_id)
                # This include lives in server context. Do not rely on an http-level map
                # being present in the firmware. Pass only headers needed for playback.
                escaped_prefix = re.escape(path_prefix).replace(r'\-', '-')
                blocks.append(f'''location ~ ^/plugin/u?{user_id[1:]}/(?:{prefix_alt}){escaped_prefix} {{
    set ${var_prefix}_upgrade "";
    set ${var_prefix}_connection close;
    if ($http_upgrade ~* ^websocket$) {{ set ${var_prefix}_upgrade websocket; set ${var_prefix}_connection upgrade; }}
    proxy_pass_request_headers off;
    proxy_pass_request_body off;
    proxy_set_header Host localhost;
    proxy_set_header Cookie "{media_cookie}=$cookie_{media_cookie}";
    proxy_set_header Range $http_range;
    proxy_set_header Upgrade ${var_prefix}_upgrade;
    proxy_set_header Connection ${var_prefix}_connection;
    proxy_set_header Sec-WebSocket-Key $http_sec_websocket_key;
    proxy_set_header Sec-WebSocket-Version $http_sec_websocket_version;
    proxy_http_version 1.1;
    proxy_buffering off;
    proxy_read_timeout 300s;
    proxy_intercept_errors on;
    error_page 502 504 =403 /__xmhub_{var_prefix}_unavailable;
    proxy_pass http://unix:{socket_path};
}}
location = /__xmhub_{var_prefix}_unavailable {{ internal; return 403; }}''')
        route_timeouts = bridge.get('routeTimeouts') if isinstance(bridge, dict) else None
        if isinstance(route_timeouts, dict):
            for route_path, timeout_sec in sorted(route_timeouts.items()):
                if isinstance(route_path, str) and isinstance(timeout_sec, int) and timeout_sec > 90:
                    escaped_route = re.escape(route_path).replace(r'\-', '-')
                    extra_timeout_routes.append(
                        (f'^/plugin/u?{user_id[1:]}/(?:{prefix_alt}){escaped_route}$', timeout_sec + 15)
                    )
    # Static single reverse-proxy rule for all custom Docker/loopback Web apps (zero reload on CRUD).
    blocks.append(f'''location ~ ^/plugin/u?{user_id[1:]}/xmhubweb[0-9]+/app(?:/|$) {{
    set $xmhub_web_upgrade "";
    set $xmhub_web_connection close;
    if ($http_upgrade ~* ^websocket$) {{ set $xmhub_web_upgrade websocket; set $xmhub_web_connection upgrade; }}
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Upgrade $xmhub_web_upgrade;
    proxy_set_header Connection $xmhub_web_connection;
    proxy_http_version 1.1;
    proxy_buffering off;
    proxy_request_buffering off;
    proxy_read_timeout 3600s;
    proxy_send_timeout 3600s;
    client_max_body_size 0;
    proxy_pass http://unix:{WEBAPP_PROXY_SOCKET};
}}''')
    def page_location(pattern: str, timeout: int, body_limit: str = '12m') -> str:
        return f'''location ~ {pattern} {{
    include /etc/nginx/fastcgi_params;
    fastcgi_param SCRIPT_FILENAME {runtime}/native-page.cgi;
    fastcgi_param NAS_AUTH_METHOD "3";
    fastcgi_param NAS_SET_USER "0";
    fastcgi_read_timeout {timeout}s;
    fastcgi_request_buffering off;
    client_max_body_size {body_limit};
    fastcgi_pass unix:/var/run/fcgi.sock;
}}'''
    blocks.append(page_location(f'^/plugin/u?{user_id[1:]}/pluginhub/api/install/preview$', 300, str(MAX_PACKAGE_BYTES)))
    for pattern, timeout_sec in extra_timeout_routes:
        blocks.append(page_location(pattern, timeout_sec))
    blocks.append(page_location(f'^/plugin/(?:u?{user_id[1:]})/(?:{keys_alt})(?:/.*)?$', 90))
    return '\n\n'.join(blocks) + '\n'


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, host: str, timeout: float = 60, socket_path: str = SOCKET):
        super().__init__(host, timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


def _norm_uid(value: str | None) -> str:
    cleaned = (value or '').strip()
    if re.fullmatch(r'u?[0-9]+', cleaned):
        return f"u{cleaned.lstrip('u')}"
    return cleaned


def _extract_cookie_value(raw_cookie: str | None, cookie_name: str) -> str | None:
    if not raw_cookie or not cookie_name:
        return None
    if any((ord(c) < 32 and c != '\t') or ord(c) == 127 for c in raw_cookie):
        return None
    try:
        parsed = SimpleCookie(raw_cookie)
        morsel = parsed.get(cookie_name)
        if morsel is not None:
            val = morsel.value
            if _has_control_chars(val) or ';' in val:
                return None
            return val
    except CookieError:
        pass
    for segment in raw_cookie.split(';'):
        if '=' not in segment:
            continue
        k, v = segment.split('=', 1)
        if k.strip() != cookie_name:
            continue
        cleaned = v.strip()
        if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
            cleaned = cleaned[1:-1]
        if _has_control_chars(cleaned) or ';' in cleaned:
            return None
        return cleaned
    return None


def _gateway_token_missing_response() -> tuple[int, list, bytes]:
    return (
        503,
        [('Content-Type', 'application/json; charset=utf-8')],
        json.dumps(
            {
                'ok': False,
                'errorCode': 'PLUGIN_GATEWAY_TOKEN_MISSING',
                'error': '插件网关凭证未就绪，请更新或重装该插件',
            },
            ensure_ascii=False,
        ).encode('utf-8'),
    )


def _load_bridged_app_runtime(
    app_id: str,
    owner_u: str,
    state_dir: Path,
    access: dict,
    *,
    proxy_token: str | None = None,
    nas_root: Path | None = None,
    lan_market_prefix: str | None = None,
    require_projected: bool = False,
) -> tuple[dict[str, Any] | None, str | None, tuple[int, list, bytes] | None]:
    if not isinstance(app_id, str) or not PLUGIN_ID_RE.fullmatch(app_id):
        return None, None, (404, [], b'Plugin is not installed')
    state_base = os.path.normpath(str(state_dir))
    state_prefix = state_base if state_base.endswith(os.sep) else state_base + os.sep
    state_norm = os.path.normpath(os.path.join(state_base, f'{app_id}.json'))
    if not state_norm.startswith(state_prefix):
        return None, None, (404, [], b'Plugin is not installed')
    state_file = Path(state_norm)
    if state_file.is_symlink() or not state_file.is_file():
        return None, None, (404, [], b'Plugin is not installed')
    try:
        flags = (
            os.O_RDONLY
            | getattr(os, 'O_NOFOLLOW', 0)
            | getattr(os, 'O_CLOEXEC', 0)
            | getattr(os, 'O_NONBLOCK', 0)
            | getattr(os, 'O_BINARY', 0)
        )
        fd = os.open(state_file, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > 1024 * 1024:
                return None, None, (404, [], b'Plugin is not installed')
            chunks: list[bytes] = []
            remaining = 1024 * 1024 + 1
            while remaining > 0:
                buf = os.read(fd, min(65536, remaining))
                if not buf:
                    break
                chunks.append(buf)
                remaining -= len(buf)
            raw_state = b''.join(chunks)
        finally:
            os.close(fd)
        if len(raw_state) > 1024 * 1024:
            return None, None, (404, [], b'Plugin is not installed')
        state = json.loads(raw_state.decode('utf-8'))
    except (OSError, UnicodeDecodeError, ValueError):
        return None, None, (404, [], b'Plugin is not installed')
    if not isinstance(state, dict):
        return None, None, (404, [], b'Plugin is not installed')
    manifest = state.get('manifest') if isinstance(state.get('manifest'), dict) else {}
    if not state.get('managed') or _norm_uid(str(state.get('userId') or '')) != owner_u or manifest.get('id') != app_id:
        return None, None, (404, [], b'Plugin is not installed')
    if not socket_bridge_enabled(manifest):
        return None, None, (404, [], b'Plugin native socket bridge is not active')
    if require_projected and state.get('nativeProjected') is not True:
        return None, None, (404, [], b'Plugin native entry is not projected')
    paths_obj = manifest.get('paths') if isinstance(manifest.get('paths'), dict) else {}
    raw_rel_root = paths_obj.get('releaseRoot')
    if manifest.get('entry'):
        effective_release_root = f'/data/plugin/{app_id}'
    elif isinstance(raw_rel_root, str) and re.fullmatch(r'/data/plugin/[a-z0-9-]+', raw_rel_root):
        effective_release_root = raw_rel_root
    else:
        effective_release_root = str(
            LEGACY_V16_MANIFEST_FALLBACKS.get(app_id, {}).get('releaseRoot') or f'/data/plugin/{app_id}'
        )
    plugin_tok_file = _resolve_plugin_proxy_token_file(
        state_dir,
        effective_release_root,
        nas_root=nas_root,
    )
    hub_proxy_tok = (
        proxy_token if proxy_token is not None else str(access.get('proxy_token') or '')
    ).strip()
    app_proxy_token: str | None = None
    if plugin_tok_file is not None and (plugin_tok_file.exists() or plugin_tok_file.is_symlink()):
        try:
            plugin_tok = read_regular_file_bytes(plugin_tok_file, max_bytes=4096).decode('utf-8').strip()
        except (OSError, UnicodeDecodeError, SecurityBoundaryError):
            return None, None, _gateway_token_missing_response()
        if not _is_valid_gateway_token(plugin_tok) or (
            hub_proxy_tok
            and secrets.compare_digest(plugin_tok.encode('utf-8'), hub_proxy_tok.encode('utf-8'))
        ):
            return None, None, _gateway_token_missing_response()
        app_proxy_token = plugin_tok
    elif hub_proxy_tok or lan_market_prefix is not None or manifest.get('entry'):
        return None, None, _gateway_token_missing_response()
    return manifest, app_proxy_token, None


def _read_lan_tls_cert_sha256(
    nas_root: Path | None = None,
    *,
    cert_path: Path | None = None,
) -> str | None:
    if cert_path is not None:
        candidate = Path(cert_path)
    elif nas_root is not None:
        candidate = Path(nas_root) / 'data' / 'plugin' / 'plugin-hub' / 'tls' / 'lan-cert.pem'
    else:
        candidate = Path(BASE / 'tls' / 'lan-cert.pem')
    try:
        if candidate.parent.is_symlink() or candidate.is_symlink() or not candidate.is_file():
            return None
        pem_text = read_regular_file_bytes(candidate, max_bytes=65536).decode('utf-8')
        return leaf_certificate_sha256(pem_text)
    except (OSError, UnicodeDecodeError, ValueError, SecurityBoundaryError):
        return None


class _IconLinkFinder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.found = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.found or tag != 'link':
            return
        for name, value in attrs:
            if name == 'rel' and value and 'icon' in value.lower().split():
                self.found = True
                return


def _has_favicon_link(html_bytes: bytes) -> bool:
    if b'icon' not in html_bytes.lower():
        return False
    parser = _IconLinkFinder()
    parser.feed(html_bytes.decode('latin-1'))
    parser.close()
    return parser.found


def _find_head_close_offset(body: bytes) -> int | None:
    lower = body.lower()
    start = 0
    while True:
        idx = lower.find(b'</head', start)
        if idx < 0:
            return None
        pos = idx + 6
        while pos < len(lower) and lower[pos] in b' \t\r\n\f':
            pos += 1
        if pos < len(lower) and lower[pos] == ord('>'):
            return idx
        start = idx + 6


def page_request(
    env: Mapping[str, str],
    stream: BinaryIO,
    access: dict,
    state_dir: Path = Path(BASE / 'state'),
    proxy_token: str | None = None,
    nas_root: Path | None = None,
    *,
    lan_market_prefix: str | None = None,
    companion_auth_mode: bool = False,
    lan_tls_cert_path: Path | None = None,
    lan_tls_port: int = 18443,
) -> tuple[int, list, bytes]:
    # The native CGI supplies USER after firmware authentication. The LAN handler
    # supplies its verified session owner and can proxy only installed child apps.
    account = (env.get('USER') or '').strip()
    allowed_set = {_norm_uid(str(u)) for u in (access.get('allowed_users') or []) if str(u).strip()}
    if not account or _norm_uid(account) not in allowed_set:
        return 403, [('Content-Type', 'text/plain; charset=utf-8')], '此账号不在社区市场白名单中'.encode()
    raw_req_uri = env.get('REQUEST_URI', '/')
    if _has_control_chars(raw_req_uri):
        return 400, [('Content-Type', 'text/plain; charset=utf-8')], b'Invalid request URI'
    try:
        parsed_uri = urlsplit(raw_req_uri)
    except ValueError:
        return 400, [('Content-Type', 'text/plain; charset=utf-8')], b'Invalid request URI'
    path = parsed_uri.path
    if _has_control_chars(path):
        return 400, [('Content-Type', 'text/plain; charset=utf-8')], b'Invalid request URI'
    query = parsed_uri.query or env.get('QUERY_STRING', '')
    owner = str(access['user_id'])
    owner_u = _norm_uid(owner)
    owner_num = owner_u.lstrip('u')
    proj_alt = '|'.join((*RESERVED_FIRST_PARTY_PROJECTION_KEYS.values(), EXTERNAL_PROJECTION_PATTERN, WEB_APP_PROJECTION_PATTERN))
    match = re.fullmatch(
        r'(/plugin/(' + re.escape(owner_u) + '|' + re.escape(owner_num) + r')/(pluginhub|' + proj_alt + r'))(/.*)?',
        path,
    )
    if not match:
        return 404, [], b'Not found'
    base_match = match[1]
    matched_uid = match[2]
    entry_key = match[3]
    subpath = match[4] or '/'
    public_prefix = base_match
    if lan_market_prefix is not None:
        if entry_key != 'pluginhub' or not subpath.startswith('/apps/'):
            return 404, [], b'Not found'
        public_prefix = lan_market_prefix
    market_prefix = public_prefix if entry_key == 'pluginhub' else f'/plugin/{matched_uid}/pluginhub'
    backend_prefix = f'/plugin/{owner_u}/pluginhub'
    socket_path = SOCKET
    session_header = ('HTTP_X_HUB_SESSION', 'X-Hub-Session')
    cookie_name = 'xiaomi_plugin_hub_session'
    app_id: str | None = None
    app_manifest: dict[str, Any] | None = None
    app_proxy_token: str | None = None
    bridge_cfg: dict[str, Any] | None = None
    lan_cfg: dict[str, Any] | None = None
    web_app_card: dict[str, Any] | None = None
    is_web_app = bool(re.fullmatch(WEB_APP_PROJECTION_PATTERN, entry_key))
    is_direct_projection = entry_key != 'pluginhub' and not is_web_app
    if is_web_app:
        if subpath == '/app' or subpath.startswith('/app/'):
            return 403, [], b'WebApp proxy gateway required'
        from .web_apps import build_web_app_projection_descriptor, load_web_apps_document

        try:
            web_apps_doc = load_web_apps_document(state_dir.parent)
        except Exception:
            return 404, [], b'WebApp native entry is not projected'
        web_app_card = next(
            (item for item in web_apps_doc.get('apps', []) if item.get('key') == entry_key),
            None,
        )
        if web_app_card is None or web_app_card.get('pinned') is not True:
            return 404, [], b'WebApp native entry is not projected'
        if len(query.encode('utf-8')) > MAX_EXTENSION_QUERY_BYTES:
            return 414, [], b'Query string too long'
        backend_prefix = f'/plugin/{owner_u}/pluginhub/web-apps/{entry_key}/shell'
        session_header = None
        cookie_name = f"xmhub_webapp_{web_app_card['id']}"
    elif is_direct_projection:
        app_id = PROJECTION_KEY_TO_APP_ID.get(entry_key)
        if app_id is None:
            try:
                index = json.loads(read_regular_file_bytes(state_dir.parent / 'native-projections.json', max_bytes=1024 * 1024))
                app_id = index[entry_key]['info']['ext']['packageId']
            except (OSError, ValueError, KeyError, TypeError, SecurityBoundaryError):
                return 404, [], b'Plugin native entry is not projected'
            if not isinstance(app_id, str) or not PLUGIN_ID_RE.fullmatch(app_id):
                return 404, [], b'Invalid plugin native entry'
    elif subpath.startswith('/apps/'):
        child = re.fullmatch(r'/apps/([a-z0-9][a-z0-9-]{2,39})(/.*)?', subpath)
        if not child:
            return 404, [], b'Not found'
        app_id = child[1]
        public_prefix += f'/apps/{app_id}'
        subpath = child[2] or '/'
    if app_id is not None:
        app_manifest, app_proxy_token, err_resp = _load_bridged_app_runtime(
            app_id,
            owner_u,
            state_dir,
            access,
            proxy_token=proxy_token,
            nas_root=nas_root,
            lan_market_prefix=lan_market_prefix,
            require_projected=is_direct_projection,
        )
        if err_resp is not None or app_manifest is None:
            return err_resp or (404, [], b'Plugin is not installed')
        if is_direct_projection and plugin_projection_key(app_id, app_manifest) != entry_key:
            return 404, [], b'Plugin native entry changed'
        bridge_cfg = resolve_manifest_bridge(app_manifest, app_id=app_id)
        lan_cfg = resolve_manifest_lan_routing(app_manifest, app_id=app_id)
        ui_key = bridge_cfg['uiKey']
        socket_path = plugin_socket_path(app_id, app_manifest)
        if bridge_cfg['isLegacyFirstPartyBridge']:
            session_header = bridge_cfg['sessionHeader']
            cookie_name = bridge_cfg['sessionCookie']
        else:
            if len(query.encode('utf-8')) > MAX_EXTENSION_QUERY_BYTES:
                return 414, [], b'Query string too long'
            session_header = cookie_name = None
            if nas_root is not None:
                socket_path = str(nas_root / socket_path.lstrip('/'))
        backend_prefix = f'/plugin/{owner_u}/{ui_key}'
    if subpath == '/' and not path.endswith('/'):
        safe_query = _sanitize_forwarded_query(query, app_id=app_id, bridge_cfg=bridge_cfg)
        loc = public_prefix + '/' + (f'?{safe_query}' if safe_query else '')
        return 302, [('Location', loc)], b''
    method = env.get('REQUEST_METHOD', 'GET')
    media_relay = lan_cfg.get('mediaRelay') if lan_cfg else None
    if media_relay and subpath.startswith(media_relay['pathPrefix']):
        return 403, [], b'Media gateway required'
    if method not in ('GET', 'HEAD', 'POST'):
        return 405, [], b'Method not allowed'
    if companion_auth_mode:
        allowed_companion = bridge_cfg['companionRoutes'] if bridge_cfg else frozenset()
        if lan_market_prefix is None or is_direct_projection or (method, subpath) not in allowed_companion:
            return (
                403,
                [('Content-Type', 'application/json; charset=utf-8')],
                b'{"ok":false,"errorCode":"COMPANION_ROUTE_FORBIDDEN","error":"Companion route forbidden"}',
            )
        origin = env.get('HTTP_ORIGIN') or ''
        fetch_site = env.get('HTTP_SEC_FETCH_SITE') or ''
        if origin or _has_control_chars(fetch_site) or fetch_site.strip().lower() == 'cross-site':
            return (
                403,
                [('Content-Type', 'application/json; charset=utf-8')],
                b'{"ok":false,"errorCode":"BROWSER_ORIGIN_FORBIDDEN","error":"Browser origin forbidden on companion route"}',
            )
    if (env.get('HTTP_TRANSFER_ENCODING') or '').strip():
        return 400, [], b'Transfer-Encoding not supported'
    raw_len = (env.get('CONTENT_LENGTH') or '').strip()
    if raw_len:
        if not raw_len.isascii() or not raw_len.isdigit():
            return 400, [], b'Invalid Content-Length'
        length = int(raw_len)
    else:
        length = 0
    if method == 'POST':
        if app_id is not None and bridge_cfg is not None:
            max_body = bridge_cfg['routeMaxBodyBytes'].get(subpath, DEFAULT_MAX_BODY_BYTES)
        else:
            max_body = ROUTE_MAX_BODY_BYTES.get((app_id, subpath), DEFAULT_MAX_BODY_BYTES)
    else:
        max_body = 0
    if length < 0:
        return 400, [], b'Invalid Content-Length'
    if method in ('GET', 'HEAD') and length > 0:
        return 400, [], b'GET requests must not include a body'
    if length > max_body:
        return 413, [], b'Request too large'
    if companion_auth_mode:
        raw_host = env.get('HTTP_HOST', '')
        if _has_control_chars(raw_host):
            return 400, [], b'Invalid Host'
        verified_gateway_headers = {}
        eff_host = _clean_single_line(raw_host, 255)
        if eff_host:
            verified_gateway_headers['Host'] = eff_host
        remote_addr = _clean_single_line(env.get('REMOTE_ADDR'), 128)
        if remote_addr:
            verified_gateway_headers['X-Real-IP'] = remote_addr
        user_agent = _clean_single_line(env.get('HTTP_USER_AGENT'), 128)
        if user_agent:
            verified_gateway_headers['User-Agent'] = user_agent
    else:
        origin_ok, verified_gateway_headers = _verify_gateway_origin_headers(
            env, method, is_app_proxy=(lan_market_prefix is None)
        )
        if not origin_ok:
            _log_redacted_origin_denial(env, method, is_app_proxy=(lan_market_prefix is None))
            return (
                403,
                [('Content-Type', 'application/json; charset=utf-8')],
                b'{"ok":false,"errorCode":"CROSS_ORIGIN_DENIED","error":"Cross-origin request denied"}',
            )
    if is_web_app and subpath == '/config' and method == 'GET' and web_app_card is not None:
        cfg_body = json.dumps(
            build_web_app_projection_descriptor(web_app_card)['frontend'],
            ensure_ascii=False,
        ).encode('utf-8')
        return 200, [('Content-Type', 'application/json; charset=utf-8')], cfg_body
    if is_direct_projection and subpath == '/config' and method == 'GET' and app_manifest is not None:
        cfg_body = json.dumps(
            build_plugin_projection_descriptor(app_manifest)['frontend'],
            ensure_ascii=False,
        ).encode('utf-8')
        return 200, [('Content-Type', 'application/json; charset=utf-8')], cfg_body
    forwarded_account = _norm_uid(account) if (is_web_app or (app_manifest and app_manifest.get('entry'))) else account
    headers = {'X-Xiaomi-Authenticated-User': forwarded_account, **verified_gateway_headers}
    if is_web_app:
        headers['X-Xiaomi-Webapp-Public-Prefix'] = public_prefix
    if bridge_cfg and bridge_cfg['injectEntryHeaders']:
        entry_hdrs = bridge_cfg['injectEntryHeaders']
        if entry_hdrs.get('entry'):
            headers[entry_hdrs['entry']] = 'lan' if lan_market_prefix is not None else ('projection' if is_direct_projection else 'market')
        if entry_hdrs.get('prefix'):
            headers[entry_hdrs['prefix']] = public_prefix
    if app_id is not None:
        effective_proxy_token = app_proxy_token or ''
    else:
        effective_proxy_token = (
            proxy_token
            if proxy_token is not None
            else str(access.get('proxy_token') or '')
        ).strip()
    if effective_proxy_token:
        if not _is_valid_gateway_token(effective_proxy_token):
            return 503, [], b'Community market unavailable'
        token_header = 'X-Xiaomi-LAN-Proxy-Token' if lan_market_prefix is not None else 'X-Xiaomi-Proxy-Token'
        headers[token_header] = effective_proxy_token
    if companion_auth_mode:
        headers['X-Xiaomi-Companion-Gateway'] = '1'
        raw_auth = env.get('HTTP_AUTHORIZATION')
        if raw_auth is not None:
            if _has_control_chars(raw_auth) or len(raw_auth.strip()) > 512:
                return 400, [('Content-Type', 'application/json; charset=utf-8')], b'{"ok":false,"errorCode":"INVALID_AUTH_HEADER"}'
            auth_clean = _clean_single_line(raw_auth, 512)
            if auth_clean:
                headers['Authorization'] = auth_clean
        if method == 'POST':
            ct_val = _clean_single_line(env.get('CONTENT_TYPE'), 512)
            if ct_val:
                headers['Content-Type'] = ct_val
    else:
        if bridge_cfg and bridge_cfg['injectLanTlsHeaders']:
            cert_fp = _read_lan_tls_cert_sha256(nas_root, cert_path=lan_tls_cert_path)
            if cert_fp:
                headers['X-Xiaomi-LAN-TLS-Cert-SHA256'] = cert_fp
                headers['X-Xiaomi-LAN-TLS-Port'] = str(int(lan_tls_port))
        cookie_val = _extract_cookie_value(env.get('HTTP_COOKIE', ''), cookie_name) if cookie_name else None
        if cookie_val is not None:
            headers['Cookie'] = cookie_name + '=' + cookie_val
        forward_header_map = [
            ('HTTP_ACCEPT_ENCODING', 'Accept-Encoding'),
            ('HTTP_IF_NONE_MATCH', 'If-None-Match'),
        ]
        if session_header:
            forward_header_map.extend([session_header, ('HTTP_X_CSRF_TOKEN', 'X-CSRF-Token')])
        if method == 'POST':
            forward_header_map.append(('CONTENT_TYPE', 'Content-Type'))
        for cgi_name, header in forward_header_map:
            val = _clean_single_line(env.get(cgi_name), 512)
            if val:
                headers[header] = val
    if app_id is None and subpath in ('/api/diagnostics', '/api/diagnostics/download'):
        options = parse_qsl(query, keep_blank_values=True)
        if any(key not in ('includeLogs', 'windowMinutes', 'pluginId', 'scope', 'pluginIds', 'page', 'cursor', 'level', 'keyword', 'source', 'from', 'to') or _has_control_chars(value) for key, value in options):
            return 400, [('Content-Type', 'application/json')], b'{"ok":false,"errorCode":"INVALID_REQUEST"}'
        forwarded_query = urlencode(options)
    else:
        forwarded_query = _sanitize_forwarded_query(query, app_id=app_id, bridge_cfg=bridge_cfg)
    upstream_uri = backend_prefix + subpath + (f'?{forwarded_query}' if forwarded_query else '')
    is_upload = app_id is None and method == 'POST' and subpath == '/api/install/preview'
    if is_upload:
        # FastCGI supplies a bounded stdin. Relay chunks without buffering a plugin in RAM.
        def upload_chunks():
            remaining = length
            while remaining:
                chunk = stream.read(min(256 * 1024, remaining))
                if not chunk:
                    raise OSError('Incomplete plugin upload')
                remaining -= len(chunk)
                yield chunk
        req_body = upload_chunks()
        headers['Content-Length'] = str(length)
    else:
        req_body = stream.read(length) if method == 'POST' else None
        if method == 'POST' and (req_body is None or len(req_body) != length):
            return 400, [], b'Incomplete request body'
    if is_upload:
        upstream_timeout = 300
    elif app_id is None and subpath in ('/api/diagnostics', '/api/diagnostics/prepare-download'):
        upstream_timeout = 85
    elif app_id is None and subpath in ('/api/install', '/api/uninstall', '/api/plugin/clean-data'):
        upstream_timeout = 85
    elif bridge_cfg and subpath in bridge_cfg['routeTimeouts']:
        upstream_timeout = bridge_cfg['routeTimeouts'][subpath]
    else:
        upstream_timeout = 60
    connection = UnixConnection('localhost', timeout=upstream_timeout, socket_path=socket_path)
    try:
        connection.request(method, upstream_uri, req_body, headers)
        response = connection.getresponse()
        allowed = {
            'content-type',
            'content-encoding',
            'cache-control',
            'etag',
            'vary',
            'set-cookie',
            'location',
            'retry-after',
            'content-security-policy',
            'x-frame-options',
            'x-content-type-options',
        }
        response_headers: list[tuple[str, str]] = []
        for k, v in response.getheaders():
            kl = k.lower()
            if kl not in allowed:
                continue
            if _has_control_chars(k) or _has_control_chars(v):
                continue
            if kl == 'set-cookie':
                if cookie_name is None:
                    continue
                if is_web_app and not v.startswith(cookie_name + '='):
                    continue
                v = v.replace('Path=' + backend_prefix + '/', 'Path=' + public_prefix + '/')
                if bridge_cfg and bridge_cfg['partitionedSecureCookies'] and '; Secure' in v:
                    v = v.replace('SameSite=Strict', 'SameSite=None; Partitioned')
            elif kl == 'location' and (
                v == backend_prefix
                or v.startswith(backend_prefix + '/')
                or v.startswith(backend_prefix + '?')
            ):
                v = public_prefix + v[len(backend_prefix):]
            response_headers.append((k, v))
        raw_ct = next((v for k, v in response_headers if k.lower() == 'content-type'), '').lower()
        ct_media = raw_ct.split(';', 1)[0].strip()
        has_content_encoding = any(k.lower() == 'content-encoding' for k, _ in response_headers)
        body = response.read()
        if (
            response.status != 304
            and not has_content_encoding
            and (
                ct_media in ('text/html', 'application/xhtml+xml')
                or (not ct_media and body.lstrip().startswith(b'<'))
            )
        ):
            body = body.replace(b'__COMMUNITY_BASE_PATH__', public_prefix.encode())
            body = body.replace(b'__PLUGIN_MARKET_PATH__', (market_prefix + '/').encode())
            if app_id is not None and not is_web_app and PLUGIN_ID_RE.fullmatch(app_id):
                head_close = _find_head_close_offset(body)
                if head_close is not None and not _has_favicon_link(body):
                    icon_href = f'{market_prefix}/catalog/installed-icons/{app_id}.png'
                    icon_tag = f'<link rel="icon" type="image/png" href="{icon_href}" />\n'.encode('utf-8')
                    body = body[:head_close] + icon_tag + body[head_close:]
        return response.status, response_headers, body
    finally:
        connection.close()


def cgi_main() -> None:
    try:
        access = json.loads(read_regular_file_bytes(ACCESS_FILE, max_bytes=65536).decode('utf-8'))
        if not isinstance(access, dict):
            raise ValueError('Invalid native access configuration')
        proxy_token = read_regular_file_bytes(PROXY_TOKEN_FILE, max_bytes=4096).decode('utf-8').strip()
        if not _is_valid_gateway_token(proxy_token):
            raise ValueError('Invalid gateway proxy token')
        status, headers, body = page_request(os.environ, sys.stdin.buffer, access, proxy_token=proxy_token)
    except TimeoutError:
        status, headers, body = 504, [], b'Community market request timed out'
    except (OSError, ValueError, http.client.HTTPException, SecurityBoundaryError):
        status, headers, body = 503, [], b'Community market unavailable'
    safe_headers = [
        (name, value)
        for name, value in headers
        if not _has_control_chars(str(name)) and not _has_control_chars(str(value))
    ]
    has_cache_control = any(str(name).lower() == 'cache-control' for name, _ in safe_headers)
    output = f'Status: {status}\r\n'.encode()
    if not has_cache_control:
        output += b'Cache-Control: no-store\r\n'
    output += b''.join(f'{name}: {value}\r\n'.encode() for name, value in safe_headers)
    if int(status) in (204, 304):
        sys.stdout.buffer.write(output + b'\r\n')
    else:
        sys.stdout.buffer.write(output + f'Content-Length: {len(body)}\r\n\r\n'.encode() + body)


def _mkdir_traversable(dir_path: Path, mode: int = 0o755) -> None:
    missing: list[Path] = []
    curr = dir_path
    while not curr.exists() and not curr.is_symlink():
        missing.append(curr)
        if curr.parent == curr:
            break
        curr = curr.parent
    for new_dir in reversed(missing):
        new_dir.mkdir(mode=mode, exist_ok=True)
        try:
            os.chmod(new_dir, mode)
        except OSError:
            pass


def _chmod_public_tree(tree_root: Path) -> None:
    for item in (tree_root, *(p for p in tree_root.rglob('*'))):
        if item.is_symlink():
            continue
        try:
            if item.is_dir():
                os.chmod(item, 0o755)
            elif item.is_file():
                cur_mode = stat.S_IMODE(item.stat().st_mode)
                is_exec = item.suffix in ('.cgi', '.sh') or bool(cur_mode & 0o111)
                os.chmod(item, 0o755 if is_exec else 0o644)
        except OSError:
            pass


def _managed_target(root: Path, name: str | PurePosixPath) -> Path:
    path = root / str(name).lstrip('/')
    if root.is_symlink() or path.resolve() != root.resolve() / path.relative_to(root):
        raise RuntimeError(f'Refusing symlink in managed path: {path}')
    return path


def install(user_id: str, root: Path, catalog: Path, *, source_root: Path | None = None) -> None:
    source_root = SOURCE if source_root is None else source_root
    base = _managed_target(root, BASE)
    nginx = render_nginx(user_id, state_dir=base / 'state')
    runtime = base / 'current'
    _mkdir_traversable(runtime, 0o755)
    for d in (base, runtime):
        if d.is_dir() and not d.is_symlink():
            try:
                os.chmod(d, 0o755)
            except OSError:
                pass
    # The payload contains only project sources and the already verified public catalog.
    for directory in ('hub', 'shared/plugin_runtime', 'adapters/hub-store', 'adapters/hub-restore'):
        source = source_root / directory
        dst_dir = runtime / directory
        _mkdir_traversable(dst_dir.parent, 0o755)
        if source.resolve() != dst_dir.resolve():
            shutil.copytree(source, dst_dir, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns('services', '__pycache__', '*.pyc', '*.pyo'))
        _chmod_public_tree(dst_dir)
    shared_init_src = source_root / 'shared' / '__init__.py'
    shared_init_dst = runtime / 'shared' / '__init__.py'
    if shared_init_src.is_file() and not shared_init_src.is_symlink():
        if not shared_init_dst.exists() or shared_init_src.resolve() != shared_init_dst.resolve():
            shutil.copy2(shared_init_src, shared_init_dst)
        os.chmod(shared_init_dst, 0o644)
    if (runtime / 'shared').is_dir() and not (runtime / 'shared').is_symlink():
        try:
            os.chmod(runtime / 'shared', 0o755)
        except OSError:
            pass
    if (runtime / 'adapters').is_dir() and not (runtime / 'adapters').is_symlink():
        try:
            os.chmod(runtime / 'adapters', 0o755)
        except OSError:
            pass
    from .installer import _atomic_write_file_bytes

    deploy_sh_src = source_root / 'scripts' / 'deploy.sh'
    deploy_sh_dst = runtime / 'scripts' / 'deploy.sh'
    if deploy_sh_src.is_file() and not deploy_sh_src.is_symlink() and deploy_sh_src.resolve() != deploy_sh_dst.resolve():
        _mkdir_traversable(deploy_sh_dst.parent, 0o755)
        _atomic_write_file_bytes(
            deploy_sh_dst,
            deploy_sh_src.read_bytes().replace(b'\r\n', b'\n'),
            mode=0o755,
        )
    catalog_dst = base / 'catalog'
    if catalog.resolve() != catalog_dst.resolve():
        from .deploy import _sync_clean_catalog_dir
        _sync_clean_catalog_dir(catalog, catalog_dst)
    _chmod_public_tree(catalog_dst)
    atomic_write_json(base / 'native-access.json', {'user_id': user_id, 'allowed_users': [user_id]}, mode=0o600)
    # Keep desktop launch metadata for signed packages available before the owner
    # installs or pins them. The firmware adapter exposes pins separately.
    catalog_packages = json.loads((catalog_dst / 'catalog.json').read_text(encoding='utf-8')).get('packages', [])
    try:
        runtime_version = (source_root / 'hub/VERSION').read_text(encoding='ascii').strip()
    except FileNotFoundError:
        # Runtimes predating the version marker registered their native entry as 1.0.0.
        runtime_version = '1.0.0'
    entry = entry_descriptor(runtime_version)
    entry['desktopLaunchers'] = [
        {
            'id': RESERVED_FIRST_PARTY_PROJECTION_IDS[package['id']],
            'plugin': RESERVED_FIRST_PARTY_PROJECTION_KEYS[package['id']],
            'name': package['name'],
            'icon': package['icon'],
        }
        for package in catalog_packages
        if package['id'] in RESERVED_FIRST_PARTY_PROJECTION_IDS and package.get('firstPartySocketBridge') is True
    ]
    atomic_write_json(base / 'native-entry.json', entry, mode=0o644)
    proj_file = base / 'native-projections.json'
    if proj_file.is_symlink():
        raise RuntimeError(f'Refusing symlink native projections file: {proj_file}')
    state_dir = base / 'state'
    if state_dir.is_symlink():
        raise RuntimeError(f'Refusing symlink Hub state directory: {state_dir}')
    web_apps_file = base / 'web-apps.json'
    if web_apps_file.is_symlink():
        raise RuntimeError(f'Refusing symlink web-apps file: {web_apps_file}')
    if state_dir.is_dir() or web_apps_file.is_file():
        from .installer import HubInstaller

        anchor_file = base / TRUSTED_PUBLIC_KEY_FILE
        eff_public_key = (
            anchor_file
            if not anchor_file.is_symlink() and anchor_file.is_file()
            else catalog_dst / 'repository-public.pem'
        )
        HubInstaller(
            catalog_dir=catalog_dst,
            public_key=eff_public_key,
            user_id=user_id,
            root=root,
            execute_system=False,
        ).sync_native_projections()
    elif not proj_file.exists():
        atomic_write_json(proj_file, {}, mode=0o644)
    atomic_write_json(runtime / 'hub/web/config', entry['frontend'], mode=0o644)
    for name in ('native-api.cgi', 'native-page.cgi'):
        (runtime / 'adapters/hub-store' / name).chmod(0o755)
    for name, generator in (
        ('session-signing.key', lambda: secrets.token_bytes(32)),
        ('gateway-proxy-token', lambda: secrets.token_urlsafe(48).encode('ascii')),
    ):
        secret_path = base / name
        if secret_path.is_symlink():
            raise RuntimeError(f'Refusing symlink secret path: {secret_path}')
        if name == 'gateway-proxy-token' and secret_path.exists():
            try:
                cur_tok = read_regular_file_bytes(secret_path, max_bytes=4096).decode('utf-8').strip()
            except (OSError, UnicodeDecodeError, SecurityBoundaryError):
                cur_tok = ''
            if not _is_valid_gateway_token(cur_tok):
                secret_path.unlink()
        if not secret_path.exists():
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, 'O_NOFOLLOW', 0)
                | getattr(os, 'O_CLOEXEC', 0)
            )
            if hasattr(os, 'O_BINARY'):
                flags |= getattr(os, 'O_BINARY')
            try:
                fd = os.open(secret_path, flags, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(fd, 'wb') as fh:
                    fh.write(generator())
            secret_path.chmod(0o600)
    service = (source_root / 'adapters/hub-store/xiaomi-plugin-hub.service').read_text(encoding='utf-8')
    service = service.replace('__NAS_USER_ID__', user_id).replace(
        '--socket-group www-data', '--socket-group www-data --native-access-file /data/plugin/plugin-hub/native-access.json')

    restore_service = (source_root / 'adapters/hub-restore/xiaomi-plugin-hub-restore.service').read_text(
        encoding='utf-8'
    ).replace('__NAS_USER_ID__', user_id)
    extra_before_units: list[str] = []
    for st_manifest in _load_installed_manifests(base / 'state'):
        lc = resolve_manifest_lifecycle(st_manifest, plugin_id=st_manifest.get('id'))
        unit_name = st_manifest.get('service')
        if lc['bootRestoreBefore'] and isinstance(unit_name, str) and unit_name not in extra_before_units:
            extra_before_units.append(unit_name)
    if extra_before_units:
        def _append_before(match: re.Match[str]) -> str:
            existing = match.group(1).split()
            additions = [u for u in extra_before_units if u not in existing]
            return 'Before=' + ' '.join((*existing, *additions))
        restore_service = re.sub(r'^Before=(.+)$', _append_before, restore_service, count=1, flags=re.M)
    boot_cron = (source_root / 'adapters/hub-restore/xiaomi-plugin-hub-restore.cron').read_text(encoding='utf-8')
    boot_script = (source_root / 'adapters/hub-restore/boot-restore.sh').read_text(encoding='utf-8')
    pool_hotplug_src = source_root / 'adapters/hub-restore/50.xiaomi-plugin-hub'
    if not pool_hotplug_src.is_file():
        pool_hotplug_src = SOURCE / 'adapters/hub-restore/50.xiaomi-plugin-hub'
    if pool_hotplug_src.is_file():
        pool_hotplug = pool_hotplug_src.read_text(encoding='utf-8')
    else:
        from .installer import DEFAULT_HUB_POOL_HOTPLUG_TEMPLATE

        pool_hotplug = DEFAULT_HUB_POOL_HOTPLUG_TEMPLATE
    resources = [
        ('/etc/systemd/system/xiaomi-plugin-hub.service', service, 0o644),
        ('/etc/systemd/system/xiaomi-plugin-hub-restore.service', restore_service, 0o644),
        ('/etc/cron.d/xiaomi-plugin-hub-restore', boot_cron, 0o644),
        ('/data/plugin/plugin-hub/boot-restore.sh', boot_script, 0o755),
        ('/etc/syshotplug/pool/50.xiaomi-plugin-hub', pool_hotplug, 0o755),
        ('/etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf', nginx, 0o644),
    ]
    # Repair can be run from a newer checkout against an older installed runtime.
    if (source_root / 'hub/updater.py').is_file():
        update_service = (source_root / 'adapters/hub-store/xiaomi-plugin-hub-update.service').read_text(
            encoding='utf-8'
        ).replace('__NAS_USER_ID__', user_id)
        resources.append(('/etc/systemd/system/xiaomi-plugin-hub-update.service', update_service, 0o644))
    for path, text, mode in resources:
        p = _managed_target(root, path)
        _mkdir_traversable(p.parent, 0o755)
        _atomic_write_file_bytes(p, text.replace('\r\n', '\n').encode('utf-8'), mode=mode)
    icon = _managed_target(root, '/data/plugin/www/icon/pluginhub.icon')
    _mkdir_traversable(icon.parent, 0o755)
    shutil.copyfile(source_root / 'hub/web/icon.png', icon)
    try:
        os.chmod(icon, 0o644)
    except OSError:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(
        description='Withdraw Hub native entry resources (install/upgrade/repair via sh scripts/deploy.sh).'
    )
    parser.add_argument('--root', type=Path, default=Path('/'))
    parser.add_argument('--withdraw', action='store_true', help='Remove owned entry files after stopping the market service')
    parser.add_argument(
        '--clean-security',
        action='store_true',
        help='With --withdraw, remove Hub auth/revocation/legacy risk files and session-signing.key while keeping tls/',
    )
    parser.add_argument(
        '--remove-trust-anchor',
        action='store_true',
        help='With --withdraw, also remove trusted-repository-public.pem trust anchor',
    )
    args = parser.parse_args()
    if args.clean_security and not args.withdraw:
        parser.error('--clean-security requires --withdraw')
    if args.remove_trust_anchor and not args.withdraw:
        parser.error('--remove-trust-anchor requires --withdraw')
    if not args.withdraw:
        parser.error(
            'Hub installation/upgrade/repair must use `sh scripts/deploy.sh install|upgrade|repair`; '
            'hub.native_entry CLI only supports --withdraw'
        )
    withdraw(
        args.root,
        clean_security=args.clean_security,
        remove_trust_anchor=args.remove_trust_anchor,
    )


def _assert_base_path_safe(root: Path, *, action_label: str) -> tuple[Path, Path]:
    if root.is_symlink():
        raise RuntimeError(f'Refusing symlink in managed root while {action_label}')
    base_dir = root
    for part in BASE.parts[1:]:
        base_dir = base_dir / part
        if base_dir.is_symlink():
            raise RuntimeError(f'Refusing symlink in Hub base path: {base_dir}')
    resolved_root = root.resolve()
    if base_dir.exists():
        try:
            base_dir.resolve().relative_to(resolved_root)
        except ValueError as exc:
            raise RuntimeError(f'Hub base path escaped managed root: {base_dir}') from exc
    return base_dir, resolved_root


def _assert_safe_child_target(target: Path, resolved_root: Path, label: str) -> None:
    if target.is_symlink():
        raise RuntimeError(f'Refusing symlink in {label}: {target}')
    if target.exists():
        try:
            target.resolve().relative_to(resolved_root)
        except ValueError as exc:
            raise RuntimeError(f'{label} escaped managed root: {target}') from exc


def _assert_clean_security_targets_safe(root: Path) -> tuple[Path, Path]:
    base_dir, resolved_root = _assert_base_path_safe(root, action_label='cleaning Hub security state')
    signing_key = base_dir / HUB_SESSION_SIGNING_KEY_FILE
    _assert_safe_child_target(signing_key, resolved_root, 'Hub session signing key')
    sec_dir = base_dir / 'security'
    _assert_safe_child_target(sec_dir, resolved_root, 'Hub security state path')
    if sec_dir.exists():
        for fname in HUB_CLEAN_SECURITY_FILES:
            _assert_safe_child_target(sec_dir / fname, resolved_root, 'Hub security file')
    return signing_key, sec_dir


def _assert_trust_anchor_target_safe(root: Path) -> Path:
    base_dir, resolved_root = _assert_base_path_safe(root, action_label='removing Hub trust anchor')
    anchor = base_dir / TRUSTED_PUBLIC_KEY_FILE
    _assert_safe_child_target(anchor, resolved_root, 'Hub trust anchor')
    return anchor


class WithdrawalPlan(NamedTuple):
    targets: list[Path]
    security_targets: tuple[Path, Path] | None
    trust_anchor: Path | None
    remove_restore: bool


def plan_withdrawal(root: Path, *, clean_security: bool, remove_trust_anchor: bool,
                   removing: tuple[str, ...] = ()) -> WithdrawalPlan:
    """Resolve and check unlink targets before stopping services or removing plugins."""
    security_targets = _assert_clean_security_targets_safe(root) if clean_security else None
    trust_anchor_target = _assert_trust_anchor_target_safe(root) if remove_trust_anchor else None
    names = [
        '/etc/systemd/system/xiaomi-plugin-hub.service',
        '/etc/systemd/system/xiaomi-plugin-hub-update.service',
        '/etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf',
        '/data/plugin/www/icon/pluginhub.svg',
        '/data/plugin/www/icon/pluginhub.icon',
        str(BASE / 'native-access.json'),
        str(BASE / 'admin-token'),
        str(BASE / 'native-entry.json'),
        str(BASE / 'native-projections.json'),
    ]
    if clean_security:
        names.append(str(PROXY_TOKEN_FILE))
    state_dir = _managed_target(root, BASE / 'state')
    no_managed_plugins = not any(p.stem not in removing for p in state_dir.glob('*.json'))
    if no_managed_plugins:
        names.extend(('/etc/systemd/system/xiaomi-plugin-hub-restore.service',
                      '/etc/cron.d/xiaomi-plugin-hub-restore',
                      '/data/plugin/plugin-hub/boot-restore.sh',
                      '/etc/syshotplug/pool/50.xiaomi-plugin-hub'))
    targets = [_managed_target(root, name) for name in names]
    _managed_target(root, '/data/plugin/www/icon')
    files = list(targets)
    if security_targets is not None:
        key, directory = security_targets
        files += [key, *(directory / name for name in HUB_CLEAN_SECURITY_FILES)]
    if trust_anchor_target is not None:
        files.append(trust_anchor_target)
    for path in files:
        if path.exists() and not path.is_file():
            raise RuntimeError(f'Expected a file for withdrawal: {path}')
    return WithdrawalPlan(targets, security_targets, trust_anchor_target, no_managed_plugins)


def withdraw(root: Path, *, clean_security: bool = False, remove_trust_anchor: bool = False) -> None:
    targets, security_targets, trust_anchor_target, no_managed_plugins = plan_withdrawal(
        root, clean_security=clean_security, remove_trust_anchor=remove_trust_anchor,
    )
    if trust_anchor_target is not None and trust_anchor_target.is_file():
        from .deploy import _list_valid_managed_plugin_ids, _record_legacy_plugin_signers
        from .signing import SignatureError, public_key_der_sha256

        managed_ids = _list_valid_managed_plugin_ids(root)
        try:
            previous_fingerprint = public_key_der_sha256(trust_anchor_target)
        except SignatureError:
            if managed_ids:
                raise
        else:
            _record_legacy_plugin_signers(root, managed_ids, previous_fingerprint)

    for target in targets:
        target.unlink(missing_ok=True)
    www_icon_dir = _managed_target(root, '/data/plugin/www/icon')
    if www_icon_dir.is_dir() and not www_icon_dir.is_symlink():
        for icon_file in sorted(www_icon_dir.iterdir()):
            if (
                not icon_file.is_symlink()
                and icon_file.is_file()
                and re.fullmatch(rf'{WEB_APP_PROJECTION_PATTERN}\.icon', icon_file.name)
            ):
                icon_file.unlink(missing_ok=True)
    if security_targets is not None:
        signing_key, sec_dir = security_targets
        signing_key.unlink(missing_ok=True)
        if sec_dir.exists():
            for fname in HUB_CLEAN_SECURITY_FILES:
                (sec_dir / fname).unlink(missing_ok=True)
    if trust_anchor_target is not None:
        trust_anchor_target.unlink(missing_ok=True)
    try:
        base_dir, resolved_root = _assert_base_path_safe(root, action_label='cleaning Hub logs')
        if no_managed_plugins:
            log_services: set[str] = set(HUB_CORE_LOG_FILENAMES.keys())
            logs_dir = base_dir / 'logs'
            if not logs_dir.is_symlink() and logs_dir.is_dir():
                for entry in logs_dir.iterdir():
                    if entry.name.endswith('.log'):
                        log_services.add(entry.name[:-4])
                    elif entry.name.endswith('.log.1'):
                        log_services.add(entry.name[:-6])
        else:
            log_services = set(HUB_OWN_LOG_SERVICES)
        cleanup_service_logs(
            base_dir / 'logs',
            log_services,
            remove_empty_dir=no_managed_plugins,
            stop_at=resolved_root,
        )
    except RuntimeError:
        pass


if __name__ == '__main__':
    main()
