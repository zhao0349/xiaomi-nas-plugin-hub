#!/usr/bin/env python3
"""Check documentation links, heading anchors, and acceptance-log hygiene."""

from __future__ import annotations

import argparse
import re
import sys
import unicodedata
import urllib.parse
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
VALIDATION_REL = Path("docs/VALIDATION.md")
HANDOFF_REL = Path("docs/HANDOFF.md")
SDK_VERSION_REL = Path("plugin_sdk/VERSION")
EXTENSION_DEV_REL = Path("docs/EXTENSION_DEVELOPMENT.md")
DEPLOYMENT_REL = Path("docs/DEPLOYMENT.md")
ALLOWED_HISTORICAL_SDK_VERSIONS = frozenset({"1.6.1"})
COVERAGE_HEADING = "### RP05 实机覆盖与边界"
MAX_INTRO_PROSE_LINES = 2

EXCLUDED_DIR_NAMES = frozenset({".git", "node_modules", "artifacts", "__pycache__", ".venv", "venv"})

FORBIDDEN_REF_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PR # reference", re.compile(r"(?<![A-Za-z0-9_/.-])PR\s*#\d+\b", re.IGNORECASE)),
    ("/pull/ URL", re.compile(r"/pull/\d+\b")),
    ("/commit/ URL", re.compile(r"/commit/[0-9a-fA-F]{7,40}\b")),
)

BARE_VERSION_RE = re.compile(r"^v?\d+(?:\.\d+)+$", re.IGNORECASE)
SDK_SEMVER_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}$")
SDK_DOWNLOAD_CMD_RE = re.compile(r"\bdownload_plugin_sdk\.py\s+(\d+\.\d+\.\d+)\b")
SDK_EXPECTED_OUTPUT_RE = re.compile(r"只输出\s*`(\d+\.\d+\.\d+)`")
SDK_WORKFLOW_PIN_RE = re.compile(r"publish-extension\.yml@sdk-v(\d+\.\d+\.\d+)\b")
SDK_WORKFLOW_INPUT_RE = re.compile(
    r"(?:`sdk_version`\s*为\s*`|sdk_version\s*:\s*)['\"](\d+\.\d+\.\d+)['\"]"
)
SDK_TAG_FETCH_RE = re.compile(r"refs/tags/sdk-v(\d+\.\d+\.\d+)\b")
SDK_TAG_REF_RE = re.compile(r"\bsdk-v(\d+\.\d+\.\d+)\b")
SECTION_END_HEADING_RE = re.compile(r"^#{1,3}\s+")
SUBHEADING_RE = re.compile(r"^#{4,6}\s+")
ATX_HEADING_RE = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$")
FENCE_RE = re.compile(r"^(`{3,}|~{3,})")
INLINE_CODE_RE = re.compile(r"(`+)(?!`).*?\1")
LINK_OR_CODE_RE = re.compile(
    r"(?P<code>(`+)(?!`).*?\2)"
    r"|(?P<bang>!?)\[(?P<label>(?:`[^`]*`|[^`\[\]])+)\]\((?P<target>[^)]+)\)"
)
HTML_TAG_RE = re.compile(r"<[^>]+>")
HTML_ID_RE = re.compile(
    r"""<[A-Za-z][^>]*\bid\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s"'=<>`]+))""",
    re.IGNORECASE,
)
HTML_A_NAME_RE = re.compile(
    r"""<a\b[^>]*\bname\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s"'=<>`]+))""",
    re.IGNORECASE,
)
MD_LINK_INLINE_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
HR_RE = re.compile(r"^---+\s*$")
LIST_ITEM_RE = re.compile(r"^(?:[-*+]\s+|\d+\.\s+)")
SEPARATOR_CELL_RE = re.compile(r"^:?-{3,}:?$")


def _github_heading_slug(heading: str) -> str:
    text = MD_LINK_INLINE_RE.sub(r"\1", heading)
    text = HTML_TAG_RE.sub("", text)
    text = text.replace("`", "")
    text = re.sub(r"[*_~]", "", text)
    text = text.strip().lower()
    out: list[str] = []
    for ch in text:
        if ch in (" ", "-"):
            out.append("-")
        elif ch == "_":
            out.append("_")
        elif unicodedata.category(ch)[0] in ("L", "N"):
            out.append(ch)
    return "".join(out)


def _extract_anchors(path: Path) -> set[str]:
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    fence_char = ""
    fence_len = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        fence_match = FENCE_RE.match(stripped)
        if fence_match:
            marker = fence_match.group(1)
            if not fence_char:
                fence_char, fence_len = marker[0], len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                fence_char, fence_len = "", 0
            continue
        if fence_char:
            continue

        scrubbed = INLINE_CODE_RE.sub("", line)
        for pattern in (HTML_ID_RE, HTML_A_NAME_RE):
            for html_match in pattern.finditer(scrubbed):
                custom_id = next((g for g in html_match.groups() if g), "").strip()
                if custom_id:
                    anchors.add(custom_id)
                    anchors.add(custom_id.lower())

        match = ATX_HEADING_RE.match(line)
        if not match:
            continue
        base = _github_heading_slug(match.group(1))
        if not base:
            continue
        if base in counts:
            counts[base] += 1
            anchors.add(f"{base}-{counts[base]}")
        else:
            counts[base] = 0
            anchors.add(base)
    return anchors


def _iter_markdown_files(repo_root: Path) -> list[Path]:
    result: list[Path] = []
    for md in sorted(repo_root.rglob("*.md")):
        rel_parts = md.relative_to(repo_root).parts
        if any(part in EXCLUDED_DIR_NAMES for part in rel_parts):
            continue
        result.append(md)
    return result


def _check_markdown_links_and_anchors(repo_root: Path) -> list[str]:
    errors: list[str] = []
    anchor_cache: dict[Path, set[str]] = {}

    for md in _iter_markdown_files(repo_root):
        rel_md = md.relative_to(repo_root).as_posix()
        fence_char = ""
        fence_len = 0
        for lineno, line in enumerate(md.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            fence_match = FENCE_RE.match(stripped)
            if fence_match:
                marker = fence_match.group(1)
                if not fence_char:
                    fence_char, fence_len = marker[0], len(marker)
                elif marker[0] == fence_char and len(marker) >= fence_len:
                    fence_char, fence_len = "", 0
                continue
            if fence_char:
                continue

            for match in LINK_OR_CODE_RE.finditer(line):
                if match.group("code") is not None:
                    continue
                is_image = bool(match.group("bang"))
                raw_target = match.group("target").strip()
                if not raw_target:
                    continue
                if raw_target.startswith("<") and ">" in raw_target:
                    raw_target = raw_target[1 : raw_target.index(">")].strip()
                else:
                    raw_target = raw_target.split()[0]
                if raw_target.startswith(("http://", "https://", "mailto:", "tel:", "data:")):
                    continue

                path_part, has_hash, anchor = raw_target.partition("#")
                if path_part:
                    resolved = (md.parent / urllib.parse.unquote(path_part)).resolve()
                else:
                    resolved = md.resolve()

                if not resolved.exists():
                    errors.append(
                        f"{rel_md}:{lineno}: broken relative link '{raw_target}' -> {resolved}"
                    )
                    continue

                if not is_image and has_hash and anchor:
                    if resolved.is_file() and resolved.suffix.lower() == ".md":
                        if resolved not in anchor_cache:
                            anchor_cache[resolved] = _extract_anchors(resolved)
                        decoded_anchor = urllib.parse.unquote(anchor).strip()
                        anchors = anchor_cache[resolved]
                        if decoded_anchor not in anchors and decoded_anchor.lower() not in anchors:
                            try:
                                target_rel = resolved.relative_to(repo_root).as_posix()
                            except ValueError:
                                target_rel = str(resolved)
                            errors.append(
                                f"{rel_md}:{lineno}: broken anchor '#{decoded_anchor}' in '{raw_target}' (not found in {target_rel})"
                            )
    return errors


def _scan_forbidden_refs(rel_path: Path, lines: list[str]) -> list[str]:
    errors: list[str] = []
    for lineno, line in enumerate(lines, start=1):
        for label, pattern in FORBIDDEN_REF_PATTERNS:
            match = pattern.search(line)
            if match:
                errors.append(
                    f"{rel_path.as_posix()}:{lineno}: forbidden {label} ({match.group(0)})"
                )
    return errors


def _is_table_separator(line: str) -> bool:
    stripped = line.strip()
    if not stripped.startswith("|"):
        return False
    cells = [cell.strip() for cell in stripped.strip("|").split("|")]
    return bool(cells) and all(SEPARATOR_CELL_RE.fullmatch(cell) for cell in cells)


def _extract_first_cell(line: str) -> str:
    cells = line.strip().strip("|").split("|")
    return cells[0].strip().strip("*`").strip() if cells else ""


def _check_validation_coverage_section(lines: list[str]) -> list[str]:
    rel = VALIDATION_REL.as_posix()
    try:
        start_idx = next(
            idx for idx, line in enumerate(lines) if line.strip() == COVERAGE_HEADING
        )
    except StopIteration:
        return [f"{rel}: missing required heading '{COVERAGE_HEADING}'"]

    section_lines: list[tuple[int, str]] = []
    for idx in range(start_idx + 1, len(lines)):
        raw = lines[idx]
        if SECTION_END_HEADING_RE.match(raw.strip()):
            break
        section_lines.append((idx + 1, raw))

    errors: list[str] = []
    intro_prose_count = 0
    table_lines: list[tuple[int, str]] = []
    in_table = False
    table_closed = False

    for lineno, raw in section_lines:
        stripped = raw.strip()
        if not stripped:
            if in_table:
                in_table = False
                table_closed = True
            continue

        if HR_RE.match(stripped):
            if in_table:
                in_table = False
                table_closed = True
            continue

        if table_closed:
            errors.append(
                f"{rel}:{lineno}: trailing prose, list, subheading, or extra table is not allowed after the RP05 coverage table"
            )
            break

        if stripped.startswith("|"):
            in_table = True
            table_lines.append((lineno, stripped))
            continue

        if in_table:
            errors.append(
                f"{rel}:{lineno}: trailing non-table content is not allowed immediately after the RP05 coverage table"
            )
            break

        if SUBHEADING_RE.match(stripped):
            errors.append(
                f"{rel}:{lineno}: subheadings are not allowed inside '{COVERAGE_HEADING}'"
            )
            continue

        if stripped.startswith(">"):
            continue

        if LIST_ITEM_RE.match(stripped):
            errors.append(
                f"{rel}:{lineno}: list items are not allowed inside '{COVERAGE_HEADING}'"
            )
            continue

        intro_prose_count += 1
        if intro_prose_count > MAX_INTRO_PROSE_LINES:
            errors.append(
                f"{rel}:{lineno}: at most {MAX_INTRO_PROSE_LINES} intro lines allowed before the RP05 coverage table"
            )

    if len(table_lines) < 3 or not _is_table_separator(table_lines[1][1]):
        errors.append(
            f"{rel}: '{COVERAGE_HEADING}' must contain a single Markdown table with header, separator, and at least one data row"
        )
        return errors

    seen_keys: set[str] = set()
    for lineno, row in table_lines[2:]:
        key = _extract_first_cell(row)
        if not key:
            errors.append(f"{rel}:{lineno}: RP05 coverage table first column must not be empty")
            continue
        if BARE_VERSION_RE.fullmatch(key):
            errors.append(
                f"{rel}:{lineno}: RP05 coverage table must key rows by capability domain, not bare version '{key}'"
            )
        if key in seen_keys:
            errors.append(
                f"{rel}:{lineno}: duplicate capability row '{key}' in RP05 coverage table"
            )
        seen_keys.add(key)

    return errors


def _check_sdk_release_docs(repo_root: Path) -> list[str]:
    version_path = repo_root / SDK_VERSION_REL
    if not version_path.is_file():
        return []

    errors: list[str] = []
    version = version_path.read_text(encoding="ascii").strip()
    if not SDK_SEMVER_RE.fullmatch(version):
        return [f"{SDK_VERSION_REL.as_posix()}: invalid SDK version '{version}'"]

    notes_rel = Path("docs/releases") / f"sdk-v{version}.md"
    notes_path = repo_root / notes_rel
    if not notes_path.is_file():
        errors.append(
            f"{notes_rel.as_posix()}: missing release notes for plugin_sdk/VERSION {version}"
        )
    elif not notes_path.read_text(encoding="utf-8").strip():
        errors.append(
            f"{notes_rel.as_posix()}: release notes for plugin_sdk/VERSION {version} must not be empty"
        )

    for doc_rel in (EXTENSION_DEV_REL, DEPLOYMENT_REL):
        doc_path = repo_root / doc_rel
        if not doc_path.is_file():
            continue
        lines = doc_path.read_text(encoding="utf-8").splitlines()
        rel_str = doc_rel.as_posix()
        download_versions: list[tuple[int, str]] = []
        for lineno, line in enumerate(lines, start=1):
            for match in SDK_DOWNLOAD_CMD_RE.finditer(line):
                ver = match.group(1)
                download_versions.append((lineno, ver))
                if ver != version and ver not in ALLOWED_HISTORICAL_SDK_VERSIONS:
                    errors.append(
                        f"{rel_str}:{lineno}: SDK download command pins '{ver}', expected '{version}'"
                    )
            for match in SDK_EXPECTED_OUTPUT_RE.finditer(line):
                ver = match.group(1)
                if ver != version:
                    errors.append(
                        f"{rel_str}:{lineno}: expected SDK version output '{ver}' does not match '{version}'"
                    )
            for match in SDK_WORKFLOW_PIN_RE.finditer(line):
                ver = match.group(1)
                if ver != version:
                    errors.append(
                        f"{rel_str}:{lineno}: reusable workflow pin 'sdk-v{ver}' does not match 'sdk-v{version}'"
                    )
            for match in SDK_WORKFLOW_INPUT_RE.finditer(line):
                ver = match.group(1)
                if ver != version:
                    errors.append(
                        f"{rel_str}:{lineno}: workflow sdk_version '{ver}' does not match '{version}'"
                    )
            for match in SDK_TAG_FETCH_RE.finditer(line):
                ver = match.group(1)
                if ver != version:
                    errors.append(
                        f"{rel_str}:{lineno}: SDK tag fetch 'refs/tags/sdk-v{ver}' does not match 'refs/tags/sdk-v{version}'"
                    )
            for match in SDK_TAG_REF_RE.finditer(line):
                ver = match.group(1)
                if ver != version and ver not in ALLOWED_HISTORICAL_SDK_VERSIONS:
                    if not SDK_WORKFLOW_PIN_RE.search(line) and not SDK_TAG_FETCH_RE.search(line):
                        errors.append(
                            f"{rel_str}:{lineno}: SDK tag reference 'sdk-v{ver}' does not match 'sdk-v{version}'"
                        )
        if download_versions and not any(ver == version for _, ver in download_versions):
            errors.append(
                f"{rel_str}: missing current SDK download command for '{version}'"
            )

    return errors


def check_docs_hygiene(repo_root: Path = REPO_ROOT) -> list[str]:
    errors: list[str] = []
    for rel in (VALIDATION_REL, HANDOFF_REL):
        target = repo_root / rel
        if not target.is_file():
            errors.append(f"{rel.as_posix()}: required file does not exist")
            continue
        lines = target.read_text(encoding="utf-8").splitlines()
        errors.extend(_scan_forbidden_refs(rel, lines))
        if rel == VALIDATION_REL:
            errors.extend(_check_validation_coverage_section(lines))
    errors.extend(_check_markdown_links_and_anchors(repo_root))
    errors.extend(_check_sdk_release_docs(repo_root))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root to inspect (defaults to workspace root).",
    )
    args = parser.parse_args(argv)
    errors = check_docs_hygiene(args.root.resolve())
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1
    print("Docs hygiene checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
