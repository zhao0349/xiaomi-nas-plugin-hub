"""Regression tests for scripts/check_docs_hygiene.py."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.check_docs_hygiene import check_docs_hygiene
from tests._helpers import REPO_ROOT


VALID_HANDOFF = """# HANDOFF.md — 当前开发交接快照

> 维护规则。

## 当前状态

- 状态摘要。
"""

VALID_VALIDATION = """# 验证基线与测试规范

### RP05 实机覆盖与边界

> 维护规则。

适用说明。

| 能力域 | 已验证结论 | 边界 |
| --- | --- | --- |
| Hub 安装、升级、恢复与共存 | 正常 | 待定 |

---

## 2. 下一节

#### 正常子节
"""


def _write_docs(root: Path, validation_text: str = VALID_VALIDATION, handoff_text: str = VALID_HANDOFF) -> None:
    docs = root / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "VALIDATION.md").write_text(validation_text, encoding="utf-8")
    (docs / "HANDOFF.md").write_text(handoff_text, encoding="utf-8")


class DocsHygieneTest(unittest.TestCase):
    def test_repository_docs_pass_hygiene(self) -> None:
        self.assertEqual(check_docs_hygiene(REPO_ROOT), [])

    def test_rejects_pr_and_commit_references_without_false_positives(self) -> None:
        bad_snippets = [
            ("PR #104", "补充实测详见 PR #104。", "PR # reference"),
            ("/pull/104", "详见 [记录](https://github.com/org/repo/pull/104)。", "/pull/ URL"),
            ("/commit/23c603a", "基线见 [提交](https://github.com/org/repo/commit/23c603a)。", "/commit/ URL"),
        ]
        for label, snippet, expected in bad_snippets:
            with self.subTest(bad=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _write_docs(root, handoff_text=VALID_HANDOFF + f"\n- {snippet}\n")
                errors = check_docs_hygiene(root)
                self.assertEqual(len(errors), 1, f"expected 1 error for {label}, got {errors}")
                self.assertIn(expected, errors[0])

        good_snippets = [
            ("32-char pairing hex", "`0123456789abcdef0123456789abcdef`"),
            ("64-char sha256", "`b75e02cedf6244df4b18a9fe4f40fbb5f3c36f19c8b6150b687f47f8f9eb232a`"),
            ("release tag link", "[v1.3.3](https://github.com/org/repo/releases/tag/v1.3.3)"),
        ]
        for label, snippet in good_snippets:
            with self.subTest(good=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _write_docs(root, handoff_text=VALID_HANDOFF + f"\n- {snippet}\n")
                self.assertEqual(check_docs_hygiene(root), [], f"unexpected error for {label}")

    def test_enforces_validation_coverage_table_structure(self) -> None:
        duplicate_row = VALID_VALIDATION.replace(
            "| Hub 安装、升级、恢复与共存 | 正常 | 待定 |",
            "| Hub 安装、升级、恢复与共存 | 正常 | 待定 |\n| Hub 安装、升级、恢复与共存 | 重复 | 待定 |",
        )
        bare_version_row = VALID_VALIDATION.replace(
            "| Hub 安装、升级、恢复与共存 | 正常 | 待定 |",
            "| `1.0.10.499` | 正常 | 待定 |",
        )
        trailing_prose = VALID_VALIDATION.replace("---\n", "表后追加一段流水。\n\n---\n")
        trailing_list = VALID_VALIDATION.replace("---\n", "- 表后追加列表。\n\n---\n")
        subheading_after_table = VALID_VALIDATION.replace(
            "---\n",
            "#### 手机复验记录\n\n点按经过。\n\n---\n",
        )
        subheading_after_hr = VALID_VALIDATION.replace(
            "## 2. 下一节",
            "#### 手机复验记录\n\n点按经过。\n\n## 2. 下一节",
        )

        cases = (
            ("duplicate capability", duplicate_row, "duplicate capability row"),
            ("bare version key", bare_version_row, "not bare version"),
            ("trailing prose", trailing_prose, "trailing"),
            ("trailing list", trailing_list, "trailing"),
            ("subheading after table", subheading_after_table, "trailing"),
            ("subheading after hr", subheading_after_hr, "trailing"),
        )
        for label, content, expected_msg in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _write_docs(root, validation_text=content)
                errors = check_docs_hygiene(root)
                self.assertTrue(errors, f"expected error for {label}")
                self.assertTrue(
                    any(expected_msg in err for err in errors),
                    f"expected '{expected_msg}' in errors for {label}, got {errors}",
                )

    def _create_full_fixture(self, root: Path) -> None:
        (root / "hub").mkdir(parents=True, exist_ok=True)
        (root / "hub" / "VERSION").write_text("1.6.1\n", encoding="utf-8")

        for pid in ("alpha", "beta"):
            pdir = root / "adapters" / pid
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "spec.json").write_text(f'{{"id": "{pid}", "version": "1.0.0"}}\n', encoding="utf-8")

        icons_dir = root / "assets" / "icons"
        icons_dir.mkdir(parents=True, exist_ok=True)
        for name in ("hub-store.svg", "alpha.svg"):
            (icons_dir / name).write_text("<svg/>\n", encoding="utf-8")

        releases_dir = root / "docs" / "releases"
        releases_dir.mkdir(parents=True, exist_ok=True)
        (releases_dir / "v1.6.1.md").write_text("# v1.6.1\n", encoding="utf-8")
        (releases_dir / "sdk-v1.6.1.md").write_text("# sdk-v1.6.1\n", encoding="utf-8")

        (root / "README.md").write_text(
            "# Demo\n\n"
            "内置的 2 款插件，目录包含 2 款插件。\n\n"
            "| 插件 | ID |\n| --- | --- |\n"
            "| Alpha | `alpha` |\n"
            "| Beta | `beta` |\n\n"
            "项目原创代码和 2 枚自绘图标采用 GPL。\n",
            encoding="utf-8",
        )
        (root / "docs" / "HANDOFF.md").write_text(
            "# HANDOFF\n\n"
            "## 当前状态\n\n"
            "- Hub `v1.6.1`，全部两款第一方插件。[发行说明](releases/v1.6.1.md) · "
            "[发布步骤](DEPLOYMENT.md#维护者发布-hub插件sdk-或伴侣) · "
            "[验收](VALIDATION.md#rp05-实机覆盖与边界)\n",
            encoding="utf-8",
        )
        (root / "docs" / "ROADMAP.md").write_text(
            "# ROADMAP\n\n"
            "Hub（当前稳定版 `v1.6.1`），已公开发布两款第一方业务插件。\n",
            encoding="utf-8",
        )
        (root / "docs" / "VALIDATION.md").write_text(
            "# VALIDATION\n\n"
            "### RP05 实机覆盖与边界\n\n"
            "> 规则。\n\n"
            "| 能力域 | 已验证 | 边界 |\n| --- | --- | --- |\n"
            "| Alpha（alpha） | 已验 | 无 |\n"
            "| Beta（beta） | 已验 | 无 |\n\n"
            "---\n",
            encoding="utf-8",
        )
        (root / "docs" / "DEPLOYMENT.md").write_text(
            "# DEPLOYMENT\n\n"
            "### 维护者发布 Hub、插件、SDK 或伴侣\n\n"
            "参考 `v1.6.1.md`、`sdk-v1.6.1.md`。\n\n"
            "## 各插件持久化边界与升级注意\n\n"
            "| 插件 | 保留说明 |\n| --- | --- |\n"
            "| `alpha` | 保留 |\n"
            "| `beta` | 保留 |\n",
            encoding="utf-8",
        )
        (root / "docs" / "SECURITY_ARCHITECTURE.md").write_text(
            "# SECURITY\n\n"
            "两款业务插件中，其余一款均有数据池操作。\n",
            encoding="utf-8",
        )
        (root / "docs" / "UPSTREAMS.md").write_text(
            "# UPSTREAMS\n\n"
            "插件市场顶栏与 2 款插件共使用 3 枚 PNG 图标：\n\n"
            "| 图标 | 来源 |\n| --- | --- |\n"
            "| 市场 | [图标](../assets/icons/hub-store.svg) |\n"
            "| Alpha | [图标](../assets/icons/alpha.svg) |\n\n"
            "重绘 2 枚原创 SVG。\n",
            encoding="utf-8",
        )

    def test_valid_full_fixture_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_full_fixture(root)
            self.assertEqual(check_docs_hygiene(root), [])

    def test_rejects_broken_same_file_and_cross_file_anchors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_full_fixture(root)
            readme = root / "README.md"
            readme.write_text(
                readme.read_text(encoding="utf-8")
                + "\n[broken same](#missing-heading)\n"
                + "[broken cross](docs/DEPLOYMENT.md#旧标题锚点)\n"
                + "```md\n[ignored in fence](#not-a-real-heading)\n```\n"
                + "`[ignored in inline code](#also-not-real)`\n",
                encoding="utf-8",
            )
            errors = check_docs_hygiene(root)
            self.assertEqual(len(errors), 2, f"expected 2 anchor errors, got {errors}")
            self.assertTrue(any("README.md:" in err and "#missing-heading" in err for err in errors))
            self.assertTrue(any("README.md:" in err and "#旧标题锚点" in err for err in errors))

    def test_rejects_stale_hub_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_full_fixture(root)
            (root / "hub" / "VERSION").write_text("1.6.2\n", encoding="utf-8")
            errors = check_docs_hygiene(root)
            self.assertTrue(any("docs/HANDOFF.md" in err and "1.6.2" in err for err in errors), errors)
            self.assertTrue(any("docs/ROADMAP.md" in err and "1.6.2" in err for err in errors), errors)
            self.assertTrue(any("docs/DEPLOYMENT.md" in err and "1.6.2" in err for err in errors), errors)

    def test_rejects_missing_plugin_entries_and_stale_plugin_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_full_fixture(root)
            gamma_dir = root / "adapters" / "gamma"
            gamma_dir.mkdir(parents=True, exist_ok=True)
            (gamma_dir / "spec.json").write_text('{"id": "gamma", "version": "1.0.0"}\n', encoding="utf-8")
            errors = check_docs_hygiene(root)
            self.assertTrue(any("docs/HANDOFF.md" in err for err in errors), errors)
            self.assertTrue(any("docs/ROADMAP.md" in err for err in errors), errors)
            self.assertTrue(any("docs/VALIDATION.md" in err and "gamma" in err for err in errors), errors)
            self.assertTrue(any("docs/DEPLOYMENT.md" in err and "gamma" in err for err in errors), errors)
            self.assertTrue(any("docs/SECURITY_ARCHITECTURE.md" in err for err in errors), errors)
            self.assertTrue(any("docs/UPSTREAMS.md" in err for err in errors), errors)
            self.assertTrue(any("README.md" in err and "gamma" in err for err in errors), errors)

    def test_rejects_mismatched_original_svg_count_and_missing_svg_ref(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_full_fixture(root)
            (root / "assets" / "icons" / "gamma.svg").write_text("<svg/>\n", encoding="utf-8")
            errors = check_docs_hygiene(root)
            self.assertTrue(any("docs/UPSTREAMS.md" in err and "original SVG" in err for err in errors), errors)
            self.assertTrue(any("docs/UPSTREAMS.md" in err and "gamma.svg" in err for err in errors), errors)
            self.assertTrue(any("README.md" in err and "original icon" in err for err in errors), errors)
