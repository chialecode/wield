"""Two-tier quality gate for Wield (zero third-party dependencies).

Usage:
    python -B scripts/check.py --quick             # Local quick gate (pre-push & daily dev)
    python -B scripts/check.py --ci                # CI required check (`repository-quality`)
    python -B scripts/check.py --ci --docs-only    # CI docs-only fast path (skips Python workspace checks)
    python -B scripts/check.py --ci --include-slow # CI/weekly full pytest (-m "not hardware") without online audit
    python -B scripts/check.py                     # Full gate (adds online deps audit & rehearsal)

Uses Python 3.12 standard library only. Runs quietly with zero popups (`WIELD_QUIET=1`,
`QT_QPA_PLATFORM=offscreen`, `CREATE_NO_WINDOW`). Automatically enables `uv` Ruff /
Pyright / pytest / compliance gates as soon as `pyproject.toml` lands in MVP-1+.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

sys.dont_write_bytecode = True

MAX_PARALLEL_WORKERS = 6
SKIP_LIVE_SELF_ENV = "WIELD_CHECK_SKIP_LIVE_SELF"

PYTEST_MARKER_BY_MODE: dict[str, str] = {
    "quick": "not slow and not integration and not hardware",
    "ci": "not slow and not hardware",
    "full": "not hardware",
}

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
        return StepResult("docs", "failed", time.monotonic() - t0, _summarize_failure(res), _format_failure_output(res))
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


def check_scripts_tests_step(
    root: Path,
    runner: RunnerFn,
    *,
    skip_live_self: bool = True,
) -> StepResult:
    t0 = time.monotonic()
    scripts_dir = root / "scripts"
    test_files = sorted(scripts_dir.glob("test_*.py")) if scripts_dir.is_dir() else []
    if not test_files:
        return StepResult("scripts-tests", "failed", time.monotonic() - t0, "no scripts/test_*.py files found")

    env = build_tool_env()
    if skip_live_self:
        env[SKIP_LIVE_SELF_ENV] = "1"
    cmd = [sys.executable, "-B", "-m", "unittest", "discover", "-s", str(scripts_dir), "-p", "test_*.py"]
    res = runner(cmd, root, env)
    if res.returncode != 0:
        return StepResult(
            "scripts-tests",
            "failed",
            time.monotonic() - t0,
            _summarize_failure(res),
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
        return StepResult(name, "failed", time.monotonic() - t0, _summarize_failure(res), _format_failure_output(res))
    return StepResult(name, "passed", time.monotonic() - t0)


def _uv_run_prefix(root: Path) -> list[str]:
    """Use `--frozen --no-sync` when both uv.lock and .venv are present."""
    if (root / "uv.lock").is_file():
        if (root / ".venv").is_dir():
            return ["run", "--frozen", "--no-sync"]
        return ["run", "--frozen"]
    return ["run"]


def _find_bundled_pyright_js(root: Path) -> Path | None:
    """Locate bundled pyright CLI entrypoint inside `.venv` to avoid wrapper overhead."""
    venv_dir = root / ".venv"
    if not venv_dir.is_dir():
        return None
    win_candidate = venv_dir / "Lib" / "site-packages" / "pyright" / "dist" / "index.js"
    if win_candidate.is_file():
        return win_candidate
    posix_lib = venv_dir / "lib"
    if posix_lib.is_dir():
        for candidate in sorted(posix_lib.glob("python*/site-packages/pyright/dist/index.js")):
            if candidate.is_file():
                return candidate
    return None


def _run_uv_step(
    name: str,
    uv_args: list[str],
    root: Path,
    runner: RunnerFn,
    tool_finder: ToolFinderFn,
    *,
    detail: str = "",
) -> StepResult:
    t0 = time.monotonic()
    uv = tool_finder("uv")
    if not uv:
        return StepResult(name, "failed", time.monotonic() - t0, "uv executable not found (required by pyproject.toml)")
    res = runner([uv, *uv_args], root, build_tool_env(uv))
    if res.returncode != 0:
        return StepResult(name, "failed", time.monotonic() - t0, _summarize_failure(res), _format_failure_output(res))
    return StepResult(name, "passed", time.monotonic() - t0, detail)


def _run_pyright_step(
    root: Path,
    runner: RunnerFn,
    tool_finder: ToolFinderFn,
) -> StepResult:
    t0 = time.monotonic()
    uv = tool_finder("uv")
    if not uv:
        return StepResult(
            "pyright", "failed", time.monotonic() - t0, "uv executable not found (required by pyproject.toml)"
        )
    pyright_js = _find_bundled_pyright_js(root)
    node = tool_finder("node") if pyright_js is not None else None
    if pyright_js is not None and node:
        res = runner([node, str(pyright_js)], root, build_tool_env(node))
        if res.returncode != 0:
            return StepResult(
                "pyright", "failed", time.monotonic() - t0, _summarize_failure(res), _format_failure_output(res)
            )
        return StepResult("pyright", "passed", time.monotonic() - t0, "direct node")
    return _run_uv_step("pyright", [*_uv_run_prefix(root), "pyright"], root, runner, tool_finder)


def _build_pytest_tasks(
    root: Path,
    runner: RunnerFn,
    tool_finder: ToolFinderFn,
    *,
    mode: str,
) -> Callable[[], list[StepResult]]:
    """Build a single merged pytest step for the active gate mode plus honest not-run markers."""
    marker_expr = PYTEST_MARKER_BY_MODE.get(mode, PYTEST_MARKER_BY_MODE["full"])
    unit_dir = root / "tests" / "unit"
    compliance_dir = root / "tests" / "compliance"
    integration_dir = root / "tests" / "integration"
    tests_dir = root / "tests"

    targets: list[str] = []
    missing_not_runs: list[StepResult] = []
    if unit_dir.is_dir():
        targets.append("tests/unit")
    if compliance_dir.is_dir():
        targets.append("tests/compliance")
    else:
        missing_not_runs.append(StepResult("pytest-compliance", "not-run", 0.0, "tests/compliance/ not present yet"))

    if mode in ("ci", "full") and integration_dir.is_dir():
        targets.append("tests/integration")
    elif mode == "full":
        missing_not_runs.append(StepResult("pytest-integration", "not-run", 0.0, "tests/integration/ not present yet"))

    if not targets:
        if tests_dir.is_dir():
            targets.append("tests")
        else:
            missing_not_runs.insert(0, StepResult("pytest-unit", "not-run", 0.0, "tests/ directory not present yet"))

    def _run() -> list[StepResult]:
        out: list[StepResult] = []
        if targets:
            prefix = _uv_run_prefix(root)
            detail = f"{', '.join(targets)} (-m '{marker_expr}')"
            out.append(
                _run_uv_step(
                    "pytest",
                    [*prefix, "pytest", "-m", marker_expr, *targets],
                    root,
                    runner,
                    tool_finder,
                    detail=detail,
                )
            )
        out.extend(missing_not_runs)
        return out

    return _run


def _m1_not_run_workspace_steps(include_integration: bool) -> list[StepResult]:
    skipped = [
        StepResult("ruff-check", "not-run", 0.0, "pyproject.toml not present yet (M1 framework stage)"),
        StepResult("ruff-format", "not-run", 0.0, "pyproject.toml not present yet (M1 framework stage)"),
        StepResult("pyright", "not-run", 0.0, "pyproject.toml not present yet (M1 framework stage)"),
        StepResult("pytest", "not-run", 0.0, "pyproject.toml not present yet (M1 framework stage)"),
        StepResult("pytest-compliance", "not-run", 0.0, "pyproject.toml not present yet (M1 framework stage)"),
    ]
    if include_integration:
        skipped.append(
            StepResult("pytest-integration", "not-run", 0.0, "pyproject.toml not present yet (M1 framework stage)")
        )
    return skipped


def _docs_only_not_run_workspace_steps() -> list[StepResult]:
    return [
        StepResult("ruff-check", "not-run", 0.0, "docs-only fast path"),
        StepResult("ruff-format", "not-run", 0.0, "docs-only fast path"),
        StepResult("pyright", "not-run", 0.0, "docs-only fast path"),
        StepResult("pytest", "not-run", 0.0, "docs-only fast path"),
    ]


def _build_python_workspace_tasks(
    root: Path,
    runner: RunnerFn,
    tool_finder: ToolFinderFn,
    *,
    mode: str,
    include_slow: bool = False,
    docs_only: bool = False,
) -> list[Callable[[], list[StepResult]]]:
    """Build workspace check tasks (ruff pair sequential to avoid cache lock contention)."""
    if docs_only:
        not_run = _docs_only_not_run_workspace_steps()
        return [lambda items=not_run: items]
    if not (root / "pyproject.toml").is_file():
        not_run = _m1_not_run_workspace_steps(include_integration=(mode == "full" or include_slow))
        return [lambda items=not_run: items]

    prefix = _uv_run_prefix(root)
    pytest_mode = "full" if include_slow else mode

    def _run_ruff_pair() -> list[StepResult]:
        return [
            _run_uv_step("ruff-check", [*prefix, "ruff", "check", "."], root, runner, tool_finder),
            _run_uv_step("ruff-format", [*prefix, "ruff", "format", "--check", "."], root, runner, tool_finder),
        ]

    return [
        _run_ruff_pair,
        lambda: [_run_pyright_step(root, runner, tool_finder)],
        _build_pytest_tasks(root, runner, tool_finder, mode=pytest_mode),
    ]


def check_python_workspace_steps(
    root: Path,
    runner: RunnerFn,
    tool_finder: ToolFinderFn,
    *,
    include_integration: bool = False,
    mode: str | None = None,
) -> list[StepResult]:
    """Run uv/Ruff/Pyright/pytest/compliance checks automatically once pyproject.toml exists."""
    effective_mode = mode if mode is not None else ("full" if include_integration else "quick")
    results: list[StepResult] = []
    for task in _build_python_workspace_tasks(root, runner, tool_finder, mode=effective_mode):
        results.extend(task())
    return results


def run_gate(
    root: Path,
    *,
    mode: str = "full",
    docs_only: bool = False,
    include_slow: bool = False,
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

    results: list[StepResult] = [check_python_version_step(root, version_info=python_version_info)]

    parallel_tasks: list[Callable[[], list[StepResult]]] = [
        lambda: [check_docs_step(root, exec_cmd)],
        lambda: [check_git_diff_step(root, exec_cmd, locate)],
        lambda: [check_scripts_tests_step(root, exec_cmd, skip_live_self=True)],
        lambda: [
            _run_python_script_step(
                "deps-offline",
                "scripts/deps.py",
                ["--offline", "--root", str(root)],
                root,
                exec_cmd,
            )
        ],
    ]
    parallel_tasks.extend(
        _build_python_workspace_tasks(
            root,
            exec_cmd,
            locate,
            mode=mode,
            include_slow=include_slow,
            docs_only=docs_only,
        )
    )

    if mode == "full" and not docs_only:
        parallel_tasks.append(
            lambda: [
                _run_python_script_step(
                    "deps-audit",
                    "scripts/deps.py",
                    ["--audit", "--root", str(root)],
                    root,
                    exec_cmd,
                )
            ]
        )

    worker_count = max(1, min(MAX_PARALLEL_WORKERS, len(parallel_tasks)))
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = [pool.submit(task) for task in parallel_tasks]
        for fut in futures:
            results.extend(fut.result())

    if mode == "full" and not docs_only:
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


def print_results(mode: str, results: list[StepResult], *, wall_seconds: float | None = None) -> None:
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
    wall_note = f" (wall {wall_seconds:.2f}s)" if wall_seconds is not None else ""
    summary = f"Summary: {passed} passed, {failed} failed, {not_run} not-run.{wall_note}"
    stream = sys.stderr if failed else sys.stdout
    print(summary, file=stream)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--quick", action="store_true", help="Run fast local gate (pre-push).")
    mode_group.add_argument("--ci", action="store_true", help="Run CI repository-quality gate.")
    parser.add_argument(
        "--docs-only",
        action="store_true",
        help="Skip Python workspace checks (ruff/pyright/pytest); still run docs, diff, scripts, and offline deps.",
    )
    parser.add_argument(
        "--include-slow",
        action="store_true",
        help="Include slow and integration pytest markers (-m 'not hardware') without online deps audit.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root directory.",
    )
    args = parser.parse_args(argv)

    mode = "quick" if args.quick else ("ci" if args.ci else "full")
    label = f"{mode}+docs-only" if args.docs_only else (f"{mode}+slow" if args.include_slow else mode)
    t0 = time.monotonic()
    exit_code, results = run_gate(
        args.root,
        mode=mode,
        docs_only=args.docs_only,
        include_slow=args.include_slow,
    )
    print_results(label, results, wall_seconds=time.monotonic() - t0)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
