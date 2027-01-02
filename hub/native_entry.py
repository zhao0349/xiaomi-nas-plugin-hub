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
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import parse_qsl, urlencode, urlsplit

from .log_utils import HUB_CORE_LOG_FILENAMES, HUB_OWN_LOG_SERVICES, cleanup_service_logs
from .manifest import (
    MAX_PACKAGE_BYTES as MAX_PACKAGE_BYTES,
    PLUGIN_ID_RE as PLUGIN_ID_RE,
    RESERVED_FIRST_PARTY_PROJECTION_IDS as RESERVED_FIRST_PARTY_PROJECTION_IDS,
    RESERVED_FIRST_PARTY_PROJECTION_KEYS as RESERVED_FIRST_PARTY_PROJECTION_KEYS,
    resolve_manifest_bridge as resolve_manifest_bridge,
    resolve_manifest_lan_routing as resolve_manifest_lan_routing,
)
from .native_entry_nginx import (
    ACCESS_FILE as ACCESS_FILE,
    ALLOWED_BRIDGE_QUERY_KEYS as ALLOWED_BRIDGE_QUERY_KEYS,
    API_NAMES as API_NAMES,
    BASE as BASE,
    DEFAULT_MAX_BODY_BYTES as DEFAULT_MAX_BODY_BYTES,
    EXTERNAL_PROJECTION_PATTERN as EXTERNAL_PROJECTION_PATTERN,
    FIRMWARE_QUERY_CREDENTIALS as FIRMWARE_QUERY_CREDENTIALS,
    HUB_CLEAN_SECURITY_FILES as HUB_CLEAN_SECURITY_FILES,
    HUB_SESSION_SIGNING_KEY_FILE as HUB_SESSION_SIGNING_KEY_FILE,
    MAX_EXTENSION_QUERY_BYTES as MAX_EXTENSION_QUERY_BYTES,
    NATIVE_PROJECTION_FILE as NATIVE_PROJECTION_FILE,
    NATIVE_PROJECTION_PREFIX as NATIVE_PROJECTION_PREFIX,
    PROJECTION_KEY_TO_APP_ID as PROJECTION_KEY_TO_APP_ID,
    PROXY_TOKEN_FILE as PROXY_TOKEN_FILE,
    ROUTE_MAX_BODY_BYTES as ROUTE_MAX_BODY_BYTES,
    SOCKET as SOCKET,
    SOURCE as SOURCE,
    TRUSTED_PUBLIC_KEY as TRUSTED_PUBLIC_KEY,
    TRUSTED_PUBLIC_KEY_FILE as TRUSTED_PUBLIC_KEY_FILE,
    WEBAPP_PROXY_SOCKET as WEBAPP_PROXY_SOCKET,
    WEB_APP_PROJECTION_PATTERN as WEB_APP_PROJECTION_PATTERN,
    WithdrawalPlan as WithdrawalPlan,
    _IconLinkFinder as _IconLinkFinder,
    _assert_base_path_safe as _assert_base_path_safe,
    _assert_clean_security_targets_safe as _assert_clean_security_targets_safe,
    _assert_safe_child_target as _assert_safe_child_target,
    _assert_trust_anchor_target_safe as _assert_trust_anchor_target_safe,
    _chmod_public_tree as _chmod_public_tree,
    _clean_single_line as _clean_single_line,
    _extract_cookie_value as _extract_cookie_value,
    _find_head_close_offset as _find_head_close_offset,
    _gateway_token_missing_response as _gateway_token_missing_response,
    _has_control_chars as _has_control_chars,
    _has_favicon_link as _has_favicon_link,
    _is_valid_gateway_token as _is_valid_gateway_token,
    _load_bridged_app_runtime as _load_bridged_app_runtime,
    _log_redacted_origin_denial as _log_redacted_origin_denial,
    _managed_target as _managed_target,
    _mkdir_traversable as _mkdir_traversable,
    _norm_uid as _norm_uid,
    _read_lan_tls_cert_sha256 as _read_lan_tls_cert_sha256,
    _resolve_plugin_proxy_token_file as _resolve_plugin_proxy_token_file,
    _sanitize_forwarded_query as _sanitize_forwarded_query,
    _verify_gateway_origin_headers as _verify_gateway_origin_headers,
    build_plugin_projection_descriptor as build_plugin_projection_descriptor,
    entry_descriptor as entry_descriptor,
    hub_log_dir as hub_log_dir,
    hub_log_settings_path as hub_log_settings_path,
    plan_withdrawal as plan_withdrawal,
    plugin_projection_key as plugin_projection_key,
    plugin_socket_path as plugin_socket_path,
    render_nginx as render_nginx,
    socket_bridge_enabled as socket_bridge_enabled,
)
from .registry import atomic_write_json
from .security import SecurityBoundaryError, read_regular_file_bytes
from .version import HUB_VERSION as HUB_VERSION


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, host: str, timeout: float = 60, socket_path: str = SOCKET):
        super().__init__(host, timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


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


def install(user_id: str, root: Path, catalog: Path, *, source_root: Path | None = None) -> None:
    source_root = SOURCE if source_root is None else source_root
    nginx = render_nginx(user_id)
    base = _managed_target(root, BASE)
    runtime = base / 'current'
    _mkdir_traversable(runtime, 0o755)
    for d in (base, runtime):
        if d.is_dir() and not d.is_symlink():
            try:
                os.chmod(d, 0o755)
            except OSError:
                pass
    # The payload contains only project sources and the already verified public catalog.
    for directory in ('hub', 'adapters/hub-store', 'adapters/hub-restore'):
        source = source_root / directory
        dst_dir = runtime / directory
        _mkdir_traversable(dst_dir.parent, 0o755)
        if source.resolve() != dst_dir.resolve():
            shutil.copytree(source, dst_dir, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns('services', '__pycache__', '*.pyc', '*.pyo'))
        _chmod_public_tree(dst_dir)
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
