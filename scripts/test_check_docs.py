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
        self.write("docs/unknown-dir/note.md", "# Note\n")
        errors = self.run_check(check_layout=True)
        self.assertFlags("missing required file: AGENTS.md", errors)
        self.assertFlags("dated research file matching YYYY-MM-DD-<topic>.md", errors)
        self.assertFlags("unexpected docs subdirectory", errors)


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


if __name__ == "__main__":
    unittest.main(verbosity=1)
