#!/usr/bin/env python3
"""Check documentation links, heading anchors, metadata sync, and acceptance-log hygiene."""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
import urllib.parse
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
VALIDATION_REL = Path("docs/VALIDATION.md")
HANDOFF_REL = Path("docs/HANDOFF.md")
ROADMAP_REL = Path("docs/ROADMAP.md")
DEPLOYMENT_REL = Path("docs/DEPLOYMENT.md")
SECURITY_REL = Path("docs/SECURITY_ARCHITECTURE.md")
UPSTREAMS_REL = Path("docs/UPSTREAMS.md")
README_REL = Path("README.md")
COVERAGE_HEADING = "### RP05 实机覆盖与边界"
PERSISTENCE_HEADING = "## 各插件持久化边界与升级注意"
MAX_INTRO_PROSE_LINES = 2

EXCLUDED_DIR_NAMES = frozenset({".git", "node_modules", "artifacts", "__pycache__", ".venv", "venv"})

FORBIDDEN_REF_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PR # reference", re.compile(r"(?<![A-Za-z0-9_/.-])PR\s*#\d+\b", re.IGNORECASE)),
    ("/pull/ URL", re.compile(r"/pull/\d+\b")),
    ("/commit/ URL", re.compile(r"/commit/[0-9a-fA-F]{7,40}\b")),
)

BARE_VERSION_RE = re.compile(r"^v?\d+(?:\.\d+)+$", re.IGNORECASE)
SECTION_END_HEADING_RE = re.compile(r"^#{1,3}\s+")
H2_SECTION_END_RE = re.compile(r"^#{1,2}\s+")
SUBHEADING_RE = re.compile(r"^#{4,6}\s+")
ATX_HEADING_RE = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$")
FENCE_RE = re.compile(r"^(`{3,}|~{3,})")
INLINE_CODE_RE = re.compile(r"`[^`]*`")
LINK_RE = re.compile(r"(!?)\[[^\]]+\]\(([^)]+)\)")
HTML_TAG_RE = re.compile(r"<[^>]+>")
MD_LINK_INLINE_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
HR_RE = re.compile(r"^---+\s*$")
LIST_ITEM_RE = re.compile(r"^(?:[-*+]\s+|\d+\.\s+)")
SEPARATOR_CELL_RE = re.compile(r"^:?-{3,}:?$")

COUNT_TOKEN = r"(\d+|[一二两三四五六七八九十]+)"
CHINESE_DIGITS = {
    "零": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}


def _parse_count(token: str) -> int | None:
    token = token.strip()
    if not token:
        return None
    if token.isdigit():
        return int(token)
    if token == "十":
        return 10
    if "十" in token:
        tens_part, ones_part = token.split("十", 1)
        tens = 1 if not tens_part else CHINESE_DIGITS.get(tens_part)
        ones = 0 if not ones_part else CHINESE_DIGITS.get(ones_part)
        if tens is None or ones is None:
            return None
        return tens * 10 + ones
    if len(token) == 1 and token in CHINESE_DIGITS:
        return CHINESE_DIGITS[token]
    return None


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


def _extract_heading_slugs(path: Path) -> set[str]:
    slugs: set[str] = set()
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
        match = ATX_HEADING_RE.match(line)
        if not match:
            continue
        base = _github_heading_slug(match.group(1))
        if not base:
            continue
        if base in counts:
            counts[base] += 1
            slugs.add(f"{base}-{counts[base]}")
        else:
            counts[base] = 0
            slugs.add(base)
    return slugs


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
    slug_cache: dict[Path, set[str]] = {}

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

            scrubbed = INLINE_CODE_RE.sub("", line)
            for match in LINK_RE.finditer(scrubbed):
                is_image = bool(match.group(1))
                raw_target = match.group(2).strip()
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
                        if resolved not in slug_cache:
                            slug_cache[resolved] = _extract_heading_slugs(resolved)
                        decoded_anchor = urllib.parse.unquote(anchor).strip()
                        slugs = slug_cache[resolved]
                        if decoded_anchor not in slugs and decoded_anchor.lower() not in slugs:
                            try:
                                target_rel = resolved.relative_to(repo_root).as_posix()
                            except ValueError:
                                target_rel = str(resolved)
                            errors.append(
                                f"{rel_md}:{lineno}: broken anchor '#{decoded_anchor}' in '{raw_target}' (not found in {target_rel})"
                            )
    return errors


def _extract_section_table_first_cells(
    lines: list[str], heading: str, end_re: re.Pattern[str]
) -> list[str] | None:
    try:
        start_idx = next(idx for idx, line in enumerate(lines) if line.strip() == heading)
    except StopIteration:
        return None
    table_rows: list[str] = []
    for idx in range(start_idx + 1, len(lines)):
        stripped = lines[idx].strip()
        if end_re.match(stripped):
            break
        if stripped.startswith("|"):
            table_rows.append(stripped)
        elif table_rows:
            break
    if len(table_rows) < 3 or not _is_table_separator(table_rows[1]):
        return []
    return [_extract_first_cell(row) for row in table_rows[2:]]


def _check_count_pattern(
    rel_path: Path,
    text: str,
    pattern: str,
    expected: int,
    description: str,
    *,
    required: bool = True,
) -> list[str]:
    matches = list(re.finditer(pattern, text))
    if not matches:
        if required:
            return [
                f"{rel_path.as_posix()}: missing {description} count (expected {expected})"
            ]
        return []
    errors: list[str] = []
    for match in matches:
        found = _parse_count(match.group(1))
        if found != expected:
            lineno = text.count("\n", 0, match.start()) + 1
            errors.append(
                f"{rel_path.as_posix()}:{lineno}: {description} count is {match.group(1)} (parsed {found}), expected {expected}"
            )
    return errors


def _check_repo_metadata(repo_root: Path) -> list[str]:
    errors: list[str] = []

    def _read_doc(rel: Path) -> str | None:
        path = repo_root / rel
        if not path.is_file():
            errors.append(f"{rel.as_posix()}: required file does not exist")
            return None
        return path.read_text(encoding="utf-8")

    doc_cache: dict[Path, str | None] = {}

    def _get_doc(rel: Path) -> str | None:
        if rel not in doc_cache:
            doc_cache[rel] = _read_doc(rel)
        return doc_cache[rel]

    version_file = repo_root / "hub" / "VERSION"
    if version_file.is_file():
        hub_version = version_file.read_text(encoding="utf-8").strip()
        if hub_version:
            handoff_text = _get_doc(HANDOFF_REL)
            if handoff_text is not None:
                if f"v{hub_version}" not in handoff_text:
                    errors.append(
                        f"{HANDOFF_REL.as_posix()}: stale Hub version (expected 'v{hub_version}' matching hub/VERSION)"
                    )
                if f"releases/v{hub_version}.md" not in handoff_text:
                    errors.append(
                        f"{HANDOFF_REL.as_posix()}: missing release notes link 'releases/v{hub_version}.md'"
                    )

            roadmap_text = _get_doc(ROADMAP_REL)
            if roadmap_text is not None and f"v{hub_version}" not in roadmap_text:
                errors.append(
                    f"{ROADMAP_REL.as_posix()}: stale Hub version (expected 'v{hub_version}' matching hub/VERSION)"
                )

            deployment_text = _get_doc(DEPLOYMENT_REL)
            if deployment_text is not None:
                if f"v{hub_version}.md" not in deployment_text:
                    errors.append(
                        f"{DEPLOYMENT_REL.as_posix()}: stale Hub release note example (expected 'v{hub_version}.md')"
                    )
                sdk_release_note = repo_root / "docs" / "releases" / f"sdk-v{hub_version}.md"
                if sdk_release_note.is_file() and f"sdk-v{hub_version}.md" not in deployment_text:
                    errors.append(
                        f"{DEPLOYMENT_REL.as_posix()}: stale SDK release note example (expected 'sdk-v{hub_version}.md')"
                    )

    adapters_dir = repo_root / "adapters"
    spec_files = sorted(adapters_dir.glob("*/spec.json")) if adapters_dir.is_dir() else []
    if spec_files:
        plugin_ids: list[str] = []
        for spec_path in spec_files:
            try:
                spec_data = json.loads(spec_path.read_text(encoding="utf-8"))
                pid = str(spec_data.get("id") or spec_path.parent.name).strip()
            except (OSError, json.JSONDecodeError):
                pid = spec_path.parent.name
            if pid:
                plugin_ids.append(pid)
        plugin_ids = sorted(set(plugin_ids))
        plugin_count = len(plugin_ids)

        handoff_text = _get_doc(HANDOFF_REL)
        if handoff_text is not None:
            errors.extend(
                _check_count_pattern(
                    HANDOFF_REL,
                    handoff_text,
                    rf"全部\s*{COUNT_TOKEN}\s*款第一方",
                    plugin_count,
                    "published first-party plugin",
                )
            )

        roadmap_text = _get_doc(ROADMAP_REL)
        if roadmap_text is not None:
            errors.extend(
                _check_count_pattern(
                    ROADMAP_REL,
                    roadmap_text,
                    rf"{COUNT_TOKEN}\s*款第一方业务插件",
                    plugin_count,
                    "first-party business plugin",
                )
            )

        validation_text = _get_doc(VALIDATION_REL)
        if validation_text is not None:
            val_cells = _extract_section_table_first_cells(
                validation_text.splitlines(), COVERAGE_HEADING, SECTION_END_HEADING_RE
            )
            if val_cells is not None:
                joined_cells = "\n".join(val_cells)
                for pid in plugin_ids:
                    if not re.search(
                        rf"(?<![A-Za-z0-9_-]){re.escape(pid)}(?![A-Za-z0-9_-])",
                        joined_cells,
                        re.IGNORECASE,
                    ):
                        errors.append(
                            f"{VALIDATION_REL.as_posix()}: RP05 coverage table is missing plugin '{pid}'"
                        )

        deployment_text = _get_doc(DEPLOYMENT_REL)
        if deployment_text is not None:
            dep_cells = _extract_section_table_first_cells(
                deployment_text.splitlines(), PERSISTENCE_HEADING, H2_SECTION_END_RE
            )
            if dep_cells is None:
                errors.append(
                    f"{DEPLOYMENT_REL.as_posix()}: missing required heading '{PERSISTENCE_HEADING}'"
                )
            else:
                joined_cells = "\n".join(dep_cells)
                for pid in plugin_ids:
                    if not re.search(
                        rf"(?<![A-Za-z0-9_-]){re.escape(pid)}(?![A-Za-z0-9_-])",
                        joined_cells,
                        re.IGNORECASE,
                    ):
                        errors.append(
                            f"{DEPLOYMENT_REL.as_posix()}: persistence table is missing plugin '{pid}'"
                        )

        security_text = _get_doc(SECURITY_REL)
        if security_text is not None:
            errors.extend(
                _check_count_pattern(
                    SECURITY_REL,
                    security_text,
                    rf"{COUNT_TOKEN}\s*款业务插件",
                    plugin_count,
                    "business plugin",
                )
            )

        upstreams_text = _get_doc(UPSTREAMS_REL)
        if upstreams_text is not None:
            errors.extend(
                _check_count_pattern(
                    UPSTREAMS_REL,
                    upstreams_text,
                    rf"{COUNT_TOKEN}\s*款插件",
                    plugin_count,
                    "plugin icon",
                )
            )
            errors.extend(
                _check_count_pattern(
                    UPSTREAMS_REL,
                    upstreams_text,
                    rf"共使用\s*{COUNT_TOKEN}\s*枚",
                    plugin_count + 1,
                    "PNG icon",
                )
            )

        readme_text = _get_doc(README_REL)
        if readme_text is not None:
            errors.extend(
                _check_count_pattern(
                    README_REL,
                    readme_text,
                    rf"内置的\s*{COUNT_TOKEN}\s*款",
                    plugin_count,
                    "built-in plugin",
                    required=False,
                )
            )
            errors.extend(
                _check_count_pattern(
                    README_REL,
                    readme_text,
                    rf"目录包含\s*{COUNT_TOKEN}\s*款",
                    plugin_count,
                    "catalog plugin",
                    required=False,
                )
            )
            for pid in plugin_ids:
                if f"`{pid}`" not in readme_text:
                    errors.append(
                        f"{README_REL.as_posix()}: plugin table is missing plugin '`{pid}`'"
                    )

    icons_dir = repo_root / "assets" / "icons"
    svg_files = sorted(icons_dir.glob("*.svg")) if icons_dir.is_dir() else []
    if svg_files:
        svg_count = len(svg_files)
        upstreams_text = _get_doc(UPSTREAMS_REL)
        if upstreams_text is not None:
            errors.extend(
                _check_count_pattern(
                    UPSTREAMS_REL,
                    upstreams_text,
                    rf"{COUNT_TOKEN}\s*枚原创\s*SVG",
                    svg_count,
                    "original SVG",
                )
            )
            for svg_path in svg_files:
                expected_ref = f"assets/icons/{svg_path.name}"
                if expected_ref not in upstreams_text:
                    errors.append(
                        f"{UPSTREAMS_REL.as_posix()}: icon table is missing SVG reference '{expected_ref}'"
                    )

        readme_text = _get_doc(README_REL)
        if readme_text is not None:
            errors.extend(
                _check_count_pattern(
                    README_REL,
                    readme_text,
                    rf"{COUNT_TOKEN}\s*枚自绘图标",
                    svg_count,
                    "original icon",
                )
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
    errors.extend(_check_repo_metadata(repo_root))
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
