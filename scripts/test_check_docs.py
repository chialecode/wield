"""Regression fixtures for scripts/check_docs.py (zero third-party dependencies).

Run from any directory:
    python -B scripts/test_check_docs.py

Every fixture lives in its own temporary directory; the working tree is never written.
Fixture names are synthetic and must never be real sibling or reference project names.
"""

from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True

import check_docs  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
GOOD_README = "# Fixture\n\nSee [guide](docs/guide.md#usage).\n"
GOOD_GUIDE = "# Guide\n\n## Usage\n\nText.\n"


class FixtureCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wield-check-docs-")
        self.workspace = Path(self._tmp.name)
        self.root = self.workspace / "fixture-repo"
        self.root.mkdir()
        self.write("README.md", GOOD_README)
        self.write("docs/guide.md", GOOD_GUIDE)
        env = {k: v for k, v in os.environ.items() if k != "WIELD_REFERENCE_DIR"}
        self._env = mock.patch.dict(os.environ, env, clear=True)
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def write(self, rel: str, text: str, *, raw: bytes | None = None) -> None:
        target = self.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if raw is not None:
            target.write_bytes(raw)
        else:
            target.write_text(text, encoding="utf-8", newline="\n")

    def run_check(self, ref_dir: str | None = None, *, check_layout: bool = False) -> list[str]:
        errors, _, _ = check_docs.check(
            self.root,
            ref_dir_override=ref_dir,
            check_layout=check_layout,
        )
        return errors

    def assertFlags(self, fragment: str, errors: list[str]) -> None:
        self.assertTrue(
            any(fragment in err for err in errors),
            f"expected an error containing {fragment!r}, got {errors!r}",
        )


class PositiveTests(FixtureCase):
    def test_clean_fixture_passes(self) -> None:
        self.assertEqual(self.run_check(), [])

    def test_code_spans_and_fences_are_not_checked_as_links(self) -> None:
        self.write("docs/guide.md", GOOD_GUIDE + "\n`[x](missing.md)`\n\n```text\n[y](gone.md)\n```\n")
        self.assertEqual(self.run_check(), [])

    def test_html_anchor_is_accepted(self) -> None:
        self.write("README.md", "# Fixture\n\n[a](docs/guide.md#custom)\n")
        self.write("docs/guide.md", '# Guide\n\n<a id="custom"></a>\n## Other\n')
        self.assertEqual(self.run_check(), [])

    def test_repository_working_tree_passes(self) -> None:
        if os.environ.get("WIELD_CHECK_SKIP_LIVE_SELF") == "1":
            self.skipTest("already verified by scripts/check.py docs step")
        errors, count, _ = check_docs.check(REPO_ROOT)
        self.assertEqual(errors, [])
        self.assertGreater(count, 0)


class LinkTests(FixtureCase):
    def test_broken_link(self) -> None:
        self.write("README.md", "# Fixture\n\n[x](docs/missing.md)\n")
        self.assertFlags("broken relative link target", self.run_check())

    def test_missing_anchor(self) -> None:
        self.write("README.md", "# Fixture\n\n[x](docs/guide.md#nowhere)\n")
        self.assertFlags("missing anchor #nowhere", self.run_check())

    def test_reference_style_link(self) -> None:
        self.write("README.md", "# Fixture\n\n[x][id]\n\n[id]: docs/guide.md\n")
        self.assertFlags("reference-style Markdown links are forbidden", self.run_check())

    def test_file_scheme_link_is_forbidden(self) -> None:
        self.write("README.md", "# Fixture\n\n[x](file:///tmp/notes.md)\n")
        self.assertFlags("file:// links are forbidden", self.run_check())

    def test_backslash_and_root_relative_links_are_forbidden(self) -> None:
        self.write("README.md", "# Fixture\n\n[x](docs\\guide.md)\n")
        self.assertFlags("forward-slash relative link", self.run_check())
        self.write("README.md", "# Fixture\n\n[x](/docs/guide.md)\n")
        self.assertFlags("forward-slash relative link", self.run_check())

    def test_link_escaping_root(self) -> None:
        self.write("README.md", "# Fixture\n\n[x](../outside.md)\n")
        self.assertFlags("link escapes repository root", self.run_check())


class FormatAndLayoutTests(FixtureCase):
    def test_yaml_frontmatter(self) -> None:
        self.write("docs/guide.md", "---\ntitle: x\n---\n" + GOOD_GUIDE)
        self.assertFlags("YAML frontmatter", self.run_check())

    def test_bom(self) -> None:
        self.write("docs/guide.md", "", raw=b"\xef\xbb\xbf" + GOOD_GUIDE.encode())
        self.assertFlags("UTF-8 BOM is not allowed", self.run_check())

    def test_crlf(self) -> None:
        self.write("docs/guide.md", "", raw=GOOD_GUIDE.replace("\n", "\r\n").encode())
        self.assertFlags("CRLF line endings are not allowed", self.run_check())

    def test_crlf_allowed_for_windows_scripts(self) -> None:
        self.write("scripts/run.cmd", "", raw=b"@echo off\r\nexit /b 0\r\n")
        self.write("scripts/run.ps1", "", raw=b"Write-Host 'ok'\r\n")
        self.assertEqual(self.run_check(), [])

    def test_docs_filename_must_be_kebab_case(self) -> None:
        self.write("docs/Bad_Name.md", "# Bad\n")
        self.assertFlags("lowercase kebab-case", self.run_check())

    def test_claude_md_contract(self) -> None:
        self.write("CLAUDE.md", "@AGENTS.md\nextra\n")
        self.assertFlags("CLAUDE.md: must contain strictly", self.run_check())

    def test_layout_requires_dated_research_and_allowed_subdirs(self) -> None:
        self.write("docs/research/undated.md", "# Undated\n")
        self.write("docs/guides/quick-start.md", "# Quick Start\n")
        self.write("docs/reference/cli-and-env.md", "# CLI\n")
        self.write("docs/assets/icon.svg", "<svg/>\n")
        self.write("docs/unknown-dir/note.md", "# Note\n")
        errors = self.run_check(check_layout=True)
        self.assertFlags("missing required file: AGENTS.md", errors)
        self.assertFlags("dated research file matching YYYY-MM-DD-<topic>.md", errors)
        self.assertFlags("docs/unknown-dir: unexpected docs subdirectory", errors)
        self.assertFalse(any("docs/guides:" in err for err in errors))
        self.assertFalse(any("docs/reference:" in err for err in errors))
        self.assertFalse(any("docs/assets:" in err for err in errors))


class HygieneTests(FixtureCase):
    def test_windows_absolute_path(self) -> None:
        self.write("docs/guide.md", GOOD_GUIDE + "\nSee " + "Q:" + "\\work\\notes.\n")
        self.assertFlags("Windows absolute path", self.run_check())

    def test_unix_home_path(self) -> None:
        self.write("docs/guide.md", GOOD_GUIDE + "\nSee /" + "home/someone/notes.\n")
        self.assertFlags("Unix home path", self.run_check())

    def test_api_secret(self) -> None:
        fake = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
        self.write("docs/guide.md", GOOD_GUIDE + f"\nkey {fake}\n")
        self.assertFlags("API secret key", self.run_check())

    def test_github_token(self) -> None:
        fake = "ghp_" + "Z" * 36
        self.write("notes.txt", f"token {fake}\n")
        self.assertFlags("GitHub token", self.run_check())

    def test_secret_in_extensionless_hook(self) -> None:
        fake = "AKIA" + "ABCDEFGHIJKLMNOP"
        self.write(".githooks/pre-push", f"#!/bin/sh\necho {fake}\n")
        self.assertFlags("AWS access key", self.run_check())

    def test_private_key_block(self) -> None:
        header = "-----BEGIN " + "PRIVATE KEY-----"
        self.write("docs/guide.md", GOOD_GUIDE + f"\n{header}\n")
        self.assertFlags("private key block", self.run_check())

    def test_credential_embedded_url(self) -> None:
        sample = "https://" + "alice" + ":" + "notreal" + "@example.invalid/repo"
        self.write("docs/guide.md", GOOD_GUIDE + f"\n{sample}\n")
        self.assertFlags("credential-embedded URL", self.run_check())

    def test_session_cookie_token(self) -> None:
        sample = "sessionid" + "=" + "SyntheticVal99"
        self.write("docs/guide.md", GOOD_GUIDE + f"\n{sample}\n")
        self.assertFlags("session or cookie token", self.run_check())

    def test_signed_url_parameter(self) -> None:
        sample = "https://example.invalid/feed?" + "a_bogus" + "=ABCD1234"
        self.write("docs/guide.md", GOOD_GUIDE + f"\n{sample}\n")
        self.assertFlags("signed URL parameter", self.run_check())

    def test_hardcoded_credential_assignment(self) -> None:
        sample = "api_" + 'key = "' + "Z" * 24 + '"'
        self.write("notes.txt", f"{sample}\n")
        self.assertFlags("hardcoded credential assignment", self.run_check())

    def test_disallowed_content_rules_have_matching_labels(self) -> None:
        pattern_ids = [rule_id for rule_id, _ in check_docs.DISALLOWED_CONTENT_PATTERNS]
        self.assertEqual(len(pattern_ids), len(set(pattern_ids)))
        self.assertEqual(set(pattern_ids), set(check_docs.DISALLOWED_CONTENT_LABELS))

    def test_forbidden_database_and_vault_files(self) -> None:
        self.write("data/gateway.db", "", raw=b"SQLite format 3\x00")
        self.assertFlags("forbidden sensitive or database file", self.run_check())
        (self.root / "data" / "gateway.db").unlink()

        self.write("data/gateway.db-wal", "", raw=b"wal")
        self.assertFlags("forbidden sensitive or database file", self.run_check())
        (self.root / "data" / "gateway.db-wal").unlink()

        self.write("secrets/vault.enc", "", raw=b"encrypted")
        self.assertFlags("forbidden sensitive or database file", self.run_check())

    def test_env_file_forbidden_but_example_allowed(self) -> None:
        self.write(".env.example", "", raw=b"KEY=\n")
        self.assertEqual(self.run_check(), [])
        self.write(".env.local", "", raw=b"KEY=\n")
        self.assertFlags("forbidden sensitive or database file", self.run_check())

    def test_docs_reference_is_checked_while_root_reference_is_excluded(self) -> None:
        self.write("reference/external.md", "# External\n\nPath " + "Q:" + "\\local\\ref\n")
        self.assertEqual(self.run_check(), [])

        self.write("docs/reference/cli.md", "# CLI\n\nBroken [link](missing.md).\n")
        self.assertFlags("docs/reference/cli.md: broken relative link target", self.run_check())


class ReferenceNameTests(FixtureCase):
    def test_distinctive_sibling_repository_name(self) -> None:
        sibling = self.workspace / "zeta-quill"
        (sibling / ".git").mkdir(parents=True)
        self.write("docs/guide.md", GOOD_GUIDE + "\nBorrowed from zeta-quill.\n")
        self.assertFlags("forbidden reference or sibling repository name (zeta-quill)", self.run_check())

    def test_sibling_name_inside_external_url_is_ignored(self) -> None:
        for name in ("zeta-quill", "offset"):
            ((self.workspace / name) / ".git").mkdir(parents=True)
        self.write(
            "docs/guide.md",
            GOOD_GUIDE + "\n[a](https://example.org/zeta-quill/docs)\n" + "[b](https://example.org/other/offset)\n",
        )
        self.assertEqual(self.run_check(), [])

    def test_owner_github_url_is_not_stripped(self) -> None:
        for name in ("zeta-quill", "offset"):
            ((self.workspace / name) / ".git").mkdir(parents=True)
        self.write("docs/guide.md", GOOD_GUIDE + "\n[a](https://github.com/example-owner/offset)\n")
        self.assertFlags("forbidden reference or sibling repository name (offset)", self.run_check())
        self.write("docs/guide.md", GOOD_GUIDE + "\n[b](https://github.com/example-owner/zeta-quill)\n")
        self.assertFlags("forbidden reference or sibling repository name (zeta-quill)", self.run_check())

    def test_reference_index_names(self) -> None:
        ref_dir = self.workspace / "ref-index"
        ref_dir.mkdir()
        (ref_dir / "README.md").write_text("# Index\n\n### someorg/alphalib\n", encoding="utf-8", newline="\n")
        self.write("docs/guide.md", GOOD_GUIDE + "\nInspired by alphalib.\n")
        self.assertFlags("(alphalib)", self.run_check(ref_dir=str(ref_dir)))

    def test_reference_index_via_ancestor_scan(self) -> None:
        ref_dir = self.workspace / "reference" / self.root.name
        ref_dir.mkdir(parents=True)
        (ref_dir / "INDEX.md").write_text("# Index\n\n## someorg/betakit\n", encoding="utf-8", newline="\n")
        self.write("docs/guide.md", GOOD_GUIDE + "\nUses someorg/betakit ideas.\n")
        self.assertFlags("(someorg/betakit)", self.run_check())

    def test_single_word_sibling_repo_allows_ordinary_code_and_prose(self) -> None:
        for name in ("offset", "cipher"):
            ((self.workspace / name) / ".git").mkdir(parents=True)

        self.write(
            "src/sample.py",
            "\n".join(
                [
                    "def apply(pos: int, step: int) -> int:",
                    "    offset = step",
                    '    msg = "Encrypted payload has invalid cipher header"',
                    "    return pos + offset + len(msg)",
                    "",
                ]
            ),
        )
        self.write(
            "docs/guide.md",
            GOOD_GUIDE + "\nHandles pixel offset alignment and cipher nonce verification.\n",
        )
        self.assertEqual(self.run_check(), [])

    def test_single_word_sibling_repo_flags_software_repo_and_path_mentions(self) -> None:
        for name in ("offset", "cipher"):
            ((self.workspace / name) / ".git").mkdir(parents=True)

        cases = (
            ("docs/guide.md", "See example-owner/offset for code.", "offset"),
            ("docs/guide.md", "Located at ../offset directory.", "offset"),
            ("docs/guide.md", "这里参考 offset 实现。", "offset"),
            ("docs/guide.md", "参考项目：offset。", "offset"),
            ("docs/guide.md", "同级仓库 cipher。", "cipher"),
            ("docs/guide.md", "参见《cipher》。", "cipher"),
            ("docs/guide.md", "From cipher repo history.", "cipher"),
            ("docs/guide.md", "See sibling repo offset.", "offset"),
            ("src/sample.py", "# 参考 offset 项目\n", "offset"),
        )
        for rel, line, expected in cases:
            with self.subTest(rel=rel, line=line, expected=expected):
                self.write("docs/guide.md", GOOD_GUIDE)
                sample_py = self.root / "src" / "sample.py"
                if sample_py.exists():
                    sample_py.unlink()
                body = (GOOD_GUIDE + "\n" + line + "\n") if rel.endswith(".md") else line
                self.write(rel, body)
                self.assertFlags(
                    f"forbidden reference or sibling repository name ({expected})",
                    self.run_check(),
                )

    def test_sibling_context_pattern_is_linear_on_long_whitespace_inputs(self) -> None:
        pat = check_docs._build_sibling_context_pattern("offset")
        spaces = " " * 50_000
        payloads = (
            f"参考{spaces}nomatch",
            f"offset{spaces}nomatch",
            f"sibling repo{spaces}nomatch",
            f"github.com/{'a' * 50_000}nomatch",
        )
        t0 = time.perf_counter()
        for payload in payloads:
            self.assertIsNone(pat.search(payload))
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 1.0, f"expected linear-time regex scan, took {elapsed:.3f}s")

    def test_per_project_reference_root_detected_before_repo_bucket_exists(self) -> None:
        # New repository without `reference/<this_repo>/` alongside sibling project
        # buckets and an empty placeholder bucket still uses context-aware matching
        # for single plain-alpha buckets while keeping unpacked third-party refs strict.
        ((self.workspace / "offset") / ".git").mkdir(parents=True)
        (self.workspace / "reference" / "offset").mkdir(parents=True)
        (self.workspace / "reference" / "offset" / "PROPOSALS.md").write_text(
            "# Proposals\n", encoding="utf-8", newline="\n"
        )
        (self.workspace / "reference" / "quartz").mkdir(parents=True)  # empty placeholder bucket
        unpacked = self.workspace / "reference" / "cipher"
        (unpacked / "src").mkdir(parents=True)
        (unpacked / "README.md").write_text("# Third-party reference\n", encoding="utf-8", newline="\n")

        self.write("docs/guide.md", GOOD_GUIDE + "\nStreaming offset and quartz clock ticks.\n")
        self.assertEqual(self.run_check(), [])

        self.write("docs/guide.md", GOOD_GUIDE + "\n参考 offset 项目。\n")
        self.assertFlags("(offset)", self.run_check())

        self.write("docs/guide.md", GOOD_GUIDE + "\nSee sibling repo quartz.\n")
        self.assertFlags("(quartz)", self.run_check())

        self.write("docs/guide.md", GOOD_GUIDE + "\nMentions cipher directly.\n")
        self.assertFlags("(cipher)", self.run_check())

    def test_linked_worktree_resolves_git_common_dir_parent_siblings(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git executable not available")
        main_parent = self.workspace / "main-ws"
        main_repo = main_parent / "alpha-app"
        ((main_parent / "zeta-quill") / ".git").mkdir(parents=True)
        main_repo.mkdir(parents=True)

        git_env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        creation_flags = 0x08000000 if sys.platform == "win32" else 0

        def run_git(cwd: Path, *args: str) -> None:
            proc = subprocess.run(
                ["git", *args],
                cwd=cwd,
                env=git_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creation_flags,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"git {args} failed: {proc.stderr}")

        run_git(main_repo, "init", "-b", "main")
        run_git(main_repo, "config", "user.name", "Fixture User")
        run_git(main_repo, "config", "user.email", "fixture@example.invalid")
        (main_repo / "README.md").write_text("# Main\n", encoding="utf-8", newline="\n")
        run_git(main_repo, "add", "README.md")
        run_git(main_repo, "commit", "-m", "chore: init")

        wt_root = self.workspace / "isolated-slot" / "wt-alpha"
        wt_root.parent.mkdir(parents=True)
        run_git(main_repo, "worktree", "add", "-b", "docs/test", str(wt_root), "main")
        try:
            self.assertEqual(check_docs._resolve_effective_repo_root(wt_root), main_repo.resolve())
            (wt_root / "README.md").write_text("# Main\n\nBorrowed from zeta-quill.\n", encoding="utf-8", newline="\n")
            errors, _, _ = check_docs.check(wt_root, check_layout=False)
            self.assertFlags("forbidden reference or sibling repository name (zeta-quill)", errors)
        finally:
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(wt_root)],
                cwd=main_repo,
                env=git_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                creationflags=creation_flags,
                check=False,
            )


class CliTests(FixtureCase):
    def test_exit_codes(self) -> None:
        args = ["--root", str(self.root), "--no-layout-check"]
        with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            self.assertEqual(check_docs.main(args), 0)
            self.write("README.md", "# Fixture\n\n[x](docs/missing.md)\n")
            self.assertEqual(check_docs.main(args), 1)

    def test_cli_reports_label_without_echoing_matched_value(self) -> None:
        sample = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
        self.write("docs/guide.md", GOOD_GUIDE + f"\nvalue {sample}\n")
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        args = ["--root", str(self.root), "--no-layout-check"]
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            code = check_docs.main(args)
        self.assertEqual(code, 1)
        self.assertIn("docs/guide.md:", err_buf.getvalue())
        self.assertIn("API secret key", err_buf.getvalue())
        self.assertNotIn(sample, err_buf.getvalue())
        self.assertNotIn(sample, out_buf.getvalue())


class ToolchainParityTests(FixtureCase):
    def _write_toolchain_files(
        self,
        py_ver: str = "3.12",
        requires_py: str = ">=3.12,<3.13",
        uv_ver: str = "0.13.7",
    ) -> None:
        self.write(".python-version", f"{py_ver}\n")
        self.write(
            "pyproject.toml",
            f'[project]\nname = "fixture-ws"\nrequires-python = "{requires_py}"\n',
        )
        self.write("scripts/fetch_uv.py", f'UV_VERSION = "{uv_ver}"\n')

    def test_matching_python_and_uv_versions_pass(self) -> None:
        self._write_toolchain_files()
        self.write(
            "README.md",
            "# Fixture\n\n[English](README.en.md)\n\n"
            "## Quick Start\n\nPython `3.12`, `scripts/fetch_uv.py` (uv 0.13.7).\n",
        )
        self.write(
            "README.en.md",
            "# Fixture\n\n[简体中文](README.md)\n\n"
            "## Quick Start\n\nPython `3.12`, `scripts/fetch_uv.py` (uv 0.13.7).\n",
        )
        self.assertEqual(self.run_check(), [])

    def test_stale_python_and_uv_versions_fail(self) -> None:
        self._write_toolchain_files()
        self.write(
            "README.md",
            "# Fixture\n\nRuns on Python 3.11 with scripts/fetch_uv.py (uv 0.12.0).\n",
        )
        errors = self.run_check()
        self.assertFlags("must mention locked Python 3.12", errors)
        self.assertFlags("stale Python version '3.11'", errors)
        self.assertFlags("stale uv version '0.12.0'", errors)
        self.assertFlags("without pinned uv 0.13.7", errors)

    def test_python_version_and_pyproject_disagreement_fails(self) -> None:
        self._write_toolchain_files(py_ver="3.12", requires_py=">=3.13,<3.14")
        self.write("README.md", "# Fixture\n\nPython 3.12.\n")
        self.assertFlags(".python-version (3.12) disagrees with pyproject.toml", self.run_check())


class SchemaAndManifestParityTests(FixtureCase):
    def _write_db_and_manifest(self, schema_ver: int = 2) -> None:
        self.write(
            "packages/wield-app/src/wield/core/db.py",
            f"LATEST_SCHEMA_VERSION = {schema_ver}\n",
        )
        self.write(
            "packages/wield-sdk/src/wield/sdk/manifest.py",
            "\n".join(
                [
                    "_RAW = (",
                    '    ToolManifest(tool_id="subtitle_studio", stage="MVP-1", '
                    'standalone_mode="detached_and_direct", process_layer="L2"),',
                    '    ToolManifest(tool_id="glossary_hub", stage="MVP-1", '
                    'standalone_mode="dock_only", process_layer="L0"),',
                    '    ToolManifest(tool_id="ai_gateway", stage="MVP-1", '
                    'standalone_mode="headless_daemon", process_layer="L1"),',
                    '    ToolManifest(tool_id="snap_pin", stage="MVP-2", '
                    'standalone_mode="micro_resident", process_layer="L0"),',
                    ")",
                    "",
                ]
            ),
        )

    def test_matching_schema_and_mvp1_manifest_pass(self) -> None:
        self._write_db_and_manifest(2)
        self.write(
            "README.md",
            "# Fixture\n\n[English](README.en.md)\n\n"
            "## 当前可用（MVP-1）与规划路线图\n\n"
            "### 现在即可使用（MVP-1）\n\n"
            "2 区 Main Dock: `subtitle_studio`, `glossary_hub` (`workspace.db` Schema v2).\n"
            "Fixed 3 standalone `tool_id`s.\n\n"
            "### 规划路线图\n\n`snap_pin` planned for MVP-2.\n",
        )
        self.write(
            "README.en.md",
            "# Fixture\n\n[简体中文](README.md)\n\n"
            "## Available Now (MVP-1) and Planned Roadmap\n\n"
            "### Available Now (MVP-1)\n\n"
            "2-zone Main Dock: `subtitle_studio`, `glossary_hub` (`workspace.db` Schema v2).\n"
            "Fixed 3 standalone `tool_id`s.\n\n"
            "### Planned Roadmap\n\n`snap_pin` planned for MVP-2.\n",
        )
        self.assertEqual(self.run_check(), [])

    def test_editorial_readme_without_raw_tool_ids_passes_while_specs_enforce_manifest(self) -> None:
        self._write_db_and_manifest(2)
        self.write(
            "README.md",
            "# Fixture\n\n[English](README.en.md)\n\n## 功能\n\n离线字幕工坊与术语库。\n",
        )
        self.write(
            "README.en.md",
            "# Fixture\n\n[简体中文](README.md)\n\n## Features\n\nOffline Subtitle Studio and Glossary Hub.\n",
        )
        self.write(
            "docs/reference/cli-and-channels.md",
            "# CLI Reference\n\n`subtitle_studio`, `glossary_hub`, `ai_gateway`, `snap_pin`.\n"
            "Fixed 3 standalone `tool_id`s.\n",
        )
        self.write(
            "docs/design/architecture.md",
            "# Architecture\n\n2 区 Main Dock: `subtitle_studio`, `glossary_hub`, `ai_gateway`, `snap_pin`.\n",
        )
        self.assertEqual(self.run_check(), [])

    def test_schema_version_mismatch_fails(self) -> None:
        self._write_db_and_manifest(2)
        self.write(
            "README.md",
            "# Fixture\n\n### Available Now\n\nUses Schema v1.\n",
        )
        self.assertFlags("schema version mismatch", self.run_check())

        self.write("README.md", "# Fixture\n\nClean README.\n")
        self.write("docs/design/architecture.md", "# Architecture\n\nUses `user_version = 1`.\n")
        self.assertFlags("docs/design/architecture.md:3: schema version mismatch", self.run_check())

    def test_planned_tool_in_active_readme_and_missing_tool_in_spec_fail(self) -> None:
        self._write_db_and_manifest(2)
        self.write(
            "README.md",
            "# Fixture\n\n### Available Now\n\nPremature `snap_pin`.\n",
        )
        self.write(
            "docs/reference/cli-and-channels.md",
            "# CLI Reference\n\nOnly `subtitle_studio`, `ai_gateway`, `snap_pin`.\n",
        )
        errors = self.run_check()
        self.assertFlags("lists non-MVP-1 tool_id 'snap_pin'", errors)
        self.assertFlags(
            "docs/reference/cli-and-channels.md: manifest spec missing registered tool_id 'glossary_hub'", errors
        )

    def test_mismatched_dock_and_standalone_counts_fail(self) -> None:
        self._write_db_and_manifest(2)
        self.write(
            "README.md",
            "# Fixture\n\n### Available Now\n\n5-pane dock with 9 standalone `tool_id`s.\n",
        )
        errors = self.run_check()
        self.assertFlags("dock module count mismatch", errors)
        self.assertFlags("standalone tool_id count mismatch", errors)


class AntiGhostDependencyTests(FixtureCase):
    def _write_manifests(self, extra_pkg: str | None = None) -> None:
        extra = f'  "{extra_pkg}",\n' if extra_pkg else ""
        self.write(
            "pyproject.toml",
            '[project]\nname = "fixture-ws"\nrequires-python = ">=3.12,<3.13"\n'
            f'dependencies = [\n  "fastapi>=0.115",\n{extra}]\n',
        )
        lock_extra = f'\n[[package]]\nname = "{extra_pkg}"\nversion = "1.0.0"\n' if extra_pkg else ""
        self.write(
            "uv.lock",
            f'[[package]]\nname = "fastapi"\nversion = "0.115.0"\n{lock_extra}',
        )

    def test_uninstalled_ghost_packages_flagged_in_active_sections(self) -> None:
        self._write_manifests()
        self.write(
            "README.md",
            "# Fixture\n\nPython 3.12.\n\n## Active Stack\n\nUses `ctranslate2` and `llama-server`.\n",
        )
        errors = self.run_check()
        self.assertFlags("uninstalled package 'ctranslate2'", errors)
        self.assertFlags("uninstalled package 'llama-server'", errors)

    def test_ghost_packages_allowed_in_planned_roadmap_mermaid_or_when_installed(self) -> None:
        self._write_manifests()
        self.write(
            "README.md",
            "# Fixture\n\nPython 3.12.\n\n"
            "### 规划路线图\n\nSelf-hosted `llama-server` and optional `ctranslate2`.\n\n"
            "## Architecture\n\n```mermaid\nflowchart LR\n"
            '  PlannedW["Planned: llama-server (V1)"]\n```\n',
        )
        self.assertEqual(self.run_check(), [])

        self._write_manifests(extra_pkg="ctranslate2")
        self.write("README.md", "# Fixture\n\nPython 3.12.\n\nUses `ctranslate2`.\n")
        self.assertEqual(self.run_check(), [])


class BilingualParityTests(FixtureCase):
    def _write_clean_pair(self) -> None:
        self.write("docs/guide.md", "# 使用指南\n\n## 用法\n\n中文文档。\n")
        self.write("docs/english-note.md", "# English Note\n\nPlain ASCII English.\n")
        self.write("docs/assets/shot-dark.png", "", raw=b"\x89PNG\r\n\x1a\n")
        self.write("docs/assets/shot-light.png", "", raw=b"\x89PNG\r\n\x1a\n")
        self.write(
            "README.md",
            "# 项目\n\n**简体中文** · [English](README.en.md)\n\n"
            "<picture>\n"
            '  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/shot-dark.png">\n'
            '  <img src="docs/assets/shot-light.png" alt="Shot">\n'
            "</picture>\n\n"
            "## 概览\n\n见[指南](docs/guide.md)。\n\n"
            "## 文档\n\n```markdown\n## Ignored Fenced H2\n```\n",
        )
        self.write(
            "README.en.md",
            "# Project\n\n[简体中文](README.md) · **English**\n\n"
            "<picture>\n"
            '  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/shot-dark.png">\n'
            '  <img src="docs/assets/shot-light.png" alt="Shot">\n'
            "</picture>\n\n"
            "## Overview\n\nSee [Guide (zh-CN)](docs/guide.md) and [English Note](docs/english-note.md).\n\n"
            '## Docs\n\n<a href="docs/guide.md">Guide (zh-CN)</a>\n',
        )

    def test_clean_bilingual_pair_passes(self) -> None:
        self._write_clean_pair()
        self.assertEqual(self.run_check(), [])

    def test_h2_heading_count_mismatch_fails(self) -> None:
        self._write_clean_pair()
        en = (self.root / "README.en.md").read_text(encoding="utf-8") + "\n## Extra Section\n"
        self.write("README.en.md", en)
        self.assertFlags("H2 heading count mismatch", self.run_check())

    def test_missing_mutual_language_switchers_fail(self) -> None:
        self._write_clean_pair()
        self.write(
            "README.md",
            (self.root / "README.md").read_text(encoding="utf-8").replace("[English](README.en.md)", "English"),
        )
        self.assertFlags("README.md: missing language switcher link to README.en.md", self.run_check())

        self._write_clean_pair()
        self.write(
            "README.en.md",
            (self.root / "README.en.md").read_text(encoding="utf-8").replace("[简体中文](README.md)", "简体中文"),
        )
        self.assertFlags("README.en.md: missing language switcher link to README.md", self.run_check())

    def test_docs_assets_mismatch_and_missing_file_fail(self) -> None:
        self._write_clean_pair()
        self.write(
            "README.en.md",
            (self.root / "README.en.md").read_text(encoding="utf-8").replace("shot-dark.png", "shot-light.png"),
        )
        self.assertFlags("docs/assets image set mismatch", self.run_check())

        self._write_clean_pair()
        (self.root / "docs" / "assets" / "shot-dark.png").unlink()
        self.assertFlags("does not exist on disk: docs/assets/shot-dark.png", self.run_check())

    def test_chinese_docs_link_missing_zh_cn_tag_fails(self) -> None:
        self._write_clean_pair()
        self.write(
            "README.en.md",
            (self.root / "README.en.md").read_text(encoding="utf-8").replace("[Guide (zh-CN)]", "[Guide]"),
        )
        self.assertFlags("must carry '(zh-CN)' in link text", self.run_check())

        self._write_clean_pair()
        self.write(
            "README.en.md",
            (self.root / "README.en.md").read_text(encoding="utf-8").replace(">Guide (zh-CN)<", ">Guide<"),
        )
        self.assertFlags("must carry '(zh-CN)' in link text", self.run_check())


class GitIndexDualSnapshotTests(FixtureCase):
    def _git(self, *args: str) -> None:
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        proc = subprocess.run(
            ["git", *args],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"git {' '.join(args)} failed: {proc.stderr}")

    def test_staged_only_leaks_caught_via_batched_cat_file_without_git_show(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git executable not available")

        # Create a synthetic sibling git repository to verify sibling detection inside staged blobs.
        sibling = self.workspace / "zephyr-vault"
        (sibling / ".git").mkdir(parents=True)

        self._git("init", "-q")
        self._git("config", "user.name", "Fixture Tester")
        self._git("config", "user.email", "tester@example.invalid")

        # Stage leaks into Git Index, then clean/delete them in the working tree.
        drive_prefix = chr(67) + ":\\Users\\alice\\notes.txt"
        marker_sample = "ghp_" + ("9" * 24)
        self.write(
            "docs/guide.md",
            f"# Guide\n\n## Usage\n\nPath {drive_prefix}\nSample {marker_sample}\nSee zephyr-vault repo.\n",
        )
        self.write("CLAUDE.md", "wrong content\n")
        self.write(".env.local", "MODE=dev\n")
        self._git("add", "README.md", "docs/guide.md", "CLAUDE.md", ".env.local")

        # Restore working tree to completely clean state without updating the Git Index.
        self.write("docs/guide.md", GOOD_GUIDE)
        self.write("CLAUDE.md", "@AGENTS.md\n")
        (self.root / ".env.local").unlink()

        real_run = subprocess.run
        git_invocations: list[list[str]] = []

        def _spy_run(cmd, *args, **kwargs):
            if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]) == "git":
                git_invocations.append([str(part) for part in cmd])
            return real_run(cmd, *args, **kwargs)

        with mock.patch("check_docs.subprocess.run", side_effect=_spy_run):
            errors = self.run_check()

        self.assertFlags("[git-index] docs/guide.md:5: contains machine-specific Windows absolute path", errors)
        self.assertFlags("[git-index] docs/guide.md:6: contains forbidden GitHub token", errors)
        self.assertFlags("[git-index] docs/guide.md: contains forbidden reference or sibling repository name", errors)
        self.assertFlags("[git-index] .env.local: forbidden sensitive or database file in repository", errors)
        self.assertFlags("[git-index] CLAUDE.md: must contain strictly '@AGENTS.md'", errors)

        # Verify single batched cat-file --batch & ls-files --stage -z, and ZERO per-file git show calls.
        self.assertTrue(any(cmd[:3] == ["git", "ls-files", "--stage"] for cmd in git_invocations))
        cat_file_calls = [cmd for cmd in git_invocations if cmd[:3] == ["git", "cat-file", "--batch"]]
        self.assertEqual(len(cat_file_calls), 1, f"expected single batched cat-file call, got {git_invocations}")
        self.assertFalse(
            any(len(cmd) >= 2 and cmd[1] == "show" for cmd in git_invocations),
            f"per-file git show is forbidden: {git_invocations}",
        )

        # Once the clean working tree files are staged and .env.local unstaged, gate passes cleanly.
        self._git("rm", "--cached", "-q", ".env.local")
        self._git("add", "docs/guide.md", "CLAUDE.md")
        self.assertEqual(self.run_check(), [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
