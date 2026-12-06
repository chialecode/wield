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
        envs: list[dict[str, str]] = []

        def runner(cmd: list[str], cwd: Path, env: dict[str, str]) -> check.CommandResult:
            calls.append(cmd)
            envs.append(dict(env))
            joined = " ".join(cmd)
            if fail_contains and fail_contains in joined:
                return check.CommandResult(1, "", f"forced failure on {fail_contains}")
            return check.CommandResult(0, "ok\n", "")

        return calls, envs, runner

    def test_m1_quick_and_ci_modes_skip_uv_steps_cleanly_without_pyproject(self) -> None:
        for mode in ("quick", "ci"):
            with self.subTest(mode=mode):
                calls, envs, runner = self._make_fake_runner()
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
                for skipped_step in ("ruff-check", "ruff-format", "pyright", "pytest", "pytest-compliance"):
                    self.assertEqual(by_name[skipped_step].status, "not-run")
                self.assertNotIn("deps-audit", by_name)
                self.assertTrue(any("--offline" in cmd for cmd in calls))
                unittest_idx = next(i for i, cmd in enumerate(calls) if "unittest" in cmd)
                self.assertIn("discover", calls[unittest_idx])
                self.assertEqual(envs[unittest_idx].get(check.SKIP_LIVE_SELF_ENV), "1")

    def test_workspace_auto_takeover_runs_merged_pytest_frozen_no_sync_and_markers(self) -> None:
        (self.root / "pyproject.toml").write_text('[project]\nname = "wield"\n', encoding="utf-8", newline="\n")
        (self.root / "uv.lock").write_text("version = 1\n", encoding="utf-8", newline="\n")
        (self.root / ".venv").mkdir()
        (self.root / "tests" / "unit").mkdir(parents=True)
        (self.root / "tests" / "compliance").mkdir(parents=True)

        calls, _envs, runner = self._make_fake_runner()
        rc, results = check.run_gate(
            self.root,
            mode="quick",
            platform="linux",
            runner=runner,
            tool_finder=lambda name: f"/mock/bin/{name}",
            python_version_info=(3, 12),
        )
        self.assertEqual(rc, 0)
        by_name = {r.name: r for r in results}
        for step_name in ("ruff-check", "ruff-format", "pyright", "pytest"):
            self.assertEqual(by_name[step_name].status, "passed")
        joined_calls = [" ".join(cmd) for cmd in calls]
        self.assertTrue(any("--frozen --no-sync ruff check ." in c for c in joined_calls))
        self.assertTrue(any("--frozen --no-sync ruff format --check ." in c for c in joined_calls))
        self.assertTrue(any("--frozen --no-sync pyright" in c for c in joined_calls))
        pytest_calls = [c for c in joined_calls if "pytest" in c]
        self.assertEqual(len(pytest_calls), 1)
        self.assertIn("--frozen --no-sync pytest", pytest_calls[0])
        self.assertIn("not slow and not integration and not hardware", pytest_calls[0])
        self.assertIn("tests/unit", pytest_calls[0])
        self.assertIn("tests/compliance", pytest_calls[0])

    def test_workspace_mode_fails_when_uv_missing_or_check_fails(self) -> None:
        (self.root / "pyproject.toml").write_text('[project]\nname = "wield"\n', encoding="utf-8", newline="\n")
        (self.root / "tests" / "compliance").mkdir(parents=True)

        _, _, runner = self._make_fake_runner()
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

        _, _, fail_runner = self._make_fake_runner(fail_contains="tests/compliance")
        rc2, results2 = check.run_gate(
            self.root,
            mode="ci",
            runner=fail_runner,
            tool_finder=lambda name: f"/mock/bin/{name}",
            python_version_info=(3, 12),
        )
        self.assertEqual(rc2, 1)
        by_name2 = {r.name: r for r in results2}
        self.assertEqual(by_name2["pytest"].status, "failed")

    def test_full_mode_adds_deps_audit_integration_and_windows_rehearsal(self) -> None:
        (self.root / "pyproject.toml").write_text('[project]\nname = "wield"\n', encoding="utf-8", newline="\n")
        (self.root / "tests" / "unit").mkdir(parents=True)
        (self.root / "tests" / "compliance").mkdir(parents=True)
        (self.root / "tests" / "integration").mkdir(parents=True)
        (self.root / "scripts" / "package.py").write_text("# stub\n", encoding="utf-8", newline="\n")

        calls_linux, _, runner_linux = self._make_fake_runner()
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
        self.assertEqual(linux_map["pytest"].status, "passed")
        self.assertEqual(linux_map["package-rehearsal"].status, "not-run")
        pytest_call = next(" ".join(c) for c in calls_linux if "pytest" in c)
        self.assertIn("tests/integration", pytest_call)
        self.assertIn("-m not hardware", pytest_call)

        _, _, runner_win = self._make_fake_runner()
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

    def test_pyright_uses_direct_node_when_bundled_dist_exists(self) -> None:
        (self.root / "pyproject.toml").write_text('[project]\nname = "wield"\n', encoding="utf-8", newline="\n")
        (self.root / "uv.lock").write_text("version = 1\n", encoding="utf-8", newline="\n")
        pyright_js = self.root / ".venv" / "Lib" / "site-packages" / "pyright" / "dist" / "index.js"
        pyright_js.parent.mkdir(parents=True)
        pyright_js.write_text("// stub\n", encoding="utf-8", newline="\n")

        calls, _, runner = self._make_fake_runner()
        step = check._run_pyright_step(self.root, runner, lambda name: f"/mock/bin/{name}")
        self.assertEqual(step.status, "passed")
        self.assertEqual(step.detail, "direct node")
        self.assertEqual(calls, [["/mock/bin/node", str(pyright_js)]])

        calls_no_node, _, runner_no_node = self._make_fake_runner()
        step_fb = check._run_pyright_step(
            self.root,
            runner_no_node,
            lambda name: "/mock/bin/uv" if name == "uv" else None,
        )
        self.assertEqual(step_fb.status, "passed")
        self.assertEqual(calls_no_node, [["/mock/bin/uv", "run", "--frozen", "--no-sync", "pyright"]])

    def test_docs_only_and_include_slow_flags(self) -> None:
        (self.root / "pyproject.toml").write_text('[project]\nname = "wield"\n', encoding="utf-8", newline="\n")
        (self.root / "tests" / "unit").mkdir(parents=True)
        (self.root / "tests" / "compliance").mkdir(parents=True)
        (self.root / "tests" / "integration").mkdir(parents=True)

        calls_docs, _, runner_docs = self._make_fake_runner()
        rc_docs, res_docs = check.run_gate(
            self.root,
            mode="ci",
            docs_only=True,
            runner=runner_docs,
            tool_finder=lambda name: "/mock/bin/git" if name == "git" else None,
            python_version_info=(3, 12),
        )
        self.assertEqual(rc_docs, 0)
        docs_map = {r.name: r for r in res_docs}
        for passed_step in ("python-version", "docs", "git-diff", "scripts-tests", "deps-offline"):
            self.assertEqual(docs_map[passed_step].status, "passed")
        for skipped_step in ("ruff-check", "ruff-format", "pyright", "pytest"):
            self.assertEqual(docs_map[skipped_step].status, "not-run")
        self.assertFalse(
            any(
                Path(c[0]).stem.lower() == "uv" or any(tool in c for tool in ("ruff", "pyright", "pytest"))
                for c in calls_docs
            )
        )

        calls_slow, _, runner_slow = self._make_fake_runner()
        rc_slow, res_slow = check.run_gate(
            self.root,
            mode="ci",
            include_slow=True,
            runner=runner_slow,
            tool_finder=lambda name: f"/mock/bin/{name}",
            python_version_info=(3, 12),
        )
        self.assertEqual(rc_slow, 0)
        slow_map = {r.name: r for r in res_slow}
        self.assertEqual(slow_map["pytest"].status, "passed")
        self.assertNotIn("deps-audit", slow_map)
        pytest_call = next(" ".join(c) for c in calls_slow if "pytest" in c)
        self.assertIn("-m not hardware", pytest_call)
        self.assertIn("tests/integration", pytest_call)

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
