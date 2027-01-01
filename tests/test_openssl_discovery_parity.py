"""Verify OpenSSL fallback discovery parity between hub.signing and scripts/download_plugin_sdk."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path, PurePosixPath, PureWindowsPath
from unittest.mock import patch

import hub.signing as signing
from hub.signing import SignatureError
from scripts import download_plugin_sdk

REPO_ROOT = Path(__file__).resolve().parents[1]


class OpenSslDiscoveryParityTest(unittest.TestCase):
    def test_signing_openssl_discovery_parity_with_sdk_downloader(self) -> None:
        self.assertEqual(signing.OPENSSL_CANDIDATES, download_plugin_sdk.OPENSSL_CANDIDATES)

        signing_src = (REPO_ROOT / "hub" / "signing.py").read_text(encoding="utf-8")
        downloader_src = (REPO_ROOT / "scripts" / "download_plugin_sdk.py").read_text(encoding="utf-8")
        signing_code = compile(signing_src, str(REPO_ROOT / "hub" / "signing.py"), "exec")
        downloader_code = compile(downloader_src, str(REPO_ROOT / "scripts" / "download_plugin_sdk.py"), "exec")

        candidates_by_platform = {}
        for os_name, platform in (("nt", "win32"), ("posix", "darwin"), ("posix", "linux")):
            with (
                self.subTest(os_name=os_name, platform=platform),
                patch.object(os, "name", os_name),
                patch.object(sys, "platform", platform),
            ):
                signing_ns: dict[str, object] = {"__name__": "_parity_signing"}
                downloader_ns: dict[str, object] = {"__name__": "_parity_downloader"}
                exec(signing_code, signing_ns)
                exec(downloader_code, downloader_ns)
                self.assertEqual(signing_ns["OPENSSL_CANDIDATES"], downloader_ns["OPENSSL_CANDIDATES"])
                candidates_by_platform[platform] = signing_ns["OPENSSL_CANDIDATES"]

        win_candidates = candidates_by_platform["win32"]
        self.assertIn(r"C:\Program Files\Git\ucrt64\bin\openssl.exe", win_candidates)

        mac_candidates = candidates_by_platform["darwin"]
        self.assertLess(
            mac_candidates.index("/opt/homebrew/opt/openssl@3/bin/openssl"),
            mac_candidates.index("/usr/bin/openssl"),
        )

        # Verify fallback selection with synthetic platform paths and a pinned PATH lookup stub
        # so the test behaves identically on Windows, macOS, and Linux hosts.
        def synthetic_path_factory(pure_cls, existing):
            existing_paths = {pure_cls(item) for item in existing}

            class SyntheticPath:
                def __init__(self, raw):
                    self._pure = pure_cls(raw)

                def resolve(self, strict=False):
                    if self._pure in existing_paths:
                        return self
                    raise FileNotFoundError(str(self._pure))

                def __str__(self):
                    return str(self._pure)

            return SyntheticPath

        with patch.object(signing.shutil, "which", return_value=None) as which_mock:
            ucrt64 = PureWindowsPath(r"C:\Program Files\Git\ucrt64\bin\openssl.exe")
            with (
                patch.object(signing, "OPENSSL_CANDIDATES", win_candidates),
                patch.object(signing, "Path", synthetic_path_factory(PureWindowsPath, (ucrt64,))),
                patch.object(signing, "_fallback_identity", return_value=(1, 2)),
            ):
                self.assertEqual(signing.find_openssl(), str(ucrt64))

            homebrew = PurePosixPath("/opt/homebrew/opt/openssl@3/bin/openssl")
            system_ssl = PurePosixPath("/usr/bin/openssl")
            with (
                patch.object(signing, "OPENSSL_CANDIDATES", mac_candidates),
                patch.object(signing, "Path", synthetic_path_factory(PurePosixPath, (homebrew, system_ssl))),
                patch.object(signing, "_fallback_identity", return_value=(1, 3)),
            ):
                self.assertEqual(signing.find_openssl(), str(homebrew))

            self.assertEqual(which_mock.call_count, 2)

        # Verify identical acceptance/rejection rules between hub.signing and scripts/download_plugin_sdk.
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, PATH=""):
            work = Path(tmp)
            for candidates in ((), (str(work), str(work / "missing"))):
                with (
                    self.subTest(candidates=candidates),
                    patch.object(signing, "OPENSSL_CANDIDATES", candidates),
                    patch.object(download_plugin_sdk, "OPENSSL_CANDIDATES", candidates),
                ):
                    with self.assertRaisesRegex(SignatureError, r"installation location.*permissions.*PATH"):
                        signing.find_openssl()
                    with self.assertRaisesRegex(ValueError, "找不到 openssl"):
                        download_plugin_sdk._find_openssl()

            if os.name != "posix":
                return

            target = work / "tool"
            target.touch()
            link = work / "openssl"
            link.symlink_to(target)
            with (
                patch.object(signing, "OPENSSL_CANDIDATES", (str(link),)),
                patch.object(download_plugin_sdk, "OPENSSL_CANDIDATES", (str(link),)),
            ):
                for mode in (0o644, 0o775, 0o757):
                    target.chmod(mode)
                    with self.subTest(mode=oct(mode)):
                        with self.assertRaisesRegex(SignatureError, r"installation location.*permissions.*PATH"):
                            signing.find_openssl()
                        with self.assertRaisesRegex(ValueError, "找不到 openssl"):
                            download_plugin_sdk._find_openssl()

                target.chmod(0o755)
                expected_resolved = str(target.resolve())
                self.assertEqual(signing.find_openssl(), expected_resolved)
                self.assertEqual(download_plugin_sdk._find_openssl().checked_path(), expected_resolved)

                with patch.dict(os.environ, PATH=str(work)):
                    self.assertEqual(signing.find_openssl(), str(link))
                    self.assertEqual(download_plugin_sdk._find_openssl().checked_path(), str(link))

                with patch.object(Path, "lstat") as stat_target, patch.object(os, "getuid", return_value=1000):
                    stat_target.return_value.st_mode = 0o100755
                    stat_target.return_value.st_uid = 0
                    self.assertEqual(signing.find_openssl(), expected_resolved)
                    self.assertEqual(download_plugin_sdk._find_openssl().checked_path(), expected_resolved)

                    stat_target.return_value.st_uid = 1001
                    with self.assertRaisesRegex(SignatureError, r"installation location.*permissions.*PATH"):
                        signing.find_openssl()
                    with self.assertRaisesRegex(ValueError, "找不到 openssl"):
                        download_plugin_sdk._find_openssl()


if __name__ == "__main__":
    unittest.main()
