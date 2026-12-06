"""Offline unit and negative-case tests for scripts/check.py (zero third-party deps).

Run from any directory:
    python -B scripts/test_check.py
"""

from __future__ import annotations

import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True

import check  # noqa: E402


class EnvironmentAndVersionTests(unittest.TestCase):
    def test_build_tool_env_strips_git_hook_vars_and_sets_quiet_flags(self) -> None:
        env = check.build_tool_env(
            base_env={
                "PATH": "/usr/bin",
                "GIT_DIR": "/some/repo/.git",
                "GIT_WORK_TREE": "/some/repo",
                "GIT_INDEX_FILE": "/some/repo/.git/index",
                "KEEP_ME": "yes",
            }
        )
        self.assertNotIn("GIT_DIR", env)
        self.assertNotIn("GIT_WORK_TREE", env)
        self.assertNotIn("GIT_INDEX_FILE", env)
        self.assertEqual(env["KEEP_ME"], "yes")
        self.assertEqual(env["WIELD_QUIET"], "1")
        self.assertEqual(env["QT_QPA_PLATFORM"], "offscreen")
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")

    def test_python_version_step_checks_dot_python_version(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wield-pyver-") as tmp:
            root = Path(tmp)
            self.assertEqual(check.check_python_version_step(root, version_info=(3, 12)).status, "failed")
            (root / ".python-version").write_text("3.12\n", encoding="utf-8", newline="\n")
            self.assertEqual(check.check_python_version_step(root, version_info=(3, 12)).status, "passed")
            self.assertEqual(check.check_python_version_step(root, version_info=(3, 11)).status, "failed")


class GateOrchestrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wield-gate-")
        self.root = Path(self._tmp.name) / "repo"
        (self.root / "scripts").mkdir(parents=True)
        (self.root / ".python-version").write_text("3.12\n", encoding="utf-8", newline="\n")
        for script_name in ("check_docs.py", "deps.py", "test_sample.py"):
            (self.root / "scripts" / script_name).write_text("# stub\n", encoding="utf-8", newline="\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_fake_runner(self, *, fail_contains: str | None = None):
        calls: list[list[str]] = []

        def runner(cmd: list[str], cwd: Path, env: dict[str, str]) -> check.CommandResult:
            calls.append(cmd)
            joined = " ".join(cmd)
            if fail_contains and fail_contains in joined:
                return check.CommandResult(1, "", f"forced failure on {fail_contains}")
            return check.CommandResult(0, "ok\n", "")

        return calls, runner

    def test_m1_quick_and_ci_modes_skip_uv_steps_cleanly_without_pyproject(self) -> None:
        for mode in ("quick", "ci"):
            with self.subTest(mode=mode):
                calls, runner = self._make_fake_runner()
                rc, results = check.run_gate(
                    self.root,
                    mode=mode,
                    platform="linux",
                    runner=runner,
                    tool_finder=lambda name: f"/mock/bin/{name}",
                    python_version_info=(3, 12),
                )
                self.assertEqual(rc, 0)
                by_name = {r.name: r for r in results}
                for passed_step in ("python-version", "docs", "git-diff", "scripts-tests", "deps-offline"):
                    self.assertEqual(by_name[passed_step].status, "passed")
                for skipped_step in ("ruff-check", "ruff-format", "pyright", "pytest-unit", "pytest-compliance"):
                    self.assertEqual(by_name[skipped_step].status, "not-run")
                self.assertNotIn("deps-audit", by_name)
                self.assertTrue(any("--offline" in cmd for cmd in calls))

    def test_workspace_auto_takeover_runs_uv_ruff_pyright_pytest_and_compliance(self) -> None:
        (self.root / "pyproject.toml").write_text('[project]\nname = "wield"\n', encoding="utf-8", newline="\n")
        (self.root / "tests" / "unit").mkdir(parents=True)
        (self.root / "tests" / "compliance").mkdir(parents=True)

        calls, runner = self._make_fake_runner()
        rc, results = check.run_gate(
            self.root,
            mode="ci",
            platform="linux",
            runner=runner,
            tool_finder=lambda name: f"/mock/bin/{name}",
            python_version_info=(3, 12),
        )
        self.assertEqual(rc, 0)
        by_name = {r.name: r for r in results}
        for step_name in ("ruff-check", "ruff-format", "pyright", "pytest-unit", "pytest-compliance"):
            self.assertEqual(by_name[step_name].status, "passed")
        joined_calls = [" ".join(cmd) for cmd in calls]
        self.assertTrue(any("ruff check ." in c for c in joined_calls))
        self.assertTrue(any("ruff format --check ." in c for c in joined_calls))
        self.assertTrue(any("pyright" in c for c in joined_calls))
        self.assertTrue(any("pytest tests/unit" in c for c in joined_calls))
        self.assertTrue(any("pytest tests/compliance" in c for c in joined_calls))

    def test_workspace_mode_fails_when_uv_missing_or_check_fails(self) -> None:
        (self.root / "pyproject.toml").write_text('[project]\nname = "wield"\n', encoding="utf-8", newline="\n")
        (self.root / "tests" / "compliance").mkdir(parents=True)

        _, runner = self._make_fake_runner()
        rc, results = check.run_gate(
            self.root,
            mode="quick",
            runner=runner,
            tool_finder=lambda name: "/mock/bin/git" if name == "git" else None,
            python_version_info=(3, 12),
        )
        self.assertEqual(rc, 1)
        by_name = {r.name: r for r in results}
        self.assertEqual(by_name["ruff-check"].status, "failed")
        self.assertIn("uv executable not found", by_name["ruff-check"].detail)

        _, fail_runner = self._make_fake_runner(fail_contains="tests/compliance")
        rc2, results2 = check.run_gate(
            self.root,
            mode="ci",
            runner=fail_runner,
            tool_finder=lambda name: f"/mock/bin/{name}",
            python_version_info=(3, 12),
        )
        self.assertEqual(rc2, 1)
        by_name2 = {r.name: r for r in results2}
        self.assertEqual(by_name2["pytest-compliance"].status, "failed")

    def test_full_mode_adds_deps_audit_integration_and_windows_rehearsal(self) -> None:
        (self.root / "pyproject.toml").write_text('[project]\nname = "wield"\n', encoding="utf-8", newline="\n")
        (self.root / "tests" / "integration").mkdir(parents=True)
        (self.root / "scripts" / "package.py").write_text("# stub\n", encoding="utf-8", newline="\n")

        _, runner_linux = self._make_fake_runner()
        rc_linux, res_linux = check.run_gate(
            self.root,
            mode="full",
            platform="linux",
            runner=runner_linux,
            tool_finder=lambda name: f"/mock/bin/{name}",
            python_version_info=(3, 12),
        )
        self.assertEqual(rc_linux, 0)
        linux_map = {r.name: r for r in res_linux}
        self.assertEqual(linux_map["deps-audit"].status, "passed")
        self.assertEqual(linux_map["pytest-integration"].status, "passed")
        self.assertEqual(linux_map["package-rehearsal"].status, "not-run")

        _, runner_win = self._make_fake_runner()
        rc_win, res_win = check.run_gate(
            self.root,
            mode="full",
            platform="win32",
            runner=runner_win,
            tool_finder=lambda name: f"/mock/bin/{name}",
            python_version_info=(3, 12),
        )
        self.assertEqual(rc_win, 0)
        win_map = {r.name: r for r in res_win}
        self.assertEqual(win_map["package-rehearsal"].status, "passed")

    def test_print_results_formats_summary(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        sample = [
            check.StepResult("docs", "passed", 0.1),
            check.StepResult("ruff-check", "not-run", 0.0, "M1"),
        ]
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            check.print_results("quick", sample)
        self.assertIn("1 passed, 0 failed, 1 not-run", out.getvalue())
        self.assertEqual(err.getvalue(), "")


if __name__ == "__main__":
    unittest.main(verbosity=1)
