"""Shared fixtures and HTTP helpers for split PC Backup backend tests."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from adapters.pcbackup.runtime.xmhub_pcbackup import PcBackupBackend, PcBackupHTTPServer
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


class PcBackupBackendTestCase(unittest.TestCase):
    """Base TestCase providing paired device and live HTTP server helpers."""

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
