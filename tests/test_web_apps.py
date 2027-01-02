"""Offline unit & real-loopback integration tests for custom Docker/local Web app cards."""

from __future__ import annotations

import base64
import gzip
import hashlib
import http.client
import http.server
import json
import os
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import cli as hub_cli
from hub.diagnostics import collect_diagnostics
from hub.installer import HubError, HubInstaller
from hub.manifest import validate_manifest
from hub.native_entry import install as install_native_entry
from hub.native_entry import page_request, render_nginx, withdraw as withdraw_native_entry
from hub.server import HubWebServer
from hub.signing import ensure_signing_key, find_openssl, pack_deterministic_zip, sha256_digest, sign_detached
from hub.web_apps import (
    MAX_WEB_APPS,
    WEB_APP_COOKIE_PREFIX,
    WEB_APP_COOKIE_TTL_SEC,
    WebAppStore,
    discover_docker_candidates,
    generate_default_icon_png,
    load_web_apps_document,
    probe_loopback_target,
    validate_png_bytes,
)
from hub.webapp_proxy import MAX_REWRITE_HTML_BYTES, WebAppProxyServer
from tests._helpers import REPO_ROOT, UnixHTTPConnection, UnixHTTPHandler, build_sample_catalog, json_request, start_test_server

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


from tests.helpers.web_apps_fixtures import (
    _MockTargetHandler,
    _build_external_unix_http_mihub,
    _create_self_signed_cert,
    _parse_raw_http_head,
    _raw_http_exchange,
)


class WebAppStoreAndProjectionTest(unittest.TestCase):
    def test_edit_preserves_document_with_a_damaged_card(self) -> None:
        from hub import web_apps as web_mod
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = WebAppStore(hub_root=root / "hub", nas_root=root, user_id="u10001")
            card = store.create_app({"name": "A", "target": {"scheme": "http", "port": 19999, "entryPath": "/"},
                                     "openMode": "proxy_direct", "pinned": False})
            path = store.hub_root / web_mod.WEB_APPS_FILENAME
            doc = json.loads(path.read_bytes())
            doc["apps"].append({"name": "unreadable card"})
            original = json.dumps(doc).encode()
            path.write_bytes(original)
            self.assertEqual(len(load_web_apps_document(store.hub_root)["apps"]), 1)
            with self.assertRaises(web_mod.WebAppError) as err:
                store.delete_app(card["key"])
            self.assertEqual(err.exception.code, "WEB_APPS_CORRUPTED")
            self.assertEqual(path.read_bytes(), original)

    def test_web_app_icon_commit_failure_restores_old_icon(self) -> None:
        from hub import web_apps as web_mod
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            store=WebAppStore(hub_root=root/"hub",nas_root=root,user_id="u10001")
            card=store.create_app({"name":"Original","target":{"scheme":"http","port":19509,"entryPath":"/"},"openMode":"proxy_direct","pinned":True})
            doc=web_mod.load_web_apps_document(store.hub_root)
            icon=store.icons_dir/f"{card['key']}.png"
            old=icon.read_bytes()
            with patch("hub.web_apps.atomic_write_json", side_effect=OSError("synthetic disk error")):
                with self.assertRaises(OSError):
                    store._persist_document_with_projection_sync(doc,doc,sync_card=card,icon_bytes=b"new fixture bytes")
            self.assertEqual(icon.read_bytes(),old)
            self.assertEqual(web_mod.load_web_apps_document(store.hub_root),doc)

    def test_crud_id_allocation_reserved_ports_png_and_restore_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            priv_key = work / "cat-key.pem"
            cat_dir, pub_key, _fp = build_sample_catalog(
                work / "cat", plugin_id="samplepkg", numeric_id=20001, port=19500, signing_key=priv_key
            )
            nas_root = work / "nas"
            inst = HubInstaller(cat_dir, pub_key, user_id="u10001", root=nas_root, execute_system=False)
            inst.install("samplepkg")

            # Official registry occupies 12002 to verify ID allocator skips existing registry IDs too.
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps({"officialthing": {"status": "running", "info": {"plugin": "officialthing", "id": 12002, "port": "9001"}}}),
                encoding="utf-8",
            )

            store = WebAppStore(
                hub_root=inst.hub_root,
                nas_root=nas_root,
                user_id="u10001",
                cookie_secret=b"test-secret-key-32-bytes-minimum!!",
                state_dir=inst.state_dir,
                registry_path=reg_path,
                extra_reserved_ports={18443},
                sync_projections_cb=inst.sync_native_projections,
            )

            # Reject SSRF non-loopback host, Hub ports, and installed plugin port.
            with self.assertRaises(HubError) as bad_host:
                store.create_app({
                    "name": "BadHost",
                    "target": {"host": "192.168.1.50", "scheme": "http", "port": 9443, "entryPath": "/"},
                    "openMode": "proxy_direct",
                })
            self.assertEqual(bad_host.exception.code, "SSRF_HOST_FORBIDDEN")

            for r_port in (18119, 18443, 19500):
                with self.assertRaises(HubError) as res_err:
                    store.create_app({
                        "name": "BadPort",
                        "target": {"scheme": "http", "port": r_port, "entryPath": "/"},
                        "openMode": "proxy_direct",
                    })
                self.assertEqual(res_err.exception.code, "RESERVED_PORT")

            # Reject bad PNG upload.
            with self.assertRaises(HubError) as bad_png:
                store.create_app({
                    "name": "BadPng",
                    "target": {"scheme": "http", "port": 8096, "entryPath": "/"},
                    "openMode": "proxy_direct",
                    "iconPngBase64": base64.b64encode(b"not-a-png").decode("ascii"),
                })
            self.assertEqual(bad_png.exception.code, "INVALID_ICON_PNG")

            # Default PNG generator produces valid 256x256 PNG.
            default_png = generate_default_icon_png("Portainer", key="xmhubweb12001")
            self.assertEqual(validate_png_bytes(default_png), (256, 256))

            c1 = store.create_app({
                "name": "Portainer",
                "summary": "Docker UI",
                "target": {"scheme": "https", "port": 9443, "entryPath": "/", "tlsInsecure": True},
                "openMode": "proxy_direct",
                "pinned": True,
            })
            self.assertEqual(c1["id"], 12001)
            self.assertEqual(c1["key"], "xmhubweb12001")
            c2 = store.create_app({
                "name": "Homebridge",
                "target": {"scheme": "http", "port": 8581, "entryPath": "/"},
                "openMode": "proxy_rewrite_base",
                "sendForwardedPrefix": True,
                "pinned": False,
            })
            # Skips 12002 occupied in u10001.list!
            self.assertEqual(c2["id"], 12003)
            self.assertEqual(c2["key"], "xmhubweb12003")

            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(store.db_path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE((store.icons_dir / "xmhubweb12001.png").stat().st_mode), 0o644)

            # Duplicate (scheme, port, entryPath) rejected.
            with self.assertRaises(HubError) as dup_err:
                store.create_app({
                    "name": "Portainer Dup",
                    "target": {"scheme": "https", "port": 9443, "entryPath": "/"},
                    "openMode": "proxy_direct",
                })
            self.assertEqual(dup_err.exception.code, "WEB_APP_TARGET_CONFLICT")

            # Native projection includes pinned xmhubweb12001 only, while desktopLaunchers includes both!
            proj_doc = json.loads(inst.native_projections_file.read_text(encoding="utf-8"))
            self.assertIn("xmhubweb12001", proj_doc)
            self.assertNotIn("xmhubweb12003", proj_doc)
            launchers = {item["plugin"]: item for item in proj_doc.get("desktopLaunchers", [])}
            self.assertIn("xmhubweb12001", launchers)
            self.assertIn("xmhubweb12003", launchers)
            self.assertEqual(launchers["xmhubweb12001"]["icon"], "webapp-icons/xmhubweb12001.png")

            # External unix-http .mihub package cannot claim 12001..12999 or active card ID.
            ext_zip, ext_sig = _build_external_unix_http_mihub(
                work, plugin_id="extbad", numeric_id=12050, port=19600, signing_key=priv_key, pub_key=pub_key
            )
            with self.assertRaises(HubError) as ext_err:
                inst.install_artifact(ext_zip, ext_sig, package_id="extbad", developer_mode=True)
            self.assertEqual(ext_err.exception.code, "PLUGIN_RESOURCE_CONFLICT")

            # Icon self-healing during restore_managed()
            www_icon = nas_root / "data/plugin/www/icon/xmhubweb12001.icon"
            self.assertTrue(www_icon.is_file())
            www_icon.unlink()
            inst.restore_managed()
            self.assertTrue(www_icon.is_file())

            # Withdraw clears www/icon/xmhubweb*.icon while keeping web-apps.json & webapp-icons/; install recovers!
            withdraw_native_entry(nas_root)
            self.assertFalse(www_icon.exists())
            self.assertFalse(inst.native_projections_file.exists())
            self.assertTrue(store.db_path.is_file())
            self.assertTrue((store.icons_dir / "xmhubweb12001.png").is_file())

            install_native_entry("u10001", nas_root, cat_dir)
            self.assertTrue(www_icon.is_file())
            recovered_proj = json.loads(inst.native_projections_file.read_text(encoding="utf-8"))
            self.assertIn("xmhubweb12001", recovered_proj)

            # Update rotates epoch and delete cleans icon files.
            old_epoch = c1["epoch"]
            u1 = store.update_app("xmhubweb12001", {"name": "Portainer CE", "resetIcon": True})
            self.assertNotEqual(u1["epoch"], old_epoch)
            self.assertEqual(u1["iconVersion"], 2)

            store.delete_app("xmhubweb12003")
            self.assertFalse((store.icons_dir / "xmhubweb12003.png").exists())
            self.assertEqual(len(store.list_apps()), 1)

    def test_max_64_cards_limit_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nas_root = Path(tmp) / "nas"
            hub_root = nas_root / "data/plugin/plugin-hub"
            store = WebAppStore(hub_root=hub_root, nas_root=nas_root, user_id="u10001")
            for idx in range(MAX_WEB_APPS):
                card = store.create_app({
                    "name": f"App {idx}",
                    "target": {"scheme": "http", "port": 20000 + idx, "entryPath": "/"},
                    "openMode": "redirect",
                    "pinned": False,
                })
                self.assertEqual(card["id"], 12001 + idx)
            with self.assertRaises(HubError) as cap_err:
                store.create_app({
                    "name": "App 65",
                    "target": {"scheme": "http", "port": 21000, "entryPath": "/"},
                    "openMode": "redirect",
                })
            self.assertEqual(cap_err.exception.code, "WEB_APP_LIMIT_REACHED")


class DockerDiscoveryAndProbeTest(unittest.TestCase):
    def test_docker_discovery_filters_and_extracts_bridge_compose_host(self) -> None:
        fake_containers = [
            {
                "Id": "111111111111",
                "Names": ["/miot_central"],
                "Image": "mi/miot:latest",
                "State": "running",
                "Status": "Up",
                "Labels": {},
                "Ports": [{"Type": "tcp", "PublicPort": 5000}],
            },
            {
                "Id": "222222222222",
                "Names": ["/xiaomi-hub-qbittorrent"],
                "Image": "linuxserver/qbittorrent",
                "State": "running",
                "Status": "Up",
                "Labels": {"com.xiaomi-nas-plugin-hub.managed": "true"},
                "Ports": [{"Type": "tcp", "PublicPort": 18080}],
            },
            {
                "Id": "333333333333",
                "Names": ["/legacy-managed"],
                "Image": "example/app",
                "State": "running",
                "Status": "Up",
                "Labels": {"io.xiaomi.pluginhub.managed": "true"},
                "Ports": [{"Type": "tcp", "PublicPort": 18081}],
            },
            {
                "Id": "444444444444",
                "Names": ["/portainer"],
                "Image": "portainer/portainer-ce:latest",
                "State": "running",
                "Status": "Up 3 days",
                "Labels": {"com.docker.compose.project": "infra", "com.docker.compose.service": "portainer"},
                "HostConfig": {"NetworkMode": "bridge"},
                "Ports": [
                    {"Type": "tcp", "PublicPort": 9443, "PrivatePort": 9443},
                    {"Type": "tcp", "PublicPort": 18119, "PrivatePort": 8000},  # reserved port must be skipped
                ],
            },
            {
                "Id": "555555555555",
                "Names": ["/homeassistant"],
                "Image": "ghcr.io/home-assistant/home-assistant:stable",
                "State": "running",
                "Status": "Up 2 hours",
                "Labels": {},
                "HostConfig": {"NetworkMode": "host"},
                "NetworkSettings": {"Networks": {"host": {}}},
                "Ports": [],
            },
        ]

        def fake_docker_get(api_path: str):
            if api_path.startswith("/v1.41/containers/json"):
                return fake_containers
            if api_path == "/v1.41/containers/555555555555/json":
                return {"Config": {"ExposedPorts": {"8123/tcp": {}, "5353/udp": {}}}}
            raise AssertionError(f"Unexpected Docker API call: {api_path}")

        res = discover_docker_candidates(docker_get=fake_docker_get)
        self.assertTrue(res["available"])
        names = [c["name"] for c in res["candidates"]]
        self.assertEqual(names, ["homeassistant", "portainer"])
        portainer = next(c for c in res["candidates"] if c["name"] == "portainer")
        self.assertEqual(portainer["ports"], [9443])
        self.assertEqual(portainer["suggestedScheme"], "https")
        self.assertTrue(portainer["suggestedTlsInsecure"])
        self.assertEqual(portainer["composeProject"], "infra")
        ha = next(c for c in res["candidates"] if c["name"] == "homeassistant")
        self.assertEqual(ha["networkMode"], "host")
        self.assertEqual(ha["ports"], [8123])
        self.assertEqual(ha["suggestedOpenMode"], "redirect")

    def test_loopback_probe_heuristics_favicon_https_and_external_redirect(self) -> None:
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockTargetHandler)
        start_test_server(srv)
        try:
            port = srv.server_port
            base_probe = probe_loopback_target(scheme="http", port=port, entry_path="/html-base")
            self.assertTrue(base_probe["reachable"])
            self.assertEqual(base_probe["recommendedMode"], "proxy_rewrite_base")
            self.assertEqual(base_probe["title"], "Bridge UI")
            self.assertIsNotNone(base_probe["favicon"])
            self.assertEqual(base_probe["favicon"]["mimeType"], "image/png")

            spa_probe = probe_loopback_target(scheme="http", port=port, entry_path="/html-root-assets")
            self.assertTrue(spa_probe["reachable"])
            self.assertEqual(spa_probe["recommendedMode"], "redirect")

            # Unsafe SVG favicon containing <script> is rejected while /favicon.png fallback still succeeds.
            bad_svg_probe = probe_loopback_target(scheme="http", port=port, entry_path="/html-bad-svg")
            self.assertTrue(bad_svg_probe["reachable"])
            self.assertEqual(bad_svg_probe["favicon"]["mimeType"], "image/png")

            ext_probe = probe_loopback_target(scheme="http", port=port, entry_path="/redirect-external")
            self.assertTrue(ext_probe["redirectBlocked"])
            self.assertEqual(ext_probe["recommendedMode"], "redirect")
        finally:
            srv.shutdown()
            srv.server_close()

        with tempfile.TemporaryDirectory() as tmp:
            cert, key = _create_self_signed_cert(Path(tmp))
            tls_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockTargetHandler)
            sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            sctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
            tls_srv.socket = sctx.wrap_socket(tls_srv.socket, server_side=True)
            start_test_server(tls_srv)
            try:
                strict_fail = probe_loopback_target(scheme="https", port=tls_srv.server_port, entry_path="/html-base", tls_insecure=False)
                self.assertFalse(strict_fail["reachable"])
                self.assertEqual(strict_fail["errorCode"], "TLS_VERIFY_FAILED")

                insecure_ok = probe_loopback_target(scheme="https", port=tls_srv.server_port, entry_path="/html-base", tls_insecure=True)
                self.assertTrue(insecure_ok["reachable"])
                self.assertEqual(insecure_ok["recommendedMode"], "proxy_rewrite_base")
            finally:
                tls_srv.shutdown()
                tls_srv.server_close()


if __name__ == "__main__":
    unittest.main()
