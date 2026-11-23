from __future__ import annotations

import http.client
import json
import os
import socket
import ssl
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path

from hub.installer import HubInstaller
from hub.security import SecurityBoundaryError
from hub.server import (
    DEFAULT_LAN_TLS_HOST,
    DEFAULT_LAN_TLS_PORT,
    HubWebServer,
    create_lan_ssl_context,
    ensure_lan_tls_certificate,
)
from scripts.build_catalog import build_catalog
from tests.test_motrix_adapter import _create_fake_minas_checkout

REPO_ROOT = Path(__file__).resolve().parents[1]


class HubLanTlsListenerTest(unittest.TestCase):
    def test_auto_generates_persistent_ecdsa_cert_and_preserves_custom_cert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tls_dir = Path(tmp) / "tls"
            cert_path = tls_dir / "lan-cert.pem"
            key_path = tls_dir / "lan-key.pem"

            c1, k1 = ensure_lan_tls_certificate(cert_path, key_path, extra_sans=["IP:192.168.50.10", "DNS:nas.lan"])
            self.assertEqual(c1, cert_path)
            self.assertEqual(k1, key_path)
            self.assertTrue(cert_path.is_file())
            self.assertTrue(key_path.is_file())
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)
            first_cert_bytes = cert_path.read_bytes()
            first_key_bytes = key_path.read_bytes()

            # Second call must reuse existing cert/key without overwriting (preserving custom certs)
            ensure_lan_tls_certificate(cert_path, key_path)
            self.assertEqual(cert_path.read_bytes(), first_cert_bytes)
            self.assertEqual(key_path.read_bytes(), first_key_bytes)

            # Partial state (missing key) must fail closed rather than clobbering user cert
            key_path.unlink()
            with self.assertRaises(RuntimeError):
                ensure_lan_tls_certificate(cert_path, key_path)

            # Symlink cert must be rejected
            if os.name == "posix":
                other = Path(tmp) / "other.pem"
                other.write_bytes(first_cert_bytes)
                sym_cert = tls_dir / "sym-cert.pem"
                sym_cert.symlink_to(other)
                with self.assertRaises(SecurityBoundaryError):
                    ensure_lan_tls_certificate(sym_cert, tls_dir / "sym-key.pem")

    def test_https_lan_listener_enforces_login_shares_security_state_and_keeps_health_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            catalog_dir = work / "catalog"
            signing_key = work / "keys" / "signing.pem"
            build_catalog(
                minas_dir=minas,
                output_dir=catalog_dir,
                signing_key=signing_key,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = work / "nas"
            (nas_root / "data" / "plugin" / "plugin-hub").mkdir(parents=True, exist_ok=True)
            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=catalog_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            secret = "test-admin-secret-for-lan-https-12345"
            cert_path = work / "tls" / "lan-cert.pem"
            key_path = work / "tls" / "lan-key.pem"
            ensure_lan_tls_certificate(cert_path, key_path)
            ssl_ctx = create_lan_ssl_context(cert_path, key_path)

            primary_srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=installer,
                admin_secret=secret,
                dev=False,
                trusted_proxy=True,
                proxy_token="proxy-tok-1234567890",
            )
            lan_tls_srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=installer,
                admin_secret=secret,
                dev=False,
                trusted_proxy=False,
                health_only=False,
                ssl_context=ssl_ctx,
                shared_security_from=primary_srv,
            )
            health_srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=installer,
                admin_secret=secret,
                dev=False,
                trusted_proxy=False,
                health_only=True,
            )
            lan_thread = threading.Thread(target=lan_tls_srv.serve_forever, daemon=True)
            health_thread = threading.Thread(target=health_srv.serve_forever, daemon=True)
            lan_thread.start()
            health_thread.start()
            try:
                lan_port = lan_tls_srv.server_address[1]
                health_port = health_srv.server_address[1]

                # Plaintext garbage connection to HTTPS port must fail cleanly without stalling server
                with socket.create_connection(("127.0.0.1", lan_port), timeout=2.0) as raw_sock:
                    raw_sock.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
                    raw_sock.settimeout(1.0)
                    try:
                        raw_sock.recv(64)
                    except OSError:
                        pass

                client_ctx = ssl.create_default_context(cafile=str(cert_path))
                client_ctx.check_hostname = False
                conn = http.client.HTTPSConnection("127.0.0.1", lan_port, context=client_ctx, timeout=5)
                try:
                    # Unauthenticated catalog returns 401
                    conn.request("GET", "/api/catalog", headers={"Host": f"127.0.0.1:{lan_port}"})
                    r_unauth = conn.getresponse()
                    r_unauth.read()
                    self.assertEqual(r_unauth.status, 401)

                    # Login over HTTPS issues Secure HttpOnly cookie
                    body = json.dumps({"userId": "u10001", "token": secret}).encode("utf-8")
                    conn.request(
                        "POST",
                        "/api/auth/login",
                        body=body,
                        headers={
                            "Host": f"127.0.0.1:{lan_port}",
                            "Origin": f"https://127.0.0.1:{lan_port}",
                            "Sec-Fetch-Site": "same-origin",
                            "Content-Type": "application/json",
                        },
                    )
                    r_login = conn.getresponse()
                    login_payload = json.loads(r_login.read().decode("utf-8"))
                    set_cookie = r_login.getheader("Set-Cookie") or ""
                    self.assertEqual(r_login.status, 200)
                    self.assertTrue(login_payload.get("ok"))
                    self.assertIn("Secure", set_cookie)
                    self.assertIn("HttpOnly", set_cookie)
                    session_token = login_payload["sessionToken"]

                    # Authenticated catalog succeeds over HTTPS
                    conn.request(
                        "GET",
                        "/api/catalog",
                        headers={
                            "Host": f"127.0.0.1:{lan_port}",
                            "X-Hub-Session": session_token,
                        },
                    )
                    r_cat = conn.getresponse()
                    cat_payload = json.loads(r_cat.read().decode("utf-8"))
                    self.assertEqual(r_cat.status, 200)
                    self.assertTrue(cat_payload.get("ok"))

                    # Shared security state: revoking on primary_srv immediately invalidates LAN HTTPS session
                    self.assertIs(lan_tls_srv.lan_auth, primary_srv.lan_auth)
                    self.assertIs(lan_tls_srv.revocation_store, primary_srv.revocation_store)
                    primary_srv.revocation_store.revoke(session_token, int(time.time()) + 3600)
                    conn.request(
                        "GET",
                        "/api/catalog",
                        headers={
                            "Host": f"127.0.0.1:{lan_port}",
                            "X-Hub-Session": session_token,
                        },
                    )
                    r_revoked = conn.getresponse()
                    r_revoked.read()
                    self.assertEqual(r_revoked.status, 401)
                finally:
                    conn.close()

                # Health port remains strictly health_only=True
                hconn = http.client.HTTPConnection("127.0.0.1", health_port, timeout=5)
                try:
                    hconn.request("GET", "/healthz")
                    rh = hconn.getresponse()
                    rh.read()
                    self.assertEqual(rh.status, 200)
                    hconn.request("GET", "/api/catalog")
                    rc = hconn.getresponse()
                    err = json.loads(rc.read().decode("utf-8"))
                    self.assertEqual(rc.status, 403)
                    self.assertEqual(err.get("errorCode"), "HEALTH_PORT_ISOLATED")
                finally:
                    hconn.close()
            finally:
                lan_tls_srv.shutdown()
                health_srv.shutdown()
                lan_thread.join(timeout=2.0)
                health_thread.join(timeout=2.0)
                lan_tls_srv.server_close()
                health_srv.server_close()
                primary_srv.server_close()

    def test_hub_store_service_declares_default_lan_https_listener(self) -> None:
        unit_text = (REPO_ROOT / "adapters" / "hub-store" / "xiaomi-plugin-hub.service").read_text(encoding="utf-8")
        self.assertEqual(DEFAULT_LAN_TLS_HOST, "0.0.0.0")
        self.assertEqual(DEFAULT_LAN_TLS_PORT, 18443)
        self.assertIn("Environment=LAN_TLS_HOST=0.0.0.0", unit_text)
        self.assertIn("Environment=LAN_TLS_PORT=18443", unit_text)
        self.assertIn("Environment=LAN_TLS_CERT=/data/plugin/plugin-hub/tls/lan-cert.pem", unit_text)
        self.assertIn("Environment=LAN_TLS_KEY=/data/plugin/plugin-hub/tls/lan-key.pem", unit_text)


if __name__ == "__main__":
    unittest.main()
