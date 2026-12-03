"""Build the optional desktop ViBe library with a local C compiler."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parent
DEFAULT_LIBRARY = ROOT / "artifacts" / ("nvr-vibe.dll" if os.name == "nt" else "libnvr-vibe.so")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cc", help="C compiler executable (cc, gcc, clang, or MSVC cl)")
    parser.add_argument("--out", type=Path, default=DEFAULT_LIBRARY)
    args = parser.parse_args()
    requested = args.cc or os.environ.get("CC")
    compiler = shutil.which(requested) if requested else next(
        (path for name in ("cc", "gcc", "clang", "cl", "tcc") if (path := shutil.which(name))), None)
    if not compiler:
        parser.error("Install a C compiler; for MSVC use an x64 Native Tools Command Prompt.")
    compiler = str(Path(compiler).resolve())
    output = args.out.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    sources = [str(ROOT / "vibe_gate.c"), str(ROOT / "vibe" / "vibe-background-sequential.c")]
    if Path(compiler).stem.lower() in ("cl", "clang-cl"):
        command = [compiler, "/nologo", "/O2", "/std:c11", "/LD", *sources, "/link", f"/OUT:{output}"]
    else:
        command = [compiler, "-std=c11", "-O2", "-shared"]
        if os.name != "nt":
            command.append("-fPIC")
        command.extend([*sources, "-o", str(output)])
    with tempfile.TemporaryDirectory() as scratch:
        subprocess.run(command, cwd=scratch, check=True)
    print(output)


if __name__ == "__main__":
    main()
