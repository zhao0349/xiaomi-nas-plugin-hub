"""Regression tests for scripts/check_docs_hygiene.py."""

from __future__ import annotations

import re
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

    def test_sdk_release_docs_match_published_releases(self) -> None:
        ext_doc = (REPO_ROOT / "docs" / "EXTENSION_DEVELOPMENT.md").read_text(encoding="utf-8")
        self.assertNotRegex(
            ext_doc,
            r"sdk-vX\.Y\.Z[^\n]*从\s*`?1\.6\.0`?\s*起步",
            "docs/EXTENSION_DEVELOPMENT.md must not claim standalone sdk-vX.Y.Z tags start at 1.6.0",
        )
        self.assertRegex(
            ext_doc,
            r"sdk-vX\.Y\.Z[^\n]*从\s*`?1\.6\.1`?\s*起步",
            "docs/EXTENSION_DEVELOPMENT.md should state standalone sdk-vX.Y.Z tags start at 1.6.1",
        )

        deploy_lines = (REPO_ROOT / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8").splitlines()
        release_example_lines = [
            line for line in deploy_lines if "docs/releases/<标签>.md" in line
        ]
        self.assertTrue(
            release_example_lines,
            "expected docs/releases/<标签>.md example line in docs/DEPLOYMENT.md",
        )

        releases_dir = REPO_ROOT / "docs" / "releases"
        cited_files: list[str] = []
        for line in release_example_lines:
            cited_files.extend(re.findall(r"`([A-Za-z0-9._-]+\.md)`", line))
        self.assertTrue(
            cited_files,
            "expected at least one release note filename example on the docs/releases/<标签>.md line",
        )
        for filename in cited_files:
            with self.subTest(release_note=filename):
                self.assertTrue(
                    (releases_dir / filename).is_file(),
                    f"docs/DEPLOYMENT.md cites missing release note example: docs/releases/{filename}",
                )
