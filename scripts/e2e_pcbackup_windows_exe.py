#!/usr/bin/env python3
"""True Windows packaged .exe E2E suite against a live TLS Hub + PcBackup server."""

from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from companion.pcbackup.single_instance import ACTIVATION_EVENT_NAME, SingleInstanceGuard
from hub.server import create_lan_ssl_context, ensure_lan_tls_certificate
from scripts.verify_pcbackup_companion import verify_companion_release
from tests._pcbackup_tls import start_live_tls_nas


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


def run_windows_exe_e2e(*, release_dir: Path, report_out: Path | None = None, public_key: Path | None = None) -> dict[str, Any]:
    if os.name != "nt":
        raise RuntimeError("e2e_pcbackup_windows_exe.py must run on Windows with built .exe artifacts")

    verify_info = verify_companion_release(release_dir=release_dir, public_key=public_key)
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

        with start_live_tls_nas(work / "nas-env") as nas:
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
            tls_completed = threading.Event()
            peer_closed = threading.Event()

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
                            tls_completed.set()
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
                    finally:
                        if tls_completed.is_set():
                            peer_closed.set()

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
                assert (mitm_res["json"] or {}).get("errorCode") == "TlsPinMismatchError", "expected pin rejection"
                assert tls_completed.wait(2) and peer_closed.wait(2), "test TLS exchange was not observed"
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
            chunk_size = 65536
            resume_bytes = secrets.token_bytes(8 * chunk_size + 321)
            resume_name = "huge_resume.bin"
            (pc_src / resume_name).write_bytes(resume_bytes)
            sync_args = ["--data-dir", str(data_a), "--chunk-size-bytes", str(chunk_size),
                         "sync", "--job-id", jid, "--once", "--force", "--json"]
            chunk_accepted = threading.Event()
            release_reply = threading.Event()
            backend = nas["backend"]
            upload = backend.upload_chunk
            cutoff = 4 * chunk_size

            def pause_after_write(**kwargs: Any) -> dict[str, Any]:
                result = upload(**kwargs)
                if kwargs["rel_path"] == resume_name and kwargs["offset"] + len(kwargs["chunk_bytes"]) == cutoff:
                    chunk_accepted.set()
                    if not release_reply.wait(timeout=35):
                        raise TimeoutError("Companion was not terminated after the server accepted the chunk")
                return result

            # Hold just the acknowledgement after a real write. The client is still
            # in its HTTP request while the store already records the new offset.
            with mock.patch.object(backend, "upload_chunk", side_effect=pause_after_write):
                proc = subprocess.Popen([str(cli_exe), *sync_args], cwd=exe_root, env=clean_env,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    assert chunk_accepted.wait(30), "Server did not accept the expected chunk"
                    assert proc.poll() is None, "Companion exited before interruption"
                finally:
                    try:
                        if proc.poll() is None:
                            proc.kill()
                        proc.wait(timeout=5)
                    finally:
                        release_reply.set()

            session = backend.get_resumable_session(job_id=jid)["session"]
            killed_offset = session["uploadedOffsets"][resume_name]
            assert killed_offset == cutoff
            with mock.patch.object(backend, "upload_chunk", wraps=upload) as resume_uploads:
                _run_cli(cli_exe, exe_root, clean_env, sync_args)
            offsets = [call.kwargs["offset"] for call in resume_uploads.call_args_list
                       if call.kwargs["rel_path"] == resume_name]
            assert offsets == list(range(killed_offset, len(resume_bytes), chunk_size)), offsets
            assert _sha256_bytes_file(nas_dir / resume_name) == hashlib.sha256(resume_bytes).hexdigest()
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

            # 8. Packaged GUI smoke and Win32 single-instance mutex/activation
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
                # Poll until GUI single-instance activation event is registered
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

            # A protocol launch must signal the same Win32 event consumed by the window above.
            guard = SingleInstanceGuard(gui_data / "companion.lock")
            assert guard.acquire()
            try:
                env = {**clean_env, "PCBACKUP_COMPANION_DATA_DIR": str(gui_data)}
                subprocess.run([str(gui_exe), "--open-uri", "xmhub-pcbackup://open/"],
                               cwd=exe_root, env=env, timeout=20, check=True)
                assert guard.poll_activation_signal()
            finally:
                guard.release()
            results["checks"]["webLaunchActivatedExisting"] = True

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
    parser.add_argument("--public-key", type=Path, help="Use the signing key's public PEM for a local rehearsal")
    parser.add_argument("--report-out", type=Path, default=None)
    args = parser.parse_args(argv)
    res = run_windows_exe_e2e(release_dir=args.release_dir, report_out=args.report_out, public_key=args.public_key)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
