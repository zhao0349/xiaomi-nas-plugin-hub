#!/usr/bin/env python3
"""Reproduce the pinned, minimally patched MiBee engine used by the NVR adapter.

This builds the managed API/recorder process. The adapter ships its own frontend;
the upstream web application is intentionally not compiled into this executable.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile


REPO_ROOT = Path(__file__).resolve().parents[1]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _run(args: list[str], *, cwd: Path | None = None, env: dict | None = None) -> None:
    subprocess.run(args, cwd=cwd, env=env, check=True)


def build_engine(
    spec: dict,
    destination: Path,
    *,
    source_dir: Path | None = None,
    go_binary: str | None = None,
    arch: str = "arm64",
    run_tests: bool = False,
) -> Path:
    """Build from a pristine pinned commit, or reuse a hash-verified build cache.

    source_dir is only a source-object cache: local edits are never copied. The
    official commit is exported with git archive and the pinned patch is applied.
    """
    profile = spec["sourceBuild"]
    patch = REPO_ROOT / profile["patch"]
    if _sha256(patch) != profile["patchSha256"]:
        raise RuntimeError("MiBee NVR source patch SHA-256 mismatch")
    if arch not in {"arm64", "amd64"}:
        raise ValueError("Only Linux arm64 and amd64 builds are supported")
    expected = spec["sha256"] if arch == "arm64" else None
    cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "xiaomi-nas-plugin-hub" / "mibee"
    cached = cache / f"{expected}.bin" if expected else None
    destination = destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    if cached is not None and cached.is_file() and _sha256(cached) == expected and not run_tests:
        shutil.copy2(cached, destination)
        destination.chmod(0o755)
        return destination

    go = go_binary or os.environ.get("NVR_GO_BINARY", "go")
    version = subprocess.check_output([go, "version"], text=True).split()
    if len(version) < 3 or version[2] != profile["goVersion"]:
        raise RuntimeError(f"MiBee NVR requires {profile['goVersion']}; select it with NVR_GO_BINARY or --go")

    with tempfile.TemporaryDirectory(prefix="hub-mibee-source-") as temporary:
        work = Path(temporary)
        source = work / "source"
        commit = profile["commit"]
        repository = source_dir.resolve() if source_dir is not None else work / "upstream.git"
        if source_dir is None:
            _run(["git", "init", "--quiet", "--bare", str(repository)])
            _run(["git", "fetch", "--quiet", "--depth=1", profile["repository"], commit], cwd=repository)
        # Both git archive and git apply honor core.autocrlf. Keep embedded
        # SVGs and patched Go source byte-identical across build hosts.
        git_lf = ["git", "-c", "core.autocrlf=false", "-c", "core.eol=lf"]
        archive = work / "source.tar"
        with archive.open("wb") as target:
            subprocess.run([*git_lf, "-C", str(repository), "archive", "--format=tar", commit],
                           stdout=target, check=True)
        with tarfile.open(archive) as contents:
            contents.extractall(source, filter="data")
        apply = [*git_lf, "apply"]
        _run([*apply, "--check", str(patch)], cwd=source)
        _run([*apply, str(patch)], cwd=source)
        env = dict(os.environ, CGO_ENABLED="0", GOOS="linux", GOARCH=arch, GOARM64="v8.0", GOAMD64="v1",
                   GOFLAGS="", GOEXPERIMENT="", GOTOOLCHAIN="local")
        _run([go, "mod", "download"], cwd=source, env=env)
        _run([go, "mod", "verify"], cwd=source, env=env)
        if run_tests:
            test_env = dict(env)
            # Tests run on the build host, never on the NAS or an emulator.
            test_env.pop("GOOS")
            test_env.pop("GOARCH")
            _run([
                go,
                "test",
                "./cmd/mibee-nvr",
                "./internal/storage",
                "./internal/recorder",
                "./internal/muxer",
                "./internal/cleanup",
                "./internal/vod",
                "./internal/api",
                "./internal/hls",
                "./internal/metrics",
                "-run",
                "|".join([
                    "TestHubSQL",
                    "TestHubArchive",
                    "TestHubGrid",
                    "TestHubVideoDuration",
                    "TestDeepOrphanCleanup_NestedTree",
                    "TestGuardedResponseWriter",
                    "TestServeMuxer",
                    "TestHandle_RetiredMuxer",
                    "TestStashRetiredMuxer",
                    "TestStopStream_ClosesRetiredMuxers",
                    "TestNewMetrics_RegistersRecentCollectors",
                    "TestIsSyncSample",
                    "TestSyncSampleTable",
                    "TestNoStssWhenAllSync",
                    "TestBatchGetRecordingAIStatusIDSetOverVariableLimit",
                    "TestRunReconnectLoop",
                    "TestNextBackoffFloor",
                    "TestHTTPStatusErrorRetryAfter",
                    "TestProbeOracle_GOPPrediction",
                ]),
                "-count=1",
            ], cwd=source, env=test_env)
        result = work / "mibee-nvr"
        _run([go, "build", "-trimpath", "-buildvcs=false", "-ldflags",
              f"-s -w -X main.appVersion={spec['version']}", "-o", str(result), "./cmd/mibee-nvr/"],
             cwd=source, env=env)
        actual = _sha256(result)
        if expected is not None and actual != expected:
            raise RuntimeError(f"mibee-nvr binary SHA-256 mismatch: expected {expected}, got {actual}")
        shutil.copy2(result, destination)
        destination.chmod(0o755)
        if cached is not None:
            cache.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=cache, prefix="building-", delete=False) as target:
                cache_temp = Path(target.name)
            try:
                shutil.copy2(result, cache_temp)
                cache_temp.replace(cached)
            finally:
                cache_temp.unlink(missing_ok=True)
    return destination


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--source-dir", type=Path, help="Reuse a local checkout's pinned Git objects; ignore its local edits")
    parser.add_argument("--go", help="Path to the exact official Go toolchain")
    parser.add_argument("--arch", choices=("arm64", "amd64"), default="arm64")
    parser.add_argument("--test", action="store_true", help="Run archive regression tests on the build host")
    args = parser.parse_args()
    spec = json.loads((REPO_ROOT / "adapters/nvr/spec.json").read_text(encoding="utf-8"))["mibeeNvrBinary"]
    output = build_engine(spec, args.output, source_dir=args.source_dir, go_binary=args.go,
                          arch=args.arch, run_tests=args.test)
    print(json.dumps({"path": str(output), "sha256": _sha256(output), "architecture": args.arch,
                      "version": spec["version"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
