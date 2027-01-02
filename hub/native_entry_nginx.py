"""Nginx configuration rendering, projection descriptors, gateway header checks, and withdrawal planning."""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
import sys
from collections.abc import Mapping
from html.parser import HTMLParser
from http.cookies import CookieError, SimpleCookie
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from .manifest import (
    LEGACY_V16_MANIFEST_FALLBACKS,
    MAX_PACKAGE_BYTES,
    PLUGIN_ID_RE,
    RESERVED_FIRST_PARTY_PROJECTION_KEYS,
    resolve_manifest_bridge,
)
from .security import SecurityBoundaryError, check_mutation_origin_headers, leaf_certificate_sha256, read_regular_file_bytes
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


def render_nginx(user_id: str) -> str:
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
    # This include lives in server context. Do not rely on an http-level map
    # being present in the firmware. Pass only headers needed for playback.
    blocks.append(f'''location ~ ^/plugin/u?{user_id[1:]}/(?:pluginhub/apps/nvr|xmhubnvr)/media/ {{
    set $nvr_upgrade "";
    set $nvr_connection close;
    if ($http_upgrade ~* ^websocket$) {{ set $nvr_upgrade websocket; set $nvr_connection upgrade; }}
    proxy_pass_request_headers off;
    proxy_pass_request_body off;
    proxy_set_header Host localhost;
    proxy_set_header Cookie "xiaomi_nvr_media_session=$cookie_xiaomi_nvr_media_session";
    proxy_set_header Range $http_range;
    proxy_set_header Upgrade $nvr_upgrade;
    proxy_set_header Connection $nvr_connection;
    proxy_set_header Sec-WebSocket-Key $http_sec_websocket_key;
    proxy_set_header Sec-WebSocket-Version $http_sec_websocket_version;
    proxy_http_version 1.1;
    proxy_buffering off;
    proxy_read_timeout 300s;
    proxy_intercept_errors on;
    error_page 502 504 =403 /__xmhub_nvr_unavailable;
    proxy_pass http://unix:/run/xiaomi-nvr/http.sock;
}}
location = /__xmhub_nvr_unavailable {{ internal; return 403; }}''')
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
    # Audio-only MP4 export can outlast an ordinary control request.
    blocks.append(page_location(f'^/plugin/u?{user_id[1:]}/pluginhub/api/install/preview$', 300, str(MAX_PACKAGE_BYTES)))
    blocks.append(page_location(f'^/plugin/u?{user_id[1:]}/(?:pluginhub/apps/nvr|xmhubnvr)/api/recordings/prepare-download$', 1830))
    blocks.append(page_location(f'^/plugin/(?:u?{user_id[1:]})/(?:{keys_alt})(?:/.*)?$', 90))
    return '\n\n'.join(blocks) + '\n'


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
