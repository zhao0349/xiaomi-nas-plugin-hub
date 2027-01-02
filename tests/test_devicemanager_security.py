"""Security contract and file-boundary tests for the Device Manager runtime."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from adapters.devicemanager.runtime import xmhub_devicemanager as dm
from hub.security import (
    BoundedRevocationStore,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
)
from tests._helpers import REPO_ROOT


class DeviceManagerSecurityContractTest(unittest.TestCase):
    def test_send_bytes_rejects_crlf_and_wildcard_cors_headers(self) -> None:
        handler = dm.DeviceManagerRequestHandler.__new__(dm.DeviceManagerRequestHandler)
        handler.send_response = lambda *_a: None  # type: ignore[method-assign]
        handler.send_header = lambda *_a: None  # type: ignore[method-assign]
        handler.end_headers = lambda: None  # type: ignore[method-assign]
        handler.wfile = open(os.devnull, "wb")  # type: ignore[assignment]
        try:
            with self.assertRaises(ValueError):
                handler._send_bytes(200, b"ok", "text/plain\r\nX-Injected: 1")
            with self.assertRaises(ValueError):
                handler._send_bytes(200, b"ok", "text/plain", {"X-Test": "ok\nEvil: 1"})
            with self.assertRaises(RuntimeError):
                handler._send_bytes(200, b"ok", "text/plain", {"Access-Control-Allow-Origin": "*"})
        finally:
            handler.wfile.close()

    def test_vendors_hub_security_and_preserves_oserror_file_boundaries(self) -> None:
        spec_path = REPO_ROOT / "adapters" / "devicemanager" / "spec.json"
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        self.assertIn("hub/security.py", spec.get("vendorModules", []))
        self.assertIsNot(spec.get("verification", {}).get("requireVendoredSecurity"), False)
        self.assertTrue(issubclass(dm.DeviceManagerHTTPServer, ZeroTrustPluginHTTPServer))
        self.assertTrue(issubclass(dm.DeviceManagerRequestHandler, ZeroTrustPluginRequestHandler))
        self.assertEqual(dm.DeviceManagerHTTPServer.request_queue_size, 64)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backend = dm.DeviceMonitorBackend(state_dir=root / "srv-state", pool_mount=root / "pool0")
            with patch.object(ThreadingHTTPServer, "__init__", return_value=None):
                srv = dm.DeviceManagerHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=root, dev=False)
            self.assertIsInstance(srv.revocations, BoundedRevocationStore)
            real_dir = root / "real_dir"
            real_dir.mkdir()
            symlink_dir = root / "symlink_dir"
            symlink_dir.symlink_to(real_dir, target_is_directory=True)
            with self.assertRaises(OSError):
                dm._ensure_private_dir(symlink_dir)

            blocking_file = root / "not_a_dir"
            blocking_file.write_text("x", encoding="utf-8")
            with self.assertRaises(OSError):
                dm._ensure_private_dir(blocking_file)

            regular = root / "state.json"
            regular.write_bytes(b"0123456789")
            self.assertEqual(dm._read_regular_file_bytes(regular, max_bytes=16), b"0123456789")
            with self.assertRaises(OSError):
                dm._read_regular_file_bytes(regular, max_bytes=4)

            symlink_file = root / "state_link.json"
            symlink_file.symlink_to(regular)
            with self.assertRaises(OSError):
                dm._read_regular_file_bytes(symlink_file, max_bytes=16)
            with self.assertRaises(OSError):
                dm._atomic_write_bytes(symlink_file, b"payload")
            with self.assertRaises(OSError):
                dm._atomic_write_json(real_dir, {"ok": True})

            if os.name != "nt":
                hardlink_file = root / "state_hardlink.json"
                os.link(regular, hardlink_file)
                with self.assertRaises(OSError):
                    dm._read_regular_file_bytes(hardlink_file, max_bytes=16)


if __name__ == "__main__":
    unittest.main()
