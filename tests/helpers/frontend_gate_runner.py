"""Concurrent buffered runner for the frontend build, lint, typecheck, unit test, and picker gates."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import sys
import time


def run_picker_interactions() -> bool:
    return os.environ.get("RUN_PICKER_INTERACTIONS", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


@dataclass(frozen=True)
class CheckResult:
    label: str
    returncode: int
    duration_s: float
    output: str


def run_buffered_command(
    label: str,
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
) -> CheckResult:
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except Exception as exc:
        duration_s = time.monotonic() - started
        return CheckResult(
            label=label,
            returncode=1,
            duration_s=duration_s,
            output=f"Command execution failed ({type(exc).__name__}: {exc})",
        )
    duration_s = time.monotonic() - started
    return CheckResult(
        label=label,
        returncode=proc.returncode,
        duration_s=duration_s,
        output=proc.stdout or "",
    )


def format_check_report(result: CheckResult) -> str:
    status = "PASS" if result.returncode == 0 else "FAIL"
    header = f"=== [{status}] {result.label} (exit={result.returncode}, {result.duration_s:.2f}s) ==="
    body = result.output.rstrip()
    return f"{header}\n{body}" if body else header


def _collect_future_results(
    label: str,
    future: Future[CheckResult] | Future[list[CheckResult]],
) -> list[CheckResult]:
    try:
        value = future.result()
    except Exception as exc:
        return [
            CheckResult(
                label=label,
                returncode=1,
                duration_s=0.0,
                output=f"Unexpected error while running {label} ({type(exc).__name__}: {exc})",
            )
        ]
    return value if isinstance(value, list) else [value]


def run_concurrent_frontend_checks(
    *,
    repo_root: Path,
    npm_bin: str,
    build_env: dict[str, str],
    collect_nvr_chunks: Callable[[], list[Path]],
    nvr_chunks_before: list[Path],
    hashes_before: dict[Path, str],
    sha256_fn: Callable[[Path], str],
    include_picker: bool | None = None,
) -> tuple[list[CheckResult], str | None]:
    """Run lint, typecheck, unit tests, and build->freshness->(opt-in picker) concurrently."""
    should_run_picker = run_picker_interactions() if include_picker is None else include_picker

    def _run_build_and_post_checks() -> list[CheckResult]:
        chain_results: list[CheckResult] = []
        build_result = run_buffered_command(
            "npm run build:bundle",
            [npm_bin, "run", "build:bundle"],
            cwd=repo_root,
            env=build_env,
        )
        chain_results.append(build_result)
        if build_result.returncode != 0:
            return chain_results

        freshness_started = time.monotonic()
        freshness_errors: list[str] = []
        nvr_chunks_after: list[Path] = []
        try:
            nvr_chunks_after = collect_nvr_chunks()
            after_rel = [p.relative_to(repo_root).as_posix() for p in nvr_chunks_after]
            before_rel = [p.relative_to(repo_root).as_posix() for p in nvr_chunks_before]
            if after_rel != before_rel:
                freshness_errors.append(
                    "adapters/nvr/ui/assets/chunks/*.js is out of sync with frontend/src; "
                    f"run 'npm run build' (before={before_rel}, after={after_rel})"
                )
        except Exception as exc:
            freshness_errors.append(
                "Failed to inspect adapters/nvr/ui/assets/chunks/*.js after build "
                f"({type(exc).__name__}: {exc}); run 'npm run build'"
            )

        for path, digest_before in hashes_before.items():
            try:
                rel = path.relative_to(repo_root).as_posix()
            except ValueError:
                rel = str(path)
            try:
                digest_after = sha256_fn(path)
            except FileNotFoundError as exc:
                freshness_errors.append(
                    f"{rel} is missing after build ({type(exc).__name__}: {exc}); run 'npm run build'"
                )
                continue
            except Exception as exc:
                freshness_errors.append(
                    f"Failed to read {rel} after build ({type(exc).__name__}: {exc}); run 'npm run build'"
                )
                continue
            if digest_after != digest_before:
                freshness_errors.append(
                    f"{rel} is out of sync with frontend/src; run 'npm run build'"
                )
        freshness_duration = time.monotonic() - freshness_started
        chain_results.append(
            CheckResult(
                label="bundle freshness",
                returncode=1 if freshness_errors else 0,
                duration_s=freshness_duration,
                output="\n".join(freshness_errors)
                if freshness_errors
                else f"Verified {len(hashes_before)} tracked bundle files and {len(nvr_chunks_after)} NVR chunks.",
            )
        )

        if should_run_picker:
            chain_results.append(
                run_buffered_command(
                    "scripts/check_picker_interactions.py",
                    [sys.executable, "-X", "utf8", "scripts/check_picker_interactions.py"],
                    cwd=repo_root,
                    env=build_env,
                )
            )
        return chain_results

    with ThreadPoolExecutor(max_workers=4) as executor:
        lint_future = executor.submit(
            run_buffered_command,
            "npm run lint",
            [npm_bin, "run", "lint"],
            cwd=repo_root,
            env=build_env,
        )
        typecheck_future = executor.submit(
            run_buffered_command,
            "npm run typecheck",
            [npm_bin, "run", "typecheck"],
            cwd=repo_root,
            env=build_env,
        )
        unit_future = executor.submit(
            run_buffered_command,
            "npm run test:unit",
            [npm_bin, "run", "test:unit"],
            cwd=repo_root,
            env=build_env,
        )
        build_chain_future = executor.submit(_run_build_and_post_checks)

        results: list[CheckResult] = [
            *_collect_future_results("npm run lint", lint_future),
            *_collect_future_results("npm run typecheck", typecheck_future),
            *_collect_future_results("npm run test:unit", unit_future),
            *_collect_future_results("build chain", build_chain_future),
        ]

    for result in results:
        print(format_check_report(result), flush=True)

    failures = [result for result in results if result.returncode != 0]
    if not failures:
        return results, None

    summary = ", ".join(
        f"{result.label} (exit={result.returncode}, {result.duration_s:.2f}s)"
        for result in failures
    )
    details = "\n\n".join(format_check_report(result) for result in failures)
    return results, f"Frontend verification checks failed: {summary}\n\n{details}"
