"""Single native entry, composed after firmware authentication, outside its registry."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shutil
import socket
import sys
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Mapping
from urllib.parse import urlsplit

from .registry import atomic_write_json

BASE = PurePosixPath('/data/plugin/plugin-hub')
ACCESS_FILE = Path(BASE / 'native-access.json')
SOCKET = '/run/xiaomi-plugin-hub/http.sock'
API_NAMES = ('plugin_list', 'plugin_control', 'get_app_list', 'get_open_history')
SOURCE = Path(__file__).resolve().parents[1]


def entry_descriptor() -> dict:
    return {
        'status': 'running', 'install': True, 'enable': True, 'upgrade': False,
        'icon': '/icon/pluginhub.svg',
        'frontend': {
            'title': '社区插件市场', 'desc': '管理社区插件', 'type': 'url',
            'permission': ['admin'], 'dev_type': [1, 2, 3, 4],
            'url': [{'dev_type': [1, 2, 3, 4], 'url': '/index.html#/'}],
            'sortid': 11002, 'widget': [],
        },
        'info': {
            'plugin': 'pluginhub', 'name': '社区插件市场', 'id': 11002,
            'version': '1.0.0', 'tags': ['store', 'community'],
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
    blocks.append(f'''location ~ ^/plugin/(?:u?{user_id[1:]})/pluginhub(?:/.*)?$ {{
    include /etc/nginx/fastcgi_params;
    fastcgi_param SCRIPT_FILENAME {runtime}/native-page.cgi;
    fastcgi_param NAS_AUTH_METHOD "3";
    fastcgi_param NAS_SET_USER "0";
    fastcgi_pass unix:/var/run/fcgi.sock;
}}''')
    return '\n\n'.join(blocks) + '\n'


class UnixConnection(http.client.HTTPConnection):
    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(SOCKET)


def page_request(env: Mapping[str, str], stream: BinaryIO, access: dict) -> tuple[int, list, bytes]:
    # USER is set by fcgi-cgi after NAS_AUTH_METHOD=3, never from an HTTP header.
    account = env.get('USER', '')
    if account not in access['allowed_users']:
        return 403, [('Content-Type', 'text/plain; charset=utf-8')], '此账号不在社区市场白名单中'.encode()
    path = urlsplit(env.get('REQUEST_URI', '/')).path
    owner = access['user_id']
    match = re.fullmatch(r'/plugin/(?:' + re.escape(owner) + '|' + re.escape(owner[1:]) + r')/pluginhub(/.*)?', path)
    if not match:
        return 404, [], b'Not found'
    method = env.get('REQUEST_METHOD', 'GET')
    if method not in ('GET', 'POST'):
        return 405, [], b'Method not allowed'
    length = int(env.get('CONTENT_LENGTH') or 0)
    if length < 0 or length > 65536:
        return 413, [], b'Request too large'
    headers = {'X-Xiaomi-Authenticated-User': account}
    for cgi_name, header in (
        ('HTTP_COOKIE', 'Cookie'), ('HTTP_X_HUB_SESSION', 'X-Hub-Session'),
        ('HTTP_X_CSRF_TOKEN', 'X-CSRF-Token'), ('CONTENT_TYPE', 'Content-Type'),
    ):
        if env.get(cgi_name):
            headers[header] = env[cgi_name]
    connection = UnixConnection('localhost', timeout=60)
    try:
        connection.request(method, f'/plugin/{owner}/pluginhub' + (match[1] or '/'), stream.read(length), headers)
        response = connection.getresponse()
        allowed = {'content-type', 'set-cookie', 'content-security-policy', 'x-frame-options', 'x-content-type-options'}
        return response.status, [(k, v) for k, v in response.getheaders() if k.lower() in allowed], response.read()
    finally:
        connection.close()


def cgi_main() -> None:
    try:
        access = json.loads(ACCESS_FILE.read_text(encoding='utf-8'))
        status, headers, body = page_request(os.environ, sys.stdin.buffer, access)
    except (OSError, ValueError, http.client.HTTPException):
        status, headers, body = 503, [], b'Community market unavailable'
    output = f'Status: {status}\r\nCache-Control: no-store\r\n'.encode()
    output += b''.join(f'{name}: {value}\r\n'.encode() for name, value in headers)
    sys.stdout.buffer.write(output + f'Content-Length: {len(body)}\r\n\r\n'.encode() + body)


def install(user_id: str, root: Path, catalog: Path) -> None:
    nginx = render_nginx(user_id)
    def target(path: str | Path) -> Path:
        return root / Path(path).as_posix().lstrip('/')
    base = target(BASE)
    runtime = base / 'current'
    runtime.mkdir(parents=True, exist_ok=True)
    # The payload contains only project sources and the already verified public catalog.
    for directory in ('hub', 'adapters/hub-store', 'adapters/hub-restore'):
        source = SOURCE / directory
        if source.resolve() != (runtime / directory).resolve():
            shutil.copytree(source, runtime / directory, dirs_exist_ok=True, ignore=shutil.ignore_patterns('__pycache__'))
    if catalog.resolve() != (base / 'catalog').resolve():
        shutil.copytree(catalog, base / 'catalog', dirs_exist_ok=True)
    atomic_write_json(base / 'native-access.json', {'user_id': user_id, 'allowed_users': [user_id]}, mode=0o600)
    atomic_write_json(base / 'native-entry.json', entry_descriptor(), mode=0o644)
    atomic_write_json(runtime / 'hub/web/config', entry_descriptor()['frontend'])
    for name in ('native-api.cgi', 'native-page.cgi'):
        (runtime / 'adapters/hub-store' / name).chmod(0o755)
    if not (base / 'admin-token').exists():
        import secrets
        (base / 'admin-token').write_text(secrets.token_urlsafe(48), encoding='ascii')
        (base / 'admin-token').chmod(0o600)
    service = (SOURCE / 'adapters/hub-store/xiaomi-plugin-hub.service').read_text(encoding='utf-8')
    service = service.replace('__NAS_USER_ID__', user_id).replace(
        '--socket-group www-data', '--socket-group www-data --native-access-file /data/plugin/plugin-hub/native-access.json')
    for path, text in (
        ('/etc/systemd/system/xiaomi-plugin-hub.service', service),
        ('/etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf', nginx),
    ):
        p = target(path); p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text, encoding='utf-8', newline='\n')
    icon = target('/data/plugin/www/icon/pluginhub.svg')
    icon.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SOURCE / 'hub/web/icon.svg', icon)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--user-id')
    parser.add_argument('--root', type=Path, default=Path('/'))
    parser.add_argument('--catalog', type=Path)
    parser.add_argument('--withdraw', action='store_true', help='Remove owned entry files after stopping the market service')
    args = parser.parse_args()
    if args.withdraw:
        withdraw(args.root)
        return
    if not args.user_id or not args.catalog:
        parser.error('Installation requires --user-id and --catalog')
    install(args.user_id, args.root, args.catalog)


def withdraw(root: Path) -> None:
    # Stop/disable the service before this step, then reload systemd and Nginx.
    for name in (
        '/etc/systemd/system/xiaomi-plugin-hub.service',
        '/etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf',
        '/data/plugin/www/icon/pluginhub.svg',
        str(BASE / 'native-access.json'), str(BASE / 'native-entry.json'),
    ):
        (root / name.lstrip('/')).unlink(missing_ok=True)


if __name__ == '__main__':
    main()
