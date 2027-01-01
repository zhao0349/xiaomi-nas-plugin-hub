"""First-party pcbackup NAS incremental engine, scoped companion auth, and resumable batch tests."""

from __future__ import annotations

import base64
import contextlib
import errno
import hashlib
import json
import os
import shutil
import stat
import tempfile
import threading
import time
import tracemalloc
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from pathlib import Path
from typing import Any
from unittest import mock

from hub import native_entry
from hub.security import DEFAULT_CSP, SecurityBoundaryError, atomic_write_private_json
from hub.services import pcbackup_service
from hub.services.pcbackup_service import (
    PcBackupBackend,
    PcBackupHTTPServer,
    _resolve_companion_release_manifest_path,
    validate_backup_rel_path,
)
from tests._helpers import start_test_server

_NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open

_INTERNAL_STAGING_DIR_NAMES = frozenset({
    ".xiaomi-plugin-hub-staging",
    ".xiaomi-pcbackup-staging",
    ".pcbackup-staging",
    ".webdav-history",
})


def _raise_walk_error(err: OSError) -> None:
    raise err


def _list_regular_files_excluding_staging(root_dir: Path) -> list[str]:
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root_dir, onerror=_raise_walk_error):
        dirnames[:] = sorted(d for d in dirnames if d not in _INTERNAL_STAGING_DIR_NAMES)
        for name in sorted(filenames):
            candidate = Path(dirpath) / name
            if stat.S_ISREG(os.lstat(candidate).st_mode):
                found.append(candidate.relative_to(root_dir).as_posix())
    return found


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

            cert_fp = hashlib.sha256(b"test-lan-cert-der-material").hexdigest()
            srv = PcBackupHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
                lan_tls_cert_sha256=cert_fp,
                lan_tls_port=18443,
            )
            start_test_server(srv)
            try:
                base, get_headers, headers = _bootstrap_http_tokens(srv.server_address[1])
                for endpoint in ("index.html", "api/health"):
                    request = urllib.request.Request(f"{base}/{endpoint}", headers={
                        **get_headers, "X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.pc",
                    })
                    with _NO_PROXY_OPEN(request, timeout=5) as response:
                        policy = response.headers["Content-Security-Policy"]
                        self.assertEqual(policy, DEFAULT_CSP)
                st_sel, body_sel = _http_post_json(f"{base}/api/select-folder", {}, headers)
                self.assertEqual((st_sel, body_sel["deviceScope"]), (403, "nas"))

                st_pair, pair_doc = _http_post_json(
                    f"{base}/api/companion/pairings",
                    {"nasUrl": "https://127.0.0.1:18443", "label": "Studio-WS"},
                    headers,
                )
                self.assertEqual((st_pair, pair_doc["ok"]), (200, True))
                raw_bundle = pair_doc["pairingBundle"]
                self.assertTrue(raw_bundle.startswith("XMHUB-PAIR-V1:"))
                b64_part = raw_bundle.split(":", 1)[1]
                b64_part += "=" * (-len(b64_part) % 4)
                bundle_json = json.loads(base64.urlsafe_b64decode(b64_part).decode("utf-8"))
                self.assertEqual(bundle_json["certSha256"], cert_fp)

                st_ex, ex_doc = _http_post_json(
                    f"{base}/api/companion/exchange",
                    {
                        "pairCode": bundle_json["pairCode"],
                        "deviceName": "Studio-WS",
                        "clientVersion": "0.1.0",
                        "protocolVersion": 1,
                        "authorizedSources": [
                            {
                                "sourceId": "src-studio-01",
                                "displayName": "Studio",
                                "displayPath": r"D:\Studio",
                                "available": True,
                            }
                        ],
                    },
                    {},
                )
                self.assertEqual((st_ex, ex_doc["ok"]), (200, True))
                comp_hdrs = {"Authorization": f"Bearer {ex_doc['deviceToken']}"}

                job = _http_post_json(
                    f"{base}/api/jobs",
                    {
                        "deviceId": ex_doc["deviceId"],
                        "sourceId": "src-studio-01",
                        "nasTargetPath": "/nas/pool0/u10001/data/WorkArchive",
                        "schedule": "6h",
                    },
                    headers,
                )[1]["job"]
                jid = job["id"]
                with _NO_PROXY_OPEN(urllib.request.Request(f"{base}/api/companion/jobs", headers=comp_hdrs), timeout=5) as r_cj:
                    cj_doc = json.loads(r_cj.read().decode("utf-8"))
                    self.assertEqual((r_cj.status, len(cj_doc["jobs"]), cj_doc["jobs"][0]["id"]), (200, 1, jid))

                fa, fb, fc = b"alpha-doc-v1" * 20, b"beta-old-draft", b"gamma-added-v2"
                m_r1 = [{"relPath": "docs/arch.md", "size": len(fa), "sha256": hashlib.sha256(fa).hexdigest()}, {"relPath": "drafts/legacy.txt", "size": len(fb), "sha256": hashlib.sha256(fb).hexdigest()}]
                _, plan1 = _http_post_json(f"{base}/api/jobs/plan", {"jobId": jid, "files": m_r1}, comp_hdrs)
                s1, mid = plan1["sessionId"], len(fa) // 2
                for rel, off, chk in (("docs/arch.md", 0, fa[:mid]), ("docs/arch.md", mid, fa[mid:]), ("drafts/legacy.txt", 0, fb)):
                    _, last_c = _http_post_json(f"{base}/api/jobs/chunk", {"jobId": jid, "sessionId": s1, "relPath": rel, "offset": off, "dataBase64": base64.b64encode(chk).decode("ascii")}, comp_hdrs)
                self.assertEqual((last_c["job"]["percent"], last_c["job"]["status"], last_c["job"]["serverConfirmedCompleted"]), (100, "confirming", False))
                report_url = f"{base}/api/companion/job-state"
                complete = {"jobId": jid, "phase": "completed"}
                self.assertEqual(_http_post_json(report_url, complete, comp_hdrs)[1]["errorCode"], "COMMIT_REQUIRED")
                action_url = f"{base}/api/jobs/action"
                self.assertEqual(_http_post_json(action_url, {"jobId": jid, "action": "pause"}, headers)[0], 200)
                self.assertEqual(_http_post_json(report_url, complete, comp_hdrs)[1]["errorCode"], "JOB_PAUSED")
                local_resume = {"jobId": jid, "phase": "queued", "localPaused": False}
                paused_job = _http_post_json(report_url, local_resume, comp_hdrs)[1]["job"]
                self.assertEqual((paused_job["status"], paused_job["phase"]), ("paused", "paused"))
                self.assertEqual(_http_post_json(action_url, {"jobId": jid, "action": "resume"}, headers)[0], 200)

                cm1 = _http_post_json(f"{base}/api/jobs/commit", {"jobId": jid, "sessionId": s1}, comp_hdrs)[1]
                self.assertEqual((cm1["job"]["status"], cm1["job"]["serverConfirmedCompleted"], cm1["manifestGeneration"]), ("completed", True, 1))
                self.assertTrue(_http_post_json(f"{base}/api/jobs/commit", {"jobId": jid, "sessionId": s1}, comp_hdrs)[1]["idempotentReplay"])
                self.assertEqual(_http_post_json(report_url, complete, comp_hdrs)[0], 200)
                self.assertEqual(_http_post_json(report_url, {**complete, "runId": "next-run"}, comp_hdrs)[1]["errorCode"], "COMMIT_REQUIRED")

                target = pool_mount / "u10001" / "data" / "WorkArchive"
                self.assertEqual((target / "docs/arch.md").read_bytes(), fa)

                _, plan2 = _http_post_json(f"{base}/api/jobs/plan", {"jobId": jid, "files": [m_r1[0], {"relPath": "notes/log.txt", "size": len(fc), "sha256": hashlib.sha256(fc).hexdigest()}]}, comp_hdrs)
                self.assertEqual((plan2["unchangedPaths"], plan2["uploadPaths"], plan2["deletedPaths"]), (["docs/arch.md"], ["notes/log.txt"], ["drafts/legacy.txt"]))
                _http_post_json(f"{base}/api/jobs/chunk", {"jobId": jid, "sessionId": plan2["sessionId"], "relPath": "notes/log.txt", "offset": 0, "dataBase64": base64.b64encode(fc).decode("ascii")}, comp_hdrs)
                _http_post_json(f"{base}/api/jobs/commit", {"jobId": jid, "sessionId": plan2["sessionId"]}, comp_hdrs)
                self.assertEqual(((target / "drafts/legacy.txt.del").read_bytes(), (target / "notes/log.txt").read_bytes()), (fb, fc))
                self.assertEqual(_get_status := json.loads(_NO_PROXY_OPEN(urllib.request.Request(f"{base}/api/status", headers=get_headers), timeout=5).read().decode("utf-8"))["lanTlsCertSha256"], cert_fp)
                self.assertNotEqual(_get_status, "")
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
            # Use valid UTF-8 paths to cross the byte limit with fewer real files.
            segment = "目" * 80
            directory = mono_t / segment / segment / segment
            directory.mkdir(parents=True)
            for index in range(1024):
                path = directory / f"{'件' * 80}-{index:04d}.tsx"
                path.touch()
                prior_entries[path.relative_to(mono_t).as_posix()] = {"size": 0, "sha256": empty_sha}
            b_lg1._write_bounded_json(b_lg1._manifest_file(j_lg), prior_entries)
            self.assertGreater(b_lg1._manifest_file(j_lg).stat().st_size, 1024 * 1024)

            b_lg2 = PcBackupBackend(state_dir=lg_st, pool_mount=pool_mount, owner_id="u10001")
            add_p = b"fresh-code-bytes"
            man = [{"relPath": r, "size": m["size"], "sha256": m["sha256"]} for r, m in prior_entries.items()] + [{"relPath": "new.ts", "size": len(add_p), "sha256": hashlib.sha256(add_p).hexdigest()}]
            pl_lg = b_lg2.plan_incremental_sync(job_id=j_lg, files=man)
            self.assertEqual((set(pl_lg["unchangedPaths"]), pl_lg["uploadPaths"]), (set(prior_entries), ["new.ts"]))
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

    def test_batch_mode_file_to_dir_transitions_tombstone_prune_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            st_dir = root / "batch-f2d-st"
            b = PcBackupBackend(state_dir=st_dir, pool_mount=pool_mount, owner_id="u10001")
            jid = b.create_job(pc_name="BatchPC", source_path=r"D:\B", nas_target_path="/nas/pool0/u10001/data/BatchDom")["id"]
            t_dir = pool_mount / "u10001" / "data" / "BatchDom"

            def _entry(rel: str, data: bytes) -> dict[str, Any]:
                return {"relPath": rel, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

            v1, v2, v3, v4 = b"report-v1", b"report-v2-child", b"report-v3-sibling", b"report-v4-file"
            p1 = b.plan_incremental_sync(
                job_id=jid,
                files=[_entry("report", v1), _entry("edited", v1), _entry("mid_edit", v1), _entry("crash_node", v1)],
                mode="batch",
            )
            for rel in ("report", "edited", "mid_edit", "crash_node"):
                b.upload_chunk(job_id=jid, session_id=p1["sessionId"], rel_path=rel, offset=0, chunk_bytes=v1)
            b.commit_incremental_sync(job_id=jid, session_id=p1["sessionId"])

            # 1. Owned file -> dir transition in batch mode archives ancestor to .del and prunes manifest.
            p2 = b.plan_incremental_sync(job_id=jid, files=[_entry("report/v2.txt", v2)], mode="batch")
            self.assertEqual(p2["deletedPaths"], [])
            self.assertEqual(p2["uploadPaths"], ["report/v2.txt"])
            b.upload_chunk(job_id=jid, session_id=p2["sessionId"], rel_path="report/v2.txt", offset=0, chunk_bytes=v2)
            b.commit_incremental_sync(job_id=jid, session_id=p2["sessionId"])
            self.assertEqual((t_dir / "report/v2.txt").read_bytes(), v2)
            self.assertEqual((t_dir / "report.del").read_bytes(), v1)

            reloaded = PcBackupBackend(state_dir=st_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertNotIn("report", reloaded._manifests[jid])
            self.assertIn("report/v2.txt", reloaded._manifests[jid])
            self.assertEqual(reloaded._tombstones[jid]["files"]["report"]["path"], "report.del")

            # 2. Repeated batch syncs and dir -> file round-trip succeed cleanly.
            p3 = reloaded.plan_incremental_sync(
                job_id=jid,
                files=[_entry("report/v2.txt", v2), _entry("report/v3.txt", v3)],
                mode="batch",
            )
            self.assertEqual(p3["uploadPaths"], ["report/v3.txt"])
            reloaded.upload_chunk(job_id=jid, session_id=p3["sessionId"], rel_path="report/v3.txt", offset=0, chunk_bytes=v3)
            reloaded.commit_incremental_sync(job_id=jid, session_id=p3["sessionId"])
            self.assertEqual((t_dir / "report/v3.txt").read_bytes(), v3)

            p4 = reloaded.plan_incremental_sync(job_id=jid, files=[_entry("report", v4)], mode="batch")
            reloaded.upload_chunk(job_id=jid, session_id=p4["sessionId"], rel_path="report", offset=0, chunk_bytes=v4)
            reloaded.commit_incremental_sync(job_id=jid, session_id=p4["sessionId"])
            self.assertEqual((t_dir / "report").read_bytes(), v4)
            self.assertEqual((t_dir / "report.dir.del/v2.txt").read_bytes(), v2)
            self.assertFalse((t_dir / "report.del").exists())

            # 3. Foreign, externally modified, and symlink ancestor files are rejected.
            (t_dir / "foreign").write_bytes(b"foreign-local")
            with self.assertRaises(SecurityBoundaryError) as ctx_for:
                reloaded.plan_incremental_sync(job_id=jid, files=[_entry("foreign/a.txt", v2)], mode="batch")
            self.assertEqual((ctx_for.exception.code, ctx_for.exception.status), ("PATH_TYPE_CONFLICT", 409))
            self.assertEqual((t_dir / "foreign").read_bytes(), b"foreign-local")

            (t_dir / "edited").write_bytes(b"nas-user-edit")
            with self.assertRaises(SecurityBoundaryError) as ctx_ed:
                reloaded.plan_incremental_sync(job_id=jid, files=[_entry("edited/a.txt", v2)], mode="batch")
            self.assertEqual((ctx_ed.exception.code, ctx_ed.exception.status), ("PATH_TYPE_CONFLICT", 409))
            self.assertEqual((t_dir / "edited").read_bytes(), b"nas-user-edit")

            p_mid = reloaded.plan_incremental_sync(job_id=jid, files=[_entry("mid_edit/a.txt", v2)], mode="batch")
            reloaded.upload_chunk(job_id=jid, session_id=p_mid["sessionId"], rel_path="mid_edit/a.txt", offset=0, chunk_bytes=v2)
            (t_dir / "mid_edit").write_bytes(b"nas-mid-edit")
            with self.assertRaises(SecurityBoundaryError) as ctx_mid:
                reloaded.commit_incremental_sync(job_id=jid, session_id=p_mid["sessionId"])
            self.assertEqual((ctx_mid.exception.code, ctx_mid.exception.status), ("PATH_TYPE_CONFLICT", 409))
            self.assertEqual((t_dir / "mid_edit").read_bytes(), b"nas-mid-edit")

            outside = root / "outside-dir"
            outside.mkdir()
            try:
                (t_dir / "sym_anc").symlink_to(outside)
                has_sym = True
            except OSError:
                has_sym = False
            if has_sym:
                with self.assertRaises(SecurityBoundaryError) as ctx_sym:
                    reloaded.plan_incremental_sync(job_id=jid, files=[_entry("sym_anc/a.txt", v2)], mode="batch")
                self.assertEqual(ctx_sym.exception.code, "SYMLINK_TARGET_DENIED")

            # 4. Crash after Step 2 archives the ancestor file retries idempotently after restart.
            p_cr = reloaded.plan_incremental_sync(job_id=jid, files=[_entry("crash_node/child.txt", v2)], mode="batch")
            reloaded.upload_chunk(job_id=jid, session_id=p_cr["sessionId"], rel_path="crash_node/child.txt", offset=0, chunk_bytes=v2)
            with mock.patch.object(
                reloaded,
                "_stream_atomic_replace",
                side_effect=OSError(errno.ENOSPC, "disk full"),
            ):
                with self.assertRaises(OSError):
                    reloaded.commit_incremental_sync(job_id=jid, session_id=p_cr["sessionId"])
            self.assertEqual((t_dir / "crash_node.del").read_bytes(), v1)
            restarted = PcBackupBackend(state_dir=st_dir, pool_mount=pool_mount, owner_id="u10001")
            res_cr = restarted.commit_incremental_sync(job_id=jid, session_id=p_cr["sessionId"])
            self.assertTrue(res_cr["ok"])
            self.assertEqual((t_dir / "crash_node/child.txt").read_bytes(), v2)
            self.assertEqual((t_dir / "crash_node.del").read_bytes(), v1)
            self.assertNotIn("crash_node", restarted._manifests[jid])
            self.assertIn("crash_node/child.txt", restarted._manifests[jid])

    def test_batch_mode_file_to_dir_versioning_on_and_off_repeat_sync_and_retry(self) -> None:
        def _entry(rel: str, data: bytes) -> dict[str, Any]:
            return {"relPath": rel, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

        v1 = b"ancestor-report-v1"
        v2 = b"child-report-v2"
        v2b = b"child-report-v2-edited"
        v3 = b"child-report-v3-sibling"
        c1 = b"crash-ancestor-v1"
        c2 = b"crash-child-v2"

        for mode_label, retention_policy in (
            ("off", {"mode": "off"}),
            ("count", {"mode": "count", "maxVersions": 5}),
        ):
            with self.subTest(retention_mode=mode_label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pool_mount = root / "nas" / "pool0"
                (pool_mount / "u10001" / "data").mkdir(parents=True)
                st_dir = root / f"batch-f2d-ver-{mode_label}"
                b = PcBackupBackend(state_dir=st_dir, pool_mount=pool_mount, owner_id="u10001")
                jid = b.create_job(
                    pc_name=f"BatchVerPC-{mode_label}",
                    source_path=r"D:\BatchVer",
                    nas_target_path=f"/nas/pool0/u10001/data/BatchVer-{mode_label}",
                    retention_policy=retention_policy,
                )["id"]
                t_dir = pool_mount / "u10001" / "data" / f"BatchVer-{mode_label}"
                versions_dir = t_dir / ".xiaomi-pcbackup-versions"
                ver_on = mode_label != "off"

                # Initial batch commit with two regular files that will transition to directories.
                p1 = b.plan_incremental_sync(
                    job_id=jid,
                    files=[_entry("report", v1), _entry("crash_node", c1)],
                    mode="batch",
                )
                b.upload_chunk(job_id=jid, session_id=p1["sessionId"], rel_path="report", offset=0, chunk_bytes=v1)
                b.upload_chunk(job_id=jid, session_id=p1["sessionId"], rel_path="crash_node", offset=0, chunk_bytes=c1)
                b.commit_incremental_sync(job_id=jid, session_id=p1["sessionId"])

                # 1. File -> Dir transition in batch mode.
                p2 = b.plan_incremental_sync(job_id=jid, files=[_entry("report/v2.txt", v2)], mode="batch")
                self.assertEqual(p2["deletedPaths"], [])
                self.assertEqual(p2["uploadPaths"], ["report/v2.txt"])
                b.upload_chunk(job_id=jid, session_id=p2["sessionId"], rel_path="report/v2.txt", offset=0, chunk_bytes=v2)
                res2 = b.commit_incremental_sync(job_id=jid, session_id=p2["sessionId"])
                self.assertTrue(res2["ok"])
                self.assertEqual((t_dir / "report/v2.txt").read_bytes(), v2)
                self.assertEqual((t_dir / "report.del").read_bytes(), v1)

                reloaded = PcBackupBackend(state_dir=st_dir, pool_mount=pool_mount, owner_id="u10001")
                self.assertNotIn("report", reloaded._manifests[jid])
                self.assertIn("report/v2.txt", reloaded._manifests[jid])
                self.assertEqual(reloaded._tombstones[jid]["files"]["report"]["path"], "report.del")
                rep_vers = reloaded.list_file_versions(job_id=jid, rel_path="report")["versions"]
                if ver_on:
                    self.assertEqual(len(rep_vers), 1)
                    self.assertEqual(rep_vers[0]["reason"], "deleted")
                    self.assertEqual(rep_vers[0]["sha256"], hashlib.sha256(v1).hexdigest())
                    self.assertEqual(rep_vers[0]["size"], len(v1))
                    self.assertTrue(rep_vers[0]["available"])
                    self.assertEqual(res2["job"]["versionArchiveCount"], 1)
                    self.assertEqual(res2["job"]["versionArchiveBytes"], len(v1))
                    ver_blobs_1 = list(versions_dir.glob("*.ver"))
                    self.assertEqual(len(ver_blobs_1), 1)
                    self.assertEqual(ver_blobs_1[0].read_bytes(), v1)
                    restore_dir = pool_mount / "u10001" / "data" / f"RestoreOut-{mode_label}"
                    restore_dir.mkdir(parents=True)
                    rest_res = reloaded.restore_file_version(
                        job_id=jid,
                        rel_path="report",
                        version_id=rep_vers[0]["versionId"],
                        target_mode="custom",
                        target_dir=f"/nas/pool0/u10001/data/RestoreOut-{mode_label}",
                    )
                    self.assertTrue(rest_res["ok"])
                    self.assertEqual((restore_dir / "report").read_bytes(), v1)
                else:
                    self.assertEqual(rep_vers, [])
                    self.assertFalse(versions_dir.exists())
                    self.assertEqual(res2["job"]["versionArchiveCount"], 0)
                    self.assertEqual(res2["job"]["versionArchiveBytes"], 0)

                # 2. Repeated batch sync: modify child + add sibling; ancestor old content & history stay intact.
                p3 = reloaded.plan_incremental_sync(
                    job_id=jid,
                    files=[_entry("report/v2.txt", v2b), _entry("report/v3.txt", v3)],
                    mode="batch",
                )
                self.assertEqual(sorted(p3["uploadPaths"]), ["report/v2.txt", "report/v3.txt"])
                reloaded.upload_chunk(job_id=jid, session_id=p3["sessionId"], rel_path="report/v2.txt", offset=0, chunk_bytes=v2b)
                reloaded.upload_chunk(job_id=jid, session_id=p3["sessionId"], rel_path="report/v3.txt", offset=0, chunk_bytes=v3)
                res3 = reloaded.commit_incremental_sync(job_id=jid, session_id=p3["sessionId"])
                self.assertTrue(res3["ok"])
                self.assertEqual((t_dir / "report/v2.txt").read_bytes(), v2b)
                self.assertEqual((t_dir / "report/v3.txt").read_bytes(), v3)
                self.assertEqual((t_dir / "report.del").read_bytes(), v1)

                after_repeat = PcBackupBackend(state_dir=st_dir, pool_mount=pool_mount, owner_id="u10001")
                self.assertNotIn("report", after_repeat._manifests[jid])
                self.assertEqual(after_repeat._manifests[jid]["report/v2.txt"]["sha256"], hashlib.sha256(v2b).hexdigest())
                self.assertEqual(after_repeat._manifests[jid]["report/v3.txt"]["sha256"], hashlib.sha256(v3).hexdigest())
                if ver_on:
                    rep_vers_after = after_repeat.list_file_versions(job_id=jid, rel_path="report")["versions"]
                    child_vers_after = after_repeat.list_file_versions(job_id=jid, rel_path="report/v2.txt")["versions"]
                    self.assertEqual(len(rep_vers_after), 1)
                    self.assertEqual(rep_vers_after[0]["sha256"], hashlib.sha256(v1).hexdigest())
                    self.assertEqual(len(child_vers_after), 1)
                    self.assertEqual(child_vers_after[0]["reason"], "modified")
                    self.assertEqual(child_vers_after[0]["sha256"], hashlib.sha256(v2).hexdigest())
                    self.assertEqual(res3["job"]["versionArchiveCount"], 2)
                    self.assertEqual(res3["job"]["versionArchiveBytes"], len(v1) + len(v2))
                else:
                    self.assertEqual(after_repeat.list_file_versions(job_id=jid, rel_path="report")["versions"], [])
                    self.assertEqual(after_repeat.list_file_versions(job_id=jid, rel_path="report/v2.txt")["versions"], [])
                    self.assertFalse(versions_dir.exists())
                    self.assertEqual(res3["job"]["versionArchiveCount"], 0)
                    self.assertEqual(res3["job"]["versionArchiveBytes"], 0)

                # 3. Interrupted commit after Step 2 archiving retries idempotently on restart without duplicating history.
                p_cr = after_repeat.plan_incremental_sync(
                    job_id=jid,
                    files=[_entry("crash_node/child.txt", c2)],
                    mode="batch",
                )
                after_repeat.upload_chunk(
                    job_id=jid,
                    session_id=p_cr["sessionId"],
                    rel_path="crash_node/child.txt",
                    offset=0,
                    chunk_bytes=c2,
                )
                with mock.patch.object(
                    after_repeat,
                    "_stream_atomic_replace",
                    side_effect=OSError(errno.ENOSPC, "disk full"),
                ):
                    with self.assertRaises(OSError):
                        after_repeat.commit_incremental_sync(job_id=jid, session_id=p_cr["sessionId"])
                self.assertEqual((t_dir / "crash_node.del").read_bytes(), c1)
                blobs_before_retry = sorted(p.name for p in versions_dir.glob("*.ver")) if ver_on else []
                if ver_on:
                    self.assertEqual(len(blobs_before_retry), 3)

                restarted = PcBackupBackend(state_dir=st_dir, pool_mount=pool_mount, owner_id="u10001")
                res_cr = restarted.commit_incremental_sync(job_id=jid, session_id=p_cr["sessionId"])
                self.assertTrue(res_cr["ok"])
                self.assertEqual((t_dir / "crash_node/child.txt").read_bytes(), c2)
                self.assertEqual((t_dir / "crash_node.del").read_bytes(), c1)

                final = PcBackupBackend(state_dir=st_dir, pool_mount=pool_mount, owner_id="u10001")
                self.assertNotIn("crash_node", final._manifests[jid])
                self.assertIn("crash_node/child.txt", final._manifests[jid])
                self.assertIn("report/v2.txt", final._manifests[jid])
                self.assertIn("report/v3.txt", final._manifests[jid])
                self.assertEqual(final._tombstones[jid]["files"]["crash_node"]["path"], "crash_node.del")
                crash_vers = final.list_file_versions(job_id=jid, rel_path="crash_node")["versions"]
                if ver_on:
                    self.assertEqual(len(crash_vers), 1)
                    self.assertEqual(crash_vers[0]["reason"], "deleted")
                    self.assertEqual(crash_vers[0]["sha256"], hashlib.sha256(c1).hexdigest())
                    self.assertTrue(crash_vers[0]["available"])
                    blobs_after_retry = sorted(p.name for p in versions_dir.glob("*.ver"))
                    self.assertEqual(blobs_after_retry, blobs_before_retry)
                    self.assertEqual(res_cr["job"]["versionArchiveCount"], 3)
                    self.assertEqual(res_cr["job"]["versionArchiveBytes"], len(v1) + len(v2) + len(c1))
                else:
                    self.assertEqual(crash_vers, [])
                    self.assertFalse(versions_dir.exists())
                    self.assertEqual(res_cr["job"]["versionArchiveCount"], 0)
                    self.assertEqual(res_cr["job"]["versionArchiveBytes"], 0)

    def test_offline_pool_delete_reclaims_staging_and_commit_in_progress_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch("hub.security.resolve_data_owner_ids", return_value=(10001, 10001)):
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

            # A retry acknowledged before restart must keep ownership of the archived files.
            sid = b1_r.plan_incremental_sync(job_id=ja, files=[])["sessionId"]

            def fail_tombstone_write(path, data):
                if path == b1_r._tombstones_file(ja):
                    raise OSError(errno.ENOSPC, "tombstones full")
                return PcBackupBackend._write_bounded_json(path, data)

            with mock.patch.object(b1_r, "_write_bounded_json", side_effect=fail_tombstone_write):
                for _ in range(2):
                    with self.assertRaises(OSError):
                        b1_r.commit_incremental_sync(job_id=ja, session_id=sid)
            self.assertEqual(b1_r.commit_incremental_sync(job_id=ja, session_id=sid)["manifestGeneration"], 2)
            restarted = PcBackupBackend(state_dir=st_a, pool_mount=pool_mount, owner_id="u10001")
            for name, expected in (("a.txt", ba), ("b.txt", bb)):
                archive = restarted._tombstones[ja]["files"][name]["path"]
                self.assertEqual((pool_mount / "u10001/data/E1" / archive).read_bytes(), expected)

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

    def test_boundary_spaces_name_max_and_target_local_staging(self) -> None:
        self.assertEqual((validate_backup_rel_path(" report.txt"), validate_backup_rel_path("report.txt "), validate_backup_rel_path("sub / report.txt")), (" report.txt", "report.txt ", "sub / report.txt"))
        for bad_rel in (None, "", "a//b", "a/./b", "a/b/", "a.del/b.txt", " /../a", ".xiaomi-pcbackup-staging/evil.txt", "sub/.xiaomi-pcbackup-staging/x"):
            with self.assertRaises(SecurityBoundaryError):
                validate_backup_rel_path(bad_rel)  # type: ignore[arg-type]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root / "pcbackup-state", pool_mount=pool_mount, owner_id="u10001")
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
            self.assertEqual(_list_regular_files_excluding_staging(pool_mount / "u10001" / "data"), [])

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

    def test_companion_pairing_scoped_routes_revocation_and_rate_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
            now_box = [1_700_000_000.0]
            backend = PcBackupBackend(
                state_dir=root / "st",
                pool_mount=pool_mount,
                owner_id="u10001",
                wall_clock=lambda: now_box[0],
            )
            cert_fp = hashlib.sha256(b"dummy-der-cert").hexdigest()
            srv = PcBackupHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
                lan_tls_cert_sha256=cert_fp,
                lan_tls_port=18443,
            )
            start_test_server(srv)
            try:
                base, get_hdrs, post_hdrs = _bootstrap_http_tokens(srv.server_address[1])

                # 1. Pairing TTL, single-use replay rejection, hashed persistence
                p_exp = _http_post_json(f"{base}/api/companion/pairings", {"nasUrl": "https://192.168.1.50:18443", "label": "Exp"}, post_hdrs)[1]
                exp_code = json.loads(base64.urlsafe_b64decode(p_exp["pairingBundle"].split(":", 1)[1] + "==="))["pairCode"]
                now_box[0] += 601.0
                st_e, d_e = _http_post_json(f"{base}/api/companion/exchange", {"pairCode": exp_code, "deviceName": "PC-E", "protocolVersion": 1}, {})
                self.assertEqual((st_e, d_e["errorCode"]), (401, "PAIRING_CODE_EXPIRED"))

                p_a = _http_post_json(f"{base}/api/companion/pairings", {"nasUrl": "https://192.168.1.50:18443", "label": "PCA"}, post_hdrs)[1]
                code_a = json.loads(base64.urlsafe_b64decode(p_a["pairingBundle"].split(":", 1)[1] + "==="))["pairCode"]
                st_ea, doc_a = _http_post_json(
                    f"{base}/api/companion/exchange",
                    {"pairCode": code_a, "deviceName": "PC-Alpha", "protocolVersion": 1, "authorizedSources": [{"sourceId": "src-alpha", "displayName": "Docs", "displayPath": r"D:\Docs"}]},
                    {},
                )
                self.assertEqual(st_ea, 200)
                st_rep, rep_doc = _http_post_json(f"{base}/api/companion/exchange", {"pairCode": code_a, "deviceName": "PC-Replay", "protocolVersion": 1}, {})
                self.assertEqual((st_rep, rep_doc["errorCode"]), (401, "PAIRING_CODE_USED"))

                # Ensure raw secrets are NEVER persisted to state JSON
                raw_state = (root / "st" / "pcbackup-jobs.json").read_text(encoding="utf-8")
                self.assertNotIn(code_a, raw_state)
                self.assertNotIn(doc_a["deviceToken"], raw_state)

                # Pair second device B
                p_b = _http_post_json(f"{base}/api/companion/pairings", {"nasUrl": "https://192.168.1.50:18443", "label": "PCB"}, post_hdrs)[1]
                code_b = json.loads(base64.urlsafe_b64decode(p_b["pairingBundle"].split(":", 1)[1] + "==="))["pairCode"]
                _, doc_b = _http_post_json(
                    f"{base}/api/companion/exchange",
                    {"pairCode": code_b, "deviceName": "PC-Beta", "protocolVersion": 1, "authorizedSources": [{"sourceId": "src-beta", "displayName": "Pics", "displayPath": r"E:\Pics"}]},
                    {},
                )

                tok_a = {"Authorization": f"Bearer {doc_a['deviceToken']}"}
                tok_b = {"Authorization": f"Bearer {doc_b['deviceToken']}"}

                # Unknown/unpaired sourceId or arbitrary path rejected on admin POST /api/jobs
                st_bad_src, _ = _http_post_json(f"{base}/api/jobs", {"deviceId": doc_a["deviceId"], "sourceId": "src-unknown", "nasTargetPath": "/nas/pool0/u10001/data/Bad"}, post_hdrs)
                self.assertEqual(st_bad_src, 400)
                st_bare, _ = _http_post_json(f"{base}/api/jobs", {"nasTargetPath": "/nas/pool0/u10001/data/Bad"}, post_hdrs)
                self.assertEqual(st_bare, 400)
                st_nul_job, d_nul_job = _http_post_json(f"{base}/api/jobs", {"deviceId": doc_a["deviceId"], "sourceId": "src-alpha", "nasTargetPath": "/nas/pool0/u10001/data/NUL"}, post_hdrs)
                self.assertEqual((st_nul_job, d_nul_job["errorCode"]), (400, "INVALID_SUBFOLDER_NAME"))
                (pool_mount / "u10001/data/ExistingFolder").mkdir(parents=True, exist_ok=True)
                st_case_job, d_case_job = _http_post_json(f"{base}/api/jobs", {"deviceId": doc_a["deviceId"], "sourceId": "src-alpha", "nasTargetPath": "/nas/pool0/u10001/data/existingfolder"}, post_hdrs)
                self.assertEqual((st_case_job, d_case_job["errorCode"]), (409, "SUBFOLDER_CASE_CONFLICT"))

                job_a = _http_post_json(f"{base}/api/jobs", {"deviceId": doc_a["deviceId"], "sourceId": "src-alpha", "nasTargetPath": "/nas/pool0/u10001/data/AlphaDest"}, post_hdrs)[1]["job"]
                jid_a = job_a["id"]

                # Companion bearer blocked on non-allowlisted admin/browser routes
                for forbidden_path in ("/api/companion/pairings", "/api/companion/devices/revoke", "/api/jobs", "/api/jobs/action", "/api/directories/mkdir"):
                    st_f, df = _http_post_json(f"{base}{forbidden_path}", {}, tok_a)
                    self.assertEqual((st_f, df["errorCode"]), (403, "COMPANION_ROUTE_FORBIDDEN"))
                for forbidden_get in ("/api/status", "/api/jobs", "/api/jobs?mode=light", "/api/companion/devices", "/api/directories"):
                    try:
                        _NO_PROXY_OPEN(urllib.request.Request(f"{base}{forbidden_get}", headers=tok_a), timeout=5)
                        self.fail(f"Expected 403 for {forbidden_get}")
                    except urllib.error.HTTPError as exc:
                        self.assertEqual(exc.code, 403)
                        exc.close()

                # Admin GET /api/jobs supports ?mode=light without disk scan while preserving full 7-field contract
                with mock.patch.object(
                    backend.sandbox,
                    "list_directories",
                    side_effect=AssertionError("unexpected disk scan"),
                ):
                    with _NO_PROXY_OPEN(urllib.request.Request(f"{base}/api/jobs?mode=light", headers=get_hdrs), timeout=5) as resp_light:
                        self.assertEqual(resp_light.status, 200)
                        light_doc = json.loads(resp_light.read().decode("utf-8"))
                self.assertEqual(set(light_doc.keys()), {"ok", "jobs", "devices"})
                self.assertEqual((light_doc["ok"], light_doc["jobs"][0]["id"]), (True, jid_a))
                self.assertTrue(any(d["deviceId"] == doc_a["deviceId"] for d in light_doc["devices"]))

                for full_url in (f"{base}/api/jobs", f"{base}/api/jobs?mode=full"):
                    with _NO_PROXY_OPEN(urllib.request.Request(full_url, headers=get_hdrs), timeout=5) as resp_full:
                        self.assertEqual(resp_full.status, 200)
                        full_doc = json.loads(resp_full.read().decode("utf-8"))
                    self.assertTrue(
                        {"ok", "poolReady", "jobs", "devices", "directories", "lanTlsCertSha256", "lanTlsPort", "companionRelease"}.issubset(
                            full_doc.keys()
                        )
                    )

                for bad_url in (f"{base}/api/jobs?mode=bad", f"{base}/api/jobs?mode=light&mode=full"):
                    try:
                        _NO_PROXY_OPEN(urllib.request.Request(bad_url, headers=get_hdrs), timeout=5)
                        self.fail(f"Expected 400 for {bad_url}")
                    except urllib.error.HTTPError as exc:
                        self.assertEqual(exc.code, 400)
                        bad_doc = json.loads(exc.read().decode("utf-8"))
                        self.assertEqual(bad_doc["errorCode"], "INVALID_MODE")
                        exc.close()

                # Browser Origin rejected on companion route
                st_orig, d_orig = _http_post_json(f"{base}/api/companion/heartbeat", {}, {**tok_a, "Origin": "https://evil.example"})
                self.assertEqual((st_orig, d_orig["errorCode"]), (403, "BROWSER_ORIGIN_FORBIDDEN"))

                # Cross-device ownership strictly blocked (device B cannot access device A's job)
                st_cross, d_cross = _http_post_json(f"{base}/api/jobs/plan", {"jobId": jid_a, "files": [], "mode": "batch"}, tok_b)
                self.assertEqual((st_cross, d_cross["errorCode"]), (403, "DEVICE_JOB_FORBIDDEN"))

                # Valid chunk bursts never throttled, while invalid bearer attempts hit 429 cleanly
                payload = b"hello-chunk"
                sha = hashlib.sha256(payload).hexdigest()
                _, pl_a = _http_post_json(f"{base}/api/jobs/plan", {"jobId": jid_a, "files": [{"relPath": "k.txt", "size": len(payload), "sha256": sha}], "mode": "batch"}, tok_a)
                sid_a = pl_a["sessionId"]
                _http_post_json(f"{base}/api/jobs/chunk", {"jobId": jid_a, "sessionId": sid_a, "relPath": "k.txt", "offset": 0, "dataBase64": base64.b64encode(payload).decode("ascii"), "chunkSha256": sha, "fileSha256": sha}, tok_a)
                _http_post_json(f"{base}/api/jobs/commit", {"jobId": jid_a, "sessionId": sid_a}, tok_a)
                self.assertEqual((pool_mount / "u10001/data/AlphaDest/k.txt").read_bytes(), payload)

                # Invalid auth limiter isolates invalid guesses without blocking valid device token
                for _ in range(13):
                    st_inv, _ = _http_post_json(f"{base}/api/companion/heartbeat", {}, {"Authorization": "Bearer invalid-wrong-token-123456"})
                self.assertEqual(st_inv, 429)
                st_val_hb, _ = _http_post_json(f"{base}/api/companion/heartbeat", {}, tok_a)
                self.assertEqual(st_val_hb, 200)

                # Revoking device A blocks subsequent requests & preserves committed NAS files
                st_rev, rev_doc = _http_post_json(f"{base}/api/companion/devices/revoke", {"deviceId": doc_a["deviceId"]}, post_hdrs)
                self.assertEqual((st_rev, rev_doc["device"]["revoked"]), (200, True))
                st_after_rev, after_doc = _http_post_json(f"{base}/api/companion/heartbeat", {}, tok_a)
                self.assertEqual((st_after_rev, after_doc["errorCode"]), (401, "DEVICE_REVOKED"))
                self.assertEqual((pool_mount / "u10001/data/AlphaDest/k.txt").read_bytes(), payload)
            finally:
                srv.shutdown(); srv.server_close()

    def test_batched_non_destructive_sync_50k_manifest_and_session_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root / "batch-st", pool_mount=pool_mount, owner_id="u10001")
            jid = b.create_job(pc_name="ScalePC", source_path=r"D:\Big", nas_target_path="/nas/pool0/u10001/data/ScaleDest")["id"]
            dest = pool_mount / "u10001/data/ScaleDest"

            # Batch 1 & Batch 2 merge cleanly without deleting batch 1 files!
            f1, f2 = b"file-one-bytes", b"file-two-bytes"
            h1, h2 = hashlib.sha256(f1).hexdigest(), hashlib.sha256(f2).hexdigest()
            p1 = b.plan_incremental_sync(job_id=jid, files=[{"relPath": "b1/one.txt", "size": len(f1), "sha256": h1}], mode="batch", run_id="run-001")
            self.assertEqual(p1["deletedPaths"], [])
            b.upload_chunk(job_id=jid, session_id=p1["sessionId"], rel_path="b1/one.txt", offset=0, chunk_bytes=f1, chunk_sha256=h1, file_sha256=h1)
            b.commit_incremental_sync(job_id=jid, session_id=p1["sessionId"])

            p2 = b.plan_incremental_sync(job_id=jid, files=[{"relPath": "b2/two.txt", "size": len(f2), "sha256": h2}], mode="batch", run_id="run-001")
            self.assertEqual(p2["deletedPaths"], [])
            b.upload_chunk(job_id=jid, session_id=p2["sessionId"], rel_path="b2/two.txt", offset=0, chunk_bytes=f2, chunk_sha256=h2, file_sha256=h2)
            b.commit_incremental_sync(job_id=jid, session_id=p2["sessionId"])
            self.assertEqual(((dest / "b1/one.txt").read_bytes(), (dest / "b2/two.txt").read_bytes()), (f1, f2))
            self.assertFalse((dest / "b1/one.txt.del").exists())

            # Mid-file resume + idempotent chunk replay + conflict rejection + file version guard
            big_payload = b"0123456789ABCDEF" * 2048
            big_sha = hashlib.sha256(big_payload).hexdigest()
            p3 = b.plan_incremental_sync(job_id=jid, files=[{"relPath": "big/resumable.bin", "size": len(big_payload), "sha256": big_sha}], mode="batch", run_id="run-002")
            s3 = p3["sessionId"]
            half = len(big_payload) // 2
            b.upload_chunk(job_id=jid, session_id=s3, rel_path="big/resumable.bin", offset=0, chunk_bytes=big_payload[:half], file_sha256=big_sha)

            # Simulate restart
            b_restarted = PcBackupBackend(state_dir=root / "batch-st", pool_mount=pool_mount, owner_id="u10001")
            sess_res = b_restarted.get_resumable_session(job_id=jid)["session"]
            self.assertIsNotNone(sess_res)
            self.assertEqual(sess_res["uploadedOffsets"]["big/resumable.bin"], half)

            # Idempotent replay of exact first half succeeds; corrupted replay fails 409 CHUNK_CONFLICT
            rep = b_restarted.upload_chunk(job_id=jid, session_id=s3, rel_path="big/resumable.bin", offset=0, chunk_bytes=big_payload[:half], file_sha256=big_sha)
            self.assertTrue(rep["idempotentReplay"])
            with self.assertRaises(SecurityBoundaryError) as ctx_conf:
                b_restarted.upload_chunk(job_id=jid, session_id=s3, rel_path="big/resumable.bin", offset=0, chunk_bytes=b"Z" * half, file_sha256=big_sha)
            self.assertEqual(ctx_conf.exception.code, "CHUNK_CONFLICT")
            with self.assertRaises(SecurityBoundaryError) as ctx_ver:
                b_restarted.upload_chunk(job_id=jid, session_id=s3, rel_path="big/resumable.bin", offset=half, chunk_bytes=big_payload[half:], file_sha256="f" * 64)
            self.assertEqual(ctx_ver.exception.code, "FILE_VERSION_CONFLICT")

            b_restarted.upload_chunk(job_id=jid, session_id=s3, rel_path="big/resumable.bin", offset=half, chunk_bytes=big_payload[half:], file_sha256=big_sha)
            b_restarted.commit_incremental_sync(job_id=jid, session_id=s3)
            self.assertEqual((dest / "big/resumable.bin").read_bytes(), big_payload)

            # 50,000-entry manifest scalability check (persists & reloads cleanly)
            empty_sha = hashlib.sha256(b"").hexdigest()
            entries_50k = {f"d{idx // 500}/f_{idx:05d}.txt": {"size": 0, "sha256": empty_sha} for idx in range(50_000)}
            b_restarted._manifests[jid] = entries_50k
            b_restarted._write_bounded_json(b_restarted._manifest_file(jid), entries_50k)
            b_50k = PcBackupBackend(state_dir=root / "batch-st", pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(len(b_50k._manifests[jid]), 50_000)

    def test_companion_release_manifest_resolution_and_status_projection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "plugin-data" / "state"
            default_manifest = root / "plugin-data" / "companion" / "companion-release.json"
            env_manifest = root / "env-manifest.json"
            cli_manifest = root / "cli-manifest.json"

            self.assertEqual(
                _resolve_companion_release_manifest_path(None, None, state_dir),
                default_manifest,
            )
            self.assertEqual(
                _resolve_companion_release_manifest_path(None, f" {env_manifest} ", state_dir),
                env_manifest,
            )
            self.assertEqual(
                _resolve_companion_release_manifest_path(cli_manifest, str(env_manifest), state_dir),
                cli_manifest,
            )

            from hub.signing import verify_detached

            project = Path(__file__).resolve().parents[1]
            bundled = project / "adapters/pcbackup/companion-release.json"
            verify_detached(bundled, bundled.with_suffix(".json.sig"), project / ".github/release-signing.pub")
            self.assertEqual(_resolve_companion_release_manifest_path(None, None, state_dir, bundled), bundled)
            default_manifest.parent.mkdir(parents=True)
            default_manifest.write_bytes(bundled.read_bytes())
            self.assertEqual(_resolve_companion_release_manifest_path(None, None, state_dir, bundled), default_manifest)

            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            backend = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            manifest_path = root / "companion-release.json"
            srv = PcBackupHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
                companion_release_manifest_path=manifest_path,
            )
            start_test_server(srv)
            try:
                base, get_h, _ = _bootstrap_http_tokens(srv.server_address[1])
                with _NO_PROXY_OPEN(urllib.request.Request(f"{base}/api/status", headers=get_h), timeout=5) as r1:
                    st1 = json.loads(r1.read().decode("utf-8"))
                self.assertFalse(st1["companionRelease"]["available"])
                self.assertIsNone(st1["companionRelease"]["downloadUrl"])

                fake_sha = "a" * 64
                manifest_path.write_text(
                    json.dumps(
                        {
                            "version": "1.2.3",
                            "protocolVersion": 1,
                            "arch": "win-x64",
                            "packaging": "pyinstaller-onedir-zip",
                            "authenticodeSigned": False,
                            "signatureType": "project-p256-detached",
                            "downloadUrl": "https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/download/v1.2.3/xiaomi-pcbackup-companion-1.2.3-win-x64.zip",
                            "artifact": {
                                "filename": "xiaomi-pcbackup-companion-1.2.3-win-x64.zip",
                                "sha256": fake_sha,
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                with _NO_PROXY_OPEN(urllib.request.Request(f"{base}/api/status", headers=get_h), timeout=5) as r2:
                    st2 = json.loads(r2.read().decode("utf-8"))
                self.assertTrue(st2["companionRelease"]["available"])
                self.assertEqual(st2["companionRelease"]["version"], "1.2.3")
                self.assertEqual(st2["companionRelease"]["sha256"], fake_sha)
                self.assertEqual(
                    st2["companionRelease"]["filename"],
                    "xiaomi-pcbackup-companion-1.2.3-win-x64.zip",
                )
                self.assertFalse(st2["companionRelease"]["authenticodeSigned"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_new_backup_paths_apply_existing_owner_identity_without_touching_old_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            already=root/"existing"
            already.mkdir()
            digest = hashlib.sha256(b"").hexdigest()
            if os.name == "posix":
                with mock.patch("hub.services.pcbackup_service.os.fchown") as fchown:
                    dest=PcBackupBackend._verify_safe_subpath(root,"existing/new/file",owner_ids=(1234,5678))
                    fchown.assert_called_once()
                    self.assertEqual(fchown.call_args.args[1:],(1234,5678))
                    fchown.reset_mock()
                    PcBackupBackend._stream_atomic_replace(None,dest,0,digest,owner_ids=(1234,5678))
                    fchown.assert_called_once()
                    self.assertEqual(fchown.call_args.args[1:],(1234,5678))
            else:
                # The Windows test backend uses the commit path without POSIX owner IDs.
                dest=PcBackupBackend._verify_safe_subpath(root,"existing/new/file")
                PcBackupBackend._stream_atomic_replace(None,dest,0,digest)
            self.assertEqual(dest, already / "new" / "file")
            self.assertEqual(dest.read_bytes(), b"")

    def test_batch_dir_to_file_removes_old_descendant_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool"
            (pool / "u10001/data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root/"state", pool_mount=pool, owner_id="u10001")
            jid = b.create_job(pc_name="PC",source_path=r"C:\Data",nas_target_path="/nas/pool0/u10001/data/Backup")["id"]
            for rel,data in (("folder/old.bin", b"old"), ("folder", b"new")):
                plan = b.plan_incremental_sync(job_id=jid, files=[{"relPath":rel,"size":len(data),"sha256":hashlib.sha256(data).hexdigest()}], mode="batch")
                b.upload_chunk(job_id=jid,session_id=plan["sessionId"],rel_path=rel,offset=0,chunk_bytes=data)
                b.commit_incremental_sync(job_id=jid,session_id=plan["sessionId"])
            self.assertEqual(set(b._manifests[jid]), {"folder"})
            self.assertEqual((pool/"u10001/data/Backup/folder").read_bytes(), b"new")

    def test_resumable_unmounted_pool_does_not_erase_offsets_and_replan_cleans_parts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root/"pool"
            (pool/"u10001/data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root/"state",pool_mount=pool,owner_id="u10001")
            jid = b.create_job(pc_name="PC",source_path=r"C:\Data",nas_target_path="/nas/pool0/u10001/data/Backup")["id"]
            data = b"part"
            files = [{"relPath":"one","size":8,"sha256":hashlib.sha256(b"partpart").hexdigest()}]
            sid = b.plan_incremental_sync(job_id=jid,files=files)["sessionId"]
            b.upload_chunk(job_id=jid,session_id=sid,rel_path="one",offset=0,chunk_bytes=data)
            with mock.patch.object(b.sandbox,"is_pool_ready",return_value=False):
                with self.assertRaises(SecurityBoundaryError):
                    b.get_resumable_session(job_id=jid)
            self.assertEqual(b.get_resumable_session(job_id=jid)["session"]["uploadedOffsets"], {"one":4})
            old = pool/"u10001/data/Backup/.xiaomi-pcbackup-staging"/sid
            self.assertTrue(old.exists())
            b.plan_incremental_sync(job_id=jid,files=files)
            self.assertFalse(old.exists())

    def test_zero_byte_only_commit_can_reconcile_interruption_after_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root/"pool"
            (pool/"u10001/data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root/"state",pool_mount=pool,owner_id="u10001")
            jid = b.create_job(pc_name="PC",source_path=r"C:\Data",nas_target_path="/nas/pool0/u10001/data/Backup")["id"]
            sid = b.plan_incremental_sync(job_id=jid,files=[{"relPath":"empty","size":0,"sha256":hashlib.sha256(b"").hexdigest()}])["sessionId"]
            original = os.replace
            def interrupted(src,dest,*args,**kwargs):
                result = original(src,dest,*args,**kwargs)
                if Path(dest).name=="empty":
                    raise KeyboardInterrupt()
                return result
            with mock.patch("hub.services.pcbackup_service.os.replace",side_effect=interrupted):
                with self.assertRaises(KeyboardInterrupt):
                    b.commit_incremental_sync(job_id=jid,session_id=sid)
            recovered = PcBackupBackend(state_dir=root/"state",pool_mount=pool,owner_id="u10001")
            self.assertTrue(recovered.commit_incremental_sync(job_id=jid,session_id=sid)["ok"])
            self.assertEqual((pool/"u10001/data/Backup/empty").read_bytes(),b"")

    def test_zero_byte_copy_fallback_reconciles_only_recorded_file_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            pool=root/"pool"
            (pool/"u10001/data").mkdir(parents=True)
            b=PcBackupBackend(state_dir=root/"state",pool_mount=pool,owner_id="u10001")
            jid=b.create_job(pc_name="PC",source_path=r"C:\Data",nas_target_path="/nas/pool0/u10001/data/Backup")["id"]
            sid=b.plan_incremental_sync(job_id=jid,files=[{"relPath":"empty","size":0,"sha256":hashlib.sha256(b"").hexdigest()}])["sessionId"]
            original=os.replace
            def interrupted(src,dest,*args,**kwargs):
                if Path(dest).name=="empty" and Path(src).suffix==".part":
                    raise OSError(errno.EXDEV,"synthetic cross-directory restriction")
                value=original(src,dest,*args,**kwargs)
                if Path(dest).name=="empty":
                    raise KeyboardInterrupt()
                return value
            with mock.patch("hub.services.pcbackup_service.os.replace",side_effect=interrupted):
                with self.assertRaises(KeyboardInterrupt):
                    b.commit_incremental_sync(job_id=jid,session_id=sid)
            recovered=PcBackupBackend(state_dir=root/"state",pool_mount=pool,owner_id="u10001")
            self.assertTrue(recovered.commit_incremental_sync(job_id=jid,session_id=sid)["ok"])

    def test_batch_partial_commit_exclude_rel_paths_and_full_mode_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            b = PcBackupBackend(state_dir=root / "pc-st", pool_mount=pool_mount, owner_id="u10001")
            srv = PcBackupHTTPServer(
                ("127.0.0.1", 0),
                backend=b,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
            )
            start_test_server(srv)
            try:
                base, _get_h, post_h = _bootstrap_http_tokens(srv.server_address[1])
                jid = b.create_job(pc_name="PartialPC", source_path=r"D:\Work", nas_target_path="/nas/pool0/u10001/data/PartialDest")["id"]
                dest = pool_mount / "u10001/data/PartialDest"

                # Commit prev.txt first so we verify excluded modified files preserve prior NAS copy + manifest
                prev_v1 = b"prev-committed-v1"
                prev_v1_sha = hashlib.sha256(prev_v1).hexdigest()
                p_init = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "prev.txt", "size": len(prev_v1), "sha256": prev_v1_sha}],
                    mode="batch",
                    run_id="run-init",
                )
                b.upload_chunk(
                    job_id=jid,
                    session_id=p_init["sessionId"],
                    rel_path="prev.txt",
                    offset=0,
                    chunk_bytes=prev_v1,
                    chunk_sha256=prev_v1_sha,
                    file_sha256=prev_v1_sha,
                )
                b.commit_incremental_sync(job_id=jid, session_id=p_init["sessionId"])

                healthy_bytes = b"healthy-new-file-content"
                healthy_sha = hashlib.sha256(healthy_bytes).hexdigest()
                locked_bytes = b"locked-never-uploaded"
                locked_sha = hashlib.sha256(locked_bytes).hexdigest()
                prev_v2 = b"prev-v2-failed-midway"
                prev_v2_sha = hashlib.sha256(prev_v2).hexdigest()

                p_batch = b.plan_incremental_sync(
                    job_id=jid,
                    files=[
                        {"relPath": "healthy.txt", "size": len(healthy_bytes), "sha256": healthy_sha},
                        {"relPath": "locked.txt", "size": len(locked_bytes), "sha256": locked_sha},
                        {"relPath": "prev.txt", "size": len(prev_v2), "sha256": prev_v2_sha},
                    ],
                    mode="batch",
                    run_id="run-partial",
                )
                sid_batch = p_batch["sessionId"]
                b.upload_chunk(
                    job_id=jid,
                    session_id=sid_batch,
                    rel_path="healthy.txt",
                    offset=0,
                    chunk_bytes=healthy_bytes,
                    chunk_sha256=healthy_sha,
                    file_sha256=healthy_sha,
                )
                # Leave a partial .part for locked.txt to verify session cleanup removes excluded .part too
                b.upload_chunk(
                    job_id=jid,
                    session_id=sid_batch,
                    rel_path="locked.txt",
                    offset=0,
                    chunk_bytes=locked_bytes[:5],
                    file_sha256=locked_sha,
                )

                # Non-member path in excludeRelPaths MUST fail 400
                st_bad_member, bad_member_doc = _http_post_json(
                    f"{base}/api/jobs/commit",
                    {"jobId": jid, "sessionId": sid_batch, "excludeRelPaths": ["unknown.txt"]},
                    post_h,
                )
                self.assertEqual((st_bad_member, bad_member_doc["errorCode"]), (400, "INVALID_EXCLUDE_PATHS"))

                # Partial commit excluding locked.txt + prev.txt commits healthy.txt cleanly
                st_ok, ok_doc = _http_post_json(
                    f"{base}/api/jobs/commit",
                    {"jobId": jid, "sessionId": sid_batch, "excludeRelPaths": ["locked.txt", "prev.txt"]},
                    post_h,
                )
                self.assertEqual((st_ok, ok_doc["ok"]), (200, True))
                self.assertEqual(ok_doc["job"]["phase"], "completed_with_warnings")
                self.assertFalse(ok_doc["job"]["serverConfirmedCompleted"])
                self.assertEqual((dest / "healthy.txt").read_bytes(), healthy_bytes)
                self.assertFalse((dest / "locked.txt").exists())
                self.assertEqual((dest / "prev.txt").read_bytes(), prev_v1)
                self.assertIn("healthy.txt", b._manifests[jid])
                self.assertNotIn("locked.txt", b._manifests[jid])
                self.assertEqual(b._manifests[jid]["prev.txt"]["sha256"], prev_v1_sha)
                staging_dir = dest / ".xiaomi-pcbackup-staging" / sid_batch
                self.assertFalse(staging_dir.exists())

                # Full mode carrying excludeRelPaths MUST return 400
                p_full = b.plan_incremental_sync(
                    job_id=jid,
                    files=[
                        {"relPath": "healthy.txt", "size": len(healthy_bytes), "sha256": healthy_sha},
                        {"relPath": "prev.txt", "size": len(prev_v1), "sha256": prev_v1_sha},
                        {"relPath": "full_only.txt", "size": len(locked_bytes), "sha256": locked_sha},
                    ],
                    mode="full",
                    run_id="run-full",
                )
                st_full_ex, full_ex_doc = _http_post_json(
                    f"{base}/api/jobs/commit",
                    {"jobId": jid, "sessionId": p_full["sessionId"], "excludeRelPaths": ["full_only.txt"]},
                    post_h,
                )
                self.assertEqual((st_full_ex, full_ex_doc["errorCode"]), (400, "INVALID_COMMIT_OPTIONS"))
            finally:
                srv.shutdown()
                srv.server_close()

    def test_companion_route_allowlist_parity_with_native_entry(self) -> None:
        from hub.manifest import resolve_manifest_bridge
        spec = json.loads((Path(__file__).resolve().parents[1] / "adapters/pcbackup/spec.json").read_text(encoding="utf-8"))
        self.assertEqual(
            resolve_manifest_bridge(spec, app_id="pcbackup")["companionRoutes"],
            pcbackup_service.PCBACKUP_COMPANION_ALLOWED_ROUTES,
        )
        self.assertEqual(
            resolve_manifest_bridge(None, app_id="pcbackup")["companionRoutes"],
            pcbackup_service.PCBACKUP_COMPANION_ALLOWED_ROUTES,
        )

    def test_version_archiving_retention_pruning_and_web_restore_http(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            ui_dir = root / "ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            clock_now = [1_700_000_000.0]
            backend = PcBackupBackend(
                state_dir=root / "state",
                pool_mount=pool_mount,
                owner_id="u10001",
                wall_clock=lambda: clock_now[0],
            )
            srv = PcBackupHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
                lan_tls_cert_sha256="a" * 64,
                lan_tls_port=18443,
            )
            start_test_server(srv)
            try:
                base, get_h, post_h = _bootstrap_http_tokens(srv.server_address[1])
                pair = _http_post_json(
                    f"{base}/api/companion/pairings",
                    {"nasUrl": "https://127.0.0.1:18443", "label": "Ver-WS"},
                    post_h,
                )[1]
                b64 = pair["pairingBundle"].split(":", 1)[1]
                b64 += "=" * (-len(b64) % 4)
                bundle = json.loads(base64.urlsafe_b64decode(b64).decode("utf-8"))
                ex = _http_post_json(
                    f"{base}/api/companion/exchange",
                    {
                        "pairCode": bundle["pairCode"],
                        "deviceName": "Ver-WS",
                        "clientVersion": "0.2.0",
                        "protocolVersion": 1,
                        "authorizedSources": [
                            {"sourceId": "src-v", "displayName": "Docs", "displayPath": r"D:\Docs", "available": True}
                        ],
                    },
                    {},
                )[1]
                comp_h = {"Authorization": f"Bearer {ex['deviceToken']}"}

                # Create job with count=2 retention policy
                st_job, job_res = _http_post_json(
                    f"{base}/api/jobs",
                    {
                        "deviceId": ex["deviceId"],
                        "sourceId": "src-v",
                        "nasTargetPath": "/nas/pool0/u10001/data/VersionedDocs",
                        "schedule": "6h",
                        "retentionPolicy": {"mode": "count", "maxVersions": 2},
                    },
                    post_h,
                )
                self.assertEqual((st_job, job_res["ok"]), (200, True))
                jid = job_res["job"]["id"]
                self.assertEqual(job_res["job"]["retentionPolicy"]["mode"], "count")
                self.assertEqual(job_res["job"]["retentionPolicy"]["maxVersions"], 2)
                self.assertEqual(job_res["job"]["versionArchiveCount"], 0)

                def _sync(files_map: dict[str, bytes]) -> dict[str, Any]:
                    manifest = [
                        {"relPath": rp, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                        for rp, data in files_map.items()
                    ]
                    _, plan = _http_post_json(f"{base}/api/jobs/plan", {"jobId": jid, "files": manifest}, comp_h)
                    sid = plan["sessionId"]
                    for rp in plan["uploadPaths"]:
                        data = files_map[rp]
                        _http_post_json(
                            f"{base}/api/jobs/chunk",
                            {
                                "jobId": jid,
                                "sessionId": sid,
                                "relPath": rp,
                                "offset": 0,
                                "dataBase64": base64.b64encode(data).decode("ascii"),
                            },
                            comp_h,
                        )
                    st_c, cm = _http_post_json(f"{base}/api/jobs/commit", {"jobId": jid, "sessionId": sid}, comp_h)
                    self.assertEqual((st_c, cm["ok"]), (200, True))
                    return cm

                # Gen 1: initial upload of notes/spec.txt and drafts/temp.txt
                _sync({"notes/spec.txt": b"spec-v1", "drafts/temp.txt": b"temp-v1"})
                # Gen 2: modify spec.txt -> spec-v1 archived
                clock_now[0] += 3600
                _sync({"notes/spec.txt": b"spec-v2", "drafts/temp.txt": b"temp-v1"})
                # Gen 3: modify spec.txt -> spec-v2 archived; delete drafts/temp.txt -> temp-v1 archived
                clock_now[0] += 3600
                _sync({"notes/spec.txt": b"spec-v3"})
                # Gen 4: modify spec.txt -> spec-v3 archived; count=2 prunes spec-v1!
                clock_now[0] += 3600
                cm4 = _sync({"notes/spec.txt": b"spec-v4"})

                dest = pool_mount / "u10001" / "data" / "VersionedDocs"
                self.assertEqual((dest / "notes/spec.txt").read_bytes(), b"spec-v4")
                self.assertFalse((dest / "drafts/temp.txt").exists())
                # Hidden archive dir must contain only retained blobs (2 for spec.txt + 1 for deleted temp.txt = 3)
                self.assertEqual(cm4["job"]["versionArchiveCount"], 3)
                self.assertEqual(cm4["job"]["versionArchiveBytes"], len(b"spec-v3") + len(b"spec-v2") + len(b"temp-v1"))
                ver_blobs = list((dest / ".xiaomi-pcbackup-versions").rglob("*.ver"))
                self.assertEqual(len(ver_blobs), 3)

                # Browse root -> hidden dirs excluded
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/browse?jobId={jid}", headers=get_h), timeout=5
                ) as resp:
                    browse_root = json.loads(resp.read().decode("utf-8"))
                self.assertNotIn(".xiaomi-pcbackup-versions", [e["name"] for e in browse_root["entries"]])
                self.assertNotIn(".xiaomi-pcbackup-staging", [e["name"] for e in browse_root["entries"]])
                self.assertIn("notes", [e["name"] for e in browse_root["entries"]])

                # Browse drafts/ without includeDeleted -> deleted temp.txt is hidden
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/browse?jobId={jid}&path=drafts", headers=get_h), timeout=5
                ) as resp:
                    browse_drafts_active = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(browse_drafts_active["entries"], [])

                # Browse drafts/ with includeDeleted=1 -> deleted temp.txt appears with deleted=True
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/browse?jobId={jid}&path=drafts&includeDeleted=1", headers=get_h),
                    timeout=5,
                ) as resp:
                    browse_drafts_del = json.loads(resp.read().decode("utf-8"))
                self.assertEqual([(e["name"], e["deleted"], e["versionCount"]) for e in browse_drafts_del["entries"]], [("temp.txt", True, 1)])

                # List versions for notes/spec.txt -> latest 2 archived (v3, v2), v1 pruned
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/versions?jobId={jid}&relPath=notes/spec.txt", headers=get_h),
                    timeout=5,
                ) as resp:
                    vers_spec = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(vers_spec["current"]["size"], len(b"spec-v4"))
                self.assertEqual(len(vers_spec["versions"]), 2)
                v3_id = vers_spec["versions"][0]["versionId"]
                v2_id = vers_spec["versions"][1]["versionId"]

                # Download current file and historical version
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/download?jobId={jid}&relPath=notes/spec.txt", headers=get_h),
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.read(), b"spec-v4")
                    self.assertIn("attachment", resp.headers["Content-Disposition"])
                    self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
                with _NO_PROXY_OPEN(
                    urllib.request.Request(
                        f"{base}/api/jobs/download?jobId={jid}&relPath=notes/spec.txt&versionId={v2_id}",
                        headers=get_h,
                    ),
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.read(), b"spec-v2")

                # Restore v2 to custom NAS folder
                custom_dir = pool_mount / "u10001" / "data" / "RestoredOut"
                custom_dir.mkdir(parents=True, exist_ok=True)
                st_rc, rc_doc = _http_post_json(
                    f"{base}/api/jobs/restore",
                    {
                        "jobId": jid,
                        "relPath": "notes/spec.txt",
                        "versionId": v2_id,
                        "targetMode": "custom",
                        "targetDir": "/nas/pool0/u10001/data/RestoredOut",
                    },
                    post_h,
                )
                self.assertEqual((st_rc, rc_doc["ok"]), (200, True))
                self.assertEqual((custom_dir / "spec.txt").read_bytes(), b"spec-v2")
                self.assertEqual((dest / "notes/spec.txt").read_bytes(), b"spec-v4")

                # Restore v3 to original path -> active file becomes v3, previous v4 archived as pre_restore
                st_ro, ro_doc = _http_post_json(
                    f"{base}/api/jobs/restore",
                    {"jobId": jid, "relPath": "notes/spec.txt", "versionId": v3_id, "targetMode": "original"},
                    post_h,
                )
                self.assertEqual((st_ro, ro_doc["ok"]), (200, True))
                self.assertEqual((dest / "notes/spec.txt").read_bytes(), b"spec-v3")

                # Restore deleted drafts/temp.txt to original path
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/versions?jobId={jid}&relPath=drafts/temp.txt", headers=get_h),
                    timeout=5,
                ) as resp:
                    vers_del = json.loads(resp.read().decode("utf-8"))
                self.assertFalse(vers_del["current"]["exists"])
                self.assertEqual(vers_del["versions"][0]["reason"], "deleted")
                st_rd, rd_doc = _http_post_json(
                    f"{base}/api/jobs/restore",
                    {
                        "jobId": jid,
                        "relPath": "drafts/temp.txt",
                        "versionId": vers_del["versions"][0]["versionId"],
                        "targetMode": "original",
                    },
                    post_h,
                )
                self.assertEqual((st_rd, rd_doc["ok"]), (200, True))
                self.assertEqual((dest / "drafts/temp.txt").read_bytes(), b"temp-v1")

                # Update retention to days=1 and advance clock by 2 days -> prunes all old archived versions
                clock_now[0] += 86400 * 2
                st_ret, ret_doc = _http_post_json(
                    f"{base}/api/jobs/retention",
                    {"jobId": jid, "retentionPolicy": {"mode": "days", "retentionDays": 1}},
                    post_h,
                )
                self.assertEqual((st_ret, ret_doc["ok"]), (200, True))
                self.assertEqual(ret_doc["job"]["retentionPolicy"]["mode"], "days")
                self.assertEqual(ret_doc["job"]["versionArchiveCount"], 0)
                self.assertEqual(ret_doc["job"]["versionArchiveBytes"], 0)
                # Active mirror remains intact after pruning
                self.assertEqual((dest / "notes/spec.txt").read_bytes(), b"spec-v3")
                self.assertEqual((dest / "drafts/temp.txt").read_bytes(), b"temp-v1")

                # Invalid retention policy rejected with 400
                st_bad_ret, bad_ret = _http_post_json(
                    f"{base}/api/jobs/retention",
                    {"jobId": jid, "retentionPolicy": {"mode": "count", "maxVersions": 0}},
                    post_h,
                )
                self.assertEqual((st_bad_ret, bad_ret["errorCode"]), (400, "INVALID_RETENTION_POLICY"))

                # Security guardrail: companion bearer token MUST get 403 on all new admin routes
                for method, ep, payload in (
                    ("GET", f"/api/jobs/browse?jobId={jid}", None),
                    ("GET", f"/api/jobs/versions?jobId={jid}&relPath=notes/spec.txt", None),
                    ("GET", f"/api/jobs/download?jobId={jid}&relPath=notes/spec.txt", None),
                    ("POST", "/api/jobs/retention", {"jobId": jid, "retentionPolicy": {"mode": "off"}}),
                    ("POST", "/api/jobs/restore", {"jobId": jid, "relPath": "notes/spec.txt", "targetMode": "original"}),
                ):
                    if method == "POST":
                        st_f, doc_f = _http_post_json(f"{base}{ep}", payload or {}, comp_h)
                        self.assertEqual((st_f, doc_f["errorCode"]), (403, "COMPANION_ROUTE_FORBIDDEN"))
                    else:
                        req_f = urllib.request.Request(f"{base}{ep}", headers=comp_h)
                        with self.assertRaises(urllib.error.HTTPError) as ctx_f:
                            _NO_PROXY_OPEN(req_f, timeout=5)
                        try:
                            self.assertEqual(ctx_f.exception.code, 403)
                            self.assertEqual(json.loads(ctx_f.exception.read().decode("utf-8"))["errorCode"], "COMPANION_ROUTE_FORBIDDEN")
                        finally:
                            ctx_f.exception.close()

                # Path traversal & reserved dir rejection on browse/download
                for bad_ep in (
                    f"/api/jobs/browse?jobId={jid}&path=../other",
                    f"/api/jobs/browse?jobId={jid}&path=.xiaomi-pcbackup-versions",
                    f"/api/jobs/download?jobId={jid}&relPath=.xiaomi-pcbackup-versions/x.ver",
                ):
                    req_b = urllib.request.Request(f"{base}{bad_ep}", headers=get_h)
                    with self.assertRaises(urllib.error.HTTPError) as ctx_b:
                        _NO_PROXY_OPEN(req_b, timeout=5)
                    try:
                        self.assertIn(ctx_b.exception.code, (400, 403))
                    finally:
                        ctx_b.exception.close()

                # Symlink rejection on download
                secret = root / "outside-secret.txt"
                secret.write_text("top-secret", encoding="utf-8")
                os.symlink(secret, dest / "leak.txt")
                req_sym = urllib.request.Request(f"{base}/api/jobs/download?jobId={jid}&relPath=leak.txt", headers=get_h)
                with self.assertRaises(urllib.error.HTTPError) as ctx_sym:
                    _NO_PROXY_OPEN(req_sym, timeout=5)
                try:
                    self.assertIn(ctx_sym.exception.code, (400, 403))
                finally:
                    ctx_sym.exception.close()
            finally:
                srv.shutdown()
                srv.server_close()

    def test_legacy_job_without_retention_policy_defaults_off_and_preserves_del(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True)
            state_dir = root / "state"
            b1 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            j = b1.create_job(pc_name="Legacy", source_path=r"D:\Legacy", nas_target_path="/nas/pool0/u10001/data/Legacy")
            # Simulate pre-upgrade persisted pcbackup-jobs.json without retentionPolicy field
            jobs_file = state_dir / "pcbackup-jobs.json"
            raw_jobs = json.loads(jobs_file.read_text(encoding="utf-8"))
            raw_jobs["jobs"][0].pop("retentionPolicy", None)
            jobs_file.write_text(json.dumps(raw_jobs), encoding="utf-8")

            b2 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            loaded = b2.list_jobs()[0]
            self.assertEqual(loaded["retentionPolicy"]["mode"], "off")
            self.assertEqual(loaded["versionArchiveCount"], 0)

    def test_restore_in_place_with_max_versions_one_preserves_source_and_uses_delta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            jid = b.create_job(
                pc_name="MaxOne",
                source_path=r"D:\MaxOne",
                nas_target_path="/nas/pool0/u10001/data/MaxOne",
                retention_policy={"mode": "count", "maxVersions": 1},
            )["id"]
            host_root = pool_mount / "u10001" / "data" / "MaxOne"

            def _sync_batch(rel: str, data: bytes) -> None:
                sha = hashlib.sha256(data).hexdigest()
                plan = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": rel, "size": len(data), "sha256": sha}],
                    mode="batch",
                )
                sid = plan["sessionId"]
                if rel in plan["uploadPaths"]:
                    b.upload_chunk(
                        job_id=jid,
                        session_id=sid,
                        rel_path=rel,
                        offset=0,
                        chunk_bytes=data,
                        file_sha256=sha,
                    )
                b.commit_incremental_sync(job_id=jid, session_id=sid)

            _sync_batch("notes.txt", b"version-A")
            _sync_batch("notes.txt", b"version-B")

            vers_before = b.list_file_versions(job_id=jid, rel_path="notes.txt")
            self.assertEqual(len(vers_before["versions"]), 1)
            vid_a = vers_before["versions"][0]["versionId"]
            self.assertEqual(vers_before["versions"][0]["sha256"], hashlib.sha256(b"version-A").hexdigest())

            # 1) Simulated failure during publish must NOT lose source version A or leave orphan pre_restore blob
            orig_replace = b._stream_atomic_replace

            def _fail_replace(*args: Any, **kwargs: Any) -> None:
                raise OSError("simulated publish failure")

            b._stream_atomic_replace = _fail_replace  # type: ignore[method-assign]
            try:
                with self.assertRaises(OSError):
                    b.restore_file_version(
                        job_id=jid,
                        rel_path="notes.txt",
                        version_id=vid_a,
                        target_mode="original",
                    )
            finally:
                b._stream_atomic_replace = orig_replace  # type: ignore[method-assign]

            vers_after_fail = b.list_file_versions(job_id=jid, rel_path="notes.txt")
            self.assertEqual(len(vers_after_fail["versions"]), 1)
            self.assertEqual(vers_after_fail["versions"][0]["versionId"], vid_a)
            self.assertTrue(vers_after_fail["versions"][0]["available"])
            ver_blobs_after_fail = list((host_root / ".xiaomi-pcbackup-versions").glob("*.ver"))
            self.assertEqual(len(ver_blobs_after_fail), 1)
            self.assertEqual((host_root / "notes.txt").read_bytes(), b"version-B")

            # 2) Real in-place restore succeeds, archives B as pre_restore, prunes old A.ver AFTER publish,
            #    and persists manifest via delta journal (not full snapshot bypass)
            delta_path = b._manifest_delta_file(jid)
            delta_before = delta_path.stat().st_size if delta_path.exists() else 0
            res = b.restore_file_version(
                job_id=jid,
                rel_path="notes.txt",
                version_id=vid_a,
                target_mode="original",
            )
            self.assertTrue(res["ok"])
            self.assertEqual((host_root / "notes.txt").read_bytes(), b"version-A")
            self.assertEqual(res["job"]["versionArchiveCount"], 1)
            self.assertGreater(delta_path.stat().st_size, delta_before)

            vers_after = b.list_file_versions(job_id=jid, rel_path="notes.txt")
            self.assertEqual(len(vers_after["versions"]), 1)
            self.assertEqual(vers_after["versions"][0]["reason"], "pre_restore")
            self.assertEqual(vers_after["versions"][0]["sha256"], hashlib.sha256(b"version-B").hexdigest())
            self.assertTrue(vers_after["versions"][0]["available"])

    def test_archive_records_actual_content_when_nas_file_modified_externally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            jid = b.create_job(
                pc_name="DriftPC",
                source_path=r"D:\Drift",
                nas_target_path="/nas/pool0/u10001/data/Drift",
                retention_policy={"mode": "count", "maxVersions": 5},
            )["id"]
            host_root = pool_mount / "u10001" / "data" / "Drift"

            def _sync_batch(rel: str, data: bytes) -> None:
                sha = hashlib.sha256(data).hexdigest()
                plan = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": rel, "size": len(data), "sha256": sha}],
                    mode="batch",
                )
                sid = plan["sessionId"]
                if rel in plan["uploadPaths"]:
                    b.upload_chunk(
                        job_id=jid,
                        session_id=sid,
                        rel_path=rel,
                        offset=0,
                        chunk_bytes=data,
                        file_sha256=sha,
                    )
                b.commit_incremental_sync(job_id=jid, session_id=sid)

            # Initial backup writes "111"
            _sync_batch("doc.txt", b"111")
            # User edits the file directly on NAS to "NAS"
            (host_root / "doc.txt").write_bytes(b"NAS")
            # PC commits "222"
            _sync_batch("doc.txt", b"222")

            vers = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual(len(vers), 1)
            self.assertEqual(vers[0]["sha256"], hashlib.sha256(b"NAS").hexdigest())
            self.assertEqual(vers[0]["size"], 3)

            # Restoring the archived NAS-edited version succeeds without 409 CHECKSUM_MISMATCH
            restored = b.restore_file_version(
                job_id=jid,
                rel_path="doc.txt",
                version_id=vers[0]["versionId"],
                target_mode="original",
            )
            self.assertTrue(restored["ok"])
            self.assertEqual((host_root / "doc.txt").read_bytes(), b"NAS")

    def test_delete_job_unbinds_only_and_off_retention_preserves_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            jid = b.create_job(
                pc_name="LifePC",
                source_path=r"D:\Life",
                nas_target_path="/nas/pool0/u10001/data/Life",
                retention_policy={"mode": "count", "maxVersions": 5},
            )["id"]
            host_root = pool_mount / "u10001" / "data" / "Life"

            def _sync_batch(rel: str, data: bytes) -> None:
                sha = hashlib.sha256(data).hexdigest()
                plan = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": rel, "size": len(data), "sha256": sha}],
                    mode="batch",
                )
                sid = plan["sessionId"]
                if rel in plan["uploadPaths"]:
                    b.upload_chunk(
                        job_id=jid,
                        session_id=sid,
                        rel_path=rel,
                        offset=0,
                        chunk_bytes=data,
                        file_sha256=sha,
                    )
                b.commit_incremental_sync(job_id=jid, session_id=sid)

            _sync_batch("sub/report.txt", b"v1-data")
            _sync_batch("sub/report.txt", b"v2-data")

            # Turning retention OFF must NOT purge existing archived versions
            upd = b.update_job_retention(job_id=jid, retention_policy={"mode": "off"})
            self.assertEqual(upd["prunedCount"], 0)
            self.assertEqual(upd["job"]["versionArchiveCount"], 1)
            # Subsequent commit while OFF does not archive new versions, but preserves existing history
            _sync_batch("sub/report.txt", b"v3-data")
            vers = b.list_file_versions(job_id=jid, rel_path="sub/report.txt")["versions"]
            self.assertEqual(len(vers), 1)
            self.assertEqual(vers[0]["sha256"], hashlib.sha256(b"v1-data").hexdigest())

            # Deleting job only unbinds it; preserves active files, .ver blobs, readable index.json, and versions file
            versions_state_file = b._versions_file(jid)
            nas_index_file = host_root / ".xiaomi-pcbackup-versions" / "index.json"
            self.assertTrue(versions_state_file.is_file())
            self.assertTrue(nas_index_file.is_file())

            b.mutate_job(job_id=jid, action="delete")
            self.assertEqual(b.list_jobs(), [])
            self.assertEqual((host_root / "sub" / "report.txt").read_bytes(), b"v3-data")
            self.assertTrue(versions_state_file.is_file())
            self.assertTrue(nas_index_file.is_file())
            readable_idx = json.loads(nas_index_file.read_text(encoding="utf-8"))
            self.assertIn("sub/report.txt", readable_idx["files"])
            blob_name = readable_idx["files"]["sub/report.txt"][0]["blobName"]
            self.assertEqual((host_root / ".xiaomi-pcbackup-versions" / blob_name).read_bytes(), b"v1-data")

            # Restarting backend must NOT delete preserved versions mapping file
            PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertTrue(versions_state_file.is_file())
            self.assertTrue(nas_index_file.is_file())

    def test_batch_commit_interrupted_after_publish_recovers_archived_version_on_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            b1 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            jid = b1.create_job(
                pc_name="CrashPC",
                source_path=r"D:\Crash",
                nas_target_path="/nas/pool0/u10001/data/Crash",
                retention_policy={"mode": "count", "maxVersions": 5},
            )["id"]
            host_root = pool_mount / "u10001" / "data" / "Crash"

            # Commit initial file A
            sha_a = hashlib.sha256(b"payload-A").hexdigest()
            p1 = b1.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "item.bin", "size": len(b"payload-A"), "sha256": sha_a}],
                mode="batch",
            )
            b1.upload_chunk(
                job_id=jid,
                session_id=p1["sessionId"],
                rel_path="item.bin",
                offset=0,
                chunk_bytes=b"payload-A",
                file_sha256=sha_a,
            )
            b1.commit_incremental_sync(job_id=jid, session_id=p1["sessionId"])

            # Plan & upload B, then simulate crash between NAS publish and metadata confirmation
            sha_b = hashlib.sha256(b"payload-B").hexdigest()
            p2 = b1.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "item.bin", "size": len(b"payload-B"), "sha256": sha_b}],
                mode="batch",
            )
            sid2 = p2["sessionId"]
            b1.upload_chunk(
                job_id=jid,
                session_id=sid2,
                rel_path="item.bin",
                offset=0,
                chunk_bytes=b"payload-B",
                file_sha256=sha_b,
            )

            orig_persist_manifest = b1._persist_commit_manifest

            def _crash_after_publish(*args: Any, **kwargs: Any) -> None:
                raise OSError("simulated interruption between publish and metadata confirmation")

            b1._persist_commit_manifest = _crash_after_publish  # type: ignore[method-assign]
            try:
                with self.assertRaises(OSError):
                    b1.commit_incremental_sync(job_id=jid, session_id=sid2)
            finally:
                b1._persist_commit_manifest = orig_persist_manifest  # type: ignore[method-assign]

            # File B is already published on NAS and A.ver is on disk
            self.assertEqual((host_root / "item.bin").read_bytes(), b"payload-B")
            ver_blobs_before = list((host_root / ".xiaomi-pcbackup-versions").glob("*.ver"))
            self.assertEqual(len(ver_blobs_before), 1)

            # Restart backend from disk and retry the SAME session
            b2 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            commit_res = b2.commit_incremental_sync(job_id=jid, session_id=sid2)
            self.assertTrue(commit_res["ok"])
            self.assertEqual(commit_res["job"]["versionArchiveCount"], 1)
            self.assertEqual(commit_res["job"]["versionArchiveBytes"], len(b"payload-A"))

            vers = b2.list_file_versions(job_id=jid, rel_path="item.bin")["versions"]
            self.assertEqual(len(vers), 1)
            self.assertEqual(vers[0]["sha256"], sha_a)
            self.assertTrue(vers[0]["available"])
            # Must NOT duplicate the .ver blob
            ver_blobs_after = list((host_root / ".xiaomi-pcbackup-versions").glob("*.ver"))
            self.assertEqual(len(ver_blobs_after), 1)
            self.assertEqual(ver_blobs_after[0].name, ver_blobs_before[0].name)

            # And restoring A works cleanly
            rest = b2.restore_file_version(
                job_id=jid,
                rel_path="item.bin",
                version_id=vers[0]["versionId"],
                target_mode="original",
            )
            self.assertTrue(rest["ok"])
            self.assertEqual((host_root / "item.bin").read_bytes(), b"payload-A")

    def test_same_second_alternating_restores_with_max_versions_one_keep_latest_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            frozen_clock = lambda: 1700000000.0
            b = PcBackupBackend(
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                wall_clock=frozen_clock,
            )
            jid = b.create_job(
                pc_name="SameSecPC",
                source_path=r"D:\SameSec",
                nas_target_path="/nas/pool0/u10001/data/SameSec",
                retention_policy={"mode": "count", "maxVersions": 1},
            )["id"]
            host_root = pool_mount / "u10001" / "data" / "SameSec"

            def _sync(data: bytes) -> None:
                sha = hashlib.sha256(data).hexdigest()
                plan = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "doc.txt", "size": len(data), "sha256": sha}],
                    mode="batch",
                )
                sid = plan["sessionId"]
                if "doc.txt" in plan["uploadPaths"]:
                    b.upload_chunk(
                        job_id=jid,
                        session_id=sid,
                        rel_path="doc.txt",
                        offset=0,
                        chunk_bytes=data,
                        file_sha256=sha,
                    )
                b.commit_incremental_sync(job_id=jid, session_id=sid)

            sha_a = hashlib.sha256(b"content-A").hexdigest()
            sha_b = hashlib.sha256(b"content-B").hexdigest()
            _sync(b"content-A")
            _sync(b"content-B")

            # Same-second alternating restores: A -> B -> A -> (restart) -> B
            vers = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual(len(vers), 1)
            self.assertEqual(vers[0]["sha256"], sha_a)

            # 1. Restore A: current becomes A, sole history must be B
            b.restore_file_version(job_id=jid, rel_path="doc.txt", version_id=vers[0]["versionId"], target_mode="original")
            self.assertEqual((host_root / "doc.txt").read_bytes(), b"content-A")
            vers = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual(len(vers), 1)
            self.assertEqual(vers[0]["sha256"], sha_b)

            # 2. Restore B in the exact same second: current becomes B, sole history must be A (not B!)
            b.restore_file_version(job_id=jid, rel_path="doc.txt", version_id=vers[0]["versionId"], target_mode="original")
            self.assertEqual((host_root / "doc.txt").read_bytes(), b"content-B")
            vers = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual(len(vers), 1)
            self.assertEqual(vers[0]["sha256"], sha_a)

            # 3. Restore A again in the exact same second: current becomes A, sole history must be B
            b.restore_file_version(job_id=jid, rel_path="doc.txt", version_id=vers[0]["versionId"], target_mode="original")
            self.assertEqual((host_root / "doc.txt").read_bytes(), b"content-A")
            vers = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual(len(vers), 1)
            self.assertEqual(vers[0]["sha256"], sha_b)

            # 4. Restart backend with the same frozen clock and restore B: current B, sole history A
            b2 = PcBackupBackend(
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                wall_clock=frozen_clock,
            )
            vers2 = b2.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual(len(vers2), 1)
            self.assertEqual(vers2[0]["sha256"], sha_b)
            b2.restore_file_version(job_id=jid, rel_path="doc.txt", version_id=vers2[0]["versionId"], target_mode="original")
            self.assertEqual((host_root / "doc.txt").read_bytes(), b"content-B")
            vers_after = b2.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual(len(vers_after), 1)
            self.assertEqual(vers_after[0]["sha256"], sha_a)

    def test_recreating_job_on_same_dir_preserves_deleted_job_index_and_blobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            target_logical = "/nas/pool0/u10001/data/SharedDir"
            host_root = pool_mount / "u10001" / "data" / "SharedDir"

            def _sync(backend: PcBackupBackend, jid: str, rel: str, data: bytes) -> None:
                sha = hashlib.sha256(data).hexdigest()
                plan = backend.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": rel, "size": len(data), "sha256": sha}],
                    mode="batch",
                )
                sid = plan["sessionId"]
                if rel in plan["uploadPaths"]:
                    backend.upload_chunk(
                        job_id=jid,
                        session_id=sid,
                        rel_path=rel,
                        offset=0,
                        chunk_bytes=data,
                        file_sha256=sha,
                    )
                backend.commit_incremental_sync(job_id=jid, session_id=sid)

            jid1 = b.create_job(
                pc_name="OldPC",
                source_path=r"D:\Old",
                nas_target_path=target_logical,
                retention_policy={"mode": "count", "maxVersions": 1},
            )["id"]
            _sync(b, jid1, "legacy/doc.txt", b"legacy-v1")
            _sync(b, jid1, "legacy/doc.txt", b"legacy-v2")

            versions_dir = host_root / ".xiaomi-pcbackup-versions"
            job1_idx_file = versions_dir / f"index-{jid1}.json"
            shared_idx_file = versions_dir / "index.json"
            self.assertTrue(job1_idx_file.is_file())
            self.assertTrue(shared_idx_file.is_file())
            job1_idx_before = json.loads(job1_idx_file.read_text(encoding="utf-8"))
            legacy_blob_name = job1_idx_before["files"]["legacy/doc.txt"][0]["blobName"]
            legacy_blob_path = versions_dir / legacy_blob_name
            self.assertEqual(legacy_blob_path.read_bytes(), b"legacy-v1")

            # Delete job 1 and restart backend
            b.mutate_job(job_id=jid1, action="delete")
            b2 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")

            # Create job 2 on the SAME directory and commit only another new file (job2 has files={})
            jid2 = b2.create_job(
                pc_name="NewPC",
                source_path=r"D:\New",
                nas_target_path=target_logical,
                retention_policy={"mode": "count", "maxVersions": 1},
            )["id"]
            _sync(b2, jid2, "other.txt", b"other-v1")

            # Job 1's independent index, shared index mapping, and .ver blob must all remain intact
            self.assertTrue(job1_idx_file.is_file())
            self.assertEqual(json.loads(job1_idx_file.read_text(encoding="utf-8")), job1_idx_before)
            shared_after_new_file = json.loads(shared_idx_file.read_text(encoding="utf-8"))
            self.assertIn(jid1, shared_after_new_file.get("jobs", {}))
            self.assertIn("legacy/doc.txt", shared_after_new_file["jobs"][jid1]["files"])
            self.assertIn("legacy/doc.txt", shared_after_new_file["files"])
            self.assertTrue(legacy_blob_path.is_file())
            self.assertEqual(legacy_blob_path.read_bytes(), b"legacy-v1")

            # Even when job 2 archives & prunes its own versions, job 1's mapping & blob are untouched
            _sync(b2, jid2, "other.txt", b"other-v2")
            _sync(b2, jid2, "other.txt", b"other-v3")
            job2_idx_file = versions_dir / f"index-{jid2}.json"
            self.assertTrue(job2_idx_file.is_file())
            self.assertEqual(json.loads(job1_idx_file.read_text(encoding="utf-8")), job1_idx_before)
            shared_after_prune = json.loads(shared_idx_file.read_text(encoding="utf-8"))
            self.assertIn(jid1, shared_after_prune["jobs"])
            self.assertIn(jid2, shared_after_prune["jobs"])
            self.assertIn("legacy/doc.txt", shared_after_prune["files"])
            self.assertIn("other.txt", shared_after_prune["files"])
            self.assertTrue(legacy_blob_path.is_file())
            self.assertEqual(legacy_blob_path.read_bytes(), b"legacy-v1")

    def test_in_place_restore_interrupted_on_manifest_oserror_recovers_pre_restore_on_restart(self) -> None:
        for max_versions in (5, 1):
            with self.subTest(max_versions=max_versions), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pool_mount = root / "nas" / "pool0"
                (pool_mount / "u10001" / "data").mkdir(parents=True)
                state_dir = root / "state"
                b1 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
                jid = b1.create_job(
                    pc_name="RestoreCrashPC",
                    source_path=r"D:\RestoreCrash",
                    nas_target_path="/nas/pool0/u10001/data/RestoreCrash",
                    retention_policy={"mode": "count", "maxVersions": max_versions},
                )["id"]
                host_root = pool_mount / "u10001" / "data" / "RestoreCrash"

                def _sync(data: bytes) -> None:
                    sha = hashlib.sha256(data).hexdigest()
                    plan = b1.plan_incremental_sync(
                        job_id=jid,
                        files=[{"relPath": "doc.txt", "size": len(data), "sha256": sha}],
                        mode="batch",
                    )
                    sid = plan["sessionId"]
                    if "doc.txt" in plan["uploadPaths"]:
                        b1.upload_chunk(
                            job_id=jid,
                            session_id=sid,
                            rel_path="doc.txt",
                            offset=0,
                            chunk_bytes=data,
                            file_sha256=sha,
                        )
                    b1.commit_incremental_sync(job_id=jid, session_id=sid)

                sha_a = hashlib.sha256(b"version-A").hexdigest()
                sha_b = hashlib.sha256(b"version-B").hexdigest()
                _sync(b"version-A")
                _sync(b"version-B")

                vers_before = b1.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
                self.assertEqual(len(vers_before), 1)
                vid_a = vers_before[0]["versionId"]

                # Simulate an OSError during _persist_commit_manifest right after atomic replace
                orig_persist_manifest = b1._persist_commit_manifest

                def _fail_once(*args, **kwargs):
                    raise OSError("simulated manifest persist failure during in-place restore")

                b1._persist_commit_manifest = _fail_once  # type: ignore[method-assign]
                try:
                    with self.assertRaises(OSError):
                        b1.restore_file_version(
                            job_id=jid,
                            rel_path="doc.txt",
                            version_id=vid_a,
                            target_mode="original",
                        )
                finally:
                    b1._persist_commit_manifest = orig_persist_manifest  # type: ignore[method-assign]

                # On disk: file already replaced with A, intent persisted, B.ver exists
                self.assertEqual((host_root / "doc.txt").read_bytes(), b"version-A")
                self.assertTrue(b1._restore_intent_file(jid).is_file())

                # Restart backend and retry the exact same in-place restore
                b2 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
                retried = b2.restore_file_version(
                    job_id=jid,
                    rel_path="doc.txt",
                    version_id=vid_a,
                    target_mode="original",
                )
                self.assertTrue(retried["ok"])
                self.assertEqual((host_root / "doc.txt").read_bytes(), b"version-A")
                self.assertFalse(b2._restore_intent_file(jid).exists())

                # B.ver must be properly recorded in history (newest), with no duplicate pre_restore of A
                vers_after = b2.list_file_versions(job_id=jid, rel_path="doc.txt")
                self.assertEqual(vers_after["current"]["sha256"], sha_a)
                if max_versions == 1:
                    self.assertEqual(len(vers_after["versions"]), 1)
                    self.assertEqual(vers_after["versions"][0]["sha256"], sha_b)
                    self.assertEqual(vers_after["versions"][0]["reason"], "pre_restore")
                    self.assertEqual(retried["job"]["versionArchiveCount"], 1)
                else:
                    self.assertEqual(len(vers_after["versions"]), 2)
                    self.assertEqual(vers_after["versions"][0]["sha256"], sha_b)
                    self.assertEqual(vers_after["versions"][0]["reason"], "pre_restore")
                    self.assertEqual(vers_after["versions"][1]["sha256"], sha_a)
                    self.assertEqual(retried["job"]["versionArchiveCount"], 2)

        def _setup_interrupted_single_byte_restore(
            root: Path,
        ) -> tuple[Path, Path, Path, str, str, str, str]:
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            b1 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            jid = b1.create_job(
                pc_name="RestoreBranchPC",
                source_path=r"D:\RestoreBranch",
                nas_target_path="/nas/pool0/u10001/data/RestoreBranch",
                retention_policy={"mode": "count", "maxVersions": 5},
            )["id"]
            host_root = pool_mount / "u10001" / "data" / "RestoreBranch"

            def _sync(data: bytes) -> None:
                sha = hashlib.sha256(data).hexdigest()
                plan = b1.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "doc.txt", "size": len(data), "sha256": sha}],
                    mode="batch",
                )
                sid = plan["sessionId"]
                if "doc.txt" in plan["uploadPaths"]:
                    b1.upload_chunk(
                        job_id=jid,
                        session_id=sid,
                        rel_path="doc.txt",
                        offset=0,
                        chunk_bytes=data,
                        file_sha256=sha,
                    )
                b1.commit_incremental_sync(job_id=jid, session_id=sid)

            sha_a = hashlib.sha256(b"A").hexdigest()
            sha_b = hashlib.sha256(b"B").hexdigest()
            _sync(b"A")
            _sync(b"B")
            vid_a = b1.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"][0]["versionId"]

            orig_persist_manifest = b1._persist_commit_manifest

            def _fail_once(*args, **kwargs):
                raise OSError("simulated manifest persist failure during in-place restore")

            b1._persist_commit_manifest = _fail_once  # type: ignore[method-assign]
            try:
                with self.assertRaises(OSError):
                    b1.restore_file_version(
                        job_id=jid,
                        rel_path="doc.txt",
                        version_id=vid_a,
                        target_mode="original",
                    )
            finally:
                b1._persist_commit_manifest = orig_persist_manifest  # type: ignore[method-assign]

            self.assertEqual((host_root / "doc.txt").read_bytes(), b"A")
            intent_doc = json.loads(b1._restore_intent_file(jid).read_text(encoding="utf-8"))
            b_blob_name = str(intent_doc["preRestore"]["blobName"])
            self.assertTrue((host_root / ".xiaomi-pcbackup-versions" / b_blob_name).is_file())
            return pool_mount, state_dir, host_root, jid, sha_a, sha_b, b_blob_name

        with self.subTest(branch="external_edit_A_to_C_then_list_versions"), tempfile.TemporaryDirectory() as tmp:
            pool_mount, state_dir, host_root, jid, sha_a, sha_b, b_blob_name = (
                _setup_interrupted_single_byte_restore(Path(tmp))
            )
            b2 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            # User modifies A -> C in file manager, then opens version history
            (host_root / "doc.txt").write_bytes(b"C")
            vers_after = b2.list_file_versions(job_id=jid, rel_path="doc.txt")

            self.assertEqual((host_root / "doc.txt").read_bytes(), b"C")
            b_blob_path = host_root / ".xiaomi-pcbackup-versions" / b_blob_name
            self.assertTrue(b_blob_path.is_file())
            self.assertEqual(b_blob_path.read_bytes(), b"B")
            self.assertEqual(len(vers_after["versions"]), 2)
            self.assertEqual(vers_after["versions"][0]["sha256"], sha_b)
            self.assertEqual(vers_after["versions"][0]["reason"], "pre_restore")
            self.assertTrue(vers_after["versions"][0]["available"])
            self.assertEqual(vers_after["versions"][1]["sha256"], sha_a)
            # Manifest must NOT be written as A (remains B until next sync)
            self.assertNotEqual(b2._manifests[jid]["doc.txt"]["sha256"], sha_a)
            self.assertEqual(b2._manifests[jid]["doc.txt"]["sha256"], sha_b)
            self.assertFalse(b2._restore_intent_file(jid).exists())
            # All three indices map B under doc.txt
            srv_vers = json.loads(b2._versions_file(jid).read_text(encoding="utf-8"))
            job_idx = json.loads(
                (host_root / ".xiaomi-pcbackup-versions" / f"index-{jid}.json").read_text(encoding="utf-8")
            )
            shared_idx = json.loads(
                (host_root / ".xiaomi-pcbackup-versions" / "index.json").read_text(encoding="utf-8")
            )
            self.assertEqual([v["sha256"] for v in srv_vers["doc.txt"]], [sha_b, sha_a])
            self.assertEqual([v["sha256"] for v in job_idx["files"]["doc.txt"]], [sha_b, sha_a])
            self.assertEqual([v["sha256"] for v in shared_idx["files"]["doc.txt"]], [sha_b, sha_a])

        with self.subTest(branch="delete_job_reconciles_before_unbind"), tempfile.TemporaryDirectory() as tmp:
            pool_mount, state_dir, host_root, jid, sha_a, sha_b, b_blob_name = (
                _setup_interrupted_single_byte_restore(Path(tmp))
            )
            b2 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            b_blob_path = host_root / ".xiaomi-pcbackup-versions" / b_blob_name

            # If persisting version indices fails during delete, do NOT delete the only restore intent
            orig_persist_vers = b2._persist_versions_index_locked

            def _fail_vers(*args, **kwargs):
                raise OSError("simulated version index persist failure on delete")

            b2._persist_versions_index_locked = _fail_vers  # type: ignore[method-assign]
            try:
                with self.assertRaises(OSError):
                    b2.mutate_job(job_id=jid, action="delete")
            finally:
                b2._persist_versions_index_locked = orig_persist_vers  # type: ignore[method-assign]

            self.assertEqual(len(b2.list_jobs()), 1)
            self.assertTrue(b2._restore_intent_file(jid).is_file())
            self.assertTrue(b_blob_path.is_file())

            # Retry delete after restart: reconciles inside job lock before unbind
            b3 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            res = b3.mutate_job(job_id=jid, action="delete")
            self.assertTrue(res["ok"])
            self.assertEqual(b3.list_jobs(), [])
            self.assertFalse(b3._restore_intent_file(jid).exists())
            self.assertTrue(b_blob_path.is_file())
            self.assertEqual(b_blob_path.read_bytes(), b"B")

            srv_vers = json.loads(b3._versions_file(jid).read_text(encoding="utf-8"))
            job_idx = json.loads(
                (host_root / ".xiaomi-pcbackup-versions" / f"index-{jid}.json").read_text(encoding="utf-8")
            )
            shared_idx = json.loads(
                (host_root / ".xiaomi-pcbackup-versions" / "index.json").read_text(encoding="utf-8")
            )
            self.assertEqual([v["sha256"] for v in srv_vers["doc.txt"]], [sha_b, sha_a])
            self.assertEqual([v["sha256"] for v in job_idx["files"]["doc.txt"]], [sha_b, sha_a])
            self.assertEqual([v["sha256"] for v in shared_idx["files"]["doc.txt"]], [sha_b, sha_a])

    def test_prune_versions_preserves_index_and_count_on_transient_stat_eio_and_converges_on_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            target_logical = "/nas/pool0/u10001/data/PruneEio"
            host_root = pool_mount / "u10001" / "data" / "PruneEio"

            jid = b.create_job(
                pc_name="EioPC",
                source_path=r"D:\Eio",
                nas_target_path=target_logical,
                retention_policy={"mode": "count", "maxVersions": 2},
            )["id"]

            def _sync(data: bytes) -> str:
                sha = hashlib.sha256(data).hexdigest()
                plan = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "doc.txt", "size": len(data), "sha256": sha}],
                    mode="batch",
                )
                sid = plan["sessionId"]
                if "doc.txt" in plan["uploadPaths"]:
                    b.upload_chunk(
                        job_id=jid,
                        session_id=sid,
                        rel_path="doc.txt",
                        offset=0,
                        chunk_bytes=data,
                        file_sha256=sha,
                    )
                b.commit_incremental_sync(job_id=jid, session_id=sid)
                return sha

            sha_a = _sync(b"A")
            sha_b = _sync(b"B2")
            sha_c = _sync(b"C33")

            vers_before = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual([v["sha256"] for v in vers_before], [sha_b, sha_a])
            versions_dir = host_root / ".xiaomi-pcbackup-versions"
            new_blob_path = versions_dir / f"{vers_before[0]['versionId']}.ver"
            old_blob_path = versions_dir / f"{vers_before[1]['versionId']}.ver"
            self.assertTrue(new_blob_path.is_file())
            self.assertTrue(old_blob_path.is_file())

            # Inject transient EIO on os.lstat for the oldest expired .ver blob
            real_lstat = pcbackup_service.os.lstat
            old_blob_targets = {
                os.path.normcase(str(old_blob_path)),
                os.path.normcase(str(old_blob_path.resolve())),
            }

            def _flaky_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
                if isinstance(path, (str, os.PathLike)) and os.path.normcase(os.fspath(path)) in old_blob_targets:
                    raise OSError(errno.EIO, "transient I/O error")
                return real_lstat(path, *args, **kwargs)

            with mock.patch.object(pcbackup_service.os, "lstat", side_effect=_flaky_lstat):
                res_eio = b.update_job_retention(
                    job_id=jid,
                    retention_policy={"mode": "count", "maxVersions": 1},
                )

            # Uncertain I/O error: prunedCount must be 0, old .ver and all index mappings preserved
            self.assertEqual(res_eio["prunedCount"], 0)
            self.assertEqual(res_eio["job"]["versionArchiveCount"], 2)
            self.assertEqual(res_eio["job"]["versionArchiveBytes"], len(b"A") + len(b"B2"))
            self.assertTrue(old_blob_path.is_file())
            self.assertTrue(new_blob_path.is_file())
            vers_after_eio = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual([v["sha256"] for v in vers_after_eio], [sha_b, sha_a])
            srv_vers_eio = json.loads((state_dir / "manifests" / f"{jid}-versions.json").read_text(encoding="utf-8"))
            job_idx_eio = json.loads((versions_dir / f"index-{jid}.json").read_text(encoding="utf-8"))
            self.assertEqual([v["sha256"] for v in srv_vers_eio["doc.txt"]], [sha_b, sha_a])
            self.assertEqual([v["sha256"] for v in job_idx_eio["files"]["doc.txt"]], [sha_b, sha_a])

            # After I/O recovers, retry converges to 1 version and unlinks the old .ver
            res_retry = b.update_job_retention(
                job_id=jid,
                retention_policy={"mode": "count", "maxVersions": 1},
            )
            self.assertEqual(res_retry["prunedCount"], 1)
            self.assertEqual(res_retry["job"]["versionArchiveCount"], 1)
            self.assertEqual(res_retry["job"]["versionArchiveBytes"], len(b"B2"))
            self.assertFalse(old_blob_path.exists())
            self.assertTrue(new_blob_path.is_file())
            vers_converged = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual([v["sha256"] for v in vers_converged], [sha_b])
            srv_vers_done = json.loads((state_dir / "manifests" / f"{jid}-versions.json").read_text(encoding="utf-8"))
            job_idx_done = json.loads((versions_dir / f"index-{jid}.json").read_text(encoding="utf-8"))
            self.assertEqual([v["sha256"] for v in srv_vers_done["doc.txt"]], [sha_b])
            self.assertEqual([v["sha256"] for v in job_idx_done["files"]["doc.txt"]], [sha_b])

            # Explicit FileNotFoundError on an expired blob still removes stale mapping and counts pruned
            b.update_job_retention(job_id=jid, retention_policy={"mode": "count", "maxVersions": 2})
            _sync(b"D444")
            vers_two = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual([v["sha256"] for v in vers_two], [sha_c, sha_b])
            (versions_dir / f"{vers_two[1]['versionId']}.ver").unlink()
            res_missing = b.update_job_retention(
                job_id=jid,
                retention_policy={"mode": "count", "maxVersions": 1},
            )
            self.assertEqual(res_missing["prunedCount"], 1)
            self.assertEqual(res_missing["job"]["versionArchiveCount"], 1)
            vers_final = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual([v["sha256"] for v in vers_final], [sha_c])

    @staticmethod
    def _pair_test_device(
        backend: PcBackupBackend,
        *,
        label: str,
        source_id: str,
        source_path: str,
    ) -> str:
        pair = backend.create_pairing(
            nas_url="https://127.0.0.1:18443",
            cert_sha256="a" * 64,
            label=label,
        )
        b64_part = pair["pairingBundle"].split(":", 1)[1]
        b64_part += "=" * (-len(b64_part) % 4)
        pair_code = json.loads(base64.urlsafe_b64decode(b64_part).decode("utf-8"))["pairCode"]
        ex = backend.exchange_pairing(
            pair_code=pair_code,
            device_name=label,
            client_version="0.1.0",
            protocol_version=1,
            authorized_sources=[
                {
                    "sourceId": source_id,
                    "displayName": label,
                    "displayPath": source_path,
                    "available": True,
                }
            ],
        )
        return str(ex["deviceId"])

    def test_zero_change_50k_batches_skip_manifest_tombstone_writes_and_prefix_scans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            b = PcBackupBackend(state_dir=root / "state", pool_mount=pool_mount, owner_id="u10001")
            dev_id = self._pair_test_device(b, label="Bench-Zero", source_id="src-0", source_path="D:\\Work")
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-0",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/ZeroChange50K",
                schedule="manual",
            )["id"]

            empty_sha = hashlib.sha256(b"").hexdigest()
            entries_50k: dict[str, dict[str, Any]] = {
                f"d{idx // 500}/f_{idx:05d}.txt": {
                    "size": 0,
                    "sha256": empty_sha,
                    "nasStat": [100_000 + idx, 1_700_000_000_000_000_000, 1_700_000_000_000_000_000],
                }
                for idx in range(50_000)
            }
            b._manifests[jid] = entries_50k
            b._write_bounded_json(b._manifest_file(jid), entries_50k)

            manifest_path = b._manifest_file(jid)
            delta_path = b._manifest_delta_file(jid)
            tombstones_path = b._tombstones_file(jid)

            manifest_writes = 0
            tombstone_writes = 0
            delta_writes = 0
            orig_write = PcBackupBackend._write_bounded_json
            orig_append = PcBackupBackend._append_manifest_delta_bytes

            def _counting_write(path: Path, payload: Any) -> None:
                nonlocal manifest_writes, tombstone_writes
                if path == manifest_path:
                    manifest_writes += 1
                elif path == tombstones_path:
                    tombstone_writes += 1
                orig_write(path, payload)

            def _counting_append(path: Path, payload: bytes, confirmed_size: int) -> int:
                nonlocal delta_writes
                if path == delta_path:
                    delta_writes += 1
                return orig_append(path, payload, confirmed_size)

            orig_conflict = PcBackupBackend._ensure_no_foreign_path_type_conflict
            conflict_posix_calls = 0

            def _spy_conflict(root_dir: Path, **kwargs: Any) -> None:
                nonlocal conflict_posix_calls
                real_ppp = pcbackup_service.PurePosixPath

                def _counting_ppp(*args: Any, **kw: Any) -> Any:
                    nonlocal conflict_posix_calls
                    conflict_posix_calls += 1
                    return real_ppp(*args, **kw)

                with mock.patch.object(pcbackup_service, "PurePosixPath", side_effect=_counting_ppp):
                    orig_conflict(root_dir, **kwargs)

            def _fast_verify(
                _root_dir: Path,
                _rel_posix: str,
                _expected_size: int,
                _expected_sha256: str,
                saved_stat: Any = None,
                full_verify: bool = False,
            ) -> list[int] | None:
                return list(saved_stat) if isinstance(saved_stat, list) else None

            all_items = list(entries_50k.items())
            run_id = "run-zero-50k"
            with (
                mock.patch.object(PcBackupBackend, "_write_bounded_json", side_effect=_counting_write),
                mock.patch.object(PcBackupBackend, "_append_manifest_delta_bytes", side_effect=_counting_append),
                mock.patch.object(PcBackupBackend, "_ensure_no_foreign_path_type_conflict", side_effect=_spy_conflict),
                mock.patch.object(PcBackupBackend, "_verify_target_regular_file", side_effect=_fast_verify),
            ):
                for batch_idx in range(50):
                    batch_slice = all_items[batch_idx * 1000 : (batch_idx + 1) * 1000]
                    files_req = [
                        {"relPath": rel, "size": meta["size"], "sha256": meta["sha256"]}
                        for rel, meta in batch_slice
                    ]
                    plan = b.plan_incremental_sync(
                        job_id=jid,
                        files=files_req,
                        auth_device_id=dev_id,
                        mode="batch",
                        run_id=run_id,
                    )
                    self.assertEqual(plan["uploadPaths"], [])
                    b.commit_incremental_sync(
                        job_id=jid,
                        session_id=plan["sessionId"],
                        auth_device_id=dev_id,
                    )

                b.report_job_state(
                    job_id=jid,
                    auth_device_id=dev_id,
                    phase="completed",
                    run_id=run_id,
                )

            self.assertEqual(manifest_writes, 0)
            self.assertEqual(tombstone_writes, 0)
            self.assertEqual(delta_writes, 0)
            self.assertEqual(conflict_posix_calls, 0)
            self.assertFalse(delta_path.exists())

    def test_sparse_change_50k_batches_delta_journal_and_terminal_compaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            b = PcBackupBackend(state_dir=root / "state", pool_mount=pool_mount, owner_id="u10001")
            dev_id = self._pair_test_device(b, label="Bench-Sparse", source_id="src-s", source_path="D:\\Work")
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-s",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/Sparse50K",
                schedule="manual",
            )["id"]

            empty_sha = hashlib.sha256(b"").hexdigest()
            entries_50k: dict[str, dict[str, Any]] = {
                f"d{idx // 500}/f_{idx:05d}.txt": {
                    "size": 0,
                    "sha256": empty_sha,
                    "nasStat": [200_000 + idx, 1_700_000_000_000_000_000, 1_700_000_000_000_000_000],
                }
                for idx in range(50_000)
            }
            b._manifests[jid] = entries_50k
            b._write_bounded_json(b._manifest_file(jid), entries_50k)

            manifest_path = b._manifest_file(jid)
            delta_path = b._manifest_delta_file(jid)
            tombstones_path = b._tombstones_file(jid)
            base_manifest_size = manifest_path.stat().st_size
            self.assertGreater(base_manifest_size, 4 * 1024 * 1024)

            manifest_writes = 0
            tombstone_writes = 0
            delta_write_bytes = 0
            delta_appends = 0
            orig_write = PcBackupBackend._write_bounded_json
            orig_append = PcBackupBackend._append_manifest_delta_bytes
            orig_verify = PcBackupBackend._verify_target_regular_file

            def _counting_write(path: Path, payload: Any) -> None:
                nonlocal manifest_writes, tombstone_writes
                if path == manifest_path:
                    manifest_writes += 1
                elif path == tombstones_path:
                    tombstone_writes += 1
                orig_write(path, payload)

            def _counting_append(path: Path, payload: bytes, confirmed_size: int) -> int:
                nonlocal delta_write_bytes, delta_appends
                if path == delta_path:
                    delta_appends += 1
                    delta_write_bytes += len(payload)
                return orig_append(path, payload, confirmed_size)

            changed_rels: set[str] = set()

            def _hybrid_verify(
                root_dir: Path,
                rel_posix: str,
                expected_size: int,
                expected_sha256: str,
                saved_stat: Any = None,
                full_verify: bool = False,
            ) -> list[int] | None:
                if rel_posix in changed_rels:
                    return orig_verify(
                        root_dir,
                        rel_posix,
                        expected_size,
                        expected_sha256,
                        saved_stat,
                        full_verify=full_verify,
                    )
                return list(saved_stat) if isinstance(saved_stat, list) else None

            all_keys = list(entries_50k.keys())
            run_id = "run-sparse-50k"
            with (
                mock.patch.object(PcBackupBackend, "_write_bounded_json", side_effect=_counting_write),
                mock.patch.object(PcBackupBackend, "_append_manifest_delta_bytes", side_effect=_counting_append),
                mock.patch.object(PcBackupBackend, "_verify_target_regular_file", side_effect=_hybrid_verify),
            ):
                for batch_idx in range(50):
                    batch_keys = all_keys[batch_idx * 1000 : (batch_idx + 1) * 1000]
                    changed_rel = batch_keys[0]
                    changed_rels.add(changed_rel)
                    new_data = f"updated-batch-{batch_idx:02d}".encode("utf-8")
                    new_sha = hashlib.sha256(new_data).hexdigest()

                    files_req = [
                        {"relPath": changed_rel, "size": len(new_data), "sha256": new_sha}
                    ] + [
                        {"relPath": rel, "size": 0, "sha256": empty_sha}
                        for rel in batch_keys[1:]
                    ]
                    plan = b.plan_incremental_sync(
                        job_id=jid,
                        files=files_req,
                        auth_device_id=dev_id,
                        mode="batch",
                        run_id=run_id,
                    )
                    self.assertEqual(plan["uploadPaths"], [changed_rel])
                    b.upload_chunk(
                        job_id=jid,
                        session_id=plan["sessionId"],
                        rel_path=changed_rel,
                        offset=0,
                        chunk_bytes=new_data,
                        file_sha256=new_sha,
                        auth_device_id=dev_id,
                    )
                    b.commit_incremental_sync(
                        job_id=jid,
                        session_id=plan["sessionId"],
                        auth_device_id=dev_id,
                    )

                # Before terminal report: zero full-manifest rewrites, 50 small delta appends!
                self.assertEqual(manifest_writes, 0)
                self.assertEqual(tombstone_writes, 0)
                self.assertEqual(delta_appends, 50)
                self.assertLess(delta_write_bytes, 32 * 1024)
                self.assertTrue(delta_path.is_file())
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(os.lstat(delta_path).st_mode), 0o600)

                # Terminal run phase compacts manifest once and deletes delta file
                b.report_job_state(
                    job_id=jid,
                    auth_device_id=dev_id,
                    phase="completed",
                    run_id=run_id,
                )
                self.assertEqual(manifest_writes, 1)
                self.assertFalse(delta_path.exists())

            # Reload from disk and confirm all 50 sparse updates survived compaction
            b_reloaded = PcBackupBackend(state_dir=root / "state", pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(len(b_reloaded._manifests[jid]), 50_000)
            for batch_idx in range(50):
                rel = all_keys[batch_idx * 1000]
                expected_sha = hashlib.sha256(f"updated-batch-{batch_idx:02d}".encode("utf-8")).hexdigest()
                self.assertEqual(b_reloaded._manifests[jid][rel]["sha256"], expected_sha)

            # Threshold-triggered mid-run compaction & full-mode delta cleanup
            b_small = PcBackupBackend(state_dir=root / "state-small", pool_mount=pool_mount, owner_id="u10001")
            b_small.MANIFEST_DELTA_MAX_ENTRIES = 2
            dev_s = self._pair_test_device(b_small, label="Thresh", source_id="src-t", source_path="D:\\T")
            jid_s = b_small.create_job(
                device_id=dev_s,
                source_id="src-t",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/ThreshJob",
                schedule="manual",
            )["id"]
            for i in range(3):
                data = f"file-{i}".encode("utf-8")
                sha = hashlib.sha256(data).hexdigest()
                pl = b_small.plan_incremental_sync(
                    job_id=jid_s,
                    files=[{"relPath": f"f{i}.txt", "size": len(data), "sha256": sha}],
                    auth_device_id=dev_s,
                    mode="batch",
                    run_id="run-thresh",
                )
                b_small.upload_chunk(
                    job_id=jid_s,
                    session_id=pl["sessionId"],
                    rel_path=f"f{i}.txt",
                    offset=0,
                    chunk_bytes=data,
                    file_sha256=sha,
                    auth_device_id=dev_s,
                )
                b_small.commit_incremental_sync(job_id=jid_s, session_id=pl["sessionId"], auth_device_id=dev_s)
                if i < 2:
                    self.assertTrue(b_small._manifest_delta_file(jid_s).exists())
                else:
                    # 3rd entry exceeds MANIFEST_DELTA_MAX_ENTRIES=2 -> compacts & removes delta
                    self.assertFalse(b_small._manifest_delta_file(jid_s).exists())
                    self.assertTrue(b_small._manifest_file(jid_s).exists())

            # Full mode commit clears any existing delta file
            data_extra = b"extra"
            sha_extra = hashlib.sha256(data_extra).hexdigest()
            pl_b = b_small.plan_incremental_sync(
                job_id=jid_s,
                files=[{"relPath": "extra.txt", "size": len(data_extra), "sha256": sha_extra}],
                auth_device_id=dev_s,
                mode="batch",
                run_id="run-full-clear",
            )
            b_small.upload_chunk(
                job_id=jid_s,
                session_id=pl_b["sessionId"],
                rel_path="extra.txt",
                offset=0,
                chunk_bytes=data_extra,
                file_sha256=sha_extra,
                auth_device_id=dev_s,
            )
            b_small.commit_incremental_sync(job_id=jid_s, session_id=pl_b["sessionId"], auth_device_id=dev_s)
            self.assertTrue(b_small._manifest_delta_file(jid_s).exists())

            pl_full = b_small.plan_incremental_sync(
                job_id=jid_s,
                files=[{"relPath": "extra.txt", "size": len(data_extra), "sha256": sha_extra}],
                auth_device_id=dev_s,
                mode="full",
                run_id="run-full-clear",
            )
            b_small.commit_incremental_sync(job_id=jid_s, session_id=pl_full["sessionId"], auth_device_id=dev_s)
            self.assertFalse(b_small._manifest_delta_file(jid_s).exists())
            self.assertEqual(set(b_small._manifests[jid_s]), {"extra.txt"})

    def test_lazy_conflict_scan_semantics_and_zero_prefix_builds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            committed_manifest: dict[str, dict[str, Any]] = {
                f"tracked_dir/sub_{i // 50}/f_{i:04d}.txt": {"size": 1, "sha256": "a" * 64}
                for i in range(2_000)
            }
            real_ppp = pcbackup_service.PurePosixPath

            def _run_and_count(upload_paths: list[str]) -> int:
                calls = 0

                def _counting_ppp(*args: Any, **kw: Any) -> Any:
                    nonlocal calls
                    calls += 1
                    return real_ppp(*args, **kw)

                with mock.patch.object(pcbackup_service, "PurePosixPath", side_effect=_counting_ppp):
                    PcBackupBackend._ensure_no_foreign_path_type_conflict(
                        root,
                        upload_paths=upload_paths,
                        deleted_set=set(),
                        committed_manifest=committed_manifest,
                        file_tombstones={},
                        dir_tombstones={},
                    )
                return calls

            # 1. Empty upload_paths returns immediately with 0 PurePosixPath calls
            self.assertEqual(_run_and_count([]), 0)

            # 2. Normal file uploads (non-existent or tracked regular file) never scan committed_manifest
            existing_tracked = root / "tracked_dir" / "sub_0" / "f_0000.txt"
            existing_tracked.parent.mkdir(parents=True, exist_ok=True)
            existing_tracked.write_bytes(b"x")
            self.assertEqual(_run_and_count(["brand_new.txt", "tracked_dir/sub_0/f_0000.txt"]), 2)

            # 3. Foreign regular file raises PATH_TYPE_CONFLICT without scanning committed_manifest
            (root / "foreign.txt").write_bytes(b"foreign")
            calls_foreign_file = 0

            def _count_ff(*args: Any, **kw: Any) -> Any:
                nonlocal calls_foreign_file
                calls_foreign_file += 1
                return real_ppp(*args, **kw)

            with (
                mock.patch.object(pcbackup_service, "PurePosixPath", side_effect=_count_ff),
                self.assertRaises(SecurityBoundaryError) as ctx_ff,
            ):
                PcBackupBackend._ensure_no_foreign_path_type_conflict(
                    root,
                    upload_paths=["foreign.txt"],
                    deleted_set=set(),
                    committed_manifest=committed_manifest,
                    file_tombstones={},
                    dir_tombstones={},
                )
            self.assertEqual(ctx_ff.exception.code, "PATH_TYPE_CONFLICT")
            self.assertEqual(calls_foreign_file, 1)

            # 4. Foreign directory raises PATH_TYPE_CONFLICT (lazily builds tracked_dirs)
            (root / "foreign_dir").mkdir()
            with self.assertRaises(SecurityBoundaryError) as ctx_fd:
                PcBackupBackend._ensure_no_foreign_path_type_conflict(
                    root,
                    upload_paths=["foreign_dir"],
                    deleted_set=set(),
                    committed_manifest=committed_manifest,
                    file_tombstones={},
                    dir_tombstones={},
                )
            self.assertEqual(ctx_fd.exception.code, "PATH_TYPE_CONFLICT")

            # 5. Tracked directory with only committed files allows Dir -> File transition
            self.assertGreater(_run_and_count(["tracked_dir"]), 2_000)

            # 6. Tracked directory containing a foreign file raises PATH_TYPE_CONFLICT
            (root / "tracked_dir" / "sub_0" / "intruder.txt").write_bytes(b"nope")
            with self.assertRaises(SecurityBoundaryError) as ctx_td:
                PcBackupBackend._ensure_no_foreign_path_type_conflict(
                    root,
                    upload_paths=["tracked_dir"],
                    deleted_set=set(),
                    committed_manifest=committed_manifest,
                    file_tombstones={},
                    dir_tombstones={},
                )
            self.assertEqual(ctx_td.exception.code, "PATH_TYPE_CONFLICT")

    def test_delta_journal_crash_recovery_and_truncated_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            state_dir = root / "state"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            dev_id = self._pair_test_device(b, label="Crash-PC", source_id="src-c", source_path="D:\\C")
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-c",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/CrashRecover",
                schedule="manual",
            )["id"]

            # Seed a base manifest via full-mode commit
            base_data = b"base-v1"
            base_sha = hashlib.sha256(base_data).hexdigest()
            p0 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "base.txt", "size": len(base_data), "sha256": base_sha}],
                auth_device_id=dev_id,
                mode="full",
                run_id="run-base",
            )
            b.upload_chunk(
                job_id=jid,
                session_id=p0["sessionId"],
                rel_path="base.txt",
                offset=0,
                chunk_bytes=base_data,
                file_sha256=base_sha,
                auth_device_id=dev_id,
            )
            b.commit_incremental_sync(job_id=jid, session_id=p0["sessionId"], auth_device_id=dev_id)
            self.assertTrue(b._manifest_file(jid).is_file())
            self.assertFalse(b._manifest_delta_file(jid).exists())

            # Commit two batches without terminal report_job_state -> persisted in delta file
            for rel, payload in (("b1.txt", b"batch-one"), ("b2.txt", b"batch-two")):
                sha = hashlib.sha256(payload).hexdigest()
                pl = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": rel, "size": len(payload), "sha256": sha}],
                    auth_device_id=dev_id,
                    mode="batch",
                    run_id="run-crash",
                )
                b.upload_chunk(
                    job_id=jid,
                    session_id=pl["sessionId"],
                    rel_path=rel,
                    offset=0,
                    chunk_bytes=payload,
                    file_sha256=sha,
                    auth_device_id=dev_id,
                )
                b.commit_incremental_sync(job_id=jid, session_id=pl["sessionId"], auth_device_id=dev_id)

            delta_path = b._manifest_delta_file(jid)
            self.assertTrue(delta_path.is_file())
            self.assertEqual(len(delta_path.read_bytes().splitlines()), 2)

            # A same-process retry must never append past a short, unconfirmed JSONL row.
            base_file = pool_mount / "u10001/data/PC-Backup/CrashRecover/base.txt"
            st = base_file.stat()
            os.utime(base_file, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
            refresh = b.plan_incremental_sync(
                job_id=jid, mode="batch",
                files=[{"relPath": "base.txt", "size": len(base_data), "sha256": base_sha}],
            )
            self.assertEqual(refresh["uploadPaths"], [])
            real_write = os.write

            def short_write(fd, data):
                if os.path.samestat(os.fstat(fd), delta_path.stat()):
                    if data.startswith(b"{"):
                        return real_write(fd, data[:9])
                    raise OSError(errno.ENOSPC, "delta full")
                return real_write(fd, data)

            with mock.patch.object(os, "write", side_effect=short_write), self.assertRaises(OSError):
                b.commit_incremental_sync(job_id=jid, session_id=refresh["sessionId"])
            b.commit_incremental_sync(job_id=jid, session_id=refresh["sessionId"])

            # 1. Clean restart before compaction recovers both delta batches
            b_restarted = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(set(b_restarted._manifests[jid]), {"base.txt", "b1.txt", "b2.txt"})
            self.assertEqual(b_restarted._manifests[jid]["base.txt"]["nasStat"][1], base_file.stat().st_mtime_ns)
            self.assertEqual(b_restarted._manifests[jid]["b1.txt"]["sha256"], hashlib.sha256(b"batch-one").hexdigest())
            self.assertEqual(b_restarted._manifests[jid]["b2.txt"]["sha256"], hashlib.sha256(b"batch-two").hexdigest())

            # 2. Simulate power loss mid-append leaving a truncated trailing JSONL line
            with open(delta_path, "ab") as fh:
                fh.write(b'{"v":1,"set":{"truncated.txt":{"size":42,"sha256":"dead')

            b_recovered = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(set(b_recovered._manifests[jid]), {"base.txt", "b1.txt", "b2.txt"})
            self.assertNotIn("truncated.txt", b_recovered._manifests[jid])
            self.assertFalse(delta_path.exists())

            # Subsequent batch commit works cleanly after truncated-tail recovery
            b3_data = b"batch-three"
            b3_sha = hashlib.sha256(b3_data).hexdigest()
            pl3 = b_recovered.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "b3.txt", "size": len(b3_data), "sha256": b3_sha}],
                auth_device_id=dev_id,
                mode="batch",
                run_id="run-after-recover",
            )
            b_recovered.upload_chunk(
                job_id=jid,
                session_id=pl3["sessionId"],
                rel_path="b3.txt",
                offset=0,
                chunk_bytes=b3_data,
                file_sha256=b3_sha,
                auth_device_id=dev_id,
            )
            b_recovered.commit_incremental_sync(job_id=jid, session_id=pl3["sessionId"], auth_device_id=dev_id)
            self.assertIn("b3.txt", b_recovered._manifests[jid])
            self.assertTrue(delta_path.is_file())

            # 3. Mid-file corruption (not trailing) must fail closed with CORRUPTED_STATE_JSON
            delta_path.write_bytes(b'{"corrupt-mid-line\n{"v":1,"set":{"ok.txt":{"size":1,"sha256":"' + b"0" * 64 + b'"}}}\n')
            with self.assertRaises(SecurityBoundaryError) as ctx_corrupt:
                PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(ctx_corrupt.exception.code, "CORRUPTED_STATE_JSON")

    def test_delta_journal_survives_state_dir_copy_restore_and_handles_staleness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            state_dir = root / "state-orig"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            dev_id = self._pair_test_device(b, label="Copy-PC", source_id="src-cp", source_path="D:\\CP")
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-cp",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/CopyRestore",
                schedule="manual",
            )["id"]

            # 1. Full commit writes snapshot; batch commit appends uncompacted delta
            base_data = b"base-content"
            base_sha = hashlib.sha256(base_data).hexdigest()
            p0 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "base.txt", "size": len(base_data), "sha256": base_sha}],
                auth_device_id=dev_id,
                mode="full",
                run_id="run-cp-0",
            )
            b.upload_chunk(
                job_id=jid,
                session_id=p0["sessionId"],
                rel_path="base.txt",
                offset=0,
                chunk_bytes=base_data,
                file_sha256=base_sha,
                auth_device_id=dev_id,
            )
            b.commit_incremental_sync(job_id=jid, session_id=p0["sessionId"], auth_device_id=dev_id)

            b1_data = b"batch-after-base"
            b1_sha = hashlib.sha256(b1_data).hexdigest()
            p1 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "b1.txt", "size": len(b1_data), "sha256": b1_sha}],
                auth_device_id=dev_id,
                mode="batch",
                run_id="run-cp-1",
            )
            b.upload_chunk(
                job_id=jid,
                session_id=p1["sessionId"],
                rel_path="b1.txt",
                offset=0,
                chunk_bytes=b1_data,
                file_sha256=b1_sha,
                auth_device_id=dev_id,
            )
            b.commit_incremental_sync(job_id=jid, session_id=p1["sessionId"], auth_device_id=dev_id)
            self.assertTrue(b._manifest_delta_file(jid).is_file())

            # 2. Byte-for-byte copy of state_dir changes inode on POSIX; both entries must load & delta stays intact
            restored_state_dir = root / "state-restored"
            shutil.copytree(state_dir, restored_state_dir)
            if os.name != "nt":
                self.assertNotEqual(
                    os.lstat(state_dir / "manifests" / f"{jid}.json").st_ino,
                    os.lstat(restored_state_dir / "manifests" / f"{jid}.json").st_ino,
                )

            b_restored = PcBackupBackend(state_dir=restored_state_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(set(b_restored._manifests[jid]), {"base.txt", "b1.txt"})
            self.assertEqual(b_restored._manifests[jid]["b1.txt"]["sha256"], b1_sha)
            self.assertTrue(b_restored._manifest_delta_file(jid).is_file())

            # Next plan against restored state sees both files as unchanged (no PATH_TYPE_CONFLICT)
            p_check = b_restored.plan_incremental_sync(
                job_id=jid,
                files=[
                    {"relPath": "base.txt", "size": len(base_data), "sha256": base_sha},
                    {"relPath": "b1.txt", "size": len(b1_data), "sha256": b1_sha},
                ],
                auth_device_id=dev_id,
                mode="batch",
                run_id="run-cp-2",
            )
            self.assertEqual(p_check["uploadPaths"], [])

            # 3. If base snapshot is missing (staleness unconfirmed), do not discard delta journal
            missing_snap_dir = root / "state-missing-snap"
            shutil.copytree(state_dir, missing_snap_dir)
            (missing_snap_dir / "manifests" / f"{jid}.json").unlink()
            b_missing_snap = PcBackupBackend(state_dir=missing_snap_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertIn("b1.txt", b_missing_snap._manifests[jid])
            self.assertTrue(b_missing_snap._manifest_delta_file(jid).is_file())

            # 4. If snapshot was replaced by a newer snapshot (crash before delta unlink), confirmed stale delta is cleaned
            stale_dir = root / "state-stale-delta"
            shutil.copytree(state_dir, stale_dir)
            newer_snapshot = {
                "base.txt": b_restored._manifests[jid]["base.txt"],
                "b1.txt": b_restored._manifests[jid]["b1.txt"],
                "newer.txt": {"size": 1, "sha256": "f" * 64},
            }
            PcBackupBackend._write_bounded_json(stale_dir / "manifests" / f"{jid}.json", newer_snapshot)
            b_stale = PcBackupBackend(state_dir=stale_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(set(b_stale._manifests[jid]), {"base.txt", "b1.txt", "newer.txt"})
            self.assertFalse(b_stale._manifest_delta_file(jid).exists())

    def test_delta_journal_enforces_merged_manifest_limit_and_compacts_before_terminal_persist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            state_dir = root / "state-cap"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            dev_id = self._pair_test_device(b, label="Cap-PC", source_id="src-cap", source_path="D:\\Cap")
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-cap",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/CapLimit",
                schedule="manual",
            )["id"]

            # Seed base manifest (~40 entries, ~6.4 KiB)
            empty_sha = hashlib.sha256(b"").hexdigest()
            base_manifest: dict[str, dict[str, Any]] = {
                f"seed_{i:02d}.txt": {
                    "size": 0,
                    "sha256": empty_sha,
                    "nasStat": [10_000 + i, 1_700_000_000_000_000_000, 1_700_000_000_000_000_000],
                }
                for i in range(40)
            }
            b._manifests[jid] = dict(base_manifest)
            b._write_bounded_json(b._manifest_file(jid), base_manifest)
            base_bytes = b._manifest_file(jid).stat().st_size

            # Allow 1 additional 1-byte file (~155 B), reject the 2nd before confirming the batch
            scaled_limit = base_bytes + 220
            run_id = "run-cap-limit"
            with mock.patch.object(PcBackupBackend, "MAX_STATE_JSON_BYTES", scaled_limit):
                b.report_job_state(job_id=jid, auth_device_id=dev_id, phase="scanning", run_id=run_id)

                # Batch 1 fits within scaled_limit
                d1 = b"a"
                s1 = hashlib.sha256(d1).hexdigest()
                p1 = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "f1.txt", "size": 1, "sha256": s1}],
                    auth_device_id=dev_id,
                    mode="batch",
                    run_id=run_id,
                )
                b.upload_chunk(
                    job_id=jid,
                    session_id=p1["sessionId"],
                    rel_path="f1.txt",
                    offset=0,
                    chunk_bytes=d1,
                    file_sha256=s1,
                    auth_device_id=dev_id,
                )
                b.commit_incremental_sync(job_id=jid, session_id=p1["sessionId"], auth_device_id=dev_id)
                self.assertIn("f1.txt", b._manifests[jid])
                # Verify incremental accounting matches exact compact JSON encoding byte-for-byte
                exact_len = len(
                    (json.dumps(b._manifests[jid], ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                )
                self.assertEqual(b._manifest_encoded_meta[jid], (len(b._manifests[jid]), exact_len))

                # Batch 2 pushes merged manifest over scaled_limit -> rejected BEFORE confirming batch
                d2 = b"b"
                s2 = hashlib.sha256(d2).hexdigest()
                p2 = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "f2.txt", "size": 1, "sha256": s2}],
                    auth_device_id=dev_id,
                    mode="batch",
                    run_id=run_id,
                )
                b.upload_chunk(
                    job_id=jid,
                    session_id=p2["sessionId"],
                    rel_path="f2.txt",
                    offset=0,
                    chunk_bytes=d2,
                    file_sha256=s2,
                    auth_device_id=dev_id,
                )
                with self.assertRaises(SecurityBoundaryError) as ctx_cap:
                    b.commit_incremental_sync(job_id=jid, session_id=p2["sessionId"], auth_device_id=dev_id)
                self.assertEqual(ctx_cap.exception.code, "MANIFEST_TOO_LARGE")
                self.assertNotIn("f2.txt", b._manifests[jid])

                # Job must NOT be marked completed in memory or on disk after restart
                job_now = next(j for j in b._state["jobs"] if j["id"] == jid)
                self.assertNotEqual(job_now["status"], "completed")
                self.assertFalse(job_now["serverConfirmedCompleted"])

                b_restarted = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
                job_restarted = next(j for j in b_restarted._state["jobs"] if j["id"] == jid)
                self.assertNotEqual(job_restarted["status"], "completed")
                self.assertFalse(job_restarted["serverConfirmedCompleted"])

            # Terminal report_job_state must compact BEFORE persisting terminal status/reportSummary
            b2 = PcBackupBackend(state_dir=root / "state-term", pool_mount=pool_mount, owner_id="u10001")
            dev2 = self._pair_test_device(b2, label="Term-PC", source_id="src-term", source_path="D:\\Term")
            jid2 = b2.create_job(
                device_id=dev2,
                source_id="src-term",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/TermCompact",
                schedule="manual",
            )["id"]
            d_t = b"x"
            s_t = hashlib.sha256(d_t).hexdigest()
            pt = b2.plan_incremental_sync(
                job_id=jid2,
                files=[{"relPath": "t.txt", "size": 1, "sha256": s_t}],
                auth_device_id=dev2,
                mode="batch",
                run_id="run-term",
            )
            b2.upload_chunk(
                job_id=jid2,
                session_id=pt["sessionId"],
                rel_path="t.txt",
                offset=0,
                chunk_bytes=d_t,
                file_sha256=s_t,
                auth_device_id=dev2,
            )
            b2.commit_incremental_sync(job_id=jid2, session_id=pt["sessionId"], auth_device_id=dev2)
            # Transition to confirming so persisted status on disk is NOT completed
            b2.report_job_state(job_id=jid2, auth_device_id=dev2, phase="confirming", run_id="run-term")
            self.assertEqual(next(j for j in b2._state["jobs"] if j["id"] == jid2)["status"], "confirming")

            with (
                mock.patch.object(
                    b2,
                    "_compact_manifest_locked",
                    side_effect=SecurityBoundaryError("MANIFEST_TOO_LARGE", "boom", 400),
                ),
                self.assertRaises(SecurityBoundaryError) as ctx_term,
            ):
                b2.report_job_state(
                    job_id=jid2,
                    auth_device_id=dev2,
                    phase="completed",
                    run_id="run-term",
                    report_summary={"backedUp": 1, "unchanged": 0, "filtered": 0, "skipped": 0, "failed": 0},
                )
            self.assertEqual(ctx_term.exception.code, "MANIFEST_TOO_LARGE")
            # Persisted state must still be confirming (NOT completed) after restart
            b2_restarted = PcBackupBackend(state_dir=root / "state-term", pool_mount=pool_mount, owner_id="u10001")
            j2_restarted = next(j for j in b2_restarted._state["jobs"] if j["id"] == jid2)
            self.assertEqual(j2_restarted["status"], "confirming")
            self.assertIsNone(j2_restarted.get("reportSummary"))

    def test_delta_journal_missing_trailing_newline_repairs_before_next_append(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            state_dir = root / "state-nl"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            dev_id = self._pair_test_device(b, label="NL-PC", source_id="src-nl", source_path="D:\\NL")
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-nl",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/MissingNewline",
                schedule="manual",
            )["id"]

            # Seed base.txt via full commit
            base_data = b"base"
            base_sha = hashlib.sha256(base_data).hexdigest()
            p0 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "base.txt", "size": len(base_data), "sha256": base_sha}],
                auth_device_id=dev_id,
                mode="full",
                run_id="run-nl-0",
            )
            b.upload_chunk(
                job_id=jid,
                session_id=p0["sessionId"],
                rel_path="base.txt",
                offset=0,
                chunk_bytes=base_data,
                file_sha256=base_sha,
                auth_device_id=dev_id,
            )
            b.commit_incremental_sync(job_id=jid, session_id=p0["sessionId"], auth_device_id=dev_id)

            # Batch 1 appends a complete JSON record; strip ONLY the trailing '\n'
            b1_data = b"batch-1"
            b1_sha = hashlib.sha256(b1_data).hexdigest()
            p1 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "b1.txt", "size": len(b1_data), "sha256": b1_sha}],
                auth_device_id=dev_id,
                mode="batch",
                run_id="run-nl-1",
            )
            b.upload_chunk(
                job_id=jid,
                session_id=p1["sessionId"],
                rel_path="b1.txt",
                offset=0,
                chunk_bytes=b1_data,
                file_sha256=b1_sha,
                auth_device_id=dev_id,
            )
            b.commit_incremental_sync(job_id=jid, session_id=p1["sessionId"], auth_device_id=dev_id)

            delta_path = b._manifest_delta_file(jid)
            raw_delta = delta_path.read_bytes()
            self.assertTrue(raw_delta.endswith(b"\n"))
            delta_path.write_bytes(raw_delta[:-1])

            # Restart 1: replays complete record and compacts/repairs line boundary
            b_r1 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(set(b_r1._manifests[jid]), {"base.txt", "b1.txt"})
            self.assertFalse(delta_path.exists())

            # Batch 2 commits cleanly after Restart 1
            b2_data = b"batch-2"
            b2_sha = hashlib.sha256(b2_data).hexdigest()
            p2 = b_r1.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "b2.txt", "size": len(b2_data), "sha256": b2_sha}],
                auth_device_id=dev_id,
                mode="batch",
                run_id="run-nl-2",
            )
            b_r1.upload_chunk(
                job_id=jid,
                session_id=p2["sessionId"],
                rel_path="b2.txt",
                offset=0,
                chunk_bytes=b2_data,
                file_sha256=b2_sha,
                auth_device_id=dev_id,
            )
            b_r1.commit_incremental_sync(job_id=jid, session_id=p2["sessionId"], auth_device_id=dev_id)
            self.assertTrue(delta_path.is_file())

            # Restart 2: all 3 files survive without line concatenation or PATH_TYPE_CONFLICT
            b_r2 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(set(b_r2._manifests[jid]), {"base.txt", "b1.txt", "b2.txt"})
            p_verify = b_r2.plan_incremental_sync(
                job_id=jid,
                files=[
                    {"relPath": "base.txt", "size": len(base_data), "sha256": base_sha},
                    {"relPath": "b1.txt", "size": len(b1_data), "sha256": b1_sha},
                    {"relPath": "b2.txt", "size": len(b2_data), "sha256": b2_sha},
                ],
                auth_device_id=dev_id,
                mode="batch",
                run_id="run-nl-3",
            )
            self.assertEqual(p_verify["uploadPaths"], [])

    def test_delta_journal_capacity_retry_same_session_and_restart_preserves_unconfirmed_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            state_dir = root / "state-cap-retry"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            dev_id = self._pair_test_device(b, label="CapRetry-PC", source_id="src-cap-retry", source_path="D:\\CapRetry")
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-cap-retry",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/CapRetry",
                schedule="manual",
            )["id"]

            # Seed 40 real files via full commit
            seed_files: list[dict[str, Any]] = []
            seed_payload = b"0"
            seed_sha = hashlib.sha256(seed_payload).hexdigest()
            for i in range(40):
                seed_files.append({"relPath": f"seed_{i:02d}.txt", "size": 1, "sha256": seed_sha})
            p0 = b.plan_incremental_sync(
                job_id=jid,
                files=seed_files,
                auth_device_id=dev_id,
                mode="full",
                run_id="run-cap-retry-0",
            )
            for item in seed_files:
                b.upload_chunk(
                    job_id=jid,
                    session_id=p0["sessionId"],
                    rel_path=item["relPath"],
                    offset=0,
                    chunk_bytes=seed_payload,
                    file_sha256=seed_sha,
                    auth_device_id=dev_id,
                )
            b.commit_incremental_sync(job_id=jid, session_id=p0["sessionId"], auth_device_id=dev_id)
            base_bytes = b._manifest_file(jid).stat().st_size
            self.assertEqual(len(b._manifests[jid]), 40)

            # Proportionally scaled limit: allow 41st 1B file, reject 42nd 1B file
            scaled_limit = base_bytes + 215
            run_id = "run-cap-retry-1"
            with mock.patch.object(PcBackupBackend, "MAX_STATE_JSON_BYTES", scaled_limit):
                b.report_job_state(job_id=jid, auth_device_id=dev_id, phase="scanning", run_id=run_id)

                # 41st file commits normally
                d41 = b"1"
                s41 = hashlib.sha256(d41).hexdigest()
                p41 = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "f41.txt", "size": 1, "sha256": s41}],
                    auth_device_id=dev_id,
                    mode="batch",
                    run_id=run_id,
                )
                b.upload_chunk(
                    job_id=jid,
                    session_id=p41["sessionId"],
                    rel_path="f41.txt",
                    offset=0,
                    chunk_bytes=d41,
                    file_sha256=s41,
                    auth_device_id=dev_id,
                )
                b.commit_incremental_sync(job_id=jid, session_id=p41["sessionId"], auth_device_id=dev_id)
                self.assertEqual(len(b._manifests[jid]), 41)

                # 42nd file exceeds scaled_limit
                d42 = b"2"
                s42 = hashlib.sha256(d42).hexdigest()
                p42 = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "f42.txt", "size": 1, "sha256": s42}],
                    auth_device_id=dev_id,
                    mode="batch",
                    run_id=run_id,
                )
                b.upload_chunk(
                    job_id=jid,
                    session_id=p42["sessionId"],
                    rel_path="f42.txt",
                    offset=0,
                    chunk_bytes=d42,
                    file_sha256=s42,
                    auth_device_id=dev_id,
                )

                # 1st commit fails with MANIFEST_TOO_LARGE
                with self.assertRaises(SecurityBoundaryError) as ctx1:
                    b.commit_incremental_sync(job_id=jid, session_id=p42["sessionId"], auth_device_id=dev_id)
                self.assertEqual(ctx1.exception.code, "MANIFEST_TOO_LARGE")

                # 2nd commit on the SAME session MUST ALSO fail with MANIFEST_TOO_LARGE (no silent ok/completed)
                with self.assertRaises(SecurityBoundaryError) as ctx2:
                    b.commit_incremental_sync(job_id=jid, session_id=p42["sessionId"], auth_device_id=dev_id)
                self.assertEqual(ctx2.exception.code, "MANIFEST_TOO_LARGE")

                # In-memory manifest stays at 41 items; session remains active & unconfirmed
                self.assertEqual(len(b._manifests[jid]), 41)
                self.assertNotIn("f42.txt", b._manifests[jid])
                job_now = next(j for j in b._state["jobs"] if j["id"] == jid)
                self.assertEqual(job_now["activeSessionId"], p42["sessionId"])
                self.assertFalse(job_now["serverConfirmedCompleted"])
                self.assertNotEqual(job_now["status"], "completed")

                # Terminal report must fail with COMMIT_REQUIRED (matching main)
                with self.assertRaises(SecurityBoundaryError) as ctx_term:
                    b.report_job_state(
                        job_id=jid,
                        auth_device_id=dev_id,
                        phase="completed",
                        run_id=run_id,
                    )
                self.assertEqual(ctx_term.exception.code, "COMMIT_REQUIRED")

                # Restart with same scaled limit: job stays unconfirmed, session preserved, retry still rejected
                b_restarted = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
                job_restarted = next(j for j in b_restarted._state["jobs"] if j["id"] == jid)
                self.assertEqual(job_restarted["activeSessionId"], p42["sessionId"])
                self.assertFalse(job_restarted["serverConfirmedCompleted"])
                self.assertNotEqual(job_restarted["status"], "completed")
                self.assertEqual(len(b_restarted._manifests[jid]), 41)
                self.assertNotIn("f42.txt", b_restarted._manifests[jid])

                with self.assertRaises(SecurityBoundaryError) as ctx3:
                    b_restarted.commit_incremental_sync(
                        job_id=jid, session_id=p42["sessionId"], auth_device_id=dev_id
                    )
                self.assertEqual(ctx3.exception.code, "MANIFEST_TOO_LARGE")
                self.assertEqual(len(b_restarted._manifests[jid]), 41)

            # Once normal capacity is restored, retrying the preserved session succeeds cleanly
            res_ok = b_restarted.commit_incremental_sync(
                job_id=jid, session_id=p42["sessionId"], auth_device_id=dev_id
            )
            self.assertTrue(res_ok["ok"])
            self.assertEqual(len(b_restarted._manifests[jid]), 42)
            self.assertIn("f42.txt", b_restarted._manifests[jid])
            p_next = b_restarted.plan_incremental_sync(
                job_id=jid,
                files=seed_files
                + [
                    {"relPath": "f41.txt", "size": 1, "sha256": s41},
                    {"relPath": "f42.txt", "size": 1, "sha256": s42},
                ],
                auth_device_id=dev_id,
                mode="batch",
                run_id="run-cap-retry-2",
            )
            self.assertEqual(p_next["uploadPaths"], [])

    def test_reads_auth_heartbeat_nonblocking_during_commit_and_upload_io(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            pool_mount = root / "nas" / "pool0"
            dest = pool_mount / "u10001" / "data" / "nonblocking"
            dest.mkdir(parents=True)
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")

            ticket = b.create_pairing(
                nas_url="https://127.0.0.1:18443",
                cert_sha256=hashlib.sha256(b"test-cert-nb").hexdigest(),
                label="Laptop-A",
            )
            bundle_b64 = ticket["pairingBundle"].split(":", 1)[1]
            bundle = json.loads(
                base64.urlsafe_b64decode(bundle_b64 + "=" * (-len(bundle_b64) % 4)).decode("utf-8")
            )
            paired = b.exchange_pairing(
                pair_code=bundle["pairCode"],
                device_name="Laptop-A",
                client_version="1.2.0",
                authorized_sources=[{"sourceId": "src-docs", "displayName": "Docs", "displayPath": r"D:\Docs"}],
            )
            device_id = paired["deviceId"]
            token = paired["deviceToken"]

            job = b.create_job(
                device_id=device_id,
                source_id="src-docs",
                nas_target_path="/nas/pool0/u10001/data/nonblocking",
            )
            jid = job["id"]

            payload_v1 = b"commit-nonblocking-payload-" * 2048
            sha_v1 = hashlib.sha256(payload_v1).hexdigest()
            plan1 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "doc.bin", "size": len(payload_v1), "sha256": sha_v1}],
                mode="full",
                run_id="run-nb-1",
            )
            b.upload_chunk(
                job_id=jid,
                session_id=plan1["sessionId"],
                rel_path="doc.bin",
                offset=0,
                chunk_bytes=payload_v1,
                chunk_sha256=sha_v1,
                file_sha256=sha_v1,
            )

            # 1) Block commit_incremental_sync inside _stream_verify_part_file
            commit_entered = threading.Event()
            commit_release = threading.Event()
            commit_errors: list[BaseException] = []
            commit_results: list[dict[str, Any]] = []
            orig_stream_verify = PcBackupBackend._stream_verify_part_file

            def _slow_stream_verify(part_path: Path, expected_size: int) -> str:
                commit_entered.set()
                self.assertTrue(commit_release.wait(timeout=5.0), "commit test timed out waiting for release")
                return orig_stream_verify(part_path, expected_size)

            def _run_commit() -> None:
                try:
                    commit_results.append(
                        b.commit_incremental_sync(job_id=jid, session_id=plan1["sessionId"])
                    )
                except BaseException as exc:  # pragma: no cover - captured for assertion
                    commit_errors.append(exc)

            with mock.patch.object(PcBackupBackend, "_stream_verify_part_file", staticmethod(_slow_stream_verify)):
                t_commit = threading.Thread(target=_run_commit)
                t_commit.start()
                try:
                    self.assertTrue(commit_entered.wait(timeout=5.0), "commit never entered _stream_verify_part_file")
                    t0 = time.monotonic()
                    jobs = b.list_jobs()
                    dev_jobs = b.list_jobs_for_device(device_id)
                    devices = b.list_devices()
                    authed = b.authenticate_device_token(token)
                    hb = b.companion_heartbeat(device_id=device_id, client_version="1.2.0")
                    elapsed_ms = (time.monotonic() - t0) * 1000.0

                    self.assertLess(elapsed_ms, 50.0, f"reads/auth/heartbeat took {elapsed_ms:.2f}ms during commit I/O")
                    self.assertEqual(len(jobs), 1)
                    self.assertEqual(len(dev_jobs), 1)
                    self.assertEqual(len(devices), 1)
                    self.assertEqual(authed["deviceId"], device_id)
                    self.assertEqual(hb["deviceId"], device_id)
                finally:
                    commit_release.set()
                    t_commit.join(timeout=5.0)
            self.assertEqual(commit_errors, [])
            self.assertEqual(len(commit_results), 1)
            self.assertEqual(commit_results[0]["manifestGeneration"], 1)

            # 2) Block upload_chunk inside os.fsync
            payload_v2 = b"upload-nonblocking-payload-" * 2048
            sha_v2 = hashlib.sha256(payload_v2).hexdigest()
            plan2 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "doc.bin", "size": len(payload_v2), "sha256": sha_v2}],
                mode="full",
                run_id="run-nb-2",
            )
            upload_entered = threading.Event()
            upload_release = threading.Event()
            upload_errors: list[BaseException] = []
            upload_results: list[dict[str, Any]] = []
            orig_fsync = os.fsync
            upload_tid: list[int] = []

            def _slow_upload_fsync(fd: int) -> None:
                if upload_tid and threading.get_ident() == upload_tid[0] and not upload_entered.is_set():
                    upload_entered.set()
                    self.assertTrue(upload_release.wait(timeout=5.0), "upload test timed out waiting for release")
                orig_fsync(fd)

            def _run_upload() -> None:
                upload_tid.append(threading.get_ident())
                try:
                    upload_results.append(
                        b.upload_chunk(
                            job_id=jid,
                            session_id=plan2["sessionId"],
                            rel_path="doc.bin",
                            offset=0,
                            chunk_bytes=payload_v2,
                            chunk_sha256=sha_v2,
                            file_sha256=sha_v2,
                        )
                    )
                except BaseException as exc:  # pragma: no cover - captured for assertion
                    upload_errors.append(exc)

            with mock.patch("hub.services.pcbackup_service.os.fsync", side_effect=_slow_upload_fsync):
                t_up = threading.Thread(target=_run_upload)
                t_up.start()
                try:
                    self.assertTrue(upload_entered.wait(timeout=5.0), "upload_chunk never entered os.fsync")
                    t0 = time.monotonic()
                    jobs = b.list_jobs()
                    dev_jobs = b.list_jobs_for_device(device_id)
                    devices = b.list_devices()
                    authed = b.authenticate_device_token(token)
                    hb = b.companion_heartbeat(device_id=device_id, client_version="1.2.0")
                    elapsed_ms = (time.monotonic() - t0) * 1000.0

                    self.assertLess(elapsed_ms, 50.0, f"reads/auth/heartbeat took {elapsed_ms:.2f}ms during upload I/O")
                    self.assertEqual(len(jobs), 1)
                    self.assertEqual(len(dev_jobs), 1)
                    self.assertEqual(len(devices), 1)
                    self.assertEqual(authed["deviceId"], device_id)
                    self.assertEqual(hb["deviceId"], device_id)
                finally:
                    upload_release.set()
                    t_up.join(timeout=5.0)
            self.assertEqual(upload_errors, [])
            self.assertEqual(len(upload_results), 1)
            self.assertEqual(upload_results[0]["nextOffset"], len(payload_v2))

    def test_two_distinct_jobs_upload_chunks_concurrently_without_global_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            pool_mount = root / "nas" / "pool0"
            dest1 = pool_mount / "u10001" / "data" / "pc1"
            dest2 = pool_mount / "u10001" / "data" / "pc2"
            dest1.mkdir(parents=True)
            dest2.mkdir(parents=True)
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")

            j1 = b.create_job(pc_name="PC-1", source_path="D:/PC1", nas_target_path="/nas/pool0/u10001/data/pc1")["id"]
            j2 = b.create_job(pc_name="PC-2", source_path="D:/PC2", nas_target_path="/nas/pool0/u10001/data/pc2")["id"]

            chunk1 = b"A" * 16384
            chunk2 = b"B" * 16384
            sha1 = hashlib.sha256(chunk1).hexdigest()
            sha2 = hashlib.sha256(chunk2).hexdigest()

            p1 = b.plan_incremental_sync(
                job_id=j1,
                files=[{"relPath": "a.bin", "size": len(chunk1), "sha256": sha1}],
                mode="full",
                run_id="run-par-1",
            )
            p2 = b.plan_incremental_sync(
                job_id=j2,
                files=[{"relPath": "b.bin", "size": len(chunk2), "sha256": sha2}],
                mode="full",
                run_id="run-par-2",
            )

            barrier = threading.Barrier(2, timeout=5.0)
            orig_write = os.write
            errors: list[BaseException] = []

            def _barrier_write(fd: int, data: bytes) -> int:
                if data == chunk1 or data == chunk2:
                    barrier.wait()
                return orig_write(fd, data)

            def _upload(jid: str, sid: str, rel: str, data: bytes, sha: str) -> None:
                try:
                    b.upload_chunk(
                        job_id=jid,
                        session_id=sid,
                        rel_path=rel,
                        offset=0,
                        chunk_bytes=data,
                        chunk_sha256=sha,
                        file_sha256=sha,
                    )
                except BaseException as exc:  # pragma: no cover - captured for assertion
                    errors.append(exc)

            with mock.patch("hub.services.pcbackup_service.os.write", side_effect=_barrier_write):
                t1 = threading.Thread(target=_upload, args=(j1, p1["sessionId"], "a.bin", chunk1, sha1))
                t2 = threading.Thread(target=_upload, args=(j2, p2["sessionId"], "b.bin", chunk2, sha2))
                t1.start()
                t2.start()
                t1.join(timeout=6.0)
                t2.join(timeout=6.0)

            self.assertEqual(errors, [], f"Concurrent uploads serialized or failed: {errors}")
            c1 = b.commit_incremental_sync(job_id=j1, session_id=p1["sessionId"])
            c2 = b.commit_incremental_sync(job_id=j2, session_id=p2["sessionId"])
            self.assertEqual(c1["manifestGeneration"], 1)
            self.assertEqual(c2["manifestGeneration"], 1)
            self.assertEqual((dest1 / "a.bin").read_bytes(), chunk1)
            self.assertEqual((dest2 / "b.bin").read_bytes(), chunk2)

    def test_heavy_io_semaphore_bounds_concurrent_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            pool_mount = root / "nas" / "pool0"
            b = PcBackupBackend(
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                max_concurrent_heavy_io=2,
            )

            jobs_and_sessions: list[tuple[str, str, Path, bytes]] = []
            for idx in range(3):
                dest = pool_mount / "u10001" / "data" / f"sem-{idx}"
                dest.mkdir(parents=True)
                jid = b.create_job(
                    pc_name=f"Sem-{idx}",
                    source_path=f"D:/S{idx}",
                    nas_target_path=f"/nas/pool0/u10001/data/sem-{idx}",
                )["id"]
                data = f"sem-payload-{idx}-".encode("utf-8") * 512
                sha = hashlib.sha256(data).hexdigest()
                plan = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "f.bin", "size": len(data), "sha256": sha}],
                    mode="full",
                    run_id=f"run-sem-{idx}",
                )
                b.upload_chunk(
                    job_id=jid,
                    session_id=plan["sessionId"],
                    rel_path="f.bin",
                    offset=0,
                    chunk_bytes=data,
                    chunk_sha256=sha,
                    file_sha256=sha,
                )
                jobs_and_sessions.append((jid, plan["sessionId"], dest, data))

            counter_lock = threading.Lock()
            active = 0
            max_active = 0
            two_active = threading.Event()
            release_commits = threading.Event()
            errors: list[BaseException] = []
            orig_stream_verify = PcBackupBackend._stream_verify_part_file

            def _tracked_verify(part_path: Path, expected_size: int) -> str:
                nonlocal active, max_active
                with counter_lock:
                    active += 1
                    if active > max_active:
                        max_active = active
                    if active == 2:
                        two_active.set()
                try:
                    self.assertTrue(release_commits.wait(timeout=5.0))
                    return orig_stream_verify(part_path, expected_size)
                finally:
                    with counter_lock:
                        active -= 1

            def _do_commit(jid: str, sid: str) -> None:
                try:
                    res = b.commit_incremental_sync(job_id=jid, session_id=sid)
                    self.assertEqual(res["manifestGeneration"], 1)
                except BaseException as exc:  # pragma: no cover - captured for assertion
                    errors.append(exc)

            with mock.patch.object(PcBackupBackend, "_stream_verify_part_file", staticmethod(_tracked_verify)):
                threads = [
                    threading.Thread(target=_do_commit, args=(jid, sid))
                    for jid, sid, _, _ in jobs_and_sessions
                ]
                for t in threads:
                    t.start()
                try:
                    self.assertTrue(two_active.wait(timeout=5.0), "expected 2 commits to enter semaphore concurrently")
                    time.sleep(0.05)
                    with counter_lock:
                        self.assertEqual(active, 2)
                        self.assertEqual(max_active, 2)
                    # Dashboard reads remain unblocked even when all heavy-IO permits are saturated
                    t0 = time.monotonic()
                    self.assertEqual(len(b.list_jobs()), 3)
                    self.assertLess((time.monotonic() - t0) * 1000.0, 50.0)
                finally:
                    release_commits.set()
                    for t in threads:
                        t.join(timeout=5.0)

            self.assertEqual(errors, [])
            self.assertEqual(max_active, 2)
            for _, _, dest, data in jobs_and_sessions:
                self.assertEqual((dest / "f.bin").read_bytes(), data)

    def test_same_job_races_serialized_pause_delete_duplicate_upload_and_commit_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            pool_mount = root / "nas" / "pool0"
            dest1 = pool_mount / "u10001" / "data" / "race1"
            dest2 = pool_mount / "u10001" / "data" / "race2"
            dest1.mkdir(parents=True)
            dest2.mkdir(parents=True)
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")

            j1 = b.create_job(pc_name="Race-1", source_path="D:/R1", nas_target_path="/nas/pool0/u10001/data/race1")["id"]
            j2 = b.create_job(pc_name="Race-2", source_path="D:/R2", nas_target_path="/nas/pool0/u10001/data/race2")["id"]

            # 1) Same-job pause racing with upload_chunk is serialized; unrelated j2 pause is NOT blocked
            data1 = b"race-pause-chunk-" * 1024
            sha1 = hashlib.sha256(data1).hexdigest()
            p1 = b.plan_incremental_sync(
                job_id=j1,
                files=[{"relPath": "f.bin", "size": len(data1), "sha256": sha1}],
                mode="full",
                run_id="run-race-pause",
            )
            up_entered = threading.Event()
            up_release = threading.Event()
            pause_done = threading.Event()
            up_tid: list[int] = []
            race_errors: list[BaseException] = []
            orig_fsync = os.fsync

            def _slow_fsync_once(fd: int) -> None:
                if up_tid and threading.get_ident() == up_tid[0] and not up_entered.is_set():
                    up_entered.set()
                    self.assertTrue(up_release.wait(timeout=5.0))
                orig_fsync(fd)

            def _run_up() -> None:
                up_tid.append(threading.get_ident())
                try:
                    b.upload_chunk(
                        job_id=j1,
                        session_id=p1["sessionId"],
                        rel_path="f.bin",
                        offset=0,
                        chunk_bytes=data1,
                        chunk_sha256=sha1,
                        file_sha256=sha1,
                    )
                except BaseException as exc:  # pragma: no cover
                    race_errors.append(exc)

            def _run_pause() -> None:
                try:
                    b.mutate_job(job_id=j1, action="pause")
                except BaseException as exc:  # pragma: no cover
                    race_errors.append(exc)
                finally:
                    pause_done.set()

            with mock.patch("hub.services.pcbackup_service.os.fsync", side_effect=_slow_fsync_once):
                t_up = threading.Thread(target=_run_up)
                t_pause = threading.Thread(target=_run_pause)
                t_up.start()
                try:
                    self.assertTrue(up_entered.wait(timeout=5.0))
                    t_pause.start()
                    self.assertFalse(pause_done.wait(timeout=0.05), "same-job pause must wait for upload_chunk")
                    # Unrelated job pause must succeed immediately
                    j2_paused = b.mutate_job(job_id=j2, action="pause")
                    self.assertEqual(j2_paused["job"]["status"], "paused")
                finally:
                    up_release.set()
                    t_up.join(timeout=5.0)
                    t_pause.join(timeout=5.0)

            self.assertEqual(race_errors, [])
            with self.assertRaises(SecurityBoundaryError) as ctx:
                b.upload_chunk(
                    job_id=j1,
                    session_id=p1["sessionId"],
                    rel_path="f.bin",
                    offset=0,
                    chunk_bytes=data1,
                    chunk_sha256=sha1,
                    file_sha256=sha1,
                )
            self.assertEqual(ctx.exception.code, "JOB_PAUSED")

            # Resume j1 and test duplicate concurrent upload_chunk on same job
            b.mutate_job(job_id=j1, action="resume")
            data2 = b"race-dup-chunk-" * 1024
            sha2 = hashlib.sha256(data2).hexdigest()
            p2 = b.plan_incremental_sync(
                job_id=j1,
                files=[{"relPath": "dup.bin", "size": len(data2), "sha256": sha2}],
                mode="full",
                run_id="run-race-dup",
            )
            dup_entered = threading.Event()
            dup_release = threading.Event()
            dup_results: list[dict[str, Any]] = []
            dup_lock = threading.Lock()
            dup_first_tid: list[int] = []

            def _slow_dup_fsync(fd: int) -> None:
                with dup_lock:
                    is_first = not dup_first_tid
                    if is_first:
                        dup_first_tid.append(threading.get_ident())
                if is_first:
                    dup_entered.set()
                    self.assertTrue(dup_release.wait(timeout=5.0))
                orig_fsync(fd)

            def _run_dup() -> None:
                try:
                    res = b.upload_chunk(
                        job_id=j1,
                        session_id=p2["sessionId"],
                        rel_path="dup.bin",
                        offset=0,
                        chunk_bytes=data2,
                        chunk_sha256=sha2,
                        file_sha256=sha2,
                    )
                    with dup_lock:
                        dup_results.append(res)
                except BaseException as exc:  # pragma: no cover
                    race_errors.append(exc)

            with mock.patch("hub.services.pcbackup_service.os.fsync", side_effect=_slow_dup_fsync):
                t_d1 = threading.Thread(target=_run_dup)
                t_d2 = threading.Thread(target=_run_dup)
                t_d1.start()
                try:
                    self.assertTrue(dup_entered.wait(timeout=5.0))
                    t_d2.start()
                    time.sleep(0.05)
                finally:
                    dup_release.set()
                    t_d1.join(timeout=5.0)
                    t_d2.join(timeout=5.0)

            self.assertEqual(race_errors, [])
            self.assertEqual(len(dup_results), 2)
            self.assertEqual(sorted(bool(r.get("idempotentReplay")) for r in dup_results), [False, True])
            self.assertTrue(all(r["nextOffset"] == len(data2) for r in dup_results))

            # 3) Concurrent retry commit_incremental_sync on same job
            c_entered = threading.Event()
            c_release = threading.Event()
            c_results: list[dict[str, Any]] = []
            c_lock = threading.Lock()
            orig_verify = PcBackupBackend._stream_verify_part_file

            def _slow_verify_once(part_path: Path, expected_size: int) -> str:
                if not c_entered.is_set():
                    c_entered.set()
                    self.assertTrue(c_release.wait(timeout=5.0))
                return orig_verify(part_path, expected_size)

            def _run_commit_retry() -> None:
                try:
                    res = b.commit_incremental_sync(job_id=j1, session_id=p2["sessionId"])
                    with c_lock:
                        c_results.append(res)
                except BaseException as exc:  # pragma: no cover
                    race_errors.append(exc)

            with mock.patch.object(PcBackupBackend, "_stream_verify_part_file", staticmethod(_slow_verify_once)):
                t_c1 = threading.Thread(target=_run_commit_retry)
                t_c2 = threading.Thread(target=_run_commit_retry)
                t_c1.start()
                try:
                    self.assertTrue(c_entered.wait(timeout=5.0))
                    t_c2.start()
                    time.sleep(0.05)
                finally:
                    c_release.set()
                    t_c1.join(timeout=5.0)
                    t_c2.join(timeout=5.0)

            self.assertEqual(race_errors, [])
            self.assertEqual(len(c_results), 2)
            self.assertEqual(sorted(bool(r.get("idempotentReplay")) for r in c_results), [False, True])
            self.assertTrue(all(r["manifestGeneration"] == 1 for r in c_results))
            self.assertEqual((dest1 / "dup.bin").read_bytes(), data2)

            # 4) Same-job delete racing with active commit_incremental_sync is serialized
            data3 = b"race-delete-chunk-" * 1024
            sha3 = hashlib.sha256(data3).hexdigest()
            p3 = b.plan_incremental_sync(
                job_id=j1,
                files=[{"relPath": "del.bin", "size": len(data3), "sha256": sha3}],
                mode="full",
                run_id="run-race-del",
            )
            b.upload_chunk(
                job_id=j1,
                session_id=p3["sessionId"],
                rel_path="del.bin",
                offset=0,
                chunk_bytes=data3,
                chunk_sha256=sha3,
                file_sha256=sha3,
            )
            del_entered = threading.Event()
            del_release = threading.Event()
            del_done = threading.Event()
            del_commit_res: list[dict[str, Any]] = []

            def _slow_verify_del(part_path: Path, expected_size: int) -> str:
                del_entered.set()
                self.assertTrue(del_release.wait(timeout=5.0))
                return orig_verify(part_path, expected_size)

            def _run_commit_for_del() -> None:
                try:
                    del_commit_res.append(b.commit_incremental_sync(job_id=j1, session_id=p3["sessionId"]))
                except BaseException as exc:  # pragma: no cover
                    race_errors.append(exc)

            def _run_delete() -> None:
                try:
                    b.mutate_job(job_id=j1, action="delete")
                except BaseException as exc:  # pragma: no cover
                    race_errors.append(exc)
                finally:
                    del_done.set()

            with mock.patch.object(PcBackupBackend, "_stream_verify_part_file", staticmethod(_slow_verify_del)):
                t_cd = threading.Thread(target=_run_commit_for_del)
                t_del = threading.Thread(target=_run_delete)
                t_cd.start()
                try:
                    self.assertTrue(del_entered.wait(timeout=5.0))
                    t_del.start()
                    self.assertFalse(del_done.wait(timeout=0.05), "same-job delete must wait for active commit")
                finally:
                    del_release.set()
                    t_cd.join(timeout=5.0)
                    t_del.join(timeout=5.0)

            self.assertEqual(race_errors, [])
            self.assertEqual(len(del_commit_res), 1)
            self.assertEqual(del_commit_res[0]["manifestGeneration"], 2)
            self.assertEqual([j["id"] for j in b.list_jobs()], [j2])

    def test_list_jobs_does_not_remove_active_staging_parent_during_first_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root / "st", pool_mount=pool_mount, owner_id="u10001")
            target_logical = "/nas/pool0/u10001/data/FirstUploadRace"
            jid = b.create_job(
                pc_name="RacePC",
                source_path=r"C:\Race",
                nas_target_path=target_logical,
                schedule="manual",
            )["id"]
            host_target = pool_mount / "u10001" / "data" / "FirstUploadRace"
            stg_root = host_target / ".xiaomi-pcbackup-staging"

            # Case 1: Empty staging parent created just before session subdir creation; list_jobs runs in between.
            data1 = b"first-upload-payload"
            sha1 = hashlib.sha256(data1).hexdigest()
            p1 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "first.bin", "size": len(data1), "sha256": sha1}],
                mode="full",
                run_id="run-first-upload-1",
            )
            orig_ensure_root = PcBackupBackend._ensure_target_staging_root
            list_calls = 0

            def _ensure_root_then_list(host_target_root: Path) -> Path:
                nonlocal list_calls
                created = orig_ensure_root(host_target_root)
                list_calls += 1
                b.list_jobs()
                return created

            with mock.patch.object(PcBackupBackend, "_ensure_target_staging_root", staticmethod(_ensure_root_then_list)):
                b.upload_chunk(
                    job_id=jid,
                    session_id=p1["sessionId"],
                    rel_path="first.bin",
                    offset=0,
                    chunk_bytes=data1,
                    chunk_sha256=sha1,
                    file_sha256=sha1,
                )
            self.assertEqual(list_calls, 1)
            c1 = b.commit_incremental_sync(job_id=jid, session_id=p1["sessionId"])
            self.assertEqual(c1["manifestGeneration"], 1)
            self.assertEqual((host_target / "first.bin").read_bytes(), data1)
            self.assertFalse(stg_root.exists())

            # Case 2: Both orphan sibling subdir and pendingStagingCleanup target the same parent;
            # list_jobs cleans abandoned subdirs but must not remove the parent directory mid-upload.
            data2 = b"second-upload-payload"
            sha2 = hashlib.sha256(data2).hexdigest()
            p2 = b.plan_incremental_sync(
                job_id=jid,
                files=[
                    {"relPath": "first.bin", "size": len(data1), "sha256": sha1},
                    {"relPath": "second.bin", "size": len(data2), "sha256": sha2},
                ],
                mode="full",
                run_id="run-first-upload-2",
            )
            orphan_sid = "sync-orphan00000001"
            pending_sid = "sync-pending0000002"
            (stg_root / orphan_sid).mkdir(parents=True, exist_ok=True)
            (stg_root / pending_sid).mkdir(parents=True, exist_ok=True)
            with b._lock:
                b._state["pendingStagingCleanup"] = [pending_sid]
                b._state["pendingStagingTargets"] = {pending_sid: target_logical}
                b._persist_locked()

            with mock.patch.object(PcBackupBackend, "_ensure_target_staging_root", staticmethod(_ensure_root_then_list)):
                b.upload_chunk(
                    job_id=jid,
                    session_id=p2["sessionId"],
                    rel_path="second.bin",
                    offset=0,
                    chunk_bytes=data2,
                    chunk_sha256=sha2,
                    file_sha256=sha2,
                )
            self.assertEqual(list_calls, 2)
            self.assertFalse((stg_root / orphan_sid).exists())
            self.assertFalse((stg_root / pending_sid).exists())
            self.assertEqual(b._state.get("pendingStagingCleanup"), [])
            c2 = b.commit_incremental_sync(job_id=jid, session_id=p2["sessionId"])
            self.assertEqual(c2["manifestGeneration"], 2)
            self.assertEqual((host_target / "second.bin").read_bytes(), data2)
            self.assertFalse(stg_root.exists())

    def test_failed_revoke_preserves_another_devices_terminal_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool"
            (pool / "u10001/data").mkdir(parents=True)
            kwargs = dict(state_dir=root / "state", pool_mount=pool, owner_id="u10001")
            b = PcBackupBackend(**kwargs)
            dev_a, dev_b = [
                self._pair_test_device(b, label=name, source_id="src-docs", source_path=r"D:\Docs")
                for name in ("Alpha", "Beta")
            ]
            target = "/nas/pool0/u10001/data/"
            b.create_job(device_id=dev_a, source_id="src-docs", nas_target_path=target + "Alpha")
            jid = b.create_job(device_id=dev_b, source_id="src-docs", nas_target_path=target + "Beta")["id"]
            plan = b.plan_incremental_sync(job_id=jid, mode="batch", files=[
                {"relPath": "empty.txt", "size": 0, "sha256": hashlib.sha256(b"").hexdigest()},
            ])
            b.commit_incremental_sync(job_id=jid, session_id=plan["sessionId"])

            entered, release = threading.Event(), threading.Event()
            write = b._write_bounded_json

            def delay_snapshot(path, data):
                if path == b._manifest_file(jid):
                    entered.set()
                    self.assertTrue(release.wait(5))
                return write(path, data)

            with mock.patch.object(b, "_write_bounded_json", side_effect=delay_snapshot), ThreadPoolExecutor(1) as worker:
                report = worker.submit(b.report_job_state, job_id=jid, auth_device_id=dev_b,
                                       phase="completed_with_warnings", report_summary={"backedUp": 1, "skipped": 1})
                try:
                    self.assertTrue(entered.wait(5))
                    with mock.patch.object(b, "_persist_locked", side_effect=OSError(errno.EIO, "disk")), self.assertRaises(OSError):
                        b.revoke_device(device_id=dev_a)
                finally:
                    release.set()
                self.assertEqual(report.result()["job"]["status"], "completed_with_warnings")
            for backend in (b, PcBackupBackend(**kwargs)):
                job = backend.list_jobs_for_device(dev_b)[0]
                self.assertEqual((job["status"], job["reportSummary"]["skipped"]), ("completed_with_warnings", 1))

    def test_revoke_device_serializes_with_inflight_commit_preserving_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root / "st", pool_mount=pool_mount, owner_id="u10001")
            ticket = b.create_pairing(
                nas_url="https://127.0.0.1:18443",
                cert_sha256=hashlib.sha256(b"test-cert-revoke").hexdigest(),
                label="RevokePC",
            )
            bundle_b64 = ticket["pairingBundle"].split(":", 1)[1]
            bundle = json.loads(
                base64.urlsafe_b64decode(bundle_b64 + "=" * (-len(bundle_b64) % 4)).decode("utf-8")
            )
            paired = b.exchange_pairing(
                pair_code=bundle["pairCode"],
                device_name="RevokePC",
                client_version="1.2.0",
                authorized_sources=[{"sourceId": "src-1", "displayName": "Docs", "displayPath": r"C:\Docs"}],
            )
            device_id = paired["deviceId"]
            jid = b.create_job(
                device_id=device_id,
                source_id="src-1",
                nas_target_path="/nas/pool0/u10001/data/RevokeDocs",
                schedule="manual",
            )["id"]
            host_target = pool_mount / "u10001" / "data" / "RevokeDocs"
            data = b"committed-before-revoke-payload"
            sha = hashlib.sha256(data).hexdigest()
            plan = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "doc.bin", "size": len(data), "sha256": sha}],
                mode="full",
                run_id="run-revoke-race",
                auth_device_id=device_id,
            )
            sid = plan["sessionId"]
            b.upload_chunk(
                job_id=jid,
                session_id=sid,
                rel_path="doc.bin",
                offset=0,
                chunk_bytes=data,
                chunk_sha256=sha,
                file_sha256=sha,
                auth_device_id=device_id,
            )

            orig_verify = PcBackupBackend._stream_verify_part_file
            commit_entered = threading.Event()
            commit_release = threading.Event()
            revoke_done = threading.Event()
            commit_results: list[dict[str, Any]] = []
            revoke_results: list[dict[str, Any]] = []
            errors: list[BaseException] = []

            def _slow_verify(part_path: Path, expected_size: int) -> str:
                commit_entered.set()
                self.assertTrue(commit_release.wait(timeout=5.0))
                return orig_verify(part_path, expected_size)

            def _run_commit() -> None:
                try:
                    commit_results.append(
                        b.commit_incremental_sync(
                            job_id=jid,
                            session_id=sid,
                            auth_device_id=device_id,
                        )
                    )
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)

            def _run_revoke() -> None:
                try:
                    revoke_results.append(b.revoke_device(device_id=device_id))
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                finally:
                    revoke_done.set()

            with mock.patch.object(PcBackupBackend, "_stream_verify_part_file", staticmethod(_slow_verify)):
                t_commit = threading.Thread(target=_run_commit)
                t_revoke = threading.Thread(target=_run_revoke)
                t_commit.start()
                try:
                    self.assertTrue(commit_entered.wait(timeout=5.0))
                    t_revoke.start()
                    self.assertFalse(
                        revoke_done.wait(timeout=0.08),
                        "revoke_device must wait for in-flight commit on the same device's job",
                    )
                    # Unrelated reads must stay responsive while revoke_device waits on the job lock
                    self.assertEqual(len(b.list_jobs()), 1)
                    self.assertEqual(len(b.list_devices()), 1)
                finally:
                    commit_release.set()
                    t_commit.join(timeout=5.0)
                    t_revoke.join(timeout=5.0)

            self.assertEqual(errors, [])
            self.assertEqual(len(commit_results), 1)
            self.assertEqual(commit_results[0]["manifestGeneration"], 1)
            self.assertEqual(len(revoke_results), 1)
            self.assertTrue(revoke_results[0]["device"]["revoked"])

            # Verify NAS files, persisted manifest, in-memory manifest, and job generation are all consistent
            self.assertEqual((host_target / "doc.bin").read_bytes(), data)
            self.assertFalse((host_target / ".xiaomi-pcbackup-staging").exists())
            disk_manifest = json.loads(b._manifest_file(jid).read_text(encoding="utf-8"))
            self.assertIn("doc.bin", disk_manifest)
            self.assertEqual(disk_manifest["doc.bin"]["sha256"], sha)
            self.assertEqual(b._manifests[jid]["doc.bin"]["sha256"], sha)
            jobs = b.list_jobs()
            self.assertEqual(jobs[0]["manifestGeneration"], 1)
            self.assertEqual(jobs[0]["status"], "completed")
            self.assertTrue(jobs[0]["deviceRevoked"])
            self.assertIsNone(b._state["jobs"][0].get("activeSessionId"))

            with self.assertRaises(SecurityBoundaryError) as ctx_rev:
                b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "doc.bin", "size": len(data), "sha256": sha}],
                    auth_device_id=device_id,
                )
            self.assertEqual(ctx_rev.exception.code, "DEVICE_REVOKED")

    def test_delete_job_cleanup_does_not_remove_shared_staging_parent_during_recreate_first_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root / "st", pool_mount=pool_mount, owner_id="u10001")
            target_logical = "/nas/pool0/u10001/data/SharedRecreateTarget"
            host_target = pool_mount / "u10001" / "data" / "SharedRecreateTarget"
            stg_root = host_target / ".xiaomi-pcbackup-staging"

            old_jid = b.create_job(
                pc_name="PC-Old",
                source_path=r"C:\OldDocs",
                nas_target_path=target_logical,
                schedule="manual",
            )["id"]
            old_data = b"uncommitted-old-job-chunk"
            old_sha = hashlib.sha256(old_data).hexdigest()
            old_plan = b.plan_incremental_sync(
                job_id=old_jid,
                files=[{"relPath": "old.bin", "size": len(old_data), "sha256": old_sha}],
                mode="full",
                run_id="run-old-uncommitted",
            )
            old_sid = old_plan["sessionId"]
            b.upload_chunk(
                job_id=old_jid,
                session_id=old_sid,
                rel_path="old.bin",
                offset=0,
                chunk_bytes=old_data,
                chunk_sha256=old_sha,
                file_sha256=old_sha,
            )
            self.assertTrue((stg_root / old_sid).is_dir())

            orig_purge = b._purge_session_disk_artifacts
            orig_ensure_root = PcBackupBackend._ensure_target_staging_root
            delete_in_cleanup = threading.Event()
            allow_old_cleanup = threading.Event()
            delete_finished = threading.Event()
            delete_errors: list[BaseException] = []

            def _gated_purge(
                session_id: str,
                target_logical_arg: str | None,
                *,
                remove_empty_parent: bool = True,
            ) -> bool:
                if session_id == old_sid:
                    delete_in_cleanup.set()
                    self.assertTrue(allow_old_cleanup.wait(timeout=5.0))
                return orig_purge(
                    session_id,
                    target_logical_arg,
                    remove_empty_parent=remove_empty_parent,
                )

            def _ensure_root_then_finish_old_delete(host_target_root: Path) -> Path:
                created = orig_ensure_root(host_target_root)
                allow_old_cleanup.set()
                self.assertTrue(delete_finished.wait(timeout=5.0))
                return created

            def _run_delete() -> None:
                try:
                    b.mutate_job(job_id=old_jid, action="delete")
                except BaseException as exc:  # pragma: no cover
                    delete_errors.append(exc)
                finally:
                    delete_finished.set()

            with mock.patch.object(b, "_purge_session_disk_artifacts", side_effect=_gated_purge):
                t_delete = threading.Thread(target=_run_delete)
                t_delete.start()
                try:
                    self.assertTrue(delete_in_cleanup.wait(timeout=5.0))

                    new_jid = b.create_job(
                        pc_name="PC-New",
                        source_path=r"C:\NewDocs",
                        nas_target_path=target_logical,
                        schedule="manual",
                    )["id"]
                    new_data = b"fresh-recreated-job-payload"
                    new_sha = hashlib.sha256(new_data).hexdigest()
                    new_plan = b.plan_incremental_sync(
                        job_id=new_jid,
                        files=[{"relPath": "new.bin", "size": len(new_data), "sha256": new_sha}],
                        mode="full",
                        run_id="run-new-first-upload",
                    )
                    new_sid = new_plan["sessionId"]

                    with mock.patch.object(
                        PcBackupBackend,
                        "_ensure_target_staging_root",
                        staticmethod(_ensure_root_then_finish_old_delete),
                    ):
                        b.upload_chunk(
                            job_id=new_jid,
                            session_id=new_sid,
                            rel_path="new.bin",
                            offset=0,
                            chunk_bytes=new_data,
                            chunk_sha256=new_sha,
                            file_sha256=new_sha,
                        )
                finally:
                    allow_old_cleanup.set()
                    t_delete.join(timeout=5.0)

            self.assertEqual(delete_errors, [])
            self.assertFalse((stg_root / old_sid).exists())
            self.assertTrue((stg_root / new_sid).is_dir())

            committed = b.commit_incremental_sync(job_id=new_jid, session_id=new_sid)
            self.assertEqual(committed["manifestGeneration"], 1)
            self.assertEqual((host_target / "new.bin").read_bytes(), new_data)
            self.assertFalse((host_target / "old.bin").exists())
            # Normal commit cleanup still removes the now-empty staging parent directory.
            self.assertFalse(stg_root.exists())

    def test_failed_report_cleans_uncommitted_session_and_preserves_commit_started(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u10001" / "data").mkdir(parents=True)
            b = PcBackupBackend(
                state_dir=root / "state",
                pool_mount=pool,
                owner_id="u10001",
                require_pool_ready=True,
                require_pool_mount=False,
            )
            dev_id = self._pair_test_device(
                b,
                label="PC-Clean",
                source_id="src-c",
                source_path=r"C:\Docs",
            )
            target_logical = "/nas/pool0/u10001/data/FailedCleanup"
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-c",
                nas_target_path=target_logical,
                schedule="manual",
            )["id"]
            host_target = pool / "u10001" / "data" / "FailedCleanup"
            stg_root = host_target / ".xiaomi-pcbackup-staging"

            # 1) Uncommitted session (commitStarted=False) is cleared and staging reclaimed on phase="failed".
            payload = b"uncommitted-staging-data"
            sha = hashlib.sha256(payload).hexdigest()
            plan = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "a.bin", "size": len(payload), "sha256": sha}],
                mode="batch",
                run_id="run-fail-1",
                auth_device_id=dev_id,
            )
            sid = plan["sessionId"]
            b.upload_chunk(
                job_id=jid,
                session_id=sid,
                rel_path="a.bin",
                offset=0,
                chunk_bytes=payload,
                chunk_sha256=sha,
                file_sha256=sha,
                auth_device_id=dev_id,
            )
            self.assertTrue((stg_root / sid).is_dir())
            self.assertTrue(b._session_plan_file(sid).is_file())

            b.report_job_state(
                job_id=jid,
                auth_device_id=dev_id,
                phase="failed",
                last_sync_at="批量上传失败",
                run_id="run-fail-1",
            )
            job_raw = b._find_job_locked(jid)
            self.assertIsNone(job_raw.get("activeSessionId"))
            self.assertNotIn(sid, b._sessions)
            self.assertFalse((stg_root / sid).exists())
            self.assertFalse(b._session_plan_file(sid).exists())
            self.assertIsNone(b.get_resumable_session(job_id=jid, auth_device_id=dev_id)["session"])

            # 2) Session with commitStarted=True MUST NOT be cleared or purged on phase="failed".
            plan2 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "b.bin", "size": len(payload), "sha256": sha}],
                mode="batch",
                run_id="run-fail-2",
                auth_device_id=dev_id,
            )
            sid2 = plan2["sessionId"]
            b.upload_chunk(
                job_id=jid,
                session_id=sid2,
                rel_path="b.bin",
                offset=0,
                chunk_bytes=payload,
                chunk_sha256=sha,
                file_sha256=sha,
                auth_device_id=dev_id,
            )
            with b._lock:
                b._sessions[sid2]["commitStarted"] = True
                b._write_commit_journal_json(b._session_commit_file(sid2), {"commitStarted": True})
            self.assertTrue(b._session_commit_file(sid2).is_file())

            b.report_job_state(
                job_id=jid,
                auth_device_id=dev_id,
                phase="failed",
                last_sync_at="提交阶段断连",
                run_id="run-fail-2",
            )
            self.assertEqual(b._find_job_locked(jid).get("activeSessionId"), sid2)
            self.assertIn(sid2, b._sessions)
            self.assertTrue(b._session_commit_file(sid2).is_file())
            self.assertTrue((stg_root / sid2).is_dir())

    def test_stale_pending_command_ttl_reconciliation_and_keepalive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u10001" / "data").mkdir(parents=True)
            now = [10_000.0]
            b = PcBackupBackend(
                state_dir=root / "state",
                pool_mount=pool,
                owner_id="u10001",
                wall_clock=lambda: now[0],
                require_pool_ready=True,
                require_pool_mount=False,
                command_idle_ttl_sec=60,
            )
            dev_id = self._pair_test_device(
                b,
                label="PC-Ttl",
                source_id="src-t",
                source_path=r"C:\Docs",
            )
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-t",
                nas_target_path="/nas/pool0/u10001/data/TtlSync",
                schedule="manual",
            )["id"]
            host_target = pool / "u10001" / "data" / "TtlSync"
            stg_root = host_target / ".xiaomi-pcbackup-staging"

            # 1) Dispatched command expires after idle TTL when no transfer is active.
            trig = b.mutate_job(job_id=jid, action="trigger")["job"]
            self.assertEqual(trig["pendingCommand"]["status"], "dispatched")

            now[0] += 30.0
            mid_jobs = b.list_jobs()
            self.assertEqual(mid_jobs[0]["pendingCommand"]["status"], "dispatched")

            now[0] += 31.0  # total 61s > 60s TTL
            expired_jobs = b.list_jobs_for_device(dev_id)
            self.assertEqual(expired_jobs[0]["pendingCommand"]["status"], "rejected")
            self.assertEqual(expired_jobs[0]["status"], "failed")
            self.assertEqual(expired_jobs[0]["phase"], "failed")

            # 2) Progress heartbeats (updatedAt) and active transfer activity keep running command alive.
            trig2 = b.mutate_job(job_id=jid, action="trigger")["job"]
            cmd2_id = trig2["pendingCommand"]["id"]
            b.report_job_state(
                job_id=jid,
                auth_device_id=dev_id,
                phase="scanning",
                command_ack={"id": cmd2_id, "status": "running"},
                run_id="run-ttl-2",
            )
            payload = b"ttl-keepalive-data"
            sha = hashlib.sha256(payload).hexdigest()
            plan = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "k.bin", "size": len(payload), "sha256": sha}],
                mode="batch",
                run_id="run-ttl-2",
                auth_device_id=dev_id,
            )
            sid = plan["sessionId"]
            b.upload_chunk(
                job_id=jid,
                session_id=sid,
                rel_path="k.bin",
                offset=0,
                chunk_bytes=payload,
                chunk_sha256=sha,
                file_sha256=sha,
                auth_device_id=dev_id,
            )

            # Advance 45s and send a progress heartbeat without command_ack -> refreshes updatedAt.
            now[0] += 45.0
            b.report_job_state(
                job_id=jid,
                auth_device_id=dev_id,
                phase="transferring",
                percent=50,
                run_id="run-ttl-2",
            )
            # Advance another 45s (90s since start, 45s since heartbeat) -> still alive!
            now[0] += 45.0
            alive_jobs = b.list_jobs()
            self.assertEqual(alive_jobs[0]["pendingCommand"]["status"], "running")
            self.assertEqual(alive_jobs[0]["status"], "transferring")

            # Active transfer call for this job prevents expiration even past TTL.
            now[0] += 30.0  # 75s since heartbeat > 60s TTL
            with b._transfer_guard_lock:
                b._active_transfer_calls_by_job[jid] = 1
            try:
                still_alive = b.list_jobs()
                self.assertEqual(still_alive[0]["pendingCommand"]["status"], "running")
            finally:
                with b._transfer_guard_lock:
                    b._active_transfer_calls_by_job.pop(jid, None)

            # Once active transfer ends and idle TTL is exceeded, reconcile rejects command,
            # marks stalled job failed, and releases uncommitted session + staging.
            reconciled = b.list_jobs()
            self.assertEqual(reconciled[0]["pendingCommand"]["status"], "rejected")
            self.assertEqual(reconciled[0]["status"], "failed")
            self.assertEqual(reconciled[0]["phase"], "failed")
            self.assertIsNone(b._find_job_locked(jid).get("activeSessionId"))
            self.assertNotIn(sid, b._sessions)
            self.assertFalse((stg_root / sid).exists())

            # 3) Activity on another job (job B) MUST NOT extend job A's command TTL.
            jid_b = b.create_job(
                device_id=dev_id,
                source_id="src-t",
                nas_target_path="/nas/pool0/u10001/data/TtlSyncB",
                schedule="manual",
            )["id"]
            trig_a = b.mutate_job(job_id=jid, action="trigger")["job"]
            self.assertEqual(trig_a["pendingCommand"]["status"], "dispatched")

            now[0] += 61.0  # past 60s TTL for job A
            payload_b = b"job-b-plan-payload"
            sha_b = hashlib.sha256(payload_b).hexdigest()
            b.plan_incremental_sync(
                job_id=jid_b,
                files=[{"relPath": "b.bin", "size": len(payload_b), "sha256": sha_b}],
                mode="batch",
                run_id="run-job-b",
                auth_device_id=dev_id,
            )

            jobs_by_id = {j["id"]: j for j in b.list_jobs()}
            self.assertEqual(jobs_by_id[jid]["pendingCommand"]["status"], "rejected")
            self.assertEqual(jobs_by_id[jid]["status"], "failed")
            self.assertEqual(jobs_by_id[jid_b]["status"], "transferring")

    def test_stale_failed_report_does_not_clear_newer_resumable_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u10001" / "data").mkdir(parents=True)
            b = PcBackupBackend(
                state_dir=root / "state",
                pool_mount=pool,
                owner_id="u10001",
                require_pool_ready=True,
                require_pool_mount=False,
            )
            dev_id = self._pair_test_device(
                b,
                label="PC-StaleRun",
                source_id="src-sr",
                source_path=r"C:\Docs",
            )
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-sr",
                nas_target_path="/nas/pool0/u10001/data/StaleRunSync",
                schedule="manual",
            )["id"]
            host_target = pool / "u10001" / "data" / "StaleRunSync"

            full_payload = b"ABCD"
            full_sha = hashlib.sha256(full_payload).hexdigest()
            plan = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "resume.bin", "size": len(full_payload), "sha256": full_sha}],
                mode="full",
                run_id="run-new",
                auth_device_id=dev_id,
            )
            sid_new = plan["sessionId"]
            # Upload first 1 byte for run-new.
            b.upload_chunk(
                job_id=jid,
                session_id=sid_new,
                rel_path="resume.bin",
                offset=0,
                chunk_bytes=full_payload[:1],
                chunk_sha256=hashlib.sha256(full_payload[:1]).hexdigest(),
                auth_device_id=dev_id,
            )

            # Late failed report from run-old arrives -> must not alter run-new state or clear activeSessionId.
            resp = b.report_job_state(
                job_id=jid,
                auth_device_id=dev_id,
                phase="failed",
                last_sync_at="旧轮次迟到失败报告",
                run_id="run-old",
            )
            self.assertTrue(resp.get("ignored"))
            job_raw = b._find_job_locked(jid)
            self.assertEqual(job_raw.get("activeSessionId"), sid_new)
            self.assertEqual(job_raw.get("runId"), "run-new")
            self.assertEqual(job_raw.get("status"), "transferring")

            resumable = b.get_resumable_session(job_id=jid, auth_device_id=dev_id)["session"]
            self.assertIsNotNone(resumable)
            self.assertEqual(resumable["sessionId"], sid_new)
            self.assertEqual(resumable["uploadedOffsets"].get("resume.bin"), 1)

            # New session can continue uploading from offset 1 and commit cleanly.
            b.upload_chunk(
                job_id=jid,
                session_id=sid_new,
                rel_path="resume.bin",
                offset=1,
                chunk_bytes=full_payload[1:],
                chunk_sha256=hashlib.sha256(full_payload[1:]).hexdigest(),
                file_sha256=full_sha,
                auth_device_id=dev_id,
            )
            committed = b.commit_incremental_sync(job_id=jid, session_id=sid_new, auth_device_id=dev_id)
            self.assertEqual(committed["manifestGeneration"], 1)
            self.assertEqual((host_target / "resume.bin").read_bytes(), full_payload)

    def test_companion_heartbeat_reconcile_respects_lock_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u10001" / "data").mkdir(parents=True)
            now = [20_000.0]
            b = PcBackupBackend(
                state_dir=root / "state",
                pool_mount=pool,
                owner_id="u10001",
                wall_clock=lambda: now[0],
                require_pool_ready=True,
                require_pool_mount=False,
                command_idle_ttl_sec=60,
            )
            dev_id = self._pair_test_device(
                b,
                label="PC-LockOrder",
                source_id="src-lo",
                source_path=r"C:\Docs",
            )
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-lo",
                nas_target_path="/nas/pool0/u10001/data/LockOrderSync",
                schedule="manual",
            )["id"]
            b.mutate_job(job_id=jid, action="trigger")
            now[0] += 61.0  # expire command

            orig_job_lock = b._job_lock
            lock_held_before_job_lock: list[bool] = []

            @contextlib.contextmanager
            def _spy_job_lock(target_jid: str):
                # Probe from a second thread whether the calling thread currently holds b._lock.
                probe_acquired = [False]

                def _probe() -> None:
                    if b._lock.acquire(blocking=False):
                        probe_acquired[0] = True
                        b._lock.release()

                t = threading.Thread(target=_probe)
                t.start()
                t.join(timeout=2.0)
                lock_held_before_job_lock.append(not probe_acquired[0])
                with orig_job_lock(target_jid):
                    yield

            with mock.patch.object(b, "_job_lock", side_effect=_spy_job_lock):
                hb = b.companion_heartbeat(device_id=dev_id)

            self.assertTrue(hb["ok"])
            self.assertEqual(len(hb["jobs"]), 1)
            self.assertEqual(hb["jobs"][0]["pendingCommand"]["status"], "rejected")
            self.assertEqual(hb["jobs"][0]["status"], "failed")
            self.assertEqual(lock_held_before_job_lock, [False])

    def _start_paired_http_server(
        self,
        root: Path,
        *,
        target_name: str,
    ) -> tuple[PcBackupHTTPServer, PcBackupBackend, str, dict[str, str], dict[str, str], str, Path]:
        pool = root / "pool0"
        (pool / "u10001" / "data").mkdir(parents=True, exist_ok=True)
        ui_dir = root / "ui"
        ui_dir.mkdir(parents=True, exist_ok=True)
        (ui_dir / "index.html").write_text(
            '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
            encoding="utf-8",
        )
        backend = PcBackupBackend(
            state_dir=root / "state",
            pool_mount=pool,
            owner_id="u10001",
            require_pool_ready=True,
            require_pool_mount=False,
        )
        srv = PcBackupHTTPServer(
            ("127.0.0.1", 0),
            backend=backend,
            ui_dir=ui_dir,
            user_id="u10001",
            trusted_proxy=True,
            lan_tls_cert_sha256=hashlib.sha256(b"test-run-attr-cert").hexdigest(),
            lan_tls_port=18443,
        )
        start_test_server(srv)
        base, get_headers, post_headers = _bootstrap_http_tokens(srv.server_address[1])
        st_pair, pair_doc = _http_post_json(
            f"{base}/api/companion/pairings",
            {"nasUrl": "https://127.0.0.1:18443", "label": "RunAttr-PC"},
            post_headers,
        )
        self.assertEqual((st_pair, pair_doc["ok"]), (200, True))
        b64_part = pair_doc["pairingBundle"].split(":", 1)[1]
        b64_part += "=" * (-len(b64_part) % 4)
        bundle_json = json.loads(base64.urlsafe_b64decode(b64_part).decode("utf-8"))
        st_ex, ex_doc = _http_post_json(
            f"{base}/api/companion/exchange",
            {
                "pairCode": bundle_json["pairCode"],
                "deviceName": "RunAttr-PC",
                "clientVersion": "0.1.0",
                "protocolVersion": 1,
                "authorizedSources": [
                    {
                        "sourceId": "src-ra-01",
                        "displayName": "Docs",
                        "displayPath": r"C:\Docs",
                        "available": True,
                    }
                ],
            },
            {},
        )
        self.assertEqual((st_ex, ex_doc["ok"]), (200, True))
        comp_hdrs = {"Authorization": f"Bearer {ex_doc['deviceToken']}"}
        st_job, job_doc = _http_post_json(
            f"{base}/api/jobs",
            {
                "deviceId": ex_doc["deviceId"],
                "sourceId": "src-ra-01",
                "nasTargetPath": f"/nas/pool0/u10001/data/{target_name}",
                "schedule": "manual",
            },
            post_headers,
        )
        self.assertEqual((st_job, job_doc["ok"]), (200, True))
        host_target = pool / "u10001" / "data" / target_name
        return srv, backend, base, get_headers, comp_hdrs, job_doc["job"]["id"], host_target

    def test_endpoint_resume_handoff_failed_report_attribution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            srv, _b, base, _get_h, comp_hdrs, jid, _target = self._start_paired_http_server(
                Path(tmp), target_name="ResumeHandoffAttr"
            )
            try:
                payload = b"ABCD"
                sha = hashlib.sha256(payload).hexdigest()
                # run-A creates the session and uploads byte 0 (1 byte).
                st_p, plan_a = _http_post_json(
                    f"{base}/api/jobs/plan",
                    {
                        "jobId": jid,
                        "files": [{"relPath": "resume.bin", "size": len(payload), "sha256": sha}],
                        "mode": "full",
                        "runId": "run-A",
                    },
                    comp_hdrs,
                )
                self.assertEqual((st_p, plan_a["ok"]), (200, True))
                sid_a = plan_a["sessionId"]
                st_c, _ = _http_post_json(
                    f"{base}/api/jobs/chunk",
                    {
                        "jobId": jid,
                        "sessionId": sid_a,
                        "relPath": "resume.bin",
                        "offset": 0,
                        "dataBase64": base64.b64encode(payload[:1]).decode("ascii"),
                        "chunkSha256": hashlib.sha256(payload[:1]).hexdigest(),
                    },
                    comp_hdrs,
                )
                self.assertEqual(st_c, 200)

                # run-B takes over the same session in companion's real sequence: scanning -> resuming.
                st_s, _ = _http_post_json(
                    f"{base}/api/companion/job-state",
                    {"jobId": jid, "phase": "scanning", "runId": "run-B"},
                    comp_hdrs,
                )
                self.assertEqual(st_s, 200)
                st_r, _ = _http_post_json(
                    f"{base}/api/companion/job-state",
                    {"jobId": jid, "phase": "resuming", "runId": "run-B"},
                    comp_hdrs,
                )
                self.assertEqual(st_r, 200)

                # Late failed report from run-A must be ignored; session remains resumable at offset 1.
                st_fa, doc_fa = _http_post_json(
                    f"{base}/api/companion/job-state",
                    {"jobId": jid, "phase": "failed", "runId": "run-A", "lastSyncAt": "A 迟到失败"},
                    comp_hdrs,
                )
                self.assertEqual(st_fa, 200)
                self.assertTrue(doc_fa.get("ignored"))
                self.assertEqual(doc_fa["job"]["phase"], "resuming")
                self.assertEqual(doc_fa["job"]["runId"], "run-B")
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/session?jobId={jid}", headers=comp_hdrs),
                    timeout=5,
                ) as r_sess:
                    sess_doc = json.loads(r_sess.read().decode("utf-8"))
                self.assertIsNotNone(sess_doc["session"])
                self.assertEqual(sess_doc["session"]["sessionId"], sid_a)
                self.assertEqual(sess_doc["session"]["uploadedOffsets"].get("resume.bin"), 1)

                # Failed report from current runner run-B must be accepted and clear uncommitted session.
                st_fb, doc_fb = _http_post_json(
                    f"{base}/api/companion/job-state",
                    {"jobId": jid, "phase": "failed", "runId": "run-B", "lastSyncAt": "B 续传失败"},
                    comp_hdrs,
                )
                self.assertEqual(st_fb, 200)
                self.assertFalse(doc_fb.get("ignored", False))
                self.assertEqual(doc_fb["job"]["status"], "failed")
                self.assertEqual(doc_fb["job"]["phase"], "failed")
                self.assertEqual(doc_fb["job"]["runId"], "run-B")
                self.assertFalse(doc_fb["job"]["serverConfirmedCompleted"])
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/session?jobId={jid}", headers=comp_hdrs),
                    timeout=5,
                ) as r_sess2:
                    sess_doc2 = json.loads(r_sess2.read().decode("utf-8"))
                self.assertIsNone(sess_doc2["session"])

                # Legacy compatibility: failed report without runId is still accepted and cleans uncommitted session.
                st_pc, plan_c = _http_post_json(
                    f"{base}/api/jobs/plan",
                    {
                        "jobId": jid,
                        "files": [{"relPath": "resume.bin", "size": len(payload), "sha256": sha}],
                        "mode": "full",
                        "runId": "run-C",
                    },
                    comp_hdrs,
                )
                self.assertEqual((st_pc, plan_c["ok"]), (200, True))
                st_fn, doc_fn = _http_post_json(
                    f"{base}/api/companion/job-state",
                    {"jobId": jid, "phase": "failed", "lastSyncAt": "无 runId 兼容失败"},
                    comp_hdrs,
                )
                self.assertEqual(st_fn, 200)
                self.assertFalse(doc_fn.get("ignored", False))
                self.assertEqual(doc_fn["job"]["status"], "failed")
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/session?jobId={jid}", headers=comp_hdrs),
                    timeout=5,
                ) as r_sess3:
                    sess_doc3 = json.loads(r_sess3.read().decode("utf-8"))
                self.assertIsNone(sess_doc3["session"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_endpoint_late_failed_report_after_resumed_commit_preserves_completed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            srv, _b, base, _get_h, comp_hdrs, jid, host_target = self._start_paired_http_server(
                Path(tmp), target_name="PostCommitLateFail"
            )
            try:
                payload = b"ABCD"
                sha = hashlib.sha256(payload).hexdigest()
                # run-A creates session and uploads byte 0.
                st_p, plan_a = _http_post_json(
                    f"{base}/api/jobs/plan",
                    {
                        "jobId": jid,
                        "files": [{"relPath": "resume.bin", "size": len(payload), "sha256": sha}],
                        "mode": "full",
                        "runId": "run-A",
                    },
                    comp_hdrs,
                )
                self.assertEqual((st_p, plan_a["ok"]), (200, True))
                sid = plan_a["sessionId"]
                st_c1, _ = _http_post_json(
                    f"{base}/api/jobs/chunk",
                    {
                        "jobId": jid,
                        "sessionId": sid,
                        "relPath": "resume.bin",
                        "offset": 0,
                        "dataBase64": base64.b64encode(payload[:1]).decode("ascii"),
                        "chunkSha256": hashlib.sha256(payload[:1]).hexdigest(),
                    },
                    comp_hdrs,
                )
                self.assertEqual(st_c1, 200)

                # run-B resumes, uploads remaining 3 bytes, commits, and reports completed.
                self.assertEqual(
                    _http_post_json(
                        f"{base}/api/companion/job-state",
                        {"jobId": jid, "phase": "scanning", "runId": "run-B"},
                        comp_hdrs,
                    )[0],
                    200,
                )
                self.assertEqual(
                    _http_post_json(
                        f"{base}/api/companion/job-state",
                        {"jobId": jid, "phase": "resuming", "runId": "run-B"},
                        comp_hdrs,
                    )[0],
                    200,
                )
                st_c2, _ = _http_post_json(
                    f"{base}/api/jobs/chunk",
                    {
                        "jobId": jid,
                        "sessionId": sid,
                        "relPath": "resume.bin",
                        "offset": 1,
                        "dataBase64": base64.b64encode(payload[1:]).decode("ascii"),
                        "chunkSha256": hashlib.sha256(payload[1:]).hexdigest(),
                        "fileSha256": sha,
                    },
                    comp_hdrs,
                )
                self.assertEqual(st_c2, 200)
                st_cm, cm_doc = _http_post_json(
                    f"{base}/api/jobs/commit",
                    {"jobId": jid, "sessionId": sid},
                    comp_hdrs,
                )
                self.assertEqual((st_cm, cm_doc["ok"]), (200, True))
                self.assertEqual(cm_doc["job"]["status"], "completed")
                self.assertTrue(cm_doc["job"]["serverConfirmedCompleted"])

                st_done, done_doc = _http_post_json(
                    f"{base}/api/companion/job-state",
                    {"jobId": jid, "phase": "completed", "runId": "run-B"},
                    comp_hdrs,
                )
                self.assertEqual((st_done, done_doc["job"]["status"]), (200, "completed"))
                self.assertTrue(done_doc["job"]["serverConfirmedCompleted"])
                self.assertEqual((host_target / "resume.bin").read_bytes(), payload)

                # Late completed_with_warnings report from run-A must be ignored and must not flip runId or confirmed state.
                st_warn, warn_doc = _http_post_json(
                    f"{base}/api/companion/job-state",
                    {
                        "jobId": jid,
                        "phase": "completed_with_warnings",
                        "runId": "run-A",
                        "lastSyncAt": "A 提交后迟到部分完成",
                        "reportSummary": {"backedUp": 1, "failed": 1},
                    },
                    comp_hdrs,
                )
                self.assertEqual(st_warn, 200)
                self.assertTrue(warn_doc.get("ignored"))
                self.assertEqual(warn_doc["job"]["status"], "completed")
                self.assertEqual(warn_doc["job"]["phase"], "completed")
                self.assertTrue(warn_doc["job"]["serverConfirmedCompleted"])
                self.assertEqual(warn_doc["job"]["runId"], "run-B")

                # Subsequent late failed report from run-A must still be ignored and must not alter confirmed completed state.
                st_late, late_doc = _http_post_json(
                    f"{base}/api/companion/job-state",
                    {"jobId": jid, "phase": "failed", "runId": "run-A", "lastSyncAt": "A 提交后迟到失败"},
                    comp_hdrs,
                )
                self.assertEqual(st_late, 200)
                self.assertTrue(late_doc.get("ignored"))
                self.assertEqual(late_doc["job"]["status"], "completed")
                self.assertEqual(late_doc["job"]["phase"], "completed")
                self.assertTrue(late_doc["job"]["serverConfirmedCompleted"])
                self.assertEqual(late_doc["job"]["runId"], "run-B")

                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/companion/jobs", headers=comp_hdrs),
                    timeout=5,
                ) as r_jobs:
                    jobs_doc = json.loads(r_jobs.read().decode("utf-8"))
                self.assertEqual(len(jobs_doc["jobs"]), 1)
                self.assertEqual(jobs_doc["jobs"][0]["status"], "completed")
                self.assertTrue(jobs_doc["jobs"][0]["serverConfirmedCompleted"])
                self.assertEqual(jobs_doc["jobs"][0]["runId"], "run-B")
                self.assertEqual((host_target / "resume.bin").read_bytes(), payload)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_plan_full_verify_validation_and_corrupted_large_file_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            ui_dir = root / "ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            backend = PcBackupBackend(state_dir=root / "state", pool_mount=pool_mount, owner_id="u10001")
            dev_id = self._pair_test_device(backend, label="VerifyPC", source_id="src-v", source_path=r"D:\Verify")
            jid = backend.create_job(
                device_id=dev_id,
                source_id="src-v",
                nas_target_path="/nas/pool0/u10001/data/FullVerifyTarget",
                schedule="manual",
            )["id"]

            original_bytes = b"V" * (128 * 1024)
            original_sha = hashlib.sha256(original_bytes).hexdigest()
            manifest_entry = {"relPath": "large.bin", "size": len(original_bytes), "sha256": original_sha}

            init_plan = backend.plan_incremental_sync(
                job_id=jid,
                files=[manifest_entry],
                mode="batch",
                run_id="run-init",
                auth_device_id=dev_id,
            )
            backend.upload_chunk(
                job_id=jid,
                session_id=init_plan["sessionId"],
                rel_path="large.bin",
                offset=0,
                chunk_bytes=original_bytes,
                chunk_sha256=original_sha,
                file_sha256=original_sha,
                auth_device_id=dev_id,
            )
            backend.commit_incremental_sync(
                job_id=jid,
                session_id=init_plan["sessionId"],
                auth_device_id=dev_id,
            )

            nas_file = pool_mount / "u10001" / "data" / "FullVerifyTarget" / "large.bin"
            corrupted_bytes = b"X" * 4096 + original_bytes[4096:]
            with nas_file.open("r+b") as fh:
                fh.write(corrupted_bytes)
            aged_ns = time.time_ns() - 5_000_000_000
            os.utime(nas_file, ns=(aged_ns, aged_ns))
            st_after = os.lstat(nas_file)
            backend._manifests[jid]["large.bin"]["nasStat"] = [
                int(st_after.st_ino),
                int(st_after.st_mtime_ns),
                int(getattr(st_after, "st_ctime_ns", st_after.st_mtime_ns)),
            ]

            srv = PcBackupHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
            )
            start_test_server(srv)
            try:
                base, _get_headers, headers = _bootstrap_http_tokens(srv.server_address[1])

                # Default (omitted fullVerify) keeps the stat shortcut for files > 64 KiB.
                st_default, plan_default = _http_post_json(
                    f"{base}/api/jobs/plan",
                    {"jobId": jid, "files": [manifest_entry], "mode": "batch", "runId": "run-default"},
                    headers,
                )
                self.assertEqual(st_default, 200)
                self.assertEqual(plan_default["unchangedPaths"], ["large.bin"])
                self.assertEqual(plan_default["uploadPaths"], [])

                # Explicit fullVerify=False also keeps the stat shortcut.
                st_false, plan_false = _http_post_json(
                    f"{base}/api/jobs/plan",
                    {"jobId": jid, "files": [manifest_entry], "mode": "batch", "runId": "run-false", "fullVerify": False},
                    headers,
                )
                self.assertEqual(st_false, 200)
                self.assertEqual(plan_false["unchangedPaths"], ["large.bin"])
                self.assertEqual(plan_false["uploadPaths"], [])

                # Non-boolean fullVerify values are rejected with HTTP 400.
                for bad_val in ("true", 1, None, ["true"]):
                    st_bad, err_bad = _http_post_json(
                        f"{base}/api/jobs/plan",
                        {"jobId": jid, "files": [manifest_entry], "mode": "batch", "fullVerify": bad_val},
                        headers,
                    )
                    self.assertEqual(st_bad, 400, f"expected 400 for fullVerify={bad_val!r}")
                    self.assertEqual(err_bad.get("errorCode"), "INVALID_FIELD_TYPE")

                # fullVerify=True bypasses the stat shortcut, hashes disk bytes, and queues corrupted file.
                st_full, plan_full = _http_post_json(
                    f"{base}/api/jobs/plan",
                    {"jobId": jid, "files": [manifest_entry], "mode": "batch", "runId": "run-full", "fullVerify": True},
                    headers,
                )
                self.assertEqual(st_full, 200)
                self.assertEqual(plan_full["unchangedPaths"], [])
                self.assertEqual(plan_full["uploadPaths"], ["large.bin"])
                self.assertEqual(plan_full["job"]["modifiedFiles"], 1)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
