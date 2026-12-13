"""Offline static contract tests for .github/ workflows, policies, and ruleset mirrors.

Run from any directory:
    python -B scripts/test_workflows.py
"""

from __future__ import annotations

import fnmatch
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True

import deps  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
CI_WORKFLOW = WORKFLOWS_DIR / "ci.yml"
RELEASE_WORKFLOW = WORKFLOWS_DIR / "release.yml"
ACTIONS_POLICY = REPO_ROOT / ".github" / "actions-policy.json"
REPO_SETTINGS = REPO_ROOT / ".github" / "repository-settings.json"
MAIN_RULESET = REPO_ROOT / ".github" / "rulesets" / "main.json"
DEPENDABOT_CONFIG = REPO_ROOT / ".github" / "dependabot.yml"
PR_TEMPLATE = REPO_ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md"


def _strip_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return line[:idx]
    return line


def _unquote(value: str) -> str:
    cleaned = value.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
        return cleaned[1:-1]
    return cleaned


def _extract_top_level_blocks(lines: list[str]) -> dict[str, list[str]]:
    blocks: dict[str, list[str]] = {}
    current_key: str | None = None
    for raw in lines:
        cleaned = _strip_comment(raw).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        if indent == 0 and ":" in cleaned:
            key, _, rest = cleaned.partition(":")
            current_key = key.strip()
            blocks[current_key] = [rest.strip()]
        elif current_key is not None:
            blocks[current_key].append(cleaned)
    return blocks


def _extract_jobs(jobs_block: list[str]) -> dict[str, list[str]]:
    jobs: dict[str, list[str]] = {}
    current_job: str | None = None
    for line in jobs_block[1:]:
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent == 2 and stripped.endswith(":"):
            current_job = stripped[:-1].strip()
            jobs[current_job] = []
        elif current_job is not None:
            jobs[current_job].append(line)
    return jobs


def _parse_job_fields_and_steps(job_lines: list[str]) -> tuple[dict[str, object], list[dict[str, object]]]:
    fields: dict[str, object] = {}
    steps: list[dict[str, object]] = []
    idx = 0
    n = len(job_lines)

    while idx < n:
        line = job_lines[idx]
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent == 4 and ":" in stripped:
            key, _, rest = stripped.partition(":")
            key = key.strip()
            val = rest.strip()
            if key in ("permissions", "env", "outputs"):
                submap: dict[str, str] = {}
                if val == "{}":
                    fields[key] = submap
                    idx += 1
                    continue
                idx += 1
                while idx < n:
                    sub = job_lines[idx]
                    sub_indent = len(sub) - len(sub.lstrip(" "))
                    if sub_indent <= 4:
                        break
                    sk, _, sv = sub.strip().partition(":")
                    submap[sk.strip()] = _unquote(sv)
                    idx += 1
                fields[key] = submap
                continue
            if key == "steps":
                idx += 1
                current_step: dict[str, object] | None = None
                while idx < n:
                    sline = job_lines[idx]
                    s_indent = len(sline) - len(sline.lstrip(" "))
                    if s_indent <= 4:
                        break
                    s_strip = sline.strip()
                    if s_indent == 6 and s_strip.startswith("- "):
                        if current_step is not None:
                            steps.append(current_step)
                        current_step = {"with": {}, "run": ""}
                        rem = s_strip[2:].strip()
                        if ":" in rem:
                            fk, _, fv = rem.partition(":")
                            current_step[fk.strip()] = _unquote(fv)
                        idx += 1
                        continue
                    if current_step is not None and s_indent == 8 and ":" in s_strip:
                        fk, _, fv = s_strip.partition(":")
                        fk = fk.strip()
                        fv_str = fv.strip()
                        if fk in ("with", "env"):
                            sub_map: dict[str, str] = {}
                            idx += 1
                            while idx < n:
                                wline = job_lines[idx]
                                w_indent = len(wline) - len(wline.lstrip(" "))
                                if w_indent <= 8:
                                    break
                                wk, _, wv = wline.strip().partition(":")
                                sub_map[wk.strip()] = _unquote(wv)
                                idx += 1
                            current_step[fk] = sub_map
                            continue
                        if fk == "run" and fv_str in ("|", "|-", ">", ">-"):
                            run_lines: list[str] = []
                            idx += 1
                            while idx < n:
                                rline = job_lines[idx]
                                r_indent = len(rline) - len(rline.lstrip(" "))
                                if r_indent <= 8:
                                    break
                                run_lines.append(rline[10:] if len(rline) >= 10 else rline.lstrip())
                                idx += 1
                            current_step["run"] = "\n".join(run_lines)
                            continue
                        current_step[fk] = _unquote(fv_str)
                    idx += 1
                if current_step is not None:
                    steps.append(current_step)
                continue
            fields[key] = _unquote(val)
        idx += 1

    return fields, steps


class WorkflowAndPolicyContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ci_bytes = CI_WORKFLOW.read_bytes()
        cls.ci_text = cls.ci_bytes.decode("utf-8")
        cls.ci_lines = cls.ci_text.splitlines()
        cls.ci_blocks = _extract_top_level_blocks(cls.ci_lines)
        cls.ci_jobs = {
            name: _parse_job_fields_and_steps(jlines)
            for name, jlines in _extract_jobs(cls.ci_blocks.get("jobs", [])).items()
        }

        cls.rel_bytes = RELEASE_WORKFLOW.read_bytes()
        cls.rel_text = cls.rel_bytes.decode("utf-8")
        cls.rel_lines = cls.rel_text.splitlines()
        cls.rel_blocks = _extract_top_level_blocks(cls.rel_lines)
        cls.rel_jobs = {
            name: _parse_job_fields_and_steps(jlines)
            for name, jlines in _extract_jobs(cls.rel_blocks.get("jobs", [])).items()
        }

        cls.policy = json.loads(ACTIONS_POLICY.read_text(encoding="utf-8"))
        cls.settings = json.loads(REPO_SETTINGS.read_text(encoding="utf-8"))
        cls.ruleset = json.loads(MAIN_RULESET.read_text(encoding="utf-8"))

    def test_workflows_use_utf8_no_bom_and_lf(self) -> None:
        for path in sorted(WORKFLOWS_DIR.glob("*.yml")):
            raw = path.read_bytes()
            with self.subTest(workflow=path.name):
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM is forbidden")
                self.assertNotIn(b"\r\n", raw, "CRLF line endings are forbidden")

    def test_all_workflow_actions_are_40_char_sha_and_allowlisted(self) -> None:
        self.assertEqual(self.policy["permissions"]["allowed_actions"], "selected")
        self.assertTrue(self.policy["permissions"]["sha_pinning_required"])
        self.assertFalse(self.policy["selectedActions"]["github_owned_allowed"])
        self.assertFalse(self.policy["selectedActions"]["verified_allowed"])
        self.assertEqual(self.policy["workflowPermissions"]["default_workflow_permissions"], "read")
        self.assertEqual(
            self.policy["forkPullRequestApproval"]["approval_policy"],
            "all_external_contributors",
        )

        allowed_patterns, sha_required = deps.load_actions_policy(ACTIONS_POLICY)
        self.assertTrue(sha_required)
        assert allowed_patterns is not None

        for wf in sorted(WORKFLOWS_DIR.glob("*.yml")):
            rel_wf = wf.relative_to(REPO_ROOT).as_posix()
            refs = deps.parse_workflow_actions(wf, rel_wf)
            self.assertTrue(refs, f"{rel_wf} must reference actions")
            for ref in refs:
                with self.subTest(workflow=rel_wf, line=ref.line, action=ref.action):
                    self.assertRegex(
                        ref.pinned_ref,
                        deps.SHA40_RE,
                        f"{ref.action}@{ref.pinned_ref} must be pinned to a 40-char SHA",
                    )
                    self.assertTrue(ref.comment_tag, f"{ref.action}@{ref.pinned_ref} must include a version comment")
                    full_ref = f"{ref.action}@{ref.pinned_ref}"
                    self.assertTrue(
                        any(fnmatch.fnmatch(full_ref, pat) for pat in allowed_patterns),
                        f"{full_ref} is not permitted by .github/actions-policy.json",
                    )

    def test_ci_workflow_matches_main_ruleset_and_has_no_path_filters(self) -> None:
        # Ruleset contract check
        self.assertEqual(self.ruleset["name"], "main-protection")
        self.assertEqual(self.ruleset["enforcement"], "active")
        self.assertEqual(self.ruleset["bypass_actors"], [])
        self.assertEqual(self.ruleset["conditions"]["ref_name"]["include"], ["refs/heads/main"])

        status_rule = next(r for r in self.ruleset["rules"] if r["type"] == "required_status_checks")
        required_checks = status_rule["parameters"]["required_status_checks"]
        self.assertEqual(required_checks, [{"context": "repository-quality", "integration_id": 15368}])
        pr_rule = next(r for r in self.ruleset["rules"] if r["type"] == "pull_request")
        self.assertEqual(pr_rule["parameters"]["allowed_merge_methods"], ["squash"])

        # CI job matches ruleset required check context exactly
        self.assertIn("repository-quality", self.ci_jobs)
        fields, steps = self.ci_jobs["repository-quality"]
        self.assertEqual(fields.get("name"), "repository-quality")
        self.assertEqual(fields.get("runs-on"), "ubuntu-24.04")
        self.assertEqual(fields.get("timeout-minutes"), "15")

        # Top-level permissions & concurrency
        perm_lines = [line.strip() for line in self.ci_blocks["permissions"][1:]]
        self.assertEqual(perm_lines, ["contents: read"])
        conc_text = "\n".join(self.ci_blocks["concurrency"][1:])
        self.assertIn("github.event_name == 'pull_request'", conc_text)

        # No paths or paths-ignore filters anywhere in `on:`
        on_text = "\n".join(self.ci_blocks["on"][1:])
        self.assertNotRegex(on_text, r"\bpaths(?:-ignore)?\s*:")
        self.assertIn("pull_request:", on_text)

        # Checkout sets persist-credentials: false and fetch-depth: 0 for DCO verification
        checkout_steps = [s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@")]
        self.assertEqual(len(checkout_steps), 1)
        self.assertEqual(checkout_steps[0]["with"].get("persist-credentials"), "false")
        self.assertEqual(checkout_steps[0]["with"].get("fetch-depth"), "0")

        # Python 3.12 setup + DCO check + scripts/check.py --ci
        py_steps = [s for s in steps if str(s.get("uses", "")).startswith("actions/setup-python@")]
        self.assertEqual(len(py_steps), 1)
        self.assertEqual(py_steps[0]["with"].get("python-version"), "3.12")

        all_runs = "\n".join(str(s.get("run", "")) for s in steps)
        self.assertIn("python -B scripts/fetch_uv.py --github-path", all_runs)
        self.assertIn("uv sync --locked --no-progress", all_runs)
        self.assertIn("Signed-off-by:", all_runs)
        self.assertIn("python -B scripts/check.py --ci --docs-only", all_runs)
        self.assertIn("python -B scripts/check.py --ci", all_runs)
        self.assertNotIn("astral-sh/setup-uv", self.ci_text)
        scope_steps = [s for s in steps if s.get("id") == "scope"]
        self.assertEqual(len(scope_steps), 1)
        scope_run = str(scope_steps[0].get("run", ""))
        self.assertIn("docs_only=", scope_run)
        self.assertIn('"README.en.md"', scope_run)
        self.assertIn("docs/assets/", scope_run)
        self.assertIn('(".png", ".svg")', scope_run)
        self.assertNotIn("THIRD-PARTY-NOTICES.txt", scope_run)
        self.assertNotIn('"LICENSE"', scope_run)

    def test_release_workflow_is_read_only_main_guarded_and_never_publishes(self) -> None:
        self.assertEqual(_unquote(self.rel_blocks["name"][0]), "Release Build Check")
        self.assertEqual(self.rel_blocks["permissions"], ["{}"])

        conc_map: dict[str, str] = {}
        for line in self.rel_blocks["concurrency"][1:]:
            k, _, v = line.strip().partition(":")
            conc_map[k.strip()] = _unquote(v)
        self.assertEqual(conc_map.get("group"), "release-build-check")
        self.assertEqual(conc_map.get("cancel-in-progress"), "false")

        # Triggers: ONLY Monday 00:00 UTC schedule and bare workflow_dispatch
        on_lines = self.rel_blocks["on"][1:]
        triggers: dict[str, list[str]] = {}
        cur: str | None = None
        for line in on_lines:
            indent = len(line) - len(line.lstrip(" "))
            stripped = line.strip()
            if indent == 2 and ":" in stripped:
                k, _, rest = stripped.partition(":")
                cur = k.strip()
                triggers[cur] = [rest.strip()]
            elif cur is not None:
                triggers[cur].append(line)

        self.assertEqual(set(triggers.keys()), {"schedule", "workflow_dispatch"})
        self.assertEqual(triggers["workflow_dispatch"], [""])
        self.assertNotIn("inputs:", "\n".join(on_lines))
        crons = [
            _unquote(m.group(1))
            for sline in triggers["schedule"][1:]
            if (m := re.match(r"^\s*-\s*cron:\s*(.+)$", sline))
        ]
        self.assertEqual(crons, ["0 0 * * 1"])

        # Jobs: plan (ubuntu-24.04) + check (ubuntu-24.04) + build (windows-2025),
        # all guarded by main & strictly read-only permissions.
        self.assertEqual(set(self.rel_jobs.keys()), {"plan", "check", "build"})
        allowed_read_only_perms = {
            "plan": {"contents": "read", "actions": "read"},
            "check": {"contents": "read"},
            "build": {"contents": "read"},
        }
        for job_name, (fields, steps) in self.rel_jobs.items():
            with self.subTest(job=job_name):
                self.assertIn("github.ref == 'refs/heads/main'", str(fields.get("if", "")))
                self.assertEqual(fields.get("permissions"), allowed_read_only_perms[job_name])
                checkouts = [s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@")]
                if job_name in ("check", "build"):
                    self.assertEqual(len(checkouts), 1)
                for chk in checkouts:
                    self.assertEqual(chk["with"].get("persist-credentials"), "false")

        plan_fields, plan_steps = self.rel_jobs["plan"]
        self.assertEqual(plan_fields.get("runs-on"), "ubuntu-24.04")
        plan_outputs = plan_fields.get("outputs", {})
        self.assertIsInstance(plan_outputs, dict)
        self.assertIn("run_heavy", plan_outputs)
        plan_runs = "\n".join(str(s.get("run", "")) for s in plan_steps)
        self.assertIn("workflow_dispatch", plan_runs)
        self.assertIn("status=success", plan_runs)
        self.assertIn("fail-open", plan_runs)

        check_fields, check_steps = self.rel_jobs["check"]
        self.assertEqual(check_fields.get("runs-on"), "ubuntu-24.04")
        self.assertEqual(check_fields.get("needs"), "[plan]")
        check_cache_paths = [
            s["with"].get("path") for s in check_steps if str(s.get("uses", "")).startswith("actions/cache@")
        ]
        self.assertIn(".uv-cache", check_cache_paths)
        check_runs = "\n".join(str(s.get("run", "")) for s in check_steps)
        self.assertIn("python -B scripts/deps.py --audit", check_runs)
        self.assertIn("python -B scripts/check_docs.py", check_runs)
        self.assertIn("python -B scripts/check.py --ci", check_runs)

        build_fields, build_steps = self.rel_jobs["build"]
        self.assertEqual(build_fields.get("runs-on"), "windows-2025")
        self.assertEqual(build_fields.get("needs"), "[plan, check]")
        self.assertIn("needs.plan.outputs.run_heavy == 'true'", str(build_fields.get("if", "")))
        build_cache_paths = [
            s["with"].get("path") for s in build_steps if str(s.get("uses", "")).startswith("actions/cache@")
        ]
        self.assertIn(".uv-cache", build_cache_paths)
        pwsh_steps = [s for s in build_steps if s.get("run")]
        self.assertTrue(pwsh_steps)
        build_runs = "\n".join(str(s.get("run", "")) for s in pwsh_steps)
        self.assertIn("python -B scripts/check.py --ci --include-slow", build_runs)
        pwsh_exe = shutil.which("pwsh") or (shutil.which("powershell") if sys.platform == "win32" else None)
        pwsh_payload: list[dict[str, str]] = []
        for step in pwsh_steps:
            self.assertEqual(step.get("shell"), "pwsh")
            run_text = str(step["run"])
            self.assertIn('$ErrorActionPreference = "Stop"', run_text)
            self.assertIn("$LASTEXITCODE", run_text)
            self.assertNotRegex(
                run_text,
                r"<<-?\s*['\"]?[A-Za-z_]",
                f"pwsh step {step.get('name')!r} must not use POSIX heredoc syntax",
            )
            pwsh_payload.append({"name": str(step.get("name", "")), "code": run_text})
        if pwsh_exe and pwsh_payload:
            ast_cmd = [
                pwsh_exe,
                "-NoLogo",
                "-NoProfile",
                "-Command",
                (
                    "$items = [Console]::In.ReadToEnd() | ConvertFrom-Json; "
                    "$failed = $false; "
                    "foreach ($item in @($items)) { "
                    "$tokens = $null; $errs = $null; "
                    "[void][System.Management.Automation.Language.Parser]"
                    "::ParseInput([string]$item.code, [ref]$tokens, [ref]$errs); "
                    "if ($errs.Count -gt 0) { $failed = $true; $errs | ForEach-Object { "
                    '[Console]::Error.WriteLine("$($item.name): $($_.Message)") } } }; '
                    "if ($failed) { exit 1 }"
                ),
            ]
            proc = subprocess.run(
                ast_cmd,
                input=json.dumps(pwsh_payload),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"pwsh AST parse failed: {proc.stderr.strip()}",
            )

        upload_steps = [s for s in build_steps if str(s.get("uses", "")).startswith("actions/upload-artifact@")]
        self.assertEqual(len(upload_steps), 1)
        self.assertEqual(upload_steps[0]["with"].get("retention-days"), "7")

        non_comment = "\n".join(_strip_comment(line) for line in self.rel_lines)
        self.assertNotRegex(non_comment, r"\b(?:contents|actions)\s*:\s*write\b")
        self.assertNotIn("gh release", non_comment)
        self.assertNotIn("git tag", non_comment)
        self.assertNotIn("download-artifact", non_comment)
        self.assertNotIn("astral-sh/setup-uv", non_comment)
        self.assertIn("scripts/fetch_uv.py --github-path", non_comment)
        self.assertIn("uv sync --locked --no-progress", non_comment)

    def test_repository_settings_and_dependabot_mirrors(self) -> None:
        self.assertEqual(self.settings["default_branch"], "main")
        self.assertTrue(self.settings["allow_squash_merge"])
        self.assertFalse(self.settings["allow_merge_commit"])
        self.assertFalse(self.settings["allow_rebase_merge"])
        self.assertEqual(self.settings["issue_creation_policy"], "collaborators_only")
        self.assertEqual(self.settings["pull_request_creation_policy"], "collaborators_only")
        self.assertTrue(self.settings["web_commit_signoff_required"])
        self.assertTrue(self.settings["private_vulnerability_reporting"])
        self.assertTrue(self.settings["vulnerability_alerts"])

        dep_raw = DEPENDABOT_CONFIG.read_bytes()
        self.assertFalse(dep_raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM is forbidden")
        self.assertNotIn(b"\r\n", dep_raw, "CRLF line endings are forbidden")
        dep_text = dep_raw.decode("utf-8")
        dep_non_comment = "\n".join(_strip_comment(line) for line in dep_text.splitlines())
        self.assertIn("package-ecosystem: github-actions", dep_non_comment)
        self.assertIn("package-ecosystem: uv", dep_non_comment)
        self.assertEqual(dep_non_comment.count("interval: daily"), 2)
        self.assertNotRegex(dep_non_comment, r"\binterval:\s*(?:weekly|monthly|quarterly|semiannually|yearly)\b")
        self.assertNotRegex(dep_non_comment, r"(?m)^\s*day\s*:")
        self.assertNotRegex(dep_non_comment, r"\bcooldown\s*:")
        self.assertNotRegex(dep_non_comment, r"\bdefault-days\s*:")
        self.assertIn("rebase-strategy: disabled", dep_non_comment)
        self.assertIn("timezone: Asia/Shanghai", dep_non_comment)

    def test_pr_template_uses_plain_bullets_without_tasklist_checkboxes(self) -> None:
        raw = PR_TEMPLATE.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM is forbidden")
        self.assertNotIn(b"\r\n", raw, "CRLF line endings are forbidden")
        text = raw.decode("utf-8")
        self.assertNotRegex(
            text,
            r"(?m)^\s*-\s*\[[ xX]\]",
            "PR template must use plain '-' bullets instead of '- [ ]' tasklist checkboxes",
        )
        self.assertIn("python -B scripts/check.py --quick", text)


if __name__ == "__main__":
    unittest.main(verbosity=1)
