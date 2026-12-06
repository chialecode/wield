"""Two-tier quality gate for Wield (zero third-party dependencies).

Usage:
    python -B scripts/check.py --quick   # Local quick gate (pre-push & daily dev)
    python -B scripts/check.py --ci      # CI required check (`repository-quality`)
    python -B scripts/check.py           # Full gate (adds online deps audit & rehearsal)

Uses Python 3.12 standard library only. Runs quietly with zero popups (`WIELD_QUIET=1`,
`QT_QPA_PLATFORM=offscreen`, `CREATE_NO_WINDOW`). Automatically enables `uv` Ruff /
Pyright / pytest / compliance gates as soon as `pyproject.toml` lands in MVP-1+.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

sys.dont_write_bytecode = True

GIT_HOOK_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX",
)


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class StepResult:
    name: str
    status: str  # "passed" | "failed" | "not-run"
    duration_seconds: float
    detail: str = ""
    output: str = ""


RunnerFn = Callable[[list[str], Path, dict[str, str]], CommandResult]
ToolFinderFn = Callable[[str], str | None]


def find_tool(
    name: str,
    *,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Locate an executable on PATH."""
    effective_env = env if env is not None else os.environ
    return shutil.which(name, path=effective_env.get("PATH"))


def build_tool_env(
    tool_path: str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build quiet subprocess environment and strip inherited Git hook variables."""
    env = dict(base_env if base_env is not None else os.environ)
    for var in GIT_HOOK_ENV_VARS:
        env.pop(var, None)
    env["WIELD_QUIET"] = "1"
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if tool_path:
        parent = str(Path(tool_path).resolve().parent)
        current_path = env.get("PATH", "")
        parts = current_path.split(os.pathsep) if current_path else []
        if not any(os.path.normcase(p) == os.path.normcase(parent) for p in parts):
            env["PATH"] = f"{parent}{os.pathsep}{current_path}" if current_path else parent
    return env


def default_runner(cmd: list[str], cwd: Path, env: dict[str, str]) -> CommandResult:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            check=False,
        )
        return CommandResult(proc.returncode, proc.stdout, proc.stderr)
    except OSError as exc:
        return CommandResult(127, "", str(exc))


def _summarize_failure(res: CommandResult) -> str:
    combined = (res.stderr.strip() or res.stdout.strip()).splitlines()
    if not combined:
        return f"exit code {res.returncode}"
    tail = " | ".join(line.strip() for line in combined[-6:] if line.strip())
    return f"exit code {res.returncode}: {tail[:400]}"


def _format_failure_output(res: CommandResult, max_lines: int = 60) -> str:
    parts = [text.strip() for text in (res.stdout, res.stderr) if text.strip()]
    if not parts:
        return ""
    lines = "\n".join(parts).splitlines()
    if len(lines) > max_lines:
        lines = [f"... ({len(lines) - max_lines} earlier line(s) omitted) ...", *lines[-max_lines:]]
    return "\n".join(lines)


def check_python_version_step(
    root: Path,
    *,
    version_info: tuple[int, int] | None = None,
) -> StepResult:
    t0 = time.monotonic()
    version_file = root / ".python-version"
    if not version_file.is_file():
        return StepResult("python-version", "failed", time.monotonic() - t0, "missing .python-version")
    expected = version_file.read_text(encoding="utf-8").strip()
    if not expected:
        return StepResult("python-version", "failed", time.monotonic() - t0, ".python-version is empty")

    actual_pair = version_info if version_info is not None else (sys.version_info.major, sys.version_info.minor)
    actual_str = f"{actual_pair[0]}.{actual_pair[1]}"
    expected_parts = expected.split(".")
    expected_pair = ".".join(expected_parts[:2])
    if actual_str != expected_pair:
        return StepResult(
            "python-version",
            "failed",
            time.monotonic() - t0,
            f".python-version expects {expected}, but active Python is {actual_str}",
        )
    return StepResult("python-version", "passed", time.monotonic() - t0, f"Python {actual_str}")


def check_docs_step(root: Path, runner: RunnerFn) -> StepResult:
    t0 = time.monotonic()
    script = root / "scripts" / "check_docs.py"
    if not script.is_file():
        return StepResult("docs", "failed", time.monotonic() - t0, "missing scripts/check_docs.py")
    res = runner([sys.executable, "-B", str(script), "--root", str(root)], root, build_tool_env())
    if res.returncode != 0:
        return StepResult(
            "docs", "failed", time.monotonic() - t0, _summarize_failure(res), _format_failure_output(res)
        )
    return StepResult("docs", "passed", time.monotonic() - t0)


def check_git_diff_step(root: Path, runner: RunnerFn, tool_finder: ToolFinderFn) -> StepResult:
    t0 = time.monotonic()
    git = tool_finder("git")
    if not git:
        return StepResult("git-diff", "failed", time.monotonic() - t0, "git executable not found")
    env = build_tool_env(git)
    has_head = runner([git, "rev-parse", "--verify", "HEAD"], root, env)
    cmd = [git, "diff", "--check", "HEAD"] if has_head.returncode == 0 else [git, "diff", "--check"]
    res = runner(cmd, root, env)
    if res.returncode != 0:
        return StepResult(
            "git-diff", "failed", time.monotonic() - t0, _summarize_failure(res), _format_failure_output(res)
        )
    return StepResult("git-diff", "passed", time.monotonic() - t0)


def check_scripts_tests_step(root: Path, runner: RunnerFn) -> StepResult:
    t0 = time.monotonic()
    scripts_dir = root / "scripts"
    test_files = sorted(scripts_dir.glob("test_*.py")) if scripts_dir.is_dir() else []
    if not test_files:
        return StepResult("scripts-tests", "failed", time.monotonic() - t0, "no scripts/test_*.py files found")

    env = build_tool_env()
    for test_file in test_files:
        res = runner([sys.executable, "-B", str(test_file)], root, env)
        if res.returncode != 0:
            return StepResult(
                "scripts-tests",
                "failed",
                time.monotonic() - t0,
                f"{test_file.name}: {_summarize_failure(res)}",
                _format_failure_output(res),
            )
    names = ", ".join(p.name for p in test_files)
    return StepResult("scripts-tests", "passed", time.monotonic() - t0, f"{len(test_files)} suite(s): {names}")


def _run_python_script_step(
    name: str,
    script_rel: str,
    args: list[str],
    root: Path,
    runner: RunnerFn,
) -> StepResult:
    t0 = time.monotonic()
    script = root / script_rel
    if not script.is_file():
        return StepResult(name, "failed", time.monotonic() - t0, f"missing {script_rel}")
    res = runner([sys.executable, "-B", str(script), *args], root, build_tool_env())
    if res.returncode != 0:
        return StepResult(
            name, "failed", time.monotonic() - t0, _summarize_failure(res), _format_failure_output(res)
        )
    return StepResult(name, "passed", time.monotonic() - t0)


def _run_uv_step(
    name: str,
    uv_args: list[str],
    root: Path,
    runner: RunnerFn,
    tool_finder: ToolFinderFn,
) -> StepResult:
    t0 = time.monotonic()
    uv = tool_finder("uv")
    if not uv:
        return StepResult(name, "failed", time.monotonic() - t0, "uv executable not found (required by pyproject.toml)")
    res = runner([uv, *uv_args], root, build_tool_env(uv))
    if res.returncode != 0:
        return StepResult(
            name, "failed", time.monotonic() - t0, _summarize_failure(res), _format_failure_output(res)
        )
    return StepResult(name, "passed", time.monotonic() - t0)


def check_python_workspace_steps(
    root: Path,
    runner: RunnerFn,
    tool_finder: ToolFinderFn,
    *,
    include_integration: bool,
) -> list[StepResult]:
    """Run uv/Ruff/Pyright/pytest/compliance checks automatically once pyproject.toml exists."""
    if not (root / "pyproject.toml").is_file():
        skipped = [
            StepResult("ruff-check", "not-run", 0.0, "pyproject.toml not present yet (M1 framework stage)"),
            StepResult("ruff-format", "not-run", 0.0, "pyproject.toml not present yet (M1 framework stage)"),
            StepResult("pyright", "not-run", 0.0, "pyproject.toml not present yet (M1 framework stage)"),
            StepResult("pytest-unit", "not-run", 0.0, "pyproject.toml not present yet (M1 framework stage)"),
            StepResult("pytest-compliance", "not-run", 0.0, "pyproject.toml not present yet (M1 framework stage)"),
        ]
        if include_integration:
            skipped.append(
                StepResult("pytest-integration", "not-run", 0.0, "pyproject.toml not present yet (M1 framework stage)")
            )
        return skipped

    results: list[StepResult] = [
        _run_uv_step("ruff-check", ["run", "ruff", "check", "."], root, runner, tool_finder),
        _run_uv_step("ruff-format", ["run", "ruff", "format", "--check", "."], root, runner, tool_finder),
        _run_uv_step("pyright", ["run", "pyright"], root, runner, tool_finder),
    ]

    unit_dir = root / "tests" / "unit"
    tests_dir = root / "tests"
    if unit_dir.is_dir():
        results.append(_run_uv_step("pytest-unit", ["run", "pytest", "tests/unit"], root, runner, tool_finder))
    elif tests_dir.is_dir():
        results.append(_run_uv_step("pytest-unit", ["run", "pytest", "tests"], root, runner, tool_finder))
    else:
        results.append(StepResult("pytest-unit", "not-run", 0.0, "tests/ directory not present yet"))

    compliance_dir = root / "tests" / "compliance"
    if compliance_dir.is_dir():
        results.append(
            _run_uv_step("pytest-compliance", ["run", "pytest", "tests/compliance"], root, runner, tool_finder)
        )
    else:
        results.append(StepResult("pytest-compliance", "not-run", 0.0, "tests/compliance/ not present yet"))

    if include_integration:
        integration_dir = root / "tests" / "integration"
        if integration_dir.is_dir():
            results.append(
                _run_uv_step("pytest-integration", ["run", "pytest", "tests/integration"], root, runner, tool_finder)
            )
        else:
            results.append(StepResult("pytest-integration", "not-run", 0.0, "tests/integration/ not present yet"))

    return results


def run_gate(
    root: Path,
    *,
    mode: str = "full",
    platform: str | None = None,
    runner: RunnerFn | None = None,
    tool_finder: ToolFinderFn | None = None,
    python_version_info: tuple[int, int] | None = None,
) -> tuple[int, list[StepResult]]:
    """Run quick, ci, or full quality gate and return (exit_code, step_results)."""
    root = root.resolve()
    effective_platform = platform if platform is not None else sys.platform
    exec_cmd = runner if runner is not None else default_runner
    locate = tool_finder if tool_finder is not None else find_tool

    results: list[StepResult] = [
        check_python_version_step(root, version_info=python_version_info),
        check_docs_step(root, exec_cmd),
        check_git_diff_step(root, exec_cmd, locate),
        check_scripts_tests_step(root, exec_cmd),
        _run_python_script_step(
            "deps-offline",
            "scripts/deps.py",
            ["--offline", "--root", str(root)],
            root,
            exec_cmd,
        ),
    ]

    results.extend(
        check_python_workspace_steps(
            root,
            exec_cmd,
            locate,
            include_integration=(mode == "full"),
        )
    )

    if mode == "full":
        results.append(
            _run_python_script_step(
                "deps-audit",
                "scripts/deps.py",
                ["--audit", "--root", str(root)],
                root,
                exec_cmd,
            )
        )
        package_script = root / "scripts" / "package.py"
        if not package_script.is_file():
            results.append(
                StepResult("package-rehearsal", "not-run", 0.0, "scripts/package.py not present yet (planned MVP-2)")
            )
        elif effective_platform != "win32":
            results.append(
                StepResult(
                    "package-rehearsal",
                    "not-run",
                    0.0,
                    f"Windows-only packaging rehearsal skipped on {effective_platform}",
                )
            )
        elif any(step.status == "failed" for step in results):
            results.append(StepResult("package-rehearsal", "not-run", 0.0, "skipped after earlier gate failure"))
        else:
            results.append(
                _run_python_script_step("package-rehearsal", "scripts/package.py", ["--rehearsal"], root, exec_cmd)
            )

    any_failed = any(step.status == "failed" for step in results)
    return (1 if any_failed else 0), results


def print_results(mode: str, results: list[StepResult]) -> None:
    print(f"Wield quality gate ({mode}):")
    for step in results:
        tag = {"passed": "PASS", "failed": "FAIL", "not-run": "NOT-RUN"}.get(step.status, step.status.upper())
        suffix = f" - {step.detail}" if step.detail else ""
        print(f"  [{tag:7s}] {step.name:<18s} ({step.duration_seconds:.2f}s){suffix}")
        if step.status == "failed" and step.output:
            for line in step.output.splitlines():
                print(f"            {line}", file=sys.stderr)
    passed = sum(1 for r in results if r.status == "passed")
    failed = sum(1 for r in results if r.status == "failed")
    not_run = sum(1 for r in results if r.status == "not-run")
    summary = f"Summary: {passed} passed, {failed} failed, {not_run} not-run."
    stream = sys.stderr if failed else sys.stdout
    print(summary, file=stream)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--quick", action="store_true", help="Run fast local gate (pre-push).")
    mode_group.add_argument("--ci", action="store_true", help="Run CI repository-quality gate.")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root directory.",
    )
    args = parser.parse_args(argv)

    mode = "quick" if args.quick else ("ci" if args.ci else "full")
    exit_code, results = run_gate(args.root, mode=mode)
    print_results(mode, results)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
