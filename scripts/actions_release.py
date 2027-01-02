#!/usr/bin/env python3
"""Prepare and publish signed release artifacts from the protected Actions workflow."""

import argparse
from functools import cmp_to_key
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from companion.pcbackup import __version__ as COMPANION_VERSION
from hub.manifest import (
    MANIFEST_FORMAT_COMPAT,
    MANIFEST_FORMAT_DECLARATIVE,
    MANIFEST_FORMATS,
    PLUGIN_ID_RE,
    SEMVER_RE,
    compare_semver,
    validate_github_mirrors,
)
from hub.signing import SignatureError, sha256_digest, verify_detached
from hub.version import parse_version
from scripts import build_plugin_sdk as sdk
from scripts import publish_signed_release as publication
from scripts.build_bootstrap import ARCHIVE_NAME as ARCHIVE_NAME, SIGNATURE_NAME as SIGNATURE_NAME
from scripts.build_pcbackup_companion import sign_companion_zip as sign_companion_zip
from scripts.build_catalog import (
    ALL_PLUGIN_IDS,
    DECLARATIVE_PLUGINS_RELEASE_TAG,
    PLUGINS_RELEASE_TAG,
    build_plugin_release,
)
from scripts.prepare_catalog_branch import (
    _read_index,
    entry_from_asset,
    make_batch_candidate,
    verify_batch_candidate,
)

REPOSITORY = publication.REPOSITORY
OFFICIAL = ROOT / ".github/release-signing.pub"
PLUGINS_TARGET = "plugins-changed"
PLUGINS_TAG = PLUGINS_RELEASE_TAG
DECLARATIVE_PLUGINS_TAG = DECLARATIVE_PLUGINS_RELEASE_TAG
PLUGINS_TITLE = "First-Party Plugins"
DECLARATIVE_PLUGINS_TITLE = "First-Party Plugins (Declarative Manifest)"
PLUGINS_KEEP_VERSIONS = 2


def _plugin_channel_targets(manifest_format: str) -> tuple[str, str, str]:
    if manifest_format not in MANIFEST_FORMATS:
        raise ValueError(f"Unsupported catalog manifest format: {manifest_format!r}")
    if manifest_format == MANIFEST_FORMAT_DECLARATIVE:
        return DECLARATIVE_PLUGINS_TAG, publication.DECLARATIVE_CATALOG_REF, DECLARATIVE_PLUGINS_TITLE
    return PLUGINS_TAG, publication.CATALOG_REF, PLUGINS_TITLE
SDK_TARGET = "plugin-sdk"
COMPANION_TARGET = "windows-companion"
COMPANION_ZIP = f"xiaomi-pcbackup-companion-{COMPANION_VERSION}-win-x64.zip"
ALL_TARGETS = ["hub", PLUGINS_TARGET, *ALL_PLUGIN_IDS, SDK_TARGET, COMPANION_TARGET]

_PLUGIN_ASSET_RE = re.compile(
    r"^([a-z0-9][a-z0-9-]*?)-([0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?)\.mihub$"
)
_PLUGIN_ROW_COMMIT_RE = re.compile(
    r"\|\s*`([a-z0-9][a-z0-9-]{2,39})`\s*\|[^\n]*?/tree/([0-9a-f]{40})(?:/|\))"
)


def output(*args: str | Path, cwd: Path = ROOT, stdin: str | None = None) -> str:
    proc = subprocess.run(args, cwd=cwd, input=stdin, capture_output=True, text=True, encoding="utf-8")
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or f"{args[0]} exited {proc.returncode}")
    return proc.stdout.strip()


def git(cwd: Path, *args: str | Path) -> str:
    # Signatures cover the exact JSON bytes, including line endings on Windows.
    return output("git", "-c", "core.autocrlf=false", *args, cwd=cwd)


def remote_head(cwd: Path, ref: str) -> str:
    result = git(cwd, "ls-remote", "--refs", "origin", ref)
    return result.split()[0] if result else ""


def ensure_source_tag(source: Path, tag: str, commit: str, *, allow_existing_move: bool = False) -> None:
    ref = "refs/tags/" + tag
    existing = remote_head(source, ref)
    if not existing:
        git(source, "push", "origin", f"{commit}:{ref}")
    if allow_existing_move:
        return
    git(source, "fetch", "--quiet", "--no-tags", "origin", ref)
    if git(source, "rev-parse", "FETCH_HEAD^{commit}") != commit:
        raise ValueError(f"Published tag {tag} points to a different source commit")


def existing_release(tag: str) -> dict | None:
    proc = subprocess.run(
        ["gh", "release", "view", tag, "-R", REPOSITORY, "--json", "tagName,targetCommitish,isDraft,assets,body"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if not proc.returncode:
        return json.loads(proc.stdout)
    if "release not found" in proc.stderr.lower():
        return None
    raise RuntimeError(proc.stderr.strip())


def plugin_channel(source: Path, pid: str) -> str:
    spec = json.loads((source / "adapters" / pid / "spec.json").read_bytes())
    return spec.get("channel") or ("candidate" if "-rc" in spec["version"] else "stable")


def _load_plugin_spec(source: Path, pid: str) -> dict:
    if not PLUGIN_ID_RE.fullmatch(pid):
        raise ValueError(f"Invalid plugin ID: {pid!r}")
    spec = json.loads((source / "adapters" / pid / "spec.json").read_bytes())
    if spec.get("id") != pid or not SEMVER_RE.fullmatch(str(spec.get("version", ""))):
        raise ValueError(f"Invalid plugin identity or version for {pid!r}")
    return spec


def _sdk_version(source: Path) -> str:
    version = (source / sdk.VERSION_PATH).read_text(encoding="ascii").strip()
    parse_version(version)
    return version


def release_info(target: str, commit: str, *, source: Path = ROOT) -> tuple[str, list[str], str, str]:
    source_url = f"https://github.com/{REPOSITORY}/blob/{commit}"
    if target == "hub":
        version = (source / "hub/VERSION").read_text(encoding="ascii").strip()
        parse_version(version)
        tag = "v" + version
        names = [ARCHIVE_NAME, SIGNATURE_NAME]
        title = f"Xiaomi NAS Plugin Hub {version}"
        notes = (
            f"首次安装请下载 `{ARCHIVE_NAME}` 和 `{SIGNATURE_NAME}`，"
            f"再按[本版安装指南]({source_url}/docs/INSTALL.md)获取固定发行公钥并验签。"
        )
    elif target == SDK_TARGET:
        version = _sdk_version(source)
        tag = f"sdk-v{version}"
        names = list(sdk.release_names(version))
        min_hub = (source / sdk.MIN_HUB_PATH).read_text(encoding="ascii").strip()
        title = f"Xiaomi NAS Plugin SDK {version}"
        notes = (
            f"独立插件开发工具（最低兼容 Hub `{min_hub}`）。"
            f"[下载、验签与开发指南]({source_url}/docs/EXTENSION_DEVELOPMENT.md)"
        )
    elif target == COMPANION_TARGET:
        tag = f"companion-v{COMPANION_VERSION}"
        names = [COMPANION_ZIP, COMPANION_ZIP + ".sig"]
        title = f"Windows PC Backup Companion {COMPANION_VERSION}"
        notes = (
            f"[Windows 伴侣安装与验签]({source_url}/docs/PCBACKUP_COMPANION.md) · "
            f"[本版源码](https://github.com/{REPOSITORY}/tree/{tag})"
        )
    else:
        raise ValueError(f"Unsupported immutable release target: {target!r}")
    notes_file = source / "docs" / "releases" / (tag + ".md")
    if notes_file.is_file():
        notes = notes + "\n\n" + notes_file.read_text(encoding="utf-8").strip()
    if target != COMPANION_TARGET:
        notes += f"\n\n[下载本版对应的项目源码（GitHub ZIP）](https://github.com/{REPOSITORY}/archive/refs/tags/{tag}.zip)"
    return tag, names, title, notes


def check_draft_source(tag: str, release: dict | None, commit: str) -> None:
    # Only immutable component tags use this gate. The plugins tag is a rolling release.
    if not release or not release["isDraft"] or release.get("targetCommitish") == commit:
        return
    # GitHub may report a branch for a draft whose immutable tag already exists.
    # Do not create a tag here: a missing tag provides no independent evidence.
    target = release.get("targetCommitish") or ""
    ref = "refs/tags/" + tag
    if not re.fullmatch(r"[0-9a-fA-F]{40}", target) and remote_head(ROOT, ref):
        git(ROOT, "fetch", "--quiet", "--no-tags", "origin", ref)
        if git(ROOT, "rev-parse", "FETCH_HEAD^{commit}") == commit:
            return
    raise ValueError(f"Draft {tag} does not identify this exact source commit; inspect the draft before retrying")


def stage_assets(tag: str, commit: str, release: dict | None, assets: list[Path], title: str, notes: str) -> None:
    if release is None:
        output(
            "gh", "release", "create", tag, "-R", REPOSITORY, "--draft", "--verify-tag", "--target", commit,
            "--latest=false", "--title", title, "--notes", notes, *assets,
        )
        return
    if not release["isDraft"]:
        raise ValueError(f"Published release {tag} is missing assets; publish a new version")
    expected = {path.name: path for path in assets}
    existing = {a["name"] for a in release["assets"]}
    if existing - expected.keys() or any(a["state"].lower() != "uploaded" for a in release["assets"]):
        raise ValueError(f"Draft {tag} has unexpected or unfinished assets; inspect the draft before retrying")
    missing = [path for path in assets if path.name not in existing]
    if not missing:
        return
    if existing and ARCHIVE_NAME in expected:
        with tempfile.TemporaryDirectory() as tmp:
            for name in existing:
                output("gh", "release", "download", tag, "-R", REPOSITORY, "--pattern", name, "--dir", tmp)
                expected[name] = Path(tmp) / name
            try:
                verify_detached(expected[ARCHIVE_NAME], expected[SIGNATURE_NAME], OFFICIAL)
            except SignatureError as exc:
                raise ValueError(
                    f"Draft {tag} contains an archive or signature that does not match the missing assets. "
                    "Recover the original signed set before retrying."
                ) from exc
    output("gh", "release", "upload", tag, "-R", REPOSITORY, *missing)


def _validate_spec_policy(spec: dict) -> None:
    for field in ("autoUpdate", "suppressUpdate"):
        if field in spec and type(spec[field]) is not bool:
            raise ValueError(f"Plugin {spec.get('id')!r} {field} must be a JSON boolean")


def _apply_spec_policy(entry: dict, spec: dict) -> dict:
    _validate_spec_policy(spec)
    updated = dict(entry)
    if spec.get("autoUpdate") is False:
        updated["autoUpdate"] = False
    else:
        updated.pop("autoUpdate", None)
    if spec.get("suppressUpdate") is True:
        updated["suppressUpdate"] = True
    else:
        updated.pop("suppressUpdate", None)
    return updated


def _read_nvr_go_version(source: Path) -> str:
    spec = json.loads((source / "adapters" / "nvr" / "spec.json").read_bytes())
    raw = str(spec["mibeeNvrBinary"]["sourceBuild"]["goVersion"]).strip()
    if not raw.startswith("go") or len(raw) <= 2:
        raise ValueError(f"Invalid NVR Go version: {raw!r}")
    return raw[2:]


def _read_songloft_go_version(source: Path) -> str:
    lock = json.loads((source / "upstreams.lock.json").read_bytes())
    raw = str(lock["releaseAssets"]["songloft"]["goToolchain"]).strip()
    if not raw.startswith("go") or len(raw) <= 2:
        raise ValueError(f"Invalid Songloft Go version: {raw!r}")
    return raw[2:]


def required_go_version(
    target: str,
    current_catalog: dict | None,
    *,
    source: Path = ROOT,
    rehearsal: bool = False,
    manifest_format: str = MANIFEST_FORMAT_COMPAT,
) -> str:
    if target not in {PLUGINS_TARGET, "nvr", "songloft"}:
        return ""
    selected = select_plugin_ids(target, current_catalog, source=source, manifest_format=manifest_format)
    current_by_id = {pkg["id"]: pkg for pkg in (current_catalog or {}).get("packages", [])}

    def _needs_build(pid: str) -> bool:
        if pid not in selected:
            return False
        old = current_by_id.get(pid)
        if rehearsal or old is None:
            return True
        return old["version"] != _load_plugin_spec(source, pid)["version"]

    need_nvr = _needs_build("nvr")
    need_songloft = _needs_build("songloft")
    if not need_nvr and not need_songloft:
        return ""
    if need_nvr and need_songloft:
        nvr_go = _read_nvr_go_version(source)
        songloft_go = _read_songloft_go_version(source)
        if nvr_go != songloft_go:
            raise ValueError(
                f"NVR ({nvr_go}) and Songloft ({songloft_go}) require different exact Go toolchains "
                "(GOTOOLCHAIN=local); release them separately."
            )
        return nvr_go
    return _read_nvr_go_version(source) if need_nvr else _read_songloft_go_version(source)


def _prepare_hub_stable_files(
    assets: Path,
    work: Path,
    stable_out: Path,
    version: str,
    key: Path,
    public_key: Path,
) -> None:
    publication.verify_bootstrap(assets, version, public_key)
    stable_work = work / "stable"
    stable_work.mkdir()
    shutil.copyfile(assets / publication.BOOTSTRAP, stable_work / publication.BOOTSTRAP)
    publication.prepare_stable_files(stable_work, version, key)
    stable_out.mkdir()
    for name in publication.STABLE_FILES:
        shutil.move(stable_work / name, stable_out / name)


def select_plugin_ids(
    target: str,
    current_catalog: dict | None,
    *,
    source: Path = ROOT,
    manifest_format: str = MANIFEST_FORMAT_COMPAT,
) -> list[str]:
    if manifest_format not in MANIFEST_FORMATS:
        raise ValueError(f"Unsupported catalog manifest format: {manifest_format!r}")
    if target != PLUGINS_TARGET:
        if target not in ALL_PLUGIN_IDS:
            raise ValueError(f"Unknown plugin target: {target!r}")
        if manifest_format == MANIFEST_FORMAT_DECLARATIVE and not (current_catalog or {}).get("packages"):
            raise ValueError(
                f"Cannot publish single plugin {target!r} before {publication.DECLARATIVE_CATALOG_REF} "
                f"is initialized; run target {PLUGINS_TARGET!r} with manifest_format={MANIFEST_FORMAT_DECLARATIVE!r} "
                "first so catalog-v2 contains all first-party plugins."
            )
        return [target]
    current_by_id = {pkg["id"]: pkg for pkg in (current_catalog or {}).get("packages", [])}
    selected: list[str] = []
    for pid in ALL_PLUGIN_IDS:
        spec = _load_plugin_spec(source, pid)
        _validate_spec_policy(spec)
        old = current_by_id.get(pid)
        if old is None:
            selected.append(pid)
            continue
        cmp = compare_semver(spec["version"], old["version"])
        if cmp < 0:
            raise ValueError(f"Plugin {pid} spec version {spec['version']} is older than catalog {old['version']}")
        if cmp > 0:
            selected.append(pid)
            continue
        if (
            bool(spec.get("autoUpdate", True)) != bool(old.get("autoUpdate", True))
            or bool(spec.get("suppressUpdate", False)) != bool(old.get("suppressUpdate", False))
        ):
            selected.append(pid)
    return selected


def select_obsolete_plugin_assets(
    asset_names: Sequence[str],
    active_by_id: dict[str, str],
    *,
    keep: int = PLUGINS_KEEP_VERSIONS,
) -> list[str]:
    """Return older .mihub assets to prune while keeping active and newest `keep` versions per plugin."""
    keep_count = max(keep, 1)
    grouped: dict[str, list[tuple[str, str]]] = {}
    for name in asset_names:
        match = _PLUGIN_ASSET_RE.fullmatch(name)
        if not match:
            continue
        pid, ver = match.group(1), match.group(2)
        if not PLUGIN_ID_RE.fullmatch(pid) or not SEMVER_RE.fullmatch(ver):
            continue
        grouped.setdefault(pid, []).append((name, ver))

    def _cmp_item(a: tuple[str, str], b: tuple[str, str]) -> int:
        res = compare_semver(a[1], b[1])
        if res != 0:
            return -res
        return -1 if a[0] < b[0] else (1 if a[0] > b[0] else 0)

    obsolete: list[str] = []
    for pid in sorted(grouped):
        items = sorted(grouped[pid], key=cmp_to_key(_cmp_item))
        kept: set[str] = set()
        active_name = active_by_id.get(pid)
        if active_name and any(name == active_name for name, _ in items):
            kept.add(active_name)
        for name, _ in items:
            if len(kept) >= keep_count:
                break
            kept.add(name)
        for name, _ in items:
            if name not in kept:
                obsolete.append(name)
    return sorted(obsolete)


def render_plugins_release_body(
    catalog_doc: dict,
    existing_body: str,
    updated_plugins: Sequence[dict],
    commit: str,
    *,
    source_root: Path = ROOT,
) -> str:
    commits_by_id: dict[str, str] = {}
    for match in _PLUGIN_ROW_COMMIT_RE.finditer(existing_body or ""):
        commits_by_id[match.group(1)] = match.group(2)
    for item in updated_plugins:
        if not item.get("policyOnly"):
            commits_by_id[item["id"]] = commit

    lines = [
        "第一方插件统一在此滚动发布，每款插件保留最近 2 个版本的 `.mihub` 附件。",
        "可在社区市场中直接安装或更新，也可下载对应 `.mihub` 后在市场菜单「自定义安装 → 手动安装」中选择文件。",
        "",
        "| 插件 | ID | 当前版本 | 附件 | 源码 | 许可说明 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for pkg in sorted(catalog_doc.get("packages", []), key=lambda p: p["id"]):
        pid = pkg["id"]
        ver = pkg["version"]
        name = str(pkg.get("name", pid)).replace("|", "\\|")
        asset_name = pkg.get("assetName") or f"{pid}-{ver}.mihub"
        pkg_commit = commits_by_id.get(pid)
        if pkg_commit:
            source_ref = pkg_commit
            source_link = f"[源码](https://github.com/{REPOSITORY}/tree/{pkg_commit}/adapters/{pid})"
        elif pkg.get("releaseTag") and pkg["releaseTag"] != PLUGINS_TAG:
            source_ref = pkg["releaseTag"]
            source_link = f"[源码](https://github.com/{REPOSITORY}/tree/{source_ref}/adapters/{pid})"
        else:
            source_ref = commit
            source_link = "—"
        if (source_root / "adapters" / pid / "licenses").is_dir():
            license_link = f"[许可](https://github.com/{REPOSITORY}/tree/{source_ref}/adapters/{pid}/licenses)"
        else:
            license_link = "—"
        lines.append(f"| {name} | `{pid}` | `{ver}` | `{asset_name}` | {source_link} | {license_link} |")

    if updated_plugins:
        notes_sections: list[str] = []
        for item in updated_plugins:
            if item.get("policyOnly"):
                continue
            pid = item["id"]
            ver = item["version"]
            label = item.get("name") or pid
            notes_file = source_root / "docs" / "releases" / f"plugin-{pid}-v{ver}.md"
            if notes_file.is_file():
                notes_sections.append(f"#### {label} (`{pid}` {ver})\n\n{notes_file.read_text(encoding='utf-8').strip()}")
        if notes_sections:
            lines.extend(["", "### 本次更新说明", "", *notes_sections])
    return "\n".join(lines) + "\n"


def _companion_url(tag: str) -> str:
    return f"https://github.com/{REPOSITORY}/releases/download/{tag}/{COMPANION_ZIP}"


def _verify_companion_manifest(manifest_path: Path, tag: str, mode: str) -> None:
    manifest = json.loads(manifest_path.read_bytes())
    if (manifest["version"], manifest["signingMode"], manifest["downloadUrl"]) != (
        COMPANION_VERSION, mode, _companion_url(tag)
    ):
        raise ValueError("Windows companion version, signing mode or download URL differs from the release")


def _write_attest_checksums(
    checksums_path: Path | None,
    output_dir: Path,
    subjects: Sequence[Path],
    *,
    rehearsal: bool,
) -> None:
    if checksums_path is None:
        return
    if checksums_path.resolve().is_relative_to(output_dir.resolve()):
        raise ValueError("Keep attestation checksums outside the staged output directory")
    if rehearsal or not subjects:
        checksums_path.unlink(missing_ok=True)
        return
    unique = {path.name: path for path in subjects}
    lines = [f"{sha256_digest(unique[name])}  {name}\n" for name in sorted(unique)]
    checksums_path.parent.mkdir(parents=True, exist_ok=True)
    checksums_path.write_bytes("".join(lines).encode("utf-8"))


def _compat_catalog_github_mirrors(work: Path, *, public_key: Path = OFFICIAL) -> list[str] | None:
    """Return signed githubMirrors from compat catalog (preserving explicit []), or None if unavailable."""
    compat_head = publication.branch_head(publication.CATALOG_REF, cwd=ROOT)
    if not compat_head:
        return None
    compat_dir = publication.export_index(compat_head, work / "compat-mirrors-ref", cwd=ROOT)
    compat_doc = _read_index(compat_dir, public_key, manifest_format=MANIFEST_FORMAT_COMPAT)
    if "githubMirrors" in compat_doc:
        return validate_github_mirrors(compat_doc["githubMirrors"])
    return None


def _assemble_plugins(args, commit: str, key: Path, public_key: Path, work: Path) -> None:
    manifest_format = getattr(args, "manifest_format", MANIFEST_FORMAT_COMPAT)
    plugins_tag, catalog_ref, _ = _plugin_channel_targets(manifest_format)
    attest_checksums = getattr(args, "attest_checksums", None)
    if attest_checksums is not None and attest_checksums.resolve().is_relative_to(args.output.resolve()):
        raise ValueError("Keep attestation checksums outside the staged output directory")
    head = publication.branch_head(catalog_ref, cwd=ROOT)
    current = publication.export_index(head, work / "raw", cwd=ROOT) if head else None
    current_doc = _read_index(current, OFFICIAL, manifest_format=manifest_format) if current else None
    selected_ids = select_plugin_ids(args.target, current_doc, source=ROOT, manifest_format=manifest_format)
    if not selected_ids:
        plan = {
            "tag": plugins_tag,
            "catalogRef": catalog_ref,
            "manifestFormat": manifest_format,
            "baseCatalog": head or "",
            "commit": commit,
            "plugins": [],
        }
        (args.output / "plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _write_attest_checksums(attest_checksums, args.output, [], rehearsal=args.rehearsal)
        print("No first-party plugins have pending version updates.")
        return

    assets = args.output / "assets"
    assets.mkdir(parents=True)
    current_by_id = {pkg["id"]: pkg for pkg in (current_doc or {}).get("packages", [])}
    previous = None if args.rehearsal else existing_release(plugins_tag)
    uploaded = {a["name"] for a in (previous or {}).get("assets", []) if a["state"].lower() == "uploaded"}
    items: list[tuple[dict, Path]] = []
    planned: list[dict] = []
    built_subjects: list[Path] = []
    for pid in selected_ids:
        spec = _load_plugin_spec(ROOT, pid)
        _validate_spec_policy(spec)
        version = spec["version"]
        channel = plugin_channel(ROOT, pid)
        asset_name = f"{pid}-{version}.mihub"
        asset_path = assets / asset_name
        old = current_by_id.get(pid)
        is_policy_only = (not args.rehearsal) and old is not None and old["version"] == version
        if is_policy_only:
            item_tag = old["releaseTag"]
            output("gh", "release", "download", item_tag, "--repo", REPOSITORY,
                   "--pattern", asset_name, "--dir", assets, "--clobber")
            entry, _ = entry_from_asset(
                asset_path, item_tag, public_key, old.get("channel") or channel, manifest_format=manifest_format
            )
        else:
            item_tag = plugins_tag
            if asset_name in uploaded:
                output("gh", "release", "download", plugins_tag, "--repo", REPOSITORY,
                       "--pattern", asset_name, "--dir", assets, "--clobber")
            else:
                built = work / f"plugin-{pid}"
                build_plugin_release(pid, plugins_tag, key, built,
                                     rclone_bin=args.rclone_bin, mibee_nvr_bin=args.mibee_nvr_bin,
                                     manifest_format=manifest_format)
                shutil.copyfile(built / asset_name, asset_path)
                built_subjects.append(asset_path)
            entry, _ = entry_from_asset(asset_path, plugins_tag, public_key, channel, manifest_format=manifest_format)
        entry = _apply_spec_policy(entry, spec)
        items.append((entry, asset_path))
        planned.append({
            "id": pid,
            "name": spec["name"],
            "version": version,
            "assetName": asset_name,
            "channel": entry["channel"],
            "releaseTag": item_tag,
            "policyOnly": is_policy_only,
        })

    tag_map = {item["id"]: item["releaseTag"] for item in planned}
    synced_mirrors = (
        _compat_catalog_github_mirrors(work, public_key=OFFICIAL)
        if manifest_format == MANIFEST_FORMAT_DECLARATIVE
        else None
    )
    catalog_current = publication.export_index(head, work / "catalog-base", cwd=ROOT) if (head and not args.rehearsal) else None
    if args.rehearsal and head:
        # In rehearsal mode, read the official catalog to verify the batch shape,
        # then sign a standalone rehearsal candidate using the ephemeral key.
        make_batch_candidate(
            current=None, items=items, tag=tag_map, public_key=public_key,
            signing_key=key, output=args.output / "catalog", manifest_format=manifest_format,
            github_mirrors=synced_mirrors,
        )
        verify_batch_candidate(
            current=None, candidate=args.output / "catalog",
            assets=[p for _, p in items], tag=tag_map, public_key=public_key, manifest_format=manifest_format,
            github_mirrors=synced_mirrors,
        )
    else:
        make_batch_candidate(
            current=catalog_current, items=items, tag=tag_map, public_key=public_key,
            signing_key=key, output=args.output / "catalog", manifest_format=manifest_format,
            github_mirrors=synced_mirrors,
        )
        verify_batch_candidate(
            current=catalog_current, candidate=args.output / "catalog",
            assets=[p for _, p in items], tag=tag_map, public_key=public_key, manifest_format=manifest_format,
            github_mirrors=synced_mirrors,
        )

    plan = {
        "tag": plugins_tag,
        "catalogRef": catalog_ref,
        "manifestFormat": manifest_format,
        "baseCatalog": head or "",
        "commit": commit,
        "plugins": planned,
    }
    (args.output / "plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _write_attest_checksums(attest_checksums, args.output, built_subjects, rehearsal=args.rehearsal)
    mode = "ci-ephemeral-test-key" if args.rehearsal else "release-key"
    print(f"Verified {plugins_tag} ({len(planned)} plugin(s), {manifest_format}, {mode})")




def assemble(args, commit: str, work: Path) -> None:
    from scripts import actions_release_publish

    actions_release_publish.assemble(args, commit, work, deps=sys.modules[__name__])


def _publish_plugins(*args, **kwargs) -> None:
    from scripts import actions_release_publish

    actions_release_publish._publish_plugins(sys.modules[__name__], *args, **kwargs)


def publish(*args, **kwargs) -> None:
    from scripts import actions_release_publish

    actions_release_publish.publish(sys.modules[__name__], *args, **kwargs)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("assemble")
    prepare.add_argument("--signing-key", type=Path, required=True)
    prepare.add_argument("--companion-zip", type=Path)
    prepare.add_argument("--rclone-bin", type=Path)
    prepare.add_argument("--mibee-nvr-bin", type=Path)
    prepare.add_argument("--attest-checksums", type=Path)
    prepare.add_argument("--rehearsal", action="store_true")
    post = commands.add_parser("publish")
    go_ver = commands.add_parser("go-version")
    go_ver.add_argument("--rehearsal", action="store_true")
    for cmd in (prepare, post):
        cmd.add_argument("--output", type=Path, required=True)
    for cmd in (prepare, post, go_ver):
        cmd.add_argument("--target", required=True, choices=ALL_TARGETS)
        cmd.add_argument(
            "--manifest-format",
            choices=MANIFEST_FORMATS,
            default=MANIFEST_FORMAT_COMPAT,
            help="Plugin catalog manifest format: compat (refs/heads/catalog) or declarative (refs/heads/catalog-v2)",
        )
    args = parser.parse_args()
    commit = os.environ["GITHUB_SHA"]
    if os.environ["GITHUB_REPOSITORY"] != REPOSITORY or git(ROOT, "rev-parse", "HEAD") != commit:
        raise ValueError("The checkout does not match the selected release source")
    with tempfile.TemporaryDirectory() as tmp:
        if args.command == "go-version":
            _, catalog_ref, _ = _plugin_channel_targets(args.manifest_format)
            head = publication.branch_head(catalog_ref, cwd=ROOT)
            current_doc = (
                _read_index(
                    publication.export_index(head, Path(tmp) / "raw", cwd=ROOT),
                    OFFICIAL,
                    manifest_format=args.manifest_format,
                )
                if head
                else None
            )
            print(
                required_go_version(
                    args.target,
                    current_doc,
                    source=ROOT,
                    rehearsal=args.rehearsal,
                    manifest_format=args.manifest_format,
                )
            )
        elif args.command == "assemble":
            assemble(args, commit, Path(tmp))
        else:
            publish(args.target, commit, args.output, Path(tmp), manifest_format=args.manifest_format)


if __name__ == "__main__":
    main()
