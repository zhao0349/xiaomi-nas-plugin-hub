"""Native-entry metadata, CGI account boundary and isolated deployment checks."""
import io
import json
import tempfile
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hub.native_entry import cgi_main, install, page_request, withdraw
from hub.server import HubRequestHandler


class NativeEntryTest(unittest.TestCase):
    def test_single_entry_install_keeps_firmware_registries_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = root / 'catalog'; catalog.mkdir()
            (catalog / 'catalog.json').write_text('{}')
            registries = [root / f'data/plugin/{name}.list' for name in ('server', 'u10001', 'u10002')]
            for registry in registries:
                registry.parent.mkdir(parents=True, exist_ok=True)
                registry.write_bytes(b'{"official":{"install":true}}\n')
            install('u10001', root, catalog)
            for registry in registries:
                self.assertEqual(registry.read_bytes(), b'{"official":{"install":true}}\n')
            base = root / 'data/plugin/plugin-hub'
            entry = json.loads((base / 'native-entry.json').read_text(encoding='utf-8'))
            self.assertEqual(entry['info']['plugin'], 'pluginhub')
            self.assertEqual(entry['frontend']['url'][0]['url'], '/index.html#/')
            self.assertEqual(json.loads((base / 'current/hub/web/config').read_text(encoding='utf-8')), entry['frontend'])
            self.assertEqual(json.loads((base / 'native-access.json').read_text()), {'user_id': 'u10001', 'allowed_users': ['u10001']})
            proxy_tok = (base / 'gateway-proxy-token').read_text(encoding='utf-8').strip()
            self.assertGreaterEqual(len(proxy_tok), 32)
            config = (root / 'etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf').read_text()
            self.assertIn('location = /cgi-bin/luci/plugincenter/plugin_control', config)
            self.assertIn('NAS_AUTH_METHOD "3"', config)
            self.assertEqual((root / 'data/plugin/www/icon/pluginhub.icon').read_bytes()[:8], b'\x89PNG\r\n\x1a\n')
            withdraw(root)
            self.assertFalse((root / 'etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf').exists())
            self.assertTrue((base / 'catalog/catalog.json').exists())
            for registry in registries:
                self.assertEqual(registry.read_bytes(), b'{"official":{"install":true}}\n')

    def test_non_whitelisted_account_cannot_forward_even_with_owner_session_or_headers(self):
        with patch('hub.native_entry.UnixConnection') as connection:
            status, _, _ = page_request({
                'USER': 'u10002', 'HTTP_X_XIAOMI_AUTHENTICATED_USER': 'u10001',
                'HTTP_COOKIE': 'xiaomi_plugin_hub_session=owner-token',
                'REQUEST_URI': '/plugin/10001/pluginhub/index.html',
            }, io.BytesIO(), {'user_id': 'u10001', 'allowed_users': ['u10001']})
            self.assertEqual(status, 403)
            connection.assert_not_called()

    def test_bridge_uses_verified_account_and_passes_csrf_without_client_identity_headers(self):
        with patch('hub.native_entry.UnixConnection') as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 200; response.getheaders.return_value = []; response.read.return_value = b'{}'
            status, _, _ = page_request({
                'USER': 'u10001', 'HTTP_X_XIAOMI_AUTHENTICATED_USER': 'u10002',
                'HTTP_X_CSRF_TOKEN': 'csrf', 'HTTP_X_HUB_SESSION': 'session',
                'REQUEST_URI': '/plugin/10001/pluginhub/api/install',
                'REQUEST_METHOD': 'POST', 'CONTENT_LENGTH': '2',
            }, io.BytesIO(b'{}'), {'user_id': 'u10001', 'allowed_users': ['u10001']}, proxy_token='gw-shared-secret-token-2026')
            self.assertEqual(status, 200)
            method, path, body, headers = connection.return_value.request.call_args.args
            self.assertEqual((method, path, body), ('POST', '/plugin/u10001/pluginhub/api/install', b'{}'))
            self.assertEqual(headers['X-Xiaomi-Authenticated-User'], 'u10001')
            self.assertEqual(headers['X-Xiaomi-Proxy-Token'], 'gw-shared-secret-token-2026')
            self.assertEqual(headers['X-CSRF-Token'], 'csrf')
            self.assertNotIn('X-Xiaomi-Client-DN', headers)

    def test_child_bridge_keeps_device_session_and_rewrites_navigation_prefix(self):
        with tempfile.TemporaryDirectory() as tmp, patch('hub.native_entry.UnixConnection') as connection:
            state_dir = Path(tmp)
            (state_dir / 'devicemanager.json').write_text(json.dumps({
                'managed': True,
                'userId': 'u10001',
                'manifest': {'id': 'devicemanager', 'firstPartySocketBridge': True},
            }))
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.getheaders.return_value = [('Content-Type', 'text/html'), ('Set-Cookie', 'dm=token; Path=/plugin/u10001/devicemanager/')]
            response.read.return_value = b'<meta content="__COMMUNITY_BASE_PATH__">'
            status, headers, body = page_request({
                'USER': 'u10001', 'REQUEST_URI': '/plugin/10001/pluginhub/apps/devicemanager/index.html',
                'HTTP_X_HUB_SESSION': 'parent-session', 'HTTP_X_DEVICEMANAGER_SESSION': 'child-session',
                'HTTP_COOKIE': 'xiaomi_plugin_hub_session=parent; xiaomi_devicemanager_session=child; token=nas-token',
            }, io.BytesIO(), {'user_id': 'u10001', 'allowed_users': ['u10001']}, state_dir)
            self.assertEqual(status, 200)
            self.assertIn(b'/plugin/10001/pluginhub/apps/devicemanager', body)
            self.assertIn('Path=/plugin/10001/pluginhub/apps/devicemanager/', dict(headers)['Set-Cookie'])
            args = connection.return_value.request.call_args.args
            self.assertEqual(args[1], '/plugin/u10001/devicemanager/index.html')
            self.assertEqual(args[3]['X-DeviceManager-Session'], 'child-session')
            self.assertNotIn('X-Hub-Session', args[3])
            self.assertEqual(args[3]['Cookie'], 'xiaomi_devicemanager_session=child')
            self.assertEqual(connection.call_args.kwargs['socket_path'], '/run/xiaomi-device-manager/http.sock')

    def test_desktop_drive_prefix_does_not_enter_api_or_icon_url(self):
        module = Path('hub/web/navigation.js').resolve().as_posix()
        script = f"const n=require({json.dumps(module)}); console.log(JSON.stringify(['/plugin/10001/pluginhub/index.html','/C:/plugin/10001/pluginhub/index.html'].map(p=>n.resourceUrl(n.basePrefix(p),'api/catalog'))));"
        output = subprocess.run(['node', '-e', script], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(output.stdout), ['/plugin/10001/pluginhub/api/catalog'] * 2)

    def test_device_view_mount_return_and_cleanup_preserve_host_document(self):
        subprocess.run(['node', 'tests/device_manager_view.cjs'], check=True, capture_output=True, text=True)

    def test_backend_rechecks_account_even_with_existing_market_session(self):
        handler = object.__new__(HubRequestHandler)
        handler.path = '/plugin/u10001/pluginhub/index.html'
        handler.server = SimpleNamespace(
            user_id='u10001',
            uid_num='10001',
            admin_users={'u10001'},
            dev=False,
            trusted_proxy=True,
            proxy_token=None,
            cgi_proxy_token=None,
            require_account_header=True,
        )
        # With proxy_token=None and cgi_proxy_token=None, spoofed X-Xiaomi-Authenticated-User MUST fail closed even when require_account_header=True,
        # while direct Nginx mTLS MUST still succeed.
        for headers, denied in (
            ({'X-Xiaomi-Authenticated-User': 'u10001'}, True),
            ({'X-Xiaomi-Authenticated-User': 'u10002'}, True),
            ({'X-Xiaomi-Authenticated-User': 'u10001', 'X-Xiaomi-Client-DN': 'CN=nas.10001.client', 'X-Xiaomi-Client-Verify': 'SUCCESS'}, True),
            ({'X-Xiaomi-Client-DN': 'CN=nas.10001.client', 'X-Xiaomi-Client-Verify': 'SUCCESS'}, False),
        ):
            handler.headers = headers
            self.assertEqual(handler._has_conflicting_client_identity(), denied)

        # With cgi_proxy_token configured (Unix dual-channel), CGI channel succeeds ONLY with matching X-Xiaomi-Proxy-Token + allowed user,
        # and direct mTLS channel ALSO coexists cleanly without X-Xiaomi-Proxy-Token.
        handler.server.cgi_proxy_token = 'gw-shared-proxy-token-2026'
        for headers, denied in (
            ({'X-Xiaomi-Authenticated-User': 'u10001'}, True),
            ({'X-Xiaomi-Authenticated-User': 'u10001', 'X-Xiaomi-Proxy-Token': 'wrong-token'}, True),
            ({'X-Xiaomi-Authenticated-User': 'u10002', 'X-Xiaomi-Proxy-Token': 'gw-shared-proxy-token-2026'}, True),
            ({'X-Xiaomi-Proxy-Token': 'gw-shared-proxy-token-2026'}, True),
            ({'X-Xiaomi-Proxy-Token': 'wrong-token', 'X-Xiaomi-Client-DN': 'CN=nas.10001.client', 'X-Xiaomi-Client-Verify': 'SUCCESS'}, True),
            ({'X-Xiaomi-Authenticated-User': 'u10001', 'X-Xiaomi-Proxy-Token': 'gw-shared-proxy-token-2026'}, False),
            ({'X-Xiaomi-Client-DN': 'CN=nas.10001.client', 'X-Xiaomi-Client-Verify': 'SUCCESS'}, False),
        ):
            handler.headers = headers
            self.assertEqual(handler._has_conflicting_client_identity(), denied)

        # With channel proxy_token configured (TCP reverse proxy), omitting X-Xiaomi-Proxy-Token MUST reject even valid mTLS headers.
        handler.server.cgi_proxy_token = None
        handler.server.proxy_token = 'tcp-channel-proxy-token-2026'
        handler.headers = {'X-Xiaomi-Client-DN': 'CN=nas.10001.client', 'X-Xiaomi-Client-Verify': 'SUCCESS'}
        self.assertTrue(handler._has_conflicting_client_identity())
        handler.headers = {
            'X-Xiaomi-Proxy-Token': 'tcp-channel-proxy-token-2026',
            'X-Xiaomi-Client-DN': 'CN=nas.10001.client',
            'X-Xiaomi-Client-Verify': 'SUCCESS',
        }
        self.assertFalse(handler._has_conflicting_client_identity())

        handler.server.require_account_header = False
        handler.server.proxy_token = None
        handler.server.cgi_proxy_token = None
        handler.headers = {'X-Xiaomi-Authenticated-User': 'u10001'}
        self.assertTrue(handler._has_conflicting_client_identity())



    def test_non_trailing_slash_entry_redirects_preserving_query_string(self):
        with tempfile.TemporaryDirectory() as tmp, patch('hub.native_entry.UnixConnection') as connection:
            state_dir = Path(tmp)
            (state_dir / 'devicemanager.json').write_text(json.dumps({
                'managed': True,
                'userId': 'u10001',
                'manifest': {'id': 'devicemanager', 'firstPartySocketBridge': True},
            }))
            for uri, expected in (
                ('/plugin/10001/pluginhub?channel=stable', '/plugin/10001/pluginhub/?channel=stable'),
                ('/plugin/u10001/pluginhub', '/plugin/u10001/pluginhub/'),
                ('/plugin/10001/pluginhub/apps/devicemanager?tab=ups', '/plugin/10001/pluginhub/apps/devicemanager/?tab=ups'),
            ):
                status, headers, body = page_request({
                    'USER': 'u10001',
                    'REQUEST_URI': uri,
                    'REQUEST_METHOD': 'GET',
                }, io.BytesIO(), {'user_id': 'u10001', 'allowed_users': ['u10001']}, state_dir)
                self.assertEqual(status, 302)
                self.assertEqual(dict(headers)['Location'], expected)
                self.assertEqual(body, b'')
            connection.assert_not_called()

    def test_legacy_installation_requires_first_party_socket_bridge_flag_before_routing(self):
        with tempfile.TemporaryDirectory() as tmp, patch('hub.native_entry.UnixConnection') as connection:
            state_dir = Path(tmp)
            # A previously installed upstream `pcbackup` bundle without `firstPartySocketBridge: true` MUST return 404
            # rather than connecting to an unstarted `/run/xiaomi-pcbackup/http.sock`!
            (state_dir / 'pcbackup.json').write_text(json.dumps({
                'managed': True, 'userId': 'u10001', 'manifest': {'id': 'pcbackup'},
            }))
            status_legacy, _, _ = page_request({
                'USER': 'u10001',
                'REQUEST_URI': '/plugin/10001/pluginhub/apps/pcbackup/api/status',
                'REQUEST_METHOD': 'GET',
            }, io.BytesIO(), {'user_id': 'u10001', 'allowed_users': ['u10001']}, state_dir)
            self.assertEqual(status_legacy, 404)
            connection.assert_not_called()

            # Once packaged with `"firstPartySocketBridge": true`, isolated socket routing activates cleanly
            (state_dir / 'pcbackup.json').write_text(json.dumps({
                'managed': True,
                'userId': 'u10001',
                'manifest': {'id': 'pcbackup', 'firstPartySocketBridge': True},
            }))
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.getheaders.return_value = [('Content-Type', 'application/json')]
            response.read.return_value = b'{"ok":true}'
            status_active, _, body_active = page_request({
                'USER': 'u10001',
                'REQUEST_URI': '/plugin/10001/pluginhub/apps/pcbackup/api/status',
                'REQUEST_METHOD': 'GET',
                'HTTP_X_PCBACKUP_SESSION': 'pcb-tok',
            }, io.BytesIO(), {'user_id': 'u10001', 'allowed_users': ['u10001']}, state_dir)
            self.assertEqual(status_active, 200)
            self.assertEqual(body_active, b'{"ok":true}')
            self.assertEqual(connection.call_args.kwargs['socket_path'], '/run/xiaomi-pcbackup/http.sock')

    def test_route_aware_post_body_limits_allow_pcbackup_chunks_while_capping_other_routes(self):
        import base64
        with tempfile.TemporaryDirectory() as tmp, patch('hub.native_entry.UnixConnection') as connection:
            state_dir = Path(tmp)
            (state_dir / 'pcbackup.json').write_text(json.dumps({
                'managed': True,
                'userId': 'u10001',
                'manifest': {'id': 'pcbackup', 'firstPartySocketBridge': True},
            }))
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.getheaders.return_value = [('Content-Type', 'application/json')]
            response.read.return_value = b'{"ok":true}'

            # 1. Base64-encoded 64 KiB raw chunk (> 87 KB JSON body) succeeds on `/apps/pcbackup/api/jobs/chunk`
            chunk_payload = json.dumps({
                'jobId': 'job-1',
                'sessionId': 'sess-1',
                'relPath': 'photo.raw',
                'offset': 0,
                'dataBase64': base64.b64encode(b'X' * 65536).decode('ascii'),
            }).encode('utf-8')
            self.assertGreater(len(chunk_payload), 65536)
            status_chunk, _, _ = page_request({
                'USER': 'u10001',
                'REQUEST_URI': '/plugin/10001/pluginhub/apps/pcbackup/api/jobs/chunk',
                'REQUEST_METHOD': 'POST',
                'CONTENT_LENGTH': str(len(chunk_payload)),
                'CONTENT_TYPE': 'application/json',
            }, io.BytesIO(chunk_payload), {'user_id': 'u10001', 'allowed_users': ['u10001']}, state_dir)
            self.assertEqual(status_chunk, 200)

            # 2. Other routes keep the strict 65,536-byte ceiling (returning 413 before opening socket)
            connection.reset_mock()
            status_other, _, _ = page_request({
                'USER': 'u10001',
                'REQUEST_URI': '/plugin/10001/pluginhub/apps/pcbackup/api/jobs',
                'REQUEST_METHOD': 'POST',
                'CONTENT_LENGTH': str(len(chunk_payload)),
                'CONTENT_TYPE': 'application/json',
            }, io.BytesIO(chunk_payload), {'user_id': 'u10001', 'allowed_users': ['u10001']}, state_dir)
            self.assertEqual(status_other, 413)
            connection.assert_not_called()

            # 3. dockerctl POST /api/compose/up accepts payloads between 64 KiB and 128 KiB
            (state_dir / 'dockerctl.json').write_text(json.dumps({
                'managed': True,
                'userId': 'u10001',
                'manifest': {'id': 'dockerctl', 'firstPartySocketBridge': True},
            }))
            compose_payload = b'x' * (96 * 1024)
            upstream_compose = SimpleNamespace(
                status=200,
                getheaders=lambda: [('Content-Type', 'application/json')],
                read=lambda: b'{"ok":true}',
            )
            connection.return_value.getresponse.return_value = upstream_compose
            status_compose, _, _ = page_request({
                'USER': 'u10001',
                'REQUEST_URI': '/plugin/10001/pluginhub/apps/dockerctl/api/compose/up',
                'REQUEST_METHOD': 'POST',
                'CONTENT_LENGTH': str(len(compose_payload)),
                'CONTENT_TYPE': 'application/json',
            }, io.BytesIO(compose_payload), {'user_id': 'u10001', 'allowed_users': ['u10001']}, state_dir)
            self.assertEqual(status_compose, 200)

    def test_bridge_forwards_allowed_business_query_params_while_stripping_firmware_tokens(self):
        with tempfile.TemporaryDirectory() as tmp, patch('hub.native_entry.UnixConnection') as connection:
            state_dir = Path(tmp)
            (state_dir / 'webdav.json').write_text(json.dumps({
                'managed': True,
                'userId': 'u10001',
                'manifest': {'id': 'webdav', 'firstPartySocketBridge': True},
            }))
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.getheaders.return_value = [('Content-Type', 'application/json')]
            response.read.return_value = b'{"ok":true,"target":"remote","directories":["/Photos"]}'

            status, _, _ = page_request({
                'USER': 'u10001',
                'REQUEST_URI': (
                    '/plugin/10001/pluginhub/apps/webdav/api/directories'
                    '?target=remote&connectionId=conn-abc123&parent=%2FBackup&token=fw-secret&stok=luci-secret'
                ),
                'REQUEST_METHOD': 'GET',
            }, io.BytesIO(), {'user_id': 'u10001', 'allowed_users': ['u10001']}, state_dir)
            self.assertEqual(status, 200)
            forwarded_method, forwarded_uri, _, _ = connection.return_value.request.call_args.args
            self.assertEqual(forwarded_method, 'GET')
            self.assertEqual(
                forwarded_uri,
                '/plugin/u10001/webdav/api/directories?target=remote&connectionId=conn-abc123&parent=%2FBackup',
            )
            self.assertNotIn('fw-secret', forwarded_uri)
            self.assertNotIn('luci-secret', forwarded_uri)

    def test_gateway_enforces_post_origin_and_forwards_verified_peer_context(self):
        with tempfile.TemporaryDirectory() as tmp, patch('hub.native_entry.UnixConnection') as connection:
            state_dir = Path(tmp)
            for bad_env in (
                {
                    'HTTP_HOST': '192.168.31.10:8443',
                    'HTTP_ORIGIN': 'https://evil.attacker.example',
                    'HTTP_SEC_FETCH_SITE': 'cross-site',
                },
                {
                    'HTTP_HOST': '192.168.31.10:8443',
                    'HTTP_ORIGIN': 'https://192.168.31.10:9443',
                    'HTTP_SEC_FETCH_SITE': 'same-site',
                },
                {
                    'HTTP_HOST': '192.168.31.10:8443',
                    'HTTP_ORIGIN': 'https://192.168.31.10:8443',
                    'HTTP_SEC_FETCH_SITE': 'cross-site',
                },
                {
                    'HTTP_HOST': '192.168.31.10:8443',
                    'HTTP_ORIGIN': 'javascript:alert(1)',
                },
                {
                    'HTTP_HOST': '192.168.31.10:8443\r\nX-Injected: pwned',
                },
            ):
                status_bad, _, _ = page_request({
                    'USER': 'u10001',
                    'REQUEST_URI': '/plugin/10001/pluginhub/api/install',
                    'REQUEST_METHOD': 'POST',
                    'CONTENT_LENGTH': '2',
                    **bad_env,
                }, io.BytesIO(b'{}'), {'user_id': 'u10001', 'allowed_users': ['u10001']}, state_dir)
                self.assertEqual(status_bad, 403)
            connection.assert_not_called()

            upstream = SimpleNamespace(
                status=200,
                getheaders=lambda: [('Content-Type', 'application/json')],
                read=lambda: b'{"ok":true}',
            )
            connection.return_value.getresponse.return_value = upstream
            status_ok, _, _ = page_request({
                'USER': 'u10001',
                'REQUEST_URI': '/plugin/10001/pluginhub/api/install',
                'REQUEST_METHOD': 'POST',
                'CONTENT_LENGTH': '2',
                'HTTP_HOST': '192.168.31.10:8443',
                'HTTP_ORIGIN': 'https://192.168.31.10:8443',
                'HTTP_SEC_FETCH_SITE': 'same-origin',
                'REMOTE_ADDR': '192.168.31.55',
                'HTTP_X_REAL_IP': '10.0.0.99',
                'HTTP_USER_AGENT': 'XiaomiNasApp/1.0.9',
            }, io.BytesIO(b'{}'), {'user_id': 'u10001', 'allowed_users': ['u10001']}, state_dir)
            self.assertEqual(status_ok, 200)
            forwarded_headers = connection.return_value.request.call_args.args[3]
            self.assertEqual(forwarded_headers['Host'], '192.168.31.10:8443')
            self.assertEqual(forwarded_headers['Origin'], 'https://192.168.31.10:8443')
            self.assertEqual(forwarded_headers['Sec-Fetch-Site'], 'same-origin')
            self.assertEqual(forwarded_headers['X-Real-IP'], '192.168.31.55')
            self.assertEqual(forwarded_headers['User-Agent'], 'XiaomiNasApp/1.0.9')

            # app_proxy gateway permits non-web app host origins (file://, null) with cross-site fetch metadata,
            # while lan_direct gateway mode rejects them fail-closed with 403 CROSS_ORIGIN_DENIED.
            for app_origin_env in (
                {
                    'HTTP_HOST': '192.168.31.10:8443',
                    'HTTP_ORIGIN': 'file://',
                    'HTTP_SEC_FETCH_SITE': 'cross-site',
                },
                {
                    'HTTP_HOST': '192.168.31.10:8443',
                    'HTTP_ORIGIN': 'null',
                    'HTTP_SEC_FETCH_SITE': 'cross-site',
                },
            ):
                status_app, _, _ = page_request({
                    'USER': 'u10001',
                    'REQUEST_URI': '/plugin/10001/pluginhub/api/install',
                    'REQUEST_METHOD': 'POST',
                    'CONTENT_LENGTH': '2',
                    **app_origin_env,
                }, io.BytesIO(b'{}'), {'user_id': 'u10001', 'allowed_users': ['u10001']}, state_dir)
                self.assertEqual(status_app, 200)

            dm_tok_file = Path(tmp) / 'data' / 'plugin' / 'xiaomi-device-manager' / 'gateway-proxy-token'
            dm_tok_file.parent.mkdir(parents=True, exist_ok=True)
            dm_tok_file.write_text('dm-plugin-proxy-token-secret-2026\n', encoding='utf-8')
            (state_dir / 'devicemanager.json').write_text(
                json.dumps({
                    'managed': True,
                    'userId': 'u10001',
                    'manifest': {'id': 'devicemanager', 'firstPartySocketBridge': True},
                }),
                encoding='utf-8',
            )
            connection.reset_mock()
            for lan_bad_env in (
                {
                    'HTTP_HOST': '192.168.31.10:8443',
                    'HTTP_ORIGIN': 'file://',
                    'HTTP_SEC_FETCH_SITE': 'cross-site',
                },
                {
                    'HTTP_HOST': '192.168.31.10:8443',
                    'HTTP_ORIGIN': 'null',
                },
                {
                    'HTTP_HOST': '192.168.31.10:8443',
                    'HTTP_SEC_FETCH_SITE': 'cross-site',
                },
            ):
                status_lan_bad, _, body_lan_bad = page_request(
                    {
                        'USER': 'u10001',
                        'REQUEST_URI': '/plugin/10001/pluginhub/apps/devicemanager/api/ups/policy',
                        'REQUEST_METHOD': 'POST',
                        'CONTENT_LENGTH': '2',
                        **lan_bad_env,
                    },
                    io.BytesIO(b'{}'),
                    {'user_id': 'u10001', 'allowed_users': ['u10001']},
                    state_dir,
                    nas_root=Path(tmp),
                    lan_market_prefix='/plugin/10001/pluginhub',
                    proxy_token='hub-proxy-token-different-from-plugin',
                )
                self.assertEqual(status_lan_bad, 403)
                self.assertEqual(json.loads(body_lan_bad.decode('utf-8'))['errorCode'], 'CROSS_ORIGIN_DENIED')
            connection.assert_not_called()

    def test_cross_origin_denial_emits_redacted_zero_secret_stderr_log(self):
        with tempfile.TemporaryDirectory() as tmp, patch('hub.native_entry.UnixConnection') as connection:
            state_dir = Path(tmp)
            err_buf = io.StringIO()
            with patch('sys.stderr', err_buf):
                status, _, body = page_request(
                    {
                        'USER': 'u10001',
                        'REQUEST_URI': '/plugin/10001/pluginhub/api/install?v=1',
                        'REQUEST_METHOD': 'POST',
                        'CONTENT_LENGTH': '2',
                        'REMOTE_ADDR': '192.168.31.77',
                        'HTTP_HOST': '192.168.31.10:8443',
                        'HTTP_ORIGIN': 'https://secret-evil.example:8443',
                        'HTTP_SEC_FETCH_SITE': 'cross-site',
                        'HTTP_COOKIE': 'xiaomi_plugin_hub_session=tok-secret-123',
                        'HTTP_X_HUB_SESSION': 'tok-secret-123',
                        'HTTP_X_CSRF_TOKEN': 'csrf-secret-456',
                    },
                    io.BytesIO(b'{}'),
                    {'user_id': 'u10001', 'allowed_users': ['u10001']},
                    state_dir,
                )
            self.assertEqual(status, 403)
            self.assertEqual(json.loads(body.decode('utf-8'))['errorCode'], 'CROSS_ORIGIN_DENIED')
            connection.assert_not_called()
            logged = err_buf.getvalue()
            lines = [ln for ln in logged.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1)
            line = lines[0]
            self.assertIn('CROSS_ORIGIN_DENIED', line)
            self.assertIn('channel=app_proxy', line)
            self.assertIn('method=POST', line)
            self.assertIn('origin_state=scheme=https', line)
            self.assertIn('origin_host_match=false', line)
            self.assertIn('has_host=true', line)
            self.assertIn('sec_fetch_site=cross-site', line)
            for forbidden_secret in (
                'secret-evil.example',
                '192.168.31.10',
                '192.168.31.77',
                'tok-secret-123',
                'csrf-secret-456',
                'u10001',
                '/plugin/10001',
            ):
                self.assertNotIn(forbidden_secret, line)

    def test_build_catalog_rejects_non_boolean_first_party_socket_bridge_in_spec(self):
        from scripts.build_catalog import build_plugin_bundle
        from hub.signing import ensure_signing_key

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapter_dir = root / 'bad-adapter'
            ui_dir = adapter_dir / 'ui'
            rt_dir = adapter_dir / 'runtime'
            assets_dir = adapter_dir / 'assets'
            ui_dir.mkdir(parents=True)
            rt_dir.mkdir(parents=True)
            assets_dir.mkdir(parents=True)
            (ui_dir / 'index.html').write_text('<html></html>', encoding='utf-8')
            (rt_dir / 'server.py').write_text('#!/usr/bin/env python3\n', encoding='utf-8')
            (assets_dir / 'icon.png').write_bytes(b'\x89PNG\r\n\x1a\n')
            (adapter_dir / 'xiaomi-bad.service').write_text('[Unit]\n', encoding='utf-8')
            (adapter_dir / 'xiaomi-bad.conf').write_text('# nginx\n', encoding='utf-8')
            spec = {
                'id': 'devicemanager',
                'name': 'Bad Flag Spec',
                'version': '1.0.0',
                'category': 'monitoring',
                'summary': 'test',
                'upstreamSource': 'local',
                'upstreamSubdir': 'bad-adapter',
                'pluginId': 11001,
                'port': 18080,
                'releaseRoot': '/data/plugin/xiaomi-device-manager',
                'uiKey': 'devicemanager',
                'iconSource': 'assets/icon.png',
                'iconName': 'xiaomi-device-manager.icon',
                'runtime': {'runtime/server.py': 'server.py'},
                'ui': 'ui',
                'serviceTemplate': 'xiaomi-bad.service',
                'service': 'xiaomi-bad.service',
                'nginxTemplate': 'xiaomi-bad.conf',
                'nginx': 'xiaomi-bad.conf',
                'healthPath': '/healthz',
                'firstPartySocketBridge': 'false',
                'registry': {'frontend': {'url': []}, 'info': {}},
            }
            (adapter_dir / 'spec.json').write_text(json.dumps(spec), encoding='utf-8')
            key_file = root / 'signing.pem'
            ensure_signing_key(key_file, root / 'pub.pem', create=True)
            with self.assertRaisesRegex(RuntimeError, 'must be a JSON boolean'):
                build_plugin_bundle(
                    adapter_dir=adapter_dir,
                    upstream_root=root,
                    catalog_dir=root / 'cat',
                    signing_key=key_file,
                    allow_unverified_source=True,
                )

    def test_native_bridge_rewrites_only_html_and_rejects_bad_content_length_or_corrupt_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / 'state'
            state_dir.mkdir(parents=True)
            (state_dir / 'devicemanager.json').write_text(
                json.dumps({
                    'managed': True,
                    'userId': 'u10001',
                    'manifest': {'id': 'devicemanager', 'firstPartySocketBridge': True},
                }),
                encoding='utf-8',
            )
            (state_dir / 'brokenapp.json').write_text('{corrupt', encoding='utf-8')
            access = {'user_id': 'u10001', 'allowed_users': ['u10001']}

            with patch('hub.native_entry.UnixConnection') as connection:
                resp = connection.return_value.getresponse.return_value
                # 1. JS bundle containing '__COMMUNITY_BASE_PATH__' literal MUST remain unmutated
                js_payload = b'const sentinel = "__COMMUNITY_BASE_PATH__";'
                resp.status = 200
                resp.getheaders.return_value = [('Content-Type', 'application/javascript; charset=utf-8')]
                resp.read.return_value = js_payload
                status_js, _, body_js = page_request({
                    'USER': 'u10001',
                    'REQUEST_METHOD': 'GET',
                    'REQUEST_URI': '/plugin/10001/pluginhub/apps/devicemanager/assets/devicemanager.js',
                }, io.BytesIO(), access, state_dir=state_dir)
                self.assertEqual(status_js, 200)
                self.assertEqual(body_js, js_payload)

                # 2. HTML document DOES get rewritten to public_prefix
                resp.getheaders.return_value = [('Content-Type', 'text/html; charset=utf-8')]
                resp.read.return_value = b'<meta name="base" content="__COMMUNITY_BASE_PATH__">'
                status_html, _, body_html = page_request({
                    'USER': 'u10001',
                    'REQUEST_METHOD': 'GET',
                    'REQUEST_URI': '/plugin/10001/pluginhub/apps/devicemanager/index.html',
                }, io.BytesIO(), access, state_dir=state_dir)
                self.assertEqual(status_html, 200)
                self.assertEqual(body_html, b'<meta name="base" content="/plugin/10001/pluginhub/apps/devicemanager">')

                # 3. Headerless HTML snippet still gets rewritten while headerless JSON does not
                resp.getheaders.return_value = []
                resp.read.return_value = b'  <html>__COMMUNITY_BASE_PATH__</html>'
                status_hdrless, _, body_hdrless = page_request({
                    'USER': 'u10001',
                    'REQUEST_METHOD': 'GET',
                    'REQUEST_URI': '/plugin/10001/pluginhub/index.html',
                }, io.BytesIO(), access, state_dir=state_dir)
                self.assertEqual(status_hdrless, 200)
                self.assertEqual(body_hdrless, b'  <html>/plugin/10001/pluginhub</html>')

                # 4. Malformed CONTENT_LENGTH returns 400 cleanly without hitting upstream socket
                connection.reset_mock()
                status_cl, _, _ = page_request({
                    'USER': 'u10001',
                    'REQUEST_METHOD': 'POST',
                    'CONTENT_LENGTH': 'not-an-int',
                    'REQUEST_URI': '/plugin/10001/pluginhub/api/status',
                }, io.BytesIO(), access, state_dir=state_dir)
                self.assertEqual(status_cl, 400)
                connection.assert_not_called()

                # 5. Corrupt child state JSON fails closed with 404 (assuming known id via patch or valid id)
                with patch.dict('hub.native_entry.MANAGED_APP_BRIDGES', {'brokenapp': ('brokenapp', '/run/b.sock', ('H', 'H'), 'c')}):
                    status_corrupt, _, _ = page_request({
                        'USER': 'u10001',
                        'REQUEST_METHOD': 'GET',
                        'REQUEST_URI': '/plugin/10001/pluginhub/apps/brokenapp/index.html',
                    }, io.BytesIO(), access, state_dir=state_dir)
                    self.assertEqual(status_corrupt, 404)

    def test_native_entry_rejects_malformed_uri_origin_get_body_cookie_error_and_symlink_access_file(self):
        access = {'user_id': 'u10001', 'allowed_users': ['u10001']}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / 'state'
            state_dir.mkdir(parents=True)

            with patch('hub.native_entry.UnixConnection') as connection:
                response = connection.return_value.getresponse.return_value
                response.status = 200
                response.getheaders.return_value = [('Content-Type', 'application/json')]
                response.read.return_value = b'{"ok":true}'

                # 1. Malformed REQUEST_URI -> 400 cleanly without hitting Unix socket
                st_uri, _, _ = page_request({
                    'USER': 'u10001',
                    'REQUEST_METHOD': 'GET',
                    'REQUEST_URI': 'http://[::1/bad',
                }, io.BytesIO(), access, state_dir=state_dir)
                self.assertEqual(st_uri, 400)
                connection.assert_not_called()

                # 2. Malformed Origin on POST -> 403 CROSS_ORIGIN_DENIED without hitting Unix socket
                st_orig, _, body_orig = page_request({
                    'USER': 'u10001',
                    'REQUEST_METHOD': 'POST',
                    'CONTENT_LENGTH': '2',
                    'HTTP_HOST': '192.168.31.10:8443',
                    'HTTP_ORIGIN': 'http://[::1',
                    'REQUEST_URI': '/plugin/10001/pluginhub/api/status',
                }, io.BytesIO(b'{}'), access, state_dir=state_dir)
                self.assertEqual(st_orig, 403)
                self.assertEqual(json.loads(body_orig.decode('utf-8'))['errorCode'], 'CROSS_ORIGIN_DENIED')
                connection.assert_not_called()

                # 3. GET with CONTENT_LENGTH > 0 -> 400 without hitting Unix socket
                st_get_body, _, _ = page_request({
                    'USER': 'u10001',
                    'REQUEST_METHOD': 'GET',
                    'CONTENT_LENGTH': '2',
                    'REQUEST_URI': '/plugin/10001/pluginhub/api/status',
                }, io.BytesIO(b'{}'), access, state_dir=state_dir)
                self.assertEqual(st_get_body, 400)
                connection.assert_not_called()

                # 4. Clean GET passes body=None, omits Content-Type, and ignores CookieError
                st_ok, _, _ = page_request({
                    'USER': 'u10001',
                    'REQUEST_METHOD': 'GET',
                    'CONTENT_TYPE': 'application/json',
                    'HTTP_COOKIE': 'bad=1; $Port',
                    'REQUEST_URI': '/plugin/10001/pluginhub/api/status',
                }, io.BytesIO(), access, state_dir=state_dir)
                self.assertEqual(st_ok, 200)
                req_args = connection.return_value.request.call_args.args
                self.assertEqual(req_args[0], 'GET')
                self.assertIsNone(req_args[2])
                self.assertNotIn('Content-Type', req_args[3])
                self.assertNotIn('Cookie', req_args[3])

            # 5. cgi_main rejects symlinked ACCESS_FILE fail-closed with 503
            real_access = root / 'real-access.json'
            real_access.write_text(json.dumps(access), encoding='utf-8')
            sym_access = root / 'sym-access.json'
            try:
                sym_access.symlink_to(real_access)
                can_symlink = True
            except OSError:
                can_symlink = False
            if can_symlink:
                stdout_buf = io.BytesIO()
                fake_stdout = SimpleNamespace(buffer=stdout_buf)
                fake_stdin = SimpleNamespace(buffer=io.BytesIO())
                with (
                    patch('hub.native_entry.ACCESS_FILE', sym_access),
                    patch.dict('os.environ', {'USER': 'u10001', 'REQUEST_URI': '/plugin/10001/pluginhub/api/status'}, clear=True),
                    patch('sys.stdout', fake_stdout),
                    patch('sys.stdin', fake_stdin),
                ):
                    cgi_main()
                raw_cgi = stdout_buf.getvalue()
                self.assertIn(b'Status: 503', raw_cgi)
                self.assertIn(b'Community market unavailable', raw_cgi)

    def test_dockerctl_long_ops_and_operations_polling_timeouts_align_through_native_entry(self):
        from hub.native_entry import render_nginx

        repo_root = Path(__file__).resolve().parents[1]
        hub_conf = (repo_root / 'adapters' / 'hub-store' / 'xiaomi-plugin-hub.conf').read_text(encoding='utf-8')
        self.assertIn('proxy_read_timeout 90s;', hub_conf)
        nginx_rendered = render_nginx('u10001')
        self.assertIn('fastcgi_read_timeout 90s;', nginx_rendered)

        access = {'user_id': 'u10001', 'allowed_users': ['u10001']}
        with tempfile.TemporaryDirectory() as tmp, patch('hub.native_entry.UnixConnection') as connection:
            state_dir = Path(tmp)
            (state_dir / 'dockerctl.json').write_text(
                json.dumps({
                    'managed': True,
                    'userId': 'u10001',
                    'manifest': {'id': 'dockerctl', 'firstPartySocketBridge': True},
                }),
                encoding='utf-8',
            )
            resp = connection.return_value.getresponse.return_value
            resp.status = 202
            resp.getheaders.return_value = [('Content-Type', 'application/json')]
            resp.read.return_value = b'{"ok":true,"accepted":true,"operationId":"dk-op-123456abcdef","operationStatus":"running"}'

            for long_path, payload in (
                ('/api/compose/up', b'{"stackName":"s1","yaml":"services: {}"}'),
                ('/api/images/pull', b'{"image":"alpine:3.20"}'),
            ):
                connection.reset_mock()
                status, _, body = page_request({
                    'USER': 'u10001',
                    'REQUEST_URI': f'/plugin/10001/pluginhub/apps/dockerctl{long_path}',
                    'REQUEST_METHOD': 'POST',
                    'CONTENT_LENGTH': str(len(payload)),
                    'CONTENT_TYPE': 'application/json',
                }, io.BytesIO(payload), access, state_dir=state_dir)
                self.assertEqual(status, 202)
                self.assertEqual(connection.call_args.kwargs['timeout'], 75)
                self.assertEqual(json.loads(body.decode('utf-8'))['operationId'], 'dk-op-123456abcdef')

            connection.reset_mock()
            resp.status = 200
            resp.read.return_value = b'{"ok":true,"operationId":"dk-op-123456abcdef","operationStatus":"succeeded"}'
            status_poll, _, body_poll = page_request({
                'USER': 'u10001',
                'REQUEST_URI': '/plugin/10001/pluginhub/apps/dockerctl/api/operations?id=dk-op-123456abcdef',
                'REQUEST_METHOD': 'GET',
            }, io.BytesIO(), access, state_dir=state_dir)
            self.assertEqual(status_poll, 200)
            self.assertEqual(connection.call_args.kwargs['timeout'], 60)
            self.assertEqual(
                connection.return_value.request.call_args.args[1],
                '/plugin/u10001/dockerctl/api/operations?id=dk-op-123456abcdef',
            )
            self.assertEqual(json.loads(body_poll.decode('utf-8'))['operationStatus'], 'succeeded')

    def test_cgi_main_requires_valid_proxy_token_file_and_nginx_templates_strip_spoofed_headers(self):
        from hub.native_entry import PROXY_TOKEN_FILE

        repo_root = Path(__file__).resolve().parents[1]
        for conf_rel in (
            'adapters/devicemanager/xiaomi-device-manager.conf',
            'adapters/hub-store/xiaomi-plugin-hub.conf',
        ):
            conf_text = (repo_root / conf_rel).read_text(encoding='utf-8')
            self.assertIn('proxy_set_header X-Xiaomi-Authenticated-User "";', conf_text)
            self.assertIn('proxy_set_header X-Xiaomi-Client-Role "";', conf_text)
            self.assertIn('proxy_set_header X-Xiaomi-Proxy-Token "";', conf_text)

        access = {'user_id': 'u10001', 'allowed_users': ['u10001']}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            access_path = root / 'native-access.json'
            access_path.write_text(json.dumps(access), encoding='utf-8')
            missing_token_path = root / 'gateway-proxy-token'

            # 1. Missing gateway-proxy-token fails closed with 503
            stdout_buf = io.BytesIO()
            with (
                patch('hub.native_entry.ACCESS_FILE', access_path),
                patch('hub.native_entry.PROXY_TOKEN_FILE', missing_token_path),
                patch.dict('os.environ', {'USER': 'u10001', 'REQUEST_URI': '/plugin/10001/pluginhub/api/status'}, clear=True),
                patch('sys.stdout', SimpleNamespace(buffer=stdout_buf)),
                patch('sys.stdin', SimpleNamespace(buffer=io.BytesIO())),
            ):
                cgi_main()
            self.assertIn(b'Status: 503', stdout_buf.getvalue())

            # 2. Valid gateway-proxy-token passes X-Xiaomi-Proxy-Token + X-Xiaomi-Authenticated-User to Unix socket
            missing_token_path.write_text('gw-token-with-sufficient-entropy-2026\n', encoding='utf-8')
            stdout_ok = io.BytesIO()
            with (
                patch('hub.native_entry.ACCESS_FILE', access_path),
                patch('hub.native_entry.PROXY_TOKEN_FILE', missing_token_path),
                patch('hub.native_entry.UnixConnection') as connection,
                patch.dict('os.environ', {'USER': 'u10001', 'REQUEST_URI': '/plugin/10001/pluginhub/api/status'}, clear=True),
                patch('sys.stdout', SimpleNamespace(buffer=stdout_ok)),
                patch('sys.stdin', SimpleNamespace(buffer=io.BytesIO())),
            ):
                resp = connection.return_value.getresponse.return_value
                resp.status = 200
                resp.getheaders.return_value = [('Content-Type', 'application/json')]
                resp.read.return_value = b'{"ok":true}'
                cgi_main()
            self.assertIn(b'Status: 200', stdout_ok.getvalue())
            forwarded_hdrs = connection.return_value.request.call_args.args[3]
            self.assertEqual(forwarded_hdrs['X-Xiaomi-Authenticated-User'], 'u10001')
            self.assertEqual(forwarded_hdrs['X-Xiaomi-Proxy-Token'], 'gw-token-with-sufficient-entropy-2026')

    def test_deploy_hub_restore_runtime_sets_cgi_exec_bits_dir_modes_and_preserves_web_config(self):
        import os
        import stat
        import hub.installer as installer_mod
        from hub.installer import HubInstaller

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_repo = root / 'checkout'
            fake_hub = fake_repo / 'hub'
            (fake_hub / 'services').mkdir(parents=True)
            (fake_hub / 'web' / 'assets').mkdir(parents=True)
            (fake_hub / '__init__.py').write_text('', encoding='utf-8')
            (fake_hub / 'web' / 'index.html').write_text('<html></html>', encoding='utf-8')
            (fake_hub / 'web' / 'assets' / 'hub-store.js').write_text('console.log(1);', encoding='utf-8')
            (fake_repo / 'adapters' / 'hub-restore').mkdir(parents=True)
            (fake_repo / 'adapters' / 'hub-restore' / 'xiaomi-plugin-hub-restore.service').write_text(
                '[Service]\nUser=__NAS_USER_ID__\n', encoding='utf-8'
            )
            hub_store_src = fake_repo / 'adapters' / 'hub-store'
            hub_store_src.mkdir(parents=True)
            for cgi_name in ('native-api.cgi', 'native-page.cgi'):
                cgi_src = hub_store_src / cgi_name
                cgi_src.write_text('#!/bin/sh\n', encoding='utf-8')
                try:
                    os.chmod(cgi_src, 0o644)
                except OSError:
                    pass

            nas_root = root / 'nas'
            catalog_dir = nas_root / 'data/plugin/plugin-hub/catalog'
            catalog_dir.mkdir(parents=True)
            pub_key = catalog_dir / 'pub.pem'
            pub_key.write_text('stub', encoding='utf-8')
            prev_current = nas_root / 'data/plugin/plugin-hub/current'
            (prev_current / 'hub' / 'web').mkdir(parents=True)
            (prev_current / 'hub' / 'web' / 'config').write_text('{"title":"社区插件市场"}', encoding='utf-8')

            inst = HubInstaller(catalog_dir, pub_key, 'u10001', nas_root, execute_system=False)
            prev_umask = os.umask(0o077)
            try:
                with patch.object(installer_mod, 'HUB_PACKAGE_DIR', fake_hub), patch.object(
                    installer_mod,
                    'HUB_RESTORE_TEMPLATE_PATH',
                    fake_repo / 'adapters' / 'hub-restore' / 'xiaomi-plugin-hub-restore.service',
                ):
                    if os.name == 'nt':
                        chmod_calls: list[tuple[Path, int]] = []
                        orig_chmod = os.chmod

                        def _spy_chmod(p, mode, *args, **kwargs):
                            chmod_calls.append((Path(p), int(mode)))
                            return orig_chmod(p, mode, *args, **kwargs)

                        with patch('hub.installer.os.chmod', side_effect=_spy_chmod):
                            release_dir = inst._deploy_hub_restore_runtime('testop1')
                        assert release_dir is not None
                        for cgi_name in ('native-api.cgi', 'native-page.cgi'):
                            self.assertIn((release_dir / 'adapters' / 'hub-store' / cgi_name, 0o755), chmod_calls)
                    else:
                        release_dir = inst._deploy_hub_restore_runtime('testop1')
                        assert release_dir is not None
                        for cgi_name in ('native-api.cgi', 'native-page.cgi'):
                            mode = stat.S_IMODE((release_dir / 'adapters' / 'hub-store' / cgi_name).stat().st_mode)
                            self.assertEqual(mode, 0o755)
                        for sub_dir in (
                            release_dir,
                            release_dir / 'hub' / 'web' / 'assets',
                            release_dir / 'adapters' / 'hub-store',
                        ):
                            self.assertEqual(stat.S_IMODE(sub_dir.stat().st_mode), 0o755)
            finally:
                os.umask(prev_umask)

            self.assertEqual(
                json.loads((release_dir / 'hub' / 'web' / 'config').read_text(encoding='utf-8')),
                {'title': '社区插件市场'},
            )

    def test_installer_cleans_backups_and_restore_managed_isolates_corrupted_state_files(self):
        import sys
        from hub.installer import HubInstaller
        from hub.registry import atomic_write_json
        from scripts.build_catalog import build_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            catalog_dir = work / 'catalog'
            key_file = work / 'keys' / 'signing.pem'
            build_catalog(
                minas_dir=minas,
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=['devicemanager'],
            )
            nas_root = work / 'nas-root'
            inst = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=catalog_dir / 'repository-public.pem',
                user_id='u10001',
                root=nas_root,
                execute_system=False,
            )
            res = inst.install('devicemanager')
            self.assertTrue(res['ok'])
            self.assertEqual(list((inst.hub_root / 'backups').iterdir()), [])

            # Seed one corrupted JSON state file + one mismatched owner state file alongside healthy devicemanager.json
            (inst.state_dir / 'aaa-corrupt.json').write_text('{bad-json', encoding='utf-8')
            wrong_owner_state = json.loads((inst.state_dir / 'devicemanager.json').read_text(encoding='utf-8'))
            wrong_owner_state['userId'] = 'u10002'
            atomic_write_json(inst.state_dir / 'zzz-wrong-owner.json', wrong_owner_state, mode=0o600)

            restore_res = inst.restore_managed()
            self.assertFalse(restore_res['ok'])
            self.assertEqual(restore_res['restored'], ['devicemanager'])
            self.assertEqual(
                [item['stateFile'] for item in restore_res['failed']],
                ['aaa-corrupt.json', 'zzz-wrong-owner.json'],
            )

            # CLI returns clean JSON with non-zero exit status rather than crashing with a traceback
            cli_proc = subprocess.run(
                [
                    sys.executable,
                    '-m',
                    'hub.cli',
                    '--catalog-dir',
                    str(catalog_dir),
                    '--public-key',
                    str(catalog_dir / 'repository-public.pem'),
                    '--user-id',
                    'u10001',
                    '--root',
                    str(nas_root),
                    '--no-system',
                    'restore',
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(cli_proc.returncode, 1)
            cli_doc = json.loads(cli_proc.stdout.strip())
            self.assertFalse(cli_doc['ok'])
            self.assertEqual(cli_doc['restored'], ['devicemanager'])

            # Removing bad state files restores clean ok=True and exit 0
            (inst.state_dir / 'aaa-corrupt.json').unlink()
            (inst.state_dir / 'zzz-wrong-owner.json').unlink()
            cli_ok = subprocess.run(
                [
                    sys.executable,
                    '-m',
                    'hub.cli',
                    '--catalog-dir',
                    str(catalog_dir),
                    '--public-key',
                    str(catalog_dir / 'repository-public.pem'),
                    '--user-id',
                    'u10001',
                    '--root',
                    str(nas_root),
                    '--no-system',
                    'restore',
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(json.loads(cli_ok.stdout.strip()), {'ok': True, 'restored': ['devicemanager']})

    def test_native_entry_forwards_location_retry_after_malformed_cookie_uid_and_install_timeout(self):
        access = {'user_id': 'u10001', 'allowed_users': ['u10001']}
        with tempfile.TemporaryDirectory() as tmp, patch('hub.native_entry.UnixConnection') as connection:
            state_dir = Path(tmp)
            (state_dir / 'devicemanager.json').write_text(
                json.dumps({
                    'managed': True,
                    'userId': 'u10001',
                    'manifest': {'id': 'devicemanager', 'firstPartySocketBridge': True},
                }),
                encoding='utf-8',
            )
            resp = connection.return_value.getresponse.return_value
            resp.status = 302
            resp.getheaders.return_value = [
                ('Location', '/plugin/u10001/devicemanager/?tab=1'),
                ('Retry-After', '12'),
            ]
            resp.read.return_value = b''
            st, hdrs, _ = page_request(
                {
                    'USER': '10001',
                    'REQUEST_METHOD': 'GET',
                    'HTTP_COOKIE': 'bad=1; $Port; xiaomi_devicemanager_session=child-tok-123',
                    'REQUEST_URI': '/plugin/10001/pluginhub/apps/devicemanager/api/status',
                },
                io.BytesIO(),
                access,
                state_dir=state_dir,
            )
            self.assertEqual(st, 302)
            hdr_dict = dict(hdrs)
            self.assertEqual(hdr_dict['Location'], '/plugin/10001/pluginhub/apps/devicemanager/?tab=1')
            self.assertEqual(hdr_dict['Retry-After'], '12')
            req_hdrs = connection.return_value.request.call_args.args[3]
            self.assertEqual(req_hdrs['Cookie'], 'xiaomi_devicemanager_session=child-tok-123')

            connection.reset_mock()
            resp.status = 200
            resp.getheaders.return_value = [('Content-Type', 'application/json')]
            resp.read.return_value = b'{"ok":true}'
            st_inst, _, _ = page_request(
                {
                    'USER': 'u10001',
                    'REQUEST_METHOD': 'POST',
                    'CONTENT_LENGTH': '2',
                    'CONTENT_TYPE': 'application/json',
                    'REQUEST_URI': '/plugin/10001/pluginhub/api/install',
                },
                io.BytesIO(b'{}'),
                access,
                state_dir=state_dir,
            )
            self.assertEqual(st_inst, 200)
            self.assertEqual(connection.call_args.kwargs['timeout'], 85)

    def test_native_entry_control_char_and_cookie_sanitization(self):
        from hub.native_entry import _extract_cookie_value, _sanitize_forwarded_query, cgi_main

        self.assertEqual(_sanitize_forwarded_query('tab=1&x=\x1b[31m&mode=live'), 'tab=1&mode=live')
        self.assertEqual(_sanitize_forwarded_query('tab=good&x=a\x7fb'), 'tab=good')
        self.assertIsNone(_extract_cookie_value('xiaomi_hub_session="abc;evil"', 'xiaomi_hub_session'))
        self.assertIsNone(_extract_cookie_value('xiaomi_hub_session=abc\x07def', 'xiaomi_hub_session'))
        self.assertEqual(_extract_cookie_value('xiaomi_hub_session="clean-tok"', 'xiaomi_hub_session'), 'clean-tok')

        access = {'user_id': 'u10001', 'allowed_users': ['u10001']}
        st_bad, _, body_bad = page_request(
            {
                'USER': 'u10001',
                'REQUEST_METHOD': 'GET',
                'REQUEST_URI': '/plugin/10001/pluginhub\r\nInjected: 1',
            },
            io.BytesIO(),
            access,
        )
        self.assertEqual(st_bad, 400)
        self.assertEqual(body_bad, b'Invalid request URI')

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            st_redir, hdrs_redir, _ = page_request(
                {
                    'USER': 'u10001',
                    'REQUEST_METHOD': 'GET',
                    'REQUEST_URI': '/plugin/10001/pluginhub',
                    'QUERY_STRING': 'tab=1&x=\x1b[31m&extra=drop',
                },
                io.BytesIO(),
                access,
                state_dir=state_dir,
            )
            self.assertEqual(st_redir, 302)
            self.assertEqual(dict(hdrs_redir)['Location'], '/plugin/10001/pluginhub/?tab=1')

            acc_file = state_dir / 'native-access.json'
            tok_file = state_dir / 'gateway-proxy-token'
            acc_file.write_text(json.dumps(access), encoding='utf-8')
            tok_file.write_text('gw-secret-token-value-123456', encoding='utf-8')

            out_buf = io.BytesIO()
            fake_stdout = type('FakeStdout', (), {'buffer': out_buf})()
            with (
                patch('hub.native_entry.ACCESS_FILE', acc_file),
                patch('hub.native_entry.PROXY_TOKEN_FILE', tok_file),
                patch(
                    'hub.native_entry.page_request',
                    return_value=(200, [('Content-Type', 'application/json'), ('X-Bad', 'a\r\nb')], b'{}'),
                ),
                patch('sys.stdout', fake_stdout),
            ):
                cgi_main()
            raw_cgi = out_buf.getvalue().decode('utf-8')
            self.assertIn('Content-Type: application/json\r\n', raw_cgi)
            self.assertNotIn('X-Bad', raw_cgi)

    def test_native_entry_install_preserves_traversable_and_secret_modes_under_restrictive_umask(self):
        import os
        import stat

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = root / 'src-catalog'
            catalog.mkdir()
            (catalog / 'catalog.json').write_text('{}', encoding='utf-8')
            (catalog / 'repository-public.pem').write_text('PUB', encoding='utf-8')

            prev_umask = os.umask(0o077)
            try:
                install('u10001', root, catalog)
            finally:
                os.umask(prev_umask)

            base = root / 'data/plugin/plugin-hub'
            runtime = base / 'current'
            icon = root / 'data/plugin/www/icon/pluginhub.icon'
            nginx_conf = root / 'etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf'
            svc_unit = root / 'etc/systemd/system/xiaomi-plugin-hub.service'

            self.assertTrue(icon.is_file())
            self.assertTrue(nginx_conf.is_file())
            self.assertTrue(svc_unit.is_file())
            self.assertTrue((base / 'catalog/catalog.json').is_file())

            if os.name != 'nt':
                for pub_dir in (
                    base,
                    runtime,
                    base / 'catalog',
                    runtime / 'hub' / 'web',
                    runtime / 'adapters' / 'hub-store',
                    icon.parent,
                ):
                    self.assertEqual(stat.S_IMODE(pub_dir.stat().st_mode), 0o755)
                for pub_file in (
                    icon,
                    nginx_conf,
                    svc_unit,
                    base / 'native-entry.json',
                    base / 'catalog' / 'catalog.json',
                    runtime / 'hub' / 'web' / 'config',
                    runtime / 'hub' / 'web' / 'index.html',
                ):
                    self.assertEqual(stat.S_IMODE(pub_file.stat().st_mode), 0o644)
                for cgi_file in (
                    runtime / 'adapters' / 'hub-store' / 'native-api.cgi',
                    runtime / 'adapters' / 'hub-store' / 'native-page.cgi',
                ):
                    self.assertEqual(stat.S_IMODE(cgi_file.stat().st_mode), 0o755)
                for priv_file in (
                    base / 'native-access.json',
                    base / 'admin-token',
                    base / 'session-signing.key',
                    base / 'gateway-proxy-token',
                ):
                    self.assertEqual(stat.S_IMODE(priv_file.stat().st_mode), 0o600)

    def test_round4_audit_native_entry_framing_and_non_dict_access(self):
        from hub.native_entry import cgi_main

        access = {'user_id': 'u10001', 'allowed_users': ['u10001']}
        # Signed Content-Length, HTTP_TRANSFER_ENCODING, and truncated POST body -> 400
        for bad_env, body_bytes in (
            ({'USER': 'u10001', 'REQUEST_METHOD': 'POST', 'CONTENT_LENGTH': '+2', 'REQUEST_URI': '/plugin/10001/pluginhub/api/install'}, b'{}'),
            ({'USER': 'u10001', 'REQUEST_METHOD': 'POST', 'HTTP_TRANSFER_ENCODING': 'chunked', 'REQUEST_URI': '/plugin/10001/pluginhub/api/install'}, b'0\r\n\r\n'),
            ({'USER': 'u10001', 'REQUEST_METHOD': 'POST', 'CONTENT_LENGTH': '10', 'REQUEST_URI': '/plugin/10001/pluginhub/api/install'}, b'short'),
        ):
            st, _, _ = page_request(bad_env, io.BytesIO(body_bytes), access)
            self.assertEqual(st, 400)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            acc_file = base / 'native-access.json'
            tok_file = base / 'gateway-proxy-token'
            acc_file.write_text('[]', encoding='utf-8')
            tok_file.write_text('gw-secret-token-value-123456', encoding='utf-8')
            out_buf = io.BytesIO()
            fake_stdout = type('FakeStdout', (), {'buffer': out_buf})()
            with (
                patch('hub.native_entry.ACCESS_FILE', acc_file),
                patch('hub.native_entry.PROXY_TOKEN_FILE', tok_file),
                patch('sys.stdout', fake_stdout),
            ):
                cgi_main()
            self.assertIn(b'Status: 503\r\n', out_buf.getvalue())

    def test_pr30_p2_2_per_plugin_gateway_token_isolation_and_vendor_packaging(self):
        import os
        import shutil
        import stat
        import sys
        import zipfile
        from adapters.devicemanager.runtime.server import DeviceManagerRequestHandler
        from hub.installer import HubInstaller
        from scripts.build_catalog import build_catalog, build_plugin_bundle
        from scripts.verify_release import VerificationError, verify_release_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        REPO_ROOT = Path(__file__).resolve().parents[1]

        # 1. None of the 7 first-party runtime entrypoints depend on /data/plugin/plugin-hub/current
        for pid in ('115sync', 'aliyundrivesync', 'dockerctl', 'motrix', 'pcbackup', 'qbittorrent', 'webdav'):
            srv_src = (REPO_ROOT / 'adapters' / pid / 'runtime' / 'server.py').read_text(encoding='utf-8')
            self.assertNotIn('plugin-hub/', srv_src, msg=pid)
            self.assertIn('_vendor', srv_src, msg=pid)

        dm_unit = (REPO_ROOT / 'adapters' / 'devicemanager' / 'xiaomi-device-manager.service').read_text(encoding='utf-8')
        self.assertIn('Environment=NATIVE_ACCESS_FILE=/data/plugin/xiaomi-device-manager/native-access.json', dm_unit)
        self.assertNotIn('plugin-hub/', dm_unit)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work / 'minas')
            cat_dir = work / 'catalog'
            signing_key = work / 'keys' / 'repo.pem'
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=signing_key,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=['devicemanager'],
            )
            verify_report = verify_release_catalog(cat_dir, repo_root=None)
            self.assertTrue(verify_report['ok'])

            nas_root = work / 'nas-root'
            (nas_root / 'data' / 'plugin').mkdir(parents=True)
            install('u10001', nas_root, cat_dir)
            hub_base = nas_root / 'data' / 'plugin' / 'plugin-hub'
            hub_token = (hub_base / 'gateway-proxy-token').read_text(encoding='utf-8').strip()

            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / 'repository-public.pem',
                user_id='u10001',
                root=nas_root,
                execute_system=False,
            )
            inst.install('devicemanager')
            dm_base = nas_root / 'data' / 'plugin' / 'xiaomi-device-manager'
            dm_na = json.loads((dm_base / 'native-access.json').read_text(encoding='utf-8'))
            self.assertEqual(dm_na, {'user_id': 'u10001', 'allowed_users': ['u10001']})
            dm_token = (dm_base / 'gateway-proxy-token').read_text(encoding='utf-8').strip()
            self.assertGreaterEqual(len(dm_token), 32)
            self.assertNotEqual(dm_token, hub_token)
            if os.name != 'nt':
                self.assertEqual(stat.S_IMODE((dm_base / 'native-access.json').stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE((dm_base / 'gateway-proxy-token').stat().st_mode), 0o600)

            # 2. /apps/devicemanager/ forwards devicemanager's own token (NEVER Hub's token)
            access = {'user_id': 'u10001', 'allowed_users': ['u10001']}
            with patch('hub.native_entry.UnixConnection') as connection:
                resp = connection.return_value.getresponse.return_value
                resp.status = 200
                resp.getheaders.return_value = [('Content-Type', 'application/json')]
                resp.read.return_value = b'{"ok":true}'
                st_child, _, _ = page_request(
                    {
                        'USER': 'u10001',
                        'REQUEST_URI': '/plugin/10001/pluginhub/apps/devicemanager/api/status',
                        'REQUEST_METHOD': 'GET',
                    },
                    io.BytesIO(),
                    access,
                    state_dir=hub_base / 'state',
                    proxy_token=hub_token,
                )
            self.assertEqual(st_child, 200)
            child_hdrs = connection.return_value.request.call_args.args[3]
            self.assertEqual(child_hdrs['X-Xiaomi-Proxy-Token'], dm_token)
            self.assertNotEqual(child_hdrs['X-Xiaomi-Proxy-Token'], hub_token)

            # Missing child plugin token fails closed (503) instead of falling back to Hub token
            (dm_base / 'gateway-proxy-token').unlink()
            with patch('hub.native_entry.UnixConnection') as conn_miss:
                st_miss, _, _ = page_request(
                    {
                        'USER': 'u10001',
                        'REQUEST_URI': '/plugin/10001/pluginhub/apps/devicemanager/api/status',
                        'REQUEST_METHOD': 'GET',
                    },
                    io.BytesIO(),
                    access,
                    state_dir=hub_base / 'state',
                    proxy_token=hub_token,
                )
            self.assertEqual(st_miss, 503)
            conn_miss.assert_not_called()

            # Cross-token rejection between Hub and DeviceManager handlers
            hub_h = object.__new__(HubRequestHandler)
            hub_h.path = '/plugin/u10001/pluginhub/api/status'
            hub_h.server = SimpleNamespace(
                user_id='u10001', uid_num='10001', admin_users={'u10001'},
                dev=False, trusted_proxy=True, proxy_token=None, cgi_proxy_token=hub_token,
            )
            hub_h.headers = {'X-Xiaomi-Authenticated-User': 'u10001', 'X-Xiaomi-Proxy-Token': dm_token}
            self.assertTrue(hub_h._has_conflicting_client_identity())
            hub_h.headers = {'X-Xiaomi-Authenticated-User': 'u10001', 'X-Xiaomi-Proxy-Token': hub_token}
            self.assertFalse(hub_h._has_conflicting_client_identity())

            dm_h = object.__new__(DeviceManagerRequestHandler)
            dm_h.path = '/plugin/u10001/devicemanager/api/live'
            dm_h.server = SimpleNamespace(
                user_id='u10001', uid_num='10001', admin_users={'u10001'},
                dev=False, trusted_proxy=True, proxy_token=None, cgi_proxy_token=dm_token,
            )
            dm_h.headers = {'X-Xiaomi-Authenticated-User': 'u10001', 'X-Xiaomi-Proxy-Token': hub_token}
            self.assertTrue(dm_h._has_conflicting_client_identity())
            dm_h.headers = {'X-Xiaomi-Authenticated-User': 'u10001', 'X-Xiaomi-Proxy-Token': dm_token}
            self.assertFalse(dm_h._has_conflicting_client_identity())

            # 3. vendorModules packages self-contained _vendor/hub/... and verify_release blocks plugin-hub/
            adapter_copy = work / 'dockerctl-vendored'
            shutil.copytree(REPO_ROOT / 'adapters' / 'dockerctl', adapter_copy)
            spec = json.loads((adapter_copy / 'spec.json').read_text(encoding='utf-8'))
            spec['upstreamSource'] = 'local'
            spec['upstreamSubdir'] = 'dockerctl'
            spec['runtime'] = {'runtime/server.py': 'server.py', 'ui': 'ui'}
            spec['ui'] = 'ui'
            spec['iconSource'] = 'xiaomi-dockerctl.conf'
            spec['vendorModules'] = ['hub/security.py', 'hub/services/dockerctl_service.py']
            (adapter_copy / 'spec.json').write_text(json.dumps(spec), encoding='utf-8')
            adapters_v = work / 'adapters_v'
            adapters_v.mkdir()
            shutil.copytree(adapter_copy, adapters_v / 'dockerctl')
            v_cat = work / 'vcat'
            v_info = build_catalog(
                minas_dir=work,
                output_dir=v_cat,
                signing_key=signing_key,
                allow_unverified_source=True,
                adapters_root=adapters_v,
                plugin_ids=['dockerctl'],
            )
            pkg_meta = v_info['catalog']['packages'][0]
            extract_v = work / 'extracted-v'
            with zipfile.ZipFile(v_cat / pkg_meta['bundle']) as zf:
                zf.extractall(extract_v)
            self.assertTrue((extract_v / 'runtime' / '_vendor' / 'hub' / 'services' / 'dockerctl_service.py').is_file())
            self.assertTrue((extract_v / 'runtime' / '_vendor' / 'hub' / 'security.py').is_file())
            v_smoke_rep = verify_release_catalog(v_cat, repo_root=None)
            self.assertTrue(v_smoke_rep['ok'])
            # Execute vendored server.py --help outside repo root without PYTHONPATH
            help_proc = subprocess.run(
                [sys.executable, str(extract_v / 'runtime' / 'server.py'), '--help'],
                cwd=str(work),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(help_proc.returncode, 0, msg=help_proc.stderr)

            # verify_release smoke test blocks incomplete vendorModules (missing security module in _vendor)
            adapter_incomplete = work / 'dockerctl-incomplete'
            shutil.copytree(adapter_copy, adapter_incomplete)
            spec_inc = json.loads((adapter_incomplete / 'spec.json').read_text(encoding='utf-8'))
            spec_inc['upstreamSubdir'] = 'dockerctl'
            spec_inc['vendorModules'] = ['hub/services/dockerctl_service.py']
            (adapter_incomplete / 'spec.json').write_text(json.dumps(spec_inc), encoding='utf-8')
            adapters_inc = work / 'adapters_inc'
            adapters_inc.mkdir()
            shutil.copytree(adapter_incomplete, adapters_inc / 'dockerctl')
            inc_cat = work / 'inc_cat'
            build_catalog(
                minas_dir=work,
                output_dir=inc_cat,
                signing_key=signing_key,
                allow_unverified_source=True,
                adapters_root=adapters_inc,
                plugin_ids=['dockerctl'],
            )
            with self.assertRaisesRegex(VerificationError, 'missing runtime/_vendor/hub/security.py'):
                verify_release_catalog(inc_cat, repo_root=None)

            # verify_release smoke test blocks concatenated Path('/data/plugin') / 'plugin-hub' bypassing raw literal scan
            adapter_concat = work / 'dockerctl-concat'
            shutil.copytree(adapter_copy, adapter_concat)
            spec_cat = json.loads((adapter_concat / 'spec.json').read_text(encoding='utf-8'))
            spec_cat['upstreamSubdir'] = 'dockerctl'
            (adapter_concat / 'spec.json').write_text(json.dumps(spec_cat), encoding='utf-8')
            concat_srv = adapter_concat / 'runtime' / 'server.py'
            concat_srv.write_text(
                concat_srv.read_text(encoding='utf-8')
                + '\nfrom pathlib import Path as _P\nimport sys as _s\n_s.path.append(str(_P("/data/plugin") / "plugin-hub" / "current"))\n',
                encoding='utf-8',
            )
            adapters_concat = work / 'adapters_concat'
            adapters_concat.mkdir()
            shutil.copytree(adapter_concat, adapters_concat / 'dockerctl')
            concat_cat = work / 'concat_cat'
            build_catalog(
                minas_dir=work,
                output_dir=concat_cat,
                signing_key=signing_key,
                allow_unverified_source=True,
                adapters_root=adapters_concat,
                plugin_ids=['dockerctl'],
            )
            with self.assertRaisesRegex(VerificationError, 'Vendored runtime smoke import failed'):
                verify_release_catalog(concat_cat, repo_root=None)

            # Explicit nas_root allows custom state_dir, while non-standard state_dir without nas_root fails closed (no sibling guessing)
            alt_state = work / 'custom_state'
            alt_state.mkdir()
            shutil.copy2(hub_base / 'state' / 'devicemanager.json', alt_state / 'devicemanager.json')
            with patch('hub.native_entry.UnixConnection') as conn_no_root:
                st_no_root, _, _ = page_request(
                    {
                        'USER': 'u10001',
                        'REQUEST_URI': '/plugin/10001/pluginhub/apps/devicemanager/api/status',
                        'REQUEST_METHOD': 'GET',
                    },
                    io.BytesIO(),
                    access,
                    state_dir=alt_state,
                    proxy_token=hub_token,
                )
            self.assertEqual(st_no_root, 503)
            conn_no_root.assert_not_called()

            # Ensure child token exists again, then verify explicit nas_root=nas_root resolves it cleanly
            inst.restore_managed()
            with patch('hub.native_entry.UnixConnection') as conn_with_root:
                r_wr = conn_with_root.return_value.getresponse.return_value
                r_wr.status = 200
                r_wr.getheaders.return_value = [('Content-Type', 'application/json')]
                r_wr.read.return_value = b'{"ok":true}'
                st_with_root, _, _ = page_request(
                    {
                        'USER': 'u10001',
                        'REQUEST_URI': '/plugin/10001/pluginhub/apps/devicemanager/api/status',
                        'REQUEST_METHOD': 'GET',
                    },
                    io.BytesIO(),
                    access,
                    state_dir=alt_state,
                    proxy_token=hub_token,
                    nas_root=nas_root,
                )
            self.assertEqual(st_with_root, 200)
            self.assertEqual(
                conn_with_root.return_value.request.call_args.args[3]['X-Xiaomi-Proxy-Token'],
                (dm_base / 'gateway-proxy-token').read_text(encoding='utf-8').strip(),
            )

            # verify_release rejects bundles referencing plugin-hub/
            bad_cat = work / 'badcat'
            (work / 'adapters_bad').mkdir()
            shutil.copytree(REPO_ROOT / 'adapters' / 'devicemanager', work / 'adapters_bad' / 'devicemanager')
            bad_unit = work / 'adapters_bad' / 'devicemanager' / 'xiaomi-device-manager.service'
            bad_unit.write_text(
                bad_unit.read_text(encoding='utf-8').replace(
                    '/data/plugin/xiaomi-device-manager/native-access.json',
                    '/data/plugin/plugin-hub/native-access.json',
                ),
                encoding='utf-8',
            )
            build_catalog(
                minas_dir=minas,
                output_dir=bad_cat,
                signing_key=signing_key,
                allow_unverified_source=True,
                adapters_root=work / 'adapters_bad',
                plugin_ids=['devicemanager'],
            )
            with self.assertRaisesRegex(VerificationError, 'forbidden hub coupling path'):
                verify_release_catalog(bad_cat, repo_root=None)

    def test_pr30_r2_n3_legacy_unit_and_token_migration_on_restore_and_structured_503(self):
        from hub.installer import HubInstaller
        from scripts.build_catalog import build_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        REPO_ROOT = Path(__file__).resolve().parents[1]

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work / 'minas')
            cat_dir = work / 'catalog'
            signing_key = work / 'keys' / 'repo.pem'
            build_info = build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=signing_key,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=['devicemanager'],
            )
            self.assertEqual(build_info['catalog']['packages'][0]['version'], '1.0.0-hub.6')

            nas_root = work / 'nas-root'
            (nas_root / 'data' / 'plugin').mkdir(parents=True)
            install('u10001', nas_root, cat_dir)
            hub_base = nas_root / 'data' / 'plugin' / 'plugin-hub'
            hub_token = (hub_base / 'gateway-proxy-token').read_text(encoding='utf-8').strip()

            inst_prep = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / 'repository-public.pem',
                user_id='u10001',
                root=nas_root,
                execute_system=False,
            )
            inst_prep.install('devicemanager')

            # Simulate legacy upgrade state: systemd unit still references plugin-hub/native-access.json and plugin token is absent
            dm_base = nas_root / 'data' / 'plugin' / 'xiaomi-device-manager'
            unit_path = nas_root / 'etc' / 'systemd' / 'system' / 'xiaomi-device-manager.service'
            unit_path.write_text(
                unit_path.read_text(encoding='utf-8').replace(
                    '/data/plugin/xiaomi-device-manager/native-access.json',
                    '/data/plugin/plugin-hub/native-access.json',
                ),
                encoding='utf-8',
            )
            (dm_base / 'gateway-proxy-token').unlink()
            (dm_base / 'native-access.json').unlink()

            # 1. Missing plugin token fails closed with structured JSON 503 PLUGIN_GATEWAY_TOKEN_MISSING
            access = {'user_id': 'u10001', 'allowed_users': ['u10001']}
            st_miss, hdrs_miss, body_miss = page_request(
                {
                    'USER': 'u10001',
                    'REQUEST_URI': '/plugin/10001/pluginhub/apps/devicemanager/api/status',
                    'REQUEST_METHOD': 'GET',
                },
                io.BytesIO(),
                access,
                state_dir=hub_base / 'state',
                proxy_token=hub_token,
            )
            self.assertEqual(st_miss, 503)
            self.assertIn('application/json', dict(hdrs_miss).get('Content-Type', ''))
            payload_miss = json.loads(body_miss.decode('utf-8'))
            self.assertEqual(payload_miss['errorCode'], 'PLUGIN_GATEWAY_TOKEN_MISSING')
            self.assertIn('PLUGIN_GATEWAY_TOKEN_MISSING', (REPO_ROOT / 'hub' / 'web' / 'app.js').read_text(encoding='utf-8'))

            # 2. restore_managed(execute_system=True) rewrites legacy unit, provisions plugin token, reloads daemon, and restarts service
            inst_exec = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / 'repository-public.pem',
                user_id='u10001',
                root=nas_root,
                execute_system=True,
            )
            with patch('hub.installer.subprocess.run') as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=0, stdout='', stderr='')
                res = inst_exec.restore_managed()
            self.assertEqual(res, {'ok': True, 'restored': ['devicemanager']})
            self.assertTrue((dm_base / 'gateway-proxy-token').is_file())
            self.assertTrue((dm_base / 'native-access.json').is_file())
            self.assertIn(
                'Environment=NATIVE_ACCESS_FILE=/data/plugin/xiaomi-device-manager/native-access.json',
                unit_path.read_text(encoding='utf-8'),
            )
            self.assertNotIn('/data/plugin/plugin-hub/native-access.json', unit_path.read_text(encoding='utf-8'))
            cmds = [call.args[0] for call in mock_run.call_args_list]
            self.assertIn(['systemctl', 'daemon-reload'], cmds)
            self.assertIn(['systemctl', 'restart', 'xiaomi-device-manager.service'], cmds)

            # 3. Hub upgrade (native_entry.install) also migrates installed plugin unit & missing token cleanly
            unit_path.write_text(
                unit_path.read_text(encoding='utf-8').replace(
                    '/data/plugin/xiaomi-device-manager/native-access.json',
                    '/data/plugin/plugin-hub/native-access.json',
                ),
                encoding='utf-8',
            )
            (dm_base / 'gateway-proxy-token').unlink()
            install('u10001', nas_root, cat_dir)
            self.assertTrue((dm_base / 'gateway-proxy-token').is_file())
            self.assertIn(
                'Environment=NATIVE_ACCESS_FILE=/data/plugin/xiaomi-device-manager/native-access.json',
                unit_path.read_text(encoding='utf-8'),
            )

    def test_bridge_preserves_asset_cache_buster_and_rejects_control_char_tokens(self) -> None:
        from hub.native_entry import _is_valid_gateway_token, _sanitize_forwarded_query, cgi_main
        from hub.security import load_native_access_and_proxy_token

        self.assertEqual(
            _sanitize_forwarded_query('v=20261118&tab=overview&evil=a\nb&ignored=1'),
            'v=20261118&tab=overview',
        )
        self.assertTrue(_is_valid_gateway_token('gateway-secret-token-2026-ok'))
        for bad_tok in (
            'too-short',
            'gateway-token-with\nnewline-2026',
            'gateway-token-with space-2026',
            'gateway-token-nonascii-caf\xe9-2026',
        ):
            self.assertFalse(_is_valid_gateway_token(bad_tok), msg=bad_tok)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cat_dir = work / 'catalog'
            cat_dir.mkdir()
            (cat_dir / 'catalog.json').write_text(
                json.dumps({'schemaVersion': 1, 'name': 'test', 'generatedAt': 1762420000, 'packages': []}),
                encoding='utf-8',
            )
            nas_root = work / 'nas-root'
            (nas_root / 'data' / 'plugin').mkdir(parents=True)
            install('u10001', nas_root, cat_dir)
            hub_base = nas_root / 'data' / 'plugin' / 'plugin-hub'
            hub_tok_file = hub_base / 'gateway-proxy-token'
            # Corrupted token file with embedded newline must be rejected by load_native_access_and_proxy_token and cgi_main
            hub_tok_file.write_text('corrupted-token\nwith-newline-2026', encoding='utf-8')
            with self.assertRaises(SystemExit):
                load_native_access_and_proxy_token(
                    native_access_file=hub_base / 'native-access.json',
                    proxy_token_file=hub_tok_file,
                    owner_uid='u10001',
                )
            with (
                patch('hub.native_entry.ACCESS_FILE', hub_base / 'native-access.json'),
                patch('hub.native_entry.PROXY_TOKEN_FILE', hub_tok_file),
                patch('hub.native_entry.os.environ', {'USER': 'u10001', 'REQUEST_URI': '/plugin/10001/pluginhub/', 'REQUEST_METHOD': 'GET'}),
                patch('hub.native_entry.sys.stdin', SimpleNamespace(buffer=io.BytesIO())),
                patch('hub.native_entry.sys.stdout', SimpleNamespace(buffer=io.BytesIO())) as mock_out,
            ):
                cgi_main()
                raw_out = mock_out.buffer.getvalue()
                self.assertIn(b'Status: 503\r\n', raw_out)
            # Re-running install() regenerates the corrupted gateway-proxy-token file
            install('u10001', nas_root, cat_dir)
            self.assertTrue(_is_valid_gateway_token(hub_tok_file.read_text(encoding='utf-8').strip()))

    def test_pre_pr30_devicemanager_state_migrates_seamlessly(self) -> None:
        from hub.installer import HubInstaller
        from scripts.build_catalog import build_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work / 'minas')
            cat_dir = work / 'catalog'
            signing_key = work / 'keys' / 'repo.pem'
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=signing_key,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=['devicemanager'],
            )
            nas_root = work / 'nas-root'
            (nas_root / 'data' / 'plugin').mkdir(parents=True)
            install('u10001', nas_root, cat_dir)
            hub_base = nas_root / 'data' / 'plugin' / 'plugin-hub'
            hub_token = (hub_base / 'gateway-proxy-token').read_text(encoding='utf-8').strip()

            inst_prep = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / 'repository-public.pem',
                user_id='u10001',
                root=nas_root,
                execute_system=False,
            )
            inst_prep.install('devicemanager')

            # Simulate pre-PR#30 state/devicemanager.json lacking explicit firstPartySocketBridge key
            state_file = hub_base / 'state' / 'devicemanager.json'
            state_doc = json.loads(state_file.read_text(encoding='utf-8'))
            state_doc['manifest'].pop('firstPartySocketBridge', None)
            state_file.write_text(json.dumps(state_doc, indent=2), encoding='utf-8')
            dm_base = nas_root / 'data' / 'plugin' / 'xiaomi-device-manager'
            unit_path = nas_root / 'etc' / 'systemd' / 'system' / 'xiaomi-device-manager.service'
            unit_path.write_text(
                unit_path.read_text(encoding='utf-8').replace(
                    '/data/plugin/xiaomi-device-manager/native-access.json',
                    '/data/plugin/plugin-hub/native-access.json',
                ),
                encoding='utf-8',
            )
            (dm_base / 'gateway-proxy-token').unlink()
            (dm_base / 'native-access.json').unlink()

            # 1. catalog_status() keeps devicemanager bridged entryUrl even with pre-PR#30 state
            cat_stat = inst_prep.catalog_status()
            dm_pkg = [p for p in cat_stat['packages'] if p['id'] == 'devicemanager'][0]
            self.assertEqual(dm_pkg['entryUrl'], '/plugin/10001/pluginhub/apps/devicemanager/index.html#/')

            # 2. restore_managed() backfills firstPartySocketBridge, migrates unit & token, and restarts service
            inst_exec = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / 'repository-public.pem',
                user_id='u10001',
                root=nas_root,
                execute_system=True,
            )
            with patch('hub.installer.subprocess.run') as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=0, stdout='', stderr='')
                res = inst_exec.restore_managed()
            self.assertEqual(res, {'ok': True, 'restored': ['devicemanager']})
            reloaded = json.loads(state_file.read_text(encoding='utf-8'))
            self.assertIs(reloaded['manifest'].get('firstPartySocketBridge'), True)
            self.assertTrue((dm_base / 'gateway-proxy-token').is_file())
            cmds = [call.args[0] for call in mock_run.call_args_list]
            self.assertIn(['systemctl', 'restart', 'xiaomi-device-manager.service'], cmds)

            # 3. page_request routes to devicemanager even before state backfill
            state_doc2 = json.loads(state_file.read_text(encoding='utf-8'))
            state_doc2['manifest'].pop('firstPartySocketBridge', None)
            state_file.write_text(json.dumps(state_doc2, indent=2), encoding='utf-8')
            access = {'user_id': 'u10001', 'allowed_users': ['u10001']}
            with patch('hub.native_entry.UnixConnection') as mock_conn:
                r = mock_conn.return_value.getresponse.return_value
                r.status = 200
                r.getheaders.return_value = [('Content-Type', 'application/json')]
                r.read.return_value = b'{"ok":true}'
                st, _, body = page_request(
                    {
                        'USER': 'u10001',
                        'REQUEST_URI': '/plugin/10001/pluginhub/apps/devicemanager/api/status',
                        'REQUEST_METHOD': 'GET',
                    },
                    io.BytesIO(),
                    access,
                    state_dir=hub_base / 'state',
                    proxy_token=hub_token,
                )
            self.assertEqual(st, 200)
            self.assertEqual(body, b'{"ok":true}')


    def test_restore_managed_reports_systemctl_failures_and_preserves_pending_migration_retries(self) -> None:
        from hub.installer import HubInstaller

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nas_root = root / 'nas'
            cat_dir = root / 'catalog'
            cat_dir.mkdir(parents=True, exist_ok=True)
            (cat_dir / 'repository-public.pem').write_text('dummy', encoding='utf-8')
            state_dir = nas_root / 'data' / 'plugin' / 'plugin-hub' / 'state'
            state_dir.mkdir(parents=True, exist_ok=True)
            dm_base = nas_root / 'data' / 'plugin' / 'xiaomi-device-manager'
            (dm_base / 'current' / 'config').mkdir(parents=True, exist_ok=True)
            unit_dir = nas_root / 'etc' / 'systemd' / 'system'
            unit_dir.mkdir(parents=True, exist_ok=True)
            legacy_unit = (
                '[Service]\n'
                'Environment=NATIVE_ACCESS_FILE=/data/plugin/plugin-hub/native-access.json\n'
                'ExecStart=/usr/bin/python3 /data/plugin/xiaomi-device-manager/current/server.py\n'
            )
            unit_path = unit_dir / 'xiaomi-device-manager.service'
            unit_path.write_text(legacy_unit, encoding='utf-8')
            (dm_base / 'current' / 'config' / 'xiaomi-device-manager.service').write_text(
                legacy_unit, encoding='utf-8'
            )
            manifest = {
                'schemaVersion': 1,
                'id': 'devicemanager',
                'name': 'Device Manager',
                'version': '1.0.0',
                'pluginId': 9001,
                'port': 18991,
                'service': 'xiaomi-device-manager.service',
                'nginx': 'xiaomi-device-manager.conf',
                'healthPath': '/api/health',
                'firstPartySocketBridge': True,
                'paths': {
                    'releaseRoot': '/data/plugin/xiaomi-device-manager',
                    'uiKey': 'devicemanager',
                    'iconName': 'devicemanager.icon',
                },
                'registry': {'info': {'name': 'Device Manager', 'version': '1.0.0'}},
            }
            state_file = state_dir / 'devicemanager.json'
            state_file.write_text(
                json.dumps({'managed': True, 'userId': 'u10001', 'manifest': manifest}),
                encoding='utf-8',
            )

            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / 'repository-public.pem',
                user_id='u10001',
                root=nas_root,
                execute_system=True,
            )

            # 1. Fail daemon-reload on attempt 1 -> must NOT report restored; unit is rewritten but retry flags remain persisted
            with patch('hub.installer.subprocess.run') as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=1, stdout='', stderr='dbus unavailable')
                res1 = inst.restore_managed()
            self.assertFalse(res1['ok'])
            self.assertEqual(res1['restored'], [])
            self.assertEqual(len(res1['failed']), 1)
            self.assertIn('daemon-reload', res1['failed'][0]['error'])
            cmds1 = [c.args[0] for c in mock_run.call_args_list]
            self.assertEqual(cmds1, [['systemctl', 'daemon-reload']])

            # 2. Attempt 2: daemon-reload succeeds, restart fails -> must still call daemon-reload & restart, and report failed
            def _reload_ok_restart_fail(cmd, **_kwargs):
                if cmd == ['systemctl', 'daemon-reload']:
                    return SimpleNamespace(returncode=0, stdout='', stderr='')
                return SimpleNamespace(returncode=1, stdout='', stderr='restart failed')

            with patch('hub.installer.subprocess.run', side_effect=_reload_ok_restart_fail) as mock_run2:
                res2 = inst.restore_managed()
            self.assertFalse(res2['ok'])
            self.assertEqual(res2['restored'], [])
            self.assertEqual(len(res2['failed']), 1)
            self.assertIn('restart', res2['failed'][0]['error'])
            cmds2 = [c.args[0] for c in mock_run2.call_args_list]
            self.assertEqual(
                cmds2,
                [['systemctl', 'daemon-reload'], ['systemctl', 'restart', 'xiaomi-device-manager.service']],
            )

            # 3. Attempt 3: restart succeeds -> only restart needed now (reload already cleared), then clears restart flag
            with patch('hub.installer.subprocess.run') as mock_run3:
                mock_run3.return_value = SimpleNamespace(returncode=0, stdout='', stderr='')
                res3 = inst.restore_managed()
            self.assertEqual(res3, {'ok': True, 'restored': ['devicemanager']})
            cmds3 = [c.args[0] for c in mock_run3.call_args_list]
            self.assertEqual(cmds3, [['systemctl', 'restart', 'xiaomi-device-manager.service']])

            # 4. Steady-state attempt 4: uses --no-block start, and surfaces failure if start fails
            with patch('hub.installer.subprocess.run') as mock_run4:
                mock_run4.return_value = SimpleNamespace(returncode=1, stdout='', stderr='start failed')
                res4 = inst.restore_managed()
            self.assertFalse(res4['ok'])
            self.assertEqual(res4['restored'], [])
            cmds4 = [c.args[0] for c in mock_run4.call_args_list]
            self.assertEqual(cmds4, [['systemctl', '--no-block', 'start', 'xiaomi-device-manager.service']])


    def test_restore_managed_and_bridge_migration_write_ahead_before_mutating_unit_or_token(self) -> None:
        import hub.installer as installer_mod
        from hub.installer import HubInstaller

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nas_root = root / 'nas'
            cat_dir = root / 'catalog'
            cat_dir.mkdir(parents=True, exist_ok=True)
            (cat_dir / 'repository-public.pem').write_text('dummy', encoding='utf-8')
            state_dir = nas_root / 'data' / 'plugin' / 'plugin-hub' / 'state'
            state_dir.mkdir(parents=True, exist_ok=True)
            dm_base = nas_root / 'data' / 'plugin' / 'xiaomi-device-manager'
            (dm_base / 'current' / 'config').mkdir(parents=True, exist_ok=True)
            unit_dir = nas_root / 'etc' / 'systemd' / 'system'
            unit_dir.mkdir(parents=True, exist_ok=True)
            legacy_unit = (
                '[Service]\n'
                'Environment=NATIVE_ACCESS_FILE=/data/plugin/plugin-hub/native-access.json\n'
                'ExecStart=/usr/bin/python3 /data/plugin/xiaomi-device-manager/current/server.py\n'
            )
            unit_path = unit_dir / 'xiaomi-device-manager.service'
            unit_path.write_text(legacy_unit, encoding='utf-8')
            manifest = {
                'schemaVersion': 1,
                'id': 'devicemanager',
                'name': 'Device Manager',
                'version': '1.0.0',
                'pluginId': 9001,
                'port': 18991,
                'service': 'xiaomi-device-manager.service',
                'nginx': 'xiaomi-device-manager.conf',
                'healthPath': '/api/health',
                'firstPartySocketBridge': True,
                'paths': {
                    'releaseRoot': '/data/plugin/xiaomi-device-manager',
                    'uiKey': 'devicemanager',
                    'iconName': 'devicemanager.icon',
                },
                'registry': {'info': {'name': 'Device Manager', 'version': '1.0.0'}},
            }
            state_file = state_dir / 'devicemanager.json'
            state_file.write_text(
                json.dumps({'managed': True, 'userId': 'u10001', 'manifest': manifest}),
                encoding='utf-8',
            )

            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / 'repository-public.pem',
                user_id='u10001',
                root=nas_root,
                execute_system=True,
            )

            real_write_json = installer_mod.atomic_write_json

            def _fail_state_enospc(path: Path, data: object, mode: int = 0o644) -> None:
                if Path(path) == state_file:
                    raise OSError(28, 'No space left on device')
                return real_write_json(path, data, mode=mode)

            # 1. migrate_installed_gateway_bridges() fails ENOSPC -> unit & token MUST remain untouched
            with patch.object(installer_mod, 'atomic_write_json', side_effect=_fail_state_enospc):
                migrated = inst.migrate_installed_gateway_bridges()
            self.assertEqual(migrated, [])
            self.assertEqual(unit_path.read_text(encoding='utf-8'), legacy_unit)
            self.assertFalse((dm_base / 'gateway-proxy-token').exists())

            # 2. restore_managed() fails ENOSPC while persisting pending flags -> unit & token MUST remain untouched
            with (
                patch.object(installer_mod, 'atomic_write_json', side_effect=_fail_state_enospc),
                patch('hub.installer.subprocess.run') as mock_run_fail,
            ):
                res_fail = inst.restore_managed()
            self.assertFalse(res_fail['ok'])
            self.assertEqual(res_fail['restored'], [])
            self.assertEqual(mock_run_fail.call_count, 0)
            self.assertEqual(unit_path.read_text(encoding='utf-8'), legacy_unit)
            self.assertFalse((dm_base / 'gateway-proxy-token').exists())

            # 3. Once writable again, restore_managed() persists flags, migrates unit/token, and runs daemon-reload + restart
            with patch('hub.installer.subprocess.run') as mock_run_ok:
                mock_run_ok.return_value = SimpleNamespace(returncode=0, stdout='', stderr='')
                res_ok = inst.restore_managed()
            self.assertEqual(res_ok, {'ok': True, 'restored': ['devicemanager']})
            cmds = [c.args[0] for c in mock_run_ok.call_args_list]
            self.assertEqual(
                cmds,
                [['systemctl', 'daemon-reload'], ['systemctl', 'restart', 'xiaomi-device-manager.service']],
            )
            self.assertNotIn('/data/plugin/plugin-hub/native-access.json', unit_path.read_text(encoding='utf-8'))
            self.assertTrue((dm_base / 'gateway-proxy-token').is_file())
            final_state = json.loads(state_file.read_text(encoding='utf-8'))
            self.assertNotIn('pendingBridgeDaemonReload', final_state)
            self.assertNotIn('pendingBridgeRestart', final_state)


    def test_migrate_legacy_bridge_unit_atomic_write_preserves_unit_on_enospc(self) -> None:
        import errno
        import os
        import stat
        import hub.installer as installer_mod
        from hub.installer import HubInstaller

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nas_root = root / 'nas'
            cat_dir = root / 'catalog'
            cat_dir.mkdir(parents=True, exist_ok=True)
            (cat_dir / 'repository-public.pem').write_text('dummy', encoding='utf-8')
            state_dir = nas_root / 'data' / 'plugin' / 'plugin-hub' / 'state'
            state_dir.mkdir(parents=True, exist_ok=True)
            dm_base = nas_root / 'data' / 'plugin' / 'xiaomi-device-manager'
            cached_cfg_dir = dm_base / 'current' / 'config'
            cached_cfg_dir.mkdir(parents=True, exist_ok=True)
            unit_dir = nas_root / 'etc' / 'systemd' / 'system'
            unit_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(unit_dir, 0o755)
            legacy_unit = (
                '[Service]\n'
                'Environment=NATIVE_ACCESS_FILE=/data/plugin/plugin-hub/native-access.json\n'
                'ExecStart=/usr/bin/python3 /data/plugin/xiaomi-device-manager/current/server.py\n'
            )
            cached_unit = cached_cfg_dir / 'xiaomi-device-manager.service'
            cached_unit.write_bytes(legacy_unit.encode('utf-8'))
            unit_path = unit_dir / 'xiaomi-device-manager.service'
            unit_path.write_bytes(legacy_unit.encode('utf-8'))
            manifest = {
                'schemaVersion': 1,
                'id': 'devicemanager',
                'name': 'Device Manager',
                'version': '1.0.0',
                'pluginId': 9001,
                'port': 18991,
                'service': 'xiaomi-device-manager.service',
                'nginx': 'xiaomi-device-manager.conf',
                'healthPath': '/api/health',
                'firstPartySocketBridge': True,
                'paths': {
                    'releaseRoot': '/data/plugin/xiaomi-device-manager',
                    'uiKey': 'devicemanager',
                    'iconName': 'devicemanager.icon',
                },
                'registry': {'info': {'name': 'Device Manager', 'version': '1.0.0'}},
            }
            state_file = state_dir / 'devicemanager.json'
            state_file.write_text(
                json.dumps({'managed': True, 'userId': 'u10001', 'manifest': manifest}),
                encoding='utf-8',
            )

            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / 'repository-public.pem',
                user_id='u10001',
                root=nas_root,
                execute_system=True,
            )

            real_os_open = os.open
            real_os_write = os.write
            tracked_tmp_fds: set[int] = set()
            norm_unit_dir = os.path.normcase(str(unit_dir.resolve()))

            def _tracking_open(path_arg: object, flags: int, *args: object, **kwargs: object) -> int:
                fd = real_os_open(path_arg, flags, *args, **kwargs)
                path_str = os.fspath(path_arg)
                if isinstance(path_str, str) and path_str.endswith('.tmp'):
                    parent_norm = os.path.normcase(str(Path(path_str).parent.resolve()))
                    if parent_norm == norm_unit_dir:
                        tracked_tmp_fds.add(fd)
                return fd

            def _enospc_on_unit_tmp_write(fd: int, data: object) -> int:
                if fd in tracked_tmp_fds:
                    tracked_tmp_fds.discard(fd)
                    raise OSError(errno.ENOSPC, 'No space left on device')
                return real_os_write(fd, data)

            # 1. ENOSPC mid-write on service_target temp file MUST NOT truncate the installed unit
            #    and MUST clean up temp files and fail restore_managed without restarting.
            with (
                patch.object(installer_mod.os, 'open', side_effect=_tracking_open),
                patch.object(installer_mod.os, 'write', side_effect=_enospc_on_unit_tmp_write),
                patch('hub.installer.subprocess.run') as mock_run_fail,
            ):
                res_fail = inst.restore_managed()
            self.assertFalse(res_fail['ok'])
            self.assertEqual(res_fail['restored'], [])
            self.assertEqual(mock_run_fail.call_count, 0)
            self.assertEqual(unit_path.read_bytes(), legacy_unit.encode('utf-8'))
            self.assertEqual([p.name for p in unit_dir.iterdir()], ['xiaomi-device-manager.service'])
            if os.name != 'nt':
                self.assertEqual(stat.S_IMODE(unit_dir.stat().st_mode), 0o755)
            mid_state = json.loads(state_file.read_text(encoding='utf-8'))
            self.assertTrue(mid_state.get('pendingBridgeDaemonReload'))
            self.assertTrue(mid_state.get('pendingBridgeRestart'))

            # 2. Once disk space recovers, retry MUST detect intact legacy unit, migrate atomically,
            #    preserve LF bytes + 0644 unit / 0755 parent permissions on POSIX, reload/restart systemd, and clear flags.
            with patch('hub.installer.subprocess.run') as mock_run_ok:
                mock_run_ok.return_value = SimpleNamespace(returncode=0, stdout='', stderr='')
                res_ok = inst.restore_managed()
            self.assertEqual(res_ok, {'ok': True, 'restored': ['devicemanager']})
            cmds = [c.args[0] for c in mock_run_ok.call_args_list]
            self.assertEqual(
                cmds,
                [['systemctl', 'daemon-reload'], ['systemctl', 'restart', 'xiaomi-device-manager.service']],
            )
            migrated_bytes = unit_path.read_bytes()
            self.assertNotIn(b'\r\n', migrated_bytes)
            migrated_text = migrated_bytes.decode('utf-8')
            self.assertNotIn('/data/plugin/plugin-hub/native-access.json', migrated_text)
            self.assertIn('/data/plugin/xiaomi-device-manager/native-access.json', migrated_text)
            if os.name != 'nt':
                self.assertEqual(stat.S_IMODE(unit_path.stat().st_mode), 0o644)
                self.assertEqual(stat.S_IMODE(unit_dir.stat().st_mode), 0o755)
            self.assertEqual([p.name for p in unit_dir.iterdir()], ['xiaomi-device-manager.service'])
            final_state = json.loads(state_file.read_text(encoding='utf-8'))
            self.assertNotIn('pendingBridgeDaemonReload', final_state)
            self.assertNotIn('pendingBridgeRestart', final_state)

    def test_atomic_write_file_bytes_uses_o_binary_and_preserves_lf_bytes(self) -> None:
        import os
        import hub.installer as installer_mod

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'etc' / 'systemd' / 'system' / 'demo.service'
            payload = b'[Unit]\nDescription=Demo\n\n[Service]\nExecStart=/usr/bin/python3 app.py\n'

            # 1. Real write preserves exact LF bytes with zero CRLF translation.
            installer_mod._atomic_write_file_bytes(target, payload, mode=0o644)
            written = target.read_bytes()
            self.assertEqual(written, payload)
            self.assertNotIn(b'\r\n', written)

            # 2. Verify O_BINARY bit is always included in os.open flags when supported by platform.
            real_os_open = os.open
            fake_binary_bit = getattr(os, 'O_BINARY', 1 << 29)
            observed_flags: list[int] = []

            def _capture_open(path_arg: object, flags: int, *args: object, **kwargs: object) -> int:
                path_str = os.fspath(path_arg)
                if isinstance(path_str, str) and path_str.endswith('.tmp'):
                    observed_flags.append(flags)
                    if not hasattr(os, 'O_BINARY'):
                        flags &= ~fake_binary_bit
                return real_os_open(path_arg, flags, *args, **kwargs)

            with (
                patch.object(installer_mod.os, 'O_BINARY', fake_binary_bit, create=True),
                patch.object(installer_mod.os, 'open', side_effect=_capture_open),
            ):
                installer_mod._atomic_write_file_bytes(target, payload, mode=0o644)

            self.assertEqual(len(observed_flags), 1)
            self.assertNotEqual(observed_flags[0] & fake_binary_bit, 0)
            self.assertEqual(target.read_bytes(), payload)

    def test_step5a_reboot_units_hardening_native_restore_sync_and_market_start(self) -> None:
        from hub.installer import HubInstaller

        repo_root = Path(__file__).resolve().parent.parent
        hub_unit_tpl = (repo_root / 'adapters/hub-store/xiaomi-plugin-hub.service').read_text(encoding='utf-8')
        restore_unit_tpl = (repo_root / 'adapters/hub-restore/xiaomi-plugin-hub-restore.service').read_text(
            encoding='utf-8'
        )
        for text in (hub_unit_tpl, restore_unit_tpl):
            self.assertIn('RequiresMountsFor=/data', text)
            self.assertIn('After=local-fs.target network-online.target', text)
            self.assertIn('Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin', text)
            self.assertNotIn('data.mount', text)
            self.assertNotIn('Group=www-data', text)
        self.assertIn('Restart=always', hub_unit_tpl)
        self.assertIn('ConditionPathExists=/data/plugin/plugin-hub/current', restore_unit_tpl)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = root / 'catalog'
            catalog.mkdir()
            (catalog / 'catalog.json').write_text('{}', encoding='utf-8')
            install('u10001', root, catalog)
            installed_restore = root / 'etc/systemd/system/xiaomi-plugin-hub-restore.service'
            self.assertTrue(installed_restore.is_file())
            restore_bytes = installed_restore.read_bytes()
            self.assertNotIn(b'\r\n', restore_bytes)
            self.assertIn('--user-id u10001 restore', restore_bytes.decode('utf-8'))

            inst = HubInstaller(
                catalog_dir=catalog,
                public_key=catalog / 'repository-public.pem',
                user_id='u10001',
                root=root,
                execute_system=True,
            )
            with patch('hub.installer.subprocess.run') as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=0, stdout='', stderr='')
                res = inst.restore_managed()
            self.assertEqual(res, {'ok': True, 'restored': []})
            cmds = [call.args[0] for call in mock_run.call_args_list]
            self.assertIn(['systemctl', '--no-block', 'start', 'xiaomi-plugin-hub.service'], cmds)

            with patch('hub.installer.subprocess.run') as mock_run_fail:
                mock_run_fail.return_value = SimpleNamespace(returncode=1, stdout='', stderr='unit failed')
                res_fail = inst.restore_managed()
            self.assertFalse(res_fail['ok'])
            self.assertEqual(res_fail['failed'][0]['stateFile'], 'xiaomi-plugin-hub.service')

    def test_step5b_cron_boot_restore_lifecycle_and_opt_in_nat_replay(self) -> None:
        import os
        import stat
        from hub.installer import HubInstaller

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = root / 'catalog'
            catalog.mkdir()
            (catalog / 'catalog.json').write_text('{}', encoding='utf-8')
            other_cron = root / 'etc/cron.d/firmware-other'
            other_cron.parent.mkdir(parents=True, exist_ok=True)
            other_cron.write_bytes(b'@reboot root /bin/true\n')

            install('u10001', root, catalog)
            cron_file = root / 'etc/cron.d/xiaomi-plugin-hub-restore'
            boot_sh = root / 'data/plugin/plugin-hub/boot-restore.sh'
            self.assertTrue(cron_file.is_file())
            self.assertTrue(boot_sh.is_file())
            self.assertNotIn('.', cron_file.name)
            self.assertNotIn(b'\r\n', cron_file.read_bytes())
            self.assertNotIn(b'\r\n', boot_sh.read_bytes())
            self.assertIn('@reboot root /data/plugin/plugin-hub/boot-restore.sh', cron_file.read_text(encoding='utf-8'))
            self.assertIn('systemctl', boot_sh.read_text(encoding='utf-8'))
            self.assertIn('logger -t xiaomi-plugin-hub-restore', boot_sh.read_text(encoding='utf-8'))
            if os.name != 'nt':
                self.assertEqual(stat.S_IMODE(os.lstat(cron_file).st_mode), 0o644)
                self.assertEqual(stat.S_IMODE(os.lstat(boot_sh).st_mode), 0o755)

            inst = HubInstaller(
                catalog_dir=catalog,
                public_key=catalog / 'repository-public.pem',
                user_id='u10001',
                root=root,
                execute_system=True,
            )

            with patch('hub.installer.subprocess.run') as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=0, stdout='', stderr='')
                res = inst.restore_managed()
            self.assertTrue(res['ok'])
            cmds = [c.args[0] for c in mock_run.call_args_list]
            self.assertFalse(any('/usr/sbin/iptables' in c[0] for c in cmds))

            nat_state = root / 'data/plugin/xiaomi-docker-bridge-nat.json'
            nat_state.parent.mkdir(parents=True, exist_ok=True)
            nat_state.write_text(json.dumps({'enabled': False, 'docker0Cidr': '172.17.0.0/16'}), encoding='utf-8')
            with patch('hub.installer.subprocess.run') as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=0, stdout='', stderr='')
                res = inst.restore_managed()
            self.assertTrue(res['ok'])
            cmds = [c.args[0] for c in mock_run.call_args_list]
            self.assertFalse(any('/usr/sbin/iptables' in c[0] for c in cmds))

            nat_state.write_text(json.dumps({'enabled': True, 'docker0Cidr': '172.17.0.0/16'}), encoding='utf-8')
            def _nat_miss_then_add(cmd, **_kw):
                if cmd[:4] == ['/usr/sbin/iptables', '-t', 'nat', '-C']:
                    return SimpleNamespace(returncode=1, stdout='', stderr='No chain/target/match')
                return SimpleNamespace(returncode=0, stdout='', stderr='')
            with patch('hub.installer.subprocess.run', side_effect=_nat_miss_then_add) as mock_run:
                res = inst.restore_managed()
            self.assertTrue(res['ok'])
            cmds = [c.args[0] for c in mock_run.call_args_list]
            self.assertIn(
                ['/usr/sbin/iptables', '-t', 'nat', '-C', 'POSTROUTING', '-s', '172.17.0.0/16', '!', '-o', 'docker0', '-j', 'MASQUERADE'],
                cmds,
            )
            self.assertIn(
                ['/usr/sbin/iptables', '-t', 'nat', '-A', 'POSTROUTING', '-s', '172.17.0.0/16', '!', '-o', 'docker0', '-j', 'MASQUERADE'],
                cmds,
            )
            self.assertFalse(any('FORWARD' in ' '.join(c) for c in cmds))

            nat_state.write_text(json.dumps({'enabled': True, 'docker0Cidr': '8.8.8.0/24'}), encoding='utf-8')
            with patch('hub.installer.subprocess.run') as mock_run:
                mock_run.return_value = SimpleNamespace(returncode=0, stdout='', stderr='')
                res = inst.restore_managed()
            self.assertTrue(res['ok'])
            cmds = [c.args[0] for c in mock_run.call_args_list]
            self.assertFalse(any('/usr/sbin/iptables' in c[0] for c in cmds))

            nat_state.write_text(json.dumps({'enabled': True, 'docker0Cidr': '172.17.0.0/16'}), encoding='utf-8')
            def _nat_fail(cmd, **_kw):
                if cmd[0] == '/usr/sbin/iptables':
                    return SimpleNamespace(returncode=1, stdout='', stderr='module missing')
                return SimpleNamespace(returncode=0, stdout='', stderr='')
            with patch('hub.installer.subprocess.run', side_effect=_nat_fail):
                res = inst.restore_managed()
            self.assertTrue(res['ok'])

            withdraw(root)
            self.assertFalse(cron_file.exists())
            self.assertFalse(boot_sh.exists())
            self.assertTrue(other_cron.is_file())

if __name__ == '__main__':
    unittest.main()
