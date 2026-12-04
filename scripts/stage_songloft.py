"""Stage the pinned Songloft ARM64 service and unmodified MIoT plugin into a bundle."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "upstreams.lock.json"
PATCH = ROOT / "adapters/songloft/patches/lan-media-only.patch"


def _verify(path: Path, expected: str):
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != expected:
        raise RuntimeError(f"SHA-256 mismatch for {path.name}: expected {expected}, got {digest}")


def _download(url: str, digest: str, destination: Path):
    request = urllib.request.Request(url, headers={"User-Agent": "Xiaomi-NAS-Plugin-Hub/catalog-builder"})
    with urllib.request.urlopen(request, timeout=180) as response, destination.open("wb") as out:
        shutil.copyfileobj(response, out)
    _verify(destination, digest)


def _extract(archive: Path, destination: Path, *, engine=False):
    # GitHub wraps a source snapshot in one directory. Only the Go source,
    # embedded data and module manifests go into the engine's build directory.
    with tarfile.open(archive, "r:gz") as tar:
        for entry in tar:
            if not entry.isfile():
                continue
            relative = Path(*entry.name.split("/")[1:])
            if engine and relative.parts[0] not in {"internal", "pkg", "go.mod", "go.sum", "main.go", "web_embed_lite.go"}:
                continue
            target = destination / relative
            if not target.resolve().is_relative_to(destination.resolve()):
                raise ValueError(f"Unsafe archive path: {entry.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(entry) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)


def _build_engine(spec: dict, dest: Path, work: Path):
    go = shutil.which("go")
    if not go:
        raise RuntimeError(f"Building Songloft requires {spec['goToolchain']}")
    env = dict(os.environ, GOOS="linux", GOARCH="arm64", GOARM64="v8.0", CGO_ENABLED="0",
               GOENV="off", GOWORK="off", GOFLAGS="", GOEXPERIMENT="", GOTOOLCHAIN="local")
    version = subprocess.check_output([go, "version"], env=env, text=True)
    if spec["goToolchain"] not in version.split():
        raise RuntimeError(f"Building Songloft requires {spec['goToolchain']}; found {version.strip()}")
    src = work / "src"
    for component, dir_path in ((spec, src), (spec["tagModule"], src / "pkg/tag")):
        archive = work / "source.tgz"
        _download(component["archive"], component["archiveSha256"], archive)
        _extract(archive, dir_path, engine=component is spec)
    subprocess.run(["git", "-c", "core.autocrlf=false", "apply", str(PATCH)], cwd=src, check=True)
    flags = (f"-s -w -buildid= -X songloft/internal/version.Version={spec['version'].lstrip('v')} "
             f"-X songloft/internal/version.GitCommit={spec['commit']} -X songloft/internal/version.BuildType=hub-lite")
    subprocess.run([go, "build", "-trimpath", "-buildvcs=false", "-tags", "lite", "-ldflags=" + flags,
                    "-o", str(dest.resolve()), "."], cwd=src, env=env, check=True)


def stage_songloft(runtime: Path, asset_dir: Path | None = None):
    assets = json.loads(LOCK.read_text(encoding="utf-8"))["releaseAssets"]
    engine, plugin = assets["songloft"], assets["songloftMiot"]
    binary = runtime / "bin/songloft"
    binary.parent.mkdir(parents=True, exist_ok=True)
    package = runtime / "miot.jsplugin.zip"
    if asset_dir is None:
        with tempfile.TemporaryDirectory(prefix="hub-songloft-") as scratch:
            _build_engine(engine, binary, Path(scratch))
        _download(plugin["distribution"], plugin["sha256"], package)
    else:
        shutil.copyfile(asset_dir / "songloft-hub-arm64", binary)
        shutil.copyfile(asset_dir / "miot.jsplugin.zip", package)
        _verify(package, plugin["sha256"])
    _verify(binary, engine["sha256"])
    binary.chmod(0o755)
    licenses = runtime / "licenses"
    shutil.copytree(ROOT / "adapters/songloft/licenses", licenses, dirs_exist_ok=True)
    rebuild = licenses / "rebuild"
    rebuild.mkdir(parents=True, exist_ok=True)
    for source in (LOCK, PATCH, Path(__file__)):
        shutil.copyfile(source, rebuild / source.name)
