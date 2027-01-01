#!/usr/bin/env python3
"""Classify changed repository paths for CodeQL pull request language gating."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CODEQL_CONFIG_PATH = Path(".github/codeql/codeql-config.yml")

ALL_CODEQL_LANGUAGES: tuple[dict[str, str], ...] = (
    {"language": "python", "queries": "security-extended"},
    {"language": "actions", "queries": "security-extended"},
    {"language": "javascript-typescript", "queries": ""},
)

# Edits to the CodeQL workflow, CodeQL config, or this classifier always fail
# open to all three languages so security coverage is never silently narrowed.
FAIL_OPEN_FILES = frozenset(
    {
        ".github/workflows/codeql.yml",
        ".github/codeql/codeql-config.yml",
        "scripts/ci_classify_codeql_scope.py",
    }
)

PYTHON_EXTENSIONS = frozenset({".py", ".pyi"})
JS_TS_EXTENSIONS = frozenset(
    {
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".mjs",
        ".cjs",
        ".mts",
        ".cts",
        ".html",
        ".htm",
    }
)
ACTIONS_DIR_PREFIXES = (
    ".github/workflows/",
    ".github/actions/",
)


def _is_python_executable_name(token: str) -> bool:
    name = token.rsplit("/", 1)[-1].lower()
    if not name.startswith("python"):
        return False
    version = name[len("python") :]
    if not version:
        return True
    parts = version.split(".")
    return all(part.isascii() and part.isdigit() for part in parts)


def _normalize_rel_path(path: str) -> str:
    normalized = path.strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.lstrip("/")


def _strip_yaml_scalar(value: str) -> str:
    text = value.strip()
    if not text:
        return ""
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        return text[1:-1]
    # Strip unquoted inline YAML comment ("pattern # comment").
    comment_idx = text.find(" #")
    if comment_idx != -1:
        text = text[:comment_idx].rstrip()
    return text


def load_paths_ignore(config_path: Path) -> tuple[str, ...]:
    """Read `paths-ignore` entries from `.github/codeql/codeql-config.yml`."""
    raw = config_path.read_text(encoding="utf-8")
    lines = raw.splitlines()
    patterns: list[str] = []
    in_paths_ignore = False
    section_indent = 0

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(line) - len(line.lstrip(" "))
        if not in_paths_ignore:
            if stripped.startswith("paths-ignore:"):
                in_paths_ignore = True
                section_indent = indent
                rest = stripped[len("paths-ignore:") :].strip()
                if rest.startswith("[") and rest.endswith("]"):
                    inner = rest[1:-1].strip()
                    if inner:
                        for item in inner.split(","):
                            cleaned = _strip_yaml_scalar(item)
                            if cleaned:
                                patterns.append(cleaned)
                    break
            continue

        if indent <= section_indent and not stripped.startswith("-"):
            break

        if stripped.startswith("-"):
            item_val = stripped[1:].strip()
            cleaned = _strip_yaml_scalar(item_val)
            if cleaned:
                patterns.append(cleaned)

    return tuple(patterns)


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    norm = _normalize_rel_path(pattern)
    if norm.endswith("/"):
        norm += "**"

    parts: list[str] = ["^"]
    i = 0
    n = len(norm)
    while i < n:
        if norm.startswith("/**/", i):
            parts.append("(?:/|/.+/)")
            i += 4
        elif i == 0 and norm.startswith("**/", i):
            parts.append("(?:.+/)?")
            i += 3
        elif norm.startswith("/**", i) and i + 3 == n:
            parts.append("/.*")
            i += 3
        elif norm.startswith("**", i):
            parts.append(".*")
            i += 2
        elif norm[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif norm[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(norm[i]))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def is_ignored_path(path: str, compiled_ignores: Iterable[re.Pattern[str]]) -> bool:
    norm = _normalize_rel_path(path)
    return any(regex.match(norm) is not None for regex in compiled_ignores)


def is_python_shebang_file(path: str, repo_root: Path = REPO_ROOT) -> bool:
    candidate = repo_root / _normalize_rel_path(path)
    if not candidate.is_file() or candidate.is_symlink():
        return False
    try:
        with candidate.open("rb") as handle:
            first_line = handle.readline(256)
    except OSError:
        return False
    if not first_line.startswith(b"#!"):
        return False
    tokens = first_line[2:].decode("utf-8", errors="replace").split()
    if not tokens:
        return False
    idx = 0
    if tokens[0].lower() == "/usr/bin/env":
        idx = 1
        while idx < len(tokens) and tokens[idx].startswith("-"):
            idx += 1
        if idx >= len(tokens):
            return False
    return _is_python_executable_name(tokens[idx])


def classify_path_languages(path: str, repo_root: Path = REPO_ROOT) -> set[str]:
    norm = _normalize_rel_path(path)
    if not norm:
        return set()

    languages: set[str] = set()
    suffix = Path(norm).suffix.lower()

    if norm.startswith(ACTIONS_DIR_PREFIXES):
        languages.add("actions")

    if suffix in PYTHON_EXTENSIONS or is_python_shebang_file(norm, repo_root=repo_root):
        languages.add("python")

    if suffix in JS_TS_EXTENSIONS:
        languages.add("javascript-typescript")

    return languages


def classify_codeql_languages(
    *,
    event_name: str,
    paths: Iterable[str] | None,
    config_path: Path | None = None,
    repo_root: Path = REPO_ROOT,
) -> list[dict[str, str]]:
    """Return the ordered CodeQL matrix entries required for this workflow run."""
    if event_name != "pull_request":
        return [dict(entry) for entry in ALL_CODEQL_LANGUAGES]

    if paths is None:
        return [dict(entry) for entry in ALL_CODEQL_LANGUAGES]

    normalized_paths = [_normalize_rel_path(p) for p in paths if _normalize_rel_path(p)]
    if not normalized_paths:
        return [dict(entry) for entry in ALL_CODEQL_LANGUAGES]

    if any(path in FAIL_OPEN_FILES for path in normalized_paths):
        return [dict(entry) for entry in ALL_CODEQL_LANGUAGES]

    resolved_config = config_path if config_path is not None else repo_root / DEFAULT_CODEQL_CONFIG_PATH
    try:
        ignore_patterns = load_paths_ignore(resolved_config)
        compiled_ignores = tuple(_glob_to_regex(pattern) for pattern in ignore_patterns)
    except OSError:
        return [dict(entry) for entry in ALL_CODEQL_LANGUAGES]

    matched_languages: set[str] = set()
    for path in normalized_paths:
        if is_ignored_path(path, compiled_ignores):
            continue
        matched_languages.update(classify_path_languages(path, repo_root=repo_root))

    return [
        dict(entry)
        for entry in ALL_CODEQL_LANGUAGES
        if entry["language"] in matched_languages
    ]


def main() -> int:
    event_name = os.environ["EVENT_NAME"]
    path_file = Path(os.environ["RUNNER_TEMP"]) / "codeql-changed-paths"

    paths: list[str] | None
    if not path_file.is_file():
        paths = None
    else:
        paths = [
            os.fsdecode(path)
            for path in path_file.read_bytes().split(b"\0")
            if path
        ]

    languages = classify_codeql_languages(
        event_name=event_name,
        paths=paths,
    )
    encoded = json.dumps(languages, separators=(",", ":"))

    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"languages={encoded}\n")

    selected = [entry["language"] for entry in languages]
    print(f"CodeQL languages ({event_name}): {selected or ['none']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
