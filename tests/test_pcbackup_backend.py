"""First-party pcbackup NAS incremental engine and PC loopback companion tests."""

from __future__ import annotations

import base64
import errno
import hashlib
import http.client
import io
import json
import os
import socket
import stat
import tempfile
import threading
import time
import tracemalloc
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr
from http import HTTPStatus
from pathlib import Path
from typing import Any
from unittest import mock

from hub.security import DEFAULT_CSP, SecurityBoundaryError, atomic_write_private_json
from hub.services import pcbackup_companion as comp_mod
from hub.services.cloudsync_service import _collect_local_regular_files
from hub.services.pcbackup_companion import PcBackupCompanionServer, normalize_origin
from hub.services.pcbackup_service import (
    PCBACKUP_COMPANION_LOOPBACK_ORIGIN,
    PCBACKUP_HTML_CSP,
    PcBackupBackend,
    PcBackupHTTPServer,
    validate_backup_rel_path,
)

_NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


def _bootstrap_http_tokens(port: int) -> tuple[str, dict[str, str], dict[str, str]]:
    base = f"http://127.0.0.1:{port}/plugin/u10001/pcbackup"
    idx_req = urllib.request.Request(
        f"{base}/index.html",
        headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.pc"},
    )
    with _NO_PROXY_OPEN(idx_req, timeout=5) as r_idx:
        html = r_idx.read().decode("utf-8")
    csrf = html.split('name="csrf" content="')[1].split('"')[0]
    sess = html.split('name="sess" content="')[1].split('"')[0]
    get_h = {"X-Pcbackup-Session": sess}
    return base, get_h, {**get_h, "X-CSRF-Token": csrf}


def _http_post_json(url: str, payload: dict[str, Any], hdrs: dict[str, str]) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json", **hdrs}, method="POST")
    try:
        with _NO_PROXY_OPEN(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        finally:
            exc.close()


class PcBackupBackendTest(unittest.TestCase):
    def test_nas_incremental_http_sync_idempotent_commit_and_tombstone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            flash_state = root / "data-emmc" / "pcbackup-state"
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            ui_dir = root / "ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")

            backend = PcBackupBackend(state_dir=flash_state, pool_mount=pool_mount, owner_id="u10001")
            self.assertTrue(str(backend.staging_root.resolve()).startswith(str((pool_mount / ".xiaomi-plugin-hub-staging" / "u10001").resolve())))
            self.assertFalse((flash_state / "staging").exists())

            srv = PcBackupHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                base, _, headers = _bootstrap_http_tokens(srv.server_address[1])
                st_sel, body_sel = _http_post_json(f"{base}/api/select-folder", {}, headers)
                self.assertEqual((st_sel, body_sel["deviceScope"]), (403, "nas"))

                job = _http_post_json(f"{base}/api/jobs", {"pcName": "Studio-WS", "sourcePath": r"D:\Studio", "nasTargetPath": "/nas/pool0/u10001/data/WorkArchive", "schedule": "6h"}, headers)[1]["job"]
                jid = job["id"]

                fa, fb, fc = b"alpha-doc-v1" * 20, b"beta-old-draft", b"gamma-added-v2"
                m_r1 = [{"relPath": "docs/arch.md", "size": len(fa), "sha256": hashlib.sha256(fa).hexdigest()}, {"relPath": "drafts/legacy.txt", "size": len(fb), "sha256": hashlib.sha256(fb).hexdigest()}]
                _, plan1 = _http_post_json(f"{base}/api/jobs/plan", {"jobId": jid, "files": m_r1}, headers)
                s1, mid = plan1["sessionId"], len(fa) // 2
                for rel, off, chk in (("docs/arch.md", 0, fa[:mid]), ("docs/arch.md", mid, fa[mid:]), ("drafts/legacy.txt", 0, fb)):
                    _, last_c = _http_post_json(f"{base}/api/jobs/chunk", {"jobId": jid, "sessionId": s1, "relPath": rel, "offset": off, "dataBase64": base64.b64encode(chk).decode("ascii")}, headers)
                self.assertEqual((last_c["job"]["percent"], last_c["job"]["status"], last_c["job"]["serverConfirmedCompleted"]), (100, "confirming", False))

                cm1 = _http_post_json(f"{base}/api/jobs/commit", {"jobId": jid, "sessionId": s1}, headers)[1]
                self.assertEqual((cm1["job"]["status"], cm1["job"]["serverConfirmedCompleted"], cm1["manifestGeneration"]), ("completed", True, 1))
                self.assertTrue(_http_post_json(f"{base}/api/jobs/commit", {"jobId": jid, "sessionId": s1}, headers)[1]["idempotentReplay"])

                target = pool_mount / "u10001" / "data" / "WorkArchive"
                self.assertEqual((target / "docs/arch.md").read_bytes(), fa)

                _, plan2 = _http_post_json(f"{base}/api/jobs/plan", {"jobId": jid, "files": [m_r1[0], {"relPath": "notes/log.txt", "size": len(fc), "sha256": hashlib.sha256(fc).hexdigest()}]}, headers)
                self.assertEqual((plan2["unchangedPaths"], plan2["uploadPaths"], plan2["deletedPaths"]), (["docs/arch.md"], ["notes/log.txt"], ["drafts/legacy.txt"]))
                _http_post_json(f"{base}/api/jobs/chunk", {"jobId": jid, "sessionId": plan2["sessionId"], "relPath": "notes/log.txt", "offset": 0, "dataBase64": base64.b64encode(fc).decode("ascii")}, headers)
                _http_post_json(f"{base}/api/jobs/commit", {"jobId": jid, "sessionId": plan2["sessionId"]}, headers)
                self.assertEqual(((target / "drafts/legacy.txt.del").read_bytes(), (target / "notes/log.txt").read_bytes()), (fb, fc))
            finally:
                srv.shutdown(); srv.server_close()

    def test_streaming_4mib_heap_bound_and_checksum_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True)
            b_str = PcBackupBackend(state_dir=root / "str-st", pool_mount=pool_mount, owner_id="u10001")
            j_str = b_str.create_job(pc_name="Render", source_path=r"E:\Big", nas_target_path="/nas/pool0/u10001/data/BigVideo")["id"]
            chunk_64k, n_chunks = b"x" * 65536, 64
            h_4m = hashlib.sha256()
            for _ in range(n_chunks):
                h_4m.update(chunk_64k)
            p_4m = b_str.plan_incremental_sync(job_id=j_str, files=[{"relPath": "4k.mov", "size": 65536 * n_chunks, "sha256": h_4m.hexdigest()}])

            flash_writes, stream_copies = [0], [0]
            orig_wb, orig_sar = PcBackupBackend._write_bounded_json, PcBackupBackend._stream_atomic_replace
            with (
                mock.patch.object(PcBackupBackend, "_write_bounded_json", side_effect=lambda p, d: (flash_writes.__setitem__(0, flash_writes[0] + (1 if str(p.resolve()).startswith(str((root / "str-st").resolve())) else 0)), orig_wb(p, d))[1]),
                mock.patch.object(PcBackupBackend, "_stream_atomic_replace", side_effect=lambda *a, **k: (stream_copies.__setitem__(0, stream_copies[0] + 1), orig_sar(*a, **k))[1]),
            ):
                for idx in range(n_chunks):
                    b_str.upload_chunk(job_id=j_str, session_id=p_4m["sessionId"], rel_path="4k.mov", offset=idx * 65536, chunk_bytes=chunk_64k)
                    self.assertEqual(list((root / "str-st").rglob("*.part")), [])
                self.assertLessEqual(flash_writes[0], 6)
                tracemalloc.start()
                try:
                    cm_4m = b_str.commit_incremental_sync(job_id=j_str, session_id=p_4m["sessionId"])
                    _, peak_ram = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
            self.assertEqual((cm_4m["job"]["serverConfirmedCompleted"], stream_copies[0]), (True, 0))
            self.assertLess(peak_ram, 512 * 1024)

            p_bad = b_str.plan_incremental_sync(job_id=j_str, files=[{"relPath": "4k.mov", "size": 16, "sha256": "a" * 64}])
            b_str.upload_chunk(job_id=j_str, session_id=p_bad["sessionId"], rel_path="4k.mov", offset=0, chunk_bytes=b"bad-chunk-16byte")
            with self.assertRaises(SecurityBoundaryError) as ctx_csum:
                b_str.commit_incremental_sync(job_id=j_str, session_id=p_bad["sessionId"])
            self.assertEqual((ctx_csum.exception.code, (pool_mount / "u10001/data/BigVideo/4k.mov").stat().st_size), ("CHECKSUM_MISMATCH", 65536 * n_chunks))

    def test_part_fsync_ordering_before_offsets_persist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True)
            events: list[tuple[str, int]] = []
            fd_map: dict[int, Path] = {}
            o_open, o_close, o_fsync, orig_wb = os.open, os.close, os.fsync, PcBackupBackend._write_bounded_json
            b_fs = PcBackupBackend(state_dir=root / "fs-st", pool_mount=pool_mount, owner_id="u10001")
            j_fs = b_fs.create_job(pc_name="Order", source_path=r"D:\M", nas_target_path="/nas/pool0/u10001/data/OrderSync")["id"]
            pay_fs = b"m" * (192 * 1024)
            s_fs = b_fs.plan_incremental_sync(job_id=j_fs, files=[{"relPath": "d.bin", "size": len(pay_fs), "sha256": hashlib.sha256(pay_fs).hexdigest()}])["sessionId"]
            with (
                mock.patch("os.open", side_effect=lambda p, f, m=0o777, **kw: (fd := o_open(p, f, m, **kw), fd_map.__setitem__(fd, Path(p)), fd)[2]),
                mock.patch("os.close", side_effect=lambda fd: (fd_map.pop(fd, None), o_close(fd))[1]),
                mock.patch("os.fsync", side_effect=lambda fd: (o_fsync(fd), events.append(("fsync_part", int(fd_map[fd].stat().st_size))) if fd in fd_map and fd_map[fd].suffix == ".part" else None)[0]),
                mock.patch.object(PcBackupBackend, "_write_bounded_json", side_effect=lambda p, doc: (events.append(("persist_offsets", int(doc.get("d.bin", 0)))) if p.name.endswith("-offsets.json") and isinstance(doc, dict) else None, orig_wb(p, doc))[1]),
            ):
                b_fs.upload_chunk(job_id=j_fs, session_id=s_fs, rel_path="d.bin", offset=0, chunk_bytes=pay_fs[:65536])
                b_fs.upload_chunk(job_id=j_fs, session_id=s_fs, rel_path="d.bin", offset=65536, chunk_bytes=pay_fs[65536:131072])
                self.assertEqual(events, [("fsync_part", 65536), ("persist_offsets", 65536)])
                b_fs.mutate_job(job_id=j_fs, action="pause")
            self.assertEqual(events, [("fsync_part", 65536), ("persist_offsets", 65536), ("fsync_part", 131072), ("persist_offsets", 131072)])

    def test_pc_companion_cors_pna_origin_and_token_auth(self) -> None:
        with self.assertRaises(ValueError):
            PcBackupCompanionServer(("0.0.0.0", 0), companion_token="pair-secret-2026", allowed_origins={"https://192.168.31.100"})
        with self.assertRaises(ValueError):
            PcBackupCompanionServer(("127.0.0.1", 0), companion_token="pair-secret-2026", allowed_origins={"*"})
        self.assertIsNone(normalize_origin("http://[::1"))
        self.assertEqual(normalize_origin("https://192.168.1.10:8443/"), "https://192.168.1.10:8443")

        comp = PcBackupCompanionServer(("127.0.0.1", 0), companion_token="pair-secret-2026", allowed_origins={"https://192.168.31.100", "https://nas.local:8443"}, folder_picker=lambda: r"D:\Workspace")
        port = comp.server_address[1]
        threading.Thread(target=comp.serve_forever, daemon=True).start()
        try:
            def raw_req(method: str, path: str, hdrs: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    c.request(method, path, headers=hdrs)
                    r = c.getresponse()
                    return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
                finally:
                    c.close()

            st_opt, hdr_opt, _ = raw_req("OPTIONS", "/api/select-folder", {"Host": f"127.0.0.1:{port}", "Origin": "https://192.168.31.100", "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "X-PCBackup-Companion-Token", "Access-Control-Request-Private-Network": "true"})
            self.assertEqual((st_opt, hdr_opt["access-control-allow-origin"], hdr_opt["access-control-allow-private-network"]), (204, "https://192.168.31.100", "true"))

            for bad_h in (
                {"Host": f"127.0.0.1:{port}", "Origin": "https://evil.example", "X-PCBackup-Companion-Token": "pair-secret-2026"},
                {"Host": "rebind.example:19303", "Origin": "https://192.168.31.100", "X-PCBackup-Companion-Token": "pair-secret-2026"},
            ):
                st_b, hdr_b, _ = raw_req("POST", "/api/select-folder", bad_h)
                self.assertEqual(st_b, 403); self.assertNotIn("access-control-allow-origin", hdr_b)

            st_401, h401, b401 = raw_req("POST", "/api/select-folder", {"Host": f"127.0.0.1:{port}", "Origin": "https://192.168.31.100"})
            self.assertEqual((st_401, h401["access-control-allow-origin"], json.loads(b401)["deviceScope"]), (401, "https://192.168.31.100", "local_pc"))
            st_403, h403, b403 = raw_req("POST", "/api/select-folder", {"Host": f"127.0.0.1:{port}", "Origin": "https://192.168.31.100", "X-PCBackup-Companion-Token": "wrong"})
            self.assertEqual((st_403, h403["access-control-allow-origin"], json.loads(b403)["errorCode"]), (403, "https://192.168.31.100", "INVALID_COMPANION_TOKEN"))
            st_200, _, b200 = raw_req("POST", "/api/select-folder", {"Host": f"127.0.0.1:{port}", "Origin": "https://192.168.31.100", "X-PCBackup-Companion-Token": "pair-secret-2026"})
            self.assertEqual((st_200, json.loads(b200)["path"]), (200, r"D:\Workspace"))

            for method, path_raw, exp_st in (("OPTIONS", "/api/select-folder", 403), ("GET", "http://[::1/bad", 403)):
                st_m, _, _ = raw_req(method, "/api/select-folder" if method == "OPTIONS" else path_raw, {"Host": f"127.0.0.1:{port}", "Origin": "http://[::1" if method == "OPTIONS" else "https://nas.local:8443"})
                self.assertEqual(st_m, exp_st)

            t0 = time.monotonic()
            with socket.create_connection(("127.0.0.1", port), timeout=3.0) as s_evil:
                s_evil.sendall(f"POST /api/select-folder HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: https://evil.example\r\nContent-Length: 1024\r\n\r\n".encode("ascii"))
                r_evil = http.client.HTTPResponse(s_evil); r_evil.begin()
                self.assertEqual(r_evil.status, 403)
            self.assertLess(time.monotonic() - t0, 0.35)
        finally:
            comp.shutdown(); comp.server_close()

    def test_companion_token_file_and_symlink_validators(self) -> None:
        for bad_tok in ("short", "abc\ndef-123456", "abc\x00def-123456", "abc\x7fdef-123456"):
            with self.assertRaises(ValueError):
                comp_mod._validate_companion_token(bad_tok)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tf = root / "real.token"; tf.write_text("companion-real-secret-2026\n", encoding="utf-8")
            self.assertEqual(comp_mod._read_companion_token_file(tf), "companion-real-secret-2026")
            with mock.patch("hub.services.pcbackup_companion.os.lstat", return_value=os.stat_result((stat.S_IFLNK | 0o777, 1, 1, 1, 0, 0, 10, 0, 0, 0))):
                with self.assertRaises(ValueError):
                    comp_mod._read_companion_token_file(tf)
            with redirect_stderr(io.StringIO()), mock.patch.dict(os.environ, {"PCBACKUP_COMPANION_TOKEN": "tok\nbad"}, clear=False):
                with self.assertRaises(SystemExit):
                    comp_mod.main(["--port", "0", "--allow-origin", "https://nas.local"])

    def test_pcbackup_http_html_vs_api_csp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "nas/pool0/u10001/data").mkdir(parents=True)
            ui_dir = root / "ui"; ui_dir.mkdir(); (ui_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8")
            b_csp = PcBackupBackend(state_dir=root / "csp-st", pool_mount=root / "nas/pool0", owner_id="u10001")
            srv_csp = PcBackupHTTPServer(("127.0.0.1", 0), backend=b_csp, ui_dir=ui_dir, user_id="u10001", dev=True)
            threading.Thread(target=srv_csp.serve_forever, daemon=True).start()
            try:
                p_csp = srv_csp.server_address[1]
                with _NO_PROXY_OPEN(f"http://127.0.0.1:{p_csp}/", timeout=5) as rh:
                    self.assertEqual(rh.headers.get("Content-Security-Policy"), PCBACKUP_HTML_CSP)
                    self.assertIn(PCBACKUP_COMPANION_LOOPBACK_ORIGIN, rh.headers.get("Content-Security-Policy", ""))
                with _NO_PROXY_OPEN(f"http://127.0.0.1:{p_csp}/api/health", timeout=5) as ra:
                    self.assertEqual(ra.headers.get("Content-Security-Policy"), DEFAULT_CSP)
            finally:
                srv_csp.shutdown(); srv_csp.server_close()

    def test_unready_pool_and_507_free_space_reserve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_pool = root / "absent-pool"
            b_miss = PcBackupBackend(state_dir=root / "miss-st", pool_mount=missing_pool, owner_id="u10001")
            with self.assertRaises(SecurityBoundaryError) as ctx_m:
                b_miss.create_job(pc_name="PC", source_path=r"C:\D", nas_target_path="/nas/pool0/u10001/data/Dest")
            self.assertEqual((ctx_m.exception.code, ctx_m.exception.status, missing_pool.exists()), ("DATA_POOL_NOT_READY", 503, False))

            pool_mount = root / "nas" / "pool0"
            owner_root = pool_mount / "u10001"
            (owner_root / "data").mkdir(parents=True)
            os.chmod(pool_mount, 0o750); os.chmod(owner_root, 0o700)
            chmod_targets: list[Path] = []
            orig_chmod = os.chmod
            with mock.patch("hub.security.os.chmod", side_effect=lambda p, m, *a, **k: (chmod_targets.append(Path(p).resolve()), orig_chmod(p, m, *a, **k))[1]):
                b_res = PcBackupBackend(state_dir=root / "res-st", pool_mount=pool_mount, owner_id="u10001", free_space_reader=lambda _p: (100 * 1024**3, 128 * 1024**2), min_free_reserve_bytes=256 * 1024**2)
                sub_s = b_res.sandbox.ensure_staging_dir("115sync/acct/partials")
            self.assertNotIn(pool_mount.resolve(), chmod_targets)
            self.assertNotIn(owner_root.resolve(), chmod_targets)
            if os.name != "nt":
                self.assertEqual((stat.S_IMODE(os.lstat(owner_root).st_mode), stat.S_IMODE(os.lstat(sub_s).st_mode)), (0o700, 0o700))
            j_res = b_res.create_job(pc_name="PC", source_path=r"C:\D", nas_target_path="/nas/pool0/u10001/data/Resv")["id"]
            with self.assertRaises(SecurityBoundaryError) as ctx_507:
                b_res.plan_incremental_sync(job_id=j_res, files=[{"relPath": "big.bin", "size": 1024, "sha256": "a" * 64}])
            self.assertEqual((ctx_507.exception.code, ctx_507.exception.status), ("INSUFFICIENT_POOL_STORAGE", int(HTTPStatus.INSUFFICIENT_STORAGE)))

    def test_over_1mib_split_manifest_and_restart_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            empty_sha = hashlib.sha256(b"").hexdigest()
            lg_st = root / "lg-st"
            b_lg1 = PcBackupBackend(state_dir=lg_st, pool_mount=pool_mount, owner_id="u10001")
            j_lg = b_lg1.create_job(pc_name="Mono", source_path=r"D:\Mono", nas_target_path="/nas/pool0/u10001/data/Monorepo")["id"]
            mono_t = pool_mount / "u10001" / "data" / "Monorepo"
            prior_entries: dict[str, dict[str, object]] = {}
            long_seg = "pkg-" + "m" * 180
            for m_i in range(10):
                d = mono_t / f"{long_seg}-{m_i}"
                d.mkdir(parents=True, exist_ok=True)
                for f_i in range(260):
                    rel = f"{long_seg}-{m_i}/comp-{f_i:04d}-{'n' * 120}.tsx"
                    prior_entries[rel] = {"size": 0, "sha256": empty_sha}
                    (d / f"comp-{f_i:04d}-{'n' * 120}.tsx").touch()
            b_lg1._write_bounded_json(b_lg1._manifest_file(j_lg), prior_entries)
            self.assertGreater(b_lg1._manifest_file(j_lg).stat().st_size, 1024 * 1024)

            b_lg2 = PcBackupBackend(state_dir=lg_st, pool_mount=pool_mount, owner_id="u10001")
            add_p = b"fresh-code-bytes"
            man = [{"relPath": r, "size": m["size"], "sha256": m["sha256"]} for r, m in prior_entries.items()] + [{"relPath": "new.ts", "size": len(add_p), "sha256": hashlib.sha256(add_p).hexdigest()}]
            pl_lg = b_lg2.plan_incremental_sync(job_id=j_lg, files=man)
            self.assertEqual((len(pl_lg["unchangedPaths"]), pl_lg["uploadPaths"]), (2600, ["new.ts"]))
            b_lg2.upload_chunk(job_id=j_lg, session_id=pl_lg["sessionId"], rel_path="new.ts", offset=0, chunk_bytes=add_p[:8])
            b_lg3 = PcBackupBackend(state_dir=lg_st, pool_mount=pool_mount, owner_id="u10001")
            b_lg3.upload_chunk(job_id=j_lg, session_id=pl_lg["sessionId"], rel_path="new.ts", offset=8, chunk_bytes=add_p[8:])
            self.assertTrue(b_lg3.commit_incremental_sync(job_id=j_lg, session_id=pl_lg["sessionId"])["job"]["serverConfirmedCompleted"])
            b_lg3.mutate_job(job_id=j_lg, action="delete")
            self.assertFalse(b_lg3._manifest_file(j_lg).exists())

    def test_target_path_conflicts_job_pause_stale_session_and_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root / "conf-st", pool_mount=pool_mount, owner_id="u10001")
            j_a = b.create_job(pc_name="FinA", source_path=r"C:\A", nas_target_path="/nas/pool0/u10001/data/Vault/FinA")["id"]
            t_dir = pool_mount / "u10001" / "data" / "Vault" / "FinA"

            with self.subTest("target_path_overlap_and_foreign_path_type_conflicts"):
                for bad_tgt in ("/nas/pool0/u10001/data/Vault/FinA", "/nas/pool0/10001/data/Vault/FinA", "/nas/pool0/u10001/data/Vault", "/nas/pool0/u10001/data", "/nas/pool0/u10001/data/Vault/FinA/Sub"):
                    with self.assertRaises(SecurityBoundaryError) as ctx_ov:
                        b.create_job(pc_name="FinB", source_path=r"C:\B", nas_target_path=bad_tgt)
                    self.assertEqual(ctx_ov.exception.code, "TARGET_PATH_CONFLICT")

                (t_dir / "foreign_dir").mkdir(); (t_dir / "foreign_dir" / "x.txt").write_bytes(b"keep")
                (t_dir / "foreign_file").write_bytes(b"keep")
                for rel in ("foreign_dir", "foreign_file"):
                    with self.assertRaises(SecurityBoundaryError) as ctx_ft:
                        b.plan_incremental_sync(job_id=j_a, files=[{"relPath": rel, "size": 3, "sha256": hashlib.sha256(b"abc").hexdigest()}])
                    self.assertEqual(ctx_ft.exception.code, "PATH_TYPE_CONFLICT")

            tiny_b, large_a = b"ABC", b"A" * 150_000
            m_sl = [{"relPath": "tiny.txt", "size": 3, "sha256": hashlib.sha256(tiny_b).hexdigest()}, {"relPath": "large.bin", "size": len(large_a), "sha256": hashlib.sha256(large_a).hexdigest()}]
            p1 = b.plan_incremental_sync(job_id=j_a, files=m_sl)
            b.upload_chunk(job_id=j_a, session_id=p1["sessionId"], rel_path="tiny.txt", offset=0, chunk_bytes=tiny_b)
            b.mutate_job(job_id=j_a, action="pause")
            with self.assertRaises(SecurityBoundaryError) as ctx_p:
                b.commit_incremental_sync(job_id=j_a, session_id=p1["sessionId"])
            self.assertEqual(ctx_p.exception.code, "JOB_PAUSED")
            b.mutate_job(job_id=j_a, action="resume")
            b.upload_chunk(job_id=j_a, session_id=p1["sessionId"], rel_path="large.bin", offset=0, chunk_bytes=large_a)
            b.commit_incremental_sync(job_id=j_a, session_id=p1["sessionId"])

            with self.subTest("stale_session_and_post_plan_drift_detected"):
                pa = b.plan_incremental_sync(job_id=j_a, files=m_sl)
                new_tiny = b"XYZ"
                pb = b.plan_incremental_sync(job_id=j_a, files=[{"relPath": "tiny.txt", "size": 3, "sha256": hashlib.sha256(new_tiny).hexdigest()}, m_sl[1]])
                b.upload_chunk(job_id=j_a, session_id=pb["sessionId"], rel_path="tiny.txt", offset=0, chunk_bytes=new_tiny)
                b.commit_incremental_sync(job_id=j_a, session_id=pb["sessionId"])
                with self.assertRaises(SecurityBoundaryError) as ctx_st:
                    b.commit_incremental_sync(job_id=j_a, session_id=pa["sessionId"])
                self.assertEqual((ctx_st.exception.code, ctx_st.exception.status), ("STALE_BACKUP_SESSION", 409))

                (t_dir / "large.bin").write_bytes(b"X" * 150_000)
                p_det = b.plan_incremental_sync(job_id=j_a, files=[{"relPath": "tiny.txt", "size": 3, "sha256": hashlib.sha256(new_tiny).hexdigest()}, m_sl[1]])
                self.assertEqual(p_det["uploadPaths"], ["large.bin"])
                (t_dir / "tiny.txt").write_bytes(b"000")
                b.upload_chunk(job_id=j_a, session_id=p_det["sessionId"], rel_path="large.bin", offset=0, chunk_bytes=large_a)
                with self.assertRaises(SecurityBoundaryError) as ctx_dr:
                    b.commit_incremental_sync(job_id=j_a, session_id=p_det["sessionId"])
                self.assertEqual(ctx_dr.exception.code, "TARGET_DRIFT_DETECTED")

    def test_tombstone_file_dir_file_transitions_and_symlink_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root / "tomb-st", pool_mount=pool_mount, owner_id="u10001")
            jid = b.create_job(pc_name="Desk", source_path=r"D:\D", nas_target_path="/nas/pool0/u10001/data/TombDom")["id"]
            t_dir = pool_mount / "u10001" / "data" / "TombDom"
            foreign_del = t_dir / "report.del"

            rep_b, child_b = b"rep-v1", b"child-v1"
            p1 = b.plan_incremental_sync(job_id=jid, files=[{"relPath": "report", "size": len(rep_b), "sha256": hashlib.sha256(rep_b).hexdigest()}, {"relPath": "node", "size": len(rep_b), "sha256": hashlib.sha256(rep_b).hexdigest()}])
            for r, data in (("report", rep_b), ("node", rep_b)):
                b.upload_chunk(job_id=jid, session_id=p1["sessionId"], rel_path=r, offset=0, chunk_bytes=data)
            b.commit_incremental_sync(job_id=jid, session_id=p1["sessionId"])

            outside = root / "out.txt"; outside.write_bytes(b"secret")
            try:
                foreign_del.symlink_to(outside)
                has_sym = True
            except OSError:
                foreign_del.write_bytes(b"foreign-user-del")
                has_sym = False
            p2 = b.plan_incremental_sync(job_id=jid, files=[{"relPath": "node/c.txt", "size": len(child_b), "sha256": hashlib.sha256(child_b).hexdigest()}])
            b.upload_chunk(job_id=jid, session_id=p2["sessionId"], rel_path="node/c.txt", offset=0, chunk_bytes=child_b)
            b.commit_incremental_sync(job_id=jid, session_id=p2["sessionId"])
            self.assertEqual(((t_dir / "node/c.txt").read_bytes(), (t_dir / "node.del").read_bytes()), (child_b, rep_b))
            if has_sym:
                self.assertEqual(outside.read_bytes(), b"secret"); foreign_del.unlink()
            else:
                self.assertEqual(foreign_del.read_bytes(), b"foreign-user-del")

            p3 = b.plan_incremental_sync(job_id=jid, files=[{"relPath": "node", "size": 3, "sha256": hashlib.sha256(b"col").hexdigest()}])
            b.upload_chunk(job_id=jid, session_id=p3["sessionId"], rel_path="node", offset=0, chunk_bytes=b"col")
            b.commit_incremental_sync(job_id=jid, session_id=p3["sessionId"])
            self.assertTrue((t_dir / "node").is_file() and (t_dir / "node.dir.del/c.txt.del").read_bytes() == child_b)

    def test_offline_pool_delete_reclaims_staging_and_commit_in_progress_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            mounted = [True]
            b = PcBackupBackend(state_dir=root / "tomb-st", pool_mount=pool_mount, owner_id="u10001", require_pool_mount=True, mount_checker=lambda _p: mounted[0])

            with self.subTest("offline_pool_delete_reclaims_staging_parts_on_remount"):
                jid2 = b.create_job(pc_name="Mob", source_path=r"C:\M", nas_target_path="/nas/pool0/u10001/data/MobSync")["id"]
                s_off = b.plan_incremental_sync(job_id=jid2, files=[{"relPath": "v.mp4", "size": 20, "sha256": "a" * 64}])["sessionId"]
                b.upload_chunk(job_id=jid2, session_id=s_off, rel_path="v.mp4", offset=0, chunk_bytes=b"part-chunk")
                stg_dir = pool_mount / "u10001/data/MobSync/.xiaomi-pcbackup-staging" / s_off
                mounted[0] = False
                b.mutate_job(job_id=jid2, action="delete")
                self.assertTrue(stg_dir.exists())
                mounted[0] = True
                b_rem = PcBackupBackend(state_dir=root / "tomb-st", pool_mount=pool_mount, owner_id="u10001", require_pool_mount=True, mount_checker=lambda _p: True)
                self.assertFalse(stg_dir.exists())

            with self.subTest("commit_in_progress_rejects_late_chunk_with_409"):
                jid3 = b.create_job(pc_name="Guard", source_path=r"C:\G", nas_target_path="/nas/pool0/u10001/data/GuardSync")["id"]
                p_g = b.plan_incremental_sync(job_id=jid3, files=[{"relPath": "a.txt", "size": 3, "sha256": hashlib.sha256(b"aaa").hexdigest()}, {"relPath": "b.txt", "size": 3, "sha256": hashlib.sha256(b"bbb").hexdigest()}])["sessionId"]
                b.upload_chunk(job_id=jid3, session_id=p_g, rel_path="a.txt", offset=0, chunk_bytes=b"aaa")
                b.upload_chunk(job_id=jid3, session_id=p_g, rel_path="b.txt", offset=0, chunk_bytes=b"bbb")
                orig_r, cnt = b._stream_atomic_replace, [0]
                with mock.patch.object(b, "_stream_atomic_replace", side_effect=lambda *a, **k: (cnt.__setitem__(0, cnt[0] + 1), (_ for _ in ()).throw(OSError("disk")) if cnt[0] == 2 else orig_r(*a, **k))[1]):
                    with self.assertRaises(OSError):
                        b.commit_incremental_sync(job_id=jid3, session_id=p_g)
                with self.assertRaises(SecurityBoundaryError) as ctx_cg:
                    b.upload_chunk(job_id=jid3, session_id=p_g, rel_path="a.txt", offset=3, chunk_bytes=b"")
                self.assertEqual((ctx_cg.exception.code, ctx_cg.exception.status), ("COMMIT_IN_PROGRESS", 409))
                self.assertTrue(b.commit_incremental_sync(job_id=jid3, session_id=p_g)["ok"])

    def test_enospc_mid_commit_preserves_published_files_and_retries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            st_a = root / "enospc-st"
            b1 = PcBackupBackend(state_dir=st_a, pool_mount=pool_mount, owner_id="u10001")
            ja = b1.create_job(pc_name="E", source_path=r"C:\E", nas_target_path="/nas/pool0/u10001/data/E1")["id"]
            ba, bb = b"file-a", b"file-b"
            pa = b1.plan_incremental_sync(job_id=ja, files=[{"relPath": "a.txt", "size": len(ba), "sha256": hashlib.sha256(ba).hexdigest()}, {"relPath": "b.txt", "size": len(bb), "sha256": hashlib.sha256(bb).hexdigest()}])["sessionId"]
            b1.upload_chunk(job_id=ja, session_id=pa, rel_path="a.txt", offset=0, chunk_bytes=ba)
            b1.upload_chunk(job_id=ja, session_id=pa, rel_path="b.txt", offset=0, chunk_bytes=bb)
            orig_r, hit = PcBackupBackend._stream_atomic_replace, [False]
            with (
                mock.patch.object(b1, "_stream_atomic_replace", side_effect=lambda p, d, s, h: (hit.__setitem__(0, True), (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")))[1] if d.name == "b.txt" else orig_r(p, d, s, h)),
                mock.patch.object(b1, "_write_bounded_json", side_effect=lambda p, d: (_ for _ in ()).throw(OSError(errno.ENOSPC, "jfull")) if hit[0] else PcBackupBackend._write_bounded_json(p, d)),
            ):
                with self.assertRaises(OSError):
                    b1.commit_incremental_sync(job_id=ja, session_id=pa)
            self.assertEqual((pool_mount / "u10001/data/E1/a.txt").read_bytes(), ba)
            b1_r = PcBackupBackend(state_dir=st_a, pool_mount=pool_mount, owner_id="u10001")
            self.assertTrue(b1_r.commit_incremental_sync(job_id=ja, session_id=pa)["job"]["serverConfirmedCompleted"])

    def test_equal_length_128kib_update_retries_past_eio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            st_a = root / "eq-st"
            b = PcBackupBackend(state_dir=st_a, pool_mount=pool_mount, owner_id="u10001")
            ja = b.create_job(pc_name="Eq", source_path=r"C:\Eq", nas_target_path="/nas/pool0/u10001/data/Eq1")["id"]
            old_big, new_big = b"O" * (128 * 1024), b"N" * (128 * 1024)
            p_b1 = b.plan_incremental_sync(job_id=ja, files=[{"relPath": "big.bin", "size": len(old_big), "sha256": hashlib.sha256(old_big).hexdigest()}])["sessionId"]
            b.upload_chunk(job_id=ja, session_id=p_b1, rel_path="big.bin", offset=0, chunk_bytes=old_big)
            b.commit_incremental_sync(job_id=ja, session_id=p_b1)
            time.sleep(0.25)
            p_b2 = b.plan_incremental_sync(job_id=ja, files=[{"relPath": "big.bin", "size": len(new_big), "sha256": hashlib.sha256(new_big).hexdigest()}])["sessionId"]
            b.upload_chunk(job_id=ja, session_id=p_b2, rel_path="big.bin", offset=0, chunk_bytes=new_big)
            with mock.patch.object(b, "_stream_atomic_replace", side_effect=OSError(errno.ENOSPC, "full")):
                with self.assertRaises(OSError):
                    b.commit_incremental_sync(job_id=ja, session_id=p_b2)
            orig_os_replace, fail_eio = os.replace, [True]
            with mock.patch("hub.services.pcbackup_service.os.replace", side_effect=lambda s, d: (_ for _ in ()).throw(OSError(errno.EIO, "eio")) if (fail_eio[0] and not fail_eio.__setitem__(0, False) and str(d).endswith("big.bin")) else orig_os_replace(s, d)):
                with self.assertRaises(OSError):
                    PcBackupBackend(state_dir=st_a, pool_mount=pool_mount, owner_id="u10001").commit_incremental_sync(job_id=ja, session_id=p_b2)
            self.assertTrue(PcBackupBackend(state_dir=st_a, pool_mount=pool_mount, owner_id="u10001").commit_incremental_sync(job_id=ja, session_id=p_b2)["job"]["serverConfirmedCompleted"])
            self.assertEqual((pool_mount / "u10001/data/Eq1/big.bin").read_bytes(), new_big)

    def test_split_commit_journal_cap_and_ghost_session_sweep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            st_j = root / "split-j-st"
            bj = PcBackupBackend(state_dir=st_j, pool_mount=pool_mount, owner_id="u10001")
            jj = bj.create_job(pc_name="SJ", source_path=r"C:\SJ", nas_target_path="/nas/pool0/u10001/data/SplitJ")["id"]
            init_24 = [{"relPath": f"dir/i_{i:02d}.txt", "size": 4, "sha256": hashlib.sha256(b"abcd").hexdigest()} for i in range(24)]
            pj = bj.plan_incremental_sync(job_id=jj, files=init_24)["sessionId"]
            for it in init_24:
                bj.upload_chunk(job_id=jj, session_id=pj, rel_path=it["relPath"], offset=0, chunk_bytes=b"abcd")
            bj.commit_incremental_sync(job_id=jj, session_id=pj)

            p_del = bj.plan_incremental_sync(job_id=jj, files=[{"relPath": "dir/final.txt", "size": 3, "sha256": hashlib.sha256(b"fin").hexdigest()}])["sessionId"]
            bj.upload_chunk(job_id=jj, session_id=p_del, rel_path="dir/final.txt", offset=0, chunk_bytes=b"fin")
            with mock.patch.object(bj, "_write_commit_journal_json", side_effect=OSError(errno.ENOSPC, "full")):
                with self.assertRaises(OSError):
                    bj.commit_incremental_sync(job_id=jj, session_id=p_del)
            self.assertFalse(bj._sessions[p_del].get("commitStarted", False))

            orig_r, cw = PcBackupBackend._stream_atomic_replace, [0]
            with (
                mock.patch.object(PcBackupBackend, "MAX_STATE_JSON_BYTES", 4096),
                mock.patch.object(PcBackupBackend, "MAX_COMMIT_JOURNAL_BYTES", 32768),
                mock.patch.object(bj, "_stream_atomic_replace", side_effect=lambda p, d, s, h: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")) if d.name == "final.txt" else orig_r(p, d, s, h)),
                mock.patch.object(bj, "_write_commit_journal_json", side_effect=lambda p, d: (cw.__setitem__(0, cw[0] + 1), (_ for _ in ()).throw(SecurityBoundaryError("MANIFEST_TOO_LARGE", "big", 400)) if cw[0] >= 2 else PcBackupBackend._write_commit_journal_json(p, d))[1]),
            ):
                with self.assertRaises(OSError):
                    bj.commit_incremental_sync(job_id=jj, session_id=p_del)
            self.assertTrue(bj._session_commit_file(p_del).exists())
            with mock.patch.object(PcBackupBackend, "MAX_STATE_JSON_BYTES", 4096), mock.patch.object(PcBackupBackend, "MAX_COMMIT_JOURNAL_BYTES", 32768):
                self.assertTrue(PcBackupBackend(state_dir=st_j, pool_mount=pool_mount, owner_id="u10001").commit_incremental_sync(job_id=jj, session_id=p_del)["job"]["serverConfirmedCompleted"])

            with mock.patch.object(bj, "_persist_locked", side_effect=OSError(errno.ENOSPC, "full")):
                with self.assertRaises(OSError):
                    bj.create_job(pc_name="Ghost", source_path=r"C:\G", nas_target_path="/nas/pool0/u10001/data/Ghost")
                with self.assertRaises(OSError):
                    bj.mutate_job(job_id=jj, action="delete")
            ghost_sid = "sync-ghost00000001"
            atomic_write_private_json(bj._session_plan_file(ghost_sid), {"sessionId": ghost_sid, "jobId": jj, "baseGeneration": 0, "uploadPaths": ["g.bin"], "deletedPaths": [], "totalBytes": 4, "targetManifest": {}}, mode=0o600)
            atomic_write_private_json(bj._session_offsets_file(ghost_sid), {"g.bin": 0}, mode=0o600)
            (bj._pool_staging_root() / ghost_sid).mkdir(parents=True, exist_ok=True)
            bj_swept = PcBackupBackend(state_dir=st_j, pool_mount=pool_mount, owner_id="u10001")
            self.assertFalse(bj_swept._session_plan_file(ghost_sid).exists())

    def test_boundary_spaces_name_max_and_hw04_target_local_staging(self) -> None:
        self.assertEqual((validate_backup_rel_path(" report.txt"), validate_backup_rel_path("report.txt "), validate_backup_rel_path("sub / report.txt")), (" report.txt", "report.txt ", "sub / report.txt"))
        for bad_rel in (None, "", "a//b", "a/./b", "a/b/", "a.del/b.txt", " /../a", ".xiaomi-pcbackup-staging/evil.txt", "sub/.xiaomi-pcbackup-staging/x"):
            with self.assertRaises(SecurityBoundaryError):
                validate_backup_rel_path(bad_rel)  # type: ignore[arg-type]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root / "hw04-st", pool_mount=pool_mount, owner_id="u10001")
            jid = b.create_job(pc_name="ThinkPad", source_path=r"D:\Docs", nas_target_path="/nas/pool0/u10001/data/WorkDocs", schedule="manual")["id"]
            t_root = pool_mount / "u10001" / "data" / "WorkDocs"
            stg_root = t_root / ".xiaomi-pcbackup-staging"

            b.list_jobs(); self.assertFalse(stg_root.exists())
            with self.assertRaises(SecurityBoundaryError) as ctx_dup:
                b.plan_incremental_sync(job_id=jid, files=[{"relPath": "a/b.txt", "size": 1, "sha256": hashlib.sha256(b"1").hexdigest()}, {"relPath": "a\\b.txt", "size": 1, "sha256": hashlib.sha256(b"2").hexdigest()}])
            self.assertEqual(ctx_dup.exception.code, "DUPLICATE_REL_PATH")

            long_253 = "y" * 249 + ".bin"
            long_dir_c = "d" * 250 + "/i.txt"
            pay_s, pay_l, pay_d = b"spaced", b"long253", b"nested"
            files = [
                {"relPath": " report.txt", "size": len(pay_s), "sha256": hashlib.sha256(pay_s).hexdigest()},
                {"relPath": long_253, "size": len(pay_l), "sha256": hashlib.sha256(pay_l).hexdigest()},
                {"relPath": long_dir_c, "size": len(pay_d), "sha256": hashlib.sha256(pay_d).hexdigest()},
            ]
            p1 = b.plan_incremental_sync(job_id=jid, files=files)
            self.assertFalse(stg_root.exists())
            for r, data in ((" report.txt", pay_s), (long_253, pay_l), (long_dir_c, pay_d)):
                b.upload_chunk(job_id=jid, session_id=p1["sessionId"], rel_path=r, offset=0, chunk_bytes=data)
            self.assertTrue((stg_root / p1["sessionId"]).is_dir())
            self.assertFalse(any(".xiaomi-pcbackup-staging" in d for d in b.sandbox.list_directories("/nas/pool0/u10001/data/WorkDocs")))
            self.assertEqual(_collect_local_regular_files(pool_mount / "u10001" / "data"), [])

            b.commit_incremental_sync(job_id=jid, session_id=p1["sessionId"])
            self.assertFalse(stg_root.exists())
            self.assertEqual((t_root / " report.txt").read_bytes(), pay_s)

            p2 = b.plan_incremental_sync(job_id=jid, files=[files[0], {"relPath": "d" * 250, "size": 2, "sha256": hashlib.sha256(b"ok").hexdigest()}])
            b.upload_chunk(job_id=jid, session_id=p2["sessionId"], rel_path="d" * 250, offset=0, chunk_bytes=b"ok")
            b.commit_incremental_sync(job_id=jid, session_id=p2["sessionId"])
            self.assertLessEqual(len(Path(b._tombstones[jid]["files"][long_253]["path"]).name.encode("utf-8")), 255)
            p_emp = b.plan_incremental_sync(job_id=jid, files=[files[0], {"relPath": "d" * 250, "size": 2, "sha256": hashlib.sha256(b"ok").hexdigest()}, {"relPath": "zero.txt", "size": 0, "sha256": hashlib.sha256(b"").hexdigest()}])
            self.assertFalse(stg_root.exists())
            b.commit_incremental_sync(job_id=jid, session_id=p_emp["sessionId"])
            self.assertTrue((t_root / "zero.txt").is_file() and not stg_root.exists())


if __name__ == "__main__":
    unittest.main()
