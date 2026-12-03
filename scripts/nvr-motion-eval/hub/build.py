"""Build the desktop replay bridge from the same patched Go sources as the plugin."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def build(args):
    spec = json.loads((ROOT / "adapters/nvr/spec.json").read_text(encoding="utf-8"))["mibeeNvrBinary"]
    profile = spec["sourceBuild"]
    commit = profile["commit"]
    patch = ROOT / profile["patch"]
    destination = args.out.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="nvr-motion-replay-") as tmp:
        work = Path(tmp)
        upstream = args.source_dir
        if upstream is None:
            upstream = work / "upstream.git"
            subprocess.run(["git", "init", "--bare", "--quiet", str(upstream)], check=True)
            subprocess.run(["git", "-C", str(upstream), "fetch", "--quiet", "--depth=1",
                            profile["repository"], commit], check=True)
        pixgate = work / "internal" / "pixgate"
        pixgate.mkdir(parents=True)
        path = "internal/pixgate/cv.go"
        (work / path).write_bytes(subprocess.check_output(["git", "-C", str(upstream), "show", f"{commit}:{path}"]))
        subprocess.run(["git", "-c", "core.autocrlf=false", "apply", "--include=internal/pixgate/*.go",
                        str(patch)], cwd=work, check=True)
        shutil.copyfile(HERE / "main.go", work / "main.go")
        (work / "go.mod").write_text("module motion-replay\n\ngo 1.22\n", encoding="ascii")
        source = {"upstream_commit": commit, "engine_version": spec["version"],
                  "hub_patch_sha256": hashlib.sha256(patch.read_bytes()).hexdigest()}
        (work / "source.json").write_text(json.dumps(source), encoding="ascii")
        mode = "frame-pair" if args.pair_only else "adaptive"
        env = dict(os.environ, CGO_ENABLED="0", GOPROXY="off", GOTOOLCHAIN="local", GOWORK="off")
        subprocess.run([args.go, "build", "-trimpath", "-buildvcs=false", "-ldflags", f"-X main.mode={mode}",
                        "-o", str(destination), "."], cwd=work, env=env, check=True)
    print(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="output executable (use .exe on Windows)")
    parser.add_argument("--source-dir", type=Path, help="local MiBeeNvr Git checkout for an offline build")
    parser.add_argument("--go", default="go", help="Go executable")
    parser.add_argument("--pair-only", action="store_true", help="build a baseline using the adjacent-frame decision alone")
    build(parser.parse_args())
