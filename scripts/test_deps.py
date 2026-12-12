"""Offline unit tests for scripts/deps.py (zero third-party deps, no live network).

Run from any directory:
    python -B scripts/test_deps.py
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True

import deps  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
VALID_SHA = "3d3c42e5aac5ba805825da76410c181273ba90b1"
NOW = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)


class FakeHttpClient:
    def __init__(self, responses: dict[str, object], *, post_responses: dict[str, object] | None = None) -> None:
        self.responses = responses
        self.post_responses = post_responses or {}

    def get_json(self, url: str, headers: dict[str, str] | None = None) -> object:
        if url not in self.responses:
            raise deps.HttpStatusError(404, url)
        val = self.responses[url]
        if isinstance(val, Exception):
            raise val
        return val

    def post_json(
        self,
        url: str,
        payload: dict[str, object],
        headers: dict[str, str] | None = None,
    ) -> object:
        if url not in self.post_responses:
            raise deps.HttpStatusError(404, url)
        val = self.post_responses[url]
        if isinstance(val, Exception):
            raise val
        return val


class DepsFixtureCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wield-deps-")
        self.root = Path(self._tmp.name) / "repo"
        (self.root / "scripts").mkdir(parents=True)
        (self.root / ".github" / "workflows").mkdir(parents=True)
        self.write("scripts/deps-exceptions.json", json.dumps({"schemaVersion": 1, "exceptions": []}) + "\n")
        self.write(
            ".github/actions-policy.json",
            json.dumps(
                {
                    "permissions": {"enabled": True, "allowed_actions": "selected", "sha_pinning_required": True},
                    "selectedActions": {
                        "github_owned_allowed": False,
                        "verified_allowed": False,
                        "patterns_allowed": ["actions/checkout@*"],
                    },
                }
            )
            + "\n",
        )
        self.write(
            ".github/workflows/ci.yml",
            (
                "name: CI\njobs:\n  repository-quality:\n    steps:\n"
                f"      - uses: actions/checkout@{VALID_SHA} # v7.0.1\n"
            ),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, rel: str, text: str) -> None:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")


class DepsTests(DepsFixtureCase):
    def test_offline_mode_passes_gracefully_without_uv_lock_and_checks_workflows(self) -> None:
        rc, report = deps.run_audit(self.root, offline=True, now_utc=NOW)
        self.assertEqual(rc, 0)
        self.assertEqual(report["status"], "passed")
        self.assertFalse(report["uvLockPresent"])
        self.assertEqual(len(report["githubActions"]), 1)
        self.assertTrue(report["githubActions"][0]["isSha40"])
        self.assertTrue(report["githubActions"][0]["policyAllowed"])

    def test_offline_mode_rejects_unpinned_or_disallowed_action(self) -> None:
        self.write(
            ".github/workflows/ci.yml",
            "name: CI\njobs:\n  repository-quality:\n    steps:\n      - uses: actions/checkout@v7\n",
        )
        rc, report = deps.run_audit(self.root, offline=True, now_utc=NOW)
        self.assertEqual(rc, 1)
        self.assertTrue(any("40-char SHA" in e for e in report["errors"]))

        self.write(
            ".github/workflows/ci.yml",
            f"name: CI\njobs:\n  repository-quality:\n    steps:\n      - uses: thirdparty/tool@{VALID_SHA} # v1.0.0\n",
        )
        rc2, report2 = deps.run_audit(self.root, offline=True, now_utc=NOW)
        self.assertEqual(rc2, 1)
        self.assertTrue(any("not permitted" in e for e in report2["errors"]))

    def test_expired_exception_fails_audit(self) -> None:
        self.write(
            "scripts/deps-exceptions.json",
            json.dumps(
                {
                    "schemaVersion": 1,
                    "exceptions": [
                        {
                            "id": "GHSA-0000-0000-0000",
                            "package": "httpx",
                            "reason": "test",
                            "reviewBy": "2026-12-01",
                        }
                    ],
                }
            )
            + "\n",
        )
        rc, report = deps.run_audit(self.root, offline=True, now_utc=NOW)
        self.assertEqual(rc, 1)
        self.assertTrue(any("expired" in e for e in report["errors"]))

    def test_online_audit_checks_uv_lock_cooldown_osv_and_actions(self) -> None:
        self.write(
            "pyproject.toml",
            '[project]\nname = "wield"\nversion = "0.1.0"\ndependencies = ["httpx>=0.27"]\n',
        )
        self.write(
            "uv.lock",
            (
                'version = 1\n\n[[package]]\nname = "httpx"\nversion = "0.27.0"\n'
                'source = { registry = "https://pypi.org/simple" }\n'
            ),
        )
        client = FakeHttpClient(
            responses={
                "https://pypi.org/pypi/httpx/json": {
                    "releases": {
                        "0.27.0": [{"upload_time_iso_8601": "2026-10-01T00:00:00Z"}],
                        "0.28.0": [{"upload_time_iso_8601": "2026-11-20T00:00:00Z"}],
                    }
                },
                "https://api.github.com/repos/actions/checkout/git/ref/tags/v7.0.1": {
                    "object": {"type": "commit", "sha": VALID_SHA}
                },
                "https://api.github.com/repos/actions/checkout/releases/latest": {
                    "tag_name": "v7.0.1",
                    "published_at": "2026-11-01T00:00:00Z",
                },
            },
            post_responses={
                deps.OSV_BATCH_URL: {"results": [{}]},
            },
        )
        out_path = self.root / "artifacts" / "audit" / "deps.json"
        rc, report = deps.run_audit(self.root, client=client, now_utc=NOW, output_path=out_path)
        self.assertEqual(rc, 0)
        self.assertTrue(out_path.is_file())
        self.assertTrue(report["uvLockPresent"])
        self.assertEqual(report["cooldownDays"], 0)
        self.assertEqual(report["directDependencies"][0]["cooldownStatus"], "upgrade-eligible")
        self.assertTrue(report["githubActions"][0]["shaMatch"])

    def test_default_zero_cooldown_flags_brand_new_releases_immediately(self) -> None:
        self.assertEqual(deps.DEFAULT_COOLDOWN_DAYS, 0)
        self.write(
            "pyproject.toml",
            '[project]\nname = "wield"\nversion = "0.1.0"\ndependencies = ["httpx>=0.27"]\n',
        )
        self.write(
            "uv.lock",
            (
                'version = 1\n\n[[package]]\nname = "httpx"\nversion = "0.27.0"\n'
                'source = { registry = "https://pypi.org/simple" }\n'
            ),
        )
        client = FakeHttpClient(
            responses={
                "https://pypi.org/pypi/httpx/json": {
                    "releases": {
                        "0.27.0": [{"upload_time_iso_8601": "2026-10-01T00:00:00Z"}],
                        "0.28.0": [{"upload_time_iso_8601": "2026-12-06T11:00:00Z"}],
                    }
                },
                "https://api.github.com/repos/actions/checkout/git/ref/tags/v7.0.1": {
                    "object": {"type": "commit", "sha": VALID_SHA}
                },
                "https://api.github.com/repos/actions/checkout/releases/latest": {
                    "tag_name": "v7.0.2",
                    "published_at": "2026-12-06T11:00:00Z",
                },
            },
            post_responses={
                deps.OSV_BATCH_URL: {"results": [{}]},
            },
        )
        out_path = self.root / "artifacts" / "audit" / "deps.json"
        rc, report = deps.run_audit(self.root, client=client, now_utc=NOW, output_path=out_path)
        self.assertEqual(rc, 0)
        self.assertEqual(report["cooldownDays"], 0)
        self.assertEqual(report["directDependencies"][0]["cooldownStatus"], "upgrade-eligible")
        self.assertEqual(report["directDependencies"][0]["latestEligible"], "0.28.0")
        self.assertEqual(report["githubActions"][0]["cooldownStatus"], "upgrade-eligible")
        self.assertTrue(any("httpx" in w and "0.28.0" in w for w in report["warnings"]))
        self.assertTrue(any("actions/checkout" in w and "v7.0.2" in w for w in report["warnings"]))

        rc_opt, report_opt = deps.run_audit(
            self.root,
            client=client,
            now_utc=NOW,
            output_path=out_path,
            cooldown_days=2,
        )
        self.assertEqual(rc_opt, 0)
        self.assertEqual(report_opt["cooldownDays"], 2)
        self.assertEqual(report_opt["directDependencies"][0]["cooldownStatus"], "cooling-down")
        self.assertEqual(report_opt["githubActions"][0]["cooldownStatus"], "cooling-down")

    def test_network_error_records_not_run_and_exits_two(self) -> None:
        client = FakeHttpClient(
            responses={
                "https://api.github.com/repos/actions/checkout/git/ref/tags/v7.0.1": deps.NetworkError("offline"),
            }
        )
        out_path = self.root / "artifacts" / "audit" / "deps.json"
        rc, report = deps.run_audit(self.root, client=client, now_utc=NOW, output_path=out_path)
        self.assertEqual(rc, 2)
        self.assertEqual(report["status"], "not-run")

    def test_live_repo_passes_offline_deps_audit(self) -> None:
        if os.environ.get("WIELD_CHECK_SKIP_LIVE_SELF") == "1":
            self.skipTest("already verified by scripts/check.py deps-offline step")
        rc, report = deps.run_audit(REPO_ROOT, offline=True, now_utc=NOW)
        self.assertEqual(rc, 0, f"unexpected errors: {report['errors']}")
        self.assertEqual(report["errors"], [])

    def test_parallel_online_audit_preserves_deterministic_order(self) -> None:
        self.write(
            "pyproject.toml",
            '[project]\nname = "wield"\nversion = "0.1.0"\ndependencies = ["uvicorn>=0.32", "httpx>=0.27"]\n',
        )
        self.write(
            "uv.lock",
            "\n".join(
                [
                    "version = 1",
                    "",
                    "[[package]]",
                    'name = "httpx"',
                    'version = "0.27.0"',
                    'source = { registry = "https://pypi.org/simple" }',
                    "",
                    "[[package]]",
                    'name = "uvicorn"',
                    'version = "0.32.0"',
                    'source = { registry = "https://pypi.org/simple" }',
                    "",
                ]
            ),
        )
        client = FakeHttpClient(
            responses={
                "https://pypi.org/pypi/httpx/json": {
                    "releases": {"0.27.0": [{"upload_time_iso_8601": "2026-10-01T00:00:00Z"}]}
                },
                "https://pypi.org/pypi/uvicorn/json": {
                    "releases": {"0.32.0": [{"upload_time_iso_8601": "2026-10-01T00:00:00Z"}]}
                },
                "https://api.github.com/repos/actions/checkout/git/ref/tags/v7.0.1": {
                    "object": {"type": "commit", "sha": VALID_SHA}
                },
                "https://api.github.com/repos/actions/checkout/releases/latest": {
                    "tag_name": "v7.0.1",
                    "published_at": "2026-11-01T00:00:00Z",
                },
            },
            post_responses={deps.OSV_BATCH_URL: {"results": [{}, {}]}},
        )
        out_path = self.root / "artifacts" / "audit" / "deps.json"
        rc, report = deps.run_audit(self.root, client=client, now_utc=NOW, output_path=out_path)
        self.assertEqual(rc, 0, f"unexpected errors: {report['errors']}")
        dep_names = [d["name"] for d in report["directDependencies"]]
        self.assertEqual(dep_names, ["httpx", "uvicorn"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
