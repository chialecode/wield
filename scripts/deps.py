"""Zero-dependency dependency inventory, OSV, and GitHub Action SHA audit for Wield.

Run from any directory:
    python -B scripts/deps.py --offline
    python -B scripts/deps.py
    python -B scripts/deps.py --audit

Uses Python 3.12 standard library only (including `tomllib`).
When `uv.lock` is not present yet (M1 framework stage), gracefully skips lockfile
scanning while still strictly enforcing `deps-exceptions.json` validity and GitHub
Actions 40-char SHA + `.github/actions-policy.json` allowlist checks.
In online mode (`--audit` / default), atomically writes `artifacts/audit/deps.json`;
on network failure, records `status="not-run"` and exits 2 (never fakes a pass).
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
import fnmatch
import glob
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request

sys.dont_write_bytecode = True

PYPI_JSON_BASE = "https://pypi.org/pypi"
OSV_BATCH_URL = "https://api.osv.dev/v1/querybatch"
OSV_VULN_URL = "https://api.osv.dev/v1/vulns"
GITHUB_API_BASE = "https://api.github.com"

DEFAULT_COOLDOWN_DAYS = 0
OSV_BATCH_SIZE = 500
HTTP_TIMEOUT_SECONDS = 20
MAX_AUDIT_WORKERS = 8
USER_AGENT = "wield-deps-audit/1"

SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")
PEP440_STABLE_RE = re.compile(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.(\d+))?$")
PEP508_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
NORMALIZE_NAME_RE = re.compile(r"[-_.]+")
ACTION_USES_RE = re.compile(
    r"^\s*(?:-\s*)?uses:\s*([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)@([^\s#]+)(?:\s*#\s*(\S+))?"
)


class NetworkError(RuntimeError):
    """Raised when an upstream API cannot be reached or is rate-limited."""


class HttpStatusError(RuntimeError):
    """Raised on deterministic non-transient HTTP 4xx responses."""

    def __init__(self, code: int, url: str, body: str = "") -> None:
        super().__init__(f"HTTP {code} for {url}")
        self.code = code
        self.url = url
        self.body = body


@dataclass(frozen=True, order=True)
class SemVer:
    major: int
    minor: int
    patch: int
    prerelease: str | None = None

    @property
    def is_stable(self) -> bool:
        return self.prerelease is None


@dataclass(frozen=True)
class DirectDependency:
    name: str
    normalized: str
    section: str
    manifest: str
    spec: str


@dataclass(frozen=True)
class LockedPackage:
    name: str
    normalized: str
    version: str
    source_type: str
    source_value: str


@dataclass(frozen=True)
class ActionRef:
    workflow: str
    line: int
    action: str
    repo: str
    pinned_ref: str
    comment_tag: str | None


def normalize_package_name(name: str) -> str:
    return NORMALIZE_NAME_RE.sub("-", name.strip()).lower()


def parse_semver(raw: str) -> SemVer | None:
    match = SEMVER_RE.match(raw.strip())
    if not match:
        return None
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3) or 0)
    prerelease = match.group(4)
    return SemVer(major=major, minor=minor, patch=patch, prerelease=prerelease)


def parse_pep440_stable(raw: str) -> tuple[int, ...] | None:
    match = PEP440_STABLE_RE.fullmatch(raw.strip())
    if not match:
        return None
    parts = [int(group) for group in match.groups() if group is not None]
    while len(parts) < 4:
        parts.append(0)
    return tuple(parts)


def compare_versions(left: str, right: str) -> int:
    """Compare two stable release version strings numerically; returns -1, 0, or 1."""
    pl = parse_pep440_stable(left)
    pr = parse_pep440_stable(right)
    if pl is not None and pr is not None:
        return -1 if pl < pr else (1 if pl > pr else 0)
    sv_l = parse_semver(left)
    sv_r = parse_semver(right)
    if sv_l is not None and sv_r is not None:
        key_l = (sv_l.major, sv_l.minor, sv_l.patch)
        key_r = (sv_r.major, sv_r.minor, sv_r.patch)
        return -1 if key_l < key_r else (1 if key_l > key_r else 0)
    return -1 if left < right else (1 if left > right else 0)


def parse_iso_utc(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_pyproject_dependencies(root: Path) -> tuple[list[DirectDependency], set[str], list[str]]:
    """Collect direct dependencies and local workspace package names from pyproject.toml files."""
    root_pyproject = root / "pyproject.toml"
    if not root_pyproject.is_file():
        return [], set(), []

    errors: list[str] = []
    manifests: list[Path] = [root_pyproject]
    seen_manifests: set[Path] = {root_pyproject.resolve()}

    try:
        root_data = tomllib.loads(root_pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return [], set(), [f"invalid pyproject.toml: {exc}"]

    workspace = root_data.get("tool", {}).get("uv", {}).get("workspace", {})
    raw_members = workspace.get("members", []) if isinstance(workspace, dict) else []
    if isinstance(raw_members, list):
        for pattern in raw_members:
            if not isinstance(pattern, str) or not pattern.strip():
                continue
            for matched in sorted(glob.glob(str(root / pattern))):
                candidate = Path(matched) / "pyproject.toml"
                if candidate.is_file() and candidate.resolve() not in seen_manifests:
                    seen_manifests.add(candidate.resolve())
                    manifests.append(candidate)

    deps: list[DirectDependency] = []
    local_packages: set[str] = set()

    for manifest in manifests:
        rel = manifest.relative_to(root).as_posix()
        try:
            data = root_data if manifest == root_pyproject else tomllib.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            errors.append(f"invalid {rel}: {exc}")
            continue

        project = data.get("project", {})
        if isinstance(project, dict):
            proj_name = project.get("name")
            if isinstance(proj_name, str) and proj_name.strip():
                local_packages.add(normalize_package_name(proj_name))

            raw_deps = project.get("dependencies", [])
            if isinstance(raw_deps, list):
                for spec in raw_deps:
                    if isinstance(spec, str):
                        m = PEP508_NAME_RE.match(spec)
                        if m:
                            pkg = m.group(1)
                            deps.append(DirectDependency(pkg, normalize_package_name(pkg), "dependencies", rel, spec))

            opt_deps = project.get("optional-dependencies", {})
            if isinstance(opt_deps, dict):
                for group_name, group_list in sorted(opt_deps.items()):
                    if isinstance(group_list, list):
                        for spec in group_list:
                            if isinstance(spec, str):
                                m = PEP508_NAME_RE.match(spec)
                                if m:
                                    pkg = m.group(1)
                                    deps.append(
                                        DirectDependency(
                                            pkg,
                                            normalize_package_name(pkg),
                                            f"optional:{group_name}",
                                            rel,
                                            spec,
                                        )
                                    )

        dep_groups = data.get("dependency-groups", {})
        if isinstance(dep_groups, dict):
            for group_name, group_list in sorted(dep_groups.items()):
                if isinstance(group_list, list):
                    for spec in group_list:
                        if isinstance(spec, str):
                            m = PEP508_NAME_RE.match(spec)
                            if m:
                                pkg = m.group(1)
                                deps.append(
                                    DirectDependency(
                                        pkg,
                                        normalize_package_name(pkg),
                                        f"group:{group_name}",
                                        rel,
                                        spec,
                                    )
                                )

    external_deps = [d for d in deps if d.normalized not in local_packages]
    return external_deps, local_packages, errors


def parse_uv_lock(lock_path: Path) -> tuple[dict[str, LockedPackage], list[str]]:
    """Parse [[package]] entries from a uv.lock TOML file."""
    try:
        data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return {}, [f"invalid uv.lock: {exc}"]

    raw_packages = data.get("package", [])
    if not isinstance(raw_packages, list):
        return {}, ["uv.lock: expected [[package]] list"]

    locked: dict[str, LockedPackage] = {}
    for entry in raw_packages:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name", "")).strip()
        version = str(entry.get("version", "")).strip()
        if not name or not version:
            continue
        source = entry.get("source", {})
        source_type = "unknown"
        source_value = ""
        if isinstance(source, dict):
            for key in ("registry", "editable", "virtual", "directory", "path", "git", "url"):
                if key in source:
                    source_type = key
                    source_value = str(source[key])
                    break
        norm = normalize_package_name(name)
        locked[norm] = LockedPackage(
            name=name,
            normalized=norm,
            version=version,
            source_type=source_type,
            source_value=source_value,
        )
    return locked, []


def parse_workflow_actions(workflow_path: Path, rel_workflow: str) -> list[ActionRef]:
    """Extract GitHub Action `uses:` references from a workflow YAML file."""
    refs: list[ActionRef] = []
    for line_no, line in enumerate(workflow_path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        match = ACTION_USES_RE.match(line)
        if not match:
            continue
        action_full = match.group(1).strip()
        pinned_ref = match.group(2).strip()
        comment_tag = match.group(3).strip() if match.group(3) else None
        if action_full.startswith("./") or action_full.startswith("docker://"):
            continue
        parts = action_full.split("/")
        repo = "/".join(parts[:2])
        refs.append(
            ActionRef(
                workflow=rel_workflow,
                line=line_no,
                action=action_full,
                repo=repo,
                pinned_ref=pinned_ref,
                comment_tag=comment_tag,
            )
        )
    return refs


def load_actions_policy(policy_path: Path) -> tuple[list[str] | None, bool]:
    if not policy_path.is_file():
        return None, True
    data = json.loads(policy_path.read_text(encoding="utf-8"))
    selected = data.get("selectedActions", {})
    patterns = selected.get("patterns_allowed")
    permissions = data.get("permissions", {})
    sha_required = bool(permissions.get("sha_pinning_required", True))
    return (list(patterns) if isinstance(patterns, list) else None), sha_required


def load_and_validate_exceptions(path: Path, today: date) -> tuple[list[dict[str, str]], list[str]]:
    """Validate scripts/deps-exceptions.json entries and reject expired reviewBy dates."""
    errors: list[str] = []
    valid: list[dict[str, str]] = []
    if not path.is_file():
        return [], [f"missing exceptions file: {path.name}"]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], [f"invalid exceptions JSON ({path.name}): {exc}"]

    if not isinstance(raw, dict) or not isinstance(raw.get("exceptions"), list):
        return [], [f"{path.name}: top-level JSON must be an object with an 'exceptions' list"]

    for idx, entry in enumerate(raw["exceptions"]):
        prefix = f"{path.name}[{idx}]"
        if not isinstance(entry, dict):
            errors.append(f"{prefix}: exception entry must be an object")
            continue
        missing = [
            field
            for field in ("id", "package", "reason", "reviewBy")
            if not isinstance(entry.get(field), str) or not entry[field].strip()
        ]
        if missing:
            errors.append(f"{prefix}: missing required non-empty field(s): {', '.join(missing)}")
            continue

        review_raw = entry["reviewBy"].strip()
        if len(review_raw) != 10:
            errors.append(f"{prefix}: reviewBy must use ISO YYYY-MM-DD format (got {review_raw!r})")
            continue
        try:
            review_date = date.fromisoformat(review_raw)
        except ValueError:
            errors.append(f"{prefix}: invalid ISO reviewBy date: {review_raw!r}")
            continue

        if review_date < today:
            errors.append(
                f"{prefix}: exception {entry['id']} for {entry['package']} expired on "
                f"{review_raw} (today {today.isoformat()})"
            )
            continue

        valid.append(
            {
                "id": entry["id"].strip(),
                "package": normalize_package_name(entry["package"]),
                "reason": entry["reason"].strip(),
                "reviewBy": review_raw,
            }
        )

    return valid, errors


def atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.wield-tmp")
    encoded = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, path)


def _probe_gh_auth_token() -> str | None:
    gh = shutil.which("gh")
    if not gh:
        return None
    try:
        proc = subprocess.run(
            [gh, "auth", "token"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    token = proc.stdout.strip()
    return token or None


class UrllibHttpClient:
    """Minimal Python stdlib JSON HTTP client with GitHub rate-limit awareness."""

    def __init__(self, timeout: int = HTTP_TIMEOUT_SECONDS) -> None:
        self.timeout = timeout
        self._lock = threading.Lock()
        self._gh_token_checked = False
        self._gh_token: str | None = (
            os.environ.get("GITHUB_TOKEN", "").strip() or os.environ.get("GH_TOKEN", "").strip() or None
        )

    def _github_headers(self, extra: dict[str, str] | None = None, *, token: str | None = None) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
        }
        if extra:
            headers.update(extra)
        effective_token = token if token is not None else self._gh_token
        if effective_token:
            headers["Authorization"] = f"Bearer {effective_token}"
        return headers

    def _request_json(
        self,
        url: str,
        *,
        method: str = "GET",
        payload: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> object:
        req_headers = {"User-Agent": USER_AGENT}
        if headers:
            req_headers.update(headers)
        data_bytes: bytes | None = None
        if payload is not None:
            data_bytes = json.dumps(payload).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")

        req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method)
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw)
            except urllib.error.HTTPError as exc:
                body = ""
                try:
                    body = exc.read().decode("utf-8", errors="replace")[:500]
                except OSError:
                    pass
                remaining = exc.headers.get("X-RateLimit-Remaining", "") if exc.headers else ""
                is_rate_limit = exc.code == 429 or (
                    exc.code == 403 and (remaining == "0" or "rate limit" in body.lower())
                )
                if is_rate_limit:
                    raise NetworkError(f"rate-limited (HTTP {exc.code}) for {url}") from exc
                if exc.code >= 500:
                    if attempt < max_attempts:
                        time.sleep(0.5 * attempt)
                        continue
                    raise NetworkError(f"upstream server error (HTTP {exc.code}) for {url}") from exc
                raise HttpStatusError(exc.code, url, body) from exc
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                if attempt < max_attempts:
                    time.sleep(0.5 * attempt)
                    continue
                raise NetworkError(f"network error fetching {url}: {exc}") from exc
        raise NetworkError(f"exhausted retries fetching {url}")

    def get_json(self, url: str, headers: dict[str, str] | None = None) -> object:
        if not url.startswith(GITHUB_API_BASE):
            return self._request_json(url, method="GET", headers=headers)
        try:
            return self._request_json(url, method="GET", headers=self._github_headers(headers))
        except NetworkError as first_err:
            if "rate-limited" in str(first_err):
                with self._lock:
                    if not self._gh_token and not self._gh_token_checked:
                        self._gh_token_checked = True
                        token = _probe_gh_auth_token()
                        if token:
                            self._gh_token = token
                    token_to_use = self._gh_token
                if token_to_use:
                    return self._request_json(
                        url, method="GET", headers=self._github_headers(headers, token=token_to_use)
                    )
            raise

    def post_json(
        self,
        url: str,
        payload: dict[str, object],
        headers: dict[str, str] | None = None,
    ) -> object:
        return self._request_json(url, method="POST", payload=payload, headers=headers)


def audit_direct_dependencies(
    root: Path,
    locked: dict[str, LockedPackage],
    client: object,
    now_utc: datetime,
    cooldown_days: int,
) -> tuple[list[dict[str, object]], list[str], list[str]]:
    direct_deps, _local_pkgs, parse_errors = parse_pyproject_dependencies(root)
    errors = list(parse_errors)
    warnings: list[str] = []
    results: list[dict[str, object]] = []
    pypi_cache: dict[str, dict[str, object]] = {}
    pypi_errors: dict[str, str] = {}

    ordered_deps = sorted(direct_deps, key=lambda d: (d.manifest, d.section, d.normalized))
    unique_registry_deps: dict[str, str] = {}
    for dep in ordered_deps:
        locked_pkg = locked.get(dep.normalized)
        if locked_pkg is not None and locked_pkg.source_type == "registry":
            unique_registry_deps.setdefault(dep.normalized, dep.name)

    def _fetch_pypi(norm_name: str, display_name: str) -> tuple[str, dict[str, object] | None, str | None]:
        url = f"{PYPI_JSON_BASE}/{urllib.parse.quote(norm_name, safe='')}/json"
        try:
            data = client.get_json(url)
        except HttpStatusError as exc:
            return norm_name, None, f"PyPI lookup failed for {display_name}: {exc}"
        if not isinstance(data, dict):
            return norm_name, None, f"unexpected PyPI payload for {display_name}"
        return norm_name, data, None

    if len(unique_registry_deps) > 1:
        with ThreadPoolExecutor(max_workers=min(MAX_AUDIT_WORKERS, len(unique_registry_deps))) as pool:
            futures = [
                pool.submit(_fetch_pypi, norm_name, display_name)
                for norm_name, display_name in unique_registry_deps.items()
            ]
            for fut in futures:
                norm_name, data, err = fut.result()
                if err is not None:
                    pypi_errors[norm_name] = err
                elif data is not None:
                    pypi_cache[norm_name] = data
    elif len(unique_registry_deps) == 1:
        norm_name, display_name = next(iter(unique_registry_deps.items()))
        _, data, err = _fetch_pypi(norm_name, display_name)
        if err is not None:
            pypi_errors[norm_name] = err
        elif data is not None:
            pypi_cache[norm_name] = data

    for dep in ordered_deps:
        locked_pkg = locked.get(dep.normalized)
        if locked_pkg is None:
            errors.append(f"direct dependency {dep.name} ({dep.manifest}) not found in uv.lock")
            continue
        if locked_pkg.source_type != "registry":
            continue

        if dep.normalized in pypi_errors:
            errors.append(pypi_errors[dep.normalized])
            continue

        pkg_data = pypi_cache[dep.normalized]
        releases = pkg_data.get("releases")
        if not isinstance(releases, dict):
            errors.append(f"no release metadata returned by PyPI for {dep.name}")
            continue

        stable_releases: list[tuple[tuple[int, ...], str, datetime]] = []
        for ver_str, files in releases.items():
            ver_key = parse_pep440_stable(ver_str)
            if ver_key is None or not isinstance(files, list) or not files:
                continue
            valid_times: list[datetime] = []
            for file_info in files:
                if not isinstance(file_info, dict) or file_info.get("yanked"):
                    continue
                raw_ts = str(file_info.get("upload_time_iso_8601") or "").strip()
                if raw_ts:
                    try:
                        valid_times.append(parse_iso_utc(raw_ts))
                    except ValueError:
                        pass
            if valid_times:
                stable_releases.append((ver_key, ver_str, min(valid_times)))

        if not stable_releases:
            errors.append(f"no stable release timestamps returned by PyPI for {dep.name}")
            continue

        stable_releases.sort(key=lambda item: item[0])
        _, latest_ver, latest_dt = stable_releases[-1]
        locked_dt = next((dt for _k, ver, dt in stable_releases if ver == locked_pkg.version), None)
        if cooldown_days <= 0:
            eligible = list(stable_releases)
        else:
            cutoff = now_utc - timedelta(days=cooldown_days)
            eligible = [item for item in stable_releases if item[2] <= cutoff]
        latest_eligible_ver = eligible[-1][1] if eligible else None
        latest_eligible_dt = eligible[-1][2] if eligible else None

        age_days = round((now_utc - latest_dt).total_seconds() / 86400.0, 2)
        if compare_versions(locked_pkg.version, latest_ver) >= 0:
            cooldown_status = "up-to-date"
        elif latest_eligible_ver is not None and compare_versions(latest_eligible_ver, locked_pkg.version) > 0:
            cooldown_status = "upgrade-eligible"
            elig_age = (
                max(0.0, round((now_utc - latest_eligible_dt).total_seconds() / 86400.0, 1))
                if latest_eligible_dt
                else 0.0
            )
            if cooldown_days <= 0:
                warnings.append(
                    f"{dep.name}: locked {locked_pkg.version}, upgrade available {latest_eligible_ver} "
                    f"({elig_age:.1f}d old; latest stable {latest_ver})"
                )
            else:
                warnings.append(
                    f"{dep.name}: locked {locked_pkg.version}, eligible upgrade {latest_eligible_ver} "
                    f"({elig_age:.1f}d >= {cooldown_days}d cooldown; latest stable {latest_ver})"
                )
        else:
            cooldown_status = "cooling-down"

        results.append(
            {
                "name": dep.name,
                "section": dep.section,
                "manifest": dep.manifest,
                "spec": dep.spec,
                "lockedVersion": locked_pkg.version,
                "lockedVersionPublishedUtc": format_iso_utc(locked_dt) if locked_dt else None,
                "latestStable": latest_ver,
                "latestStablePublishedUtc": format_iso_utc(latest_dt),
                "latestStableAgeDays": age_days,
                "latestEligible": latest_eligible_ver,
                "cooldownStatus": cooldown_status,
            }
        )

    return results, errors, warnings


def audit_osv(
    root: Path,
    locked: dict[str, LockedPackage],
    client: object,
    today: date,
) -> tuple[dict[str, object], list[str]]:
    errors: list[str] = []
    exceptions_path = root / "scripts" / "deps-exceptions.json"
    valid_exceptions, exc_errors = load_and_validate_exceptions(exceptions_path, today)
    errors.extend(exc_errors)

    registry_pkgs = sorted(
        (pkg for pkg in locked.values() if pkg.source_type == "registry" and pkg.version),
        key=lambda p: p.normalized,
    )

    findings: list[dict[str, object]] = []
    vuln_detail_cache: dict[str, dict[str, object]] = {}

    for start in range(0, len(registry_pkgs), OSV_BATCH_SIZE):
        batch = registry_pkgs[start : start + OSV_BATCH_SIZE]
        payload = {
            "queries": [{"package": {"name": pkg.name, "ecosystem": "PyPI"}, "version": pkg.version} for pkg in batch]
        }
        resp = client.post_json(OSV_BATCH_URL, payload)
        if not isinstance(resp, dict) or not isinstance(resp.get("results"), list):
            errors.append("unexpected OSV querybatch response format")
            break
        batch_results = resp["results"]
        if len(batch_results) != len(batch):
            errors.append(f"OSV querybatch result count mismatch: sent {len(batch)}, received {len(batch_results)}")
            break

        for pkg, result in zip(batch, batch_results, strict=True):
            vulns = result.get("vulns") if isinstance(result, dict) else None
            if not isinstance(vulns, list):
                continue
            for vuln in vulns:
                if not isinstance(vuln, dict) or not vuln.get("id"):
                    continue
                vuln_id = str(vuln["id"]).strip()
                aliases: list[str] = list(vuln.get("aliases", [])) if isinstance(vuln.get("aliases"), list) else []
                summary = str(vuln.get("summary", "")).strip()

                if not aliases and not summary:
                    if vuln_id not in vuln_detail_cache:
                        detail_url = f"{OSV_VULN_URL}/{urllib.parse.quote(vuln_id, safe='')}"
                        try:
                            detail = client.get_json(detail_url)
                            vuln_detail_cache[vuln_id] = detail if isinstance(detail, dict) else {}
                        except HttpStatusError:
                            vuln_detail_cache[vuln_id] = {}
                    detail_data = vuln_detail_cache[vuln_id]
                    raw_aliases = detail_data.get("aliases")
                    if isinstance(raw_aliases, list):
                        aliases = [str(a).strip() for a in raw_aliases if str(a).strip()]
                    if isinstance(detail_data.get("summary"), str):
                        summary = detail_data["summary"].strip()

                candidate_ids = {vuln_id, *aliases}
                matched_exc = next(
                    (
                        exc
                        for exc in valid_exceptions
                        if exc["package"] == pkg.normalized and exc["id"] in candidate_ids
                    ),
                    None,
                )
                is_excepted = matched_exc is not None
                findings.append(
                    {
                        "package": pkg.name,
                        "version": pkg.version,
                        "id": vuln_id,
                        "aliases": aliases,
                        "summary": summary,
                        "excepted": is_excepted,
                        "exception": matched_exc,
                    }
                )
                if not is_excepted:
                    errors.append(
                        f"unexcepted OSV vulnerability {vuln_id} in {pkg.name}@{pkg.version}"
                        + (f": {summary}" if summary else "")
                    )

    unexcepted_count = sum(1 for f in findings if not f["excepted"])
    excepted_count = sum(1 for f in findings if f["excepted"])
    osv_summary: dict[str, object] = {
        "queriedPackageCount": len(registry_pkgs),
        "vulnerabilityCount": len(findings),
        "unexceptedCount": unexcepted_count,
        "exceptedCount": excepted_count,
        "exceptionsFileValid": len(exc_errors) == 0,
        "exceptionErrors": exc_errors,
        "findings": findings,
    }
    return osv_summary, errors


def _resolve_github_tag_commit(client: object, repo: str, tag: str) -> str:
    url = f"{GITHUB_API_BASE}/repos/{repo}/git/ref/tags/{urllib.parse.quote(tag, safe='')}"
    data = client.get_json(url)
    if not isinstance(data, dict) or not isinstance(data.get("object"), dict):
        raise HttpStatusError(422, url, "missing object in git ref response")
    obj = data["object"]
    depth = 0
    while obj.get("type") == "tag" and depth < 5:
        depth += 1
        tag_url = str(obj.get("url", "")).strip()
        if not tag_url:
            break
        tag_data = client.get_json(tag_url)
        if not isinstance(tag_data, dict) or not isinstance(tag_data.get("object"), dict):
            break
        obj = tag_data["object"]
    if obj.get("type") != "commit" or not isinstance(obj.get("sha"), str):
        raise HttpStatusError(422, url, f"tag {tag} did not resolve to a commit")
    return obj["sha"].strip().lower()


def audit_github_actions(
    root: Path,
    client: object | None,
    now_utc: datetime,
    cooldown_days: int,
    *,
    offline: bool = False,
) -> tuple[list[dict[str, object]], list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    results: list[dict[str, object]] = []

    workflows_dir = root / ".github" / "workflows"
    ci_path = workflows_dir / "ci.yml"
    if not ci_path.is_file():
        return results, ["missing .github/workflows/ci.yml"], warnings

    allowed_patterns, sha_required = load_actions_policy(root / ".github" / "actions-policy.json")
    workflow_files = sorted(p for p in workflows_dir.iterdir() if p.is_file() and p.suffix.lower() in (".yml", ".yaml"))
    action_refs: list[ActionRef] = []
    for wf_path in workflow_files:
        rel_wf = wf_path.relative_to(root).as_posix()
        wf_refs = parse_workflow_actions(wf_path, rel_wf)
        if not wf_refs:
            errors.append(f"{rel_wf}: no GitHub Actions references found")
            continue
        action_refs.extend(wf_refs)

    if not action_refs:
        return results, errors, warnings

    latest_release_cache: dict[str, dict[str, object] | None] = {}
    tag_commit_cache: dict[tuple[str, str], str] = {}
    tag_error_cache: dict[tuple[str, str], HttpStatusError] = {}
    warned_upgrades: set[tuple[str, str | None]] = set()

    if not offline and client is not None:
        unique_tags = list(dict.fromkeys((ref.repo, ref.comment_tag) for ref in action_refs if ref.comment_tag))
        unique_repos = list(dict.fromkeys(ref.repo for ref in action_refs))
        total_gh_tasks = len(unique_tags) + len(unique_repos)

        def _fetch_tag(repo: str, tag: str) -> tuple[str | None, HttpStatusError | None]:
            try:
                return _resolve_github_tag_commit(client, repo, tag), None
            except HttpStatusError as exc:
                return None, exc

        def _fetch_latest_release(repo: str) -> dict[str, object] | None:
            rel_url = f"{GITHUB_API_BASE}/repos/{repo}/releases/latest"
            try:
                rel_data = client.get_json(rel_url)
                return rel_data if isinstance(rel_data, dict) else None
            except HttpStatusError:
                return None

        if total_gh_tasks > 1:
            with ThreadPoolExecutor(max_workers=min(MAX_AUDIT_WORKERS, total_gh_tasks)) as pool:
                tag_futs = {key: pool.submit(_fetch_tag, key[0], key[1]) for key in unique_tags}
                rel_futs = {repo: pool.submit(_fetch_latest_release, repo) for repo in unique_repos}
                for key, fut in tag_futs.items():
                    sha, err = fut.result()
                    if err is not None:
                        tag_error_cache[key] = err
                    elif sha is not None:
                        tag_commit_cache[key] = sha
                for repo, fut in rel_futs.items():
                    latest_release_cache[repo] = fut.result()
        else:
            for key in unique_tags:
                sha, err = _fetch_tag(key[0], key[1])
                if err is not None:
                    tag_error_cache[key] = err
                elif sha is not None:
                    tag_commit_cache[key] = sha
            for repo in unique_repos:
                latest_release_cache[repo] = _fetch_latest_release(repo)

    for ref in action_refs:
        is_sha40 = bool(SHA40_RE.fullmatch(ref.pinned_ref))
        policy_allowed = True
        if allowed_patterns is not None:
            full_ref = f"{ref.action}@{ref.pinned_ref}"
            policy_allowed = any(fnmatch.fnmatch(full_ref, pat) for pat in allowed_patterns)

        if sha_required and not is_sha40:
            errors.append(
                f"{ref.workflow}:{ref.line}: action {ref.action}@{ref.pinned_ref} must be pinned to a 40-char SHA"
            )
        if not policy_allowed:
            errors.append(
                f"{ref.workflow}:{ref.line}: action {ref.action} is not permitted by .github/actions-policy.json"
            )
        if not ref.comment_tag:
            errors.append(
                f"{ref.workflow}:{ref.line}: pinned action {ref.action}@{ref.pinned_ref} missing version tag comment"
            )

        resolved_sha: str | None = None
        sha_match: bool | None = None
        latest_tag: str | None = None
        latest_pub_str: str | None = None
        action_cooldown = "offline" if offline else "unknown"

        if not offline and client is not None:
            if ref.comment_tag:
                cache_key = (ref.repo, ref.comment_tag)
                if cache_key in tag_error_cache:
                    sha_match = False
                    errors.append(
                        f"{ref.workflow}:{ref.line}: cannot resolve tag {ref.comment_tag} for {ref.repo}: "
                        f"{tag_error_cache[cache_key]}"
                    )
                else:
                    resolved_sha = tag_commit_cache[cache_key]
                    sha_match = is_sha40 and (resolved_sha == ref.pinned_ref.lower())
                    if not sha_match:
                        errors.append(
                            f"{ref.workflow}:{ref.line}: {ref.action} pinned SHA {ref.pinned_ref} "
                            f"!= tag {ref.comment_tag} commit {resolved_sha}"
                        )
            else:
                sha_match = False

            rel_info = latest_release_cache.get(ref.repo)
            if rel_info and isinstance(rel_info.get("tag_name"), str):
                latest_tag = rel_info["tag_name"].strip()
                pub_raw = str(rel_info.get("published_at") or rel_info.get("created_at") or "").strip()
                if pub_raw:
                    latest_dt = parse_iso_utc(pub_raw)
                    latest_pub_str = format_iso_utc(latest_dt)
                    if ref.comment_tag and compare_versions(ref.comment_tag, latest_tag) >= 0:
                        action_cooldown = "up-to-date"
                    elif cooldown_days <= 0 or now_utc - latest_dt >= timedelta(days=cooldown_days):
                        action_cooldown = "upgrade-eligible"
                        age_days = max(0.0, (now_utc - latest_dt).total_seconds() / 86400.0)
                        warn_key = (ref.repo, ref.comment_tag)
                        if warn_key not in warned_upgrades:
                            warned_upgrades.add(warn_key)
                            if cooldown_days <= 0:
                                warnings.append(
                                    f"GitHub Action {ref.repo}: pinned {ref.comment_tag}, new release "
                                    f"{latest_tag} ({age_days:.1f}d old)"
                                )
                            else:
                                warnings.append(
                                    f"GitHub Action {ref.repo}: pinned {ref.comment_tag}, eligible release "
                                    f"{latest_tag} ({age_days:.1f}d >= {cooldown_days}d cooldown)"
                                )
                    else:
                        action_cooldown = "cooling-down"

        results.append(
            {
                "workflow": ref.workflow,
                "line": ref.line,
                "action": ref.action,
                "pinnedSha": ref.pinned_ref,
                "isSha40": is_sha40,
                "commentTag": ref.comment_tag,
                "resolvedSha": resolved_sha,
                "shaMatch": sha_match,
                "policyAllowed": policy_allowed,
                "latestRelease": latest_tag,
                "latestReleasePublishedUtc": latest_pub_str,
                "cooldownStatus": action_cooldown,
            }
        )

    return results, errors, warnings


def run_audit(
    root: Path,
    *,
    audit_mode: bool = True,
    offline: bool = False,
    output_path: Path | None = None,
    write_artifact: bool | None = None,
    client: object | None = None,
    now_utc: datetime | None = None,
    cooldown_days: int = DEFAULT_COOLDOWN_DAYS,
) -> tuple[int, dict[str, object]]:
    root = root.resolve()
    now = (now_utc or datetime.now(UTC)).astimezone(UTC)
    http_client = None if offline else (client if client is not None else UrllibHttpClient())
    artifact_path = output_path if output_path is not None else (root / "artifacts" / "audit" / "deps.json")
    should_write = (not offline) if write_artifact is None else write_artifact

    errors: list[str] = []
    warnings: list[str] = []
    network_errors: list[str] = []

    direct_deps_info: list[dict[str, object]] = []
    osv_info: dict[str, object] = {
        "queriedPackageCount": 0,
        "vulnerabilityCount": 0,
        "unexceptedCount": 0,
        "exceptedCount": 0,
        "exceptionsFileValid": True,
        "exceptionErrors": [],
        "findings": [],
    }
    actions_info: list[dict[str, object]] = []

    exceptions_path = root / "scripts" / "deps-exceptions.json"
    _valid_exc, exc_errors = load_and_validate_exceptions(exceptions_path, now.date())
    if exc_errors:
        osv_info["exceptionsFileValid"] = False
        osv_info["exceptionErrors"] = exc_errors
        errors.extend(exc_errors)

    lock_path = root / "uv.lock"
    uv_lock_present = lock_path.is_file()
    locked: dict[str, LockedPackage] = {}
    if uv_lock_present:
        locked, lock_errors = parse_uv_lock(lock_path)
        errors.extend(lock_errors)
    else:
        warnings.append("uv.lock not present yet; skipping Python package version and OSV scan")

    if offline:
        actions_info, act_errors, act_warnings = audit_github_actions(
            root, http_client, now, cooldown_days, offline=True
        )
        errors.extend(act_errors)
        warnings.extend(act_warnings)
    else:
        with ThreadPoolExecutor(max_workers=3) as pool:
            dep_fut = (
                pool.submit(audit_direct_dependencies, root, locked, http_client, now, cooldown_days)
                if uv_lock_present
                else None
            )
            osv_fut = (
                pool.submit(audit_osv, root, locked, http_client, now.date())
                if uv_lock_present and not exc_errors
                else None
            )
            act_fut = pool.submit(audit_github_actions, root, http_client, now, cooldown_days, offline=False)

            if dep_fut is not None:
                try:
                    direct_deps_info, dep_errors, dep_warnings = dep_fut.result()
                    errors.extend(dep_errors)
                    warnings.extend(dep_warnings)
                except NetworkError as exc:
                    network_errors.append(f"pypi: {exc}")

            if osv_fut is not None:
                try:
                    osv_info, osv_errors = osv_fut.result()
                    errors.extend(osv_errors)
                except NetworkError as exc:
                    network_errors.append(f"osv: {exc}")

            try:
                actions_info, act_errors, act_warnings = act_fut.result()
                errors.extend(act_errors)
                warnings.extend(act_warnings)
            except NetworkError as exc:
                network_errors.append(f"github-actions: {exc}")

    if network_errors:
        status = "not-run"
        exit_code = 2
    elif errors:
        status = "failed"
        exit_code = 1
    else:
        status = "passed"
        exit_code = 0

    report: dict[str, object] = {
        "schemaVersion": 1,
        "status": status,
        "mode": "offline" if offline else ("audit" if audit_mode else "inventory"),
        "checkedAtUtc": format_iso_utc(now),
        "cooldownDays": cooldown_days,
        "uvLockPresent": uv_lock_present,
        "lockedPackageCount": len(locked),
        "directDependencies": direct_deps_info,
        "osv": osv_info,
        "githubActions": actions_info,
        "errors": errors,
        "warnings": warnings,
        "networkErrors": network_errors,
    }
    if should_write:
        atomic_write_json(artifact_path, report)
    return exit_code, report


def print_summary(
    report: dict[str, object],
    artifact_path: Path | None,
    root: Path | None = None,
) -> None:
    status = str(report.get("status", "unknown")).upper()
    uv_present = bool(report.get("uvLockPresent", False))
    print(f"Python uv.lock: present={uv_present} locked={report.get('lockedPackageCount', 0)}")

    direct = report.get("directDependencies", [])
    if isinstance(direct, list) and direct:
        print(f"Direct PyPI dependencies ({len(direct)}):")
        for item in direct:
            if not isinstance(item, dict):
                continue
            print(
                f"  - {item['name']}: locked={item['lockedVersion']} "
                f"latest={item['latestStable']} ({item['cooldownStatus']})"
            )

    osv = report.get("osv", {})
    if isinstance(osv, dict) and uv_present:
        print(
            f"OSV PyPI audit: queried={osv.get('queriedPackageCount', 0)} "
            f"vulns={osv.get('vulnerabilityCount', 0)} "
            f"unexcepted={osv.get('unexceptedCount', 0)} "
            f"excepted={osv.get('exceptedCount', 0)}"
        )

    actions = report.get("githubActions", [])
    if isinstance(actions, list) and actions:
        print(f"GitHub Actions ({len(actions)}):")
        for item in actions:
            if not isinstance(item, dict):
                continue
            print(
                f"  - {item['action']} ({item['commentTag']}): "
                f"sha40={item['isSha40']} shaMatch={item['shaMatch']} "
                f"policyAllowed={item['policyAllowed']} cooldown={item['cooldownStatus']}"
            )

    for warning in report.get("warnings", []):
        print(f"NOTICE: {warning}")
    for net_err in report.get("networkErrors", []):
        print(f"NOT-RUN: {net_err}", file=sys.stderr)
    for err in report.get("errors", []):
        print(f"FAIL: {err}", file=sys.stderr)

    if artifact_path is not None:
        display_path = artifact_path.as_posix()
        if root is not None:
            try:
                display_path = artifact_path.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                pass
        print(f"{status}: dependency report written to {display_path}")
    else:
        print(f"{status}: offline dependency and GitHub Action SHA check completed")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--audit",
        action="store_true",
        help="Run full dependency inventory, OSV, and GitHub Action SHA audit.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Offline check only: validate deps-exceptions.json and workflow 40-char SHA/allowlist.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root directory.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output JSON path (defaults to <root>/artifacts/audit/deps.json in online mode).",
    )
    parser.add_argument(
        "--cooldown-days",
        type=int,
        default=DEFAULT_COOLDOWN_DAYS,
        help="Minimum release age in days before flagging upgrades (default: 0, no wait).",
    )
    args = parser.parse_args(argv)

    root = args.root.resolve()
    artifact_path = (
        args.output
        if args.output is not None
        else (None if args.offline else (root / "artifacts" / "audit" / "deps.json"))
    )
    exit_code, report = run_audit(
        root,
        audit_mode=bool(args.audit),
        offline=bool(args.offline),
        output_path=artifact_path,
        write_artifact=artifact_path is not None,
        cooldown_days=args.cooldown_days,
    )
    print_summary(report, artifact_path, root=root)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
