"""Comprehensive unit and live TLS E2E tests for the Windows PC Backup companion."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import http.client
import io
import json
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from companion.pcbackup.cache_db import CacheDB
from companion.pcbackup.cli import main as companion_cli_main
from companion.pcbackup.config import PairingBundleError, parse_pairing_bundle
from companion.pcbackup.engine import CompanionController
from companion.pcbackup.paths import LocalPathSecurityError
from companion.pcbackup.scanner import scan_authorized_directory
from companion.pcbackup.secrets_store import SecretsStore
from companion.pcbackup.single_instance import SingleInstanceGuard
from companion.pcbackup.tls_client import (
    NasApiError,
    PinnedNasClient,
    RedirectDisallowedError,
    TlsPinMismatchError,
)
from hub.installer import HubInstaller
from hub.manifest import CATEGORY_LABELS
from hub.server import HubWebServer, create_lan_ssl_context, ensure_lan_tls_certificate
from hub.services.pcbackup_service import PcBackupBackend, PcBackupHTTPServer
from hub.signing import ensure_signing_key, pack_deterministic_zip, sha256_digest, sign_detached
from scripts.build_pcbackup_companion import package_and_sign_companion_dir
from scripts.verify_pcbackup_companion import CompanionVerificationError, verify_companion_release

REPO_ROOT = Path(__file__).resolve().parents[1]


def _build_pcbackup_fixture_catalog(work: Path) -> tuple[Path, Path]:
    priv_key, pub_key = ensure_signing_key(
        work / "keys" / "priv.pem", work / "keys" / "pub.pem", create=True
    ), work / "keys" / "pub.pem"
    priv_pem = work / "keys" / "priv.pem"
    cat_dir = work / "catalog"
    (cat_dir / "icons").mkdir(parents=True, exist_ok=True)
    (cat_dir / "packages").mkdir(parents=True, exist_ok=True)
    svg = "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'><circle cx='8' cy='8' r='6'/></svg>"
    (cat_dir / "icons" / "pcbackup.svg").write_text(svg, encoding="utf-8")

    st = work / "stage-pcbackup"
    for sub in ("runtime", "ui", "icon", "config"):
        (st / sub).mkdir(parents=True, exist_ok=True)
    (st / "runtime" / "server.py").write_text("# stub\n", encoding="utf-8")
    (st / "ui" / "index.html").write_text(
        '<meta name="csrf-token" content="__CSRF_TOKEN__"><meta name="session-token" content="__SESSION_TOKEN__">',
        encoding="utf-8",
    )
    (st / "icon" / "pcbackup.icon").write_text(svg, encoding="utf-8")
    (st / "config" / "xiaomi-pcbackup.service").write_text("[Unit]\nDescription=stub\n", encoding="utf-8")
    (st / "config" / "xiaomi-pcbackup.conf").write_text("# stub\n", encoding="utf-8")
    man = {
        "schemaVersion": 1,
        "id": "pcbackup",
        "name": "PC 增量备份",
        "version": "1.7.0-hub.1",
        "pluginId": 11004,
        "port": 9303,
        "firstPartySocketBridge": True,
        "paths": {"releaseRoot": "/data/plugin/pcbackup", "uiKey": "pcbackup", "iconName": "pcbackup.icon"},
        "service": "xiaomi-pcbackup.service",
        "nginx": "xiaomi-pcbackup.conf",
        "healthPath": "/healthz",
        "registry": {"status": "running", "info": {"id": 11004, "name": "PC 增量备份", "version": "1.7.0-hub.1"}},
    }
    (st / "manifest.json").write_text(json.dumps(man, ensure_ascii=False), encoding="utf-8")
    zp = cat_dir / "packages" / "pcbackup-1.7.0-hub.1.zip"
    pack_deterministic_zip(st, zp)
    sign_detached(zp, priv_pem, cat_dir / "packages" / "pcbackup-1.7.0-hub.1.zip.sig")

    cat_json = cat_dir / "catalog.json"
    cat_json.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "name": "TestHub",
                "generatedAt": "2026-11-28T00:00:00Z",
                "categories": [{"id": k, "label": v} for k, v in CATEGORY_LABELS.items()],
                "packages": [
                    {
                        "id": "pcbackup",
                        "name": "PC 增量备份",
                        "version": "1.7.0-hub.1",
                        "pluginId": 11004,
                        "port": 9303,
                        "category": "backup",
                        "summary": "PC backup",
                        "firstPartySocketBridge": True,
                        "bundle": "packages/pcbackup-1.7.0-hub.1.zip",
                        "signature": "packages/pcbackup-1.7.0-hub.1.zip.sig",
                        "sha256": sha256_digest(zp),
                        "size": zp.stat().st_size,
                        "icon": "icons/pcbackup.svg",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    sign_detached(cat_json, priv_pem, cat_dir / "catalog.json.sig")
    return cat_dir, pub_key


@contextlib.contextmanager
def start_live_tls_nas(work: Path) -> Iterator[dict[str, Any]]:
    cat_dir, pub_key = _build_pcbackup_fixture_catalog(work)
    nas_root = work / "nas"
    pool_mount = nas_root / "nas" / "pool0"
    (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
    inst = HubInstaller(cat_dir, pub_key, user_id="u10001", root=nas_root, execute_system=False)
    inst.install("pcbackup")

    pcb_state_path = inst.state_dir / "pcbackup.json"
    pcb_doc = json.loads(pcb_state_path.read_text(encoding="utf-8"))
    pcb_doc["manifest"]["firstPartySocketBridge"] = True
    pcb_state_path.write_text(json.dumps(pcb_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    access = {"user_id": "u10001", "allowed_users": ["u10001"], "proxy_token": "hub-cgi-secret-token-2026"}
    inst.hub_root.mkdir(parents=True, exist_ok=True)
    (inst.hub_root / "native-access.json").write_text(json.dumps(access), encoding="utf-8")

    tls_dir = inst.hub_root / "tls"
    cert_path, key_path = tls_dir / "lan-cert.pem", tls_dir / "lan-key.pem"
    ensure_lan_tls_certificate(cert_path, key_path, extra_sans=["IP:127.0.0.1", "DNS:localhost"])
    ssl_ctx = create_lan_ssl_context(cert_path, key_path)
    cert_fp = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="utf-8"))).hexdigest()

    pcb_tok_file = nas_root / "data" / "plugin" / "pcbackup" / "gateway-proxy-token"
    pcb_tok_file.parent.mkdir(parents=True, exist_ok=True)
    pcb_tok_file.write_text("pcbackup-plugin-proxy-token-2026\n", encoding="utf-8")

    ui_dir = work / "pcb-ui"
    ui_dir.mkdir(parents=True, exist_ok=True)
    (ui_dir / "index.html").write_text(
        '<meta name="csrf-token" content="__CSRF_TOKEN__"><meta name="session-token" content="__SESSION_TOKEN__">',
        encoding="utf-8",
    )

    backend = PcBackupBackend(state_dir=work / "pcb-state", pool_mount=pool_mount, owner_id="u10001")
    has_unix = os.name == "posix" and hasattr(socket, "AF_UNIX")
    if has_unix:
        pcb_sock = work / "pcbackup.sock"
        pcb_srv = PcBackupHTTPServer(
            pcb_sock,
            backend=backend,
            ui_dir=ui_dir,
            user_id="u10001",
            dev=False,
            trusted_proxy=True,
            cgi_proxy_token="pcbackup-plugin-proxy-token-2026",
            require_account_header=True,
            lan_tls_cert_path=cert_path,
        )
        bridge_patch = mock.patch.dict(
            "hub.native_entry.MANAGED_APP_BRIDGES",
            {"pcbackup": ("pcbackup", str(pcb_sock), ("HTTP_X_PCBACKUP_SESSION", "X-Pcbackup-Session"), "xiaomi_pcbackup_session")},
        )
    else:
        pcb_srv = PcBackupHTTPServer(
            ("127.0.0.1", 0),
            backend=backend,
            ui_dir=ui_dir,
            user_id="u10001",
            dev=False,
            trusted_proxy=True,
            cgi_proxy_token="pcbackup-plugin-proxy-token-2026",
            require_account_header=True,
            lan_tls_cert_path=cert_path,
        )
        pcb_port = pcb_srv.server_port

        def _tcp_bridge_factory(host: str, timeout: float = 60, socket_path: str = "") -> http.client.HTTPConnection:
            return http.client.HTTPConnection("127.0.0.1", pcb_port, timeout=timeout)

        bridge_patch = mock.patch("hub.native_entry.UnixConnection", side_effect=_tcp_bridge_factory)

    admin_secret = "hub-admin-secret-2026-long-enough"
    hub_srv = HubWebServer(
        ("127.0.0.1", 0),
        installer=inst,
        admin_secret=admin_secret,
        dev=False,
        trusted_proxy=False,
        cgi_proxy_token="hub-cgi-secret-token-2026",
        ssl_context=ssl_ctx,
        lan_tls_cert_path=cert_path,
    )

    with bridge_patch:
        threading.Thread(target=pcb_srv.serve_forever, daemon=True).start()
        threading.Thread(target=hub_srv.serve_forever, daemon=True).start()
        try:
            port = hub_srv.server_port
            hub_base = f"https://127.0.0.1:{port}"
            client_ctx = ssl.create_default_context()
            client_ctx.check_hostname = False
            client_ctx.verify_mode = ssl.CERT_NONE
            https_open = urllib.request.build_opener(
                urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=client_ctx)
            ).open

            def admin_login() -> dict[str, Any]:
                login_req = urllib.request.Request(
                    f"{hub_base}/api/auth/login",
                    data=json.dumps({"userId": "u10001", "token": admin_secret}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with https_open(login_req, timeout=5) as rl:
                    admin_sess = json.loads(rl.read().decode("utf-8"))
                admin_cookie = f"xiaomi_plugin_hub_session={admin_sess['sessionToken']}"
                with https_open(
                    urllib.request.Request(f"{hub_base}/apps/pcbackup/index.html", headers={"Cookie": admin_cookie}),
                    timeout=5,
                ) as ri:
                    html = ri.read().decode("utf-8")
                    child_cookie = ri.headers["Set-Cookie"].split(";", 1)[0]
                child_csrf = html.split('name="csrf-token" content="')[1].split('"')[0]
                return {
                    "adminCookie": admin_cookie,
                    "adminCsrf": admin_sess["csrfToken"],
                    "bothCookies": f"{admin_cookie}; {child_cookie}",
                    "childCsrf": child_csrf,
                }

            def admin_post(subpath: str, payload: dict[str, Any], auth: dict[str, Any]) -> dict[str, Any]:
                req = urllib.request.Request(
                    f"{hub_base}/apps/pcbackup{subpath}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Cookie": auth["bothCookies"],
                        "X-CSRF-Token": auth["childCsrf"],
                    },
                    method="POST",
                )
                with https_open(req, timeout=5) as r:
                    return json.loads(r.read().decode("utf-8"))

            def admin_logout(auth: dict[str, Any]) -> None:
                req = urllib.request.Request(
                    f"{hub_base}/api/auth/logout",
                    data=b"{}",
                    headers={
                        "Content-Type": "application/json",
                        "Cookie": auth["adminCookie"],
                        "X-CSRF-Token": auth["adminCsrf"],
                    },
                    method="POST",
                )
                with https_open(req, timeout=5) as r:
                    assert r.status == 200

            yield {
                "hub_base": hub_base,
                "port": port,
                "cert_fp": cert_fp,
                "backend": backend,
                "pool_mount": pool_mount,
                "admin_login": admin_login,
                "admin_post": admin_post,
                "admin_logout": admin_logout,
                "https_open": https_open,
            }
        finally:
            hub_srv.shutdown()
            hub_srv.server_close()
            pcb_srv.shutdown()
            pcb_srv.server_close()


class PcBackupCompanionTest(unittest.TestCase):
    def test_pairing_bundle_validation_and_strict_tls_pin_zero_byte_leak(self) -> None:
        valid_b64 = (
            base64.urlsafe_b64encode(
                json.dumps(
                    {
                        "v": 1,
                        "nasUrl": "https://192.168.31.10:18443/",
                        "certSha256": "A" * 64,
                        "pairCode": "pair-secret-0123456789abcdef",
                        "expiresAt": 1900000000,
                    }
                ).encode("utf-8")
            )
            .decode("ascii")
            .rstrip("=")
        )
        parsed = parse_pairing_bundle(f"XMHUB-PAIR-V1:{valid_b64}")
        self.assertEqual(parsed["nasUrl"], "https://192.168.31.10:18443")
        self.assertEqual(parsed["certSha256"], "a" * 64)

        for bad in (
            "",
            "BADPREFIX:abc",
            "XMHUB-PAIR-V1:not_valid_base64!!!",
            f"XMHUB-PAIR-V1:{base64.urlsafe_b64encode(json.dumps({'v': 1, 'nasUrl': 'http://127.0.0.1:18443', 'certSha256': 'a'*64, 'pairCode': '0123456789abcdef', 'expiresAt': 10}).encode()).decode()}",
            f"XMHUB-PAIR-V1:{base64.urlsafe_b64encode(json.dumps({'v': 1, 'nasUrl': 'https://127.0.0.1:18443', 'certSha256': 'short', 'pairCode': '0123456789abcdef', 'expiresAt': 10}).encode()).decode()}",
        ):
            with self.assertRaises(PairingBundleError):
                parse_pairing_bundle(bad)

        # Raw rogue TLS server recording decrypted bytes BEFORE closing
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cert_path, key_path = root / "mitm-cert.pem", root / "mitm-key.pem"
            ensure_lan_tls_certificate(cert_path, key_path, extra_sans=["IP:127.0.0.1"])
            srv_ctx = create_lan_ssl_context(cert_path, key_path)
            received_plaintext = bytearray()
            srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv_sock.bind(("127.0.0.1", 0))
            srv_sock.listen(5)
            port = srv_sock.getsockname()[1]

            stop_flag = threading.Event()

            def _serve_once() -> None:
                while not stop_flag.is_set():
                    srv_sock.settimeout(0.2)
                    try:
                        cli, _ = srv_sock.accept()
                    except TimeoutError:
                        continue
                    except OSError:
                        break
                    try:
                        with srv_ctx.wrap_socket(cli, server_side=True) as tls_c:
                            tls_c.settimeout(0.5)
                            while True:
                                try:
                                    chunk = tls_c.recv(4096)
                                    if not chunk:
                                        break
                                    received_plaintext.extend(chunk)
                                except Exception:
                                    break
                    except Exception:
                        pass

            t = threading.Thread(target=_serve_once, daemon=True)
            t.start()
            try:
                client = PinnedNasClient(
                    nas_url=f"https://127.0.0.1:{port}",
                    cert_sha256="f" * 64,  # intentionally different from mitm cert!
                    device_token="super-secret-bearer-token-never-leak",
                )
                with self.assertRaises(TlsPinMismatchError):
                    client.get_jobs()
                self.assertEqual(bytes(received_plaintext), b"")
            finally:
                stop_flag.set()
                srv_sock.close()
                t.join(timeout=2.0)

            # Redirect rejection (HTTP 302) using matching pin
            real_fp = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="utf-8"))).hexdigest()
            r_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            r_sock.bind(("127.0.0.1", 0))
            r_sock.listen(4)
            r_port = r_sock.getsockname()[1]

            def _serve_302() -> None:
                try:
                    c, _ = r_sock.accept()
                    with srv_ctx.wrap_socket(c, server_side=True) as tc:
                        tc.recv(4096)
                        tc.sendall(b"HTTP/1.1 302 Found\r\nLocation: https://evil.example/\r\nContent-Length: 0\r\n\r\n")
                except Exception:
                    pass

            tr = threading.Thread(target=_serve_302, daemon=True)
            tr.start()
            try:
                r_client = PinnedNasClient(
                    nas_url=f"https://127.0.0.1:{r_port}",
                    cert_sha256=real_fp,
                    device_token="tok-1234567890abcdef",
                )
                with self.assertRaises(RedirectDisallowedError):
                    r_client.get_jobs()
            finally:
                r_sock.close()
                tr.join(timeout=2.0)

    def test_secrets_store_path_safety_scanner_and_sqlite_cache_self_heal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # SecretsStore
            s_file = root / "data" / "secrets.dpapi"
            st = SecretsStore(s_file)
            tok = "tok-companion-secret-abcdef123456"
            st.save_token(device_id="pc-001", device_token=tok)
            if os.name == "nt":
                self.assertNotIn(tok.encode("utf-8"), s_file.read_bytes())
            else:
                self.assertEqual(os.stat(s_file).st_mode & 0o777, 0o600)
            self.assertEqual(st.load_token(expected_device_id="pc-001"), tok)
            self.assertIsNone(st.load_token(expected_device_id="pc-other"))
            st.clear_token()
            self.assertIsNone(st.load_token())

            # Path safety & scanner rules
            ctrl = CompanionController(data_dir=root / "comp")
            with self.assertRaises(LocalPathSecurityError):
                ctrl.authorize_directory("relative/folder")
            with self.assertRaises(LocalPathSecurityError):
                ctrl.authorize_directory(root / "nonexistent-dir")

            src_dir = root / "my-docs"
            src_dir.mkdir()
            (src_dir / "keep.txt").write_text("hello", encoding="utf-8")
            (src_dir / ".env.example").write_text("PORT=8080\n", encoding="utf-8")
            (src_dir / "scratch.tmp").write_text("temp", encoding="utf-8")
            (src_dir / "deleted-from-upstream.del").write_text("important user file", encoding="utf-8")
            recycle = src_dir / "$RECYCLE.BIN"
            recycle.mkdir()
            (recycle / "ignored.txt").write_text("bin", encoding="utf-8")

            outside = root / "outside-secret.txt"
            outside.write_text("TOP_SECRET", encoding="utf-8")
            symlink_created = False
            try:
                os.symlink(outside, src_dir / "escape_link.txt")
                symlink_created = True
            except OSError:
                symlink_created = False

            junction_created = False
            if os.name == "nt":
                out_dir = root / "outside-dir"
                out_dir.mkdir()
                (out_dir / "j.txt").write_text("junction", encoding="utf-8")
                res_j = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(src_dir / "out_junction"), str(out_dir)],
                    capture_output=True,
                    check=False,
                )
                junction_created = res_j.returncode == 0

            auth_src = ctrl.authorize_directory(src_dir, label="MyDocs")
            src_obj = ctrl.config_store.resolve_authorized_source(auth_src["sourceId"])

            # Make mtime old enough for cache to populate & reuse
            old_ts = time.time() - 5
            for p in (src_dir / "keep.txt", src_dir / ".env.example"):
                os.utime(p, (old_ts, old_ts))

            scan1 = scan_authorized_directory(
                src_obj,
                cache_db=ctrl.cache_db,
                filter_patterns=ctrl.config_store.config.filterPatterns,
            )
            rel_set = {f.rel_path for f in scan1.files}
            self.assertIn("keep.txt", rel_set)
            self.assertIn(".env.example", rel_set)  # hidden dotfiles preserved by default
            self.assertNotIn("scratch.tmp", rel_set)
            self.assertNotIn("deleted-from-upstream.del", rel_set)
            self.assertNotIn("escape_link.txt", rel_set)
            self.assertNotIn("out_junction/j.txt", rel_set)
            self.assertGreaterEqual(scan1.filtered_count, 2)  # .tmp + $RECYCLE.BIN
            del_issue = next((i for i in scan1.issues if i.path == "deleted-from-upstream.del"), None)
            self.assertIsNotNone(del_issue)
            self.assertEqual(del_issue.kind, "skipped")  # type: ignore[union-attr]
            if symlink_created or junction_created:
                self.assertTrue(any(i.kind == "skipped" and "链接" in i.reason for i in scan1.issues))

            # SQLite cache hit vs full_verify
            self.assertIsNotNone(
                ctrl.cache_db.get_cached_hash(
                    source_id=src_obj.sourceId,
                    rel_path="keep.txt",
                    size=(src_dir / "keep.txt").stat().st_size,
                    mtime_ns=(src_dir / "keep.txt").stat().st_mtime_ns,
                )
            )
            # Corrupt SQLite cache file -> automatic quarantine & recovery
            ctrl.cache_db.close()
            ctrl.paths.cache_db.write_bytes(b"NOT A VALID SQLITE DB HEADER" * 16)
            reopened = CacheDB(ctrl.paths.cache_db)
            self.assertGreaterEqual(reopened.corrupt_recoveries, 1)
            self.assertTrue(list(ctrl.paths.state_dir.glob("cache.sqlite3.corrupt.*")))
            scan_full = scan_authorized_directory(
                src_obj,
                cache_db=reopened,
                filter_patterns=ctrl.config_store.config.filterPatterns,
                full_verify=True,
            )
            self.assertEqual({f.rel_path for f in scan_full.files}, rel_set)
            reopened.close()
            ctrl.close()

            # SingleInstanceGuard
            g1 = SingleInstanceGuard(root / "comp" / "singleton.lock")
            self.assertTrue(g1.acquire())
            g2 = SingleInstanceGuard(root / "comp" / "singleton.lock")
            self.assertFalse(g2.acquire())
            g1.release()
            self.assertTrue(g2.acquire())
            g2.release()

    def test_live_tls_e2e_sync_resume_modification_isolation_revocation_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with start_live_tls_nas(work) as nas:
                auth = nas["admin_login"]()
                pair_doc = nas["admin_post"]("/api/companion/pairings", {"nasUrl": nas["hub_base"], "label": "Win11"}, auth)
                bundle = pair_doc["pairingBundle"]
                pair_code = parse_pairing_bundle(bundle)["pairCode"]

                src_a = work / "pc-source-a"
                (src_a / "sub dir").mkdir(parents=True)
                (src_a / "empty.txt").write_bytes(b"")
                big_a = secrets.token_bytes(25 * 1024 + 137)
                (src_a / "sub dir" / "video.bin").write_bytes(big_a)
                (src_a / ".gitignore").write_text("*.log\n", encoding="utf-8")
                (src_a / "temp.tmp").write_text("ignore", encoding="utf-8")
                (src_a / "keep_dot_del.del").write_text("del", encoding="utf-8")

                ctrl = CompanionController(data_dir=work / "comp-a", chunk_size_bytes=8192, batch_file_limit=5, retry_delays=(0.05,))
                try:
                    snap = ctrl.pair_with_bundle(bundle, device_name="PC-Alpha")
                    dev_a_id = snap["deviceId"]
                    raw_dev_token = ctrl.secrets_store.load_token(expected_device_id=dev_a_id) or ""
                    self.assertTrue(raw_dev_token)

                    # Replaying single-use bundle MUST fail
                    ctrl_replay = CompanionController(data_dir=work / "comp-replay")
                    try:
                        with self.assertRaises(NasApiError) as ctx_rep:
                            ctrl_replay.pair_with_bundle(bundle, device_name="Replay")
                        self.assertEqual(ctx_rep.exception.status, 401)
                    finally:
                        ctrl_replay.close()

                    auth_src = ctrl.authorize_directory(src_a, label="StudioA")
                    sid_a = auth_src["sourceId"]
                    ctrl.refresh_from_nas()

                    job = nas["admin_post"](
                        "/api/jobs",
                        {"deviceId": dev_a_id, "sourceId": sid_a, "nasTargetPath": "/nas/pool0/u10001/data/PcAlphaSync", "schedule": "6h"},
                        auth,
                    )["job"]
                    jid = job["id"]

                    # Log out admin web session completely; companion bearer sync MUST work independently
                    nas["admin_logout"](auth)

                    res1 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(len(res1), 1)
                    self.assertEqual(res1[0]["phase"], "completed_with_warnings")  # .del was skipped with explicit issue
                    nas_target = nas["pool_mount"] / "u10001" / "data" / "PcAlphaSync"
                    self.assertEqual((nas_target / "empty.txt").read_bytes(), b"")
                    self.assertEqual((nas_target / "sub dir" / "video.bin").read_bytes(), big_a)
                    self.assertEqual((nas_target / ".gitignore").read_text(encoding="utf-8"), "*.log\n")
                    self.assertFalse((nas_target / "temp.tmp").exists())
                    self.assertFalse((nas_target / "keep_dot_del.del").exists())

                    # Incremental 2nd run: all unchanged
                    res2 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res2[0]["summary"]["backedUp"], 0)
                    self.assertEqual(res2[0]["summary"]["unchanged"], 3)

                    # Non-destructive guarantee: delete locally on PC -> NAS backup stays intact!
                    (src_a / "empty.txt").unlink()
                    res3 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertIn(res3[0]["phase"], ("completed", "completed_with_warnings"))
                    self.assertTrue((nas_target / "empty.txt").is_file())

                    # Interrupted upload -> resume via GET /api/jobs/session (never re-uploading offset 0)
                    resumable_bytes = secrets.token_bytes(24 * 1024 + 55)
                    res_sha = hashlib.sha256(resumable_bytes).hexdigest()
                    (src_a / "resume.bin").write_bytes(resumable_bytes)
                    cl = ctrl._make_client()
                    pl = cl.plan_batch(job_id=jid, files=[{"relPath": "resume.bin", "size": len(resumable_bytes), "sha256": res_sha}], run_id="run-partial1")
                    cl.upload_chunk(job_id=jid, session_id=pl["sessionId"], rel_path="resume.bin", offset=0, chunk_bytes=resumable_bytes[:8192], file_sha256=res_sha)

                    seen_offsets: list[tuple[str, int]] = []
                    orig_up = nas["backend"].upload_chunk

                    def _spy_upload(*a: Any, **kw: Any) -> dict[str, Any]:
                        seen_offsets.append((str(kw.get("rel_path")), int(kw.get("offset", -1))))
                        return orig_up(*a, **kw)

                    with mock.patch.object(nas["backend"], "upload_chunk", side_effect=_spy_upload):
                        res4 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertIn(("resume.bin", 8192), seen_offsets)
                    self.assertNotIn(("resume.bin", 0), seen_offsets)
                    self.assertEqual((nas_target / "resume.bin").read_bytes(), resumable_bytes)
                    self.assertEqual(res4[0]["summary"]["backedUp"], 1)

                    # Mid-upload source modification guard (no cross-version splicing; sibling succeeds)
                    (src_a / "mutating.bin").write_bytes(b"A" * 20480)
                    (src_a / "sibling.bin").write_bytes(b"S" * 1024)
                    orig_client_up = PinnedNasClient.upload_chunk
                    mutated_once = [False]

                    def _mutate_after_first(self_c: PinnedNasClient, **kw: Any) -> dict[str, Any]:
                        out = orig_client_up(self_c, **kw)
                        if kw.get("rel_path") == "mutating.bin" and kw.get("offset") == 0 and not mutated_once[0]:
                            mutated_once[0] = True
                            (src_a / "mutating.bin").write_bytes(b"B" * 20480)
                        return out

                    with mock.patch.object(PinnedNasClient, "upload_chunk", _mutate_after_first):
                        res5 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertGreaterEqual(res5[0]["summary"]["failed"], 1)
                    self.assertEqual((nas_target / "sibling.bin").read_bytes(), b"S" * 1024)
                    self.assertFalse((nas_target / "mutating.bin").exists())
                    # Remove mutating file or settle next run cleanly
                    (src_a / "mutating.bin").unlink()

                    # Multi-batch test: 12 files across 3 batches (batch_file_limit=5) + 2 workers
                    for idx in range(12):
                        (src_a / f"batch_{idx:02d}.txt").write_text(f"batch-payload-{idx}", encoding="utf-8")
                    res6 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res6[0]["summary"]["backedUp"], 12)
                    self.assertTrue((nas_target / "batch_11.txt").is_file())

                    # Local pause rejects remote Hub Web trigger
                    auth2 = nas["admin_login"]()
                    nas["admin_post"]("/api/jobs/action", {"jobId": jid, "action": "trigger"}, auth2)
                    ctrl.set_local_paused(jid, True)
                    res_p = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res_p[0]["phase"], "paused")
                    ctrl.set_local_paused(jid, False)

                    # Cross-device isolation (Device B cannot access Device A's job)
                    pair_b = nas["admin_post"]("/api/companion/pairings", {"nasUrl": nas["hub_base"], "label": "WinB"}, auth2)
                    ctrl_b = CompanionController(data_dir=work / "comp-b")
                    try:
                        ctrl_b.pair_with_bundle(pair_b["pairingBundle"], device_name="PC-Beta")
                        with self.assertRaises(NasApiError) as ctx_b:
                            ctrl_b._make_client().get_resumable_session(jid)
                        self.assertEqual(ctx_b.exception.status, 403)
                    finally:
                        ctrl_b.close()

                    # A separate CLI process revokes the source during a real multi-chunk upload.
                    (src_a / "revoked.bin").write_bytes(b"R" * (3 * ctrl.chunk_size_bytes))
                    sent_offsets = []

                    def revoke_after_chunk(client: PinnedNasClient, **kwargs: Any) -> dict[str, Any]:
                        result = orig_client_up(client, **kwargs)
                        if kwargs["rel_path"] == "revoked.bin":
                            sent_offsets.append(kwargs["offset"])
                            if kwargs["offset"] == 0:
                                subprocess.run(
                                    [sys.executable, "-m", "companion.pcbackup", "--data-dir", str(work / "comp-a"),
                                     "revoke-dir", "--source-id", sid_a],
                                    check=True, capture_output=True, timeout=30,
                                )
                        return result

                    with mock.patch.object(PinnedNasClient, "upload_chunk", revoke_after_chunk):
                        interrupted = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(interrupted[0]["phase"], "failed")
                    self.assertEqual(sent_offsets, [0])
                    self.assertFalse((nas_target / "revoked.bin").exists())
                    res_rev_src = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res_rev_src[0]["phase"], "failed")
                    self.assertTrue((nas_target / "batch_00.txt").is_file())

                    # Revoking Device A on Hub rejects subsequent calls (401 DEVICE_REVOKED), NAS files preserved
                    nas["admin_post"]("/api/companion/devices/revoke", {"deviceId": dev_a_id}, auth2)
                    with self.assertRaises(NasApiError) as ctx_dev:
                        ctrl.refresh_from_nas()
                    self.assertEqual(ctx_dev.exception.error_code, "DEVICE_REVOKED")
                    self.assertTrue((nas_target / "resume.bin").read_bytes() == resumable_bytes)

                    # Secret redaction in companion.log
                    log_text = ctrl.paths.log_file.read_text(encoding="utf-8") if ctrl.paths.log_file.is_file() else ""
                    self.assertNotIn(raw_dev_token, log_text)
                    self.assertNotIn(pair_code, log_text)
                finally:
                    ctrl.close()

                # CLI subcommands smoke
                cli_dir = work / "cli-comp"
                auth_cli_src = work / "cli-src"
                auth_cli_src.mkdir()
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    self.assertEqual(companion_cli_main(["--data-dir", str(cli_dir), "authorize-dir", "--path", str(auth_cli_src), "--json"]), 0)
                    self.assertEqual(companion_cli_main(["--data-dir", str(cli_dir), "list-dirs", "--json"]), 0)
                    self.assertEqual(companion_cli_main(["--data-dir", str(cli_dir), "status", "--json"]), 0)
                    self.assertEqual(companion_cli_main(["--data-dir", str(cli_dir), "pause", "--job-id", "pc-job-1", "--json"]), 0)
                    self.assertEqual(companion_cli_main(["--data-dir", str(cli_dir), "resume", "--job-id", "pc-job-1", "--json"]), 0)
                    self.assertEqual(companion_cli_main(["--data-dir", str(cli_dir), "unpair", "--json"]), 0)
                self.assertIn(json.dumps(str(auth_cli_src.resolve())), buf.getvalue())

    def test_companion_package_signing_and_verification_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            onedir = root / "dist" / "xiaomi-pcbackup-companion"
            internal = onedir / "_internal"
            internal.mkdir(parents=True)
            (onedir / "xiaomi-pcbackup-companion.exe").write_bytes(b"MZ-gui-stub")
            (onedir / "xiaomi-pcbackup-cli.exe").write_bytes(b"MZ-cli-stub")
            (internal / "companion_meta.json").write_text('{"ok": true}', encoding="utf-8")

            rel_dir = root / "release"
            s_key = root / "ci-ephemeral.pem"
            doc = package_and_sign_companion_dir(
                onedir_path=onedir,
                output_dir=rel_dir,
                signing_key=s_key,
                create_key=True,
                version="0.1.0",
                signing_mode="ci-ephemeral-test-key",
            )
            self.assertFalse(doc["authenticodeSigned"])
            res = verify_companion_release(release_dir=rel_dir, expected_public_key_sha256=doc["publicKeySha256"])
            self.assertTrue(res["ok"])

            # Tamper detection on ZIP
            zip_p = rel_dir / doc["artifact"]["filename"]
            zip_p.write_bytes(zip_p.read_bytes() + b"\x00")
            with self.assertRaises(CompanionVerificationError):
                verify_companion_release(release_dir=rel_dir)

    def test_batch_partial_commit_avoids_reuploading_healthy_files(self) -> None:
        from companion.pcbackup import engine as companion_engine

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with start_live_tls_nas(work) as nas:
                auth = nas["admin_login"]()
                pair_doc = nas["admin_post"]("/api/companion/pairings", {"nasUrl": nas["hub_base"], "label": "PartialPC"}, auth)
                src = work / "pc-partial"
                src.mkdir(parents=True)
                healthy_one = secrets.token_bytes(20 * 1024)  # 3 chunks @ 8 KiB
                healthy_two = secrets.token_bytes(10 * 1024)  # 2 chunks @ 8 KiB
                locked_pst = secrets.token_bytes(12 * 1024)
                (src / "healthy_one.bin").write_bytes(healthy_one)
                (src / "healthy_two.bin").write_bytes(healthy_two)
                (src / "locked_pst.bin").write_bytes(locked_pst)

                ctrl = CompanionController(data_dir=work / "comp-partial", chunk_size_bytes=8192, batch_file_limit=10, retry_delays=(0.02,))
                try:
                    snap = ctrl.pair_with_bundle(pair_doc["pairingBundle"], device_name="WinPartial")
                    sid = ctrl.authorize_directory(src, label="Docs")["sourceId"]
                    ctrl.refresh_from_nas()
                    jid = nas["admin_post"](
                        "/api/jobs",
                        {"deviceId": snap["deviceId"], "sourceId": sid, "nasTargetPath": "/nas/pool0/u10001/data/PartialBatchSync", "schedule": "6h"},
                        auth,
                    )["job"]["id"]

                    upload_counts: dict[str, int] = {}
                    orig_client_up = PinnedNasClient.upload_chunk
                    orig_open = companion_engine.safe_open_regular_file

                    def _spy_upload(self_c: PinnedNasClient, **kw: Any) -> dict[str, Any]:
                        rel = str(kw.get("rel_path") or "")
                        upload_counts[rel] = upload_counts.get(rel, 0) + 1
                        return orig_client_up(self_c, **kw)

                    def _locked_open(root_dir: Path, target: Path) -> tuple[int, os.stat_result]:
                        if target.name == "locked_pst.bin":
                            raise PermissionError("模拟 Outlook/OneDrive 文件占用锁定")
                        return orig_open(root_dir, target)

                    with mock.patch.object(PinnedNasClient, "upload_chunk", _spy_upload):
                        with mock.patch.object(companion_engine, "safe_open_regular_file", _locked_open):
                            res1 = ctrl.run_sync_cycle(target_job_id=jid, force=True)

                    self.assertEqual(res1[0]["phase"], "completed_with_warnings")
                    self.assertEqual(res1[0]["summary"]["backedUp"], 2)
                    self.assertEqual(res1[0]["summary"]["failed"], 1)
                    # Healthy files MUST be uploaded exactly once (no offset-0 re-upload!)
                    self.assertEqual(upload_counts.get("healthy_one.bin"), 3)
                    self.assertEqual(upload_counts.get("healthy_two.bin"), 2)
                    self.assertEqual(upload_counts.get("locked_pst.bin", 0), 0)

                    nas_dir = nas["pool_mount"] / "u10001" / "data" / "PartialBatchSync"
                    self.assertEqual((nas_dir / "healthy_one.bin").read_bytes(), healthy_one)
                    self.assertEqual((nas_dir / "healthy_two.bin").read_bytes(), healthy_two)
                    self.assertFalse((nas_dir / "locked_pst.bin").exists())

                    # Second run after releasing the lock uploads ONLY locked_pst.bin
                    upload_counts.clear()
                    with mock.patch.object(PinnedNasClient, "upload_chunk", _spy_upload):
                        res2 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res2[0]["phase"], "completed")
                    self.assertEqual(res2[0]["summary"]["backedUp"], 1)
                    self.assertEqual(res2[0]["summary"]["unchanged"], 2)
                    self.assertEqual(upload_counts.get("healthy_one.bin", 0), 0)
                    self.assertEqual(upload_counts.get("healthy_two.bin", 0), 0)
                    self.assertEqual(upload_counts.get("locked_pst.bin"), 2)
                    self.assertEqual((nas_dir / "locked_pst.bin").read_bytes(), locked_pst)

                    # On restart after the interval, a new file is backed up without a manual trigger.
                    ctrl.close()
                    ctrl = CompanionController(data_dir=work / "comp-partial")
                    (src / "after-restart.txt").write_bytes(b"after restart")
                    with mock.patch.object(companion_engine, "time", wraps=time) as clock:
                        clock.time.return_value = time.time() + 6 * 3600 + 1
                        self.assertEqual(ctrl.run_sync_cycle()[0]["phase"], "completed")
                    self.assertEqual((nas_dir / "after-restart.txt").read_bytes(), b"after restart")
                finally:
                    ctrl.close()


if __name__ == "__main__":
    unittest.main()
