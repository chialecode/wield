"""AC-02 MIT license compatibility and forbidden-package blacklist compliance gate.

Audits `uv.lock`, workspace `pyproject.toml` manifests, installed `importlib.metadata`
distributions, `LICENSE`, and `THIRD-PARTY-NOTICES.txt`:
1. Explicit package-name blacklist (catches PyPI metadata spoofing such as BSD-labeled `av`
   bundling GPL x264/x265, `faster-whisper`, `pymupdf`/`fitz`, `litellm`, `pyqt6`,
   full `pyside6`, `ghostscript`, `pdf2image`, `python-poppler`, `rapidocrlite`, etc.)
   across ALL lockfile sources (`registry`, `git`, `url`, external `path`/`directory`)
   and multi-version entries.
2. Strict recursive-descent SPDX expression evaluator (`()` > `WITH` > `AND` > `OR`),
   strict classifier verification (no unregistered LGPL or unknown classifiers), and
   cross-platform lockfile coverage (non-current-OS marker packages cannot silently skip
   license verification).
3. Dynamic legal-notice consistency (`LICENSE` MIT + every runtime dependency in `uv.lock`
   documented in `THIRD-PARTY-NOTICES.txt`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import importlib.metadata
from pathlib import Path
import re
import tomllib

from packaging.markers import Marker

REPO_ROOT = Path(__file__).resolve().parents[2]
NORMALIZE_NAME_RE = re.compile(r"[-_.]+")
PEP508_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")

# Hard-banned packages regardless of what PyPI metadata claims (sources-and-safety.md §2.3).
FORBIDDEN_PACKAGES: frozenset[str] = frozenset(
    {
        "av",
        "faster-whisper",
        "pymupdf",
        "fitz",
        "pymupdf4llm",
        "translators",
        "litellm",
        "pyqt6",
        "pyqt5",
        "pyside6",
        "pyside6-fluent-widgets",
        "pyqt-frameless-window",
        "pyside6-addons",
        "pyside6-webengine",
        "pywebview",
        "llama-cpp-python",
        "modelscope",
        "soundcard",
        "jieba",
        "nuitka",
        "pyinstaller",
        "ghostscript",
        "pdf2image",
        "python-poppler",
        "poppler",
        "rapidocrlite",
        "rapidocr-lite",
    }
)

# Explicitly approved yellow-list packages and their permitted license families.
YELLOW_LIST_PACKAGES: Mapping[str, frozenset[str]] = {
    "pyside6-essentials": frozenset({"LGPL-3.0"}),
    "shiboken6": frozenset({"LGPL-3.0"}),
    "pikepdf": frozenset({"MPL-2.0"}),
    "shapely": frozenset({"BSD", "LGPL-2.1"}),
    "opencv-python-headless": frozenset({"Apache-2.0", "LGPL-2.1"}),
}

GREEN_LICENSE_FAMILIES: frozenset[str] = frozenset(
    {
        "MIT",
        "Apache-2.0",
        "BSD",
        "ISC",
        "PSF-2.0",
        "Unlicense",
        "MPL-2.0",
        "Zlib",
        "0BSD",
        "CC0-1.0",
    }
)

APPROVED_SPDX_EXCEPTIONS: frozenset[str] = frozenset(
    {
        "llvm-exception",
        "openssl-exception",
        "font-exception-2.0",
    }
)

SPDX_TOKEN_TO_FAMILY: Mapping[str, str] = {
    "mit": "MIT",
    "mit-0": "MIT",
    "apache-2.0": "Apache-2.0",
    "bsd-2-clause": "BSD",
    "bsd-3-clause": "BSD",
    "bsd-3-clause-clear": "BSD",
    "bsd": "BSD",
    "0bsd": "0BSD",
    "isc": "ISC",
    "psf-2.0": "PSF-2.0",
    "python-2.0": "PSF-2.0",
    "unlicense": "Unlicense",
    "mpl-2.0": "MPL-2.0",
    "zlib": "Zlib",
    "cc0-1.0": "CC0-1.0",
    "lgpl-3.0": "LGPL-3.0",
    "lgpl-3.0-only": "LGPL-3.0",
    "lgpl-3.0-or-later": "LGPL-3.0",
    "lgpl-2.1": "LGPL-2.1",
    "lgpl-2.1-only": "LGPL-2.1",
    "lgpl-2.1-or-later": "LGPL-2.1",
    "gpl-2.0": "GPL",
    "gpl-2.0-only": "GPL",
    "gpl-2.0-or-later": "GPL",
    "gpl-3.0": "GPL",
    "gpl-3.0-only": "GPL",
    "gpl-3.0-or-later": "GPL",
    "agpl-3.0": "AGPL",
    "agpl-3.0-only": "AGPL",
    "agpl-3.0-or-later": "AGPL",
    "sspl-1.0": "SSPL",
    "commercial": "Commercial",
    "proprietary": "Commercial",
}

SPDX_LEX_RE = re.compile(r"\s*(\(|\)|[A-Za-z0-9.+-]+)")


@dataclass(frozen=True, slots=True)
class DistributionLicenseRecord:
    """Normalized distribution license metadata used for audit and fixture tests."""

    name: str
    version: str
    license_expression: str | None = None
    license_header: str | None = None
    classifiers: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LockedEntry:
    """Single `[[package]]` record parsed from `uv.lock` (preserves multi-version entries)."""

    name: str
    normalized: str
    version: str
    source_type: str
    source_value: str
    is_local: bool
    raw_entry: Mapping[str, object]


# Verified offline license records for platform-conditional locked packages that are not
# installed on every CI runner OS (e.g. `win32`-only packages audited on `ubuntu-24.04`).
# Any cross-platform package missing here or whose version drifts fails compliance immediately.
CROSS_PLATFORM_LOCKED_LICENSES: Mapping[tuple[str, str], DistributionLicenseRecord] = {
    ("colorama", "0.4.6"): DistributionLicenseRecord(
        name="colorama",
        version="0.4.6",
        classifiers=("License :: OSI Approved :: BSD License",),
    ),
    ("comtypes", "1.5.0"): DistributionLicenseRecord(
        name="comtypes",
        version="1.5.0",
        license_expression="MIT",
    ),
    ("jeepney", "0.9.0"): DistributionLicenseRecord(
        name="jeepney",
        version="0.9.0",
        license_expression="MIT",
        classifiers=("License :: OSI Approved :: MIT License",),
    ),
    ("nvidia-ml-py", "13.615.71"): DistributionLicenseRecord(
        name="nvidia-ml-py",
        version="13.615.71",
        license_header="BSD",
        classifiers=("License :: OSI Approved :: BSD License",),
    ),
    ("pywin32-ctypes", "0.2.3"): DistributionLicenseRecord(
        name="pywin32-ctypes",
        version="0.2.3",
        license_header="BSD-3-Clause",
    ),
    ("secretstorage", "3.5.0"): DistributionLicenseRecord(
        name="secretstorage",
        version="3.5.0",
        license_expression="BSD-3-Clause",
        classifiers=("License :: OSI Approved :: BSD License",),
    ),
}


def normalize_package_name(name: str) -> str:
    return NORMALIZE_NAME_RE.sub("-", name.strip()).lower()


def _classify_single_token(raw: str) -> str | None:
    cleaned = raw.strip().strip("()").strip()
    if not cleaned:
        return None
    lowered = cleaned.lower()
    if lowered in SPDX_TOKEN_TO_FAMILY:
        return SPDX_TOKEN_TO_FAMILY[lowered]

    # Order matters: check AGPL, SSPL, and LGPL before generic GPL.
    if re.search(r"\bagpl(?:v?\d+(?:\.\d+)?\+?)?\b", lowered) or "affero general public license" in lowered:
        return "AGPL"
    if re.search(r"\bsspl(?:v?\d+(?:\.\d+)?\+?)?\b", lowered) or "server side public license" in lowered:
        return "SSPL"
    if re.search(r"\blgpl(?:-?3|v3)", lowered) or "lesser general public license v3" in lowered:
        return "LGPL-3.0"
    if (
        re.search(r"\blgpl(?:-?2|v2)", lowered)
        or "lesser general public license v2" in lowered
        or re.search(r"\blgpl\b", lowered)
    ):
        return "LGPL-2.1"
    if re.search(r"\bgpl(?:v?\d+(?:\.\d+)?\+?)?\b", lowered) or "gnu general public license" in lowered:
        return "GPL"
    if "commercial" in lowered or "proprietary" in lowered:
        return "Commercial"
    if "mozilla public license 2.0" in lowered or "mpl-2.0" in lowered or "mpl 2.0" in lowered:
        return "MPL-2.0"
    if "apache" in lowered and "2" in lowered:
        return "Apache-2.0"
    if "python software foundation" in lowered or "psf-2.0" in lowered or lowered == "psf":
        return "PSF-2.0"
    if "bsd" in lowered:
        return "BSD"
    if "mit license" in lowered or re.search(r"\bmit\b", lowered):
        return "MIT"
    if re.search(r"\bisc\b", lowered):
        return "ISC"
    if "unlicense" in lowered:
        return "Unlicense"
    if "zlib" in lowered:
        return "Zlib"
    return None


def _is_family_allowed(pkg_norm: str, family: str) -> bool:
    if family in GREEN_LICENSE_FAMILIES:
        return True
    yellow_allowed = YELLOW_LIST_PACKAGES.get(pkg_norm)
    return yellow_allowed is not None and family in yellow_allowed


class _SpdxParser:
    """Recursive-descent parser and policy evaluator for SPDX expressions.

    Precedence: parentheses > `WITH` > `AND` > `OR`.
    """

    def __init__(self, pkg_norm: str, tokens: list[str]) -> None:
        self.pkg_norm = pkg_norm
        self.tokens = tokens
        self.pos = 0

    def _peek(self) -> str | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def _consume(self) -> str:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def parse(self) -> tuple[bool, str]:
        if not self.tokens:
            return False, "empty License-Expression"
        ok, detail = self._parse_or()
        if self._peek() is not None:
            return False, f"unexpected token {self._peek()!r} in License-Expression"
        return ok, detail

    def _parse_or(self) -> tuple[bool, str]:
        left_ok, left_detail = self._parse_and()
        any_ok = left_ok
        errors: list[str] = [] if left_ok else [left_detail]
        allowed_details: list[str] = [left_detail] if left_ok else []

        while (tok := self._peek()) is not None and tok.upper() == "OR":
            self._consume()
            right_ok, right_detail = self._parse_and()
            if right_ok:
                any_ok = True
                allowed_details.append(right_detail)
            else:
                errors.append(right_detail)

        if any_ok:
            return True, " OR ".join(allowed_details)
        return False, "; ".join(errors)

    def _parse_and(self) -> tuple[bool, str]:
        left_ok, left_detail = self._parse_atom()
        all_ok = left_ok
        errors: list[str] = [] if left_ok else [left_detail]
        allowed_details: list[str] = [left_detail] if left_ok else []

        while (tok := self._peek()) is not None and tok.upper() == "AND":
            self._consume()
            right_ok, right_detail = self._parse_atom()
            if right_ok:
                allowed_details.append(right_detail)
            else:
                all_ok = False
                errors.append(right_detail)

        if all_ok:
            return True, " AND ".join(allowed_details)
        return False, "; ".join(errors)

    def _parse_atom(self) -> tuple[bool, str]:
        tok = self._peek()
        if tok is None:
            return False, "unexpected end of License-Expression"
        if tok == "(":
            self._consume()
            ok, detail = self._parse_or()
            if self._peek() != ")":
                return False, "unclosed '(' in License-Expression"
            self._consume()
            return ok, detail
        if tok == ")" or tok.upper() in {"AND", "OR", "WITH"}:
            return False, f"unexpected operator/delimiter {tok!r} in License-Expression"

        license_id = self._consume()
        exception_id: str | None = None
        if (next_tok := self._peek()) is not None and next_tok.upper() == "WITH":
            self._consume()
            exc_tok = self._peek()
            if exc_tok is None or exc_tok in {"(", ")"} or exc_tok.upper() in {"AND", "OR", "WITH"}:
                return False, f"missing exception identifier after WITH for {license_id!r}"
            exception_id = self._consume()

        family = _classify_single_token(license_id)
        if family is None:
            return False, f"unrecognized SPDX license token {license_id!r}"
        if not _is_family_allowed(self.pkg_norm, family):
            return False, f"disallowed license {family} ({license_id!r})"
        if exception_id is not None and exception_id.lower() not in APPROVED_SPDX_EXCEPTIONS:
            return False, f"unapproved SPDX exception {exception_id!r} on {license_id!r}"
        return True, family


def _tokenize_spdx(expression: str) -> list[str] | None:
    tokens: list[str] = []
    pos = 0
    length = len(expression)
    while pos < length:
        if expression[pos].isspace():
            pos += 1
            continue
        match = SPDX_LEX_RE.match(expression, pos)
        if not match:
            return None
        tokens.append(match.group(1))
        pos = match.end()
    return tokens


def _evaluate_spdx_expression(pkg_norm: str, expression: str) -> tuple[bool, str]:
    """Evaluate a PEP 639 SPDX expression respecting parentheses and `AND` > `OR` precedence."""
    stripped = expression.strip()
    if not stripped:
        return False, "empty License-Expression"
    tokens = _tokenize_spdx(stripped)
    if tokens is None:
        return False, f"invalid syntax in License-Expression {expression!r}"
    return _SpdxParser(pkg_norm, tokens).parse()


def audit_distribution_license(record: DistributionLicenseRecord) -> str | None:
    """Return an error string if `record` fails blacklist or license policy, else None."""
    pkg_norm = normalize_package_name(record.name)
    if pkg_norm in FORBIDDEN_PACKAGES:
        return f"{record.name}=={record.version}: forbidden blacklisted package"

    # 1. PEP 639 License-Expression (authoritative when present)
    if record.license_expression and record.license_expression.strip():
        ok, detail = _evaluate_spdx_expression(pkg_norm, record.license_expression)
        if ok:
            return None
        return f"{record.name}=={record.version}: {detail}"

    # 2. License :: classifiers — every specific classifier must be recognized and permitted.
    specific_classifiers = [
        c.strip()
        for c in record.classifiers
        if c.strip().startswith("License ::") and c.strip().lower() != "license :: osi approved"
    ]
    if specific_classifiers:
        for cls in specific_classifiers:
            fam = _classify_single_token(cls)
            if fam is None:
                return f"{record.name}=={record.version}: unrecognized license classifier {cls!r}"
            if not _is_family_allowed(pkg_norm, fam):
                return f"{record.name}=={record.version}: disallowed classifier license {fam} ({cls!r})"
        return None

    # 3. Legacy License metadata header
    if record.license_header and record.license_header.strip():
        header = record.license_header.strip()
        if header.upper() in {"UNKNOWN", "NONE", "N/A"}:
            return f"{record.name}=={record.version}: missing/unknown license metadata ({header!r})"
        first_line = header.splitlines()[0].strip()
        if len(header) <= 120:
            if re.search(r"\b(?:AND|OR|WITH)\b|[()]", first_line, flags=re.IGNORECASE):
                ok, detail = _evaluate_spdx_expression(pkg_norm, first_line)
                if ok:
                    return None
                return f"{record.name}=={record.version}: {detail}"
            fam = _classify_single_token(first_line)
            if fam is not None and _is_family_allowed(pkg_norm, fam):
                return None
            return f"{record.name}=={record.version}: disallowed or unrecognized License header ({first_line!r})"
        fam = _classify_single_token(header[:400])
        if fam is not None and _is_family_allowed(pkg_norm, fam):
            return None
        return f"{record.name}=={record.version}: unrecognized or disallowed License text ({first_line!r})"

    return f"{record.name}=={record.version}: missing license metadata"


def collect_pyproject_declared_packages(root: Path) -> tuple[set[str], set[str]]:
    """Collect (declared_external_names, local_workspace_names) from root and member pyprojects."""
    root_pyproject = root / "pyproject.toml"
    root_data = tomllib.loads(root_pyproject.read_text(encoding="utf-8"))
    manifests: list[Path] = [root_pyproject]
    members = root_data.get("tool", {}).get("uv", {}).get("workspace", {}).get("members", [])
    for member in members:
        candidate = root / member / "pyproject.toml"
        if candidate.is_file():
            manifests.append(candidate)

    declared: set[str] = set()
    local_names: set[str] = set()

    def _extract_specs(specs: object) -> None:
        if not isinstance(specs, list):
            return
        for item in specs:
            if isinstance(item, str):
                match = PEP508_NAME_RE.match(item)
                if match:
                    declared.add(normalize_package_name(match.group(1)))

    for manifest in manifests:
        data = tomllib.loads(manifest.read_text(encoding="utf-8"))
        project = data.get("project", {})
        if isinstance(project, dict):
            name = project.get("name")
            if isinstance(name, str) and name.strip():
                local_names.add(normalize_package_name(name))
            _extract_specs(project.get("dependencies"))
            opt = project.get("optional-dependencies", {})
            if isinstance(opt, dict):
                for group_specs in opt.values():
                    _extract_specs(group_specs)
        dep_groups = data.get("dependency-groups", {})
        if isinstance(dep_groups, dict):
            for group_specs in dep_groups.values():
                _extract_specs(group_specs)

    return declared - local_names, local_names


def _extract_source(raw_source: object) -> tuple[str, str]:
    if isinstance(raw_source, dict):
        for key in ("registry", "editable", "virtual", "git", "url", "path", "directory"):
            if key in raw_source:
                return key, str(raw_source[key])
    return "unknown", ""


def parse_uv_lock_entries(
    lock_path: Path,
    local_workspace_names: set[str],
) -> tuple[list[LockedEntry], set[tuple[str, str]]]:
    """Parse ALL `[[package]]` entries from `uv.lock`, preserving multi-version entries.

    Returns `(all_entries, active_external_keys)` where `active_external_keys` is the set
    of `(normalized_name, version)` pairs reachable on the current platform honoring markers.
    Only `editable`/`virtual` entries declared in workspace `pyproject.toml` count as local;
    all `registry`/`git`/`url`/external `path`/`directory` entries are audited as external.
    """
    data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    raw_packages = data.get("package", [])
    entries: list[LockedEntry] = []
    by_name: dict[str, list[LockedEntry]] = {}

    for raw in raw_packages:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name", "")).strip()
        version = str(raw.get("version", "")).strip()
        if not name:
            continue
        norm = normalize_package_name(name)
        source_type, source_value = _extract_source(raw.get("source"))
        is_local = source_type in {"editable", "virtual"} and norm in local_workspace_names
        entry = LockedEntry(
            name=name,
            normalized=norm,
            version=version,
            source_type=source_type,
            source_value=source_value,
            is_local=is_local,
            raw_entry=raw,
        )
        entries.append(entry)
        by_name.setdefault(norm, []).append(entry)

    active_external: set[tuple[str, str]] = set()
    stack: list[LockedEntry] = [e for e in entries if e.is_local]
    visited: set[tuple[str, str]] = set()

    def _enqueue_dep_list(dep_list: object) -> None:
        if not isinstance(dep_list, list):
            return
        for dep in dep_list:
            if not isinstance(dep, dict):
                continue
            dep_name = normalize_package_name(str(dep.get("name", "")))
            marker_raw = dep.get("marker")
            if isinstance(marker_raw, str) and marker_raw.strip():
                if not Marker(marker_raw).evaluate():
                    continue
            dep_ver = str(dep.get("version", "")).strip()
            candidates = by_name.get(dep_name, [])
            matched = [c for c in candidates if not dep_ver or c.version == dep_ver]
            for target in matched:
                key = (target.normalized, target.version)
                if not target.is_local:
                    active_external.add(key)
                if key not in visited:
                    stack.append(target)

    while stack:
        current = stack.pop()
        cur_key = (current.normalized, current.version)
        if cur_key in visited:
            continue
        visited.add(cur_key)
        raw = current.raw_entry
        _enqueue_dep_list(raw.get("dependencies"))
        for group_field in ("dev-dependencies", "optional-dependencies"):
            grouped = raw.get(group_field)
            if isinstance(grouped, dict):
                for group_deps in grouped.values():
                    _enqueue_dep_list(group_deps)

    return entries, active_external


def collect_runtime_locked_packages(
    lock_path: Path,
    runtime_roots: Sequence[str],
    local_workspace_names: set[str],
) -> set[str]:
    """Walk `uv.lock` runtime dependencies from `runtime_roots` (excluding `dev-dependencies`)."""
    entries, _ = parse_uv_lock_entries(lock_path, local_workspace_names)
    by_name: dict[str, list[LockedEntry]] = {}
    for entry in entries:
        by_name.setdefault(entry.normalized, []).append(entry)

    runtime_external: set[str] = set()
    stack: list[LockedEntry] = []
    for root_name in runtime_roots:
        stack.extend(by_name.get(normalize_package_name(root_name), []))
    visited: set[tuple[str, str]] = set()

    def _enqueue(dep_list: object) -> None:
        if not isinstance(dep_list, list):
            return
        for dep in dep_list:
            if not isinstance(dep, dict):
                continue
            dep_name = normalize_package_name(str(dep.get("name", "")))
            dep_ver = str(dep.get("version", "")).strip()
            for target in by_name.get(dep_name, []):
                if dep_ver and target.version != dep_ver:
                    continue
                if not target.is_local:
                    runtime_external.add(target.normalized)
                key = (target.normalized, target.version)
                if key not in visited:
                    stack.append(target)

    while stack:
        current = stack.pop()
        key = (current.normalized, current.version)
        if key in visited:
            continue
        visited.add(key)
        _enqueue(current.raw_entry.get("dependencies"))
        opt = current.raw_entry.get("optional-dependencies")
        if isinstance(opt, dict):
            for group_deps in opt.values():
                _enqueue(group_deps)

    return runtime_external


def audit_lock_and_manifests(
    root: Path,
    *,
    installed_records: Sequence[DistributionLicenseRecord] | None = None,
    cross_platform_licenses: Mapping[tuple[str, str], DistributionLicenseRecord] | None = None,
) -> list[str]:
    """Audit `pyproject.toml`, `uv.lock` (all sources & platforms), and installed metadata."""
    errors: list[str] = []
    declared_external, local_workspace_names = collect_pyproject_declared_packages(root)
    for pkg in sorted(declared_external):
        if pkg in FORBIDDEN_PACKAGES:
            errors.append(f"pyproject.toml declares forbidden blacklisted package: {pkg}")

    lock_path = root / "uv.lock"
    if not lock_path.is_file():
        errors.append("missing uv.lock at repository root")
        return errors

    all_entries, active_external_keys = parse_uv_lock_entries(lock_path, local_workspace_names)
    external_entries = [e for e in all_entries if not e.is_local]

    if installed_records is None:
        records: list[DistributionLicenseRecord] = []
        for dist in importlib.metadata.distributions():
            meta = dist.metadata
            dist_name = meta.get("Name") or dist.name
            records.append(
                DistributionLicenseRecord(
                    name=str(dist_name),
                    version=str(dist.version),
                    license_expression=meta.get("License-Expression"),
                    license_header=meta.get("License"),
                    classifiers=tuple(meta.get_all("Classifier") or ()),
                )
            )
    else:
        records = list(installed_records)

    by_norm_and_ver: dict[tuple[str, str], DistributionLicenseRecord] = {}
    by_norm: dict[str, list[DistributionLicenseRecord]] = {}
    for rec in records:
        norm = normalize_package_name(rec.name)
        by_norm_and_ver[(norm, rec.version)] = rec
        by_norm.setdefault(norm, []).append(rec)

    xplat_map = CROSS_PLATFORM_LOCKED_LICENSES if cross_platform_licenses is None else cross_platform_licenses

    # Audit every external uv.lock entry (every source type and every version).
    for entry in sorted(external_entries, key=lambda e: (e.normalized, e.version, e.source_type)):
        key = (entry.normalized, entry.version)
        if entry.normalized in FORBIDDEN_PACKAGES:
            errors.append(
                f"uv.lock contains forbidden blacklisted package: {entry.name}=={entry.version} "
                f"(source={entry.source_type})"
            )
            continue

        matched_installed = by_norm_and_ver.get(key)
        if matched_installed is not None:
            # Cross-check offline registry entry too if one exists for this package.
            if key in xplat_map:
                xplat_err = audit_distribution_license(xplat_map[key])
                if xplat_err is not None:
                    errors.append(f"cross-platform license registry invalid: {xplat_err}")
            continue

        if key in active_external_keys:
            installed_versions = [r.version for r in by_norm.get(entry.normalized, [])]
            if installed_versions:
                errors.append(
                    f"active uv.lock package {entry.name}=={entry.version} does not match "
                    f"installed version(s) {installed_versions}"
                )
            else:
                errors.append(
                    f"active uv.lock package {entry.name}=={entry.version} (source={entry.source_type}) "
                    "is not installed in current environment"
                )
            continue

        # Non-current-OS marker entry (or alternate platform version): NEVER silently skip!
        xplat_record = xplat_map.get(key)
        if xplat_record is None:
            errors.append(
                f"cross-platform uv.lock package {entry.name}=={entry.version} (source={entry.source_type}) "
                "is not installed on this OS and not registered in CROSS_PLATFORM_LOCKED_LICENSES"
            )
            continue
        xplat_err = audit_distribution_license(xplat_record)
        if xplat_err is not None:
            errors.append(f"cross-platform lockfile license failure: {xplat_err}")

    # Audit every installed non-local distribution directly from importlib.metadata.
    for rec in sorted(records, key=lambda r: (normalize_package_name(r.name), r.version)):
        norm = normalize_package_name(rec.name)
        if norm in local_workspace_names:
            continue
        err = audit_distribution_license(rec)
        if err is not None:
            errors.append(err)

    return errors


def test_live_workspace_dependencies_and_licenses_are_mit_compliant() -> None:
    errors = audit_lock_and_manifests(REPO_ROOT)
    assert errors == [], f"License / blacklist compliance failures: {errors}"


def test_root_license_and_third_party_notices_cover_all_locked_runtime_deps() -> None:
    license_file = REPO_ROOT / "LICENSE"
    notices_file = REPO_ROOT / "THIRD-PARTY-NOTICES.txt"
    assert license_file.is_file()
    assert notices_file.is_file()

    license_text = license_file.read_text(encoding="utf-8")
    assert "MIT License" in license_text
    assert len(license_text.strip()) > 200

    notices_text = notices_file.read_text(encoding="utf-8")
    assert len(notices_text.strip()) > 500
    notices_lower = notices_text.lower()

    _, local_names = collect_pyproject_declared_packages(REPO_ROOT)
    runtime_pkgs = collect_runtime_locked_packages(
        REPO_ROOT / "uv.lock",
        runtime_roots=("wield-sdk", "wield-gateway", "wield-app"),
        local_workspace_names=local_names,
    )
    assert runtime_pkgs, "expected locked runtime dependencies in uv.lock"
    missing = [pkg for pkg in sorted(runtime_pkgs) if pkg not in notices_lower]
    assert missing == [], f"THIRD-PARTY-NOTICES.txt missing locked runtime package(s): {missing}"


def test_negative_forbidden_package_blacklist_blocks_all_sources_and_normalizations(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fixture"\nversion = "0.1.0"\n'
        'dependencies = ["translators>=5", "jieba", "PySide6>=6.8", "PDF2Image", "GhostScript", "RapidOCR_Lite"]\n',
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "uv.lock").write_text(
        "\n".join(
            [
                "version = 1",
                "",
                "[[package]]",
                'name = "fixture"',
                'version = "0.1.0"',
                'source = { virtual = "." }',
                'dependencies = [{ name = "av" }, { name = "Faster.Whisper" }, { name = "pymupdf" }, '
                '{ name = "litellm" }, { name = "pyqt6" }, { name = "PySide6_WebEngine" }, '
                '{ name = "python-poppler" }]',
                "",
                # Non-registry git source must NOT bypass blacklist or license audit!
                '[[package]]\nname = "av"\nversion = "14.0.0"\nsource = { git = "https://example.invalid/av.git" }',
                (
                    '[[package]]\nname = "Faster.Whisper"\nversion = "1.0.0"\n'
                    'source = { url = "https://example.invalid/fw.whl" }'
                ),
                '[[package]]\nname = "pymupdf"\nversion = "1.24.0"\nsource = { registry = "https://pypi.org/simple" }',
                '[[package]]\nname = "litellm"\nversion = "1.0.0"\nsource = { registry = "https://pypi.org/simple" }',
                '[[package]]\nname = "pyqt6"\nversion = "6.8.0"\nsource = { registry = "https://pypi.org/simple" }',
                (
                    '[[package]]\nname = "PySide6_WebEngine"\nversion = "6.8.0"\n'
                    'source = { registry = "https://pypi.org/simple" }'
                ),
                (
                    '[[package]]\nname = "python-poppler"\nversion = "0.4.1"\n'
                    'source = { registry = "https://pypi.org/simple" }'
                ),
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )
    fake_installed = [
        DistributionLicenseRecord("av", "14.0.0", license_expression="BSD-3-Clause"),
        DistributionLicenseRecord("Faster.Whisper", "1.0.0", license_expression="MIT"),
        DistributionLicenseRecord("pymupdf", "1.24.0", license_expression="AGPL-3.0-only"),
        DistributionLicenseRecord("litellm", "1.0.0", license_expression="MIT"),
        DistributionLicenseRecord("pyqt6", "6.8.0", license_expression="GPL-3.0-only"),
        DistributionLicenseRecord("PySide6_WebEngine", "6.8.0", license_expression="LGPL-3.0-only"),
        DistributionLicenseRecord("python-poppler", "0.4.1", license_expression="GPL-2.0-only"),
    ]
    errors = audit_lock_and_manifests(tmp_path, installed_records=fake_installed)
    joined = "\n".join(errors)
    for banned in (
        "translators",
        "jieba",
        "pyside6",
        "pdf2image",
        "ghostscript",
        "rapidocr-lite",
        "av",
        "Faster.Whisper",
        "pymupdf",
        "litellm",
        "pyqt6",
        "PySide6_WebEngine",
        "python-poppler",
    ):
        assert banned in joined, f"expected blacklist rejection for {banned}, got:\n{joined}"


def test_negative_spdx_precedence_classifiers_and_gpl_variants() -> None:
    bad_records = [
        # Parenthesized AND/OR precedence traps that naive OR-splitting misses!
        DistributionLicenseRecord("paren-and-left", "1.0.0", license_expression="GPL-3.0-only AND (MIT OR Apache-2.0)"),
        DistributionLicenseRecord(
            "paren-and-right", "1.0.0", license_expression="(MIT OR Apache-2.0) AND GPL-3.0-only"
        ),
        DistributionLicenseRecord(
            "gpl-with-exc", "1.0.0", license_expression="GPL-3.0-only WITH Classpath-exception-2.0"
        ),
        DistributionLicenseRecord("unclosed-paren", "1.0.0", license_expression="(MIT OR Apache-2.0"),
        # Direct copyleft / commercial / missing metadata
        DistributionLicenseRecord("gpl-pkg", "1.0.0", license_expression="GPL-3.0-only"),
        DistributionLicenseRecord("agpl-pkg", "1.0.0", license_expression="AGPL-3.0-only"),
        DistributionLicenseRecord("sspl-pkg", "1.0.0", license_expression="SSPL-1.0"),
        DistributionLicenseRecord("commercial-pkg", "1.0.0", license_header="Commercial"),
        DistributionLicenseRecord("unregistered-lgpl", "1.0.0", license_expression="LGPL-3.0-only"),
        DistributionLicenseRecord("mixed-and-gpl", "1.0.0", license_expression="MIT AND GPL-3.0-only"),
        DistributionLicenseRecord("missing-lic", "1.0.0"),
        # GPLv3 / GPLv2+ / GPL3 header variants
        DistributionLicenseRecord("gplv3-hdr", "1.0.0", license_header="GPLv3"),
        DistributionLicenseRecord("gplv2plus-hdr", "1.0.0", license_header="GPLv2+"),
        DistributionLicenseRecord("gpl3-hdr", "1.0.0", license_header="GPL3"),
        # Classifiers hiding unregistered LGPL or unrecognized proprietary classifier alongside MIT
        DistributionLicenseRecord(
            "mixed-mit-lgpl-cls",
            "1.0.0",
            classifiers=(
                "License :: OSI Approved :: MIT License",
                "License :: OSI Approved :: GNU Lesser General Public License v3 (LGPLv3)",
            ),
        ),
        DistributionLicenseRecord(
            "unknown-cls",
            "1.0.0",
            classifiers=(
                "License :: OSI Approved :: MIT License",
                "License :: Other/Custom Restricted",
            ),
        ),
    ]
    for record in bad_records:
        assert audit_distribution_license(record) is not None, f"expected failure for {record}"

    good_records = [
        DistributionLicenseRecord("dual-or-mit", "1.0.0", license_expression="GPL-3.0-only OR MIT"),
        DistributionLicenseRecord(
            "paren-all-green", "1.0.0", license_expression="(MIT OR Apache-2.0) AND BSD-3-Clause"
        ),
        DistributionLicenseRecord("llvm-apache", "1.0.0", license_expression="Apache-2.0 WITH LLVM-exception"),
        DistributionLicenseRecord("PySide6-Essentials", "6.12.0", license_expression="LGPL-3.0-only"),
        DistributionLicenseRecord("shiboken6", "6.12.0", license_expression="LGPL-3.0-only"),
        DistributionLicenseRecord("pikepdf", "9.0.0", license_expression="MPL-2.0"),
        DistributionLicenseRecord("shapely", "2.0.0", license_expression="BSD-3-Clause"),
        DistributionLicenseRecord("opencv-python-headless", "4.10.0", license_expression="Apache-2.0"),
        DistributionLicenseRecord(
            "osi-umbrella-plus-mit",
            "1.0.0",
            classifiers=("License :: OSI Approved", "License :: OSI Approved :: MIT License"),
        ),
    ]
    for record in good_records:
        assert audit_distribution_license(record) is None, f"unexpected failure for {record}"


def test_negative_cross_platform_and_non_registry_multi_version_lock_entries(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fixture"\nversion = "0.1.0"\ndependencies = []\n',
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "uv.lock").write_text(
        "\n".join(
            [
                "version = 1",
                "",
                "[[package]]",
                'name = "fixture"',
                'version = "0.1.0"',
                'source = { virtual = "." }',
                'dependencies = [{ name = "other-os-pkg", marker = "sys_platform == \'nonexistent_os\'" }, '
                '{ name = "multi-pkg", version = "1.0.0" }, '
                '{ name = "multi-pkg", version = "2.0.0", marker = "sys_platform == \'nonexistent_os\'" }]',
                "",
                "[[package]]",
                'name = "other-os-pkg"',
                'version = "0.5.0"',
                'source = { git = "https://example.invalid/other-os.git" }',
                "",
                "[[package]]",
                'name = "multi-pkg"',
                'version = "1.0.0"',
                'source = { registry = "https://pypi.org/simple" }',
                "",
                "[[package]]",
                'name = "multi-pkg"',
                'version = "2.0.0"',
                'source = { registry = "https://pypi.org/simple" }',
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )
    installed = [DistributionLicenseRecord("multi-pkg", "1.0.0", license_expression="MIT")]

    # Without offline cross-platform entries, BOTH non-current-OS packages must fail!
    errors_missing = audit_lock_and_manifests(tmp_path, installed_records=installed, cross_platform_licenses={})
    joined_missing = "\n".join(errors_missing)
    assert "other-os-pkg==0.5.0" in joined_missing
    assert "multi-pkg==2.0.0" in joined_missing

    # Registering a GPL cross-platform package must still fail!
    errors_gpl = audit_lock_and_manifests(
        tmp_path,
        installed_records=installed,
        cross_platform_licenses={
            ("other-os-pkg", "0.5.0"): DistributionLicenseRecord(
                "other-os-pkg", "0.5.0", license_expression="GPL-3.0-only"
            ),
            ("multi-pkg", "2.0.0"): DistributionLicenseRecord("multi-pkg", "2.0.0", license_expression="MIT"),
        },
    )
    assert any("other-os-pkg==0.5.0" in e for e in errors_gpl)

    # Registering valid permissive records for both cross-platform entries passes cleanly.
    errors_ok = audit_lock_and_manifests(
        tmp_path,
        installed_records=installed,
        cross_platform_licenses={
            ("other-os-pkg", "0.5.0"): DistributionLicenseRecord("other-os-pkg", "0.5.0", license_expression="MIT"),
            ("multi-pkg", "2.0.0"): DistributionLicenseRecord("multi-pkg", "2.0.0", license_expression="Apache-2.0"),
        },
    )
    assert errors_ok == []
