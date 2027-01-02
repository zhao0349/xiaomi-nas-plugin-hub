"""Build and publish bundle-v1 extensions from an independent project directory."""
import argparse
from importlib import resources
import json
from pathlib import Path
import shutil
import struct
import tempfile
import time
import zipfile

from hub.manifest import catalog_document, load_verified_catalog, validate_manifest
from hub.signing import (MAX_BUNDLE_BYTES, SignatureError, ensure_signing_key, pack_deterministic_zip,
                         require_p256_public_key, sign_detached, validated_bundle_entries)
from scripts.prepare_catalog_branch import entry_from_asset


_REQUIRED_EXTENSION_KEYS = ("author", "source", "license", "minHubVersion", "architecture")
_REQUIRED_MANIFEST_KEYS = ("id", "name", "version", "summary", "category", "pluginId", "port")
_OPTIONAL_DATA_KEYS = ("dataVersion", "minDataVersion")
_OPTIONAL_UPDATE_KEYS = ("autoUpdate", "suppressUpdate")

REQUIRED_PLUGIN_JSON_KEYS = frozenset((*_REQUIRED_MANIFEST_KEYS, *_REQUIRED_EXTENSION_KEYS))
OPTIONAL_PLUGIN_JSON_KEYS = frozenset((*_OPTIONAL_DATA_KEYS, *_OPTIONAL_UPDATE_KEYS))
ALLOWED_PLUGIN_JSON_KEYS = REQUIRED_PLUGIN_JSON_KEYS | OPTIONAL_PLUGIN_JSON_KEYS


def project_manifest(project):
    meta = json.loads((project / "plugin.json").read_text(encoding="utf-8"))
    if not isinstance(meta, dict):
        raise ValueError("plugin.json must be a JSON object")
    unexpected = sorted(set(meta) - ALLOWED_PLUGIN_JSON_KEYS)
    if unexpected:
        raise ValueError(f"Unsupported plugin.json keys: {', '.join(unexpected)}")
    pid = meta["id"]
    author_info = {key: meta[key] for key in _REQUIRED_EXTENSION_KEYS}
    icon = f"{pid}.icon"
    manifest = {key: meta[key] for key in _REQUIRED_MANIFEST_KEYS}
    manifest.update({
        "schemaVersion": 1, "entry": {"type": "unix-http"}, "extension": author_info,
        "paths": {"releaseRoot": f"/data/plugin/{pid}", "uiKey": pid, "iconName": icon},
        "service": f"xmhub-{pid}.service", "nginx": f"xmhub-{pid}.conf", "healthPath": "/healthz",
        "registry": {"icon": f"/icon/{icon}?v={meta['version']}",
                     "frontend": {"title": meta["name"], "desc": meta["summary"], "type": "url",
                                  "permission": ["admin"], "dev_type": [1, 2, 3, 4], "sortid": meta["pluginId"]},
                     "info": {"publisher": meta["author"], "desc": meta["summary"], "ext": {"admin": True}}},
    })
    for key in _OPTIONAL_DATA_KEYS:
        if key in meta:
            manifest[key] = meta[key]
    for key in _OPTIONAL_UPDATE_KEYS:
        if key in meta:
            if type(meta[key]) is not bool:
                raise ValueError(f"Invalid plugin.json {key}")
            if (key == "autoUpdate" and meta[key] is False) or (key == "suppressUpdate" and meta[key] is True):
                manifest[key] = meta[key]
    validate_manifest(manifest, for_install=True)
    for name in ("LICENSE", "ui/index.html", "icon.png"):
        item = project / name
        if not item.is_file() or item.is_symlink():
            raise ValueError(f"Missing project input: {name}")
    if (project / "backend").exists() and not (project / "backend/app.py").is_file():
        raise ValueError("Expected backend/app.py with a WSGI application")
    with (project / "icon.png").open("rb") as icon_file:
        header = icon_file.read(24)
    if len(header) != 24 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
        raise ValueError("icon.png must be a square PNG")
    width, height = struct.unpack(">II", header[16:])
    if not width or width != height or (project / "icon.png").stat().st_size > 2 * 1024 * 1024:
        raise ValueError("icon.png must be a square PNG up to 2 MiB")
    return manifest


def service_unit(pid):
    root = f"/data/plugin/{pid}"
    return f"""[Unit]
Description=Xiaomi NAS plugin {pid}
After=network.target

[Service]
Type=simple
WorkingDirectory={root}/current
RuntimeDirectory=xmhub-{pid}
RuntimeDirectoryMode=0700
UMask=0077
Environment=NAS_USER_ID=__NAS_USER_ID__
Environment=XMHUB_PLUGIN_ID={pid}
Environment=XMHUB_PLUGIN_ROOT={root}
Environment=XMHUB_STATE_DIR=/data/backup/plugins/{pid}/state
Environment=XMHUB_DATA_DIR=/data/backup/plugins/{pid}/data
Environment=XMHUB_PLUGIN_SOCKET=/run/xmhub-{pid}/http.sock
ExecStart=/usr/bin/python3 {root}/current/sdk_http.py
Restart=on-failure
RestartSec=3
TimeoutStopSec=30s

[Install]
WantedBy=multi-user.target
"""


def json_file(path, value):
    path.write_bytes((json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def copy_sources(source, target):
    # Preserve symlinks in staging so the common bundle writer can reject them.
    if source.is_symlink() or any(path.is_symlink() for path in source.rglob("*")):
        raise ValueError(f"Symlinks cannot be packaged: {source.name}")
    shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def pack(project, out, key):
    project = project.resolve()
    m = project_manifest(project)
    pid = m["id"]
    if key is not None and key.resolve().is_relative_to(project):
        raise ValueError("Keep the private signing key outside the plugin project")
    out.mkdir(parents=True, exist_ok=True)
    asset = out / f"{pid}-{m['version']}.mihub"
    with tempfile.TemporaryDirectory(dir=out) as scratch:
        temp = Path(scratch)
        stage = temp / "stage"
        runtime = stage / "runtime"
        config = stage / "config"
        runtime.mkdir(parents=True)
        config.mkdir()
        json_file(stage / "manifest.json", m)
        for dirname in ("ui", "backend"):
            if (project / dirname).exists():
                if out.resolve().is_relative_to(project / dirname):
                    raise ValueError("Keep the output outside ui/ and backend/")
                copy_sources(project / dirname, runtime / dirname)
        shutil.copytree(runtime / "ui", stage / "ui")
        shutil.copyfile(project / "LICENSE", runtime / "LICENSE")
        shutil.copyfile(project / "icon.png", stage / "icon")
        sdk = resources.files("plugin_sdk")
        (runtime / "sdk_http.py").write_bytes(sdk.joinpath("runtime.py").read_bytes())
        vendor_hub = runtime / "_vendor" / "hub"
        vendor_hub.mkdir(parents=True, exist_ok=True)
        (vendor_hub / "__init__.py").write_text("", encoding="utf-8")
        http_delivery_src = resources.files("hub").joinpath("http_delivery.py")
        if not http_delivery_src.is_file():
            http_delivery_src = Path(__file__).resolve().parents[1] / "hub" / "http_delivery.py"
        (vendor_hub / "http_delivery.py").write_bytes(http_delivery_src.read_bytes())
        for name in ("LICENSE", "COPYING.md"):
            notice = sdk.joinpath(name)
            if not notice.is_file():
                notice = Path(__file__).resolve().parents[1] / name
            (runtime / ("sdk-" + name)).write_bytes(notice.read_bytes())
        (config / m["service"]).write_bytes(service_unit(pid).encode("ascii"))
        (config / m["nginx"]).write_text(
            f"location ~ ^/plugin/u?__NAS_UID__/{pid}(/|$) {{ return 404; }}\n", encoding="ascii")
        bundle = temp / "package.zip"
        pack_deterministic_zip(stage, bundle)
        with zipfile.ZipFile(bundle) as archive:
            validated_bundle_entries(archive)
        if bundle.stat().st_size > MAX_BUNDLE_BYTES:
            raise ValueError("Compressed plugin payload exceeds the Hub limit")
        envelope = temp / asset.name
        with zipfile.ZipFile(envelope, "w", compression=zipfile.ZIP_STORED) as archive:
            archive.write(bundle, "package.zip")
            if key:
                signer = temp / "signer.pem"
                ensure_signing_key(key, signer)
                require_p256_public_key(signer)
                signature = temp / "package.sig"
                sign_detached(bundle, key, signature)
                archive.write(signature, "package.sig")
                archive.write(signer, "signer.pem")
        envelope.replace(asset)
    return asset


def publish_index(assets, output, key, name=None):
    # A snapshot contains every currently offered package, supplied as exact Release bytes.
    if output.exists() and any(output.iterdir()):
        raise ValueError("Use a new or empty catalog output directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as scratch:
        index = Path(scratch) / "index"
        (index / "icons").mkdir(parents=True)
        public = index / "source-public.pem"
        pin = ensure_signing_key(key, public)
        require_p256_public_key(public)
        entries = []
        for asset in assets:
            entry, icon = entry_from_asset(asset, None, public, None, external=True)
            entries.append(entry)
            (index / entry["icon"]).write_bytes(icon)
        catalog = catalog_document(entries, int(time.time()))
        catalog["name"] = name or (entries[0]["name"] if len(entries) == 1 else "插件目录")
        json_file(index / "catalog.json", catalog)
        sign_detached(index / "catalog.json", key, index / "catalog.json.sig")
        load_verified_catalog(index, public)
        if output.exists():
            output.rmdir()
        index.rename(output)
    return pin


def sdk_version():
    try:
        return resources.files("plugin_sdk").joinpath("VERSION").read_text(encoding="utf-8").strip() or "unknown"
    except (OSError, UnicodeError):
        return "unknown"


def main():
    version = sdk_version()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-V", "--version", action="version", version=version)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version", help="Print the SDK version")
    init = commands.add_parser("init", help="Create a static or WSGI starter in a new or empty directory")
    init.add_argument("project", type=Path)
    init.add_argument("--template", choices=("static", "wsgi"), default="static")
    init.add_argument("--id", required=True, help="Stable plugin ID")
    init.add_argument("--name", help="Display name (defaults to the plugin ID)")
    init.add_argument("--plugin-id", type=int, required=True, help="Numeric firmware ID unused on your NAS")
    init.add_argument("--port", type=int, required=True, help="Plugin port unused on your NAS")
    init.add_argument("--source", required=True, help="HTTPS URL of the project source")
    init.add_argument("--author", required=True)
    check = commands.add_parser("check", help="Validate plugin.json and project inputs")
    build = commands.add_parser("pack", help="Build a .mihub package")
    dev = commands.add_parser("dev", help="Preview the UI and backend on 127.0.0.1")
    dev.add_argument("--port", type=int, default=8000)
    for cmd in (check, build, dev):
        cmd.add_argument("project", type=Path)
    build.add_argument("--out", required=True, type=Path)
    signer = build.add_mutually_exclusive_group(required=True)
    signer.add_argument("--key", type=Path, help="Existing external P-256 signing key")
    signer.add_argument("--unsigned", action="store_true", help="Developer-mode package")
    index = commands.add_parser("catalog", help="Create and sign a source snapshot from published attachments")
    index.add_argument("assets", nargs="+", type=Path)
    index.add_argument("--out", required=True, type=Path)
    index.add_argument("--key", required=True, type=Path)
    index.add_argument("--name", help="Source display name in the market")
    keygen = commands.add_parser("keygen", help="Create a source signing key outside your project")
    keygen.add_argument("--private", required=True, type=Path)
    keygen.add_argument("--public", required=True, type=Path)
    release = commands.add_parser("publish", help="Publish a single-plugin GitHub source from Actions")
    release.add_argument("project", type=Path)
    release.add_argument("--key", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.command == "init":
            from .scaffold import init_project
            init_project(args)
            print(f"Created {args.template} project at {args.project}")
        elif args.command == "check":
            m = project_manifest(args.project)
            print(m["id"], m["version"])
        elif args.command == "dev":
            from .preview import preview
            preview(args.project, args.port)
        elif args.command == "pack":
            print(pack(args.project, args.out, args.key))
        elif args.command == "catalog":
            print("Source key SHA-256:", publish_index(args.assets, args.out, args.key, args.name))
        elif args.command == "publish":
            from .publisher import publish
            publish(args.project, args.key)
        elif args.command == "version":
            print(version)
        else:
            if args.private.resolve() == args.public.resolve():
                raise ValueError("Use separate paths for the private and public key")
            print("Source key SHA-256:", ensure_signing_key(args.private, args.public, create=True))
    except (KeyError, OSError, ValueError, SignatureError, zipfile.BadZipFile) as exc:
        parser.exit(1, f"xmhub-plugin: {exc}\n")
