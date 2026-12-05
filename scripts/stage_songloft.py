"""Stage the pinned Songloft ARM64 service and Hub's adapted MIoT plugin."""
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
import zipfile

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "upstreams.lock.json"


def engine_patches(spec: dict) -> list[Path]:
    return [ROOT / name for name in (spec["patch"], *spec.get("additionalPatches", []))]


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
    for patch in engine_patches(spec):
        subprocess.run(["git", "-c", "core.autocrlf=false", "apply", str(patch)], cwd=src, check=True)
    flags = (f"-s -w -buildid= -X songloft/internal/version.Version={spec['version'].lstrip('v')} "
             f"-X songloft/internal/version.GitCommit={spec['commit']} -X songloft/internal/version.BuildType=hub-lite")
    subprocess.run([go, "build", "-trimpath", "-buildvcs=false", "-tags", "lite", "-ldflags=" + flags,
                    "-o", str(dest.resolve()), "."], cwd=src, env=env, check=True)


def _adapt_miot(spec: dict, original: Path, dest: Path):
    _verify(original, spec["sha256"])
    with zipfile.ZipFile(original) as source:
        members = {name: source.read(name) for name in source.namelist()}
    manifest = json.loads(members["plugin.json"])
    script = members[manifest["main"]].decode("utf-8")
    patch = (ROOT / spec["patch"]).read_text(encoding="utf-8")
    # Pinned upstream minifier names: i = previous, e = current, n = song, s = elapsed.
    # Add one branch to observeTailLoop; the remaining upstream algorithm is unchanged.
    prefix = '"use strict";(()=>{'
    anchor = "let s=(t-i.sampledAt)/1e3;if(s<=0||s>(wa+xa)/1e3||i.position-e.position<li"
    if not script.startswith(prefix) or script.count(anchor) != 1:
        raise ValueError("Pinned MIoT observeTailLoop source does not match")
    branch = "if(hubShortTrackWrapped(i,e,(n.duration-this.streamSeekOffsetSec)/this.playbackSpeed,s))return true;"
    script = prefix + "\n" + patch + "\n" + script[len(prefix):].replace(
        anchor, anchor.replace(";if(s<=0", ";" + branch + "if(s<=0"))
    members[manifest["main"]] = script.encode("utf-8")
    manifest["version"] = spec["hubVersion"]
    manifest["entryHash"] = hashlib.sha256(members[manifest["main"]]).hexdigest()
    # Songloft hashes sorted (path, content SHA-256) lines, excluding its own manifest.
    digest = hashlib.sha256()
    for name, content in sorted(members.items()):
        if name != "plugin.json" and not name.endswith("/"):
            digest.update(f"{name}\n{hashlib.sha256(content).hexdigest()}\n".encode("utf-8"))
    manifest["zipHash"] = digest.hexdigest()
    members["plugin.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_STORED) as archive:
        for name, content in sorted(members.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (0o40755 if name.endswith("/") else 0o100644) << 16
            archive.writestr(info, content)


def stage_songloft(runtime: Path, asset_dir: Path | None = None):
    assets = json.loads(LOCK.read_text(encoding="utf-8"))["releaseAssets"]
    engine, plugin = assets["songloft"], assets["songloftMiot"]
    binary = runtime / "bin/songloft"
    binary.parent.mkdir(parents=True, exist_ok=True)
    package = runtime / "miot.jsplugin.zip"
    if asset_dir is None:
        with tempfile.TemporaryDirectory(prefix="hub-songloft-") as scratch:
            _build_engine(engine, binary, Path(scratch))
            original = Path(scratch) / "upstream-miot.zip"
            _download(plugin["distribution"], plugin["sha256"], original)
            _adapt_miot(plugin, original, package)
    else:
        shutil.copyfile(asset_dir / "songloft-hub-arm64", binary)
        _adapt_miot(plugin, asset_dir / "miot.jsplugin.zip", package)
    _verify(binary, engine["sha256"])
    _verify(package, plugin["hubSha256"])
    binary.chmod(0o755)
    licenses = runtime / "licenses"
    shutil.copytree(ROOT / "adapters/songloft/licenses", licenses, dirs_exist_ok=True)
    rebuild = licenses / "rebuild"
    rebuild.mkdir(parents=True, exist_ok=True)
    for source in (LOCK, *engine_patches(engine), ROOT / plugin["patch"], Path(__file__)):
        shutil.copyfile(source, rebuild / source.name)
