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
import ast
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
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

ROOT_DOC_FILES: frozenset[str] = frozenset(
    {
        "README.md",
        "README.en.md",
        "AGENTS.md",
        "CLAUDE.md",
        "CONTRIBUTING.md",
        "LESSONS.md",
        "REVIEW.md",
        "SECURITY.md",
        "CHANGELOG.md",
    }
)

FULL_ESCALATION_EXACT: frozenset[str] = frozenset(
    {
        "LICENSE",
        "THIRD-PARTY-NOTICES.txt",
        "pyproject.toml",
        "uv.lock",
        ".python-version",
        ".github/actions-policy.json",
        ".github/dependabot.yml",
        ".github/repository-settings.json",
        ".github/rulesets/main.json",
    }
)

FULL_ESCALATION_PREFIXES: tuple[str, ...] = (
    ".github/workflows/",
    "packaging/",
    "scripts/",
    "tests/compliance/",
    "tests/integration/",
)

PACKAGE_ORDER: tuple[str, ...] = ("wield-sdk", "wield-gateway", "wield-app")
PACKAGE_REVERSE_DEPS: Mapping[str, tuple[str, ...]] = {
    "wield-sdk": ("wield-sdk", "wield-gateway", "wield-app"),
    "wield-gateway": ("wield-gateway", "wield-app"),
    "wield-app": ("wield-app",),
}


@dataclass(frozen=True)
class ScopeClassification:
    """Result of classifying changed paths for CI docs-only skipping and reverse-dep test pruning."""

    docs_only: bool
    full_escalation: bool
    affected_packages: tuple[str, ...]
    pytest_targets: tuple[str, ...]
    changed_files: tuple[str, ...]
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "docs_only": self.docs_only,
            "full_escalation": self.full_escalation,
            "affected_packages": list(self.affected_packages),
            "pytest_targets": list(self.pytest_targets),
            "changed_files": list(self.changed_files),
            "reason": self.reason,
        }


def is_docs_only_path(path: str) -> bool:
    """Return True iff `path` is a pure documentation/asset/template file safe for docs-only CI."""
    norm = path.strip().replace("\\", "/")
    if not norm:
        return False
    if norm in ROOT_DOC_FILES:
        return True
    if norm.startswith("docs/") and norm.endswith(".md"):
        return True
    if norm.startswith("docs/assets/") and norm.lower().endswith((".png", ".svg")):
        return True
    if norm == ".github/PULL_REQUEST_TEMPLATE.md":
        return True
    if norm.startswith(".github/ISSUE_TEMPLATE/") and norm.endswith((".yml", ".yaml", ".md")):
        return True
    return False


def is_full_escalation_path(path: str) -> bool:
    """Return True iff changing `path` must always run the full workspace test suite."""
    norm = path.strip().replace("\\", "/")
    if norm in FULL_ESCALATION_EXACT:
        return True
    return norm.startswith(FULL_ESCALATION_PREFIXES)


def expand_reverse_deps(direct_packages: Iterable[str]) -> tuple[str, ...]:
    """Expand changed workspace packages along `wield-sdk -> wield-gateway -> wield-app`."""
    expanded: set[str] = set()
    for pkg in direct_packages:
        expanded.update(PACKAGE_REVERSE_DEPS.get(pkg, PACKAGE_ORDER))
    return tuple(pkg for pkg in PACKAGE_ORDER if pkg in expanded)


def classify_unit_test_owner(test_file: Path) -> set[str]:
    """Infer owning workspace package(s) for a unit test file by inspecting static `wield.*` imports."""
    try:
        tree = ast.parse(test_file.read_text(encoding="utf-8-sig"), filename=str(test_file))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return set(PACKAGE_ORDER)

    imports_sdk = False
    imports_gateway = False
    imports_app = False

    def _record_module(mod: str) -> None:
        nonlocal imports_sdk, imports_gateway, imports_app
        if not mod:
            return
        if mod == "wield.sdk" or mod.startswith("wield.sdk."):
            imports_sdk = True
        elif mod == "wield.gateway" or mod.startswith("wield.gateway."):
            imports_gateway = True
        elif mod.startswith("wield."):
            imports_app = True

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _record_module(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            mod = node.module or ""
            _record_module(mod)
            if mod == "wield":
                for alias in node.names:
                    _record_module(f"wield.{alias.name}")

    owners: set[str] = set()
    if imports_app:
        owners.add("wield-app")
    if imports_gateway:
        owners.add("wield-gateway")
    if not owners and imports_sdk:
        owners.add("wield-sdk")
    return owners if owners else set(PACKAGE_ORDER)


def resolve_pruned_pytest_targets(
    root: Path,
    *,
    affected_packages: Sequence[str],
    changed_unit_tests: Sequence[str] = (),
    full_escalation: bool = False,
) -> tuple[str, ...]:
    """Resolve targeted pytest paths for `affected_packages` while always preserving compliance tests."""
    unit_dir = root / "tests" / "unit"
    compliance_dir = root / "tests" / "compliance"
    affected_set = set(affected_packages)

    if full_escalation or not affected_set or affected_set >= set(PACKAGE_ORDER):
        targets: list[str] = []
        if unit_dir.is_dir():
            targets.append("tests/unit")
        if compliance_dir.is_dir():
            targets.append("tests/compliance")
        return tuple(targets)

    changed_set = {p.strip().replace("\\", "/") for p in changed_unit_tests if p.strip()}
    selected: list[str] = []
    if unit_dir.is_dir():
        unit_files = sorted(unit_dir.glob("test_*.py"))
        if not unit_files:
            selected.append("tests/unit")
        else:
            for test_file in unit_files:
                rel = test_file.relative_to(root).as_posix()
                if rel in changed_set or (classify_unit_test_owner(test_file) & affected_set):
                    selected.append(rel)
            if not selected:
                selected.append("tests/unit")
    if compliance_dir.is_dir():
        selected.append("tests/compliance")
    return tuple(selected)


def classify_changes(
    changed_files: Sequence[str],
    *,
    root: Path | None = None,
) -> ScopeClassification:
    """Classify changed repository paths into docs-only vs affected packages & pruned pytest targets."""
    normalized = tuple(p.strip().replace("\\", "/") for p in changed_files if p and p.strip())
    if not normalized:
        targets = (
            resolve_pruned_pytest_targets(root, affected_packages=PACKAGE_ORDER, full_escalation=True)
            if root is not None
            else ("tests/unit", "tests/compliance")
        )
        return ScopeClassification(
            docs_only=False,
            full_escalation=True,
            affected_packages=PACKAGE_ORDER,
            pytest_targets=targets,
            changed_files=(),
            reason="no changed files detected; fail-open to full quality gate",
        )

    non_docs = [p for p in normalized if not is_docs_only_path(p)]
    if not non_docs:
        return ScopeClassification(
            docs_only=True,
            full_escalation=False,
            affected_packages=(),
            pytest_targets=(),
            changed_files=normalized,
            reason=f"all {len(normalized)} changed file(s) are pure documentation",
        )

    full_escalation = False
    direct_packages: set[str] = set()
    changed_unit_tests: list[str] = []
    escalation_trigger = ""

    for path in non_docs:
        if is_full_escalation_path(path):
            full_escalation = True
            escalation_trigger = escalation_trigger or path
            continue
        if path.startswith("packages/wield-sdk/"):
            direct_packages.add("wield-sdk")
        elif path.startswith("packages/wield-gateway/"):
            direct_packages.add("wield-gateway")
        elif path.startswith("packages/wield-app/"):
            direct_packages.add("wield-app")
        elif path.startswith("tests/unit/") and Path(path).name.startswith("test_") and path.endswith(".py"):
            changed_unit_tests.append(path)
            if root is not None and (root / path).is_file():
                direct_packages.update(classify_unit_test_owner(root / path))
            else:
                full_escalation = True
                escalation_trigger = escalation_trigger or path
        else:
            full_escalation = True
            escalation_trigger = escalation_trigger or path

    affected = PACKAGE_ORDER if full_escalation else expand_reverse_deps(direct_packages)
    if root is not None:
        pytest_targets = resolve_pruned_pytest_targets(
            root,
            affected_packages=affected,
            changed_unit_tests=changed_unit_tests,
            full_escalation=full_escalation,
        )
    else:
        pytest_targets = ("tests/unit", "tests/compliance") if full_escalation else tuple(changed_unit_tests)

    if full_escalation:
        reason = f"full escalation triggered by {escalation_trigger or non_docs[0]}"
    else:
        reason = (
            f"{len(non_docs)} non-doc file(s) changed (first: {non_docs[0]}); affected packages: {', '.join(affected)}"
        )
    return ScopeClassification(
        docs_only=False,
        full_escalation=full_escalation,
        affected_packages=affected,
        pytest_targets=pytest_targets,
        changed_files=normalized,
        reason=reason,
    )


def detect_ci_scope(
    *,
    root: Path,
    event_name: str,
    base_sha: str,
    head_sha: str,
    runner: RunnerFn | None = None,
    tool_finder: ToolFinderFn | None = None,
) -> ScopeClassification:
    """Compute CI PR scope (`docs_only` + reverse-dep affected packages) with strict fail-open semantics."""
    root = root.resolve()
    full_targets = resolve_pruned_pytest_targets(root, affected_packages=PACKAGE_ORDER, full_escalation=True)

    if event_name != "pull_request" or not base_sha.strip() or not head_sha.strip():
        return ScopeClassification(
            docs_only=False,
            full_escalation=True,
            affected_packages=PACKAGE_ORDER,
            pytest_targets=full_targets,
            changed_files=(),
            reason=f"event={event_name or 'unknown'} always runs full quality gate",
        )

    exec_cmd = runner if runner is not None else default_runner
    locate = tool_finder if tool_finder is not None else find_tool
    git = locate("git")
    if not git:
        return ScopeClassification(
            docs_only=False,
            full_escalation=True,
            affected_packages=PACKAGE_ORDER,
            pytest_targets=full_targets,
            changed_files=(),
            reason="fail-open: git executable not found",
        )

    res = exec_cmd([git, "diff", "--name-only", f"{base_sha.strip()}...{head_sha.strip()}"], root, build_tool_env(git))
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip().splitlines()[0] if (res.stderr or res.stdout).strip() else "error"
        return ScopeClassification(
            docs_only=False,
            full_escalation=True,
            affected_packages=PACKAGE_ORDER,
            pytest_targets=full_targets,
            changed_files=(),
            reason=f"fail-open on git diff error (rc={res.returncode}): {detail}",
        )

    changed = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    return classify_changes(changed, root=root)


def collect_local_changed_files(
    root: Path,
    *,
    base_ref: str | None = None,
    runner: RunnerFn | None = None,
    tool_finder: ToolFinderFn | None = None,
) -> list[str]:
    """Collect locally changed paths (committed since `base_ref` plus staged/unstaged/untracked)."""
    exec_cmd = runner if runner is not None else default_runner
    locate = tool_finder if tool_finder is not None else find_tool
    git = locate("git")
    if not git:
        return []
    env = build_tool_env(git)
    changed: list[str] = []

    if base_ref:
        diff_res = exec_cmd([git, "diff", "--name-only", f"{base_ref}...HEAD"], root, env)
        if diff_res.returncode != 0:
            return []
        changed.extend(line.strip() for line in diff_res.stdout.splitlines() if line.strip())

    status_res = exec_cmd([git, "status", "--porcelain", "-uall"], root, env)
    if status_res.returncode == 0:
        for line in status_res.stdout.splitlines():
            if len(line) < 4:
                continue
            path_part = line[3:].strip()
            if " -> " in path_part:
                _, _, path_part = path_part.partition(" -> ")
            path_part = path_part.strip('"')
            if path_part:
                changed.append(path_part)
    return list(dict.fromkeys(changed))


def write_github_output(output_path: Path, scope: ScopeClassification) -> None:
    """Append `docs_only`, `full_escalation`, and `affected_packages` outputs to `GITHUB_OUTPUT`."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(f"docs_only={'true' if scope.docs_only else 'false'}\n")
        fh.write(f"full_escalation={'true' if scope.full_escalation else 'false'}\n")
        fh.write(f"affected_packages={','.join(scope.affected_packages)}\n")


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
    pytest_targets_override: Sequence[str] | None = None,
) -> Callable[[], list[StepResult]]:
    """Build a single merged pytest step for the active gate mode plus honest not-run markers."""
    marker_expr = PYTEST_MARKER_BY_MODE.get(mode, PYTEST_MARKER_BY_MODE["full"])
    unit_dir = root / "tests" / "unit"
    compliance_dir = root / "tests" / "compliance"
    integration_dir = root / "tests" / "integration"
    tests_dir = root / "tests"

    targets: list[str] = []
    missing_not_runs: list[StepResult] = []
    if pytest_targets_override is not None:
        targets.extend(pytest_targets_override)
        if not compliance_dir.is_dir():
            missing_not_runs.append(
                StepResult("pytest-compliance", "not-run", 0.0, "tests/compliance/ not present yet")
            )
    else:
        if unit_dir.is_dir():
            targets.append("tests/unit")
        if compliance_dir.is_dir():
            targets.append("tests/compliance")
        else:
            missing_not_runs.append(
                StepResult("pytest-compliance", "not-run", 0.0, "tests/compliance/ not present yet")
            )

    if mode in ("ci", "full") and integration_dir.is_dir():
        if "tests/integration" not in targets:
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
    pytest_targets_override: Sequence[str] | None = None,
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
        _build_pytest_tasks(
            root,
            runner,
            tool_finder,
            mode=pytest_mode,
            pytest_targets_override=pytest_targets_override,
        ),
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
    pytest_targets_override: Sequence[str] | None = None,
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
            pytest_targets_override=pytest_targets_override,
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
    mode_group.add_argument(
        "--ci-scope",
        action="store_true",
        help="Classify CI PR scope (`docs_only` + reverse-dep affected packages) and emit GITHUB_OUTPUT.",
    )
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
        "--changed",
        action="store_true",
        help="Prune local --quick pytest targets by changed packages and reverse dependencies.",
    )
    parser.add_argument(
        "--event",
        type=str,
        default=None,
        help="GitHub Actions event name override for --ci-scope (defaults to EVENT_NAME env).",
    )
    parser.add_argument(
        "--base",
        type=str,
        default=None,
        help="Base git ref/SHA for --ci-scope or --changed (defaults to BASE_SHA env for --ci-scope).",
    )
    parser.add_argument(
        "--head",
        type=str,
        default=None,
        help="Head git ref/SHA for --ci-scope (defaults to HEAD_SHA env).",
    )
    parser.add_argument(
        "--github-output",
        type=Path,
        default=None,
        help="Path to GITHUB_OUTPUT file for --ci-scope (defaults to GITHUB_OUTPUT env).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output for --ci-scope.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root directory.",
    )
    args = parser.parse_args(argv)

    if args.ci_scope:
        event_name = args.event if args.event is not None else os.environ.get("EVENT_NAME", "")
        base_sha = args.base if args.base is not None else os.environ.get("BASE_SHA", "")
        head_sha = args.head if args.head is not None else os.environ.get("HEAD_SHA", "")
        scope = detect_ci_scope(
            root=args.root,
            event_name=event_name,
            base_sha=base_sha,
            head_sha=head_sha,
        )
        out_path = args.github_output
        if out_path is None:
            env_out = os.environ.get("GITHUB_OUTPUT", "").strip()
            if env_out:
                out_path = Path(env_out)
        if out_path is not None:
            write_github_output(out_path, scope)
        if args.json:
            print(json.dumps(scope.to_dict(), ensure_ascii=False))
        else:
            val = "true" if scope.docs_only else "false"
            print(f"CI scope: docs_only={val} ({scope.reason})")
        return 0

    mode = "quick" if args.quick else ("ci" if args.ci else "full")
    effective_docs_only = args.docs_only
    pytest_override: tuple[str, ...] | None = None
    if args.changed and mode == "quick" and not effective_docs_only:
        local_changed = collect_local_changed_files(args.root, base_ref=args.base)
        scope = classify_changes(local_changed, root=args.root)
        if scope.docs_only:
            effective_docs_only = True
        elif not scope.full_escalation and scope.pytest_targets:
            pytest_override = scope.pytest_targets

    label = f"{mode}+docs-only" if effective_docs_only else (f"{mode}+slow" if args.include_slow else mode)
    t0 = time.monotonic()
    exit_code, results = run_gate(
        args.root,
        mode=mode,
        docs_only=effective_docs_only,
        include_slow=args.include_slow,
        pytest_targets_override=pytest_override,
    )
    print_results(label, results, wall_seconds=time.monotonic() - t0)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
