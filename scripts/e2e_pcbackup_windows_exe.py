#!/usr/bin/env python3
"""True Windows packaged .exe E2E suite against a live TLS Hub + PcBackup server."""

from __future__ import annotations

import argparse
import base64
import contextlib
import ctypes
import hashlib
import http.client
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
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from companion.pcbackup.single_instance import ACTIVATION_EVENT_NAME
from hub.installer import HubInstaller
from hub.manifest import CATEGORY_LABELS
from hub.server import HubWebServer, create_lan_ssl_context, ensure_lan_tls_certificate
from hub.services.pcbackup_service import PcBackupBackend, PcBackupHTTPServer
from hub.signing import ensure_signing_key, pack_deterministic_zip, sha256_digest, sign_detached
from scripts.verify_pcbackup_companion import verify_companion_release


def _activation_event_ready() -> bool:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.OpenEventW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    ev = kernel32.OpenEventW(0x0002, False, ACTIVATION_EVENT_NAME)
    if ev:
        kernel32.CloseHandle(ev)
        return True
    return False


def _clean_standalone_env() -> dict[str, str]:
    blocked = {"PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE"}
    return {k: v for k, v in os.environ.items() if k not in blocked}


def _sha256_bytes_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _build_pcbackup_catalog(work: Path) -> tuple[Path, Path]:
    priv_pem, pub_pem = work / "keys" / "priv.pem", work / "keys" / "pub.pem"
    ensure_signing_key(priv_pem, pub_pem, create=True)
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
                "name": "WinE2EHub",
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
    return cat_dir, pub_pem


@contextlib.contextmanager
def _live_tls_nas(work: Path) -> Iterator[dict[str, Any]]:
    cat_dir, pub_pem = _build_pcbackup_catalog(work)
    nas_root = work / "nas"
    pool_mount = nas_root / "nas" / "pool0"
    (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
    inst = HubInstaller(cat_dir, pub_pem, user_id="u10001", root=nas_root, execute_system=False)
    inst.install("pcbackup")

    pcb_state_path = inst.state_dir / "pcbackup.json"
    pcb_doc = json.loads(pcb_state_path.read_text(encoding="utf-8"))
    pcb_doc["manifest"]["firstPartySocketBridge"] = True
    pcb_state_path.write_text(json.dumps(pcb_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    access = {"user_id": "u10001", "allowed_users": ["u10001"], "proxy_token": "e2e-cgi-proxy-secret-token-2026"}
    inst.hub_root.mkdir(parents=True, exist_ok=True)
    (inst.hub_root / "native-access.json").write_text(json.dumps(access), encoding="utf-8")

    tls_dir = inst.hub_root / "tls"
    cert_path, key_path = tls_dir / "lan-cert.pem", tls_dir / "lan-key.pem"
    ensure_lan_tls_certificate(cert_path, key_path, extra_sans=["IP:127.0.0.1", "DNS:localhost"])
    ssl_ctx = create_lan_ssl_context(cert_path, key_path)
    cert_fp = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="utf-8"))).hexdigest()

    pcb_tok_file = nas_root / "data" / "plugin" / "pcbackup" / "gateway-proxy-token"
    pcb_tok_file.parent.mkdir(parents=True, exist_ok=True)
    pcb_tok_file.write_text("e2e-pcbackup-proxy-token-2026\n", encoding="utf-8")

    ui_dir = work / "pcb-ui"
    ui_dir.mkdir(parents=True, exist_ok=True)
    (ui_dir / "index.html").write_text(
        '<meta name="csrf-token" content="__CSRF_TOKEN__"><meta name="session-token" content="__SESSION_TOKEN__">',
        encoding="utf-8",
    )

    backend = PcBackupBackend(state_dir=work / "pcb-state", pool_mount=pool_mount, owner_id="u10001")
    pcb_srv = PcBackupHTTPServer(
        ("127.0.0.1", 0),
        backend=backend,
        ui_dir=ui_dir,
        user_id="u10001",
        dev=False,
        trusted_proxy=True,
        cgi_proxy_token="e2e-pcbackup-proxy-token-2026",
        require_account_header=True,
        lan_tls_cert_path=cert_path,
    )
    pcb_port = pcb_srv.server_port

    def _tcp_bridge_factory(host: str, timeout: float = 60, socket_path: str = "") -> http.client.HTTPConnection:
        return http.client.HTTPConnection("127.0.0.1", pcb_port, timeout=timeout)

    password = "e2e-companion-owner-password"
    hub_srv = HubWebServer(
        ("127.0.0.1", 0),
        installer=inst,
        dev=False,
        trusted_proxy=False,
        cgi_proxy_token="e2e-cgi-proxy-secret-token-2026",
        ssl_context=ssl_ctx,
        lan_tls_cert_path=cert_path,
    )
    hub_srv.lan_auth.reset_password(password)

    with mock.patch("hub.native_entry.UnixConnection", side_effect=_tcp_bridge_factory):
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
                req = urllib.request.Request(
                    f"{hub_base}/api/auth/login",
                    data=json.dumps({"userId": "u10001", "password": password}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with https_open(req, timeout=5) as rl:
                    sess = json.loads(rl.read().decode("utf-8"))
                acookie = f"xiaomi_plugin_hub_session={sess['sessionToken']}"
                with https_open(
                    urllib.request.Request(f"{hub_base}/apps/pcbackup/index.html", headers={"Cookie": acookie}),
                    timeout=5,
                ) as ri:
                    html = ri.read().decode("utf-8")
                    ccookie = ri.headers["Set-Cookie"].split(";", 1)[0]
                ccsrf = html.split('name="csrf-token" content="')[1].split('"')[0]
                return {"bothCookies": f"{acookie}; {ccookie}", "childCsrf": ccsrf}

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
                with https_open(req, timeout=10) as r:
                    return json.loads(r.read().decode("utf-8"))

            yield {
                "hub_base": hub_base,
                "cert_fp": cert_fp,
                "backend": backend,
                "pool_mount": pool_mount,
                "admin_login": admin_login,
                "admin_post": admin_post,
            }
        finally:
            hub_srv.shutdown()
            hub_srv.server_close()
            pcb_srv.shutdown()
            pcb_srv.server_close()


def _run_cli(cli_exe: Path, cwd: Path, env: dict[str, str], args: list[str], *, check: bool = True) -> dict[str, Any]:
    proc = subprocess.run(
        [str(cli_exe), *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"CLI command failed ({proc.returncode}): {' '.join(args)}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    parsed: Any = None
    for stream in (proc.stdout, proc.stderr):
        text = stream.strip()
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
                break
            except ValueError:
                pass
    return {"returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr, "json": parsed}


def run_windows_exe_e2e(*, release_dir: Path, report_out: Path | None = None) -> dict[str, Any]:
    if os.name != "nt":
        raise RuntimeError("e2e_pcbackup_windows_exe.py must run on Windows with built .exe artifacts")

    verify_info = verify_companion_release(release_dir=release_dir)
    zip_path = release_dir / verify_info["artifact"]["filename"]
    clean_env = _clean_standalone_env()

    with tempfile.TemporaryDirectory(prefix="pcb-win-e2e-") as tmp_str:
        work = Path(tmp_str)
        # Extract ZIP completely outside the repository
        unpack_dir = work / "unpacked"
        unpack_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(unpack_dir)

        exe_root = unpack_dir / "xiaomi-pcbackup-companion"
        cli_exe = exe_root / "xiaomi-pcbackup-cli.exe"
        gui_exe = exe_root / "xiaomi-pcbackup-companion.exe"
        assert cli_exe.is_file() and gui_exe.is_file()

        results: dict[str, Any] = {"releaseVersion": verify_info["version"], "checks": {}}

        with _live_tls_nas(work / "nas-env") as nas:
            auth = nas["admin_login"]()
            pair_doc = nas["admin_post"]("/api/companion/pairings", {"nasUrl": nas["hub_base"], "label": "WinCI"}, auth)
            bundle = pair_doc["pairingBundle"]
            pair_code = json.loads(
                base64.urlsafe_b64decode(bundle.split(":", 1)[1] + "=" * (-len(bundle.split(":", 1)[1]) % 4)).decode("utf-8")
            )["pairCode"]

            # 1. Real .exe pairing + single-use replay rejection
            data_a = work / "appdata-a"
            pair_res = _run_cli(
                cli_exe, exe_root, clean_env, ["--data-dir", str(data_a), "pair", "--bundle", bundle, "--device-name", "Win-CI-A", "--json"]
            )
            dev_a_id = pair_res["json"]["deviceId"]
            replay_res = _run_cli(
                cli_exe,
                exe_root,
                clean_env,
                ["--data-dir", str(work / "appdata-replay"), "pair", "--bundle", bundle, "--json"],
                check=False,
            )
            assert replay_res["returncode"] != 0
            results["checks"]["pairingAndReplayRejection"] = True

            # 2. Rogue TLS server MITM check (0 decrypted bytes received by attacker!)
            mitm_dir = work / "mitm-tls"
            m_cert, m_key = mitm_dir / "cert.pem", mitm_dir / "key.pem"
            ensure_lan_tls_certificate(m_cert, m_key, extra_sans=["IP:127.0.0.1"])
            mitm_ctx = create_lan_ssl_context(m_cert, m_key)
            mitm_rx = bytearray()
            m_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            m_sock.bind(("127.0.0.1", 0))
            m_sock.listen(4)
            m_port = m_sock.getsockname()[1]
            m_stop = threading.Event()

            def _serve_mitm() -> None:
                while not m_stop.is_set():
                    m_sock.settimeout(0.2)
                    try:
                        cli, _ = m_sock.accept()
                    except TimeoutError:
                        continue
                    except OSError:
                        break
                    try:
                        with mitm_ctx.wrap_socket(cli, server_side=True) as tc:
                            tc.settimeout(0.5)
                            while True:
                                try:
                                    b = tc.recv(4096)
                                    if not b:
                                        break
                                    mitm_rx.extend(b)
                                except Exception:
                                    break
                    except Exception:
                        pass

            mt = threading.Thread(target=_serve_mitm, daemon=True)
            mt.start()
            try:
                fake_bundle_obj = {
                    "v": 1,
                    "nasUrl": f"https://127.0.0.1:{m_port}",
                    "certSha256": nas["cert_fp"],  # expects real NAS fp while connecting to MITM cert
                    "pairCode": "secret-pair-code-never-send-to-mitm",
                    "expiresAt": int(time.time()) + 600,
                }
                fake_b64 = base64.urlsafe_b64encode(json.dumps(fake_bundle_obj).encode("utf-8")).decode("ascii").rstrip("=")
                mitm_res = _run_cli(
                    cli_exe,
                    exe_root,
                    clean_env,
                    ["--data-dir", str(work / "appdata-mitm"), "pair", "--bundle", f"XMHUB-PAIR-V1:{fake_b64}", "--json"],
                    check=False,
                )
                assert mitm_res["returncode"] != 0
                assert bytes(mitm_rx) == b"", f"MITM received plaintext bytes: {mitm_rx!r}"
            finally:
                m_stop.set()
                m_sock.close()
                mt.join(timeout=2.0)
            results["checks"]["mitmTlsPinZeroByteLeak"] = True

            # 3. Local folder authorization + NTFS junction escape exclusion + initial sync
            pc_src = work / "pc-source"
            (pc_src / "nested").mkdir(parents=True)
            alpha_bytes = secrets.token_bytes(2 * 1024 * 1024 + 321)
            (pc_src / "nested" / "alpha.bin").write_bytes(alpha_bytes)
            (pc_src / "nested" / "keep_on_nas.txt").write_text("must-survive-local-delete", encoding="utf-8")
            (pc_src / ".env.local").write_text("KEEP_DOTFILE=1\n", encoding="utf-8")
            (pc_src / "temp.tmp").write_text("filtered", encoding="utf-8")
            (pc_src / "important.del").write_text("skipped_del", encoding="utf-8")

            outside_dir = work / "outside-target"
            outside_dir.mkdir()
            (outside_dir / "leak.txt").write_text("DO_NOT_UPLOAD", encoding="utf-8")
            j_proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(pc_src / "escape_junction"), str(outside_dir)],
                capture_output=True,
                check=False,
            )
            assert j_proc.returncode == 0, "Failed creating NTFS junction on Windows runner"

            auth_res = _run_cli(
                cli_exe, exe_root, clean_env, ["--data-dir", str(data_a), "authorize-dir", "--path", str(pc_src), "--label", "WinDocs", "--json"]
            )
            source_id = auth_res["json"]["source"]["sourceId"]
            _run_cli(cli_exe, exe_root, clean_env, ["--data-dir", str(data_a), "status", "--refresh", "--json"])

            job = nas["admin_post"](
                "/api/jobs",
                {"deviceId": dev_a_id, "sourceId": source_id, "nasTargetPath": "/nas/pool0/u10001/data/WinE2E", "schedule": "6h"},
                auth,
            )["job"]
            jid = job["id"]

            sync1 = _run_cli(
                cli_exe, exe_root, clean_env, ["--data-dir", str(data_a), "sync", "--job-id", jid, "--once", "--force", "--json"]
            )
            assert sync1["json"]["outcomes"][0]["summary"]["backedUp"] == 3  # alpha.bin, keep_on_nas.txt, .env.local
            nas_dir = nas["pool_mount"] / "u10001" / "data" / "WinE2E"
            assert _sha256_bytes_file(nas_dir / "nested" / "alpha.bin") == hashlib.sha256(alpha_bytes).hexdigest()
            assert (nas_dir / ".env.local").read_text(encoding="utf-8") == "KEEP_DOTFILE=1\n"
            assert not (nas_dir / "temp.tmp").exists()
            assert not (nas_dir / "important.del").exists()
            assert not (nas_dir / "escape_junction" / "leak.txt").exists()
            results["checks"]["initialBackupAndJunctionExclusion"] = True

            # 4. Incremental 2nd run & non-destructive local deletion
            sync2 = _run_cli(
                cli_exe, exe_root, clean_env, ["--data-dir", str(data_a), "sync", "--job-id", jid, "--once", "--force", "--json"]
            )
            assert sync2["json"]["outcomes"][0]["summary"]["backedUp"] == 0
            (pc_src / "nested" / "keep_on_nas.txt").unlink()
            _run_cli(cli_exe, exe_root, clean_env, ["--data-dir", str(data_a), "sync", "--job-id", jid, "--once", "--force", "--json"])
            assert (nas_dir / "nested" / "keep_on_nas.txt").read_text(encoding="utf-8") == "must-survive-local-delete"
            results["checks"]["incrementalAndNonDestructive"] = True

            # 5. Real mid-upload proc.kill() interruption & restart resume from server offset
            huge_bytes = secrets.token_bytes(20 * 1024 * 1024)  # 320 chunks @ 64 KiB
            (pc_src / "huge_resume.bin").write_bytes(huge_bytes)
            kill_proc = subprocess.Popen(
                [
                    str(cli_exe),
                    "--data-dir",
                    str(data_a),
                    "--chunk-size-bytes",
                    "65536",
                    "sync",
                    "--job-id",
                    jid,
                    "--once",
                    "--force",
                    "--json",
                ],
                cwd=str(exe_root),
                env=clean_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            killed_offset = 0
            deadline = time.monotonic() + 30.0
            try:
                while time.monotonic() < deadline:
                    if kill_proc.poll() is not None:
                        break
                    sess_snapshot = nas["backend"].get_resumable_session(job_id=jid).get("session")
                    if isinstance(sess_snapshot, dict):
                        cur_off = int((sess_snapshot.get("uploadedOffsets") or {}).get("huge_resume.bin", 0))
                        if 262144 <= cur_off < len(huge_bytes):
                            killed_offset = cur_off
                            kill_proc.kill()
                            kill_proc.wait(timeout=5)
                            break
                    time.sleep(0.01)
            finally:
                if kill_proc.poll() is None:
                    kill_proc.kill()
                    kill_proc.wait(timeout=5)
            assert killed_offset >= 262144 and killed_offset < len(huge_bytes), f"Did not catch mid-upload state (offset={killed_offset})"
            # Resume with second CLI execution
            _run_cli(
                cli_exe,
                exe_root,
                clean_env,
                ["--data-dir", str(data_a), "--chunk-size-bytes", "65536", "sync", "--job-id", jid, "--once", "--force", "--json"],
            )
            assert _sha256_bytes_file(nas_dir / "huge_resume.bin") == hashlib.sha256(huge_bytes).hexdigest()
            results["checks"]["realProcessKillAndServerOffsetResume"] = {"killedOffset": killed_offset}

            # 6. SQLite cache corruption self-heal
            cache_db = data_a / "state" / "cache.sqlite3"
            cache_db.write_bytes(b"CORRUPTED_SQLITE_BYTES" * 32)
            _run_cli(
                cli_exe,
                exe_root,
                clean_env,
                ["--data-dir", str(data_a), "sync", "--job-id", jid, "--once", "--full-verify", "--force", "--json"],
            )
            assert list((data_a / "state").glob("cache.sqlite3.corrupt.*"))
            results["checks"]["sqliteCacheCorruptionSelfHeal"] = True

            # 7. Device revocation & backup preservation
            nas["admin_post"]("/api/companion/devices/revoke", {"deviceId": dev_a_id}, auth)
            rev_res = _run_cli(
                cli_exe,
                exe_root,
                clean_env,
                ["--data-dir", str(data_a), "status", "--refresh", "--json"],
                check=False,
            )
            assert rev_res["returncode"] != 0
            assert _sha256_bytes_file(nas_dir / "nested" / "alpha.bin") == hashlib.sha256(alpha_bytes).hexdigest()
            results["checks"]["deviceRevocationPreservesBackups"] = True

            # 8. Packaged GUI smoke, Win32 single-instance mutex/activation & zero 19303 listener
            gui_data = work / "gui-appdata"
            smoke1 = work / "smoke1.json"
            smoke2 = work / "smoke2.json"
            gui_proc = subprocess.Popen(
                [
                    str(gui_exe),
                    "gui-smoke",
                    "--data-dir",
                    str(gui_data),
                    "--hold-sec",
                    "5.0",
                    "--smoke-output",
                    str(smoke1),
                ],
                cwd=str(exe_root),
                env=clean_env,
            )
            try:
                # Poll until GUI single-instance activation event is registered, then confirm zero 19303 listener
                ready_deadline = time.monotonic() + 15.0
                event_ready = False
                while time.monotonic() < ready_deadline:
                    if gui_proc.poll() is not None:
                        raise RuntimeError(
                            f"First GUI process exited prematurely with code {gui_proc.returncode}"
                        )
                    if _activation_event_ready():
                        event_ready = True
                        break
                    time.sleep(0.05)
                assert event_ready, "Timed out waiting for first GUI instance activation event"
                port_19303_closed = False
                try:
                    with socket.create_connection(("127.0.0.1", 19303), timeout=0.4):
                        port_19303_closed = False
                except OSError:
                    port_19303_closed = True
                assert port_19303_closed, "127.0.0.1:19303 must NEVER be listening!"

                p2 = subprocess.run(
                    [
                        str(gui_exe),
                        "gui-smoke",
                        "--data-dir",
                        str(gui_data),
                        "--smoke-output",
                        str(smoke2),
                    ],
                    cwd=str(exe_root),
                    env=clean_env,
                    timeout=20,
                    check=False,
                )
                assert p2.returncode == 0
                rc1 = gui_proc.wait(timeout=20)
                assert rc1 == 0
            finally:
                if gui_proc.poll() is None:
                    gui_proc.kill()
                    gui_proc.wait(timeout=5)

            s1_doc = json.loads(smoke1.read_text(encoding="utf-8"))
            s2_doc = json.loads(smoke2.read_text(encoding="utf-8"))
            assert s1_doc["ok"] is True and s1_doc["tabsCount"] == 4
            assert s1_doc["activationSignalsReceived"] >= 1
            assert s2_doc["ok"] is True and s2_doc["alreadyRunning"] is True
            results["checks"]["packagedGuiSmokeAndSingleInstance"] = {"smoke1": s1_doc, "smoke2": s2_doc}

            # 9. DPAPI & secret hygiene check
            sec_raw = (data_a / "secrets.dpapi").read_text(encoding="utf-8")
            sec_doc = json.loads(sec_raw)
            assert sec_doc["scheme"] == "win-dpapi-user"
            cfg_raw = (data_a / "config.json").read_text(encoding="utf-8")
            log_file = data_a / "logs" / "companion.log"
            log_raw = log_file.read_text(encoding="utf-8") if log_file.is_file() else ""
            assert pair_code not in cfg_raw and pair_code not in log_raw
            assert "deviceToken" not in cfg_raw and "Authorization: Bearer" not in log_raw
            results["checks"]["dpapiAndLogSecretHygiene"] = True

        results["ok"] = True
        if report_out is not None:
            report_out.parent.mkdir(parents=True, exist_ok=True)
            report_out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-dir", type=Path, required=True)
    parser.add_argument("--report-out", type=Path, default=None)
    args = parser.parse_args(argv)
    res = run_windows_exe_e2e(release_dir=args.release_dir, report_out=args.report_out)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
