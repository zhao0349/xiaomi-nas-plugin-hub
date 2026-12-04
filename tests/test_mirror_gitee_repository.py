"""Check the public mirror's independent history and publication boundary with local Git repos."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hub.signing import SignatureError, ensure_signing_key, sign_detached
from scripts import mirror_gitee_repository as mirror


class RepositoryMirrorTest(unittest.TestCase):
    def test_only_publish_ready_signed_catalog_without_importing_source_history(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            source = base / "source.git"
            target = base / "target.git"
            work = base / "mirror"
            for repo in (source, target, work):
                repo.mkdir()
                mirror.git(repo, "init", "-q", "-b", "main", *([] if repo == source else ["--bare"]))
            mirror.git(source, "config", "core.autocrlf", "false")
            mirror.git(source, "config", "user.name", "Fixture")
            mirror.git(source, "config", "user.email", "test@example.test")
            readme = "# Hub\n\n[Install](docs/INSTALL.md) and [License](LICENSE)\n"
            (source / "README.md").write_text(readme, encoding="utf-8")
            (source / "LICENSE").write_bytes(b"License\n")
            (source / "source.py").write_bytes(b"pass\n")
            mirror.git(source, "add", ".")
            mirror.git(source, "commit", "-qm", "Project sources")
            mirror.git(source, "switch", "--quiet", "--orphan", "catalog")
            private, public = base / "test.key", base / "test.pub"
            ensure_signing_key(private, public, create=True)
            icon = source / "icons" / "demo.png"
            icon.parent.mkdir()
            icon.write_bytes(b"icon")
            asset = "demo-1.0.0.mihub"
            entry = dict(id="demo", version="1.0.0", icon="icons/demo.png", sha256="1" * 64,
                         iconSha256=hashlib.sha256(icon.read_bytes()).hexdigest(),
                         bundle="bundles/demo.zip", signature="bundles/demo.sig",
                         releaseTag="plugin-demo-v1.0.0", assetName=asset, assetSize=100)
            index = source / "catalog.json"
            index.write_text(json.dumps({"schemaVersion": 1, "packages": [entry]}), encoding="utf-8")
            sign_detached(index, private, source / "catalog.json.sig")
            mirror.git(source, "add", ".")
            mirror.git(source, "commit", "-qm", "Signed catalog")

            with (patch.object(mirror, "GITHUB", str(source.with_suffix(""))),
                  patch.object(mirror, "GITEE", str(target.with_suffix(""))),
                  patch.object(mirror, "PUBLIC_KEY", public),
                  patch.dict("os.environ", GITEE_TOKEN="fixture"),
                  patch.object(mirror, "verified_gitee_assets", return_value={}) as inventory):
                mirror.sync(work, "main", check=False)
                self.assertEqual(mirror.git(target, "ls-tree", "--name-only", "main").splitlines(), [b"LICENSE", b"README.md"])
                self.assertEqual(mirror.git(target, "rev-list", "--count", "main").strip(), b"1")
                result = mirror.git(target, "show", "main:README.md").decode()
                self.assertIn(f"[Install]({mirror.GITHUB}/blob/main/docs/INSTALL.md)", result)
                self.assertIn("[License](LICENSE)", result)
                self.assertIn(f"]({mirror.GITEE}/releases)", result)

                with self.assertRaisesRegex(ValueError, "verified release attachment"):
                    mirror.sync(work, "catalog", check=False)
                self.assertEqual(mirror.git(target, "branch", "--list", "catalog"), b"")
                inventory.return_value = {asset: 100}
                mirror.sync(work, "catalog", check=False)
                first = mirror.git(target, "rev-parse", "catalog")
                self.assertEqual(mirror.git(target, "rev-parse", "catalog^{tree}"), mirror.git(source, "rev-parse", "catalog^{tree}"))
                mirror.sync(work, "catalog", check=False)
                self.assertEqual(first, mirror.git(target, "rev-parse", "catalog"))
                (source / "catalog.json.sig").write_bytes(b"invalid signature")
                mirror.git(source, "commit", "-qam", "Broken upstream signature")
                with self.assertRaises(SignatureError):
                    mirror.sync(work, "catalog", check=False)
                self.assertEqual(first, mirror.git(target, "rev-parse", "catalog"))


if __name__ == "__main__":
    unittest.main()
