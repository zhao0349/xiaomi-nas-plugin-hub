"""Regression tests for Dependabot configuration and auto-merge policy gates."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
import unittest

from tests._helpers import REPO_ROOT


DEPENDABOT_YML = REPO_ROOT / ".github" / "dependabot.yml"
DEPENDABOT_MERGE_YML = REPO_ROOT / ".github" / "workflows" / "dependabot-merge.yml"
TEST_SHA = "a" * 40


def _extract_python_blocks(workflow_text: str) -> list[str]:
    pattern = re.compile(
        r"python3 - <<'PY'\n(.*?)\n[ \t]*PY\b",
        re.DOTALL,
    )
    blocks = [textwrap.dedent(match.group(1)) for match in pattern.finditer(workflow_text)]
    if len(blocks) != 2:
        raise AssertionError(f"Expected 2 embedded Python blocks in dependabot-merge.yml, found {len(blocks)}")
    return blocks


def _commit_body(updates: list[dict[str, str]]) -> str:
    lines = ["Bumps dependencies.", "", "---", "updated-dependencies:"]
    for item in updates:
        first = True
        for key, value in item.items():
            prefix = "- " if first else "  "
            lines.append(f"{prefix}{key}: {value}")
            first = False
    lines.append("...")
    return "\n".join(lines)


def _base_pr(
    *,
    head_branch: str,
    files: list[str],
    commits: list[dict] | None = None,
    author: str = "app/dependabot",
    base_ref: str = "main",
    is_cross_repo: bool = False,
    head_oid: str = TEST_SHA,
    state: str = "OPEN",
) -> dict:
    return {
        "state": state,
        "author": {"login": author},
        "baseRefName": base_ref,
        "isCrossRepository": is_cross_repo,
        "headRefName": head_branch,
        "headRefOid": head_oid,
        "files": [{"path": path} for path in files],
        "commits": commits if commits is not None else [],
    }


class DependabotConfigAndAutoMergeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dependabot_text = DEPENDABOT_YML.read_text(encoding="utf-8")
        cls.workflow_text = DEPENDABOT_MERGE_YML.read_text(encoding="utf-8")
        cls.eligibility_script, cls.checks_script = _extract_python_blocks(cls.workflow_text)

    def _run_eligibility(
        self,
        pr_payload: dict,
        *,
        tested_sha: str = TEST_SHA,
        workflow_head_branch: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["PR_JSON"] = json.dumps(pr_payload)
        env["TESTED_SHA"] = tested_sha
        env["WORKFLOW_HEAD_BRANCH"] = (
            pr_payload["headRefName"] if workflow_head_branch is None else workflow_head_branch
        )
        return subprocess.run(
            [sys.executable, "-c", self.eligibility_script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def _run_checks_gate(
        self,
        checks_payload: dict,
        *,
        tested_sha: str = TEST_SHA,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["CHECKS_JSON"] = json.dumps(checks_payload)
        env["TESTED_SHA"] = tested_sha
        return subprocess.run(
            [sys.executable, "-c", self.checks_script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_dependabot_yml_covers_pip_npm_and_github_actions(self) -> None:
        text = self.dependabot_text
        self.assertIn("version: 2", text)
        self.assertIn('package-ecosystem: "pip"', text)
        self.assertIn('directory: "/companion/pcbackup"', text)
        self.assertIn('package-ecosystem: "npm"', text)
        self.assertIn('package-ecosystem: "github-actions"', text)
        self.assertEqual(text.count('timezone: "Asia/Shanghai"'), 3)
        self.assertEqual(text.count('interval: "weekly"'), 2)
        self.assertEqual(text.count("open-pull-requests-limit:"), 2)
        self.assertEqual(text.count("cooldown:"), 2)
        self.assertEqual(text.count("default-days: 7"), 2)
        self.assertIn("frontend-minor-and-patch:", text)
        self.assertIn("github-actions-minor-and-patch:", text)
        self.assertNotIn('- "major"', text)

    def test_workflow_if_filter_covers_expected_branch_prefixes(self) -> None:
        self.assertIn("dependabot/pip/companion/pcbackup/", self.workflow_text)
        self.assertIn("dependabot/npm_and_yarn/", self.workflow_text)
        self.assertIn("dependabot/github_actions/", self.workflow_text)

    def test_allows_existing_pip_pcbackup_pr_unchanged(self) -> None:
        pr = _base_pr(
            head_branch="dependabot/pip/companion/pcbackup/windows-packaging-1234",
            files=["companion/pcbackup/requirements-build.txt"],
        )
        result = self._run_eligibility(pr)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_allows_grouped_npm_minor_and_patch_pr(self) -> None:
        pr = _base_pr(
            head_branch="dependabot/npm_and_yarn/frontend-minor-and-patch-abc123",
            files=["package.json", "package-lock.json"],
            commits=[
                {
                    "oid": TEST_SHA,
                    "messageBody": _commit_body(
                        [
                            {
                                "dependency-name": "vite",
                                "dependency-version": "6.5.0",
                                "update-type": "version-update:semver-minor",
                            },
                            {
                                "dependency-name": "typescript",
                                "dependency-version": "5.8.3",
                                "update-type": "version-update:semver-patch",
                            },
                        ]
                    ),
                }
            ],
        )
        result = self._run_eligibility(pr)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_allows_npm_lockfile_only_security_patch(self) -> None:
        pr = _base_pr(
            head_branch="dependabot/npm_and_yarn/esbuild-0.25.1",
            files=["package-lock.json"],
            commits=[
                {
                    "oid": TEST_SHA,
                    "messageBody": _commit_body(
                        [
                            {
                                "dependency-name": "esbuild",
                                "dependency-version": "0.25.1",
                                "update-type": "security:patch",
                            }
                        ]
                    ),
                }
            ],
        )
        result = self._run_eligibility(pr)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_rejects_npm_major_update(self) -> None:
        pr = _base_pr(
            head_branch="dependabot/npm_and_yarn/vite-7.0.0",
            files=["package.json", "package-lock.json"],
            commits=[
                {
                    "oid": TEST_SHA,
                    "messageBody": _commit_body(
                        [
                            {
                                "dependency-name": "vite",
                                "dependency-version": "7.0.0",
                                "update-type": "version-update:semver-major",
                            }
                        ]
                    ),
                }
            ],
        )
        result = self._run_eligibility(pr)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("non-allowlisted update-type", result.stdout)

    def test_rejects_npm_pr_touching_unapproved_file(self) -> None:
        pr = _base_pr(
            head_branch="dependabot/npm_and_yarn/frontend-minor-and-patch-abc123",
            files=["package.json", "vite.config.mts"],
            commits=[
                {
                    "oid": TEST_SHA,
                    "messageBody": _commit_body(
                        [
                            {
                                "dependency-name": "vite",
                                "dependency-version": "6.4.7",
                                "update-type": "version-update:semver-patch",
                            }
                        ]
                    ),
                }
            ],
        )
        result = self._run_eligibility(pr)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Disallowed files", result.stdout)

    def test_allows_github_actions_patch_and_minor_on_safe_workflows(self) -> None:
        pr = _base_pr(
            head_branch="dependabot/github_actions/github-actions-minor-and-patch-9999",
            files=[
                ".github/workflows/ci.yml",
                ".github/workflows/dependency-review.yml",
            ],
            commits=[
                {
                    "oid": TEST_SHA,
                    "messageBody": _commit_body(
                        [
                            {
                                "dependency-name": "actions/dependency-review-action",
                                "dependency-version": "5.1.0",
                                "update-type": "version-update:semver-minor",
                            },
                            {
                                "dependency-name": "actions/setup-node",
                                "dependency-version": "7.0.1",
                                "update-type": "version-update:semver-patch",
                            },
                        ]
                    ),
                }
            ],
        )
        result = self._run_eligibility(pr)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_rejects_github_actions_major_update(self) -> None:
        pr = _base_pr(
            head_branch="dependabot/github_actions/actions-checkout-8",
            files=[".github/workflows/ci.yml"],
            commits=[
                {
                    "oid": TEST_SHA,
                    "messageBody": _commit_body(
                        [
                            {
                                "dependency-name": "actions/checkout",
                                "dependency-version": "8.0.0",
                                "update-type": "version-update:semver-major",
                            }
                        ]
                    ),
                }
            ],
        )
        result = self._run_eligibility(pr)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("non-allowlisted update-type", result.stdout)

    def test_rejects_github_actions_pr_touching_sensitive_workflows(self) -> None:
        for sensitive in (".github/workflows/release.yml", ".github/workflows/dependabot-merge.yml"):
            with self.subTest(workflow=sensitive):
                pr = _base_pr(
                    head_branch="dependabot/github_actions/github-actions-minor-and-patch-9999",
                    files=[".github/workflows/ci.yml", sensitive],
                    commits=[
                        {
                            "oid": TEST_SHA,
                            "messageBody": _commit_body(
                                [
                                    {
                                        "dependency-name": "actions/checkout",
                                        "dependency-version": "7.0.2",
                                        "update-type": "version-update:semver-patch",
                                    }
                                ]
                            ),
                        }
                    ],
                )
                result = self._run_eligibility(pr)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Disallowed files", result.stdout)

    def test_rejects_security_and_metadata_violations(self) -> None:
        valid_commits = [
            {
                "oid": TEST_SHA,
                "messageBody": _commit_body(
                    [
                        {
                            "dependency-name": "vite",
                            "dependency-version": "6.4.7",
                            "update-type": "version-update:semver-patch",
                        }
                    ]
                ),
            }
        ]
        cases = [
            (
                "wrong author",
                _base_pr(
                    head_branch="dependabot/npm_and_yarn/frontend-minor-and-patch-1",
                    files=["package.json"],
                    commits=valid_commits,
                    author="someone-else",
                ),
            ),
            (
                "wrong base branch",
                _base_pr(
                    head_branch="dependabot/npm_and_yarn/frontend-minor-and-patch-1",
                    files=["package.json"],
                    commits=valid_commits,
                    base_ref="develop",
                ),
            ),
            (
                "cross repository",
                _base_pr(
                    head_branch="dependabot/npm_and_yarn/frontend-minor-and-patch-1",
                    files=["package.json"],
                    commits=valid_commits,
                    is_cross_repo=True,
                ),
            ),
            (
                "sha mismatch",
                _base_pr(
                    head_branch="dependabot/npm_and_yarn/frontend-minor-and-patch-1",
                    files=["package.json"],
                    commits=valid_commits,
                    head_oid="b" * 40,
                ),
            ),
            (
                "missing dependabot metadata",
                _base_pr(
                    head_branch="dependabot/npm_and_yarn/frontend-minor-and-patch-1",
                    files=["package.json"],
                    commits=[{"oid": TEST_SHA, "messageBody": "Manual commit without metadata"}],
                ),
            ),
        ]
        for label, pr in cases:
            with self.subTest(case=label):
                result = self._run_eligibility(pr)
                self.assertNotEqual(result.returncode, 0)

    def test_required_checks_gate_requires_dependency_review_success(self) -> None:
        passing = {
            "headRefOid": TEST_SHA,
            "statusCheckRollup": [
                {"name": "Classify changes and check documentation", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"name": "Dependency review", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        }
        ok = self._run_checks_gate(passing)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

        missing_dep_review = {
            "headRefOid": TEST_SHA,
            "statusCheckRollup": [
                {"name": "Classify changes and check documentation", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        }
        fail_missing = self._run_checks_gate(missing_dep_review)
        self.assertNotEqual(fail_missing.returncode, 0)

        sha_changed = {
            "headRefOid": "c" * 40,
            "statusCheckRollup": [
                {"name": "Dependency review", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        }
        fail_sha = self._run_checks_gate(sha_changed)
        self.assertNotEqual(fail_sha.returncode, 0)


if __name__ == "__main__":
    unittest.main()
