from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from hub.service_cli import (
    build_service_cli_parser,
    parse_service_cli_args,
    run_service_servers,
)


def _make_parser(**overrides: Any):
    defaults: dict[str, Any] = {
        "description": "Test Service",
        "default_unix_socket": "/run/test-svc/http.sock",
        "default_state_dir": "/data/backup/plugins/test-svc/state",
        "default_ui_dir": "/data/plugin/test-svc/current/ui",
    }
    defaults.update(overrides)
    return build_service_cli_parser(**defaults)


class ServiceCliParsingTest(unittest.TestCase):
    def test_defaults_extra_args_and_env_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            na_file = root / "native-access.json"
            na_file.write_text(json.dumps({"user_id": "u20002", "allowed_users": ["u20002"]}), encoding="utf-8")
            pt_file = root / "gateway-proxy-token"
            pt_file.write_text("gateway-secret-token-2026-abcdef\n", encoding="utf-8")

            env = {
                "HOST": "0.0.0.0",
                "UNIX_SOCKET": "  /run/custom.sock  ",
                "SOCKET_GROUP": "adm",
                "PCBACKUP_DATA": str(root / "pcb-state"),
                "STATIC_DIR": str(root / "ui"),
                "POOL_MOUNT": str(root / "pool"),
                "PLUG_USER": "20002",
                "NAS_USER_ID": "10001",
                "PLUG_PORT": "9400",
                "NATIVE_ACCESS_FILE": str(na_file),
                "GATEWAY_PROXY_TOKEN_FILE": str(pt_file),
            }
            with mock.patch.dict(os.environ, env, clear=True), mock.patch("os.umask") as mock_umask:
                parser = _make_parser(
                    state_dir_env="PCBACKUP_DATA",
                    user_id_envs=("PLUG_USER", "NAS_USER_ID"),
                    extra_args=lambda p: p.add_argument("--extra-flag", default="ok"),
                )
                ctx = parse_service_cli_args(parser, [], default_port=9303, port_env="PLUG_PORT")

            mock_umask.assert_called_once_with(0o077)
            self.assertEqual(ctx.args.host, "0.0.0.0")
            self.assertEqual(ctx.args.port, 9400)
            self.assertEqual(ctx.args.unix_socket, "/run/custom.sock")
            self.assertEqual(ctx.args.socket_group, "adm")
            self.assertEqual(ctx.args.state_dir, root / "pcb-state")
            self.assertEqual(ctx.args.ui_dir, root / "ui")
            self.assertEqual(ctx.args.pool_mount, root / "pool")
            self.assertEqual(ctx.args.extra_flag, "ok")
            self.assertEqual(ctx.owner_uid, "u20002")
            self.assertEqual(ctx.admin_users, {"u20002"})
            self.assertEqual(ctx.proxy_token, "gateway-secret-token-2026-abcdef")

    def test_user_id_fallback_and_optional_env_native_access(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_na = Path(tmp) / "does-not-exist.json"
            env = {
                "PLUG_USER": "   ",
                "NAS_USER_ID": "30003",
                "UNIX_SOCKET": "",
                "NATIVE_ACCESS_FILE": str(missing_na),
            }
            with mock.patch.dict(os.environ, env, clear=True), mock.patch("os.umask"):
                parser = _make_parser(user_id_envs=("PLUG_USER", "NAS_USER_ID"))
                ctx = parse_service_cli_args(parser, [], default_port=18120, port_env="PORT")

            self.assertEqual(ctx.owner_uid, "u30003")
            self.assertEqual(ctx.args.port, 18120)
            self.assertEqual(ctx.args.unix_socket, "")
            self.assertIsNone(ctx.admin_users)
            self.assertIsNone(ctx.proxy_token)

    def test_port_validation_error_messages(self) -> None:
        for port_env, bad_val, expected in (
            ("PORT", "abc", "Invalid PORT environment value: 'abc'"),
            ("PLUG_PORT", "xyz", "Invalid PLUG_PORT environment value: 'xyz'"),
        ):
            with self.subTest(port_env=port_env), mock.patch.dict(os.environ, {port_env: bad_val}, clear=True):
                parser = _make_parser()
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
                    parse_service_cli_args(parser, [], default_port=9302, port_env=port_env)
                self.assertIn(expected, stderr.getvalue())

        for bad_port in ("-1", "65536"):
            with self.subTest(bad_port=bad_port), mock.patch.dict(os.environ, {}, clear=True):
                parser = _make_parser()
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
                    parse_service_cli_args(parser, ["--port", bad_port], default_port=9302, port_env="PORT")
                self.assertIn(f"Port out of range (0..65535): {bad_port}", stderr.getvalue())


class ServiceCliLifecycleTest(unittest.TestCase):
    def test_dual_server_lifecycle_teardown_and_kwargs(self) -> None:
        events: list[str] = []
        created: list[dict[str, Any]] = []
        health_running = threading.Event()
        health_stopped = threading.Event()

        class FakeBackend:
            def close(self) -> None:
                events.append("backend.close")

        class FakeServer:
            def __init__(self, addr: Any, **kwargs: Any) -> None:
                self.addr = addr
                self.kwargs = kwargs
                self.is_health = bool(kwargs.get("health_only"))
                created.append({"addr": addr, "kwargs": kwargs})

            def serve_forever(self) -> None:
                if self.is_health:
                    events.append(f"health.serve:{threading.current_thread().name}")
                    health_running.set()
                    health_stopped.wait(timeout=5.0)
                else:
                    health_running.wait(timeout=5.0)
                    events.append("unix.serve")
                    raise KeyboardInterrupt

            def shutdown(self) -> None:
                events.append("health.shutdown" if self.is_health else "unix.shutdown")
                health_stopped.set()

            def server_close(self) -> None:
                events.append("health.close" if self.is_health else "unix.close")

        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("os.umask"):
            parser = _make_parser()
            ctx = parse_service_cli_args(parser, ["--port", "18120"], default_port=18120)

        rc = run_service_servers(
            ctx,
            backend=FakeBackend(),
            server_cls=FakeServer,
            health_thread_name="demo-health",
            unix_server_kwargs={"extra_unix": True},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(created), 2)
        self.assertEqual(created[0]["addr"], "/run/test-svc/http.sock")
        self.assertTrue(created[0]["kwargs"]["trusted_proxy"])
        self.assertTrue(created[0]["kwargs"]["extra_unix"])
        self.assertEqual(created[1]["addr"], ("127.0.0.1", 18120))
        self.assertTrue(created[1]["kwargs"]["health_only"])
        self.assertIn("health.serve:demo-health", events)
        self.assertIn("unix.serve", events)
        self.assertIn("health.shutdown", events)
        self.assertIn("health.close", events)
        self.assertIn("unix.close", events)
        self.assertEqual(events[-1], "backend.close")

    def test_dual_server_cleans_up_unix_and_backend_if_health_bind_fails(self) -> None:
        events: list[str] = []

        class FakeBackend:
            def close(self) -> None:
                events.append("backend.close")

        class FailingHealthServer:
            def __init__(self, addr: Any, **kwargs: Any) -> None:
                if kwargs.get("health_only"):
                    raise OSError("address already in use")

            def server_close(self) -> None:
                events.append("unix.close")

        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("os.umask"):
            ctx = parse_service_cli_args(_make_parser(), [], default_port=18120)

        with self.assertRaises(OSError):
            run_service_servers(
                ctx,
                backend=FakeBackend(),
                server_cls=FailingHealthServer,
                health_thread_name="demo-health",
            )
        self.assertEqual(events, ["unix.close", "backend.close"])

    def test_tcp_mode_dev_and_close_backend_false(self) -> None:
        events: list[str] = []
        created: list[dict[str, Any]] = []

        class FakeBackend:
            def close(self) -> None:
                events.append("backend.close")

        class FakeServer:
            def __init__(self, addr: Any, **kwargs: Any) -> None:
                created.append({"addr": addr, "kwargs": kwargs})

            def serve_forever(self) -> None:
                events.append("tcp.serve")

            def server_close(self) -> None:
                events.append("tcp.close")

        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("os.umask"):
            ctx = parse_service_cli_args(_make_parser(), ["--dev", "--port", "9303"], default_port=9303)

        rc = run_service_servers(
            ctx,
            backend=FakeBackend(),
            server_cls=FakeServer,
            health_thread_name="pcbackup-health",
            tcp_server_kwargs={"companion_release_manifest_path": Path("/tmp/m.json")},
            close_backend=False,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["addr"], ("127.0.0.1", 9303))
        self.assertTrue(created[0]["kwargs"]["dev"])
        self.assertTrue(created[0]["kwargs"]["trusted_proxy"])
        self.assertEqual(created[0]["kwargs"]["companion_release_manifest_path"], Path("/tmp/m.json"))
        self.assertEqual(events, ["tcp.serve", "tcp.close"])

    @unittest.skipUnless(hasattr(signal, "SIGTERM"), "SIGTERM required")
    def test_sigterm_wakes_serve_forever_cleanly(self) -> None:
        stopped = threading.Event()
        events: list[str] = []

        class FakeBackend:
            def close(self) -> None:
                events.append("backend.close")

        class SigtermServer:
            def __init__(self, *_a: Any, **_kw: Any) -> None:
                pass

            def serve_forever(self) -> None:
                events.append("serve.start")
                os.kill(os.getpid(), signal.SIGTERM)
                self.assert_stopped = stopped.wait(timeout=5.0)
                events.append("serve.exit")

            def shutdown(self) -> None:
                events.append("server.shutdown")
                stopped.set()

            def server_close(self) -> None:
                events.append("server.close")

        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("os.umask"):
            ctx = parse_service_cli_args(_make_parser(), ["--unix-socket", "", "--port", "0"], default_port=18120)

        rc = run_service_servers(
            ctx,
            backend=FakeBackend(),
            server_cls=SigtermServer,
            health_thread_name="demo-health",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(events, ["serve.start", "server.shutdown", "serve.exit", "server.close", "backend.close"])


if __name__ == "__main__":
    unittest.main()
