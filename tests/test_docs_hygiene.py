"""Regression tests for scripts/check_docs_hygiene.py."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.check_docs_hygiene import HANDOFF_MAX_NONEMPTY_LINES, check_docs_hygiene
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
            ("PR #104", "补充实测详见 PR #104。"),
            ("/pull/104", "详见 [记录](https://github.com/org/repo/pull/104)。"),
            ("/commit/23c603a", "基线见 [提交](https://github.com/org/repo/commit/23c603a)。"),
            ("backticked short sha", "基线为 `d704ab2`。"),
        ]
        for label, snippet in bad_snippets:
            with self.subTest(bad=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _write_docs(root, handoff_text=VALID_HANDOFF + f"\n- {snippet}\n")
                errors = check_docs_hygiene(root)
                self.assertTrue(errors, f"expected error for {label}")

        good_snippets = [
            ("64-char sha256", "`b75e02cedf6244df4b18a9fe4f40fbb5f3c36f19c8b6150b687f47f8f9eb232a`"),
            ("alpha word", "`defaced`"),
            ("numeric id", "`1000000`"),
        ]
        for label, snippet in good_snippets:
            with self.subTest(good=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _write_docs(root, handoff_text=VALID_HANDOFF + f"\n- {snippet}\n")
                self.assertEqual(check_docs_hygiene(root), [], f"unexpected error for {label}")

    def test_enforces_validation_coverage_table_structure(self) -> None:
        duplicate_row = VALID_VALIDATION.replace(
            "---\n",
            "| Hub 安装、升级、恢复与共存 | 重复 | 待定 |\n\n---\n",
        )
        bare_version_row = VALID_VALIDATION.replace(
            "| Hub 安装、升级、恢复与共存 | 正常 | 待定 |",
            "| `1.0.10.499` | 正常 | 待定 |",
        )
        trailing_prose = VALID_VALIDATION.replace("---\n", "表后追加一段流水。\n\n---\n")
        trailing_list = VALID_VALIDATION.replace("---\n", "- 表后追加列表。\n\n---\n")

        for label, content in (
            ("duplicate capability", duplicate_row),
            ("bare version key", bare_version_row),
            ("trailing prose", trailing_prose),
            ("trailing list", trailing_list),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _write_docs(root, validation_text=content)
                self.assertTrue(check_docs_hygiene(root), f"expected error for {label}")

    def test_enforces_handoff_nonempty_line_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exact = "\n".join([f"- 条目 {i}" for i in range(HANDOFF_MAX_NONEMPTY_LINES)]) + "\n"
            _write_docs(root, handoff_text=exact)
            self.assertEqual(check_docs_hygiene(root), [])

            over = "\n".join([f"- 条目 {i}" for i in range(HANDOFF_MAX_NONEMPTY_LINES + 1)]) + "\n"
            _write_docs(root, handoff_text=over)
            self.assertTrue(check_docs_hygiene(root))
