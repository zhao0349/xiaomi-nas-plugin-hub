"""Tests for Docker Compose engine probing, download racing, verification, and caching."""

from __future__ import annotations

import socket
from adapters.dockerctl.runtime.xmhub_dockerctl.compose_installer import (
    DEFAULT_COMPOSE_VERSION,
    TRUSTED_COMPOSE_ARM64_SHA256S,
    TRUSTED_EXTERNAL_COMPOSE_DIRS,
)
from tests._helpers import start_test_server

import copy
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import ExitStack, nullcontext
from pathlib import Path
from typing import Any
from unittest import mock

from adapters.dockerctl.runtime.xmhub_dockerctl import (
    DockerCtlBackend,
    DockerCtlHTTPServer,
    cli_errors,
    compose_audit,
    compose_deploy,
    compose_engine,
    compose_installer,
    compose_parser,
    compose_paths,
    http_server,
    operations,
)
from adapters.dockerctl.runtime.xmhub_dockerctl.cli_errors import (
    HostPrivilegeConfirmationRequired,
    HostPrivilegeStore,
    _sanitized_docker_subprocess_env,
    is_protected_container_name,
)
from adapters.dockerctl.runtime.xmhub_dockerctl.compose_audit import (
    audit_and_rewrite_compose_yaml,
)
from adapters.dockerctl.runtime.xmhub_dockerctl.compose_installer import (
    DEFAULT_COMPOSE_ARM64_SHA256,
    DEFAULT_COMPOSE_ARM64_URL,
    _is_trusted_host_compose_binary,
    normalize_optional_sha256,
    validate_compose_download_url,
    verify_elf64_aarch64_binary,
)
from adapters.dockerctl.runtime.xmhub_dockerctl.compose_parser import (
    parse_compose_document,
)
from adapters.dockerctl.runtime.xmhub_dockerctl.images import (
    _parse_iso_timestamp_ms,
)
from adapters.dockerctl.runtime.xmhub_dockerctl.upgrade_engine import (
    ContainerUpgradeConfirmationRequired,
    DockerEngineApiError,
    DockerEngineClient,
    build_recreate_spec,
    compute_healthcheck_timeout_sec,
)
from hub.notification_reporter import HubNotificationReporter
from hub.operations import (
    DockerPullProgressParser,
    OperationConflictError,
    save_operation_state_snapshot,
)
from hub.security import DataPoolSandbox, SecurityBoundaryError
from tests.helpers.dockerctl_fixtures import (
    DockerCtlTestMixin,
    _approve_host_privilege,
    _bootstrap_http_tokens,
    _host_privilege_cli,
    _http_get_json,
    _http_post_json,
)


class DockerCtlComposeEngineTest(DockerCtlTestMixin, unittest.TestCase):
    def test_compose_download_url_sha256_and_host_binary_validators(self) -> None:
        self.assertEqual(TRUSTED_COMPOSE_ARM64_SHA256S, frozenset({DEFAULT_COMPOSE_ARM64_SHA256}))
        with self.subTest("ssrf_and_sha256_normalization"):
            for bad_url in (
                "", "http://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-aarch64",
                "file:///etc/passwd", "https://user:pass@github.com/file", "https://localhost/docker-compose",
                "https://127.0.0.1/docker-compose", "https://169.254.169.254/latest/meta-data",
                "https://10.0.0.5/docker-compose", "https://[::ffff:127.0.0.1]/docker-compose", "https://nas.local/docker-compose",
            ):
                with self.assertRaises(SecurityBoundaryError, msg=bad_url):
                    validate_compose_download_url(bad_url, resolve_dns=False)
            with self.assertRaises(SecurityBoundaryError) as ctx_dns:
                validate_compose_download_url("https://mirror.example.com/compose", resolve_dns=True, dns_resolver=lambda h, p, *_: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.50", p))])
            self.assertEqual(ctx_dns.exception.code, "SSRF_DOWNLOAD_DENIED")
            clean_u, host, port, _req_p, pinned = validate_compose_download_url(DEFAULT_COMPOSE_ARM64_URL, resolve_dns=True, dns_resolver=lambda h, p, *_: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("140.82.112.4", p))])
            self.assertEqual((clean_u, host, port, len(pinned)), (DEFAULT_COMPOSE_ARM64_URL, "github.com", 443, 1))
            self.assertEqual(normalize_optional_sha256(f"sha256:{DEFAULT_COMPOSE_ARM64_SHA256.upper()}"), DEFAULT_COMPOSE_ARM64_SHA256)
            self.assertIsNone(normalize_optional_sha256("   "))
            with self.assertRaises(SecurityBoundaryError) as ctx_sha:
                normalize_optional_sha256("not-a-valid-sha256")
            self.assertEqual(ctx_sha.exception.code, "INVALID_SHA256")

        with self.subTest("host_binary_ownership_and_symlink_chain_validation"):
            def mk_stat(mode: int, uid: int = 0) -> os.stat_result:
                return os.stat_result((mode, 1, 1, 1, uid, 0, 128, 0, 0, 0))

            fake_fs: dict[str, tuple[str, os.stat_result]] = {
                "/": ("/", mk_stat(stat.S_IFDIR | 0o755, 0)),
                "/usr": ("/usr", mk_stat(stat.S_IFDIR | 0o755, 0)),
                "/usr/bin": ("/usr/bin", mk_stat(stat.S_IFDIR | 0o755, 0)),
                "/usr/bin/docker-compose": ("/usr/bin/docker-compose", mk_stat(stat.S_IFREG | 0o755, 0)),
                "/bin": ("/usr/bin", mk_stat(stat.S_IFLNK | 0o777, 0)),
                "/bin/docker-compose": ("/usr/bin/docker-compose", mk_stat(stat.S_IFLNK | 0o777, 0)),
                "/tmp": ("/tmp", mk_stat(stat.S_IFDIR | 0o1777, 0)),
                "/tmp/evil": ("/tmp/evil", mk_stat(stat.S_IFREG | 0o755, 0)),
                "/usr/bin/sym": ("/tmp/evil", mk_stat(stat.S_IFLNK | 0o777, 0)),
                "/usr/bin/nonroot": ("/usr/bin/nonroot", mk_stat(stat.S_IFREG | 0o755, 1000)),
                "/usr/bin/writable": ("/usr/bin/writable", mk_stat(stat.S_IFREG | 0o775, 0)),
                "/usr/bin/suid": ("/usr/bin/suid", mk_stat(stat.S_IFREG | 0o4755, 0)),
            }
            with (
                mock.patch("adapters.dockerctl.runtime.xmhub_dockerctl.compose_installer.os.lstat", side_effect=lambda p, *_: fake_fs[str(p).replace("\\", "/")][1]),
                mock.patch("adapters.dockerctl.runtime.xmhub_dockerctl.compose_installer.os.path.realpath", side_effect=lambda p, *_: fake_fs.get(str(p).replace("\\", "/"), (str(p), None))[0]),
                mock.patch("adapters.dockerctl.runtime.xmhub_dockerctl.compose_installer.os.access", return_value=True),
            ):
                self.assertTrue(_is_trusted_host_compose_binary("/usr/bin/docker-compose", TRUSTED_EXTERNAL_COMPOSE_DIRS, enforce_posix_ownership=True))
                self.assertTrue(_is_trusted_host_compose_binary("/bin/docker-compose", TRUSTED_EXTERNAL_COMPOSE_DIRS, enforce_posix_ownership=True))
                for bad_p in ("/tmp/evil", "/usr/bin/sym", "/usr/bin/nonroot", "/usr/bin/writable", "/usr/bin/suid", "rel/compose"):
                    self.assertFalse(_is_trusted_host_compose_binary(bad_p, TRUSTED_EXTERNAL_COMPOSE_DIRS, enforce_posix_ownership=True))
                self.assertFalse(_is_trusted_host_compose_binary("/usr/bin/docker-compose", TRUSTED_EXTERNAL_COMPOSE_DIRS, exclude_dir=Path("/usr/bin"), enforce_posix_ownership=True))

    def test_compose_probe_races_arm64_prefixes_and_retains_slow_source(self) -> None:
        official, mirror = DEFAULT_COMPOSE_ARM64_URL, compose_installer.DEFAULT_COMPOSE_DAOCLOUD_URL
        size = compose_installer.COMPOSE_PROBE_BYTES
        header = bytearray(64)
        header[:7] = b"\x7fELF\x02\x01\x01"
        header[18:20] = (183).to_bytes(2, "little")
        sample = bytes(header).ljust(size, b"\0")
        slow_started = threading.Event()
        release_slow = threading.Event()
        slow_finished = threading.Event()
        stream = io.BytesIO(sample)
        response = mock.Mock(status=206, read=stream.read, read1=stream.read1)
        response.getheader.side_effect = {"Content-Range": f"bytes 0-{size - 1}/{size * 2}", "Content-Length": str(size)}.get
        ranges = {}

        def open_response(url, timeout_sec, dns_resolver, *, byte_range="", cancelled=None):
            ranges[url] = byte_range
            if url == official:
                slow_started.set()
                release_slow.wait(timeout=3)
                slow_finished.set()
                raise TimeoutError()
            if not slow_started.wait(timeout=2):
                raise AssertionError("The mirror probe must overlap the official probe")
            return nullcontext((response, url))

        with mock.patch.object(compose_installer, "_open_compose_response", side_effect=open_response):
            try:
                self.assertEqual(compose_installer.select_compose_download_sources(), [mirror, official])
                self.assertFalse(slow_finished.is_set())
            finally:
                release_slow.set()
                self.assertTrue(slow_finished.wait(timeout=2))
        self.assertEqual(ranges, {url: f"bytes=0-{size - 1}" for url in (official, mirror)})
        self.assertEqual(stream.tell(), size)

        for body, status, content_range, valid in (
            (sample * 2, 200, None, True),
            (b"<html>mirror unavailable</html>", 200, None, False),
            (sample, 206, f"bytes 1-{size}/{size * 2}", False),
        ):
            with self.subTest(status=status, content_range=content_range, valid=valid):
                stream = io.BytesIO(body)
                response = mock.Mock(status=status, read=stream.read, read1=stream.read1)
                response.getheader.side_effect = {"Content-Range": content_range, "Content-Length": str(len(body))}.get
                with mock.patch.object(compose_installer, "_open_compose_response", return_value=nullcontext((response, mirror))):
                    args = (mirror, time.monotonic() + 3, threading.Event(), mock.Mock(), socket.getaddrinfo)
                    if valid:
                        compose_installer._probe_compose_download_source(*args)
                        self.assertEqual(stream.tell(), size)
                    else:
                        with self.assertRaises(SecurityBoundaryError):
                            compose_installer._probe_compose_download_source(*args)

    def test_compose_engine_install_verify_tamper_and_http_lifecycle(self) -> None:
        def make_elf(ei_class: int = 2, ei_data: int = 1, e_machine: int = 183) -> bytes:
            hdr = bytearray(64)
            hdr[0:4], hdr[4], hdr[5] = b"\x7fELF", ei_class, ei_data
            hdr[18:20] = int(e_machine).to_bytes(2, "little" if ei_data == 1 else "big")
            return bytes(hdr)

        arm64_elf, x86_elf = make_elf(2, 1, 183), make_elf(2, 1, 62)
        arm64_sha, x86_sha = hashlib.sha256(arm64_elf).hexdigest(), hashlib.sha256(x86_elf).hexdigest()

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(compose_engine, "DEFAULT_COMPOSE_ARM64_SHA256", arm64_sha),
            mock.patch.object(compose_engine, "select_compose_download_sources", return_value=[DEFAULT_COMPOSE_ARM64_URL]) as select_sources,
        ):
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data" / "app").mkdir(parents=True)
            compose_bin_dir, compose_dir = root / "plugin-bin", root / "dk-compose"

            native_path: list[str | None] = [None]
            native_ok, ext_path, smoke_rc = [False], [None], [0]
            recorded_cmds: list[list[str]] = []
            dl_calls = [0]
            dl_payload: list[tuple[bytes, str | None]] = [(arm64_elf, None)]

            def fake_runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                recorded_cmds.append(list(argv))
                if argv == ["/usr/libexec/docker/cli-plugins/docker-compose", "version"]:
                    return (0, "Docker Compose version v2.29.7\n", "") if native_ok[0] else (125, "", "not found")
                if len(argv) == 2 and argv[1] == "version":
                    return (smoke_rc[0], "", "exec error") if smoke_rc[0] else (0, f"Docker Compose version {DEFAULT_COMPOSE_VERSION}\n", "")
                return 0, "", ""

            def fake_dl(url: str, dest_tmp: Path, max_bytes: int) -> tuple[str, int, str]:
                dl_calls[0] += 1
                payload, override = dl_payload[0]
                dest_tmp.write_bytes(payload)
                return override or hashlib.sha256(payload).hexdigest(), len(payload), url

            dk = self._make_backend(
                state_dir=root / "dk-st", compose_dir=compose_dir, compose_bin_dir=compose_bin_dir, pool_mount=pool_mount, owner_id="u10001",
                cmd_runner=fake_runner, external_compose_which=lambda: ext_path[0], compose_downloader=fake_dl, http_long_op_wait_sec=5.0,
                trusted_compose_sha256s={arm64_sha}, native_compose_plugin_finder=lambda: native_path[0],
                trusted_host_compose_verifier=lambda p, _d, **_: str(p) in {"/data/docker/docker", "/usr/bin/docker-compose", "/usr/libexec/docker/cli-plugins/docker-compose"},
            )
            valid_yaml = "services:\n  app:\n    image: alpine:3.20\n    volumes:\n      - /nas/pool0/u10001/data/app:/app:ro\n"

            with self.subTest("native_finder_bypasses_docker_config_and_missing_engine_fails_closed"):
                self.assertEqual(self._make_backend(state_dir=root / "dk0", compose_dir=compose_dir, compose_bin_dir=compose_bin_dir, pool_mount=pool_mount, owner_id="u10001")._trusted_compose_sha256s, TRUSTED_COMPOSE_ARM64_SHA256S)
                with mock.patch.dict("os.environ", {"HOME": "/tmp/evil-home", "DOCKER_CONFIG": "/tmp/custom-dcfg"}, clear=False):
                    self.assertEqual(dk._default_find_trusted_native_compose_plugin(), "/usr/libexec/docker/cli-plugins/docker-compose")
                self.assertEqual((dk.detect_compose_engine()["available"], recorded_cmds), (False, []))
                with self.assertRaises(SecurityBoundaryError) as ctx_miss:
                    dk.deploy_compose_stack(stack_name="demo", yaml_text=valid_yaml)
                self.assertEqual(ctx_miss.exception.code, "COMPOSE_ENGINE_MISSING")

            with self.subTest("sha256_untrusted_digest_elf_arch_and_smoke_gates"):
                for pay, exp_c in (((x86_elf, None), "COMPOSE_SHA256_MISMATCH"), ((x86_elf, arm64_sha), "COMPOSE_SHA256_MISMATCH")):
                    dl_payload[0] = pay
                    with self.assertRaises(SecurityBoundaryError) as ctx_e:
                        dk.install_compose_engine(source_mode="official")
                    self.assertEqual(ctx_e.exception.code, exp_c)
                with self.assertRaises(SecurityBoundaryError) as ctx_ut:
                    dk.install_compose_engine(source_mode="custom", custom_url="https://releases.example.com/c", expected_sha256=x86_sha)
                self.assertEqual((ctx_ut.exception.code, dl_calls[0]), ("COMPOSE_UNTRUSTED_DIGEST", 2))
                with self.assertRaises(SecurityBoundaryError) as ctx_ut_op:
                    dk.start_compose_engine_install_operation(source_mode="custom", custom_url="https://releases.example.com/c", expected_sha256=x86_sha, wait_timeout_sec=1.0)
                self.assertEqual(ctx_ut_op.exception.code, "COMPOSE_UNTRUSTED_DIGEST")

                dk_x86 = self._make_backend(state_dir=root / "dk-x86", compose_dir=compose_dir, compose_bin_dir=compose_bin_dir, pool_mount=pool_mount, owner_id="u10001", cmd_runner=fake_runner, compose_downloader=fake_dl, trusted_compose_sha256s={x86_sha})
                dl_payload[0] = (x86_elf, None)
                with self.assertRaises(SecurityBoundaryError) as ctx_arch:
                    dk_x86.install_compose_engine(source_mode="custom", custom_url="https://releases.example.com/c", expected_sha256=x86_sha)
                self.assertEqual(ctx_arch.exception.code, "COMPOSE_BINARY_INVALID_ARCH")
                bad_f = root / "sh.bin"; bad_f.write_bytes(b"#!/bin/sh\n")
                with self.assertRaises(SecurityBoundaryError):
                    verify_elf64_aarch64_binary(bad_f)

                dl_payload[0] = (arm64_elf, None)
                smoke_rc[0] = 126
                with self.assertRaises(SecurityBoundaryError) as ctx_smk:
                    dk.install_compose_engine(source_mode="official")
                self.assertEqual(ctx_smk.exception.code, "COMPOSE_ENGINE_SMOKE_FAILED")

            with self.subTest("selected_mirror_and_official_fallback"):
                mirror = compose_installer.DEFAULT_COMPOSE_DAOCLOUD_URL
                select_sources.return_value = [mirror, DEFAULT_COMPOSE_ARM64_URL]
                smoke_rc[0] = 0
                dl_payload[0] = (arm64_elf, None)
                for first_result in ("ok", "interrupted", "wrong_digest"):
                    with self.subTest(first_result=first_result):
                        def download(url: str, dest: Path, limit: int) -> tuple[str, int, str]:
                            if url == mirror and first_result != "ok":
                                dest.write_bytes(b"incomplete")
                                if first_result == "interrupted":
                                    raise SecurityBoundaryError("COMPOSE_DOWNLOAD_FAILED", "transfer interrupted", 502)
                                return hashlib.sha256(b"incomplete").hexdigest(), 10, url
                            return fake_dl(url, dest, limit)

                        with mock.patch.object(dk, "_compose_downloader", side_effect=download) as downloader:
                            result = dk.install_compose_engine(source_mode="official")
                        expected_urls = [mirror] if first_result == "ok" else [mirror, DEFAULT_COMPOSE_ARM64_URL]
                        self.assertEqual([call.args[0] for call in downloader.call_args_list], expected_urls)
                        self.assertEqual(result["sha256"], arm64_sha)
                        self.assertEqual(json.loads(dk.compose_meta_file.read_bytes())["url"], expected_urls[-1])
                        self.assertEqual((compose_bin_dir / "docker-compose").read_bytes(), arm64_elf)
                select_sources.return_value = [DEFAULT_COMPOSE_ARM64_URL]

            with self.subTest("explicit_url_never_uses_built_in_sources"):
                custom_url = "https://mirror.example.com/custom-compose"
                select_sources.reset_mock()
                failure = SecurityBoundaryError("COMPOSE_DOWNLOAD_FAILED", "transfer interrupted", 502)
                with mock.patch.object(dk, "_compose_downloader", side_effect=failure) as downloader:
                    with self.assertRaises(SecurityBoundaryError):
                        dk.install_compose_engine(custom_url=custom_url)
                select_sources.assert_not_called()
                self.assertEqual([call.args[0] for call in downloader.call_args_list], [custom_url])
                self.assertEqual((compose_bin_dir / "docker-compose").read_bytes(), arm64_elf)

            with self.subTest("install_native_direct_exec_tamper_block_and_external_binary"):
                smoke_rc[0] = 0
                dl_payload[0] = (arm64_elf, None)
                inst_r = dk.install_compose_engine(source_mode="official")
                self.assertEqual((inst_r["composeEngine"]["source"], inst_r["composeEngine"]["managedTrusted"]), ("managed_binary", True))
                managed_bin = compose_bin_dir / "docker-compose"
                if os.name == "posix":
                    self.assertEqual(managed_bin.stat().st_mode & 0o777, 0o755)
                recorded_cmds.clear()
                dk.deploy_compose_stack(stack_name="demo", yaml_text=valid_yaml)
                self.assertEqual([c[0] for c in recorded_cmds if "-p" in c and "up" in c], [str(managed_bin)])

                native_path[0], native_ok[0] = "/usr/libexec/docker/cli-plugins/docker-compose", True
                recorded_cmds.clear()
                nat_det = dk.detect_compose_engine()
                self.assertEqual((nat_det["source"], nat_det["binaryPath"]), ("native_plugin", "/usr/libexec/docker/cli-plugins/docker-compose"))
                dk.deploy_compose_stack(stack_name="demo-native", yaml_text=valid_yaml)
                self.assertEqual([c[0] for c in recorded_cmds if "-p" in c and "up" in c], ["/usr/libexec/docker/cli-plugins/docker-compose"])
                self.assertFalse(any(c[:2] == ["/data/docker/docker", "compose"] for c in recorded_cmds))
                native_path[0], native_ok[0] = None, False

                managed_bin.write_bytes(b"#!/bin/sh\ntampered\n")
                recorded_cmds.clear()
                self.assertFalse(dk.detect_compose_engine()["managedTrusted"])
                with self.assertRaises(SecurityBoundaryError) as ctx_tamp:
                    dk.deploy_compose_stack(stack_name="demo", yaml_text=valid_yaml)
                self.assertEqual((ctx_tamp.exception.code, recorded_cmds), ("COMPOSE_ENGINE_UNTRUSTED", []))
                self.assertTrue(dk.uninstall_compose_engine()["removed"])

                ext_path[0] = "/tmp/docker-compose"
                self.assertEqual(dk.detect_compose_engine()["source"], "missing")
                ext_path[0] = "/usr/bin/docker-compose"
                self.assertEqual(dk.detect_compose_engine()["source"], "external_binary")
                ext_path[0] = None

            with self.subTest("http_compose_engine_install_and_uninstall"):
                ui_dir = root / "dk-ui"
                ui_dir.mkdir(parents=True)
                (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
                srv = DockerCtlHTTPServer(("127.0.0.1", 0), backend=dk, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
                start_test_server(srv)
                try:
                    toks = _bootstrap_http_tokens(srv.server_address[1])
                    hdrs = {"X-Dockerctl-Session": toks["sess"], "X-CSRF-Token": toks["csrf"]}
                    self.assertEqual(_http_post_json(f"{toks['base']}/api/compose/engine/install", {"sourceMode": "custom", "url": "https://mirror.example.com/c", "sha256": x86_sha, "waitTimeoutSec": 5}, hdrs), (403, {"ok": False, "errorCode": "COMPOSE_UNTRUSTED_DIGEST", "error": mock.ANY}))
                    st_i, b_i = _http_post_json(f"{toks['base']}/api/compose/engine/install", {"sourceMode": "custom", "url": "https://mirror.example.com/c", "sha256": arm64_sha, "waitTimeoutSec": 5}, hdrs)
                    self.assertEqual((st_i, b_i["composeEngine"]["source"]), (200, "managed_binary"))
                    st_u, b_u = _http_post_json(f"{toks['base']}/api/compose/engine/uninstall", {}, hdrs)
                    self.assertEqual((st_u, b_u["composeEngine"]["source"]), (200, "missing"))
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_custom_compose_engine_three_tier_digest_and_revocation(self) -> None:
        hdr_off = bytearray(64)
        hdr_off[0:4], hdr_off[4], hdr_off[5], hdr_off[18:20] = b"\x7fELF", 2, 1, (183).to_bytes(2, "little")
        off_elf = bytes(hdr_off)
        off_sha = hashlib.sha256(off_elf).hexdigest()

        hdr_cust = bytearray(hdr_off)
        hdr_cust[63] = 0x42
        cust_elf = bytes(hdr_cust)
        cust_sha = hashlib.sha256(cust_elf).hexdigest()

        hdr_cust2 = bytearray(hdr_cust)
        hdr_cust2[62] = 0x99
        cust_elf_2 = bytes(hdr_cust2)
        cust_sha_2 = hashlib.sha256(cust_elf_2).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            st_dir, cmp_dir, bin_dir = root / "dk-st", root / "dk-cmp", root / "dk-bin"
            dl_calls = [0]
            dl_bytes = [cust_elf]
            smoke_calls: list[list[str]] = []
            deploy_cmds: list[list[str]] = []

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if len(argv) == 2 and argv[1] == "version":
                    smoke_calls.append(list(argv))
                    return 0, "Docker Compose version v2.41.0-custom\n", ""
                if "-f" in argv and "up" in argv:
                    deploy_cmds.append(list(argv))
                return 0, "", ""

            def fake_dl(url: str, dest_tmp: Path, _max_bytes: int) -> tuple[str, int, str]:
                dl_calls[0] += 1
                data = dl_bytes[0]
                dest_tmp.write_bytes(data)
                return hashlib.sha256(data).hexdigest(), len(data), url

            dk = self._make_backend(
                state_dir=st_dir,
                compose_dir=cmp_dir,
                compose_bin_dir=bin_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                compose_downloader=fake_dl,
                http_long_op_wait_sec=5.0,
                trusted_compose_sha256s={off_sha},
                host_privilege_euid_getter=lambda: 0,
                native_compose_plugin_finder=lambda: None,
                external_compose_which=lambda: None,
            )
            cust_url = "https://mirror.example.com/docker-compose-custom"
            normal_yaml = "services:\n  app:\n    image: alpine:3.20\n"

            # Tier 1: official trusted digest via custom mirror works in DISABLED with zero confirmation
            dl_bytes[0] = off_elf
            r_t1 = dk.install_compose_engine(source_mode="custom", custom_url=cust_url, expected_sha256="")
            self.assertEqual((r_t1["digestTrustSource"], r_t1["composeEngine"]["managedDigestTrustSource"]), ("official_trusted", "official_trusted"))
            dk.uninstall_compose_engine()

            # Tier 2: user-provided non-official sha256 -> DISABLED=403 (0 dl, 0 smoke), ENABLED=409 (0 dl, 0 smoke), confirmed=OK
            dl_bytes[0] = cust_elf
            smoke_calls.clear(); dl_calls[0] = 0
            with self.assertRaises(SecurityBoundaryError) as ctx_d2:
                dk.install_compose_engine(source_mode="custom", custom_url=cust_url, expected_sha256=cust_sha)
            self.assertEqual((ctx_d2.exception.code, dl_calls[0], smoke_calls), ("COMPOSE_UNTRUSTED_DIGEST", 0, []))

            _approve_host_privilege(dk.host_privilege)
            with self.assertRaises(HostPrivilegeConfirmationRequired) as ctx_c2:
                dk.install_compose_engine(source_mode="custom", custom_url=cust_url, expected_sha256=cust_sha)
            self.assertEqual((ctx_c2.exception.extra["digestTrustSource"], dl_calls[0], smoke_calls), ("host_privileged_user_sha256", 0, []))

            r_t2 = dk.install_compose_engine(source_mode="custom", custom_url=cust_url, expected_sha256=cust_sha, confirm_host_privilege=True)
            self.assertEqual((r_t2["digestTrustSource"], r_t2["composeEngine"]["managedRequiresHostPrivilege"]), ("host_privileged_user_sha256", True))
            dk.uninstall_compose_engine()

            # Tier 3: omitted sha256 with non-official binary -> DISABLED=400 without smoke; ENABLED unconfirmed=409 without smoke (+async poll); confirmed=OK
            dk.host_privilege.revoke_cli()
            smoke_calls.clear()
            with self.assertRaises(SecurityBoundaryError) as ctx_d3:
                dk.install_compose_engine(source_mode="custom", custom_url=cust_url, expected_sha256="")
            self.assertEqual((ctx_d3.exception.code, smoke_calls), ("COMPOSE_SHA256_MISMATCH", []))

            _approve_host_privilege(dk.host_privilege)
            with self.assertRaises(HostPrivilegeConfirmationRequired) as ctx_c3:
                dk.install_compose_engine(source_mode="custom", custom_url=cust_url, expected_sha256="")
            self.assertEqual(
                (ctx_c3.exception.extra["digestTrustSource"], ctx_c3.exception.extra["actualSha256"], smoke_calls),
                ("host_privileged_recorded_sha256", cust_sha, []),
            )
            with (
                mock.patch.object(compose_engine, "select_compose_download_sources", return_value=[DEFAULT_COMPOSE_ARM64_URL]),
                self.assertRaises(SecurityBoundaryError) as wrong_official,
            ):
                dk.install_compose_engine(source_mode="official")
            self.assertEqual((wrong_official.exception.code, smoke_calls), ("COMPOSE_SHA256_MISMATCH", []))

            # Observe the published failure and retry before the original worker can exit.
            request_accepted = threading.Event()
            failure_published = threading.Event()
            retry_finished = threading.Event()
            finish_error = dk._operation_service._finish_operation_error

            def pause_after_publication(*args, **kwargs):
                request_accepted.wait()
                finish_error(*args, **kwargs)
                failure_published.set()
                retry_finished.wait()

            try:
                with mock.patch.object(dk._operation_service, "_finish_operation_error", pause_after_publication):
                    st_async, acc_async = dk.start_compose_engine_install_operation(
                        source_mode="custom", custom_url=cust_url, expected_sha256="", wait_timeout_sec=0.0,
                    )
                    request_accepted.set()
                    self.assertEqual(st_async, 202)
                    self.assertTrue(failure_published.wait(timeout=3.0))

                op_async = dk.get_operation(acc_async["operationId"])
                self.assertEqual((op_async["operationStatus"], op_async["errorCode"], op_async["actualSha256"], op_async["digestTrustSource"], smoke_calls), ("failed", "HOST_PRIVILEGE_CONFIRM_REQUIRED", cust_sha, "host_privileged_recorded_sha256", []))
                with self.assertRaises(HostPrivilegeConfirmationRequired) as ctx_no_bind:
                    dk.install_compose_engine(source_mode="custom", custom_url=cust_url, expected_sha256="", confirm_host_privilege=True)
            finally:
                request_accepted.set()
                retry_finished.set()
            self.assertEqual((ctx_no_bind.exception.status, ctx_no_bind.exception.extra["actualSha256"], smoke_calls), (409, cust_sha, []))

            dl_bytes[0] = cust_elf_2
            with self.assertRaises(HostPrivilegeConfirmationRequired) as ctx_toctou:
                dk.install_compose_engine(source_mode="custom", custom_url=cust_url, expected_sha256="", confirm_host_privilege=True, confirmed_sha256=cust_sha)
            self.assertEqual(
                (
                    ctx_toctou.exception.status,
                    ctx_toctou.exception.extra["digestTrustSource"],
                    ctx_toctou.exception.extra["actualSha256"],
                    ctx_toctou.exception.extra["previousConfirmedSha256"],
                    smoke_calls,
                ),
                (409, "host_privileged_recorded_sha256", cust_sha_2, cust_sha, []),
            )

            # Matching confirmedSha256 via HTTP succeeds and locks recorded SHA-256
            dl_bytes[0] = cust_elf
            ui_dir = root / "dk-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
            srv = DockerCtlHTTPServer(("127.0.0.1", 0), backend=dk, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
            start_test_server(srv)
            try:
                toks = _bootstrap_http_tokens(srv.server_address[1])
                hdrs = {"X-Dockerctl-Session": toks["sess"], "X-CSRF-Token": toks["csrf"]}
                st_rec, b_rec = _http_post_json(
                    f"{toks['base']}/api/compose/engine/install",
                    {"sourceMode": "custom", "url": cust_url, "sha256": "", "confirmedSha256": cust_sha, "confirmHostPrivilege": True, "waitTimeoutSec": 5},
                    hdrs,
                )
                self.assertEqual((st_rec, b_rec["digestTrustSource"], b_rec["sha256"], b_rec["composeEngine"]["available"]), (200, "host_privileged_recorded_sha256", cust_sha, True))
            finally:
                srv.shutdown()
                srv.server_close()

            # A normal stack still requires a live grant when its selected engine is non-official.
            def revoke_during_probe(argv: list[str], timeout: float) -> tuple[int, str, str]:
                if argv[1:] == ["version"]:
                    dk.host_privilege.revoke_cli()
                return runner(argv, timeout)

            with mock.patch.object(dk, "cmd_runner", side_effect=revoke_during_probe):
                with self.assertRaises(SecurityBoundaryError) as during_probe:
                    dk.deploy_compose_stack(stack_name="revoked-mid-probe", yaml_text=normal_yaml)
            self.assertEqual((during_probe.exception.code, deploy_cmds), ("COMPOSE_ENGINE_UNTRUSTED", []))
            self.assertFalse((cmp_dir / "revoked-mid-probe").exists())

            # Revoked binary remains on disk and is excluded from subsequent probes.
            smoke_calls.clear(); deploy_cmds.clear()
            det_rev = dk.detect_compose_engine()
            self.assertEqual(
                (det_rev["managedInstalled"], det_rev["managedTrusted"], det_rev["managedRequiresHostPrivilege"], det_rev["managedDigestTrustSource"], smoke_calls),
                (True, False, True, "host_privileged_recorded_sha256", []),
            )
            self.assertTrue((bin_dir / "docker-compose").is_file())
            with self.assertRaises(SecurityBoundaryError) as ctx_block:
                dk.deploy_compose_stack(stack_name="blocked-rev", yaml_text=normal_yaml)
            self.assertEqual((ctx_block.exception.code, deploy_cmds), ("COMPOSE_ENGINE_UNTRUSTED", []))

            # Re-enabling restores non-official binary execution, but tampering on disk is rejected without updating metadata
            _approve_host_privilege(dk.host_privilege)
            self.assertTrue(dk.deploy_compose_stack(stack_name="restored-ok", yaml_text=normal_yaml)["ok"])
            (bin_dir / "docker-compose").write_bytes(b"#!/bin/sh\necho pwned\n")
            meta_before = dk.compose_meta_file.read_text(encoding="utf-8")
            det_tamper = dk.detect_compose_engine()
            self.assertEqual((det_tamper["managedTrusted"], det_tamper["managedDigestTrustSource"], dk.compose_meta_file.read_text(encoding="utf-8")), (False, "untrusted", meta_before))

    def test_compose_engine_stat_keyed_cache_and_security_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            bin_dir = root / "bin"
            bin_dir.mkdir(mode=0o755)
            managed_bin = bin_dir / "docker-compose"
            payload_bytes = b"\x7fELF" + b"\x00" * 64
            managed_bin.write_bytes(payload_bytes)
            managed_bin.chmod(0o755)
            payload_sha = hashlib.sha256(payload_bytes).hexdigest()

            mono = [100.0]
            version_calls = [0]

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if argv[0] == str(managed_bin) and argv[1:] == ["version"]:
                    version_calls[0] += 1
                    return 0, "Docker Compose version v2.40.3\n", ""
                return 0, "", ""

            dk = self._make_backend(
                state_dir=root / "state",
                compose_dir=root / "compose",
                compose_bin_dir=bin_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                monotonic_clock=lambda: mono[0],
                trusted_compose_sha256s=[payload_sha],
                native_compose_plugin_finder=lambda: None,
                external_compose_which=lambda: None,
                host_privilege_euid_getter=lambda: 0,
                overview_cache_ttl_sec=0.0,
                compose_probe_cache_ttl_sec=30.0,
            )

            with mock.patch.object(
                compose_engine,
                "_sha256_regular_file",
                wraps=compose_installer._sha256_regular_file,
            ) as hash_spy:
                ov1 = dk.get_overview()
                ov2 = dk.get_overview()
                self.assertTrue(ov1["composeEngine"]["available"])
                self.assertEqual(ov1["composeEngine"]["source"], "managed_binary")
                self.assertEqual(ov2["composeEngine"], ov1["composeEngine"])
                self.assertEqual(hash_spy.call_count, 1)
                self.assertEqual(version_calls[0], 1)

                # Toggling host privilege immediately invalidates the stat-keyed cache.
                _approve_host_privilege(dk.host_privilege)
                dk.detect_compose_engine()
                self.assertEqual(hash_spy.call_count, 2)
                self.assertEqual(version_calls[0], 2)

                # Changing file permission bits immediately bypasses cache and rejects insecure mode.
                if os.name == "posix":
                    managed_bin.chmod(0o777)
                    bad_perm = dk.detect_compose_engine()
                    self.assertFalse(bad_perm["managedTrusted"])
                    self.assertFalse(bad_perm["available"])
                    managed_bin.chmod(0o755)
                    restored = dk.detect_compose_engine()
                    self.assertTrue(restored["managedTrusted"])
                    self.assertEqual(hash_spy.call_count, 3)

                # Mutating file content triggers immediate re-verification and rejects tampered binary.
                managed_bin.write_bytes(b"\x7fELF" + b"\x01" * 65)
                tampered = dk.detect_compose_engine()
                self.assertFalse(tampered["managedTrusted"])
                self.assertFalse(tampered["available"])
                self.assertEqual(hash_spy.call_count, 4)

                # Restore trusted binary, verify once, then advance monotonic clock past TTL.
                managed_bin.write_bytes(payload_bytes)
                managed_bin.chmod(0o755)
                self.assertTrue(dk.detect_compose_engine()["managedTrusted"])
                self.assertEqual(hash_spy.call_count, 5)
                mono[0] += 31.0
                self.assertTrue(dk.detect_compose_engine()["managedTrusted"])
                self.assertEqual(hash_spy.call_count, 6)

    def test_compose_engine_manual_refresh_bypasses_cache_and_backfills(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            bin_dir = root / "bin"
            bin_dir.mkdir(parents=True)
            managed_bin = bin_dir / "docker-compose"
            payload_bytes = b"\x7fELF" + b"\x00" * 64
            managed_bin.write_bytes(payload_bytes)
            managed_bin.chmod(0o755)
            payload_sha = hashlib.sha256(payload_bytes).hexdigest()

            mono = [100.0]
            cli_healthy = [False]
            version_calls = [0]

            def runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
                if argv == [str(managed_bin), "version"]:
                    version_calls[0] += 1
                    if not cli_healthy[0]:
                        return 1, "", "transient cli failure"
                    return 0, "Docker Compose version v2.40.3\n", ""
                return 0, "", ""

            dk = self._make_backend(
                state_dir=root / "state",
                compose_dir=root / "compose",
                compose_bin_dir=bin_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                monotonic_clock=lambda: mono[0],
                trusted_compose_sha256s=[payload_sha],
                native_compose_plugin_finder=lambda: None,
                external_compose_which=lambda: None,
                host_privilege_euid_getter=lambda: 0,
                compose_probe_cache_ttl_sec=30.0,
            )

            ui_dir = root / "dk-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            srv = DockerCtlHTTPServer(("127.0.0.1", 0), backend=dk, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
            start_test_server(srv)
            try:
                toks = _bootstrap_http_tokens(srv.server_address[1])
                hdrs = {"X-Dockerctl-Session": toks["sess"]}

                # t=0: overview probes Compose while CLI transiently fails (populates 1.5s overview cache).
                st_ov0, b_ov0 = _http_get_json(f"{toks['base']}/api/overview", hdrs)
                self.assertEqual(st_ov0, 200)
                self.assertFalse(b_ov0["composeEngine"]["available"])
                self.assertEqual(version_calls[0], 1)

                # CLI recovers while binary file identity remains unchanged.
                cli_healthy[0] = True
                mono[0] = 101.0

                # Default GET /api/compose/engine still reuses the 30s cache.
                st_cached, b_cached = _http_get_json(f"{toks['base']}/api/compose/engine", hdrs)
                self.assertEqual(st_cached, 200)
                self.assertFalse(b_cached["composeEngine"]["available"])
                self.assertEqual(version_calls[0], 1)

                # Manual re-detect (?refresh=1) bypasses cache, succeeds immediately, backfills compose cache,
                # and invalidates the outer overview cache.
                st_ref, b_ref = _http_get_json(f"{toks['base']}/api/compose/engine?refresh=1", hdrs)
                self.assertEqual(st_ref, 200)
                self.assertTrue(b_ref["composeEngine"]["available"])
                self.assertEqual(b_ref["composeEngine"]["source"], "managed_binary")
                self.assertEqual(b_ref["composeEngine"]["version"], "v2.40.3")
                self.assertEqual(version_calls[0], 2)

                # t=1.25 (still within the default 1.5s overview TTL from t=0):
                # GET /api/overview must reflect available=True without re-probing Compose version.
                mono[0] = 101.25
                st_ov1, b_ov1 = _http_get_json(f"{toks['base']}/api/overview", hdrs)
                self.assertEqual(st_ov1, 200)
                self.assertTrue(b_ov1["composeEngine"]["available"])
                self.assertEqual(b_ov1["composeEngine"]["source"], "managed_binary")
                self.assertEqual(version_calls[0], 2)

                # t=2 (still within 30s Compose TTL): subsequent normal reads continue hitting the backfilled cache.
                mono[0] = 102.0
                st_norm, b_norm = _http_get_json(f"{toks['base']}/api/compose/engine", hdrs)
                self.assertEqual(st_norm, 200)
                self.assertTrue(b_norm["composeEngine"]["available"])
                self.assertEqual(version_calls[0], 2)
            finally:
                srv.shutdown()
                srv.server_close()

if __name__ == "__main__":
    unittest.main()
