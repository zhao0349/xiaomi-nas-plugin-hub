"""Native-entry metadata, CGI account boundary and isolated deployment checks."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hub.native_entry import install, page_request, withdraw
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
            config = (root / 'etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf').read_text()
            self.assertIn('location = /cgi-bin/luci/plugincenter/plugin_control', config)
            self.assertIn('NAS_AUTH_METHOD "3"', config)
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
            }, io.BytesIO(b'{}'), {'user_id': 'u10001', 'allowed_users': ['u10001']})
            self.assertEqual(status, 200)
            method, path, body, headers = connection.return_value.request.call_args.args
            self.assertEqual((method, path, body), ('POST', '/plugin/u10001/pluginhub/api/install', b'{}'))
            self.assertEqual(headers['X-Xiaomi-Authenticated-User'], 'u10001')
            self.assertEqual(headers['X-CSRF-Token'], 'csrf')
            self.assertNotIn('X-Xiaomi-Client-DN', headers)

    def test_backend_rechecks_account_even_with_existing_market_session(self):
        handler = object.__new__(HubRequestHandler)
        handler.path = '/plugin/u10001/pluginhub/index.html'
        handler.server = SimpleNamespace(user_id='u10001', uid_num='10001', admin_users={'u10001'},
            dev=False, trusted_proxy=True, proxy_token=None, require_account_header=True)
        for headers, denied in (({'X-Xiaomi-Authenticated-User': 'u10001'}, False),
                                ({'X-Xiaomi-Authenticated-User': 'u10002'}, True),
                                ({'X-Xiaomi-Client-DN': 'CN=nas.10001.client', 'X-Xiaomi-Client-Verify': 'SUCCESS'}, True)):
            handler.headers = headers
            self.assertEqual(handler._has_conflicting_client_identity(), denied)
        handler.server.require_account_header = False
        handler.headers = {'X-Xiaomi-Authenticated-User': 'u10001'}
        self.assertTrue(handler._has_conflicting_client_identity())


if __name__ == '__main__':
    unittest.main()
