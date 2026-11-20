"""CI gate verifying Node toolchain (.nvmrc), TypeScript typecheck, unit tests, and production bundle freshness."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_node_env() -> dict[str, str]:
    env = dict(os.environ)
    nvmrc = (REPO_ROOT / ".nvmrc").read_text(encoding="utf-8").strip()
    toolcache = Path("/opt/hostedtoolcache/node")
    if toolcache.is_dir():
        candidates = sorted(toolcache.glob(f"{nvmrc}.*"), reverse=True)
        for cand in candidates:
            bin_dir = cand / "x64" / "bin"
            if (bin_dir / "node").is_file():
                env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
                break
    return env


class FrontendBuildGateTest(unittest.TestCase):
    def test_frontend_typecheck_unit_tests_and_bundle_freshness(self) -> None:
        nvmrc_path = REPO_ROOT / ".nvmrc"
        self.assertTrue(nvmrc_path.is_file(), ".nvmrc must exist at repository root")
        self.assertEqual(nvmrc_path.read_text(encoding="utf-8").strip(), "22")

        npm_bin = shutil.which("npm", path=_build_node_env().get("PATH"))
        self.assertIsNotNone(npm_bin, "npm must be available in CI/test environment")

        env = _build_node_env()
        install_env = {k: v for k, v in env.items() if k != "NODE_ENV"}
        build_env = {**env, "NODE_ENV": "production"}
        if not (REPO_ROOT / "node_modules").is_dir():
            subprocess.run(
                [npm_bin, "ci", "--no-audit", "--no-fund"],
                cwd=REPO_ROOT,
                env=install_env,
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )

        tracked_bundles = [
            REPO_ROOT / "hub" / "web" / "assets" / "hub-store.js",
            REPO_ROOT / "hub" / "web" / "styles.css",
            REPO_ROOT / "hub" / "web" / "theme-init.js",
            REPO_ROOT / "adapters" / "devicemanager" / "ui" / "assets" / "devicemanager.js",
            REPO_ROOT / "adapters" / "devicemanager" / "ui" / "styles.css",
            REPO_ROOT / "adapters" / "devicemanager" / "ui" / "theme-init.js",
        ]
        for path in tracked_bundles:
            self.assertTrue(path.is_file(), f"Required static closure file missing: {path}")

        hashes_before = {path: _sha256(path) for path in tracked_bundles}

        subprocess.run(
            [npm_bin, "run", "typecheck"],
            cwd=REPO_ROOT,
            env=build_env,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        subprocess.run(
            [npm_bin, "run", "test:unit"],
            cwd=REPO_ROOT,
            env=build_env,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        subprocess.run(
            [npm_bin, "run", "build"],
            cwd=REPO_ROOT,
            env=build_env,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        for path, digest_before in hashes_before.items():
            rel = path.relative_to(REPO_ROOT).as_posix()
            self.assertEqual(
                _sha256(path),
                digest_before,
                f"{rel} is out of sync with frontend/src; run 'npm run build'",
            )


if __name__ == "__main__":
    unittest.main()
