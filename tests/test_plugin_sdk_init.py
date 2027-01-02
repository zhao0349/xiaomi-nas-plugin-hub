"""An author can initialize and package either starter with the standalone SDK."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from plugin_sdk import cli as sdk_cli
from plugin_sdk import runtime as sdk_runtime
from scripts.build_plugin_sdk import build


class PluginSdkInitTests(unittest.TestCase):
    def test_standalone_cli_reports_version(self):
        expected = (Path(__file__).resolve().parents[1] / "plugin_sdk/VERSION").read_text(encoding="utf-8").strip()
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            sdk = root / "xmhub-plugin.pyz"
            build(sdk)
            cli = [sys.executable, "-X", "utf8", str(sdk)]
            for flag in ("--version", "-V", "version"):
                with self.subTest(flag=flag):
                    result = subprocess.run([*cli, flag], cwd=root, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, expected + "\n")
                    self.assertEqual(result.stderr, "")
            for args in (["--help"], ["init", "--help"], ["version", "--help"]):
                subprocess.run([*cli, *args], cwd=root, capture_output=True, check=True)
            invalid = subprocess.run([*cli, "invalid-command"], cwd=root, capture_output=True)
            self.assertEqual(invalid.returncode, 2)
            with patch.object(sdk_cli.resources, "files", return_value=root):
                self.assertEqual(sdk_cli.sdk_version(), "unknown")
                (root / "VERSION").write_text("\n", encoding="ascii")
                self.assertEqual(sdk_cli.sdk_version(), "unknown")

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
                    self.assertFalse((project / ".github/workflows/release.yml").exists())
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

            # Data schema fields are emitted only when declared and require minHubVersion >= 1.3.4
            ext = root / "dataver"
            ext.mkdir()
            cli = [sys.executable, "-X", "utf8", str(sdk)]
            subprocess.run(
                [*cli, "init", ".", "--template", "static", "--id", "dataver",
                 "--plugin-id", "59015", "--port", "19885", "--author", "Example",
                 "--source", "https://github.com/example/dataver"],
                cwd=ext, check=True, capture_output=True,
            )
            subprocess.run([*cli, "pack", ".", "--unsigned", "--out", "out-plain"], cwd=ext, check=True, capture_output=True)
            with zipfile.ZipFile(ext / "out-plain/dataver-0.1.0.mihub") as asset, zipfile.ZipFile(io.BytesIO(asset.read("package.zip"))) as bundle:
                plain_manifest = json.loads(bundle.read("manifest.json"))
                self.assertNotIn("dataVersion", plain_manifest)
                self.assertNotIn("minDataVersion", plain_manifest)

            meta = json.loads((ext / "plugin.json").read_text(encoding="utf-8"))
            meta["dataVersion"] = 2
            meta["minDataVersion"] = 1
            (ext / "plugin.json").write_text(json.dumps(meta), encoding="utf-8")
            bad = subprocess.run([*cli, "pack", ".", "--unsigned", "--out", "out-bad"], cwd=ext, capture_output=True)
            self.assertNotEqual(bad.returncode, 0)

            meta["minHubVersion"] = "1.3.4"
            (ext / "plugin.json").write_text(json.dumps(meta), encoding="utf-8")
            subprocess.run([*cli, "pack", ".", "--unsigned", "--out", "out-dv"], cwd=ext, check=True, capture_output=True)
            with zipfile.ZipFile(ext / "out-dv/dataver-0.1.0.mihub") as asset, zipfile.ZipFile(io.BytesIO(asset.read("package.zip"))) as bundle:
                dv_manifest = json.loads(bundle.read("manifest.json"))
                self.assertEqual((dv_manifest["dataVersion"], dv_manifest["minDataVersion"]), (2, 1))

    def test_runtime_logs_auth_rejection_and_wsgi_errors_to_stderr_without_hub_files(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            ui = root / "ui"
            ui.mkdir()
            (ui / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")

            def _exploding_backend(_environ, _start):
                raise RuntimeError("boom token=EXT_SECRET_TOKEN_99 at /nas/pool0/u10001/data/a.txt")

            app = sdk_runtime.plugin_application(
                "quicknote",
                "u10001",
                "GOOD_PROXY_TOKEN_XYZ",
                ui,
                _exploding_backend,
            )

            captured_stderr = io.StringIO()
            with patch.object(sys, "stderr", captured_stderr):
                # 1. Invalid proxy token -> 403 + redacted <4>[xmhub-quicknote]
                statuses: list[str] = []

                def _start_403(status_line, _headers):
                    statuses.append(status_line)

                body_403 = b"".join(
                    app(
                        {
                            "PATH_INFO": "/plugin/u10001/quicknote/api/notes",
                            "REQUEST_METHOD": "GET",
                            "QUERY_STRING": "token=LeakQ",
                            "HTTP_X_XIAOMI_AUTHENTICATED_USER": "u10001",
                            "HTTP_X_XIAOMI_PROXY_TOKEN": "BAD_TOKEN",
                        },
                        _start_403,
                    )
                )
                self.assertEqual(statuses[-1], "403 Forbidden")
                self.assertEqual(body_403, b"Forbidden")

                # 2. Backend exception -> clean JSON 500 + redacted <3>[xmhub-quicknote]
                body_500 = b"".join(
                    app(
                        {
                            "PATH_INFO": "/plugin/u10001/quicknote/api/notes",
                            "REQUEST_METHOD": "POST",
                            "HTTP_X_XIAOMI_AUTHENTICATED_USER": "u10001",
                            "HTTP_X_XIAOMI_PROXY_TOKEN": "GOOD_PROXY_TOKEN_XYZ",
                        },
                        _start_403,
                    )
                )
                self.assertEqual(statuses[-1], "500 Internal Server Error")
                self.assertEqual(json.loads(body_500.decode("utf-8"))["ok"], False)

            err_text = captured_stderr.getvalue()
            self.assertNotIn("EXT_SECRET_TOKEN_99", err_text)
            self.assertNotIn("GOOD_PROXY_TOKEN_XYZ", err_text)
            self.assertNotIn("LeakQ", err_text)
            self.assertIn("<4>[xmhub-quicknote] event=gateway_auth_rejected", err_text)
            self.assertIn("<3>[xmhub-quicknote] event=wsgi_unhandled_exception", err_text)
            self.assertNotIn("event=wsgi_error_response", err_text)
            self.assertFalse((root / "data/plugin/plugin-hub/logs").exists())
            # Pathological slash repetition must normalize cleanly in linear time
            self.assertEqual(len(sdk_runtime._sanitize_ext_text("/" * 10000)), 160)

    def test_handled_wsgi_failures_emit_bounded_status_and_author_event(self) -> None:
        # The author's own error is intentionally returned as a response, not raised.
        # The private values in URL, headers, reason phrase, and body must not be logged.
        def backend(environ, start):
            if environ["QUERY_STRING"] == "case=success":
                start("200 OK", [])
                return [b"ok"]
            if environ["QUERY_STRING"] == "case=client-error":
                start("404 Not Found", [])
                return [b"not found"]
            if environ["QUERY_STRING"] != "case=raw-error":
                print("<4>event=sync_failed stage=fetch code=UPSTREAM_TIMEOUT retryable=true",
                      file=sys.stderr, flush=True)
            start("503 SyntheticPrivateReason", [("X-Private", "SyntheticPrivateHeader")])
            return [b"SyntheticPrivateBody"]

        app = sdk_runtime.plugin_application("quicknote", "u10001", "GOOD_PROXY_TOKEN_XYZ", Path("."), backend)
        captured_stderr = io.StringIO()
        statuses = []
        bodies = []
        with patch.object(sys, "stderr", captured_stderr):
            for query in ("case=success", "case=client-error", "case=raw-error", "token=SyntheticPrivateQuery"):
                bodies.append(b"".join(app({
                    "PATH_INFO": "/plugin/u10001/quicknote/api/SyntheticPrivatePath",
                    "REQUEST_METHOD": "POST",
                    "QUERY_STRING": query,
                    "HTTP_X_XIAOMI_AUTHENTICATED_USER": "u10001",
                    "HTTP_X_XIAOMI_PROXY_TOKEN": "GOOD_PROXY_TOKEN_XYZ",
                }, lambda status, headers: statuses.append(status))))
        self.assertEqual(statuses, ["200 OK", "404 Not Found", "503 SyntheticPrivateReason", "503 SyntheticPrivateReason"])
        self.assertEqual(bodies, [b"ok", b"not found", b"SyntheticPrivateBody", b"SyntheticPrivateBody"])
        self.assertEqual(captured_stderr.getvalue().splitlines(), [
            "<3>[xmhub-quicknote] event=wsgi_error_response method=POST status=503",
            "<4>event=sync_failed stage=fetch code=UPSTREAM_TIMEOUT retryable=true",
            "<3>[xmhub-quicknote] event=wsgi_error_response method=POST status=503",
        ])

    def test_reusable_publish_extension_workflow_contract(self) -> None:
        from scripts.download_plugin_sdk import PUBLIC_KEY_SHA256

        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/publish-extension.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("workflow_call:", workflow)
        self.assertIn("sdk_version:", workflow)
        self.assertIn("PLUGIN_SOURCE_SIGNING_KEY:", workflow)
        self.assertIn("github.ref == 'refs/heads/main'", workflow)
        self.assertIn(PUBLIC_KEY_SHA256, workflow)
        self.assertIn("openssl dgst -sha256 -verify", workflow)
        self.assertIn("plugin_sdk/VERSION", workflow)
        self.assertIn("plugin_sdk/MIN_HUB_VERSION", workflow)
        self.assertNotIn("build_plugin_sdk.py", workflow)
        self.assertNotIn("ref:", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertIn("umask 077", workflow)
        self.assertIn("trap 'rm -rf -- \"$work\"' EXIT", workflow)
        self.assertIn("trap 'rm -f -- \"$key\"' EXIT", workflow)
        self.assertLess(workflow.index("openssl dgst"), workflow.index("secrets.PLUGIN_SOURCE_SIGNING_KEY"))
        self.assertIn('publish . --key "$key"', workflow)
        # Top-level permissions stay read-only; write is scoped to the publish job.
        top_part, jobs_part = workflow.split("\njobs:\n", 1)
        self.assertIn("contents: read", top_part)
        self.assertNotIn("contents: write", top_part)
        self.assertIn("contents: write", jobs_part)

    def test_standalone_cli_rejects_hub_reserved_resources(self) -> None:
        from hub.manifest import (
            HUB_RESERVED_PLUGIN_IDS,
            HUB_RESERVED_PORTS,
            HUB_SELF_APP_ID,
            RESERVED_FIRST_PARTY_PROJECTION_IDS,
            WEB_APP_ID_MAX,
            WEB_APP_ID_MIN,
        )

        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            sdk = root / "xmhub-plugin.pyz"
            build(sdk)
            cli = [sys.executable, "-X", "utf8", str(sdk)]

            reserved_cases = [
                *((pid, 59020, 19890, pid) for pid in sorted(HUB_RESERVED_PLUGIN_IDS)),
                ("devicemanager", 59020, 19890, "devicemanager"),
                ("nvr", 59020, 19890, "nvr"),
                *(("validext", 59020, port, str(port)) for port in sorted(HUB_RESERVED_PORTS)),
                ("validext", HUB_SELF_APP_ID, 19890, str(HUB_SELF_APP_ID)),
                *(("validext", pid_num, 19890, str(pid_num)) for pid_num in (
                    min(RESERVED_FIRST_PARTY_PROJECTION_IDS.values()),
                    max(RESERVED_FIRST_PARTY_PROJECTION_IDS.values()),
                )),
                ("validext", WEB_APP_ID_MIN, 19890, str(WEB_APP_ID_MIN)),
                ("validext", WEB_APP_ID_MAX, 19890, str(WEB_APP_ID_MAX)),
            ]

            for idx, (pid, numeric_id, port, expected_token) in enumerate(reserved_cases):
                with self.subTest(cmd="init", id=pid, plugin_id=numeric_id, port=port):
                    target = root / f"init-bad-{idx}"
                    res = subprocess.run(
                        [
                            *cli, "init", str(target), "--template", "static",
                            "--id", pid, "--plugin-id", str(numeric_id), "--port", str(port),
                            "--author", "Example", "--source", "https://github.com/example/ext",
                        ],
                        cwd=root,
                        capture_output=True,
                        text=True,
                    )
                    self.assertNotEqual(res.returncode, 0)
                    self.assertIn(expected_token, res.stderr)
                    self.assertFalse(target.exists())

            # Initialize a valid project and verify check, pack, and publish reject mutated reserved values.
            project = root / "valid-project"
            subprocess.run(
                [
                    *cli, "init", str(project), "--template", "static",
                    "--id", "goodext", "--plugin-id", "59021", "--port", "19891",
                    "--author", "Example", "--source", "https://github.com/example/goodext",
                ],
                cwd=root,
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(["git", "init", "--quiet"], cwd=project, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=project, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=project, check=True)
            subprocess.run(["git", "add", "."], cwd=project, check=True)
            subprocess.run(["git", "commit", "--quiet", "-m", "init"], cwd=project, check=True)
            head_sha = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=project, text=True
            ).strip()
            base_meta = json.loads((project / "plugin.json").read_text(encoding="utf-8"))
            dummy_key = root / "outside-signing.pem"

            mutations = [
                ({"id": "plugin-hub"}, "plugin-hub"),
                ({"id": "nvr"}, "nvr"),
                ({"port": 18119}, "18119"),
                ({"port": 18443}, "18443"),
                ({"pluginId": HUB_SELF_APP_ID}, str(HUB_SELF_APP_ID)),
                ({"pluginId": 11105}, "11105"),
                ({"pluginId": WEB_APP_ID_MIN}, str(WEB_APP_ID_MIN)),
            ]
            for patch_fields, expected_token in mutations:
                mutated = {**base_meta, **patch_fields}
                (project / "plugin.json").write_text(json.dumps(mutated), encoding="utf-8")
                with self.subTest(mutation=patch_fields):
                    check_res = subprocess.run([*cli, "check", "."], cwd=project, capture_output=True, text=True)
                    self.assertNotEqual(check_res.returncode, 0)
                    self.assertIn(expected_token, check_res.stderr)

                    pack_res = subprocess.run(
                        [*cli, "pack", ".", "--unsigned", "--out", "out"],
                        cwd=project,
                        capture_output=True,
                        text=True,
                    )
                    self.assertNotEqual(pack_res.returncode, 0)
                    self.assertIn(expected_token, pack_res.stderr)

                    pub_env = {**os.environ, "GITHUB_REPOSITORY": "example/goodext", "GITHUB_SHA": head_sha}
                    pub_res = subprocess.run(
                        [*cli, "publish", ".", "--key", str(dummy_key)],
                        cwd=project,
                        env=pub_env,
                        capture_output=True,
                        text=True,
                    )
                    self.assertNotEqual(pub_res.returncode, 0)
                    self.assertIn(expected_token, pub_res.stderr)
