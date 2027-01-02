"""Native-entry gateway, bridge isolation, boot restore, and packaging checks."""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.request
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import hub.installer as installer_mod
from adapters.devicemanager.runtime.server import DeviceManagerRequestHandler
from hub.installer import HubInstaller
from hub.native_entry import (
    _is_valid_gateway_token,
    _sanitize_forwarded_query,
    build_plugin_projection_descriptor,
    cgi_main,
    install,
    main as native_entry_main,
    page_request,
    render_nginx,
    withdraw,
)
from hub.security import LanAuthManager, load_native_access_and_proxy_token, load_or_create_plugin_secret
from hub.server import HubRequestHandler, HubWebServer
from plugin_sdk.runtime import Request, UnixServer, plugin_application
from scripts.build_catalog import build_catalog
from scripts.verify_release import VerificationError, verify_release_catalog
from tests._helpers import REPO_ROOT, build_sample_catalog, json_request, start_test_server


def _write_bridge_state(
    state_dir: Path,
    plugin_id: str,
    socket_bridge: bool = True,
    *,
    native_projected: bool = False,
) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, object] = {
        "id": plugin_id,
        "name": f"Plugin {plugin_id}",
        "version": "1.0.0",
        "port": 19300,
        "paths": {"iconName": f"{plugin_id}.icon"},
    }
    if socket_bridge:
        manifest["firstPartySocketBridge"] = True
    payload: dict[str, object] = {"managed": True, "userId": "u10001", "manifest": manifest}
    if native_projected:
        payload["nativeProjected"] = True
    (state_dir / f"{plugin_id}.json").write_text(json.dumps(payload), encoding="utf-8")


class NativeEntryTest(unittest.TestCase):
    @unittest.skipUnless(hasattr(socket, 'AF_UNIX'), 'the installed plugin uses a Unix socket')
    @unittest.skipUnless(os.name == "posix", "POSIX boot restore helper")
    def test_probe_replays_restore_once_when_mount_arrives_during_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data/plugin/plugin-hub/current").mkdir(parents=True)
            commands = root / "bin"
            commands.mkdir()
            def command(name, script):
                path = commands / name
                path.write_text("#!/bin/sh\n" + script + "\n", encoding="utf-8")
                path.chmod(0o755)
            command("logger", "exit 0")
            command("mountpoint", 'test -f "$TEST_ROOT/mounted"')
            command("systemctl", """
case "$1:$3" in
  is-active:xiaomi-plugin-hub-restore.service) test -f "$TEST_ROOT/active" ;;
  is-active:*|daemon-reload:*) exit 0 ;;
  cat:*) exit 1 ;;
  start:*|restart:*) echo "$1" >> "$TEST_ROOT/actions"; touch "$TEST_ROOT/mounted" "$TEST_ROOT/active" ;;
  *) exit 1 ;;
esac""")
            text = installer_mod.DEFAULT_HUB_BOOT_SCRIPT_TEMPLATE
            for path in ("/run/", "/data/"):
                text = text.replace(path, tmp + path)
            text = text.replace("PATH=/usr/local/sbin:", f"PATH={commands}:/usr/local/sbin:")
            text = text.replace("SYSTEMCTL=/usr/bin/systemctl", f'SYSTEMCTL="{commands}/systemctl"')
            script = root / "restore.sh"
            script.write_text(text, encoding="utf-8")
            def probe():
                subprocess.run(["sh", str(script), "--probe"], env={**os.environ, "TEST_ROOT": tmp},
                               check=True, timeout=10)
            marker = root / "run/xiaomi-plugin-hub-pool-restored"
            probe()
            self.assertFalse(marker.exists(), "a late mount is not a completed restore")
            probe()
            self.assertTrue(marker.is_file())
            probe()
            self.assertEqual((root / "actions").read_text().splitlines(), ["start", "restart"])

    def test_external_backend_receives_business_query_through_bridge_and_redirect(self) -> None:
        class PluginServer(UnixServer):
            address_family = socket.AF_UNIX

        def backend(environ, start_response):
            start_response('200 OK', [('Content-Type', 'text/plain')])
            return [environ['QUERY_STRING'].encode('ascii')]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner, pid, token = 'u10001', 'garden-log', 'installed-plugin-test-credential'
            state_dir = root / 'data/plugin/plugin-hub/state'
            state_dir.mkdir(parents=True)
            manifest = {'id': pid, 'pluginId': 20481, 'entry': {'type': 'unix-http'}}
            state = {'managed': True, 'userId': owner, 'manifest': manifest, 'nativeProjected': True}
            (state_dir / f'{pid}.json').write_text(json.dumps(state))
            descriptor = build_plugin_projection_descriptor(manifest)
            key = descriptor['info']['plugin']
            (state_dir.parent / 'native-projections.json').write_text(json.dumps({key: descriptor}))
            plugin_root = root / 'data/plugin' / pid
            plugin_root.mkdir()
            (plugin_root / 'gateway-proxy-token').write_text(token)
            sock = root / 'run' / f'xmhub-{pid}' / 'http.sock'
            sock.parent.mkdir(parents=True)
            access = {'allowed_users': [owner], 'user_id': owner}

            def request(path, **kwargs):
                env = {'USER': owner, 'REQUEST_METHOD': 'GET', 'REQUEST_URI': path}
                return page_request(env, io.BytesIO(), access, state_dir, nas_root=root, **kwargs)

            business = 'q=kept&limit=10&cursor=next%2Bpage&noteId=42&tag=red&tag=blue&empty='
            query = business + '&token=reserved&stok=reserved&bad%0Akey=value&badValue=%0D'
            with PluginServer(str(sock), Request) as server:
                server.set_app(plugin_application(pid, owner, token, plugin_root, backend))
                start_test_server(server)
                try:
                    for entry, options in ((key, {}), ('pluginhub/apps/' + pid, {'lan_market_prefix': ''})):
                        prefix = f'/plugin/{owner}/{entry}'
                        status, headers, _ = request(prefix + '?' + query, **options)
                        self.assertEqual(status, 302)
                        public = f'/apps/{pid}' if options else prefix
                        self.assertEqual(dict(headers)['Location'], public + '/?' + business)
                        status, _, body = request(prefix + '/api/notes?' + query, **options)
                        self.assertEqual(status, 200)
                        self.assertEqual(body.decode(), business)
                    self.assertEqual(request(prefix + '?q=' + 'a' * 8192, **options)[0], 414)
                finally:
                    server.shutdown()

    def test_external_entry_routes_only_to_its_installed_socket_and_uses_its_own_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch('hub.native_entry.UnixConnection') as upstream:
            root = Path(tmp)
            pid = 'garden-log'
            state_dir = root / 'data/plugin/plugin-hub/state'
            state_dir.mkdir(parents=True)
            manifest = {'id': pid, 'pluginId': 20481, 'entry': {'type': 'unix-http'},
                        'paths': {'releaseRoot': f'/data/plugin/{pid}', 'uiKey': pid}}
            state = {'managed': True, 'userId': 'u10001', 'nativeProjected': False, 'manifest': manifest}
            state_file = state_dir / f'{pid}.json'
            state_file.write_text(json.dumps(state))
            descriptor = build_plugin_projection_descriptor(manifest)
            key = descriptor['info']['plugin']
            (state_dir.parent / 'native-projections.json').write_text(json.dumps({key: descriptor}))
            plugin_token = 'plugin-specific-credential-only'
            token_path = root / 'data/plugin' / pid / 'gateway-proxy-token'
            token_path.parent.mkdir()
            token_path.write_text(plugin_token)
            req = {'USER': '10001', 'REQUEST_METHOD': 'GET', 'HTTP_X_HUB_SESSION': 'hub-session',
                   'HTTP_COOKIE': 'xiaomi_plugin_hub_session=hub-session', 'HTTP_X_CSRF_TOKEN': 'hub-csrf'}
            access = {'user_id': 'u10001', 'allowed_users': ['u10001'], 'proxy_token': 'market-credential-only'}
            def request(route, **kwargs):
                return page_request({**req, 'REQUEST_URI': '/plugin/10001/' + route}, io.BytesIO(), access,
                                    state_dir=state_dir, nas_root=root, **kwargs)

            response = upstream.return_value.getresponse.return_value
            response.status = 200
            response.getheaders.return_value = [('Content-Type', 'text/html'), ('Set-Cookie', 'unscoped=y; Path=/')]
            response.read.return_value = b'<a href="__COMMUNITY_BASE_PATH__/index.html">open</a>'
            self.assertEqual(request(key + '/index.html')[0], 404)
            upstream.assert_not_called()
            status, headers, body = request('pluginhub/apps/garden-log/index.html', lan_market_prefix='')
            self.assertEqual(status, 200)
            self.assertNotIn('Set-Cookie', dict(headers))
            self.assertIn(b'/apps/garden-log/index.html', body)
            self.assertEqual(upstream.call_args.kwargs['socket_path'], str(root / 'run/xmhub-garden-log/http.sock'))
            _, url, _, forwarded = upstream.return_value.request.call_args.args
            self.assertEqual(url, '/plugin/u10001/garden-log/index.html')
            self.assertEqual(forwarded['X-Xiaomi-Authenticated-User'], 'u10001')
            self.assertEqual(forwarded['X-Xiaomi-LAN-Proxy-Token'], plugin_token)
            self.assertFalse({'X-Hub-Session', 'Cookie', 'X-CSRF-Token'} & forwarded.keys())
            state_file.write_text(json.dumps({**state, 'nativeProjected': True}))
            self.assertEqual(request(key + '/config')[0], 200)
            self.assertEqual(request(key + '/index.html')[0], 200)
            self.assertEqual(upstream.return_value.request.call_args.args[3]['X-Xiaomi-Proxy-Token'], plugin_token)
            state_file.unlink()
            self.assertEqual(request(key + '/index.html')[0], 404)

    def test_single_entry_install_withdraw_and_restrictive_umask_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = root / "src-catalog"
            catalog.mkdir()
            (catalog / "catalog.json").write_text("{}", encoding="utf-8")
            (catalog / "repository-public.pem").write_text("PUB", encoding="utf-8")
            registries = [root / f"data/plugin/{name}.list" for name in ("server", "u10001", "u10002")]
            for reg in registries:
                reg.parent.mkdir(parents=True, exist_ok=True)
                reg.write_bytes(b'{"official":{"install":true}}\n')
            other_cron = root / "etc/cron.d/firmware-other"
            other_cron.parent.mkdir(parents=True, exist_ok=True)
            other_cron.write_bytes(b"@reboot root /bin/true\n")

            prev_umask = os.umask(0o077)
            try:
                install("u10001", root, catalog)
            finally:
                os.umask(prev_umask)

            for reg in registries:
                self.assertEqual(reg.read_bytes(), b'{"official":{"install":true}}\n')
            base = root / "data/plugin/plugin-hub"
            runtime = base / "current"
            entry = json.loads((base / "native-entry.json").read_text(encoding="utf-8"))
            self.assertEqual(entry["info"]["plugin"], "pluginhub")
            self.assertEqual(entry["icon"], "/icon/pluginhub.icon?v=2")
            self.assertEqual(entry["frontend"]["url"][0]["url"], "/index.html#/")
            self.assertEqual(json.loads((runtime / "hub/web/config").read_text(encoding="utf-8")), entry["frontend"])
            self.assertEqual(json.loads((base / "native-access.json").read_text(encoding="utf-8")), {"user_id": "u10001", "allowed_users": ["u10001"]})
            self.assertEqual(json.loads((base / "native-projections.json").read_text(encoding="utf-8")), {})
            self.assertGreaterEqual(len((base / "gateway-proxy-token").read_text(encoding="utf-8").strip()), 32)
            self.assertFalse((base / "admin-token").exists())
            nginx_conf = (root / "etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf").read_text(encoding="utf-8")
            self.assertIn("location = /cgi-bin/luci/plugincenter/plugin_control", nginx_conf)
            self.assertIn("xmhubdockerctl", nginx_conf)
            self.assertIn("xmhubdevicemanager", nginx_conf)
            self.assertIn('NAS_AUTH_METHOD "3"', nginx_conf)
            self.assertEqual((root / "data/plugin/www/icon/pluginhub.icon").read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
            cron_raw = (root / "etc/cron.d/xiaomi-plugin-hub-restore").read_bytes()
            self.assertNotIn(b"\r\n", cron_raw)
            cron_text = cron_raw.decode("utf-8")
            self.assertIn("HOME=/\n", cron_text)
            self.assertIn("@reboot root /data/plugin/plugin-hub/boot-restore.sh", cron_text)
            self.assertIn(
                "*/2 * * * * root test -f /run/xiaomi-plugin-hub-pool-restored && /usr/bin/systemctl is-active --quiet xiaomi-plugin-hub-restore.service || /data/plugin/plugin-hub/boot-restore.sh --probe",
                cron_text,
            )

            hotplug_path = root / "etc/syshotplug/pool/50.xiaomi-plugin-hub"
            hotplug_raw = hotplug_path.read_bytes()
            self.assertFalse(hotplug_path.is_symlink())
            self.assertNotIn(b"\r\n", hotplug_raw)
            hotplug_text = hotplug_raw.decode("utf-8")
            self.assertIn('ACTION', hotplug_text)
            self.assertIn('mounted', hotplug_text)
            self.assertIn('--pool-mounted', hotplug_text)

            boot_sh_text = (base / "boot-restore.sh").read_bytes().decode("utf-8")
            self.assertIn("--probe", boot_sh_text)
            self.assertIn("--pool-mounted", boot_sh_text)
            self.assertIn("POOL_RESTORED_MARKER=/run/xiaomi-plugin-hub-pool-restored", boot_sh_text)
            self.assertIn("restore_action=restart", boot_sh_text)

            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(base.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE((runtime / "adapters/hub-store/native-api.cgi").stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE((base / "gateway-proxy-token").stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE((root / "etc/cron.d/xiaomi-plugin-hub-restore").stat().st_mode), 0o644)
                self.assertEqual(stat.S_IMODE((base / "boot-restore.sh").stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE(hotplug_path.stat().st_mode), 0o755)

            withdraw(root)
            self.assertFalse((root / "etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf").exists())
            self.assertFalse((root / "etc/cron.d/xiaomi-plugin-hub-restore").exists())
            self.assertFalse(hotplug_path.exists())
            self.assertFalse((base / "native-projections.json").exists())
            self.assertTrue((base / "catalog/catalog.json").exists())
            self.assertTrue(other_cron.is_file())
            for reg in registries:
                self.assertEqual(reg.read_bytes(), b'{"official":{"install":true}}\n')

    def test_withdraw_clean_security_opt_in_and_symlink_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hub_base = root / "data/plugin/plugin-hub"
            sec_dir = hub_base / "security"
            tls_dir = hub_base / "tls"
            sec_dir.mkdir(parents=True)
            tls_dir.mkdir(parents=True)
            tls_cert = tls_dir / "lan-cert.pem"
            tls_cert.write_text("CERT", encoding="utf-8")
            legacy_token = hub_base / "admin-token"
            legacy_token.write_text("obsolete-lan-credential", encoding="utf-8")
            gateway_token = hub_base / "gateway-proxy-token"
            gateway_token.write_bytes(b"synthetic")
            trust_anchor = hub_base / "trusted-repository-public.pem"
            trust_anchor.write_text("TRUSTED-PEM", encoding="utf-8")
            signing_key_file = hub_base / "session-signing.key"
            signing_key_file.write_bytes(b"k" * 32)
            sec_names = ("developer-mode.json", "lan-auth.json", "revoked-sessions.json", "trusted-login-sources.json", "risk-freeze.json")
            for name in sec_names:
                (sec_dir / name).write_text("{}", encoding="utf-8")

            nginx_conf = root / "etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf"
            svc_unit = root / "etc/systemd/system/xiaomi-plugin-hub.service"
            for entry_f in (nginx_conf, svc_unit):
                entry_f.parent.mkdir(parents=True, exist_ok=True)
                entry_f.write_text("entry\n", encoding="utf-8")

            with self.subTest("default_withdraw_keeps_security_and_clean_requires_withdraw"):
                withdraw(root)
                self.assertFalse(nginx_conf.exists())
                for name in sec_names:
                    self.assertTrue((sec_dir / name).is_file())
                self.assertTrue(signing_key_file.is_file())
                self.assertFalse(legacy_token.exists())
                self.assertTrue(gateway_token.exists())
                with self.assertRaises(SystemExit) as cm:
                    with patch.object(sys, "argv", ["hub.native_entry", "--root", str(root), "--clean-security"]):
                        native_entry_main()
                self.assertEqual(cm.exception.code, 2)

            with self.subTest("preflight_symlink_guard_aborts_before_unlinking_entry_files"):
                orig_is_symlink = Path.is_symlink
                for bad_target in (sec_dir, signing_key_file):
                    for entry_f in (nginx_conf, svc_unit):
                        entry_f.write_text("entry\n", encoding="utf-8")
                    with patch.object(Path, "is_symlink", autospec=True, side_effect=lambda s, t=bad_target: True if s == t else orig_is_symlink(s)):
                        with self.assertRaisesRegex(RuntimeError, "Refusing symlink"):
                            withdraw(root, clean_security=True)
                    self.assertTrue(nginx_conf.is_file())
                    self.assertTrue(svc_unit.is_file())
                    self.assertTrue((sec_dir / "lan-auth.json").is_file())
                    self.assertTrue(signing_key_file.is_file())

            with self.subTest("opt_in_clean_security_removes_signing_key_and_json_while_keeping_tls"):
                with patch.object(sys, "argv", ["hub.native_entry", "--root", str(root), "--withdraw", "--clean-security"]):
                    native_entry_main()
                for name in sec_names:
                    self.assertFalse((sec_dir / name).exists())
                self.assertFalse(signing_key_file.exists())
                self.assertFalse(gateway_token.exists())
                self.assertFalse(nginx_conf.exists())
                self.assertFalse(svc_unit.exists())
                self.assertEqual(tls_cert.read_text(encoding="utf-8"), "CERT")
                self.assertTrue(trust_anchor.is_file())

            with self.subTest("remove_trust_anchor_requires_withdraw_and_respects_symlink_guard"):
                with self.assertRaises(SystemExit) as cm_ta:
                    with patch.object(sys, "argv", ["hub.native_entry", "--root", str(root), "--remove-trust-anchor"]):
                        native_entry_main()
                self.assertEqual(cm_ta.exception.code, 2)
                orig_is_symlink = Path.is_symlink
                nginx_conf.write_text("entry\n", encoding="utf-8")
                with patch.object(Path, "is_symlink", autospec=True, side_effect=lambda s: True if s == trust_anchor else orig_is_symlink(s)):
                    with self.assertRaisesRegex(RuntimeError, "Refusing symlink"):
                        withdraw(root, remove_trust_anchor=True)
                self.assertTrue(nginx_conf.is_file())
                with patch.object(sys, "argv", ["hub.native_entry", "--root", str(root), "--withdraw", "--remove-trust-anchor"]):
                    native_entry_main()
                self.assertFalse(trust_anchor.exists())

            with self.subTest("clean_security_reinstall_invalidates_prior_revoked_and_active_sessions"):
                cat_dir, pub_key, _ = build_sample_catalog(root / "cat")
                reinstall_root = root / "reinstall"
                (reinstall_root / "data/plugin").mkdir(parents=True)
                install("u10001", reinstall_root, cat_dir)
                hub2 = reinstall_root / "data/plugin/plugin-hub"
                tls2 = hub2 / "tls"
                tls2.mkdir(parents=True)
                (tls2 / "lan-cert.pem").write_text("CERT-2", encoding="utf-8")
                auth_file = hub2 / "security/lan-auth.json"
                password = "Owner login password"
                LanAuthManager(auth_file).reset_password(password)
                old_signing_key = load_or_create_plugin_secret(hub2 / "session-signing.key")

                srv1 = HubWebServer(
                    ("127.0.0.1", 0),
                    installer=HubInstaller(cat_dir, pub_key, "u10001", root=reinstall_root, execute_system=False),
                    trusted_proxy=False,
                    session_signing_key=old_signing_key,
                )
                start_test_server(srv1)
                try:
                    base1 = f"http://127.0.0.1:{srv1.server_address[1]}/plugin/u10001/pluginhub"
                    _, a_rev, _ = json_request(urllib.request.urlopen, f"{base1}/api/auth/login", {"userId": "u10001", "password": password})
                    _, a_act, _ = json_request(urllib.request.urlopen, f"{base1}/api/auth/login", {"userId": "u10001", "password": password})
                    self.assertEqual(json_request(urllib.request.urlopen, f"{base1}/api/catalog", headers={"X-Hub-Session": a_act["sessionToken"]})[0], 200)
                    self.assertEqual(json_request(urllib.request.urlopen, f"{base1}/api/auth/logout", {}, headers={"X-Hub-Session": a_rev["sessionToken"], "X-CSRF-Token": a_rev["csrfToken"]})[0], 200)
                finally:
                    srv1.shutdown()
                    srv1.server_close()

                withdraw(reinstall_root, clean_security=True)
                self.assertFalse((hub2 / "session-signing.key").exists())
                self.assertFalse((hub2 / "security/revoked-sessions.json").exists())
                self.assertFalse(auth_file.exists())
                self.assertEqual((tls2 / "lan-cert.pem").read_text(encoding="utf-8"), "CERT-2")

                install("u10001", reinstall_root, cat_dir)
                new_signing_key = load_or_create_plugin_secret(hub2 / "session-signing.key")
                self.assertNotEqual(new_signing_key, old_signing_key)
                LanAuthManager(auth_file).reset_password(password)

                srv2 = HubWebServer(
                    ("127.0.0.1", 0),
                    installer=HubInstaller(cat_dir, pub_key, "u10001", root=reinstall_root, execute_system=False),
                    trusted_proxy=False,
                    session_signing_key=new_signing_key,
                )
                start_test_server(srv2)
                try:
                    base2 = f"http://127.0.0.1:{srv2.server_address[1]}/plugin/u10001/pluginhub"
                    self.assertEqual(json_request(urllib.request.urlopen, f"{base2}/api/catalog", headers={"X-Hub-Session": a_rev["sessionToken"]})[0], 401)
                    self.assertEqual(json_request(urllib.request.urlopen, f"{base2}/api/catalog", headers={"X-Hub-Session": a_act["sessionToken"]})[0], 401)
                    st_l, a_new, _ = json_request(urllib.request.urlopen, f"{base2}/api/auth/login", {"userId": "u10001", "password": password})
                    self.assertEqual(st_l, 200)
                    self.assertEqual(json_request(urllib.request.urlopen, f"{base2}/api/catalog", headers={"X-Hub-Session": a_new["sessionToken"]})[0], 200)
                finally:
                    srv2.shutdown()
                    srv2.server_close()

    def test_bridge_routing_auth_session_isolation_and_query_sanitization(self) -> None:
        access = {"user_id": "u10001", "allowed_users": ["u10001"]}
        with tempfile.TemporaryDirectory() as tmp, patch("hub.native_entry.UnixConnection") as conn:
            state_dir = Path(tmp)
            _write_bridge_state(state_dir, "pcbackup", socket_bridge=False)
            _write_bridge_state(state_dir, "devicemanager", socket_bridge=True)
            _write_bridge_state(state_dir, "webdav", socket_bridge=True)

            with self.subTest("non_whitelisted_user_blocked"):
                st403, _, _ = page_request(
                    {
                        "USER": "u10002",
                        "HTTP_X_XIAOMI_AUTHENTICATED_USER": "u10001",
                        "HTTP_COOKIE": "xiaomi_plugin_hub_session=owner-token",
                        "REQUEST_URI": "/plugin/10001/pluginhub/index.html",
                    },
                    io.BytesIO(),
                    access,
                    state_dir,
                )
                self.assertEqual(st403, 403)
                conn.assert_not_called()

            with self.subTest("requires_first_party_socket_bridge"):
                st404, _, _ = page_request(
                    {"USER": "u10001", "REQUEST_URI": "/plugin/10001/pluginhub/apps/pcbackup/api/status", "REQUEST_METHOD": "GET"},
                    io.BytesIO(),
                    access,
                    state_dir,
                )
                self.assertEqual(st404, 404)
                conn.assert_not_called()

            with self.subTest("trailing_slash_redirect_sanitizes_query"):
                for uri, qs, expected in (
                    ("/plugin/10001/pluginhub?channel=stable", "", "/plugin/10001/pluginhub/?channel=stable"),
                    ("/plugin/10001/pluginhub", "tab=1&x=\x1b[31m&extra=drop", "/plugin/10001/pluginhub/?tab=1"),
                    ("/plugin/10001/pluginhub/apps/devicemanager?tab=ups", "", "/plugin/10001/pluginhub/apps/devicemanager/?tab=ups"),
                ):
                    st, hdrs, body = page_request(
                        {"USER": "u10001", "REQUEST_URI": uri, **({"QUERY_STRING": qs} if qs else {}), "REQUEST_METHOD": "GET"},
                        io.BytesIO(),
                        access,
                        state_dir,
                    )
                    self.assertEqual(st, 302)
                    self.assertEqual(dict(hdrs)["Location"], expected)
                    self.assertEqual(body, b"")

            resp = conn.return_value.getresponse.return_value
            with self.subTest("native_diagnostics_options"):
                resp.status = 200
                resp.getheaders.return_value = [("Content-Type", "application/json")]
                resp.read.return_value = b"{}"
                uri = "/plugin/10001/pluginhub/api/diagnostics"
                env = {"USER": "u10001", "REQUEST_METHOD": "GET", "REQUEST_URI": uri + "?includeLogs=1&windowMinutes=180"}
                self.assertEqual(page_request(env, io.BytesIO(), access, state_dir)[0], 200)
                self.assertEqual(conn.return_value.request.call_args.args[1],
                                 "/plugin/u10001/pluginhub/api/diagnostics?includeLogs=1&windowMinutes=180")
                for suffix in ("", "/download"):
                    for query in ("includeLogs=1&windowMinutes=180&pluginId=quicknote",
                                  "pluginId=quicknote&pluginId=webdav"):
                        env["REQUEST_URI"] = uri + suffix + "?" + query
                        self.assertEqual(page_request(env, io.BytesIO(), access, state_dir)[0], 200)
                        # Do not silently discard an invalid or repeated scope before the
                        # Hub's own validation; that could turn it into a global report.
                        self.assertEqual(conn.return_value.request.call_args.args[1],
                                         "/plugin/u10001/pluginhub/api/diagnostics" + suffix + "?" + query)
                env["REQUEST_URI"] = uri + "?pluginId=%0Aquicknote"
                self.assertEqual(page_request(env, io.BytesIO(), access, state_dir)[0], 400)
                env["REQUEST_URI"] = uri + "?unexpected=1"
                self.assertEqual(page_request(env, io.BytesIO(), access, state_dir)[0], 400)
            with self.subTest("hub_post_strips_spoofed_headers_and_forwards_proxy_token"):
                resp.status = 200
                resp.getheaders.return_value = [("Content-Type", "application/json")]
                resp.read.return_value = b"{}"
                st, _, _ = page_request(
                    {
                        "USER": "u10001",
                        "HTTP_X_XIAOMI_AUTHENTICATED_USER": "u10002",
                        "HTTP_X_CSRF_TOKEN": "csrf",
                        "HTTP_X_HUB_SESSION": "session",
                        "REQUEST_URI": "/plugin/10001/pluginhub/api/install",
                        "REQUEST_METHOD": "POST",
                        "CONTENT_LENGTH": "2",
                    },
                    io.BytesIO(b"{}"),
                    access,
                    proxy_token="gw-shared-secret-token-2026",
                )
                self.assertEqual(st, 200)
                m, p, b, h = conn.return_value.request.call_args.args
                self.assertEqual((m, p, b), ("POST", "/plugin/u10001/pluginhub/api/install", b"{}"))
                self.assertEqual(h["X-Xiaomi-Authenticated-User"], "u10001")
                self.assertEqual(h["X-Xiaomi-Proxy-Token"], "gw-shared-secret-token-2026")
                self.assertEqual(h["X-CSRF-Token"], "csrf")
                self.assertNotIn("X-Xiaomi-Client-DN", h)
                self.assertEqual(conn.call_args.kwargs["timeout"], 85)

            with self.subTest("child_bridge_isolates_session_cookie_and_rewrites_html"):
                resp.status = 302
                resp.getheaders.return_value = [
                    ("Content-Type", "text/html"),
                    ("Set-Cookie", "dm=token; Path=/plugin/u10001/devicemanager/"),
                    ("Location", "/plugin/u10001/devicemanager/?tab=1"),
                    ("Retry-After", "12"),
                ]
                resp.read.return_value = b'<meta content="__COMMUNITY_BASE_PATH__">'
                st_c, hdrs_c, body_c = page_request(
                    {
                        "USER": "10001",
                        "REQUEST_URI": "/plugin/10001/pluginhub/apps/devicemanager/index.html",
                        "HTTP_X_HUB_SESSION": "parent-session",
                        "HTTP_X_DEVICEMANAGER_SESSION": "child-session",
                        "HTTP_COOKIE": "bad=1; $Port; xiaomi_plugin_hub_session=parent; xiaomi_devicemanager_session=child; token=nas-token",
                    },
                    io.BytesIO(),
                    access,
                    state_dir,
                )
                self.assertEqual(st_c, 302)
                self.assertIn(b"/plugin/10001/pluginhub/apps/devicemanager", body_c)
                hdr_dict = dict(hdrs_c)
                self.assertIn("Path=/plugin/10001/pluginhub/apps/devicemanager/", hdr_dict["Set-Cookie"])
                self.assertEqual(hdr_dict["Location"], "/plugin/10001/pluginhub/apps/devicemanager/?tab=1")
                self.assertEqual(hdr_dict["Retry-After"], "12")
                c_args = conn.return_value.request.call_args.args
                self.assertEqual(c_args[3]["X-DeviceManager-Session"], "child-session")
                self.assertNotIn("X-Hub-Session", c_args[3])
                self.assertEqual(c_args[3]["Cookie"], "xiaomi_devicemanager_session=child")
                self.assertEqual(conn.call_args.kwargs["socket_path"], "/run/xiaomi-device-manager/http.sock")

            with self.subTest("nvr_media_grant_cookie_uses_the_actual_projection_path"):
                _write_bridge_state(state_dir, "nvr", socket_bridge=True, native_projected=True)
                resp.status = 200
                resp.getheaders.return_value = [("Set-Cookie", "xiaomi_nvr_media_session=test; "
                    "Path=/plugin/u10001/nvr/media/; HttpOnly; Secure; SameSite=None; Partitioned; Max-Age=600")]
                resp.read.return_value = b"{}"
                env = {"USER": "10001", "REQUEST_URI": "/plugin/10001/xmhubnvr/api/media/session",
                       "REQUEST_METHOD": "POST", "CONTENT_LENGTH": "2", "HTTP_X_NVR_SESSION": "child",
                       "HTTP_X_XIAOMI_NVR_ENTRY": "lan"}
                status, headers, _ = page_request(env, io.BytesIO(b"{}"), access, state_dir)
                self.assertEqual(status, 200)
                self.assertIn("Path=/plugin/10001/xmhubnvr/media/", dict(headers)["Set-Cookie"])
                self.assertIn("SameSite=None; Partitioned", dict(headers)["Set-Cookie"])
                forwarded = conn.return_value.request.call_args.args[3]
                self.assertEqual(forwarded["X-Xiaomi-Nvr-Entry"], "projection")
                self.assertEqual(forwarded["X-Nvr-Session"], "child")
                self.assertEqual(_sanitize_forwarded_query("cameraId=c&from=1&to=2&month=m&date=d&token=x"),
                                 "cameraId=c&from=1&to=2&month=m&date=d")
                env.update(REQUEST_METHOD="GET", CONTENT_LENGTH="0", REQUEST_URI=
                           "/plugin/10001/xmhubnvr/api/recordings/timeline?cameraId=c&date=2026-12-01&limit=100&cursor=next-page&token=secret")
                self.assertEqual(page_request(env, io.BytesIO(), access, state_dir)[0], 200)
                forwarded_uri = conn.return_value.request.call_args.args[1]
                self.assertIn("limit=100&cursor=next-page", forwarded_uri)
                self.assertNotIn("secret", forwarded_uri)
                fields = "hour=12&minute=05&page=2&pageSize=50&at=now"
                self.assertEqual(_sanitize_forwarded_query(fields, app_id="nvr"), fields)
                self.assertEqual(_sanitize_forwarded_query(fields, app_id="webdav"), "")
                self.assertEqual(_sanitize_forwarded_query("limit=100&cursor=next-page", app_id="webdav"), "")
                nginx = render_nginx("u10001")
                self.assertLess(nginx.index("proxy_pass http://unix:/run/xiaomi-nvr/http.sock"),
                                nginx.index("SCRIPT_FILENAME", nginx.index("xmhubdevicemanager")))
                self.assertIn("proxy_pass_request_headers off", nginx)

            with self.subTest("js_assets_unmutated_and_business_query_strips_firmware_tokens"):
                resp.status = 200
                resp.getheaders.return_value = [("Content-Type", "application/javascript; charset=utf-8")]
                js_payload = b'const sentinel = "__COMMUNITY_BASE_PATH__";'
                resp.read.return_value = js_payload
                _, _, body_js = page_request(
                    {"USER": "u10001", "REQUEST_METHOD": "GET", "REQUEST_URI": "/plugin/10001/pluginhub/apps/devicemanager/assets/devicemanager.js"},
                    io.BytesIO(),
                    access,
                    state_dir,
                )
                self.assertEqual(body_js, js_payload)

                resp.getheaders.return_value = [("Content-Type", "application/json")]
                resp.read.return_value = b'{"ok":true}'
                st_q, _, _ = page_request(
                    {
                        "USER": "u10001",
                        "REQUEST_URI": "/plugin/10001/pluginhub/apps/webdav/api/directories?target=remote&connectionId=c1&parent=%2FBackup&token=fw-sec&stok=luci-sec",
                        "REQUEST_METHOD": "GET",
                    },
                    io.BytesIO(),
                    access,
                    state_dir,
                )
                self.assertEqual(st_q, 200)
                forwarded_uri = conn.return_value.request.call_args.args[1]
                self.assertEqual(forwarded_uri, "/plugin/u10001/webdav/api/directories?target=remote&connectionId=c1&parent=%2FBackup")
                self.assertEqual(_sanitize_forwarded_query("v=20261118&tab=overview&evil=a\nb&ignored=1"), "v=20261118&tab=overview")

            with self.subTest("direct_projected_first_party_route_and_config_isolation"):
                _write_bridge_state(state_dir, "dockerctl", socket_bridge=True, native_projected=True)
                conn.reset_mock()
                st_unproj, _, _ = page_request(
                    {"USER": "u10001", "REQUEST_URI": "/plugin/10001/xmhubwebdav/index.html", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir,
                )
                self.assertEqual(st_unproj, 404)
                st_non_owner, _, _ = page_request(
                    {"USER": "u10002", "REQUEST_URI": "/plugin/10001/xmhubdockerctl/config", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir,
                )
                self.assertEqual(st_non_owner, 403)
                st_lan_deny, _, _ = page_request(
                    {"USER": "u10001", "REQUEST_URI": "/plugin/10001/xmhubdockerctl/index.html", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir, lan_market_prefix="/",
                )
                self.assertEqual(st_lan_deny, 404)
                st_redir, hdr_redir, _ = page_request(
                    {"USER": "u10001", "REQUEST_URI": "/plugin/10001/xmhubdockerctl?tab=compose", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir,
                )
                self.assertEqual((st_redir, dict(hdr_redir)["Location"]), (302, "/plugin/10001/xmhubdockerctl/?tab=compose"))
                st_cfg, hdr_cfg, body_cfg = page_request(
                    {"USER": "u10001", "REQUEST_URI": "/plugin/10001/xmhubdockerctl/config", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir,
                )
                self.assertEqual(st_cfg, 200)
                self.assertIn("application/json", dict(hdr_cfg)["Content-Type"])
                self.assertEqual(json.loads(body_cfg.decode("utf-8"))["sortid"], 11102)
                conn.assert_not_called()

                resp.status = 200
                resp.getheaders.return_value = [
                    ("Content-Type", "text/html; charset=utf-8"),
                    ("Set-Cookie", "dk=tok; Path=/plugin/u10001/dockerctl/"),
                ]
                resp.read.return_value = b'<meta name="base" content="__COMMUNITY_BASE_PATH__"><a href="__PLUGIN_MARKET_PATH__">'
                st_p, hdr_p, body_p = page_request(
                    {
                        "USER": "10001",
                        "REQUEST_URI": "/plugin/10001/xmhubdockerctl/index.html",
                        "HTTP_X_DOCKERCTL_SESSION": "dk-sess",
                        "HTTP_COOKIE": "xiaomi_plugin_hub_session=hub; xiaomi_dockerctl_session=dk",
                    },
                    io.BytesIO(),
                    access,
                    state_dir,
                )
                self.assertEqual(st_p, 200)
                self.assertEqual(dict(hdr_p)["Set-Cookie"], "dk=tok; Path=/plugin/10001/xmhubdockerctl/")
                self.assertIn(b'content="/plugin/10001/xmhubdockerctl"', body_p)
                self.assertIn(b'href="/plugin/10001/pluginhub/"', body_p)
                self.assertEqual(conn.return_value.request.call_args.args[1], "/plugin/u10001/dockerctl/index.html")
                self.assertEqual(conn.return_value.request.call_args.args[3]["X-Dockerctl-Session"], "dk-sess")
                self.assertEqual(conn.call_args.kwargs["socket_path"], "/run/xiaomi-dockerctl/http.sock")

                desc = build_plugin_projection_descriptor({"id": "dockerctl", "name": "Docker 控制台", "version": "1.0.0-hub.2", "port": 9302, "paths": {"iconName": "dockerctl.icon"}})
                self.assertEqual((desc["info"]["plugin"], desc["info"]["id"], desc["icon"]), ("xmhubdockerctl", 11102, "/icon/dockerctl.icon?v=1.0.0-hub.2"))
                lua_src = (REPO_ROOT / "adapters" / "hub-store" / "native-read.lua").read_text(encoding="utf-8")
                self.assertIn("native-projections.json", lua_src)
                self.assertIn("managed_entries", lua_src)


if __name__ == "__main__":
    unittest.main()
