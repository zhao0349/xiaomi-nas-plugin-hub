"""Release asset mirroring, receipt verification, catalog verification, and CNB main tree helpers."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
import tempfile
import zipfile

if __package__:
    from . import cnb_mirror_api as _api
else:
    import cnb_mirror_api as _api  # type: ignore[no-redef]

from urllib.parse import urlsplit

CNB_MAIN_KEPT_EXACT = frozenset({
    ".cnb.yml",
    _api.OFFICIAL_PUBLIC_KEY_REL,
    "install.sh",
    "scripts/cnb_mirror_sync.py",
    "scripts/cnb_mirror_api.py",
    "scripts/cnb_mirror_releases.py",
})

MirrorError = _api.MirrorError
PROJECT = _api.PROJECT
GITHUB = _api.GITHUB
CNB_WEB = _api.CNB_WEB
OFFICIAL_PUBLIC_KEY_REL = _api.OFFICIAL_PUBLIC_KEY_REL
HUB_TAG_RE = _api.HUB_TAG_RE
PLUGIN_ID_RE = _api.PLUGIN_ID_RE
SHA256_RE = _api.SHA256_RE
RECEIPT_RE = _api.RECEIPT_RE
STABLE_FIELDS = _api.STABLE_FIELDS
STABLE_OPTIONAL = _api.STABLE_OPTIONAL
MAX_PACKAGE_BYTES = _api.MAX_PACKAGE_BYTES
MAX_ARCHIVE_BYTES = _api.MAX_ARCHIVE_BYTES
_sha256_file = _api._sha256_file
verify_detached_sig = _api.verify_detached_sig
github_assets = _api.github_assets
download_source_asset = _api.download_source_asset
cnb_list_releases = _api.cnb_list_releases
cnb_release_by_tag = _api.cnb_release_by_tag
cnb_create_release = _api.cnb_create_release
cnb_patch_release = _api.cnb_patch_release
upload_cnb_asset = _api.upload_cnb_asset
cnb_assets_by_name = _api.cnb_assets_by_name
CHUNK = _api.CHUNK
git = _api.git
verify_pinned_public_key = _api.verify_pinned_public_key
configured_github_mirrors = _api.configured_github_mirrors


def compute_receipt(source_assets: dict[str, dict], remote_assets: dict[str, dict], bundle_pins: dict[str, str] | None = None) -> str | None:
    parts: list[str] = []
    for name in sorted(source_assets):
        src = source_assets[name]
        dst = remote_assets.get(name)
        if dst is None:
            return None
        if dst.get("name") != name or dst.get("size") != src["size"]:
            return None
        if dst.get("expired_at"):
            return None
        expected_hex = src["digest"][7:].lower()
        if dst.get("hash_algo") == "sha256" and dst.get("hash_value"):
            if str(dst["hash_value"]).lower() != expected_hex:
                return None
        inner = (bundle_pins or {}).get(name)
        parts.append(f"{name}:{dst.get('id', '')}:{src['size']}:{expected_hex}" + (f":bundle:{inner}" if inner else ""))
    digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:24]
    return f"<!-- cnb-mirror-verified:v1 {digest} -->"


def _asset_already_verified(src_asset: dict, dst_asset: dict | None, *, body: str, receipt: str | None) -> bool:
    if dst_asset is None:
        return False
    if dst_asset.get("name") != src_asset["name"] or dst_asset.get("size") != src_asset["size"]:
        return False
    if dst_asset.get("expired_at"):
        return False
    expected_hex = src_asset["digest"][7:].lower()
    if dst_asset.get("hash_algo") == "sha256" and dst_asset.get("hash_value"):
        return str(dst_asset["hash_value"]).lower() == expected_hex
    return bool(receipt and body.rstrip().endswith(receipt))


def _latest_stable_hub_tag(releases: list[dict]) -> str | None:
    best: tuple[tuple[int, int, int], str] | None = None
    for rel in releases:
        tag = rel.get("tag_name") or ""
        if rel.get("prerelease") or rel.get("draft"):
            continue
        match = HUB_TAG_RE.fullmatch(tag)
        if not match:
            continue
        ver = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
        if best is None or ver > best[0]:
            best = (ver, tag)
    return best[1] if best is not None else None


def _strip_receipt(body: str) -> str:
    return RECEIPT_RE.sub("", body or "").rstrip()


def _compose_release_body(source_release: dict, receipt: str | None) -> str:
    tag = source_release["tag_name"]
    base_body = _strip_receipt(source_release.get("body") or f"GitHub release: {GITHUB}/releases/tag/{tag}")
    if receipt:
        return f"{base_body}\n\n{receipt}" if base_body else receipt
    return base_body


def verify_package_digest(path: Path, expected: str) -> None:
    with zipfile.ZipFile(path) as envelope:
        if sorted(envelope.namelist()) != ["package.sig", "package.zip"]:
            raise MirrorError(f"Unexpected package envelope: {path.name}")
        member = envelope.getinfo("package.zip")
        if member.file_size > MAX_PACKAGE_BYTES:
            raise MirrorError(f"Package bundle exceeds the size limit: {path.name}")
        with envelope.open(member) as body:
            h = hashlib.sha256()
            for part in iter(lambda: body.read(CHUNK), b""):
                h.update(part)
    if h.hexdigest() != expected:
        raise MirrorError(f"Signed catalog bundle digest mismatch: {path.name}")


def sync_releases(
    releases: list[dict],
    *,
    api_base: str,
    slug: str,
    token: str,
    mirrors: list[str] | tuple[str, ...] = (),
    force: bool = False,
    catalog_pins: dict[tuple[str, str], str] | None = None,
) -> dict[str, dict[str, tuple[int, str]]]:
    existing = cnb_list_releases(api_base, slug, token)
    latest_hub_tag = _latest_stable_hub_tag(releases)
    verified_assets: dict[str, dict[str, tuple[int, str]]] = {}

    for rel in releases:
        tag = rel["tag_name"]
        src_assets = github_assets(rel)
        make_latest = "true" if tag == latest_hub_tag else "false"
        base_body = _strip_receipt(rel.get("body") or f"GitHub release: {GITHUB}/releases/tag/{tag}")
        cnb_rel = existing.get(tag)
        if cnb_rel is None:
            cnb_rel = cnb_create_release(
                api_base,
                slug,
                tag_name=tag,
                name=rel.get("name") or tag,
                body=base_body,
                prerelease=bool(rel.get("prerelease")),
                make_latest=make_latest,
                token=token,
            )
            cnb_rel = cnb_release_by_tag(api_base, slug, tag, token) or cnb_rel

        remote_assets = cnb_assets_by_name(cnb_rel)
        pins = {name: digest for (rel_tag, name), digest in (catalog_pins or {}).items() if rel_tag == tag}
        current_receipt = compute_receipt(src_assets, remote_assets, pins)
        current_body = cnb_rel.get("body") or ""
        missing_or_stale = [
            name for name, src in src_assets.items()
            if force or not _asset_already_verified(src, remote_assets.get(name), body=current_body, receipt=current_receipt)
        ]

        # One-time read on upgrading an old receipt, then reuse the verified binding.
        check_bundles = set(pins) & src_assets.keys() if not (current_receipt and current_body.rstrip().endswith(current_receipt)) else set()
        to_read = set(missing_or_stale) | check_bundles
        if to_read:
            with tempfile.TemporaryDirectory(prefix="xmhub-cnb-assets-") as tmp:
                tmp_dir = Path(tmp)
                for name in sorted(to_read):
                    src = src_assets[name]
                    source_url = src.get("browser_download_url") or f"{GITHUB}/releases/download/{tag}/{name}"
                    local_file = tmp_dir / name
                    print(f"[CNB sync] Fetching {tag}/{name} ({src['size']} bytes)...", flush=True)
                    _api._resolve_opener("download_source_asset", download_source_asset)(
                        source_url, src, local_file, mirrors=mirrors
                    )
                    if name in pins:
                        verify_package_digest(local_file, pins[name])
                    if name in missing_or_stale:
                        print(f"[CNB sync] Uploading {tag}/{name} to CNB release {cnb_rel['id']}...", flush=True)
                        upload_cnb_asset(api_base, slug, str(cnb_rel["id"]), local_file, name, src["size"], token)
                    local_file.unlink(missing_ok=True)
            cnb_rel = cnb_release_by_tag(api_base, slug, tag, token)
            if cnb_rel is None:
                raise MirrorError(f"CNB release disappeared after upload: {tag}")
            remote_assets = cnb_assets_by_name(cnb_rel)

        final_receipt = compute_receipt(src_assets, remote_assets, pins)
        if src_assets and final_receipt is None:
            raise MirrorError(f"CNB release {tag} failed post-upload attachment verification")

        desired_body = _compose_release_body(rel, final_receipt)
        desired_name = rel.get("name") or tag
        desired_pre = bool(rel.get("prerelease"))
        if (
            cnb_rel.get("name") != desired_name
            or (cnb_rel.get("body") or "") != desired_body
            or bool(cnb_rel.get("prerelease")) != desired_pre
            or (tag == latest_hub_tag and not cnb_rel.get("is_latest"))
        ):
            cnb_patch_release(
                api_base,
                slug,
                str(cnb_rel["id"]),
                name=desired_name,
                body=desired_body,
                prerelease=desired_pre,
                make_latest=make_latest,
                token=token,
            )

        verified_assets[tag] = {name: (asset["size"], asset["digest"][7:]) for name, asset in src_assets.items()}

    return verified_assets


def entries(repo: Path, commit: str):
    for line in git(repo, "ls-tree", "-rz", commit).split(b"\0"):
        if line:
            meta, name = line.split(b"\t", 1)
            yield name.decode("utf-8"), meta


def license_file(path: str) -> bool:
    if path in {"LICENSE", "COPYING.md", "NOTICE", "NOTICE.txt", "NOTICE.md"}:
        return True
    if path.startswith(("adapters/", "companion/pcbackup/")) and "/licenses/" in path:
        filename = path.rsplit("/", 1)[1]
        return filename.startswith(("LICENSE", "COPYING", "NOTICE")) or filename.endswith((".txt", ".rst", ".md"))
    return path.startswith(("adapters/", "hub/web/assets/")) and "/assets/" in path and path.endswith(".LICENSE.txt")


def mirror_readme(payload: bytes, stable_tag: str | None = None) -> bytes:
    original = payload.decode("utf-8")
    newline = "\r\n" if "\r\n" in original else "\n"
    title, rest = original.split(newline, 1)
    stable_link = f"[下载 Hub 稳定版 {stable_tag}]({CNB_WEB}/-/releases/tag/{stable_tag})　" if stable_tag else ""
    notice = (
        f"> **此仓库仅作 Release 镜像**　{stable_link}[在 CNB 下载发行附件]({CNB_WEB}/-/releases)。"
        f"[项目源码]({GITHUB})、[问题反馈]({GITHUB}/issues)和[贡献指南]({GITHUB}/blob/main/CONTRIBUTING.md)均在 GitHub。"
    )

    def redirect_link(match):
        url = match[1]
        if url.startswith(("#", "/")) or urlsplit(url).scheme or license_file(urlsplit(url).path):
            return match[0]
        return f"]({GITHUB}/blob/main/{url})"

    return (title + newline * 2 + notice + newline + re.sub(r"\]\(([^\s)]+)\)", redirect_link, rest)).encode("utf-8")


def main_tree(repo: Path, source: str, public_key: Path, *, expected_pub_sha256: str, stable_tag: str | None = None) -> str:
    verify_pinned_public_key(public_key, expected_pub_sha256)
    kept_exact = CNB_MAIN_KEPT_EXACT
    git(repo, "read-tree", "--empty")
    selected = bytearray()
    seen_required: set[str] = set()
    for name, meta in entries(repo, source):
        if name != "README.md" and name not in kept_exact and not license_file(name):
            continue
        if not meta.startswith((b"100644 blob ", b"100755 blob ")):
            raise MirrorError(f"Unexpected mirror file type: {name}")
        blob_sha = meta.split()[2].decode("ascii")
        if name == "README.md":
            readme = mirror_readme(git(repo, "cat-file", "blob", blob_sha), stable_tag)
            meta = b"100644 blob " + git(repo, "hash-object", "-w", "--stdin", data=readme).strip()
        elif name == OFFICIAL_PUBLIC_KEY_REL:
            pub_bytes = git(repo, "cat-file", "blob", blob_sha)
            if pub_bytes != public_key.read_bytes():
                raise MirrorError("Source main public key differs from verified local trust anchor")
            seen_required.add(name)
        elif name in kept_exact:
            seen_required.add(name)
        selected.extend(meta + b"\t" + name.encode("utf-8") + b"\0")
    missing_req = kept_exact - seen_required
    if missing_req:
        raise MirrorError(f"Source main missing required CNB mirror file(s): {sorted(missing_req)}")
    git(repo, "update-index", "-z", "--index-info", data=bytes(selected))
    return git(repo, "write-tree").decode("ascii").strip()


def verify_and_inspect_catalog(
    repo: Path,
    source_commit: str,
    directory: Path,
    public_key: Path,
    *,
    verified_inventory: dict[str, dict[str, tuple[int, str]]] | None = None,
) -> tuple[str, set[str], list[str] | None]:
    for name, meta in entries(repo, source_commit):
        if (
            not meta.startswith(b"100644 blob ")
            or (name not in {"catalog.json", "catalog.json.sig"} and not re.fullmatch(r"icons/[a-z0-9][a-z0-9-]{2,39}\.png", name))
        ):
            raise MirrorError(f"Unexpected catalog file: {name}")
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(git(repo, "cat-file", "blob", meta.split()[2].decode("ascii")))
    catalog_file = directory / "catalog.json"
    sig_file = directory / "catalog.json.sig"
    if not catalog_file.is_file() or not sig_file.is_file():
        raise MirrorError("Missing catalog.json or catalog.json.sig")
    verify_detached_sig(catalog_file, sig_file, public_key)
    catalog = json.loads(catalog_file.read_text(encoding="utf-8"))
    if not isinstance(catalog, dict) or catalog.get("schemaVersion") != 1 or not isinstance(catalog.get("packages"), list):
        raise MirrorError("Invalid catalog.json schema")

    catalog_mirrors: list[str] | None = None
    if "githubMirrors" in catalog:
        catalog_mirrors = configured_github_mirrors(catalog["githubMirrors"])

    icons: set[Path] = set()
    tags: set[str] = set()
    for pkg in catalog["packages"]:
        pid = str(pkg.get("id", ""))
        if not PLUGIN_ID_RE.fullmatch(pid) or not SHA256_RE.fullmatch(str(pkg.get("sha256", ""))):
            raise MirrorError(f"Invalid catalog package entry: {pid!r}")
        icon = f"icons/{pid}.png"
        if pkg.get("icon") != icon or not SHA256_RE.fullmatch(str(pkg.get("iconSha256", ""))):
            raise MirrorError(f"Invalid catalog icon metadata for {pid}")
        icon_path = directory / icon
        if not icon_path.is_file() or _sha256_file(icon_path) != pkg["iconSha256"]:
            raise MirrorError(f"Catalog icon SHA-256 mismatch for {pid}")
        icons.add(icon_path)
        tag = pkg.get("releaseTag")
        asset = pkg.get("assetName")
        size = pkg.get("assetSize")
        if tag:
            tags.add(tag)
        if verified_inventory is not None and tag and asset:
            if verified_inventory.get(tag, {}).get(asset, (None, None))[0] != size:
                raise MirrorError(f"CNB does not have verified attachment {tag}/{asset}")
    if (directory / "icons").is_dir() and set((directory / "icons").glob("*")) != icons:
        raise MirrorError("Catalog contains undeclared icons")
    return git(repo, "rev-parse", f"{source_commit}^{{tree}}").decode("ascii").strip(), tags, catalog_mirrors


def read_stable_manifest(repo: Path, commit: str, directory: Path, public_key: Path) -> tuple[str, dict]:
    expected = {"hub-release.json", "hub-release.json.sig"}
    files = dict(entries(repo, commit))
    if files.keys() != expected:
        raise MirrorError("hub-stable must contain only hub-release.json and hub-release.json.sig")
    for name, meta in files.items():
        if not meta.startswith(b"100644 blob "):
            raise MirrorError(f"Unexpected hub-stable file type: {name}")
        (directory / name).write_bytes(git(repo, "cat-file", "blob", meta.split()[2].decode("ascii")))
    manifest_file = directory / "hub-release.json"
    verify_detached_sig(manifest_file, directory / "hub-release.json.sig", public_key)
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    if (
        not isinstance(manifest, dict)
        or not (STABLE_FIELDS <= manifest.keys() <= (STABLE_FIELDS | STABLE_OPTIONAL))
        or manifest["schemaVersion"] != 1
        or manifest["assetName"] != "xmhub-bootstrap.tar.gz"
        or manifest["releaseTag"] != "v" + str(manifest["version"])
        or type(manifest["assetSize"]) is not int
        or not 0 < manifest["assetSize"] <= MAX_ARCHIVE_BYTES
        or not SHA256_RE.fullmatch(str(manifest["sha256"]))
    ):
        raise MirrorError("Invalid signed hub-release.json schema")
    return git(repo, "rev-parse", f"{commit}^{{tree}}").decode("ascii").strip(), manifest
