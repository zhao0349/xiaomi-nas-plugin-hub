"""Tests for dynamic catalog githubMirrors signing, verification, and hot-update publication."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from hub.manifest import load_verified_catalog
from hub.signing import ensure_signing_key
from scripts.build_catalog import build_plugin_bundle
from scripts.prepare_catalog_branch import make_candidate, make_mirrors_candidate, verify_mirrors_candidate
from scripts.update_catalog_mirrors import prepare_mirrors_update, publish_mirrors_update
from tests._helpers import REPO_ROOT


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=cwd, text=True, encoding="utf-8").strip()


def _strip_yaml_comment(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    idx = value.find(" #")
    if idx != -1:
        value = value[:idx].rstrip()
    return value


def _parse_workflow_job_steps(workflow_text: str, job_name: str) -> list[dict[str, object]]:
    lines = workflow_text.splitlines()
    n = len(lines)

    def _indent(line: str) -> int:
        return len(line) - len(line.lstrip(" "))

    # Locate the target job under top-level `jobs:`.
    in_jobs = False
    job_indent: int | None = None
    i = 0
    while i < n:
        raw = lines[i]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        ind = _indent(raw)
        if ind == 0:
            in_jobs = stripped == "jobs:"
            i += 1
            continue
        if in_jobs and stripped == f"{job_name}:":
            job_indent = ind
            i += 1
            break
        i += 1

    if job_indent is None:
        raise AssertionError(f"Job {job_name!r} not found in workflow")

    # Locate `steps:` inside the target job.
    steps_indent: int | None = None
    while i < n:
        raw = lines[i]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        ind = _indent(raw)
        if ind <= job_indent:
            break
        if stripped == "steps:":
            steps_indent = ind
            i += 1
            break
        i += 1

    if steps_indent is None:
        raise AssertionError(f"`steps:` section not found in job {job_name!r}")

    steps: list[dict[str, object]] = []
    step_list_indent: int | None = None
    while i < n:
        raw = lines[i]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        ind = _indent(raw)
        if ind <= steps_indent:
            break
        if not stripped.startswith("- "):
            raise AssertionError(f"Unexpected line in steps list: {raw!r}")
        if step_list_indent is None:
            step_list_indent = ind
        elif ind != step_list_indent:
            break

        step: dict[str, object] = {}
        entry_indent = ind + 2
        first_pair = stripped[2:].strip()
        i += 1

        pending_pairs: list[tuple[int, str]] = [(entry_indent, first_pair)]
        while i < n:
            next_raw = lines[i]
            next_stripped = next_raw.strip()
            if not next_stripped or next_stripped.startswith("#"):
                i += 1
                continue
            next_ind = _indent(next_raw)
            if next_ind <= step_list_indent:
                break
            pending_pairs.append((next_ind, next_stripped))
            i += 1

        j = 0
        while j < len(pending_pairs):
            cur_ind, content = pending_pairs[j]
            if cur_ind != entry_indent or ":" not in content:
                j += 1
                continue
            key, rest = content.split(":", 1)
            key = key.strip()
            rest = rest.strip()
            j += 1
            if rest in ("|", "|-", "|+", ">", ">-", ">+"):
                block_lines: list[str] = []
                while j < len(pending_pairs) and pending_pairs[j][0] > entry_indent:
                    block_lines.append(pending_pairs[j][1])
                    j += 1
                step[key] = "\n".join(block_lines)
            elif rest == "":
                nested: dict[str, str] = {}
                while j < len(pending_pairs) and pending_pairs[j][0] > entry_indent:
                    sub_content = pending_pairs[j][1]
                    if ":" in sub_content:
                        sub_k, sub_v = sub_content.split(":", 1)
                        nested[sub_k.strip()] = _strip_yaml_comment(sub_v)
                    j += 1
                step[key] = nested
            else:
                step[key] = _strip_yaml_comment(rest)

        steps.append(step)

    return steps


class UpdateCatalogMirrorsTest(unittest.TestCase):
    def test_publish_workflow_pins_checkout_sha_and_scopes_git_credentials(self):
        workflow_path = REPO_ROOT / ".github/workflows/update-catalog-mirrors.yml"
        steps = _parse_workflow_job_steps(workflow_path.read_text(encoding="utf-8"), "publish")

        checkout_steps = [s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@")]
        self.assertEqual(len(checkout_steps), 1)
        checkout_with = checkout_steps[0].get("with")
        self.assertIsInstance(checkout_with, dict)
        self.assertEqual(checkout_with.get("ref"), "${{ github.sha }}")
        self.assertEqual(checkout_with.get("persist-credentials"), "false")

        publish_steps = [s for s in steps if s.get("name") == "Verify and publish updated catalog"]
        self.assertEqual(len(publish_steps), 1)
        publish_step = publish_steps[0]
        publish_env = publish_step.get("env")
        self.assertIsInstance(publish_env, dict)
        self.assertEqual(publish_env.get("GH_TOKEN"), "${{ github.token }}")

        run_lines = [line.strip() for line in str(publish_step.get("run", "")).splitlines() if line.strip()]
        self.assertIn("gh auth setup-git", run_lines)
        auth_idx = run_lines.index("gh auth setup-git")
        publish_cmd_indices = [
            idx for idx, line in enumerate(run_lines)
            if line.startswith("python3 scripts/update_catalog_mirrors.py publish")
        ]
        self.assertEqual(len(publish_cmd_indices), 1)
        self.assertLess(auth_idx, publish_cmd_indices[0])

    def test_make_and_verify_mirrors_candidate_preserves_plugins_and_supports_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            priv, pub = work / "priv.pem", work / "pub.pem"
            ensure_signing_key(priv, pub, create=True)

            adapter = work / "adapter"
            shutil.copytree(REPO_ROOT / "adapters/devicemanager", adapter)
            spec = json.loads((adapter / "spec.json").read_text(encoding="utf-8"))
            built = work / "built"
            entry = build_plugin_bundle(adapter, built, priv, release_tag=f"plugin-devicemanager-v{spec['version']}")
            cat1 = work / "cat1"
            make_candidate(
                current=None,
                entry=entry,
                asset=built / "bundles" / entry["assetName"],
                tag=entry["releaseTag"],
                public_key=pub,
                signing_key=priv,
                output=cat1,
            )

            cat2 = work / "cat2"
            make_mirrors_candidate(
                current=cat1,
                github_mirrors=["https://m1.example", "https://m2.example"],
                public_key=pub,
                signing_key=priv,
                output=cat2,
            )
            verify_mirrors_candidate(
                current=cat1,
                candidate=cat2,
                expected_mirrors=["https://m1.example", "https://m2.example"],
                public_key=pub,
            )
            doc2 = load_verified_catalog(cat2, pub)
            self.assertEqual(doc2["githubMirrors"], ["https://m1.example", "https://m2.example"])
            self.assertEqual(doc2["packages"], [entry])

            # Idempotent update preserves identical timestamp & signature bytes.
            cat_idem = work / "cat-idem"
            make_mirrors_candidate(
                current=cat2,
                github_mirrors=["https://m1.example", "https://m2.example"],
                public_key=pub,
                signing_key=priv,
                output=cat_idem,
            )
            self.assertEqual((cat_idem / "catalog.json").read_bytes(), (cat2 / "catalog.json").read_bytes())

            # Clearing to empty list works cleanly.
            cat3 = work / "cat3"
            make_mirrors_candidate(current=cat2, github_mirrors=[], public_key=pub, signing_key=priv, output=cat3)
            verify_mirrors_candidate(current=cat2, candidate=cat3, expected_mirrors=[], public_key=pub)
            self.assertEqual(load_verified_catalog(cat3, pub)["githubMirrors"], [])

            # Tampering outside githubMirrors is rejected.
            tampered = work / "tampered"
            shutil.copytree(cat3, tampered)
            doc_t = json.loads((tampered / "catalog.json").read_text(encoding="utf-8"))
            doc_t["packages"] = []
            (tampered / "catalog.json").write_text(json.dumps(doc_t), encoding="utf-8")
            with self.assertRaises(Exception):
                verify_mirrors_candidate(current=cat2, candidate=tampered, expected_mirrors=[], public_key=pub)

    @unittest.skipUnless(shutil.which("git") is not None, "git executable required")
    def test_prepare_and_publish_mirrors_update_advances_catalog_branch_and_guards_race(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            priv, pub = work / "priv.pem", work / "pub.pem"
            ensure_signing_key(priv, pub, create=True)

            adapter = work / "adapter"
            shutil.copytree(REPO_ROOT / "adapters/devicemanager", adapter)
            spec = json.loads((adapter / "spec.json").read_text(encoding="utf-8"))
            built = work / "built"
            entry = build_plugin_bundle(adapter, built, priv, release_tag=f"plugin-devicemanager-v{spec['version']}")
            cat = work / "initial-cat"
            make_candidate(
                current=None,
                entry=entry,
                asset=built / "bundles" / entry["assetName"],
                tag=entry["releaseTag"],
                public_key=pub,
                signing_key=priv,
                output=cat,
            )

            bare = work / "origin.git"
            _git(work, "init", "--bare", str(bare))
            repo = work / "repo"
            _git(work, "clone", str(bare), str(repo))
            _git(repo, "config", "user.name", "Tester")
            _git(repo, "config", "user.email", "tester@example.invalid")
            _git(repo, "checkout", "--orphan", "catalog")
            shutil.copytree(cat, repo, dirs_exist_ok=True)
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "initial catalog")
            _git(repo, "push", "origin", "catalog")

            staged = work / "staged"
            new_mirrors = ["https://fast-one.example", "https://fast-two.example"]
            prepare_mirrors_update(
                mirrors=new_mirrors,
                signing_key=priv,
                output=staged,
                repo_dir=repo,
                public_key=pub,
                allow_custom_key=True,
            )
            pushed = publish_mirrors_update(mirrors=new_mirrors, input_dir=staged, repo_dir=repo, public_key=pub)
            self.assertTrue(pushed)

            # Verify remote catalog branch contains updated githubMirrors.
            exported = work / "exported"
            exported.mkdir()
            (exported / "icons").mkdir()
            for name in ("catalog.json", "catalog.json.sig", "icons/devicemanager.png"):
                (exported / name).write_bytes(
                    subprocess.check_output(["git", "show", f"origin/catalog:{name}"], cwd=repo)
                )
            self.assertEqual(load_verified_catalog(exported, pub)["githubMirrors"], new_mirrors)

            # Re-publishing the same stage when catalog is already updated returns False (idempotent).
            self.assertFalse(publish_mirrors_update(mirrors=new_mirrors, input_dir=staged, repo_dir=repo, public_key=pub))
