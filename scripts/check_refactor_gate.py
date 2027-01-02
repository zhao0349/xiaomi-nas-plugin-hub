#!/usr/bin/env python3
"""Enforce monotonic file-size limits and static import boundaries in CI."""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
EXCEPTIONS_REL_PATH = "scripts/refactor_gate_exceptions.json"

DEFAULT_CODE_MAX_LINES = 1000
DEFAULT_TEST_MAX_LINES = 800
DEFAULT_DOC_MAX_LINES = 500
DEFAULT_MAX_BYTES = 65536  # 64 KiB
OVERSIZED_LINE_ALLOWANCE = 20
OVERSIZED_BYTE_ALLOWANCE = 2048  # 2 KiB

GATE_TRIGGER_PATHS = frozenset({
    "scripts/check_refactor_gate.py",
    EXCEPTIONS_REL_PATH,
    "tests/test_refactor_gate.py",
    ".github/workflows/ci.yml",
})
GATE_ONLY_ALLOWED_PATHS = GATE_TRIGGER_PATHS | frozenset({
    "docs/VALIDATION.md",
})

# Verified generated outputs declared in vite.config.mts, lockfiles, and vendored upstream sources.
EXACT_EXCLUDED_PATHS = frozenset({
    "hub/web/assets/hub-store.js",
    "hub/web/assets/react.LICENSE.txt",
    "hub/web/styles.css",
    "adapters/nvr/ui/assets/mpegts.js.LICENSE.txt",
    "companion/pcbackup/licenses/CPython-incorporated.rst",
    "scripts/nvr-motion-eval/licenses/annotation-AGPL-3.0.txt",
    "package-lock.json",
    "upstreams.lock.json",
})

EXCLUDED_PREFIXES = (
    "scripts/nvr-motion-eval/vibe/",
)

# Explicit plugin UI build targets declared in vite.config.mts.
# Keep this list in sync with vite.config.mts rather than exempting arbitrary adapters.
VITE_BUILT_PLUGINS = frozenset({
    "115sync",
    "aliyundrivesync",
    "devicemanager",
    "dockerctl",
    "micloudbackup",
    "motrix",
    "nvr",
    "pcbackup",
    "qbittorrent",
    "songloft",
    "webdav",
})

VITE_PLUGIN_UI_RE = re.compile(
    r"^adapters/([^/]+)/ui/(?:"
    r"styles\.css"
    r"|theme-init\.js"
    r"|icon\.(?:svg|png)"
    r"|assets/react\.LICENSE\.txt"
    r"|assets/chunks/[^/]+\.js"
    r"|assets/([^/]+)\.js"
    r")$"
)

LICENSE_FILE_RE = re.compile(
    r"^(?:adapters|companion)/[^/]+/licenses/"
    r"(?:"
    r"(?:LICENSE|NOTICE|COPYING)(?:[._-][^/]*)?"
    r"|[^/]+[-_](?:LICENSE|NOTICES?|COPYING|DEPENDENCIES)(?:\.[^/]+)?"
    r")$",
    re.IGNORECASE,
)
TEST_NAME_RE = re.compile(r"(?:^test_.*\.py$|\.(?:test|spec)\.[^.]+$)")
WILDCARD_CHARS = ("*", "?", "[")

# Narrow shared primitives in hub/ explicitly allowed for plugins and shared layers.
ALLOWED_PLUGIN_HUB_MODULES = frozenset({
    "hub/log_utils.py",
    "hub/http_delivery.py",
    "hub/notification_reporter.py",
})

# Registered plugin family members allowed to import shared/plugin_families/<family>/.
PLUGIN_FAMILY_MEMBERS: dict[str, frozenset[str]] = {
    "cloudsync": frozenset({"115sync", "aliyundrivesync"}),
    "downloader": frozenset({"qbittorrent", "motrix"}),
    "xiaomi_account": frozenset({"micloudbackup", "songloft"}),
}


@dataclass(frozen=True)
class TreeEntry:
    oid: str
    size: int


@dataclass(frozen=True)
class ExceptionEntry:
    max_lines: int | None
    max_bytes: int | None
    reason: str


def _run_git(repo: Path, args: list[str], *, input_bytes: bytes | None = None) -> bytes:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {err}")
    return proc.stdout


def _ls_tree(repo: Path, ref: str) -> dict[str, TreeEntry]:
    raw = _run_git(repo, ["ls-tree", "-r", "-l", "-z", ref])
    entries: dict[str, TreeEntry] = {}
    for record in raw.split(b"\0"):
        if not record:
            continue
        meta, path_bytes = record.split(b"\t", 1)
        parts = meta.decode("ascii").split()
        if len(parts) < 4 or parts[1] != "blob":
            continue
        path = path_bytes.decode("utf-8", errors="surrogateescape")
        entries[path] = TreeEntry(oid=parts[2], size=int(parts[3]))
    return entries


def _read_blobs(repo: Path, oids: set[str]) -> dict[str, bytes]:
    if not oids:
        return {}
    ordered = sorted(oids)
    payload = ("\n".join(ordered) + "\n").encode("ascii")
    raw = _run_git(repo, ["cat-file", "--batch"], input_bytes=payload)
    blobs: dict[str, bytes] = {}
    pos = 0
    total = len(raw)
    while pos < total:
        nl = raw.index(b"\n", pos)
        header = raw[pos:nl].decode("ascii")
        pos = nl + 1
        parts = header.split()
        if len(parts) < 3 or parts[1] == "missing":
            raise RuntimeError(f"Unexpected git cat-file header: {header}")
        oid = parts[0]
        size = int(parts[2])
        blobs[oid] = raw[pos : pos + size]
        pos += size + 1  # trailing LF
    return blobs


def _find_renames(repo: Path, base_ref: str, cand_ref: str) -> dict[str, str]:
    """Return {new_path: old_path} for git-detected renames between base and candidate."""
    raw = _run_git(
        repo,
        ["diff", "--find-renames", "--diff-filter=R", "--name-status", "-z", base_ref, cand_ref],
    )
    tokens = [t.decode("utf-8", errors="surrogateescape") for t in raw.split(b"\0") if t]
    renames: dict[str, str] = {}
    idx = 0
    while idx + 2 < len(tokens):
        status = tokens[idx]
        if status.startswith("R"):
            old_path = tokens[idx + 1]
            new_path = tokens[idx + 2]
            renames[new_path] = old_path
            idx += 3
        else:
            idx += 1
    return renames


def is_excluded_path(path: str) -> bool:
    if path in EXACT_EXCLUDED_PATHS:
        return True
    if path.startswith(EXCLUDED_PREFIXES):
        return True
    if LICENSE_FILE_RE.match(path):
        return True
    match = VITE_PLUGIN_UI_RE.match(path)
    if match:
        plugin_id, entry_name = match.group(1), match.group(2)
        if plugin_id in VITE_BUILT_PLUGINS and (entry_name is None or entry_name == plugin_id):
            return True
    return False


def is_binary_bytes(data: bytes) -> bool:
    return b"\x00" in data[:8192]


def default_line_limit(path: str) -> int:
    lower = path.lower()
    if lower.endswith(".md"):
        return DEFAULT_DOC_MAX_LINES
    if path.startswith(("tests/", "demo/tests/")):
        return DEFAULT_TEST_MAX_LINES
    basename = path.rsplit("/", 1)[-1]
    if TEST_NAME_RE.search(basename):
        return DEFAULT_TEST_MAX_LINES
    return DEFAULT_CODE_MAX_LINES


def count_physical_lines(data: bytes) -> int:
    return len(data.splitlines())


def _parse_exceptions(raw_bytes: bytes | None, source_label: str) -> tuple[dict[str, ExceptionEntry], list[str]]:
    if raw_bytes is None:
        return {}, []
    errors: list[str] = []
    try:
        doc = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {}, [f"{source_label}: invalid JSON in {EXCEPTIONS_REL_PATH}: {exc}"]

    if not isinstance(doc, dict) or doc.get("version") != 1 or not isinstance(doc.get("exceptions"), dict):
        return {}, [f"{source_label}: {EXCEPTIONS_REL_PATH} must be an object with version=1 and an 'exceptions' map"]

    parsed: dict[str, ExceptionEntry] = {}
    for raw_path, cfg in doc["exceptions"].items():
        if not isinstance(raw_path, str) or not raw_path or raw_path.startswith("/") or raw_path.endswith("/"):
            errors.append(f"{source_label}: invalid exception path {raw_path!r} (must be exact repo-relative file path)")
            continue
        if any(ch in raw_path for ch in WILDCARD_CHARS) or "\\" in raw_path or ".." in raw_path.split("/"):
            errors.append(f"{source_label}: wildcard or non-canonical exception path rejected: {raw_path!r}")
            continue
        if not isinstance(cfg, dict):
            errors.append(f"{source_label}: exception for {raw_path} must be an object")
            continue
        max_lines = cfg.get("max_lines")
        max_bytes = cfg.get("max_bytes")
        reason = cfg.get("reason")
        if max_lines is None and max_bytes is None:
            errors.append(f"{source_label}: exception for {raw_path} must specify max_lines and/or max_bytes")
            continue
        if max_lines is not None and (not isinstance(max_lines, int) or isinstance(max_lines, bool) or max_lines <= 0):
            errors.append(f"{source_label}: exception max_lines for {raw_path} must be a positive integer")
            continue
        if max_bytes is not None and (not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes <= 0):
            errors.append(f"{source_label}: exception max_bytes for {raw_path} must be a positive integer")
            continue
        if not isinstance(reason, str) or not reason.strip():
            errors.append(f"{source_label}: exception for {raw_path} must include a non-empty reason")
            continue
        parsed[raw_path] = ExceptionEntry(max_lines=max_lines, max_bytes=max_bytes, reason=reason.strip())
    return parsed, errors


def _effective_limits(path: str, base_exceptions: dict[str, ExceptionEntry]) -> tuple[int, int]:
    line_limit = default_line_limit(path)
    byte_limit = DEFAULT_MAX_BYTES
    exc = base_exceptions.get(path)
    if exc is not None:
        if exc.max_lines is not None:
            line_limit = max(line_limit, exc.max_lines)
        if exc.max_bytes is not None:
            byte_limit = max(byte_limit, exc.max_bytes)
    return line_limit, byte_limit


def _check_self_serving_exceptions(
    base_exceptions: dict[str, ExceptionEntry],
    cand_exceptions: dict[str, ExceptionEntry],
    changed_paths: set[str],
) -> list[str]:
    errors: list[str] = []
    for path, cand_exc in sorted(cand_exceptions.items()):
        if path not in changed_paths:
            continue
        base_exc = base_exceptions.get(path)
        raised = (
            base_exc is None
            or (cand_exc.max_lines or 0) > (base_exc.max_lines or 0)
            or (cand_exc.max_bytes or 0) > (base_exc.max_bytes or 0)
        )
        if raised:
            errors.append(
                f"Self-serving exception rejected: {EXCEPTIONS_REL_PATH} adds or raises an exception for "
                f"'{path}' in the same change that modifies it. Exceptions must be merged separately by a maintainer."
            )
    return errors


def _check_gate_pr_isolation(all_changed_paths: set[str]) -> list[str]:
    touched_gate = sorted(all_changed_paths & GATE_TRIGGER_PATHS)
    if not touched_gate:
        return []
    non_gate = sorted(all_changed_paths - GATE_ONLY_ALLOWED_PATHS)
    if not non_gate:
        return []
    sample = ", ".join(non_gate[:5])
    if len(non_gate) > 5:
        sample += ", ..."
    return [
        f"Gate-only PR isolation failed: gate files ({', '.join(touched_gate)}) cannot be modified "
        f"in the same change as non-gate files ({sample}). "
        "Submit gate policy, test, or CI updates in a dedicated gate-only PR."
    ]


def _check_file_sizes(
    base_tree: dict[str, TreeEntry],
    cand_tree: dict[str, TreeEntry],
    renames: dict[str, str],
    base_blobs: dict[str, bytes],
    cand_blobs: dict[str, bytes],
    base_exceptions: dict[str, ExceptionEntry],
) -> list[str]:
    errors: list[str] = []
    guidance = (
        "Consolidate duplicate logic, delete dead code, or refactor responsibilities instead of "
        "mechanically splitting files or compressing formatting."
    )

    for path, cand_entry in sorted(cand_tree.items()):
        if is_excluded_path(path):
            continue
        base_entry = base_tree.get(path)
        if base_entry is not None and base_entry.oid == cand_entry.oid:
            continue  # Unchanged file cannot regress.

        cand_data = cand_blobs[cand_entry.oid]
        if is_binary_bytes(cand_data):
            continue

        cand_lines = count_physical_lines(cand_data)
        cand_bytes = len(cand_data)
        limit_lines, limit_bytes = _effective_limits(path, base_exceptions)

        if base_entry is not None:
            base_data = base_blobs[base_entry.oid]
            if is_binary_bytes(base_data):
                allowed_lines, allowed_bytes = limit_lines, limit_bytes
                base_lines, base_bytes = 0, len(base_data)
            else:
                base_lines = count_physical_lines(base_data)
                base_bytes = len(base_data)
                allowed_lines = (
                    base_lines + OVERSIZED_LINE_ALLOWANCE
                    if base_lines > limit_lines
                    else limit_lines
                )
                allowed_bytes = (
                    base_bytes + OVERSIZED_BYTE_ALLOWANCE
                    if base_bytes > limit_bytes
                    else limit_bytes
                )

            reasons: list[str] = []
            if cand_lines > allowed_lines:
                reasons.append(f"lines {base_lines} -> {cand_lines} (allowed <= {allowed_lines})")
            if cand_bytes > allowed_bytes:
                reasons.append(f"bytes {base_bytes} -> {cand_bytes} (allowed <= {allowed_bytes})")
            if reasons:
                errors.append(f"Size ratchet failed for {path}: {'; '.join(reasons)}. {guidance}")
            continue

        # New path (possibly a rename from an existing file).
        old_path = renames.get(path)
        if old_path is not None and old_path in base_tree:
            old_data = base_blobs[base_tree[old_path].oid]
            if not is_binary_bytes(old_data):
                old_lines = count_physical_lines(old_data)
                old_bytes = len(old_data)
                old_default_lines = default_line_limit(old_path)
                was_oversized = old_lines > old_default_lines or old_bytes > DEFAULT_MAX_BYTES
                if was_oversized:
                    strict_lines = min(limit_lines, old_default_lines)
                    strict_bytes = min(limit_bytes, DEFAULT_MAX_BYTES)
                    if cand_lines > strict_lines or cand_bytes > strict_bytes:
                        errors.append(
                            f"Rename of oversized file blocked: {old_path} -> {path} "
                            f"(base {old_lines} lines / {old_bytes} bytes, candidate {cand_lines} lines / {cand_bytes} bytes; "
                            f"must fit within {strict_lines} lines and {strict_bytes} bytes when moving). {guidance}"
                        )
                        continue

        reasons = []
        if cand_lines > limit_lines:
            reasons.append(f"lines {cand_lines} > limit {limit_lines}")
        if cand_bytes > limit_bytes:
            reasons.append(f"bytes {cand_bytes} > limit {limit_bytes}")
        if reasons:
            errors.append(f"New file exceeds size limit: {path}: {'; '.join(reasons)}. {guidance}")

    return errors


def _is_boundary_py(path: str) -> bool:
    return path.endswith(".py") and path.startswith(("hub/", "plugin_sdk/", "adapters/", "shared/"))


def _is_adapter_spec(path: str) -> bool:
    parts = path.split("/")
    return len(parts) == 3 and parts[0] == "adapters" and parts[2] == "spec.json"


def _extract_python_imports(path: str, source: bytes, mod_to_path: dict[str, str]) -> tuple[set[str], str | None]:
    try:
        tree = ast.parse(source.decode("utf-8"), filename=path)
    except (UnicodeDecodeError, SyntaxError) as exc:
        return set(), f"Python parse error in {path}: {exc}"

    targets: set[str] = set()

    def resolve_module(name: str) -> str | None:
        if not name:
            return None
        parts = name.split(".")
        for i in range(len(parts), 0, -1):
            cand = ".".join(parts[:i])
            if cand in mod_to_path:
                return mod_to_path[cand]
        return None

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                resolved = resolve_module(alias.name)
                if resolved and resolved != path:
                    targets.add(resolved)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level > 0:
                pkg_parts = path[:-3].split("/")[:-1]
                up = node.level - 1
                base = pkg_parts[: max(0, len(pkg_parts) - up)] if up > 0 else pkg_parts
                base_mod = ".".join(base + ([mod] if mod else []))
            else:
                base_mod = mod

            matched_any_alias = False
            for alias in node.names:
                if alias.name == "*":
                    continue
                full = f"{base_mod}.{alias.name}" if base_mod else alias.name
                resolved = resolve_module(full)
                if resolved and resolved != path:
                    targets.add(resolved)
                    matched_any_alias = True
            if not matched_any_alias and base_mod:
                resolved = resolve_module(base_mod)
                if resolved and resolved != path:
                    targets.add(resolved)

    return targets, None


def _component_for_path(path: str) -> str | None:
    if path.startswith("hub/services/"):
        return "hub_services"
    if path.startswith("hub/"):
        return "hub_core"
    if path.startswith("plugin_sdk/"):
        return "plugin_sdk"
    if path.startswith("adapters/"):
        parts = path.split("/")
        if len(parts) >= 2 and parts[1]:
            return f"adapters/{parts[1]}"
        return None
    if path == "shared/plugin_runtime.py" or path.startswith("shared/plugin_runtime/"):
        return "shared/plugin_runtime"
    if path.startswith("shared/plugin_families/"):
        parts = path.split("/")
        if len(parts) >= 4 and parts[2]:
            return f"shared/plugin_families/{parts[2]}"
        if len(parts) == 3 and parts[2].endswith(".py") and parts[2] != "__init__.py":
            return f"shared/plugin_families/{parts[2][:-3]}"
        return None
    return None


def _is_forbidden_edge(source: str, target: str) -> bool:
    src_comp = _component_for_path(source)
    dst_comp = _component_for_path(target)
    if src_comp is None:
        return False

    # Hub core and plugin_sdk must never depend on hub/services/, adapters/, or plugin families.
    if src_comp in {"hub_core", "plugin_sdk"}:
        return target.startswith(("hub/services/", "adapters/", "shared/plugin_families/"))

    # Legacy hub/services/ must never depend on adapters/ or plugin families.
    if src_comp == "hub_services":
        return target.startswith(("adapters/", "shared/plugin_families/"))

    # Plugins (adapters/<plugin>/*) may only depend on themselves, plugin_sdk/,
    # shared/plugin_runtime/, their registered plugin family, and allowlisted Hub modules.
    if src_comp.startswith("adapters/"):
        plugin = src_comp.split("/", 1)[1]
        if target.startswith("adapters/"):
            return dst_comp != src_comp
        if target.startswith("hub/services/"):
            return True
        if target.startswith("hub/"):
            return target not in ALLOWED_PLUGIN_HUB_MODULES
        if target.startswith("shared/"):
            if dst_comp == "shared/plugin_runtime":
                return False
            if dst_comp is not None and dst_comp.startswith("shared/plugin_families/"):
                family = dst_comp.split("/", 2)[2]
                return plugin not in PLUGIN_FAMILY_MEMBERS.get(family, frozenset())
            return True
        return False

    # shared/plugin_runtime must not import Hub-private modules, hub/services/, plugins, or families.
    if src_comp == "shared/plugin_runtime":
        if target.startswith(("hub/services/", "adapters/", "shared/plugin_families/")):
            return True
        if target.startswith("hub/"):
            return target not in ALLOWED_PLUGIN_HUB_MODULES
        if target.startswith("shared/"):
            return dst_comp != "shared/plugin_runtime"
        return False

    # shared/plugin_families/<family> may only depend on itself, plugin_sdk/,
    # shared/plugin_runtime/, and allowlisted Hub modules.
    if src_comp.startswith("shared/plugin_families/"):
        if target.startswith(("hub/services/", "adapters/")):
            return True
        if target.startswith("hub/"):
            return target not in ALLOWED_PLUGIN_HUB_MODULES
        if target.startswith("shared/"):
            return dst_comp not in {src_comp, "shared/plugin_runtime"}
        return False

    return False


def _find_hub_cycle_edges(hub_nodes: set[str], adj: dict[str, set[str]]) -> set[tuple[str, str, str]]:
    """Return all directed intra-SCC edges ('hub_cycle', u, v) for SCCs of size > 1."""
    index = 0
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    sccs: list[set[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(adj.get(v, ())):
            if w not in hub_nodes:
                continue
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            scc: set[str] = set()
            while True:
                w = stack.pop()
                on_stack.remove(w)
                scc.add(w)
                if w == v:
                    break
            if len(scc) > 1:
                sccs.append(scc)

    for node in sorted(hub_nodes):
        if node not in indices:
            strongconnect(node)

    cycle_edges: set[tuple[str, str, str]] = set()
    for scc in sccs:
        for u in scc:
            for v in adj.get(u, ()):
                if v in scc:
                    cycle_edges.add(("hub_cycle", u, v))
    return cycle_edges


def _collect_boundary_violations(
    tree: dict[str, TreeEntry],
    blobs: dict[str, bytes],
) -> tuple[set[tuple[str, str, str]], list[str]]:
    py_files = sorted(p for p in tree if _is_boundary_py(p))
    mod_to_path: dict[str, str] = {}
    for p in py_files:
        mod = p[:-3].replace("/", ".")
        if mod.endswith(".__init__"):
            mod = mod[:-9]
        mod_to_path[mod] = p

    adj: dict[str, set[str]] = {}
    violations: set[tuple[str, str, str]] = set()
    parse_errors: list[str] = []

    for p in py_files:
        targets, err = _extract_python_imports(p, blobs[tree[p].oid], mod_to_path)
        if err:
            parse_errors.append(err)
            continue
        adj[p] = targets
        src_comp = _component_for_path(p)
        for target in targets:
            if src_comp is not None and _is_forbidden_edge(p, target):
                violations.add(("boundary", src_comp, target))

    hub_nodes = {p for p in py_files if p.startswith("hub/")}
    violations |= _find_hub_cycle_edges(hub_nodes, adj)

    for p in sorted(tree):
        if not _is_adapter_spec(p):
            continue
        try:
            spec = json.loads(blobs[tree[p].oid].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            parse_errors.append(f"Invalid JSON in {p}: {exc}")
            continue
        vendor_modules = spec.get("vendorModules", [])
        if not isinstance(vendor_modules, list):
            parse_errors.append(f"{p}: vendorModules must be a list")
            continue
        src_comp = _component_for_path(p)
        for entry in vendor_modules:
            if not isinstance(entry, str):
                continue
            target = entry.replace("\\", "/").lstrip("./")
            if src_comp is not None and _is_forbidden_edge(p, target):
                violations.add(("boundary", src_comp, target))

    return violations, parse_errors


def evaluate_refs(
    repo: Path,
    base_ref: str,
    cand_ref: str,
    *,
    policy_base_exceptions: dict[str, ExceptionEntry] | None = None,
    changed_paths_out: set[str] | None = None,
) -> list[str]:
    base_tree = _ls_tree(repo, base_ref)
    cand_tree = _ls_tree(repo, cand_ref)
    renames = _find_renames(repo, base_ref, cand_ref)

    base_oids: set[str] = set()
    cand_oids: set[str] = set()

    if EXCEPTIONS_REL_PATH in base_tree:
        base_oids.add(base_tree[EXCEPTIONS_REL_PATH].oid)
    if EXCEPTIONS_REL_PATH in cand_tree:
        cand_oids.add(cand_tree[EXCEPTIONS_REL_PATH].oid)

    changed_paths: set[str] = set()
    for path, cand_entry in cand_tree.items():
        base_entry = base_tree.get(path)
        if base_entry is None or base_entry.oid != cand_entry.oid:
            changed_paths.add(path)
            if not is_excluded_path(path):
                cand_oids.add(cand_entry.oid)
                if base_entry is not None:
                    base_oids.add(base_entry.oid)
                elif path in renames and renames[path] in base_tree:
                    base_oids.add(base_tree[renames[path]].oid)
    if changed_paths_out is not None:
        changed_paths_out.update(changed_paths)

    for path, entry in base_tree.items():
        if _is_boundary_py(path) or _is_adapter_spec(path):
            base_oids.add(entry.oid)
    for path, entry in cand_tree.items():
        if _is_boundary_py(path) or _is_adapter_spec(path):
            cand_oids.add(entry.oid)

    all_blobs = _read_blobs(repo, base_oids | cand_oids)

    base_exc_bytes = all_blobs[base_tree[EXCEPTIONS_REL_PATH].oid] if EXCEPTIONS_REL_PATH in base_tree else None
    cand_exc_bytes = all_blobs[cand_tree[EXCEPTIONS_REL_PATH].oid] if EXCEPTIONS_REL_PATH in cand_tree else None

    base_exceptions, base_exc_errors = _parse_exceptions(base_exc_bytes, f"base ({base_ref})")
    cand_exceptions, cand_exc_errors = _parse_exceptions(cand_exc_bytes, f"candidate ({cand_ref})")
    effective_base_exceptions = (
        policy_base_exceptions if policy_base_exceptions is not None else base_exceptions
    )

    deleted_paths = set(base_tree) - set(cand_tree)
    all_changed_paths = changed_paths | deleted_paths

    errors: list[str] = []
    errors.extend(_check_gate_pr_isolation(all_changed_paths))
    errors.extend(base_exc_errors)
    errors.extend(cand_exc_errors)
    errors.extend(_check_self_serving_exceptions(base_exceptions, cand_exceptions, changed_paths))

    errors.extend(
        _check_file_sizes(
            base_tree=base_tree,
            cand_tree=cand_tree,
            renames=renames,
            base_blobs=all_blobs,
            cand_blobs=all_blobs,
            base_exceptions=effective_base_exceptions,
        )
    )

    # Block any new files added under hub/services/.
    base_services = {p for p in base_tree if p.startswith("hub/services/")}
    cand_services = {p for p in cand_tree if p.startswith("hub/services/")}
    for new_service in sorted(cand_services - base_services):
        errors.append(
            f"Forbidden new file under hub/services/: {new_service}. "
            "Place plugin backend modules under adapters/<plugin>/runtime/backend/ instead."
        )

    base_violations, base_parse_errors = _collect_boundary_violations(base_tree, all_blobs)
    cand_violations, cand_parse_errors = _collect_boundary_violations(cand_tree, all_blobs)
    # Only fail on parse errors introduced or present in candidate.
    errors.extend(cand_parse_errors)
    _ = base_parse_errors

    new_violations = sorted(cand_violations - base_violations)
    for kind, src, dst in new_violations:
        if kind == "hub_cycle":
            errors.append(f"New circular import edge inside hub/: {src} -> {dst}")
        else:
            errors.append(f"Forbidden new dependency edge: {src} -> {dst}")

    return errors


def _rev_parse(repo: Path, ref: str) -> str:
    return _run_git(repo, ["rev-parse", f"{ref}^{{commit}}"]).decode("ascii").strip()


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    proc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, descendant],
        cwd=repo,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return proc.returncode == 0


def _first_parent_pairs(repo: Path, base_ref: str, cand_ref: str) -> list[tuple[str, str]]:
    base_sha = _rev_parse(repo, base_ref)
    cand_sha = _rev_parse(repo, cand_ref)
    if base_sha == cand_sha:
        return []
    if not _is_ancestor(repo, base_sha, cand_sha):
        return [(base_ref, cand_ref)]

    raw = _run_git(repo, ["rev-list", "--first-parent", "--reverse", f"{base_sha}..{cand_sha}"])
    commits = [line.strip() for line in raw.decode("ascii").splitlines() if line.strip()]
    if not commits:
        return []

    first_parent_raw = subprocess.run(
        ["git", "rev-parse", "--verify", f"{commits[0]}^1"],
        cwd=repo,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if first_parent_raw.returncode != 0 or first_parent_raw.stdout.decode("ascii").strip() != base_sha:
        return [(base_ref, cand_ref)]

    pairs: list[tuple[str, str]] = []
    prev = base_sha
    for commit in commits:
        pairs.append((prev, commit))
        prev = commit
    return pairs


def _read_file_at_ref(repo: Path, ref: str, rel_path: str) -> bytes | None:
    proc = subprocess.run(
        ["git", "show", f"{ref}:{rel_path}"],
        cwd=repo,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def evaluate_first_parent_chain(repo: Path, base_ref: str, cand_ref: str) -> list[str]:
    pairs = _first_parent_pairs(repo, base_ref, cand_ref)
    if not pairs:
        return []
    if len(pairs) == 1:
        return evaluate_refs(repo, pairs[0][0], pairs[0][1])

    batch_base_ref = pairs[0][0]
    batch_cand_ref = pairs[-1][1]
    batch_base_exceptions, _ = _parse_exceptions(
        _read_file_at_ref(repo, batch_base_ref, EXCEPTIONS_REL_PATH),
        f"base ({batch_base_ref})",
    )
    batch_cand_exceptions, _ = _parse_exceptions(
        _read_file_at_ref(repo, batch_cand_ref, EXCEPTIONS_REL_PATH),
        f"candidate ({batch_cand_ref})",
    )

    errors: list[str] = []
    batch_changed_paths: set[str] = set()
    for prev_ref, next_ref in pairs:
        step_changed: set[str] = set()
        step_errors = evaluate_refs(
            repo,
            prev_ref,
            next_ref,
            policy_base_exceptions=batch_base_exceptions,
            changed_paths_out=step_changed,
        )
        batch_changed_paths.update(step_changed)
        prefix = f"[{prev_ref[:7]}..{next_ref[:7]}] "
        errors.extend(f"{prefix}{err}" for err in step_errors)

    batch_self_serving = _check_self_serving_exceptions(
        batch_base_exceptions,
        batch_cand_exceptions,
        batch_changed_paths,
    )
    batch_prefix = f"[{batch_base_ref[:7]}..{batch_cand_ref[:7]}] "
    for err in batch_self_serving:
        if not any(existing.endswith(err) for existing in errors):
            errors.append(f"{batch_prefix}{err}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check monotonic file-size limits and static import boundaries between two git refs."
    )
    parser.add_argument("--repo", type=Path, default=REPO_ROOT, help="Path to git repository root.")
    parser.add_argument("--base", required=True, help="Baseline git ref (target base SHA or parent commit).")
    parser.add_argument("--candidate", default="HEAD", help="Candidate git ref (default: HEAD).")
    parser.add_argument(
        "--first-parent-chain",
        action="store_true",
        help="Evaluate each consecutive commit pair along the first-parent chain from --base to --candidate.",
    )
    args = parser.parse_args(argv)

    try:
        repo = args.repo.resolve()
        if args.first_parent_chain:
            errors = evaluate_first_parent_chain(repo, args.base, args.candidate)
        else:
            errors = evaluate_refs(repo, args.base, args.candidate)
    except Exception as exc:
        print(f"Refactor gate error: {exc}", file=sys.stderr)
        return 2

    if errors:
        print(f"Refactor gate failed with {len(errors)} violation(s):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    mode = " (first-parent chain)" if args.first_parent_chain else ""
    print(f"Refactor gate passed ({args.base} -> {args.candidate}){mode}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
