#!/usr/bin/env python3
"""Check docs/VALIDATION.md, docs/HANDOFF.md, and AGENTS.md for documentation hygiene regressions."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
AGENTS_REL = Path("AGENTS.md")
VALIDATION_REL = Path("docs/VALIDATION.md")
HANDOFF_REL = Path("docs/HANDOFF.md")
COVERAGE_HEADING = "### RP05 实机覆盖与边界"
MAX_INTRO_PROSE_LINES = 2
REQUIRED_AGENTS_COMMANDS: tuple[str, ...] = (
    "unittest discover -s tests",
    "test_frontend_build_gate.py",
    "npm run test:demo",
    "scripts/check_docs_hygiene.py",
    "git diff --check",
)

FORBIDDEN_REF_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PR # reference", re.compile(r"(?<![A-Za-z0-9_/.-])PR\s*#\d+\b", re.IGNORECASE)),
    ("/pull/ URL", re.compile(r"/pull/\d+\b")),
    ("/commit/ URL", re.compile(r"/commit/[0-9a-fA-F]{7,40}\b")),
)

BARE_VERSION_RE = re.compile(r"^v?\d+(?:\.\d+)+$", re.IGNORECASE)
SECTION_END_HEADING_RE = re.compile(r"^#{1,3}\s+")
SUBHEADING_RE = re.compile(r"^#{4,6}\s+")
HR_RE = re.compile(r"^---+\s*$")
LIST_ITEM_RE = re.compile(r"^(?:[-*+]\s+|\d+\.\s+)")
SEPARATOR_CELL_RE = re.compile(r"^:?-{3,}:?$")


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


def _check_agents_local_commands(text: str) -> list[str]:
    rel = AGENTS_REL.as_posix()
    return [
        f"{rel}: missing required local verification command '{command}'"
        for command in REQUIRED_AGENTS_COMMANDS
        if command not in text
    ]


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

    agents_target = repo_root / AGENTS_REL
    if not agents_target.is_file():
        errors.append(f"{AGENTS_REL.as_posix()}: required file does not exist")
    else:
        errors.extend(_check_agents_local_commands(agents_target.read_text(encoding="utf-8")))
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
