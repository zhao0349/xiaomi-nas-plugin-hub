"""Signed GitHub catalog branches can be read as one archive."""
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
import zipfile

from hub.installer import HubError
from hub.market_sources import CATALOG_ARCHIVE_LIMIT, MarketSources
from hub.signing import ensure_signing_key, public_key_der_sha256, sign_detached


class CatalogTransportTest(unittest.TestCase):
    def test_signed_branch_archive_and_per_file_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            public = root / "source-public.pem"
            private = root / "private.pem"
            fingerprint = ensure_signing_key(private, public, create=True)
            catalog = root / "catalog.json"
            signature = root / "catalog.json.sig"
            catalog.write_bytes(b'{"schemaVersion":1,"name":"Sample","packages":[]}')
            sign_detached(catalog, private, signature)
            files = {p.name: p.read_bytes() for p in (public, catalog, signature)}

            def archive(entries):
                result = io.BytesIO()
                with zipfile.ZipFile(result, "w") as output:
                    for name, data in entries.items():
                        output.writestr("sample-catalog/" + name, data)
                return result.getvalue()

            raw = Mock(side_effect=lambda url, limit: files[url.rsplit("/", 1)[-1]])
            bundle = Mock(return_value=archive(files))
            sources = MarketSources(SimpleNamespace(hub_root=root, public_key=public, security_state_dir=root / "security",
                                                    _key_fingerprint=public_key_der_sha256), raw, bundle)
            sources.developer_mode.is_enabled = Mock(return_value=True)
            url = "https://raw.githubusercontent.com/example/sample/catalog/catalog.json"
            self.assertEqual(sources.inspect(url).fingerprint, fingerprint)
            bundle.assert_called_once_with("https://codeload.github.com/example/sample/zip/refs/heads/catalog",
                                           CATALOG_ARCHIVE_LIMIT)
            source = sources.inspect(url, fingerprint)
            self.assertEqual(sources.snapshot(source, force=True)[0]["name"], "Sample")
            raw.assert_not_called()

            # A complete archive with a bad signature must not replace a verified snapshot.
            bundle.return_value = archive({**files, "catalog.json": b"{}"})
            cached, error = sources.snapshot(source, force=True)
            self.assertEqual(cached["name"], "Sample")
            self.assertTrue(error)
            raw.assert_not_called()

            # Large branches or missing members can still serve the individual metadata.
            bundle.return_value = archive({"catalog.json": files["catalog.json"]})
            self.assertIsNone(sources.snapshot(source, force=True)[1])
            self.assertEqual([call.args[0] for call in raw.call_args_list], [url, url + ".sig"])

            # Authentication still applies when a dedicated branch is first added.
            bundle.return_value = archive(files)
            other_url = url.replace("example/", "another/")
            with self.assertRaises(HubError) as mismatch:
                sources.inspect(other_url, "0" * 64)
            self.assertEqual(mismatch.exception.code, "SOURCE_KEY_CHANGED")
