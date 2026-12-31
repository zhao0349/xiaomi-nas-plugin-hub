"""Regression tests for scripts/check_docs_hygiene.py."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.check_docs_hygiene import REQUIRED_AGENTS_COMMANDS, check_docs_hygiene
from tests._helpers import REPO_ROOT


VALID_AGENTS = """# AGENTS.md — Xiaomi NAS Plugin Hub

## 5. 环境与工具约定

### 常用本地验证命令

- `python -X utf8 -m unittest discover -s tests -v`
- `python -X utf8 -m unittest discover -s tests -p test_frontend_build_gate.py -v`
- `npm run typecheck:demo && npm run build:demo && npm run test:demo`
- `git diff --check`
- `python -X utf8 scripts/check_docs_hygiene.py`
"""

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


def _write_docs(
    root: Path,
    validation_text: str = VALID_VALIDATION,
    handoff_text: str = VALID_HANDOFF,
    agents_text: str = VALID_AGENTS,
) -> None:
    docs = root / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "VALIDATION.md").write_text(validation_text, encoding="utf-8")
    (docs / "HANDOFF.md").write_text(handoff_text, encoding="utf-8")
    (root / "AGENTS.md").write_text(agents_text, encoding="utf-8")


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

    def test_enforces_agents_local_verification_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_docs(root)
            (root / "AGENTS.md").unlink()
            errors = check_docs_hygiene(root)
            self.assertEqual(len(errors), 1)
            self.assertIn("AGENTS.md: required file does not exist", errors[0])

        for command in REQUIRED_AGENTS_COMMANDS:
            with self.subTest(missing=command), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                stripped = "\n".join(
                    line for line in VALID_AGENTS.splitlines() if command not in line
                )
                _write_docs(root, agents_text=stripped)
                errors = check_docs_hygiene(root)
                self.assertTrue(
                    any(command in err for err in errors),
                    f"expected missing command '{command}' in errors, got {errors}",
                )
