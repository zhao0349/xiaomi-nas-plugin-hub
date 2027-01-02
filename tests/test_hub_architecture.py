"""Architectural guardrails for hub/ module layering, cycle freedom, and route registry."""

from __future__ import annotations

import ast
import importlib
import unittest
from pathlib import Path

from hub import cli as hub_cli
from hub import deploy as hub_deploy
from hub import deploy_lock
from hub import installer as hub_installer
from hub import installer_primitives
from hub import lan_proxy
from hub import native_entry
from hub import native_paths
from hub import server as hub_server
from hub.server import HubRequestHandler, RouteSpec, match_route


REPO_ROOT = Path(__file__).resolve().parent.parent
HUB_DIR = REPO_ROOT / "hub"

NEW_MODULES = (
    "deploy_lock.py",
    "installer_primitives.py",
    "native_paths.py",
    "lan_proxy.py",
    "catalog_query.py",
    "restore_runtime.py",
)


def _build_hub_import_graph() -> dict[str, set[str]]:
    modules = {p.stem: p for p in HUB_DIR.glob("*.py") if p.name != "__init__.py"}
    graph: dict[str, set[str]] = {m: set() for m in modules}
    for mod, path in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                if node.module:
                    target = node.module.split(".")[0]
                    if target in modules and target != mod:
                        graph[mod].add(target)
                else:
                    for alias in node.names:
                        if alias.name in modules and alias.name != mod:
                            graph[mod].add(alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("hub."):
                        target = alias.name.split(".")[1]
                        if target in modules and target != mod:
                            graph[mod].add(target)
    return graph


def _tarjan_sccs(graph: dict[str, set[str]]) -> list[list[str]]:
    index = 0
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(graph[v]):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                sccs.append(sorted(comp))

    for v in sorted(graph):
        if v not in indices:
            strongconnect(v)
    return sccs


def _function_local_hub_imports(path: Path) -> list[tuple[str, int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[str, int, str]] = []

    class _Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.func_stack: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.func_stack.append(node.name)
            self.generic_visit(node)
            self.func_stack.pop()

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self.func_stack.append(node.name)
            self.generic_visit(node)
            self.func_stack.pop()

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            if self.func_stack and node.level >= 1:
                target = node.module or ",".join(a.name for a in node.names)
                found.append((self.func_stack[-1], node.lineno, target))

        def visit_Import(self, node: ast.Import) -> None:
            if self.func_stack:
                for alias in node.names:
                    if alias.name.startswith("hub."):
                        found.append((self.func_stack[-1], node.lineno, alias.name))

    _Visitor().visit(tree)
    return found


class HubArchitectureTests(unittest.TestCase):
    def test_zero_circular_imports_across_hub_modules(self) -> None:
        graph = _build_hub_import_graph()
        sccs = _tarjan_sccs(graph)
        self.assertEqual(sccs, [], f"Circular import cycles detected in hub/: {sccs}")

    def test_no_deferred_cycle_breaking_imports_in_refactored_modules(self) -> None:
        for filename in ("installer.py", "native_entry.py", "auto_updater.py", "update_center.py"):
            local_imports = _function_local_hub_imports(HUB_DIR / filename)
            self.assertEqual(
                local_imports,
                [],
                f"Unexpected function-local hub import(s) in hub/{filename}: {local_imports}",
            )

    def test_new_module_size_budgets(self) -> None:
        for filename in NEW_MODULES:
            path = HUB_DIR / filename
            self.assertTrue(path.is_file(), f"Missing extracted module hub/{filename}")
            raw = path.read_bytes()
            line_count = len(raw.splitlines())
            self.assertLess(
                line_count,
                1000,
                f"hub/{filename} has {line_count} lines (budget: < 1000)",
            )
            self.assertLess(
                len(raw),
                64 * 1024,
                f"hub/{filename} is {len(raw)} bytes (budget: < 64 KiB)",
            )

    def test_lan_proxy_does_not_import_server(self) -> None:
        graph = _build_hub_import_graph()
        self.assertNotIn("server", graph["lan_proxy"])
        self.assertIn("lan_proxy", graph["server"])

    def test_leaf_modules_have_expected_exports_and_compatibility_reexports(self) -> None:
        self.assertIs(hub_deploy._deploy_lock, deploy_lock._deploy_lock)
        self.assertIs(hub_deploy.DeployError, deploy_lock.DeployError)
        self.assertIs(hub_cli._deploy_lock, deploy_lock._deploy_lock)
        self.assertIs(hub_installer.HubError, installer_primitives.HubError)
        self.assertIs(hub_installer._atomic_write_file_bytes, installer_primitives._atomic_write_file_bytes)
        self.assertIs(hub_installer.DEFAULT_HUB_POOL_HOTPLUG_TEMPLATE, installer_primitives.DEFAULT_HUB_POOL_HOTPLUG_TEMPLATE)
        self.assertIs(hub_installer.SOURCE_PUBLISHER_FILE, installer_primitives.SOURCE_PUBLISHER_FILE)
        self.assertIs(native_entry.TRUSTED_PUBLIC_KEY_FILE, native_paths.TRUSTED_PUBLIC_KEY_FILE)
        self.assertIs(native_entry.plugin_socket_path, native_paths.plugin_socket_path)
        self.assertIs(native_entry.build_plugin_projection_descriptor, native_paths.build_plugin_projection_descriptor)
        self.assertTrue(callable(hub_server.prepare_unix_socket_path))
        self.assertTrue(callable(lan_proxy.serve_lan_webapp_proxy))
        for mod_name in ("hub.deploy_lock", "hub.installer_primitives", "hub.native_paths", "hub.lan_proxy", "hub.catalog_query", "hub.restore_runtime"):
            self.assertIsNotNone(importlib.import_module(mod_name))

    def test_declarative_route_tables_are_well_formed(self) -> None:
        valid_match_kinds = {"exact", "prefix", "regex"}
        valid_auth_tiers = {"public", "trusted_or_session", "session", "session_mutate", "session_mutate_setup", "custom"}
        for expected_method, table in (("GET", HubRequestHandler.GET_ROUTES), ("POST", HubRequestHandler.POST_ROUTES)):
            self.assertGreater(len(table), 10)
            for spec in table:
                self.assertIsInstance(spec, RouteSpec)
                self.assertEqual(spec.method, expected_method)
                self.assertIn(spec.match_kind, valid_match_kinds)
                self.assertIn(spec.auth_tier, valid_auth_tiers)
                if isinstance(spec.handler, str):
                    self.assertTrue(
                        callable(getattr(HubRequestHandler, spec.handler, None)),
                        f"Missing handler method {spec.handler} on HubRequestHandler",
                    )
                else:
                    self.assertTrue(callable(spec.handler))

    def test_match_route_exact_prefix_and_regex(self) -> None:
        matched_status = match_route(HubRequestHandler.GET_ROUTES, "/api/status")
        self.assertIsNotNone(matched_status)
        assert matched_status is not None
        self.assertEqual(matched_status[0].handler, "_route_api_status")
        self.assertEqual(matched_status[0].auth_tier, "session")

        matched_apps = match_route(HubRequestHandler.GET_ROUTES, "/apps/nvr/media/live.ts")
        self.assertIsNotNone(matched_apps)
        assert matched_apps is not None
        self.assertEqual(matched_apps[0].handler, "_route_lan_plugin")

        matched_webapp = match_route(HubRequestHandler.POST_ROUTES, "/web-apps/xmhubweb123/app/api/ping")
        self.assertIsNotNone(matched_webapp)
        assert matched_webapp is not None
        self.assertEqual(matched_webapp[0].handler, "_route_lan_webapp_proxy")
        self.assertIsNotNone(matched_webapp[1])

        matched_shell = match_route(HubRequestHandler.GET_ROUTES, "/web-apps/xmhubweb123/shell/shell-status")
        self.assertIsNotNone(matched_shell)
        assert matched_shell is not None
        self.assertEqual(matched_shell[0].handler, "_route_webapp_shell")

        self.assertIsNone(match_route(HubRequestHandler.POST_ROUTES, "/api/does-not-exist"))


if __name__ == "__main__":
    unittest.main()
