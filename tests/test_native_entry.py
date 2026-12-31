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

    def test_route_body_limits_and_dockerctl_timeout_alignment(self) -> None:
        hub_conf = (REPO_ROOT / "adapters" / "hub-store" / "xiaomi-plugin-hub.conf").read_text(encoding="utf-8")
        self.assertIn("proxy_read_timeout 90s;", hub_conf)
        self.assertIn("fastcgi_read_timeout 90s;", render_nginx("u10001"))

        access = {"user_id": "u10001", "allowed_users": ["u10001"]}
        with tempfile.TemporaryDirectory() as tmp, patch("hub.native_entry.UnixConnection") as conn:
            state_dir = Path(tmp)
            _write_bridge_state(state_dir, "pcbackup")
            _write_bridge_state(state_dir, "dockerctl")
            _write_bridge_state(state_dir, "nvr", native_projected=True)
            resp = conn.return_value.getresponse.return_value
            resp.status = 200
            resp.getheaders.return_value = [("Content-Type", "application/json")]
            resp.read.return_value = b'{"ok":true}'

            nvr_png = b"\x89PNG\r\n\x1a\n" + (b"X" * 70000)
            st_snap, _, _ = page_request(
                {
                    "USER": "u10001",
                    "REQUEST_URI": "/plugin/10001/xmhubnvr/api/snapshots/prepare-download?filename=cam1.png",
                    "REQUEST_METHOD": "POST",
                    "CONTENT_TYPE": "image/png",
                    "CONTENT_LENGTH": str(len(nvr_png)),
                },
                io.BytesIO(nvr_png),
                access,
                state_dir,
            )
            self.assertEqual(st_snap, 200)
            self.assertEqual(
                conn.return_value.request.call_args.args[1],
                "/plugin/u10001/nvr/api/snapshots/prepare-download?filename=cam1.png",
            )
            self.assertEqual(conn.return_value.request.call_args.args[2], nvr_png)
            conn.reset_mock()

            st_snap_413, _, _ = page_request(
                {
                    "USER": "u10001",
                    "REQUEST_URI": "/plugin/10001/xmhubnvr/api/snapshots/prepare-download?filename=cam1.png",
                    "REQUEST_METHOD": "POST",
                    "CONTENT_TYPE": "image/png",
                    "CONTENT_LENGTH": str(8 * 1024 * 1024 + 1),
                },
                io.BytesIO(),
                access,
                state_dir,
            )
            self.assertEqual(st_snap_413, 413)
            conn.assert_not_called()

            chunk_payload = json.dumps({"dataBase64": base64.b64encode(b"X" * 65536).decode("ascii")}).encode("utf-8")
            st_chunk, _, _ = page_request(
                {"USER": "u10001", "REQUEST_URI": "/plugin/10001/pluginhub/apps/pcbackup/api/jobs/chunk", "REQUEST_METHOD": "POST", "CONTENT_LENGTH": str(len(chunk_payload))},
                io.BytesIO(chunk_payload),
                access,
                state_dir,
            )
            self.assertEqual(st_chunk, 200)

            conn.reset_mock()
            st_413, _, _ = page_request(
                {"USER": "u10001", "REQUEST_URI": "/plugin/10001/pluginhub/apps/pcbackup/api/jobs", "REQUEST_METHOD": "POST", "CONTENT_LENGTH": str(len(chunk_payload))},
                io.BytesIO(chunk_payload),
                access,
                state_dir,
            )
            self.assertEqual(st_413, 413)
            conn.assert_not_called()

            for uri, method, body, timeout_s in (
                ("/plugin/10001/pluginhub/apps/dockerctl/api/compose/up", "POST", b"x" * (96 * 1024), 75),
                ("/plugin/10001/pluginhub/apps/dockerctl/api/containers/upgrade", "POST", b'{"id":"portainer"}', 75),
                ("/plugin/10001/pluginhub/apps/dockerctl/api/operations?id=dk-op-1", "GET", b"", 60),
            ):
                st, _, _ = page_request(
                    {"USER": "u10001", "REQUEST_URI": uri, "REQUEST_METHOD": method, **({"CONTENT_LENGTH": str(len(body))} if body else {})},
                    io.BytesIO(body),
                    access,
                    state_dir,
                )
                self.assertEqual(st, 200)
                self.assertEqual(conn.call_args.kwargs["timeout"], timeout_s)

    def test_gateway_origin_framing_and_stderr_redaction(self) -> None:
        access = {"user_id": "u10001", "allowed_users": ["u10001"]}
        with tempfile.TemporaryDirectory() as tmp, patch("hub.native_entry.UnixConnection") as conn:
            root = Path(tmp)
            state_dir = root / "state"
            _write_bridge_state(state_dir, "devicemanager")
            dm_tok = root / "data" / "plugin" / "xiaomi-device-manager" / "gateway-proxy-token"
            dm_tok.parent.mkdir(parents=True, exist_ok=True)
            dm_tok.write_text("dm-plugin-proxy-token-secret-2026\n", encoding="utf-8")

            with self.subTest("malformed_uri_framing_and_unsafe_origin_400_403"):
                for bad_env, body, expected_status in (
                    ({"REQUEST_METHOD": "GET", "REQUEST_URI": "http://[::1/bad"}, b"", 400),
                    ({"REQUEST_METHOD": "GET", "REQUEST_URI": "/plugin/10001/pluginhub/api/status", "CONTENT_LENGTH": "2"}, b"{}", 400),
                    ({"REQUEST_METHOD": "POST", "REQUEST_URI": "/plugin/10001/pluginhub/api/install", "CONTENT_LENGTH": "+2"}, b"{}", 400),
                    ({"REQUEST_METHOD": "POST", "REQUEST_URI": "/plugin/10001/pluginhub/api/install", "HTTP_TRANSFER_ENCODING": "chunked"}, b"0\r\n\r\n", 400),
                    ({"REQUEST_METHOD": "POST", "REQUEST_URI": "/plugin/10001/pluginhub/api/install", "CONTENT_LENGTH": "10"}, b"short", 400),
                    ({"REQUEST_METHOD": "POST", "REQUEST_URI": "/plugin/10001/pluginhub/api/install", "CONTENT_LENGTH": "2", "HTTP_HOST": "192.168.31.10:8443", "HTTP_ORIGIN": "https://evil.example", "HTTP_SEC_FETCH_SITE": "cross-site"}, b"{}", 403),
                    ({"REQUEST_METHOD": "POST", "REQUEST_URI": "/plugin/10001/pluginhub/api/install", "CONTENT_LENGTH": "2", "HTTP_HOST": "192.168.31.10:8443", "HTTP_ORIGIN": "http://[::1"}, b"{}", 403),
                ):
                    st, _, _ = page_request({"USER": "u10001", **bad_env}, io.BytesIO(body), access, state_dir)
                    self.assertEqual(st, expected_status, msg=bad_env)

            with self.subTest("stderr_redacts_session_and_query_secrets"):
                err_buf = io.StringIO()
                with patch("sys.stderr", err_buf):
                    st_log, _, _ = page_request(
                        {
                            "USER": "u10001",
                            "REQUEST_METHOD": "POST",
                            "REQUEST_URI": "/plugin/10001/pluginhub/api/install",
                            "CONTENT_LENGTH": "2",
                            "HTTP_HOST": "192.168.31.10:8443",
                            "HTTP_ORIGIN": "https://evil.example/tok?secret=123",
                            "HTTP_X_HUB_SESSION": "super-secret-session",
                        },
                        io.BytesIO(b"{}"),
                        access,
                        state_dir,
                    )
                self.assertEqual(st_log, 403)
                self.assertNotIn("super-secret-session", err_buf.getvalue())
                self.assertNotIn("secret=123", err_buf.getvalue())

            with self.subTest("app_proxy_allows_file_null_while_lan_direct_denies"):
                resp = conn.return_value.getresponse.return_value
                resp.status = 200
                resp.getheaders.return_value = [("Content-Type", "application/json")]
                resp.read.return_value = b'{"ok":true}'
                for origin in ("file://", "null"):
                    st_app, _, _ = page_request(
                        {"USER": "u10001", "REQUEST_METHOD": "POST", "REQUEST_URI": "/plugin/10001/pluginhub/api/install", "CONTENT_LENGTH": "2", "HTTP_HOST": "192.168.31.10:8443", "HTTP_ORIGIN": origin, "HTTP_SEC_FETCH_SITE": "cross-site"},
                        io.BytesIO(b"{}"),
                        access,
                        state_dir,
                    )
                    self.assertEqual(st_app, 200)
                    st_lan, _, body_lan = page_request(
                        {"USER": "u10001", "REQUEST_METHOD": "POST", "REQUEST_URI": "/plugin/10001/pluginhub/apps/devicemanager/api/ups/policy", "CONTENT_LENGTH": "2", "HTTP_HOST": "192.168.31.10:8443", "HTTP_ORIGIN": origin, "HTTP_SEC_FETCH_SITE": "cross-site"},
                        io.BytesIO(b"{}"),
                        access,
                        state_dir,
                        nas_root=root,
                        lan_market_prefix="/plugin/10001/pluginhub",
                        proxy_token="hub-proxy-tok",
                    )
                    self.assertEqual(st_lan, 403)
                    self.assertEqual(json.loads(body_lan.decode("utf-8"))["errorCode"], "CROSS_ORIGIN_DENIED")

    def test_cgi_main_fail_closed_crlf_strip_and_gateway_token_validation(self) -> None:
        access = {"user_id": "u10001", "allowed_users": ["u10001"]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            acc_file = root / "native-access.json"
            tok_file = root / "gateway-proxy-token"
            acc_file.write_text("[]", encoding="utf-8")
            tok_file.write_text("gw-secret-token-value-123456\n", encoding="utf-8")
            out_503 = io.BytesIO()
            with (
                patch("hub.native_entry.ACCESS_FILE", acc_file),
                patch("hub.native_entry.PROXY_TOKEN_FILE", tok_file),
                patch("sys.stdout", SimpleNamespace(buffer=out_503)),
                patch("sys.stdin", SimpleNamespace(buffer=io.BytesIO())),
            ):
                cgi_main()
            self.assertIn(b"Status: 503", out_503.getvalue())

            acc_file.write_text(json.dumps(access), encoding="utf-8")
            out_timeout = io.BytesIO()
            with (
                patch("hub.native_entry.ACCESS_FILE", acc_file),
                patch("hub.native_entry.PROXY_TOKEN_FILE", tok_file),
                patch("hub.native_entry.page_request", side_effect=TimeoutError()),
                patch("sys.stdout", SimpleNamespace(buffer=out_timeout)),
            ):
                cgi_main()
            self.assertIn(b"Status: 504", out_timeout.getvalue())

            out_crlf = io.BytesIO()
            with (
                patch("hub.native_entry.ACCESS_FILE", acc_file),
                patch("hub.native_entry.PROXY_TOKEN_FILE", tok_file),
                patch("hub.native_entry.page_request", return_value=(200, [("Content-Type", "application/json"), ("X-Bad", "a\r\nb")], b"{}")),
                patch("sys.stdout", SimpleNamespace(buffer=out_crlf)),
            ):
                cgi_main()
            self.assertNotIn("X-Bad", out_crlf.getvalue().decode("utf-8"))

            self.assertTrue(_is_valid_gateway_token("gateway-secret-token-2026-ok"))
            self.assertFalse(_is_valid_gateway_token("gateway-token\nwith-newline"))
            tok_file.write_text("bad\ntoken-with-newline-123456", encoding="utf-8")
            with self.assertRaises(SystemExit):
                load_native_access_and_proxy_token(native_access_file=acc_file, proxy_token_file=tok_file, owner_uid="u10001")

    def test_hub_handler_channel_identity_and_hub_bridge_js(self) -> None:
        handler = object.__new__(HubRequestHandler)
        handler.path = "/plugin/u10001/pluginhub/index.html"
        handler.server = SimpleNamespace(
            user_id="u10001", uid_num="10001", admin_users={"u10001"},
            trusted_proxy=True, proxy_token=None, cgi_proxy_token=None, require_account_header=True,
        )
        for headers, denied in (
            ({"X-Xiaomi-Authenticated-User": "u10001"}, True),
            ({"X-Xiaomi-Client-DN": "CN=nas.10001.client", "X-Xiaomi-Client-Verify": "SUCCESS"}, False),
        ):
            handler.headers = headers
            self.assertEqual(handler._has_conflicting_client_identity(), denied)

        handler.server.cgi_proxy_token = "gw-shared-proxy-token-2026"
        handler.headers = {"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": "wrong"}
        self.assertTrue(handler._has_conflicting_client_identity())
        handler.headers = {"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": "gw-shared-proxy-token-2026"}
        self.assertFalse(handler._has_conflicting_client_identity())

        subprocess.run(["node", "tests/hub_bridge.cjs"], check=True, capture_output=True, text=True)

    def test_per_plugin_gateway_token_isolation_and_fail_closed_missing_token(self) -> None:
        for pid in ("115sync", "aliyundrivesync", "dockerctl", "motrix", "nvr", "pcbackup", "qbittorrent", "webdav"):
            srv_src = (REPO_ROOT / "adapters" / pid / "runtime" / "server.py").read_text(encoding="utf-8")
            self.assertNotIn("plugin-hub/", srv_src, msg=pid)
            self.assertIn("_vendor", srv_src, msg=pid)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cat_dir = work / "catalog"
            signing_key = work / "keys" / "repo.pem"
            build_catalog(output_dir=cat_dir, signing_key=signing_key, create_key=True, plugin_ids=["devicemanager"])
            self.assertTrue(verify_release_catalog(cat_dir, repo_root=None)["ok"])

            nas_root = work / "nas-root"
            (nas_root / "data" / "plugin").mkdir(parents=True)
            install("u10001", nas_root, cat_dir)
            hub_base = nas_root / "data" / "plugin" / "plugin-hub"
            hub_token = (hub_base / "gateway-proxy-token").read_text(encoding="utf-8").strip()

            inst = HubInstaller(catalog_dir=cat_dir, public_key=cat_dir / "repository-public.pem", user_id="u10001", root=nas_root, execute_system=False)
            inst.install("devicemanager")
            dm_base = nas_root / "data" / "plugin" / "xiaomi-device-manager"
            dm_token = (dm_base / "gateway-proxy-token").read_text(encoding="utf-8").strip()
            self.assertNotEqual(dm_token, hub_token)

            access = {"user_id": "u10001", "allowed_users": ["u10001"]}
            with patch("hub.native_entry.UnixConnection") as conn:
                resp = conn.return_value.getresponse.return_value
                resp.status = 200
                resp.getheaders.return_value = [("Content-Type", "application/json")]
                resp.read.return_value = b'{"ok":true}'
                st_ok, _, _ = page_request(
                    {"USER": "u10001", "REQUEST_URI": "/plugin/10001/pluginhub/apps/devicemanager/api/status", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir=hub_base / "state", proxy_token=hub_token,
                )
            self.assertEqual(st_ok, 200)
            self.assertEqual(conn.return_value.request.call_args.args[3]["X-Xiaomi-Proxy-Token"], dm_token)

            dm_h = object.__new__(DeviceManagerRequestHandler)
            dm_h.path = "/plugin/u10001/devicemanager/api/live"
            dm_h.server = SimpleNamespace(user_id="u10001", uid_num="10001", admin_users={"u10001"}, dev=False, trusted_proxy=True, proxy_token=None, cgi_proxy_token=dm_token)
            dm_h.headers = {"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": hub_token}
            self.assertTrue(dm_h._has_conflicting_client_identity())

            (dm_base / "gateway-proxy-token").unlink()
            (dm_base / "native-access.json").unlink()
            st_miss, _, body_miss = page_request(
                {"USER": "u10001", "REQUEST_URI": "/plugin/10001/pluginhub/apps/devicemanager/api/status", "REQUEST_METHOD": "GET"},
                io.BytesIO(), access, state_dir=hub_base / "state", proxy_token=hub_token,
            )
            self.assertEqual(st_miss, 503)
            self.assertEqual(json.loads(body_miss.decode("utf-8"))["errorCode"], "PLUGIN_GATEWAY_TOKEN_MISSING")
            self.assertIn("PLUGIN_GATEWAY_TOKEN_MISSING", (REPO_ROOT / "hub/web/app.js").read_text(encoding="utf-8"))

    def test_vendor_modules_standalone_packaging_and_release_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            signing_key = work / "keys" / "repo.pem"
            adapters_v = work / "adapters_v"
            adapter_copy = adapters_v / "dockerctl"
            shutil.copytree(REPO_ROOT / "adapters" / "dockerctl", adapter_copy)
            spec = json.loads((adapter_copy / "spec.json").read_text(encoding="utf-8"))
            v_cat = work / "vcat"
            v_info = build_catalog(output_dir=v_cat, signing_key=signing_key, create_key=True, adapters_root=adapters_v, plugin_ids=["dockerctl"])
            self.assertTrue(verify_release_catalog(v_cat, repo_root=None)["ok"])
            extract_v = work / "extracted-v"
            with zipfile.ZipFile(v_cat / v_info["catalog"]["packages"][0]["bundle"]) as zf:
                zf.extractall(extract_v)
            help_proc = subprocess.run([sys.executable, str(extract_v / "runtime/server.py"), "--help"], cwd=str(work), capture_output=True, text=True, check=False)
            self.assertEqual(help_proc.returncode, 0, msg=help_proc.stderr)

            # Import the *packaged* logger outside the Hub repository. Without
            # the explicit opt-in it must ignore even a host-shaped decoy.
            simulated = work / "standalone-root"
            logs = simulated / "data/plugin/plugin-hub/logs"
            decoy = logs.parent / "security/log-settings.json"
            decoy.parent.mkdir(parents=True)
            decoy.write_text('{"level":"CRITICAL","maxFileMiB":8}', encoding="utf-8")
            explicit = work / "author-settings.json"
            explicit.write_text('{"level":"DEBUG","maxFileMiB":3}', encoding="utf-8")
            code = (
                "import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
                "from hub.log_utils import configure_service_logger, SafePersistentRotatingHandler; "
                "l=configure_service_logger('dockerctl',root=Path(sys.argv[2])); "
                "h=next(h for h in l.handlers if isinstance(h,SafePersistentRotatingHandler)); "
                "print(l.level,h.max_bytes)"
            )
            env = {**os.environ, "XMHUB_LOG_DIR": str(logs), "XMHUB_LOG_LEVEL": "",
                   "XMHUB_LOG_SETTINGS_FILE": ""}
            args = [sys.executable, "-B", "-c", code, str(extract_v / "runtime/_vendor"), str(simulated)]
            for config, expected in (("", "20 1048576"), (str(explicit), "10 3145728")):
                env["XMHUB_LOG_SETTINGS_FILE"] = config
                proc = subprocess.run(args, cwd=work, env=env, capture_output=True, text=True, check=True)
                self.assertEqual(proc.stdout.strip(), expected)

            # verify_release blocks missing security.py and plugin-hub/ coupling
            (adapters_v / "dockerctl" / "spec.json").write_text(json.dumps({**spec, "vendorModules": ["hub/log_utils.py"]}), encoding="utf-8")
            inc_cat = work / "inc_cat"
            build_catalog(output_dir=inc_cat, signing_key=signing_key, adapters_root=adapters_v, plugin_ids=["dockerctl"])
            with self.assertRaisesRegex(VerificationError, "missing runtime/_vendor/hub/security.py"):
                verify_release_catalog(inc_cat, repo_root=None)

            # build_catalog rejects vendorModules outside hub/ and shared/, and forbids hub/services/
            for bad_vendor in ("scripts/build_catalog.py", "adapters/dockerctl/runtime/server.py", "hub/services/dockerctl_service.py"):
                (adapters_v / "dockerctl" / "spec.json").write_text(
                    json.dumps({**spec, "vendorModules": ["hub/security.py", bad_vendor]}),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(RuntimeError, "Invalid vendorModules entry"):
                    build_catalog(output_dir=work / f"bad-{abs(hash(bad_vendor))}", signing_key=signing_key, adapters_root=adapters_v, plugin_ids=["dockerctl"])

    def test_boot_unit_contracts_and_restore_write_ahead_recovery(self) -> None:
        hub_unit = (REPO_ROOT / "adapters/hub-store/xiaomi-plugin-hub.service").read_text(encoding="utf-8")
        restore_unit = (REPO_ROOT / "adapters/hub-restore/xiaomi-plugin-hub-restore.service").read_text(encoding="utf-8")
        self.assertIn("Environment=PUBLIC_KEY=/data/plugin/plugin-hub/trusted-repository-public.pem", hub_unit)
        for text in (hub_unit, restore_unit):
            self.assertIn("RequiresMountsFor=/data", text)
            self.assertNotIn("Group=www-data", text)
        self.assertIn("ConditionPathExists=/data/plugin/plugin-hub/current", restore_unit)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nas_root = root / "nas"
            catalog = root / "catalog"
            catalog.mkdir()
            (catalog / "catalog.json").write_text("{}", encoding="utf-8")
            (catalog / "repository-public.pem").write_text("dummy", encoding="utf-8")
            install("u10001", nas_root, catalog)

            target_svc = root / "demo.service"
            payload = b"[Unit]\nDescription=Demo\n"
            installer_mod._atomic_write_file_bytes(target_svc, payload, mode=0o644)
            self.assertEqual(target_svc.read_bytes(), payload)

            inst = HubInstaller(catalog_dir=catalog, public_key=catalog / "repository-public.pem", user_id="u10001", root=nas_root, execute_system=True)
            dm_base = nas_root / "data/plugin/xiaomi-device-manager"
            dm_base.mkdir(parents=True, exist_ok=True)
            state_file = inst.state_dir / "devicemanager.json"
            state_file.write_text(
                json.dumps({
                    "managed": True,
                    "userId": "u10001",
                    "manifest": {
                        "schemaVersion": 1, "id": "devicemanager", "name": "Device Manager", "version": "1.0.0",
                        "pluginId": 9001, "port": 18991, "service": "xiaomi-device-manager.service",
                        "nginx": "xiaomi-device-manager.conf", "healthPath": "/api/health", "firstPartySocketBridge": True,
                        "paths": {"releaseRoot": "/data/plugin/xiaomi-device-manager", "uiKey": "devicemanager", "iconName": "devicemanager.icon"},
                        "registry": {"info": {"name": "Device Manager", "version": "1.0.0"}},
                    },
                }),
                encoding="utf-8",
            )

            with (
                patch.object(installer_mod, "atomic_write_json", side_effect=OSError(28, "ENOSPC")),
                patch("hub.installer.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as mock_enospc,
            ):
                res_enospc = inst.restore_managed()
            self.assertFalse(res_enospc["ok"])
            self.assertFalse((dm_base / "gateway-proxy-token").exists())
            self.assertNotIn(
                ["systemctl", "restart", "xiaomi-device-manager.service"],
                [c.args[0] for c in mock_enospc.call_args_list],
            )

            with patch("hub.installer.subprocess.run", return_value=SimpleNamespace(returncode=1, stdout="", stderr="restart failed")):
                res_fail = inst.restore_managed()
            self.assertFalse(res_fail["ok"])
            self.assertTrue((dm_base / "gateway-proxy-token").is_file())

            with patch("hub.installer.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as mock_ok:
                res_ok = inst.restore_managed()
            self.assertTrue(res_ok["ok"])
            self.assertNotIn("pendingBridgeRestart", json.loads(state_file.read_text(encoding="utf-8")))
            self.assertIn(["systemctl", "--no-block", "restart", "xiaomi-device-manager.service"], [c.args[0] for c in mock_ok.call_args_list])

            (inst.state_dir / "bad.json").write_text("{corrupt", encoding="utf-8")
            with patch("hub.installer.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")):
                res_partial = inst.restore_managed()
            self.assertFalse(res_partial["ok"])
            self.assertEqual(res_partial["restored"], ["devicemanager"])

    def test_restore_managed_opt_in_docker0_nat_replay_rfc1918_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nas_root = root / "nas"
            catalog = root / "catalog"
            catalog.mkdir()
            (catalog / "catalog.json").write_text("{}", encoding="utf-8")
            (catalog / "repository-public.pem").write_text("dummy", encoding="utf-8")
            install("u10001", nas_root, catalog)
            inst = HubInstaller(catalog_dir=catalog, public_key=catalog / "repository-public.pem", user_id="u10001", root=nas_root, execute_system=True)

            nat_state = nas_root / "data/plugin/xiaomi-docker-bridge-nat.json"
            nat_state.write_text(json.dumps({"enabled": True, "docker0Cidr": "172.17.0.0/16"}), encoding="utf-8")
            def _nat_runner(cmd, **_kw):
                if cmd[:4] == ["/usr/sbin/iptables", "-t", "nat", "-C"]:
                    return SimpleNamespace(returncode=1, stdout="", stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            with patch("hub.installer.subprocess.run", side_effect=_nat_runner) as mock_nat:
                self.assertTrue(inst.restore_managed()["ok"])
            nat_cmds = [c.args[0] for c in mock_nat.call_args_list]
            self.assertIn(["/usr/sbin/iptables", "-t", "nat", "-A", "POSTROUTING", "-s", "172.17.0.0/16", "!", "-o", "docker0", "-j", "MASQUERADE"], nat_cmds)
            with patch("hub.installer.subprocess.run", return_value=SimpleNamespace(returncode=1, stdout="", stderr="")):
                self.assertFalse(inst._replay_persisted_bridge_nat())

            nat_state.write_text(json.dumps({"enabled": True, "docker0Cidr": "8.8.8.0/24"}), encoding="utf-8")
            with patch("hub.installer.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as mock_pub:
                self.assertTrue(inst.restore_managed()["ok"])
            self.assertFalse(any("/usr/sbin/iptables" in c.args[0][0] for c in mock_pub.call_args_list))

    def test_reinstall_after_withdraw_rebuilds_native_projections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nas_root = root / "nas"
            catalog = root / "catalog"
            (catalog / "icons").mkdir(parents=True)
            package = {"id": "devicemanager", "name": "Device Manager", "icon": "icons/devicemanager.png", "firstPartySocketBridge": True}
            (catalog / "catalog.json").write_text(json.dumps({"packages": [package]}), encoding="utf-8")
            (catalog / "repository-public.pem").write_text("dummy", encoding="utf-8")
            (catalog / "icons" / "devicemanager.png").write_bytes(b"\x89PNG\r\n\x1a\nICON")

            install("u10001", nas_root, catalog)
            hub_base = nas_root / "data/plugin/plugin-hub"
            native = json.loads((hub_base / "native-entry.json").read_text(encoding="utf-8"))
            self.assertEqual([(app["id"], app["plugin"]) for app in native["desktopLaunchers"]], [(11101, "xmhubdevicemanager")])
            self.assertEqual(json.loads((hub_base / "native-projections.json").read_text(encoding="utf-8")), {})
            inst = HubInstaller(
                catalog_dir=catalog,
                public_key=catalog / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            state_file = inst.state_dir / "devicemanager.json"
            state_file.write_text(
                json.dumps({
                    "managed": True,
                    "userId": "u10001",
                    "manifest": {
                        "schemaVersion": 1, "id": "devicemanager", "name": "Device Manager", "version": "1.0.0",
                        "pluginId": 9001, "port": 18991, "service": "xiaomi-device-manager.service",
                        "nginx": "xiaomi-device-manager.conf", "healthPath": "/api/health", "firstPartySocketBridge": True,
                        "paths": {"releaseRoot": "/data/plugin/xiaomi-device-manager", "uiKey": "devicemanager", "iconName": "devicemanager.icon"},
                        "registry": {"info": {"name": "Device Manager", "version": "1.0.0"}},
                    },
                }),
                encoding="utf-8",
            )
            inst.set_native_projection("devicemanager", enabled=True)
            proj_path = nas_root / "data/plugin/plugin-hub/native-projections.json"
            icon_path = nas_root / "data/plugin/www/icon/devicemanager.icon"
            self.assertIn("xmhubdevicemanager", json.loads(proj_path.read_text(encoding="utf-8")))
            self.assertTrue(icon_path.is_file())

            withdraw(nas_root)
            self.assertFalse(proj_path.exists())
            self.assertTrue(json.loads(state_file.read_text(encoding="utf-8"))["nativeProjected"])

            # After Hub withdraw removes native-access.json, boot restore must not write managed plugins back to .list.
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            official_entry = {"status": "running", "info": {"plugin": "baidupan", "id": 1, "port": "9000"}}
            reg_path.write_text(json.dumps({"baidupan": official_entry}), encoding="utf-8")
            self.assertFalse(inst.community_only)
            res_restore = inst.restore_managed()
            self.assertTrue(res_restore["ok"])
            self.assertIn("devicemanager", res_restore["restored"])
            self.assertEqual(set(json.loads(reg_path.read_text(encoding="utf-8"))), {"baidupan"})

            reg_path.write_text(
                json.dumps({
                    "baidupan": official_entry,
                    "devicemanager": {"status": "running", "info": {"plugin": "devicemanager", "id": 9001, "port": "18991"}},
                }),
                encoding="utf-8",
            )
            self.assertTrue(inst.restore_managed()["ok"])
            self.assertEqual(set(json.loads(reg_path.read_text(encoding="utf-8"))), {"baidupan"})

            icon_path.unlink()

            install("u10001", nas_root, catalog)
            rebuilt = json.loads(proj_path.read_text(encoding="utf-8"))
            self.assertIn("xmhubdevicemanager", rebuilt)
            self.assertEqual(rebuilt["xmhubdevicemanager"]["icon"], "/icon/devicemanager.icon?v=1.0.0")
            self.assertEqual(icon_path.read_bytes(), b"\x89PNG\r\n\x1a\nICON")

            orig_is_symlink = Path.is_symlink
            with patch.object(
                Path,
                "is_symlink",
                autospec=True,
                side_effect=lambda s: True if s == inst.state_dir else orig_is_symlink(s),
            ):
                with self.assertRaisesRegex(RuntimeError, "Refusing symlink Hub state directory"):
                    install("u10001", nas_root, catalog)

    def test_cli_rejects_non_withdraw_invocation_even_with_trust_anchor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nas_root = root / "nas"
            nas_root.mkdir()
            catalog = root / "catalog"
            catalog.mkdir()
            (catalog / "catalog.json").write_text("{}", encoding="utf-8")
            (catalog / "repository-public.pem").write_text("dummy", encoding="utf-8")

            svc_path = nas_root / "etc/systemd/system/xiaomi-plugin-hub.service"
            entry_path = nas_root / "data/plugin/plugin-hub/native-entry.json"
            cli_cases = [
                ["hub.native_entry", "--root", str(nas_root)],
                ["hub.native_entry", "--user-id", "u10001", "--catalog", str(catalog), "--root", str(nas_root)],
            ]

            for cli_argv in cli_cases:
                with self.assertRaises(SystemExit) as cm_missing:
                    with patch.object(sys, "argv", cli_argv), patch("sys.stderr", io.StringIO()):
                        native_entry_main()
                self.assertEqual(cm_missing.exception.code, 2)
                self.assertFalse(svc_path.exists())
                self.assertFalse(entry_path.exists())

            anchor = nas_root / "data/plugin/plugin-hub/trusted-repository-public.pem"
            anchor.parent.mkdir(parents=True, exist_ok=True)
            anchor.write_text("PINNED-PEM", encoding="utf-8")
            installed_catalog_json = nas_root / "data/plugin/plugin-hub/catalog/catalog.json"
            installed_catalog_json.parent.mkdir(parents=True, exist_ok=True)
            installed_catalog_json.write_text('{"installed": true}', encoding="utf-8")

            for cli_argv in cli_cases:
                with self.assertRaises(SystemExit) as cm_pinned:
                    with patch.object(sys, "argv", cli_argv), patch("sys.stderr", io.StringIO()):
                        native_entry_main()
                self.assertEqual(cm_pinned.exception.code, 2)
                self.assertFalse(svc_path.exists())
                self.assertFalse(entry_path.exists())
                self.assertEqual(installed_catalog_json.read_text(encoding="utf-8"), '{"installed": true}')

    def test_load_bridged_app_runtime_rejects_invalid_app_id(self) -> None:
        from hub.native_entry import _load_bridged_app_runtime, _resolve_plugin_proxy_token_file

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "data/plugin/plugin-hub/state"
            state_dir.mkdir(parents=True)
            for bad_id in ("../secret", "bad/id", "BAD_ID"):
                manifest, token, err = _load_bridged_app_runtime(bad_id, "u10001", state_dir, {})
                self.assertIsNone(manifest)
                self.assertIsNone(token)
                self.assertEqual(err, (404, [], b"Plugin is not installed"))
            self.assertIsNone(_resolve_plugin_proxy_token_file(state_dir, "/etc/passwd"))
            self.assertEqual(
                _resolve_plugin_proxy_token_file(state_dir, "/data/plugin/nvr"),
                Path(tmp) / "data" / "plugin" / "nvr" / "gateway-proxy-token",
            )

    def test_withdraw_preserves_pool_hotplug_when_plugins_remain_and_repair_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            catalog = Path(tmp) / "catalog"
            catalog.mkdir()
            (catalog / "catalog.json").write_text("{}", encoding="utf-8")
            (catalog / "repository-public.pem").write_text("PUB", encoding="utf-8")

            install("u10001", root, catalog)
            hotplug_path = root / "etc/syshotplug/pool/50.xiaomi-plugin-hub"
            self.assertTrue(hotplug_path.is_file())

            state_dir = root / "data/plugin/plugin-hub/state"
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "demo.json").write_text('{"managed": true}', encoding="utf-8")

            withdraw(root)
            self.assertTrue(hotplug_path.is_file())
            self.assertTrue((root / "etc/cron.d/xiaomi-plugin-hub-restore").is_file())

            # Repair against an older runtime missing adapters/hub-restore/50.xiaomi-plugin-hub still restores it.
            old_runtime = root / "data/plugin/plugin-hub/current"
            (old_runtime / "adapters/hub-restore/50.xiaomi-plugin-hub").unlink()
            hotplug_path.unlink()
            install("u10001", root, catalog, source_root=old_runtime)
            self.assertTrue(hotplug_path.is_file())
            self.assertNotIn(b"\r\n", hotplug_path.read_bytes())

    def test_page_request_injects_favicon_fallback_and_sdk_serves_svg_mime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner, pid, token = "u10001", "ext-note", "a" * 32
            state_dir = root / "data/plugin/plugin-hub/state"
            state_dir.mkdir(parents=True)
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "icon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")
            (ui_dir / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            manifest = {"id": pid, "pluginId": 20489, "entry": {"type": "unix-http"}}
            (state_dir / f"{pid}.json").write_text(
                json.dumps({"managed": True, "userId": owner, "manifest": manifest}),
                encoding="utf-8",
            )
            plugin_root = root / "data/plugin" / pid
            plugin_root.mkdir(parents=True)
            (plugin_root / "gateway-proxy-token").write_text(token, encoding="utf-8")
            access = {"user_id": owner, "allowed_users": [owner]}

            with patch("hub.native_entry.UnixConnection") as conn:
                resp = conn.return_value.getresponse.return_value
                resp.status = 200
                resp.getheaders.return_value = [("Content-Type", "text/html; charset=utf-8")]
                resp.read.return_value = b"<!doctype html><html><head><title>Ext</title></head><body>ok</body></html>"

                st_native, _, body_native = page_request(
                    {"USER": owner, "REQUEST_URI": f"/plugin/10001/pluginhub/apps/{pid}/index.html", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir=state_dir, nas_root=root, proxy_token="b" * 32,
                )
                self.assertEqual(st_native, 200)
                self.assertIn(
                    f'<link rel="icon" type="image/png" href="/plugin/10001/pluginhub/catalog/installed-icons/{pid}.png" />'.encode("utf-8"),
                    body_native,
                )

                st_lan, _, body_lan = page_request(
                    {"USER": owner, "REQUEST_URI": f"/plugin/10001/pluginhub/apps/{pid}/index.html", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir=state_dir, nas_root=root, proxy_token="b" * 32, lan_market_prefix="",
                )
                self.assertEqual(st_lan, 200)
                self.assertIn(
                    f'<link rel="icon" type="image/png" href="/catalog/installed-icons/{pid}.png" />'.encode("utf-8"),
                    body_lan,
                )

                resp.read.return_value = b'<!doctype html><html><head><link rel="icon" type="image/svg+xml" href="./icon.svg" /></head><body>ok</body></html>'
                st_keep, _, body_keep = page_request(
                    {"USER": owner, "REQUEST_URI": f"/plugin/10001/pluginhub/apps/{pid}/index.html", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir=state_dir, nas_root=root, proxy_token="b" * 32, lan_market_prefix="",
                )
                self.assertEqual(st_keep, 200)
                self.assertEqual(body_keep.count(b'rel="icon"'), 1)
                self.assertNotIn(b"/catalog/installed-icons/", body_keep)

                resp.read.return_value = b'<!doctype html><html><head><LINK REL="SHORTCUT ICON" href="./fav.ico"></head><body>ok</body></html>'
                st_shortcut, _, body_shortcut = page_request(
                    {"USER": owner, "REQUEST_URI": f"/plugin/10001/pluginhub/apps/{pid}/index.html", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir=state_dir, nas_root=root, proxy_token="b" * 32, lan_market_prefix="",
                )
                self.assertEqual(st_shortcut, 200)
                self.assertNotIn(b"/catalog/installed-icons/", body_shortcut)

                resp.read.return_value = (
                    b'<!doctype html><html><head><link rel="apple-touch-icon" href="./touch.png">'
                    b'<!-- </header> --></head><body>ok</body></html>'
                )
                st_apple, _, body_apple = page_request(
                    {"USER": owner, "REQUEST_URI": f"/plugin/10001/pluginhub/apps/{pid}/index.html", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir=state_dir, nas_root=root, proxy_token="b" * 32, lan_market_prefix="",
                )
                self.assertEqual(st_apple, 200)
                self.assertIn(
                    f'<link rel="icon" type="image/png" href="/catalog/installed-icons/{pid}.png" />\n</head>'.encode("utf-8"),
                    body_apple,
                )

                resp.read.return_value = b'<html><head><link rel="' + b' icon ' * 4000 + b'></head></html>'
                st_redos, _, body_redos = page_request(
                    {"USER": owner, "REQUEST_URI": f"/plugin/10001/pluginhub/apps/{pid}/index.html", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir=state_dir, nas_root=root, proxy_token="b" * 32, lan_market_prefix="",
                )
                self.assertEqual(st_redos, 200)
                self.assertIn(
                    f'<link rel="icon" type="image/png" href="/catalog/installed-icons/{pid}.png" />\n</head>'.encode("utf-8"),
                    body_redos,
                )

            wsgi_app = plugin_application(pid, owner, token, ui_dir, None)
            captured_headers: list[tuple[str, str]] = []
            def start_resp(_status: str, hdrs: list[tuple[str, str]], _exc: object = None) -> None:
                captured_headers[:] = hdrs

            svg_env = {
                "PATH_INFO": f"/plugin/{owner}/{pid}/icon.svg",
                "REQUEST_METHOD": "GET",
                "HTTP_X_XIAOMI_AUTHENTICATED_USER": owner,
                "HTTP_X_XIAOMI_PROXY_TOKEN": token,
            }
            svg_wrap = wsgi_app(svg_env, start_resp)
            list(svg_wrap)
            svg_wrap.close()
            self.assertEqual(dict(captured_headers)["Content-Type"], "image/svg+xml")

            png_env = {**svg_env, "PATH_INFO": f"/plugin/{owner}/{pid}/icon.png"}
            png_wrap = wsgi_app(png_env, start_resp)
            list(png_wrap)
            png_wrap.close()
            self.assertEqual(dict(captured_headers)["Content-Type"], "image/png")


if __name__ == "__main__":
    unittest.main()
