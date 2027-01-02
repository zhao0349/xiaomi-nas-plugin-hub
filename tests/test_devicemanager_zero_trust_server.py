"""Tests for Device Manager Zero-Trust HTTP server inheritance and file-boundary wrappers."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hub.security import (
    BoundedRevocationStore,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
)
from tests._helpers import REPO_ROOT
from tests.test_devicemanager_backend import dm


class DeviceManagerZeroTrustServerTest(unittest.TestCase):
    def test_inherits_zero_trust_server_and_enforces_vendored_security(self) -> None:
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
            with patch.object(dm.ThreadingHTTPServer, "__init__", return_value=None):
                srv = dm.DeviceManagerHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=root, dev=False)
            self.assertIsInstance(srv.revocations, BoundedRevocationStore)

    def test_send_bytes_rejects_wildcard_cors_header(self) -> None:
        handler = dm.DeviceManagerRequestHandler.__new__(dm.DeviceManagerRequestHandler)
        handler.send_response = lambda *_a: None  # type: ignore[method-assign]
        handler.send_header = lambda *_a: None  # type: ignore[method-assign]
        handler.end_headers = lambda: None  # type: ignore[method-assign]
        handler.wfile = open(os.devnull, "wb")  # type: ignore[assignment]
        try:
            with self.assertRaises(RuntimeError):
                handler._send_bytes(200, b"ok", "text/plain", {"Access-Control-Allow-Origin": "*"})
        finally:
            handler.wfile.close()

    def test_atomic_write_helpers_preserve_oserror_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_dir = root / "real_dir"
            real_dir.mkdir()
            regular = root / "state.json"
            regular.write_bytes(b"0123456789")
            symlink_file = root / "state_link.json"
            symlink_file.symlink_to(regular)

            with self.assertRaises(OSError):
                dm._atomic_write_bytes(symlink_file, b"payload")
            with self.assertRaises(OSError):
                dm._atomic_write_json(real_dir, {"ok": True})


if __name__ == "__main__":
    unittest.main()
