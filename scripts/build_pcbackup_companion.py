#!/usr/bin/env python3
"""Build and sign the Windows x64 PyInstaller --onedir portable companion ZIP and release manifest."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from importlib.metadata import distribution
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from companion.pcbackup import PROTOCOL_VERSION, __version__ as DEFAULT_COMPANION_VERSION
from companion.pcbackup.paths import atomic_write_bytes
from hub.signing import (
    ensure_signing_key,
    pack_deterministic_zip,
    sha256_digest,
    sign_detached,
)


def _atomic_write_json(target: Path, payload: Any, mode: int = 0o644) -> None:
    content = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(target, content, mode=mode)


def _generate_windows_ico(ico_path: Path) -> Path:
    from companion.pcbackup.tray import create_companion_icon_image

    ico_path.parent.mkdir(parents=True, exist_ok=True)
    base_img = create_companion_icon_image("connected", 256)
    base_img.save(
        ico_path,
        format="ICO",
        sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    return ico_path


def _copy_runtime_licenses(onedir: Path) -> None:
    """Use notices from the exact Windows Python and wheels frozen into the EXEs."""
    licenses = onedir / "licenses"
    shutil.copytree(REPO_ROOT / "companion" / "pcbackup" / "licenses", licenses)
    shutil.copyfile(Path(sys.base_prefix) / "LICENSE.txt", licenses / "Python-Windows.txt")
    for package, filenames in (
        ("Pillow", ("LICENSE",)),
        ("six", ("LICENSE",)),
        ("pystray", ("COPYING", "COPYING.LGPL")),
        ("PyInstaller", ("COPYING.txt",)),
    ):
        dist = distribution(package)
        dest = licenses / package
        dest.mkdir()
        for name in filenames:
            source = next((entry for entry in dist.files or () if entry.name == name), None)
            if source is None:
                raise RuntimeError(f"{package} {dist.version} is missing {name}")
            shutil.copyfile(dist.locate_file(source), dest / name)
    pystray = distribution("pystray")
    shutil.copytree(
        pystray.locate_file("pystray"), licenses / "pystray" / "source" / "pystray",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )


def run_pyinstaller_onedir_build(
    *,
    work_dir: Path,
    dist_dir: Path,
) -> Path:
    if os.name != "nt":
        raise RuntimeError(
            "Building genuine Windows .exe PyInstaller binaries requires Windows (run on Windows x64 or windows-latest CI)."
        )
    spec_file = REPO_ROOT / "companion" / "pcbackup" / "pyinstaller.spec"
    if not spec_file.is_file():
        raise RuntimeError(f"Missing PyInstaller spec file: {spec_file}")

    ico_path = work_dir / "xiaomi-pcbackup.ico"
    _generate_windows_ico(ico_path)

    env = dict(os.environ)
    env["PCBACKUP_ICON_PATH"] = str(ico_path)
    pyi_build = work_dir / "pyi-build"
    dist_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--workpath",
        str(pyi_build),
        "--distpath",
        str(dist_dir),
        str(spec_file),
    ]
    proc = subprocess.run(cmd, cwd=str(REPO_ROOT), env=env, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"PyInstaller build failed with exit code {proc.returncode}")

    onedir_path = dist_dir / "xiaomi-pcbackup-companion"
    gui_exe = onedir_path / "xiaomi-pcbackup-companion.exe"
    cli_exe = onedir_path / "xiaomi-pcbackup-cli.exe"
    if not gui_exe.is_file() or not cli_exe.is_file():
        raise RuntimeError(
            f"PyInstaller output missing expected executables in {onedir_path}"
        )
    _copy_runtime_licenses(onedir_path)
    return onedir_path


def package_and_sign_companion_dir(
    *,
    onedir_path: Path,
    output_dir: Path,
    signing_key: Path,
    create_key: bool = False,
    version: str = DEFAULT_COMPANION_VERSION,
    arch: str = "win-x64",
    download_url: str | None = None,
    signing_mode: str = "release-key",
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Package `xiaomi-pcbackup-companion/` folder into a deterministic ZIP and sign release metadata."""
    if not onedir_path.is_dir():
        raise RuntimeError(f"Companion directory does not exist: {onedir_path}")
    folder_name = "xiaomi-pcbackup-companion"
    if not (onedir_path / "xiaomi-pcbackup-companion.exe").is_file():
        raise RuntimeError(f"Missing GUI executable in {onedir_path}")
    if not (onedir_path / "xiaomi-pcbackup-cli.exe").is_file():
        raise RuntimeError(f"Missing CLI executable in {onedir_path}")

    output_dir.mkdir(parents=True, exist_ok=True)
    zip_filename = f"xiaomi-pcbackup-companion-{version}-{arch}.zip"
    zip_path = output_dir / zip_filename

    with tempfile.TemporaryDirectory(prefix="pcbackup-zip-stage-") as stage_tmp:
        stage_root = Path(stage_tmp)
        target_folder = stage_root / folder_name
        shutil.copytree(
            onedir_path,
            target_folder,
            symlinks=False,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        for name in ("LICENSE", "COPYING.md"):
            shutil.copyfile(REPO_ROOT / name, target_folder / name)
        pack_deterministic_zip(stage_root, zip_path)

    return sign_companion_zip(
        zip_path, signing_key=signing_key, create_key=create_key, version=version, arch=arch,
        download_url=download_url, signing_mode=signing_mode, generated_at=generated_at,
    )


def sign_companion_zip(
    zip_path: Path, *, signing_key: Path, create_key: bool = False,
    version: str = DEFAULT_COMPANION_VERSION, arch: str = "win-x64",
    download_url: str | None = None, signing_mode: str = "release-key",
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Sign the exact ZIP produced and smoke-tested on Windows."""
    output_dir = zip_path.parent
    zip_filename = f"xiaomi-pcbackup-companion-{version}-{arch}.zip"
    if zip_path.name != zip_filename:
        raise ValueError(f"Expected companion ZIP named {zip_filename}")
    pub_pem = output_dir / "companion-public.pem"
    pub_fp = ensure_signing_key(signing_key, pub_pem, create=create_key)
    atomic_write_bytes(output_dir / "companion-public.sha256", f"{pub_fp}\n".encode("utf-8"), mode=0o644)

    zip_sig_path = output_dir / f"{zip_filename}.sig"
    zip_sha256 = sha256_digest(zip_path)
    zip_size = zip_path.stat().st_size
    sign_detached(zip_path, signing_key, zip_sig_path)

    norm_url = (download_url or "").strip() or None
    if norm_url is not None and not norm_url.startswith("https://"):
        raise RuntimeError("--download-url must use https://")

    release_doc: dict[str, Any] = {
        "schemaVersion": 1,
        "product": "xiaomi-pcbackup-companion",
        "version": version,
        "protocolVersion": PROTOCOL_VERSION,
        "arch": arch,
        "packaging": "pyinstaller-onedir-zip",
        "authenticodeSigned": False,
        "signatureType": "project-p256-detached",
        "signingMode": signing_mode,
        "generatedAt": generated_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "downloadUrl": norm_url,
        "publicKeySha256": pub_fp,
        "artifact": {
            "filename": zip_filename,
            "sha256": zip_sha256,
            "size": zip_size,
            "zipSignature": f"{zip_filename}.sig",
            "guiExecutable": "xiaomi-pcbackup-companion/xiaomi-pcbackup-companion.exe",
            "cliExecutable": "xiaomi-pcbackup-companion/xiaomi-pcbackup-cli.exe",
        },
    }
    manifest_path = output_dir / "companion-release.json"
    manifest_sig_path = output_dir / "companion-release.json.sig"
    _atomic_write_json(manifest_path, release_doc)
    sign_detached(manifest_path, signing_key, manifest_sig_path)

    sum_files = [
        zip_filename,
        f"{zip_filename}.sig",
        "companion-release.json",
        "companion-release.json.sig",
        "companion-public.pem",
    ]
    sums_lines = [f"{sha256_digest(output_dir / fname)}  {fname}" for fname in sum_files]
    atomic_write_bytes(output_dir / "SHA256SUMS.txt", ("\n".join(sums_lines) + "\n").encode("utf-8"), mode=0o644)
    return release_doc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--signing-key", type=Path, required=True, help="ECDSA P-256 private PEM key")
    parser.add_argument("--create-key", action="store_true", help="Create ephemeral P-256 key if missing")
    parser.add_argument("--output", type=Path, required=True, help="Release artifact output directory")
    parser.add_argument("--version", default=DEFAULT_COMPANION_VERSION)
    parser.add_argument("--arch", default="win-x64")
    parser.add_argument("--download-url", default=None)
    parser.add_argument("--signing-mode", default="release-key", choices=("release-key", "ci-ephemeral-test-key"))
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory(prefix="pcbackup-pyinstaller-") as tmp:
        work_root = Path(tmp)
        onedir_path = run_pyinstaller_onedir_build(
            work_dir=work_root / "work",
            dist_dir=work_root / "dist",
        )
        doc = package_and_sign_companion_dir(
            onedir_path=onedir_path,
            output_dir=args.output,
            signing_key=args.signing_key,
            create_key=args.create_key,
            version=args.version,
            arch=args.arch,
            download_url=args.download_url,
            signing_mode=args.signing_mode,
        )
    print(json.dumps(doc, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
