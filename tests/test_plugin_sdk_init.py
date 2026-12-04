"""An author can initialize and package either starter with the standalone SDK."""
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

from scripts.build_plugin_sdk import build


class PluginSdkInitTests(unittest.TestCase):
    def test_standalone_templates_build_and_protect_existing_sources(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            sdk = root / "xmhub-plugin.pyz"
            build(sdk)
            for template in ("static", "wsgi"):
                with self.subTest(template=template):
                    project = root / template
                    project.mkdir()
                    cli = [sys.executable, "-X", "utf8", str(sdk)]
                    init = [*cli, "init", ".", "--template", template, "--id", "formats",
                            "--plugin-id", "59014", "--port", "19884", "--author", "Example",
                            "--source", "https://github.com/example/formats"]
                    subprocess.run(init, cwd=project, check=True, capture_output=True)
                    self.assertIn("/.xmhub-dev/", (project / ".gitignore").read_text(encoding="utf-8"))
                    self.assertIn("https://github.com/example/formats", (project / "README.md").read_text(encoding="utf-8"))
                    subprocess.run([*cli, "pack", ".", "--unsigned", "--out", "out"],
                                   cwd=project, check=True, capture_output=True)
                    with zipfile.ZipFile(project / "out/formats-0.1.0.mihub") as asset:
                        with zipfile.ZipFile(io.BytesIO(asset.read("package.zip"))) as bundle:
                            self.assertEqual(json.loads(bundle.read("manifest.json"))["id"], "formats")
                            self.assertIn("ui/app.js", bundle.namelist())
                            self.assertEqual("runtime/backend/app.py" in bundle.namelist(), template == "wsgi")

                    source = project / "ui/app.js"
                    source.write_text("// author edit", encoding="utf-8")
                    retry = subprocess.run(init, cwd=project, capture_output=True)
                    self.assertNotEqual(retry.returncode, 0)
                    self.assertEqual(source.read_text(encoding="utf-8"), "// author edit")
