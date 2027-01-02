"""CI gate verifying Node toolchain (.nvmrc), ESLint, TypeScript typecheck, unit tests, and production bundle freshness."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
STANDALONE_WORKBENCH_PLUGIN_IDS = (
    "songloft",
    "nvr",
    "dockerctl",
    "pcbackup",
    "webdav",
    "qbittorrent",
    "motrix",
    "115sync",
    "aliyundrivesync",
    "micloudbackup",
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _comma_pseudo_lines(css: str) -> list[int]:
    """Track functional selectors across newlines and nested parentheses."""
    stack: list[int | None] = []
    lines = set()
    for token in re.finditer(r"""/\*.*?\*/|"[^"]*"|'[^']*'|:(?:not|is|where|has)\(|[(),]""", css, re.I | re.S):
        value = token[0]
        if value.endswith("("):
            stack.append(token.start() if value.startswith(":") else None)
        elif value == ")" and stack:
            stack.pop()
        elif value == "," and stack and stack[-1] is not None:
            lines.add(css.count("\n", 0, stack[-1]) + 1)
    return sorted(lines)


def _run_prohibited_aria_label_scanner(source_text: str | None = None) -> list[dict[str, object]]:
    """Invoke the TypeScript AST JSX scanner for ARIA 1.2 naming-prohibited HTML tags."""
    script = REPO_ROOT / "frontend" / "scripts" / "check-prohibited-aria-labels.mjs"
    env = _build_node_env()
    node_bin = shutil.which("node", path=env.get("PATH"))
    if not node_bin:
        raise AssertionError("node must be available in CI/test environment")
    cmd = [node_bin, str(script.relative_to(REPO_ROOT).as_posix())]
    if source_text is not None:
        cmd.append("--stdin")
    proc = subprocess.run(
        cmd,
        input=source_text,
        cwd=REPO_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return json.loads(proc.stdout)


def _skip_frontend_build_gate() -> bool:
    return os.environ.get("SKIP_FRONTEND_BUILD_GATE", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def _build_node_env() -> dict[str, str]:
    env = dict(os.environ)
    nvmrc = (REPO_ROOT / ".nvmrc").read_text(encoding="utf-8").strip()
    toolcache = Path("/opt/hostedtoolcache/node")
    if toolcache.is_dir():
        candidates = sorted(toolcache.glob(f"{nvmrc}.*"), reverse=True)
        for cand in candidates:
            bin_dir = cand / "x64" / "bin"
            if (bin_dir / "node").is_file():
                env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
                break
    return env


class FrontendBuildGateTest(unittest.TestCase):
    def test_frontend_typecheck_unit_tests_and_bundle_freshness(self) -> None:
        if _skip_frontend_build_gate():
            self.skipTest("SKIP_FRONTEND_BUILD_GATE is set; skipping Node/npm frontend build gate")
        env = _build_node_env()
        npm_bin = shutil.which("npm", path=env.get("PATH"))
        self.assertIsNotNone(npm_bin, "npm must be available in CI/test environment")
        install_env = {k: v for k, v in env.items() if k != "NODE_ENV"}
        build_env = {**env, "NODE_ENV": "production"}
        if not (REPO_ROOT / "node_modules").is_dir():
            subprocess.run(
                [npm_bin, "ci", "--no-audit", "--no-fund"],
                cwd=REPO_ROOT,
                env=install_env,
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )

        tracked_bundles = [
            REPO_ROOT / "hub" / "web" / "index.html",
            REPO_ROOT / "hub" / "web" / "webapp-shell.html",
            REPO_ROOT / "adapters" / "devicemanager" / "ui" / "index.html",
            REPO_ROOT / "hub" / "web" / "assets" / "hub-store.js",
            REPO_ROOT / "hub" / "web" / "styles.css",
            REPO_ROOT / "hub" / "web" / "theme-init.js",
            REPO_ROOT / "adapters" / "devicemanager" / "ui" / "assets" / "devicemanager.js",
            REPO_ROOT / "adapters" / "devicemanager" / "ui" / "styles.css",
            REPO_ROOT / "adapters" / "devicemanager" / "ui" / "theme-init.js",
            REPO_ROOT / "adapters" / "devicemanager" / "ui" / "icon.svg",
        ]
        for pid in STANDALONE_WORKBENCH_PLUGIN_IDS:
            tracked_bundles.extend(
                [
                    REPO_ROOT / "adapters" / pid / "ui" / "index.html",
                    REPO_ROOT / "adapters" / pid / "ui" / "assets" / f"{pid}.js",
                    REPO_ROOT / "adapters" / pid / "ui" / "styles.css",
                    REPO_ROOT / "adapters" / pid / "ui" / "theme-init.js",
                    REPO_ROOT / "adapters" / pid / "ui" / ("icon.png" if pid == "motrix" else "icon.svg"),
                ]
            )
        nvr_chunks_dir = REPO_ROOT / "adapters" / "nvr" / "ui" / "assets" / "chunks"

        def _collect_nvr_chunks() -> list[Path]:
            return sorted(nvr_chunks_dir.glob("*.js")) if nvr_chunks_dir.is_dir() else []

        nvr_chunks_before = _collect_nvr_chunks()
        self.assertTrue(nvr_chunks_before, f"Expected code-split NVR chunks in {nvr_chunks_dir}")
        tracked_bundles.extend(nvr_chunks_before)

        for path in tracked_bundles:
            self.assertTrue(path.is_file(), f"Required static closure file missing: {path}")

        hashes_before = {path: _sha256(path) for path in tracked_bundles}

        # Run ESLint, unit tests, and the production build (which runs tsc --noEmit before bundling).
        for task in ("lint", "test:unit", "build"):
            subprocess.run([npm_bin, "run", task], cwd=REPO_ROOT, env=build_env, check=True)

        nvr_chunks_after = _collect_nvr_chunks()
        self.assertEqual(
            [p.relative_to(REPO_ROOT).as_posix() for p in nvr_chunks_after],
            [p.relative_to(REPO_ROOT).as_posix() for p in nvr_chunks_before],
            "adapters/nvr/ui/assets/chunks/*.js is out of sync with frontend/src; run 'npm run build'",
        )

        for path, digest_before in hashes_before.items():
            rel = path.relative_to(REPO_ROOT).as_posix()
            self.assertEqual(
                _sha256(path),
                digest_before,
                f"{rel} is out of sync with frontend/src; run 'npm run build'",
            )

    def test_frontend_unit_test_discovery_covers_all_test_files(self) -> None:
        if _skip_frontend_build_gate():
            self.skipTest("SKIP_FRONTEND_BUILD_GATE is set; skipping Node frontend unit test discovery")
        package_json = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))
        test_unit_script = package_json.get("scripts", {}).get("test:unit", "")
        self.assertEqual(
            test_unit_script,
            "node frontend/scripts/run-unit-tests.mjs",
            "package.json scripts.test:unit must invoke the dynamic discovery runner",
        )
        self.assertNotIn(
            ".test.ts",
            test_unit_script,
            "package.json scripts.test:unit must not hardcode *.test.ts paths",
        )

        runner_script = REPO_ROOT / "frontend" / "scripts" / "run-unit-tests.mjs"
        self.assertTrue(runner_script.is_file(), f"Missing frontend unit test runner: {runner_script}")

        env = _build_node_env()
        node_bin = shutil.which("node", path=env.get("PATH"))
        self.assertIsNotNone(node_bin, "node must be available in CI/test environment")

        proc = subprocess.run(
            [node_bin, str(runner_script.relative_to(REPO_ROOT).as_posix()), "--list"],
            cwd=REPO_ROOT,
            env=env,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        discovered = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        expected = sorted(
            path.relative_to(REPO_ROOT).as_posix()
            for path in (REPO_ROOT / "frontend" / "src").rglob("*.test.ts")
        )
        self.assertTrue(expected, "Expected at least one frontend/src/**/*.test.ts file")
        self.assertEqual(
            discovered,
            expected,
            "frontend/scripts/run-unit-tests.mjs --list must discover every frontend/src/**/*.test.ts file",
        )

    def test_form_controls_use_shared_primitives(self) -> None:
        """Native select/number/textarea/checkbox/radio break HyperGlass appearance (docs/UI_UX_DESIGN.md §2.3, §2.5)."""
        src = REPO_ROOT / "frontend" / "src"

        def iter_jsx_input_tags(text: str) -> list[tuple[int, str]]:
            tags: list[tuple[int, str]] = []
            length = len(text)
            for match in re.finditer(r"<input(?=\s|/|>)", text):
                start = match.start()
                i = match.end()
                brace_depth = 0
                quote: str | None = None
                while i < length:
                    ch = text[i]
                    if quote is not None:
                        if ch == "\\" and i + 1 < length:
                            i += 2
                            continue
                        if ch == quote:
                            quote = None
                    elif ch in ("'", '"', "`"):
                        quote = ch
                    elif ch == "{":
                        brace_depth += 1
                    elif ch == "}" and brace_depth > 0:
                        brace_depth -= 1
                    elif ch == ">" and brace_depth == 0:
                        tags.append((text.count("\n", 0, start) + 1, text[start : i + 1]))
                        break
                    i += 1
            return tags

        def type_attr(kind: str) -> re.Pattern[str]:
            return re.compile(rf"""\btype\s*=\s*(?:\{{\s*["']{kind}["']\s*\}}|["']{kind}["'])""")

        switch_role = re.compile(r"""\brole\s*=\s*(?:\{\s*["']switch["']\s*\}|["']switch["'])""")

        violations = []
        for path in sorted(src.rglob("*.tsx")):
            rel = path.relative_to(src).as_posix()
            text = path.read_text(encoding="utf-8")
            lines = text.splitlines()
            for lineno, line in enumerate(lines, 1):
                if re.search(r"<select\b", line):
                    violations.append(f"frontend/src/{rel}:{lineno} use AdaptivePicker: {line.strip()}")
                if rel != "components/HyperGlassTextarea.tsx" and re.search(r"<textarea\b", line):
                    violations.append(f"frontend/src/{rel}:{lineno} use HyperGlassTextarea: {line.strip()}")
            for lineno, tag in iter_jsx_input_tags(text):
                snippet = " ".join(tag.split())
                if rel != "components/HyperGlassNumberInput.tsx" and type_attr("number").search(tag):
                    violations.append(f"frontend/src/{rel}:{lineno} use HyperGlassNumberInput: {snippet}")
                elif rel != "components/HyperGlassRadio.tsx" and type_attr("radio").search(tag):
                    violations.append(f"frontend/src/{rel}:{lineno} use HyperGlassRadio: {snippet}")
                elif (
                    rel != "components/HyperGlassCheckbox.tsx"
                    and type_attr("checkbox").search(tag)
                    and not switch_role.search(tag)
                ):
                    violations.append(f"frontend/src/{rel}:{lineno} use HyperGlassCheckbox: {snippet}")
        self.assertEqual(violations, [], "Native form controls found:\n" + "\n".join(violations))

    def test_no_prohibited_aria_labels_on_unroled_elements(self) -> None:
        """ARIA 1.2 prohibits naming on generic/text roles (WCAG 2.2 SC 4.1.2 / axe aria-prohibited-attr)."""
        if _skip_frontend_build_gate():
            self.skipTest("SKIP_FRONTEND_BUILD_GATE is set; skipping Node/TypeScript ARIA label gate")
        violations = [
            f"{item['file']}:{item['line']} <{item['tag']}> cannot use aria-label/aria-labelledby "
            f"without an explicit role (use a semantic landmark, an explicit role, or <SrOnly> / .hg-sr-only): "
            f"{item['snippet']}"
            for item in _run_prohibited_aria_label_scanner()
        ]
        self.assertEqual(
            violations,
            [],
            "Prohibited aria-label/aria-labelledby on unroled HTML elements:\n" + "\n".join(violations),
        )

    def test_prohibited_aria_label_gate_scanner_cases(self) -> None:
        if _skip_frontend_build_gate():
            self.skipTest("SKIP_FRONTEND_BUILD_GATE is set; skipping Node/TypeScript ARIA label gate")
        sample = "\n".join(
            [
                "export function Sample() {",
                '  // <div aria-label="注释示例" />',
                "  return (",
                "    <>",
                '      <div data-role="card" aria-label="分组" />',
                '      <div data-aria-label="marker" />',
                '      <div role="group" aria-label="选择受管插件" />',
                '      <nav aria-label="日志分页"><button aria-label="上一页" /></nav>',
                '      <time aria-labelledby="lbl">12:00</time>',
                "    </>",
                "  );",
                "}",
            ]
        )
        self.assertEqual(
            _run_prohibited_aria_label_scanner(sample),
            [
                {"line": 5, "tag": "div", "snippet": '<div data-role="card" aria-label="分组" />'},
                {"line": 9, "tag": "time", "snippet": '<time aria-labelledby="lbl">'},
            ],
        )

    def test_css_avoids_micro_app_comma_pseudo_selectors(self) -> None:
        """@micro-zoe/micro-app's CSS scoper splits selectors on commas, corrupting :not(a, b) specificity."""
        src = REPO_ROOT / "frontend" / "src"
        violations = []
        for path in sorted(src.rglob("*.css")):
            rel = path.relative_to(src).as_posix()
            css = path.read_text(encoding="utf-8")
            lines = css.splitlines()
            for lineno in _comma_pseudo_lines(css):
                violations.append(f"frontend/src/{rel}:{lineno}: {lines[lineno - 1].strip()}")
        self.assertEqual(
            violations,
            [],
            "Comma-separated functional pseudo-classes break micro-app CSS scoping:\n"
            + "\n".join(violations),
        )

    def test_plugin_css_isolation_and_minification(self) -> None:
        """Plugin-specific and Hub-Store-only CSS must not leak across bundles, and emitted CSS must be minified."""
        all_plugin_ids = ("devicemanager", *STANDALONE_WORKBENCH_PLUGIN_IDS)
        bundle_css: dict[str, str] = {
            "hub": (REPO_ROOT / "hub" / "web" / "styles.css").read_text(encoding="utf-8"),
        }
        for pid in all_plugin_ids:
            bundle_css[pid] = (REPO_ROOT / "adapters" / pid / "ui" / "styles.css").read_text(encoding="utf-8")

        # Every emitted styles.css must be minified and free of micro-app-breaking comma pseudo-selectors.
        for owner, css in bundle_css.items():
            with self.subTest(bundle=owner):
                self.assertEqual(
                    _comma_pseudo_lines(css),
                    [],
                    f"Emitted styles.css for {owner} contains comma-separated functional pseudo-classes",
                )
                self.assertNotIn("/* ===", css, f"Emitted styles.css for {owner} appears unminified")
                non_empty_lines = [line for line in css.splitlines() if line.strip()]
                self.assertLessEqual(
                    len(non_empty_lines),
                    20,
                    f"Emitted styles.css for {owner} has {len(non_empty_lines)} lines; expected minified CSS",
                )

        self.assertRegex(
            bundle_css["devicemanager"],
            r"@media\s*\(\s*max-width:\s*768px\s*\)",
            "Expected adapters/devicemanager/ui/styles.css to retain the 768px responsive breakpoint",
        )

        # Prefix / marker ownership: each marker must exist in its owning bundle(s) and nowhere else.
        ownership_rules: tuple[tuple[set[str], tuple[str, ...]], ...] = (
            ({"dockerctl"}, (".hg-docker-", ".hg-docker-container-row", ".hg-docker-topology-card")),
            ({"qbittorrent", "motrix"}, (".hg-dl-", ".hg-dl-task-card", ".hg-dl-status-badge")),
            ({"nvr"}, (".hg-nvr-", ".hg-nvr-live-root", ".hg-nvr-playback-root")),
            (
                {"devicemanager"},
                (
                    ".hg-dm-drives-grid",
                    ".hg-dm-sensor-columns",
                    ".hg-dm-freshness-tag",
                    ".hg-ups-panel",
                    ".hg-chart-shell",
                ),
            ),
            (
                {"hub"},
                (
                    ".hg-plugin-grid",
                    ".hg-plugin-card",
                    ".hg-storage-accordion",
                    ".managed-plugin-host",
                ),
            ),
        )
        for allowed_owners, markers in ownership_rules:
            for owner, css in bundle_css.items():
                for marker in markers:
                    if owner in allowed_owners:
                        self.assertIn(
                            marker,
                            css,
                            f"Expected owning bundle {owner} styles.css to include {marker!r}",
                        )
                    else:
                        self.assertNotIn(
                            marker,
                            css,
                            f"Foreign CSS marker {marker!r} leaked into {owner} styles.css",
                        )

    def test_css_gate_distinguishes_nested_lists_from_chained_selectors(self) -> None:
        self.assertEqual(_comma_pseudo_lines(".a:not(\n :disabled,\n [aria-disabled]) {}"), [1])
        self.assertEqual(_comma_pseudo_lines(".a:has(:not(:disabled), .b) {}"), [1])
        self.assertEqual(_comma_pseudo_lines(".a:is(:where(.b,\n.c)) {}"), [1])
        self.assertEqual(_comma_pseudo_lines("/* :not(a, b) */ .a:not(.x):not(:focus-visible), .b {}"), [])

    def test_plugin_workbenches_independent_closures_isolation_and_csp_html(self) -> None:
        required_by_plugin = {
            "songloft": ("standalone-workbench-", 'pluginId:"songloft"', "sl-workbench"),
            "nvr": ("standalone-workbench-", 'pluginId:"nvr"', "nvr-workbench"),
            "dockerctl": ("standalone-workbench-", 'pluginId:"dockerctl"', "docker-workbench"),
            "pcbackup": ("standalone-workbench-", 'pluginId:"pcbackup"', "pcbackup-workbench"),
            "webdav": ("standalone-workbench-", 'pluginId:"webdav"', "webdav-workbench"),
            "qbittorrent": ("standalone-workbench-", 'pluginId:"qbittorrent"', "download-workbench-"),
            "motrix": ("standalone-workbench-", 'pluginId:"motrix"', "download-workbench-"),
            "115sync": ("standalone-workbench-", 'pluginId:"115sync"', "cloudsync-workbench-"),
            "aliyundrivesync": (
                "standalone-workbench-",
                'pluginId:"aliyundrivesync"',
                "cloudsync-workbench-",
            ),
            "micloudbackup": ("standalone-workbench-", 'pluginId:"micloudbackup"', "mcb-workbench"),
        }
        forbidden_if_foreign = {
            "songloft": ('pluginId:"songloft"', "sl-workbench"),
            "nvr": ('pluginId:"nvr"', "nvr-workbench"),
            "dockerctl": ('pluginId:"dockerctl"', "docker-workbench"),
            "pcbackup": ('pluginId:"pcbackup"', "pcbackup-workbench"),
            "webdav": ('pluginId:"webdav"', "webdav-workbench"),
            "qbittorrent": ('pluginId:"qbittorrent"',),
            "motrix": ('pluginId:"motrix"',),
            "115sync": ('pluginId:"115sync"',),
            "aliyundrivesync": ('pluginId:"aliyundrivesync"',),
            "micloudbackup": ('pluginId:"micloudbackup"', "mcb-workbench"),
        }
        hub_store_js = (REPO_ROOT / "hub" / "web" / "assets" / "hub-store.js").read_text(
            encoding="utf-8"
        )
        for markers in required_by_plugin.values():
            for marker in markers:
                self.assertNotIn(
                    marker,
                    hub_store_js,
                    f"Hub Store bundle leaked plugin workbench marker {marker!r}",
                )

        forbidden_demo_markers = (
            "交互演示模式",
            "演示沙箱",
            "[演示模拟]",
            "只读预览模式",
            "cam-demo-entrance",
            "nvr.demo.storage-config",
        )
        for marker in forbidden_demo_markers:
            self.assertNotIn(
                marker,
                hub_store_js,
                f"Hub Store production bundle leaked demo/preview marker {marker!r}",
            )

        hub_index_html = (REPO_ROOT / "hub" / "web" / "index.html").read_text(encoding="utf-8")
        self.assertRegex(hub_index_html, r'<link\b[^>]*\brel="icon"[^>]*\bhref="\./icon\.png\?v=[a-f0-9]+"')
        self.assertRegex(hub_index_html, r'<link\b[^>]*\brel="stylesheet"[^>]*\bhref="\./styles\.css\?v=[a-f0-9]+"')
        webapp_shell_html = (REPO_ROOT / "hub" / "web" / "webapp-shell.html").read_text(encoding="utf-8")
        self.assertRegex(webapp_shell_html, r'<link\b[^>]*\brel="icon"[^>]*\bhref="\./icon\.png"')
        dm_index_html = (REPO_ROOT / "adapters" / "devicemanager" / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertRegex(dm_index_html, r'<link\b[^>]*\brel="icon"[^>]*\bhref="\./icon\.svg\?v=[a-f0-9]+"')
        self.assertRegex(dm_index_html, r'<link\b[^>]*\brel="stylesheet"[^>]*\bhref="\./styles\.css\?v=[a-f0-9]+"')

        for pid in STANDALONE_WORKBENCH_PLUGIN_IDS:
            with self.subTest(plugin=pid):
                ui_dir = REPO_ROOT / "adapters" / pid / "ui"
                html = (ui_dir / "index.html").read_text(encoding="utf-8")
                self.assertIn('name="plugin-base-path" content="__COMMUNITY_BASE_PATH__"', html)
                self.assertIn('name="plugin-market-path" content="__PLUGIN_MARKET_PATH__"', html)
                expected_icon_file = "icon.png" if pid == "motrix" else "icon.svg"
                self.assertRegex(
                    html,
                    rf'<link\b[^>]*\brel="icon"[^>]*\bhref="\./{re.escape(expected_icon_file)}\?v=[a-f0-9]+"',
                )
                spec = json.loads((ui_dir.parent / "spec.json").read_text(encoding="utf-8"))
                if spec.get("entry") == {"type": "unix-http"}:
                    self.assertNotIn("__SESSION_TOKEN__", html)
                    self.assertNotIn("__CSRF_TOKEN__", html)
                else:
                    self.assertIn('name="csrf-token" content="__CSRF_TOKEN__"', html)
                    self.assertIn('name="session-token" content="__SESSION_TOKEN__"', html)
                self.assertIn('name="plugin-inline-selector" content="[data-workbench-root]"', html)
                self.assertIn('name="plugin-ui-engine" content="react-hyperglass"', html)
                self.assertIn('name="m5c-ui-engine" content="react-hyperglass"', html)
                self.assertIn('data-workbench-root="true"', html)
                self.assertIn('data-m5c-workbench-root="true"', html)
                self.assertIn("./theme-init.js", html)
                self.assertRegex(html, r'<link\b[^>]*\brel="stylesheet"[^>]*\bhref="\./styles\.css\?v=[a-f0-9]+"')
                self.assertIn(f"./assets/{pid}.js", html)
                self.assertIn("data-return-to-market", html)
                self.assertNotRegex(html, r"<style\b")
                self.assertNotRegex(html, r"\son[a-z]+\s*=")
                script_tags = re.findall(r"<script\b[^>]*>", html, flags=re.IGNORECASE)
                self.assertGreaterEqual(len(script_tags), 2)
                for tag in script_tags:
                    self.assertRegex(tag, r'\bsrc=["\']', f"Inline script violates CSP in {pid}: {tag}")

                bundle_js = (ui_dir / "assets" / f"{pid}.js").read_text(encoding="utf-8")
                self.assertRegex(
                    bundle_js,
                    rf'pluginId:"{re.escape(pid)}"[^}}]*?port:{int(spec["port"])}\b',
                    f"{pid}.js published entry metadata does not match spec.json port {spec['port']}",
                )
                if pid == "motrix":
                    self.assertRegex(
                        bundle_js,
                        r'pluginId:"motrix"[^}]*?iconFile:"icon\.png"',
                        "motrix.js published entry metadata missing iconFile:'icon.png'",
                    )
                for marker in forbidden_demo_markers:
                    self.assertNotIn(
                        marker,
                        bundle_js,
                        f"{pid}.js production bundle leaked demo/preview marker {marker!r}",
                    )
                for own_marker in required_by_plugin[pid]:
                    self.assertIn(own_marker, bundle_js)
                self.assertNotIn("dm-shell", bundle_js)
                self.assertNotIn("hubRoot", bundle_js)
                for other_pid, other_markers in forbidden_if_foreign.items():
                    if other_pid == pid:
                        continue
                    for forbidden in other_markers:
                        self.assertNotIn(
                            forbidden,
                            bundle_js,
                            f"{pid}.js leaked sibling workbench marker {forbidden!r} from {other_pid}",
                        )
                if pid not in ("qbittorrent", "motrix"):
                    self.assertNotIn("download-workbench-", bundle_js)
                if pid not in ("115sync", "aliyundrivesync"):
                    self.assertNotIn("cloudsync-workbench-", bundle_js)
                if pid == "nvr":
                    nvr_decoder_markers = ("LevelController", "FLVDemuxer", "TransmuxingController")
                    for marker in nvr_decoder_markers:
                        self.assertNotIn(
                            marker,
                            bundle_js,
                            f"nvr.js entry bundle should not inline video decoder symbol {marker!r}",
                        )
                    chunks_dir = ui_dir / "assets" / "chunks"
                    chunk_files = sorted(chunks_dir.glob("*.js")) if chunks_dir.is_dir() else []
                    self.assertTrue(chunk_files, f"Expected split decoder chunks under {chunks_dir}")
                    chunks_combined = "\n".join(p.read_text(encoding="utf-8") for p in chunk_files)
                    for marker in nvr_decoder_markers:
                        self.assertIn(
                            marker,
                            chunks_combined,
                            f"Expected split NVR chunks to contain video decoder symbol {marker!r}",
                        )

    def test_walkthrough_strict_inner_checks_gate(self) -> None:
        from scripts.ui_smoke_walkthrough import validate_expected_inner_checks

        # The strict walkthrough exercises valid browser measurements. Supply the
        # individual regressions here and check the error for that capture.
        wheel_screen = "13_mobile_chromium_wheel_picker_light"
        cases = (
            ("01a_pc_app_hub_official_alert_light", {"officialPillAlignment": {"symmetricPadding": False, "maxDeltaY": 1.0}}, "invalid officialPillAlignment"),
            ("03_pc_app_shadow_dm_normal_light", {"statusStripAlignment": {"stripCount": 1, "maxRowCenterDeltaY": 4.2}}, "invalid statusStripAlignment"),
            ("04_pc_app_shadow_dm_ups_emergency_dark", {"upsCountdownLayout": {"countdownBelowBody": True, "countdownFullWidth": False, "controlNotStretched": True}}, "invalid upsCountdownLayout"),
            (wheel_screen, {}, "missing wheelLensAlignment"),
            (wheel_screen, {"wheelLensAlignment": {"rowCount": 5, "lensHeight": 40.0, "itemHeight": 40.0, "lensInsideViewport": True, "deltaY": 6.5}}, "wheel deltaY"),
            ("05_pc_app_inline_dockerctl_light", {"brandLogo": {"isImg": True, "hasSpanLogo": True, "loaded": True}}, "invalid brandLogo image state"),
            ("08a_desktop_chromium_lan_reset_light", {"lanAuthCard": {"width": 250.0}}, "invalid lanAuthCard"),
            ("09_desktop_chromium_docker_light", {"restartPickerContrast": {"raised": False, "hasSubtleBorder": True, "hasElevation": True}}, "recessed restart picker must have raised fill with subtle border and elevation"),
            ("09_desktop_chromium_docker_light", {"restartPickerContrast": {"raised": True, "hasSubtleBorder": False, "hasElevation": True}}, "recessed restart picker must have raised fill with subtle border and elevation"),
            ("09_desktop_chromium_docker_light", {"restartPickerContrast": {"raised": True, "hasSubtleBorder": True, "hasElevation": False}}, "recessed restart picker must have raised fill with subtle border and elevation"),
        )
        for screen, probes, expected_error in cases:
            with self.subTest(screen=screen, error=expected_error):
                errors = validate_expected_inner_checks([{"name": screen, "audit": {"innerChecks": probes}}])
                self.assertTrue(any(e.startswith(f"{screen}: {expected_error}") for e in errors), errors)


if __name__ == "__main__":
    unittest.main()
