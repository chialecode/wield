"""Zero-dependency documentation, link, layout, and publication hygiene checks for Wield.

Run from any directory:
    python -B scripts/check_docs.py
Supports --root and --ref-dir for isolated fixture verification.
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib
from urllib.parse import unquote, urlsplit

sys.dont_write_bytecode = True


EXCLUDED = {
    ".git",
    ".local",
    ".tools",
    ".venv",
    "venv",
    "node_modules",
    "target",
    "dist",
    "build",
    "vendor",
    "third-party",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".pyright",
    ".uv-cache",
    ".worktrees",
    "artifacts",
    "tmp",
    "coverage",
    "htmlcov",
    ".idea",
    ".vscode",
    ".claude",
    ".codex",
}
# Excluded only at repository root so `docs/reference/` stays fully checked.
ROOT_ONLY_EXCLUDED = {"reference"}

REQUIRED_ROOT_FILES = (
    "LICENSE",
    "README.md",
    "AGENTS.md",
    "CLAUDE.md",
    "REVIEW.md",
    "LESSONS.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "CHANGELOG.md",
    "THIRD-PARTY-NOTICES.txt",
    ".python-version",
)

REQUIRED_DOCS_FILES = (
    "docs/README.md",
    "docs/requirements.md",
    "docs/decisions.md",
    "docs/ui.md",
    "docs/delivery/roadmap.md",
    "docs/design/architecture.md",
    "docs/dev-rules/workflow.md",
    "docs/dev-rules/engineering.md",
    "docs/dev-rules/sources-and-safety.md",
)

ALLOWED_DOCS_SUBDIRS = {
    "assets",
    "delivery",
    "design",
    "guides",
    "reference",
    "research",
    "dev-rules",
    "templates",
    "evidence",
}

DATED_RESEARCH_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-[a-z0-9]+(?:-[a-z0-9]+)*\.md$")
KEBAB_MD_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*\.md$")
FRONTMATTER_START_RE = re.compile(r"^---[ \t]*(?:\r?\n|$)")
FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
INLINE_CODE_RE = re.compile(r"(`+)([^`\n]*?)\1")
REF_LINK_DEF_RE = re.compile(r"^[ \t]{0,3}\[[^\]\n^][^\n\]]*\]:[ \t]+\S+", re.M)
REF_LINK_USE_RE = re.compile(r"!?\[[^\]\n]+\]\[[^\]\n]*\]")
INLINE_LINK_RE = re.compile(r"!?\[[^\]\n]*\]\((<[^>]+>|[^\s)]+)(?:\s+(?:\"[^\"]*\"|'[^']*'))?\)")
HEADING_RE = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$", re.M)
H2_HEADING_RE = re.compile(r"^ {0,3}##(?!#)[ \t]+.+?$", re.M)
MARKDOWN_LINK_RE = re.compile(r"(?<!!)\[([^\]]*)\]\((<[^>]+>|[^\s)]+)(?:\s+(?:\"[^\"]*\"|'[^']*'))?\)")
HTML_A_LINK_RE = re.compile(r"<a\b[^>]*\bhref=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", re.I | re.S)
HTML_SRC_ATTR_RE = re.compile(r"\b(?:src|srcset)=[\"']([^\"']+)[\"']", re.I)
HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")
HTML_ANCHOR_RE = re.compile(r'<(?:a|h[1-6]|span|div)\b[^>]*\b(?:id|name)=["\']([^"\']+)["\']', re.I)
REF_HEADING_RE = re.compile(r"^#{2,4}[ \t]+([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)[ \t]*$", re.M)
CJK_RE = re.compile(r"[\u4e00-\u9fff]")

PYTHON_VERSION_REF_RE = re.compile(r"(?i)\bpython(?:[\s`_:-]+(?:>=|<=|>|<|\^|~)?\s*)(\d+\.\d+)(?:\.\d+)?")
UV_VERSION_CONST_RE = re.compile(r'(?m)^UV_VERSION\s*=\s*["\'](\d+\.\d+\.\d+)["\']')
UV_VERSION_REF_RE = re.compile(r"(?i)\buv[\s`_:-]+(\d+\.\d+\.\d+)\b")
REQ_SPEC_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
UV_LOCK_NAME_RE = re.compile(r'(?m)^name\s*=\s*"([^"]+)"')

LATEST_SCHEMA_CONST_RE = re.compile(r"(?m)^LATEST_SCHEMA_VERSION\s*=\s*(\d+)\b")
SCHEMA_VERSION_REF_RE = re.compile(
    r"(?i)(?:\bschema[\s_-]*version\s*(?:=|:)\s*`?v?(\d+)`?|\bschema\s+v(\d+)\b|\buser_version\s*=\s*(\d+))"
)
DOCK_ZONE_COUNT_RE = re.compile(r"(?i)(?:(\d+)\s*区|(\d+)-(?:zone|pane|panel)\b)")
STANDALONE_TOOL_COUNT_RE = re.compile(
    r"(?i)\b(\d+)\s*(?:个|official|fixed|static)?\s*(?:独立\s*|standalone\s+)?`?tool_id`?s?"
)

GHOST_PYTHON_PACKAGES: tuple[str, ...] = ("ctranslate2", "llama-server")
PLANNED_HEADING_RE = re.compile(r"(?i)(?:规划路线图|后续规划|未来规划|planned\s+roadmap|future\s+roadmap)")
ACTIVE_HEADING_RE = re.compile(r"(?i)(?:当前可用|已实现|现在即可使用|available\s+now|current\s+status|implemented)")
MVP1_ACTIVE_HEADING_RE = re.compile(r"(?i)(?:现在即可使用|available\s+now)")
PLANNED_TABLE_ROW_RE = re.compile(r"(?i)\|\s*(?:规划中|计划中|planned(?:\s*\([^)]*\))?)\s*\|")
MERMAID_PLANNED_NODE_RE = re.compile(r"(?i)(?:规划中|planned)\s*[:：]")

FORBIDDEN_FILE_PATTERNS = (
    re.compile(r"(?:^|/)\.env(?:\.(?!example$)[^/]+)?$", re.I),
    re.compile(r"\.(?:sqlite|sqlite3|db|wal|shm|pem|key|p12|pfx)$", re.I),
    re.compile(r"\.(?:sqlite|db)-[^/]+$", re.I),
    re.compile(r"(?:^|/)vault\.enc$", re.I),
    re.compile(r"(?:^|/)id_(?:rsa|ed25519|ecdsa|dsa)(?:\.pub)?$", re.I),
)

WIN_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][A-Za-z0-9_.\u4e00-\u9fff-]")
UNIX_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9._/-])/(?:Users|home)/[A-Za-z0-9._-]+")

# Static diagnostic labels kept separate from pattern definitions so diagnostic
# output only emits file path, line number, and static rule category (never
# matched text) and avoids sensitive-variable taint heuristics in static scans.
DISALLOWED_CONTENT_LABELS: dict[str, str] = {
    "block_header": "private key block",
    "prefix_sk": "API secret key",
    "prefix_gh": "GitHub token",
    "prefix_akia": "AWS access key",
    "url_embedded": "credential-embedded URL",
    "kv_pair": "session or cookie token",
    "url_param": "signed URL parameter",
    "inline_assign": "hardcoded credential assignment",
}

DISALLOWED_CONTENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("block_header", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----")),
    ("prefix_sk", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("prefix_gh", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("prefix_akia", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("url_embedded", re.compile(r"https?://[^/\s:@\"'`]+:[^/\s@\"'`]+@[^/\s\"'`]+")),
    (
        "kv_pair",
        re.compile(
            r"(?i)\b(?:SESSDATA|bili_jct|DedeUserID__ckMd5|ac_time_value|"
            r"sessionid|sessionid_ss|sid_guard|msToken)=[A-Za-z0-9%][A-Za-z0-9%|._-]{5,}"
        ),
    ),
    (
        "url_param",
        re.compile(
            r"(?i)https?://[^\s\"'<>`]*(?:a_bogus=[A-Za-z0-9%+/=._-]{4,}|"
            r"x-(?:secsdk-web-)?signature(?:=[A-Za-z0-9%+/=._-]{4,}|/[A-Za-z0-9%+/=._-]{4,}))"
        ),
    ),
    (
        "inline_assign",
        re.compile(
            r"(?i)[\"']?(?:api[_-]?key|access[_-]?token|client[_-]?secret|secret[_-]?key)"
            r"[\"']?\s*[:=]\s*[\"'][A-Za-z0-9_+/\-=]{20,}[\"']"
        ),
    ),
)

TEXT_EXTENSIONS = {
    ".md",
    ".json",
    ".toml",
    ".yml",
    ".yaml",
    ".py",
    ".pyi",
    ".qss",
    ".nsi",
    ".nsh",
    ".ps1",
    ".sh",
    ".bat",
    ".cmd",
    ".txt",
}

# Extensionless or dot-named text files that still need hygiene scanning.
TEXT_FILENAMES = {
    ".editorconfig",
    ".gitattributes",
    ".gitignore",
    ".python-version",
    "CODEOWNERS",
}
TEXT_DIRS = {".githooks"}
CRLF_ALLOWED_EXTENSIONS = {".bat", ".cmd", ".ps1"}

EXTERNAL_URL_STRIP_RE = re.compile(r"https?://(?!(?:www\.)?github\.com/example-owner/)[^\s\"'<>`)]+", re.I)
PLAIN_ALPHA_NAME_RE = re.compile(r"[A-Za-z]+")
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _clean_git_env() -> dict[str, str]:
    """Scrub inherited GIT_* variables so worktree/hook runs never redirect git queries."""
    return {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}


def _resolve_effective_repo_root(root: Path) -> Path:
    """Resolve the main repository root via git-common-dir when running inside a linked worktree."""
    if not (root / ".git").exists():
        return root
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=root,
            env=_clean_git_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )
    except OSError:
        return root
    if proc.returncode != 0:
        return root
    raw = proc.stdout.strip()
    if not raw:
        return root
    common_dir = Path(raw)
    if not common_dir.is_absolute():
        common_dir = (root / common_dir).resolve()
    else:
        common_dir = common_dir.resolve()
    if common_dir.name == ".git" and common_dir.parent.is_dir():
        return common_dir.parent
    return root


def _build_strict_repo_pattern(cleaned: str) -> re.Pattern[str]:
    """Build exact word-boundary pattern for reference-index, reference/*, and distinctive sibling names."""
    if "/" in cleaned:
        return re.compile(
            rf"(?<![A-Za-z0-9_.-]){re.escape(cleaned)}(?![A-Za-z0-9_-]|\.[A-Za-z0-9])",
            re.I,
        )
    return re.compile(
        rf"(?<![A-Za-z0-9_.-]){re.escape(cleaned)}(?![A-Za-z0-9_(-]|\.[A-Za-z0-9])",
        re.I,
    )


def _build_sibling_context_pattern(cleaned: str) -> re.Pattern[str]:
    """Build context-aware pattern for single plain-alpha sibling repo names.

    Avoids false positives on ordinary programming identifiers/attributes while
    catching software, repository, slug, and path mentions in linear time.
    """
    esc = re.escape(cleaned)
    trailing = r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
    open_zh = r"(?:\*\*|[《「『\"'`（(\u201c\u2018])"
    close_zh = r"(?:\*\*|[》」』\"'`）)\u201d\u2019])"
    open_en = r"(?:\*\*|[`\"'(\u201c\u2018])"
    close_en = r"(?:\*\*|[`\"'\u201d\u2019])"
    branches = (
        # 1a. Explicit Git hosting URL/SSH path (non-owner external URLs stripped beforehand)
        rf"(?<![A-Za-z0-9_.-])(?:(?:github|gitlab|gitee)\.com|bitbucket\.org|codeberg\.org)"
        rf"[/:][A-Za-z0-9_.-]+/{esc}(?:\.git)?{trailing}",
        # 1b. Owner/repo slug or explicit .git clone slug
        rf"(?<![A-Za-z0-9_.-])(?:example-owner/{esc}(?:\.git)?|(?:[A-Za-z0-9_.-]+/)?{esc}\.git){trailing}",
        # 2. Relative or workspace/project/repo directory paths (forward or backslash)
        rf"(?<![A-Za-z0-9_.-])(?:\.\.?[\\/]|(?:projects?|repos?|workspace)[\\/]){esc}(?:\.git)?{trailing}",
        # 3a. Explicit Chinese software/project/repo mention before <name>
        rf"(?:参考(?:项目|仓库|软件|应用|工具|实现|了)?|同级(?:项目|仓库|目录)?|本机(?:项目|仓库)?|"
        rf"隔壁(?:项目|仓库)?|借鉴了?|仿照了?|抄自|来自|类似|对标|(?:桌面|本地)应用|软件|项目|仓库)"
        rf"[ \t]*(?:[:：][ \t]*)?(?:{open_zh}[ \t]*)?{esc}{trailing}",
        # 3b. Explicit Chinese software/project/repo mention after <name>
        rf"(?<![A-Za-z0-9_.-]){esc}(?:{close_zh})?[ \t]*(?:[（(][ \t]*)?"
        rf"(?:(?:的[ \t]*)?(?:(?:同级|参考|本机|隔壁)[ \t]*)?"
        rf"(?:项目|仓库|软件|应用(?!到|于|至|在|了)|客户端|桌面端|服务端|代码库|源码|工程)|同级|参考)",
        # 3c. Chinese title-quoted <name>
        rf"[《「『][ \t]*{esc}[ \t]*[》」』]",
        # 4a. Explicit English software/project/repo mention before <name>
        rf"\b(?:sibling[ \t]+(?:repo(?:sitory)?|project|app|codebase)|"
        rf"reference[ \t]+(?:repo(?:sitory)?|project|app|codebase)|"
        rf"(?:repo(?:sitory)?|project|app|software|codebase)[ \t]+(?:named|called)|"
        rf"from[ \t]+(?:repo(?:sitory)?|project|app|codebase))"
        rf"(?::[ \t]*|[ \t]+)(?:{open_en})?{esc}{trailing}",
        # 4b. Explicit English software/project/repo mention after <name>
        rf"(?<![A-Za-z0-9_.-]){esc}(?:{close_en})?(?:['\u2019]s)?"
        rf"(?:[ \t]+(?:[（(][ \t]*)?|（[ \t]*)(?:(?:sibling|reference)[ \t]+)?"
        rf"(?:repo(?:sitory)?|project|codebase|app|software|client)\b",
    )
    return re.compile("|".join(branches), re.I)


def _is_sibling_reference_bucket(child: Path, sibling_dirs_lower: set[str]) -> bool:
    """Return True iff non-.git `reference/<child>` is clearly a sibling project bucket."""
    if (child / ".git").exists():
        return False
    if child.name.lower() in sibling_dirs_lower:
        return True
    if (child / "PROPOSALS.md").is_file():
        return True
    try:
        return next(child.iterdir(), None) is None
    except OSError:
        return False


def strip_fenced_code(text: str) -> str:
    """Replace fenced code blocks (backtick or tilde) with blank lines to preserve line numbers."""
    out: list[str] = []
    fence: str | None = None
    for line in text.splitlines():
        if fence is None:
            match = FENCE_OPEN_RE.match(line)
            if match:
                fence = match.group(1)
                out.append("")
                continue
            out.append(line)
        else:
            stripped = line.strip()
            if len(stripped) >= len(fence) and set(stripped) == {fence[0]}:
                fence = None
            out.append("")
    return "\n".join(out)


def strip_code_blocks_and_spans(text: str) -> str:
    """Strip both fenced code blocks and inline code spans."""
    non_fenced = strip_fenced_code(text)
    return "\n".join(INLINE_CODE_RE.sub(" ", line) for line in non_fenced.splitlines())


def collect_anchors(text: str) -> set[str]:
    """Collect explicit HTML id/name anchors and GitHub-flavored heading slugs."""
    non_fenced = strip_fenced_code(text)
    found: set[str] = set()
    counts: Counter[str] = Counter()

    for anchor in HTML_ANCHOR_RE.findall(non_fenced):
        cleaned = anchor.strip().lower()
        if cleaned:
            found.add(cleaned)

    for raw_heading in HEADING_RE.findall(non_fenced):
        heading = re.sub(r"<[^>]+>", "", raw_heading)
        heading = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading)
        heading = heading.replace("`", "").strip().lower()
        kept = "".join(ch for ch in heading if ch.isalnum() or ch in "_-" or ch.isspace())
        slug = re.sub(r"\s", "-", kept)
        if slug:
            suffix = f"-{counts[slug]}" if counts[slug] else ""
            found.add(f"{slug}{suffix}")
            counts[slug] += 1
        collapsed = re.sub(r"-+", "-", slug).strip("-")
        if collapsed:
            found.add(collapsed)

    return found


def find_reference_index_file(
    root: Path,
    ref_dir_override: str | None,
    *,
    effective_root: Path | None = None,
) -> Path | None:
    """Locate external reference index file via --ref-dir, WIELD_REFERENCE_DIR, or ancestor scan."""
    candidates = ("README.md", "INDEX.md", "REFERENCE.md")

    def probe_dir(directory: Path) -> Path | None:
        if not directory.is_dir():
            return None
        for name in candidates:
            candidate = directory / name
            if candidate.is_file():
                return candidate
        return None

    if ref_dir_override is not None and ref_dir_override.strip():
        return probe_dir(Path(ref_dir_override.strip()))

    # Linked worktrees share the same research catalog and source snapshots.
    common = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if common.returncode == 0:
        local_index = probe_dir(Path(common.stdout.strip()) / "local" / "research")
        if local_index is not None:
            return local_index

    env_dir = os.environ.get("WIELD_REFERENCE_DIR", "").strip()
    if env_dir:
        return probe_dir(Path(env_dir))

    base_root = effective_root if effective_root is not None else _resolve_effective_repo_root(root)
    repo_name = base_root.name
    cur = base_root.parent
    for _ in range(6):
        found = probe_dir(cur / "reference" / repo_name)
        if found is not None:
            return found
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def load_forbidden_repo_terms(
    root: Path,
    ref_dir_override: str | None,
) -> tuple[list[tuple[str, re.Pattern[str], bool]], str]:
    """Load reference-index and sibling project names dynamically without hardcoding any names.

    Returns ([(term, compiled_regex, strip_non_owner_urls)], status_message).
    """
    effective_root = _resolve_effective_repo_root(root)
    self_names = {root.name.lower(), effective_root.name.lower()}
    self_slugs = {f"example-owner/{name}" for name in self_names}
    seen: set[str] = set()
    entries: list[tuple[str, re.Pattern[str], bool]] = []

    def add_term(term: str, *, strip_urls: bool, context_only: bool = False) -> None:
        cleaned = term.strip()
        key = cleaned.lower()
        if not cleaned or key in self_names or key in self_slugs or key in seen:
            return
        seen.add(key)
        if context_only:
            pat = _build_sibling_context_pattern(cleaned)
        else:
            pat = _build_strict_repo_pattern(cleaned)
        entries.append((cleaned, pat, strip_urls))

    explicit_ref_dir: Path | None = None
    if ref_dir_override is not None and ref_dir_override.strip():
        explicit_ref_dir = Path(ref_dir_override.strip())
    else:
        env_dir = os.environ.get("WIELD_REFERENCE_DIR", "").strip()
        if env_dir:
            explicit_ref_dir = Path(env_dir)
    explicit_override = explicit_ref_dir is not None

    ref_index = find_reference_index_file(root, ref_dir_override, effective_root=effective_root)
    ref_count = 0
    if ref_index is not None:
        try:
            raw = ref_index.read_text(encoding="utf-8-sig")
            for full in REF_HEADING_RE.findall(raw):
                before = len(entries)
                add_term(full, strip_urls=False)
                _, _, repo_part = full.partition("/")
                if len(repo_part) >= 5:
                    add_term(repo_part, strip_urls=False)
                ref_count += len(entries) - before
        except OSError:
            pass

    ref_entry_dir = (
        ref_index.parent
        if ref_index is not None
        else (explicit_ref_dir if explicit_ref_dir is not None and explicit_ref_dir.is_dir() else None)
    )
    if ref_entry_dir is not None and not (ref_entry_dir / "catalog.toml").is_file():
        try:
            for child in sorted(ref_entry_dir.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    before = len(entries)
                    add_term(child.name, strip_urls=True)
                    ref_count += len(entries) - before
        except OSError:
            pass

    sibling_count = 0
    context_sibling_count = 0
    if not explicit_override:
        workspace_parent = effective_root.parent
        sibling_dirs_lower: set[str] = set()
        sibling_git_children: list[Path] = []
        if workspace_parent.is_dir():
            try:
                for child in sorted(workspace_parent.iterdir()):
                    if child.is_dir() and not child.name.startswith("."):
                        sibling_dirs_lower.add(child.name.lower())
                        if (child / ".git").exists():
                            sibling_git_children.append(child)
            except OSError:
                pass

        cur = workspace_parent
        for _ in range(4):
            ref_root = cur / "reference"
            if ref_root.is_dir():
                repo_ref_dir = ref_root / effective_root.name
                try:
                    ref_children = [
                        child
                        for child in sorted(ref_root.iterdir())
                        if child.is_dir() and not child.name.startswith(".")
                    ]
                except OSError:
                    ref_children = []
                is_per_project_ref_root = repo_ref_dir.is_dir() or any(
                    not (child / ".git").exists()
                    and (child.name.lower() in sibling_dirs_lower or (child / "PROPOSALS.md").is_file())
                    for child in ref_children
                )
                if repo_ref_dir.is_dir():
                    try:
                        for child in sorted(repo_ref_dir.iterdir()):
                            if child.is_dir() and not child.name.startswith("."):
                                before = len(entries)
                                add_term(child.name, strip_urls=True)
                                ref_count += len(entries) - before
                    except OSError:
                        pass
                try:
                    for child in ref_children:
                        before = len(entries)
                        use_context = (
                            is_per_project_ref_root
                            and _is_sibling_reference_bucket(child, sibling_dirs_lower)
                            and bool(PLAIN_ALPHA_NAME_RE.fullmatch(child.name.strip()))
                        )
                        add_term(child.name, strip_urls=True, context_only=use_context)
                        added = len(entries) - before
                        sibling_count += added
                        if use_context:
                            context_sibling_count += added
                except OSError:
                    pass
                break
            if cur.parent == cur:
                break
            cur = cur.parent

        for child in sibling_git_children:
            before = len(entries)
            use_context = bool(PLAIN_ALPHA_NAME_RE.fullmatch(child.name.strip()))
            add_term(child.name, strip_urls=True, context_only=use_context)
            added = len(entries) - before
            sibling_count += added
            if use_context:
                context_sibling_count += added

    if not entries:
        return [], "check_docs: no local reference index or sibling repos found; skipping reference-name check"
    context_note = f" ({context_sibling_count} context-matched)" if context_sibling_count else ""
    return (
        entries,
        f"check_docs: loaded {ref_count} reference-index term(s) and "
        f"{sibling_count} sibling-repo term(s){context_note}",
    )


def _is_text_rel_path(rel: str) -> bool:
    """Return True if repository-relative POSIX path `rel` should be scanned as text."""
    p = Path(rel)
    return p.suffix.lower() in TEXT_EXTENSIONS or p.name in TEXT_FILENAMES or rel.split("/", 1)[0] in TEXT_DIRS


def _scan_text_hygiene(
    rel: str,
    raw_bytes: bytes,
    forbidden_terms: list[tuple[str, re.Pattern[str], bool]],
    *,
    label_prefix: str = "",
) -> tuple[list[str], str | None]:
    """Validate encoding, line endings, and public hygiene rules on raw UTF-8 text bytes."""
    errors: list[str] = []
    suffix = Path(rel).suffix.lower()
    display = f"{label_prefix}{rel}"

    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        errors.append(f"{display}: UTF-8 BOM is not allowed")
    if b"\r\n" in raw_bytes and suffix not in CRLF_ALLOWED_EXTENSIONS:
        errors.append(f"{display}: CRLF line endings are not allowed (use LF)")

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        errors.append(f"{display}: invalid UTF-8 encoding: {exc}")
        return errors, None

    if rel != "scripts/check_docs.py":
        for line_no, line in enumerate(text.splitlines(), start=1):
            if WIN_ABS_PATH_RE.search(line):
                errors.append(f"{display}:{line_no}: contains machine-specific Windows absolute path")
            if UNIX_HOME_PATH_RE.search(line):
                errors.append(f"{display}:{line_no}: contains machine-specific Unix home path")
            for rule_id, rule_re in DISALLOWED_CONTENT_PATTERNS:
                if rule_re.search(line):
                    label = DISALLOWED_CONTENT_LABELS[rule_id]
                    errors.append(f"{display}:{line_no}: contains forbidden {label}")

        if forbidden_terms:
            stripped_urls_text = EXTERNAL_URL_STRIP_RE.sub(" ", text)
            stripped_urls_lower = stripped_urls_text.lower()
            text_lower = text.lower()
            for term, term_re, strip_urls in forbidden_terms:
                haystack_lower = stripped_urls_lower if strip_urls else text_lower
                if term.isascii() and term.lower() not in haystack_lower:
                    continue
                haystack = stripped_urls_text if strip_urls else text
                if term_re.search(haystack):
                    errors.append(f"{display}: contains forbidden reference or sibling repository name ({term})")

    return errors, text


def read_git_index_entries(root: Path) -> list[tuple[str, str, str]]:
    """Return `(mode, oid, rel_posix)` for every staged entry via `git ls-files --stage -z`."""
    if not (root / ".git").exists():
        return []
    try:
        proc = subprocess.run(
            ["git", "ls-files", "--stage", "-z"],
            cwd=root,
            env=_clean_git_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )
    except OSError:
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []

    entries: list[tuple[str, str, str]] = []
    for record in proc.stdout.split(b"\x00"):
        if not record:
            continue
        meta_bytes, sep, path_bytes = record.partition(b"\t")
        if not sep:
            continue
        meta_parts = meta_bytes.decode("ascii", errors="replace").split()
        if len(meta_parts) < 3:
            continue
        mode, oid = meta_parts[0], meta_parts[1]
        rel = path_bytes.decode("utf-8", errors="surrogateescape").replace("\\", "/")
        entries.append((mode, oid, rel))
    return entries


def batch_read_git_blobs(root: Path, oids: list[str]) -> dict[str, bytes]:
    """Read multiple Git blob objects in a single `git cat-file --batch` invocation."""
    unique_oids = list(dict.fromkeys(oid for oid in oids if oid))
    if not unique_oids:
        return {}
    stdin_payload = ("\n".join(unique_oids) + "\n").encode("ascii")
    try:
        proc = subprocess.run(
            ["git", "cat-file", "--batch"],
            cwd=root,
            env=_clean_git_env(),
            input=stdin_payload,
            capture_output=True,
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )
    except OSError:
        return {}
    if proc.returncode != 0:
        return {}

    stdout = proc.stdout
    total = len(stdout)
    pos = 0
    blobs: dict[str, bytes] = {}
    for req_oid in unique_oids:
        if pos >= total:
            break
        nl = stdout.find(b"\n", pos)
        if nl < 0:
            break
        header = stdout[pos:nl].decode("utf-8", errors="replace")
        pos = nl + 1
        if header.endswith(" missing") or header.endswith(" ambiguous"):
            continue
        parts = header.split()
        if len(parts) < 3:
            break
        obj_type = parts[1]
        try:
            size = int(parts[2])
        except ValueError:
            break
        if size < 0 or pos + size > total:
            break
        data = stdout[pos : pos + size]
        pos += size
        if pos < total and stdout[pos : pos + 1] == b"\n":
            pos += 1
        if obj_type == "blob":
            blobs[req_oid] = data
    return blobs


def check_git_index_snapshot(
    root: Path,
    forbidden_terms: list[tuple[str, re.Pattern[str], bool]],
    *,
    worktree_digests: dict[str, bytes] | None = None,
    worktree_forbidden_rels: set[str] | None = None,
) -> list[str]:
    """Scan staged Git Index blobs in batch so staged-only leaks cannot bypass hygiene checks."""
    entries = read_git_index_entries(root)
    if not entries:
        return []

    errors: list[str] = []
    already_forbidden = worktree_forbidden_rels or set()
    staged_text_entries: list[tuple[str, str]] = []

    for mode, oid, rel in entries:
        if rel not in already_forbidden:
            for pattern in FORBIDDEN_FILE_PATTERNS:
                if pattern.search(rel):
                    errors.append(f"[git-index] {rel}: forbidden sensitive or database file in repository")
                    break

        if mode not in {"100644", "100755"}:
            continue
        rel_dirs = rel.split("/")[:-1]
        if any(part in EXCLUDED for part in rel_dirs) or (rel_dirs and rel_dirs[0] in ROOT_ONLY_EXCLUDED):
            continue
        if not _is_text_rel_path(rel):
            continue
        staged_text_entries.append((oid, rel))

    if not staged_text_entries:
        return errors

    blobs = batch_read_git_blobs(root, [oid for oid, _ in staged_text_entries])
    for oid, rel in staged_text_entries:
        raw_bytes = blobs.get(oid)
        if raw_bytes is None:
            continue
        if worktree_digests is not None and worktree_digests.get(rel) == hashlib.sha256(raw_bytes).digest():
            continue
        hygiene_errors, text = _scan_text_hygiene(
            rel,
            raw_bytes,
            forbidden_terms,
            label_prefix="[git-index] ",
        )
        errors.extend(hygiene_errors)
        if rel == "CLAUDE.md" and text is not None and text.rstrip("\r\n") != "@AGENTS.md":
            errors.append("[git-index] CLAUDE.md: must contain strictly '@AGENTS.md' (single line)")

    return errors


def check(
    root: Path,
    *,
    ref_dir_override: str | None = None,
    check_layout: bool = True,
) -> tuple[list[str], int, str]:
    root = root.resolve()
    errors: list[str] = []

    if check_layout:
        for rel in (*REQUIRED_ROOT_FILES, *REQUIRED_DOCS_FILES):
            target = root / rel
            if not target.is_file():
                errors.append(f"missing required file: {rel}")

        readme_path = root / "README.md"
        if readme_path.is_file():
            try:
                if not readme_path.read_text(encoding="utf-8-sig").strip():
                    errors.append("README.md: must not be empty on M1+ baseline")
            except (OSError, UnicodeDecodeError) as exc:
                errors.append(f"README.md: unreadable UTF-8 text: {exc}")

        research_dir = root / "docs" / "research"
        if not research_dir.is_dir():
            errors.append("missing required directory: docs/research")
        else:
            dated_docs = [p.name for p in research_dir.iterdir() if p.is_file() and DATED_RESEARCH_RE.match(p.name)]
            if not dated_docs:
                errors.append("docs/research: expected at least one dated research file matching YYYY-MM-DD-<topic>.md")

        docs_dir = root / "docs"
        if docs_dir.is_dir():
            for child in sorted(docs_dir.iterdir()):
                if child.is_dir() and child.name not in ALLOWED_DOCS_SUBDIRS:
                    errors.append(
                        f"docs/{child.name}: unexpected docs subdirectory "
                        f"(allowed: {', '.join(sorted(ALLOWED_DOCS_SUBDIRS))})"
                    )

    documents: dict[str, str] = {}
    anchor_cache: dict[str, set[str]] = {}
    worktree_digests: dict[str, bytes] = {}
    worktree_forbidden_rels: set[str] = set()
    forbidden_terms, info_msg = load_forbidden_repo_terms(root, ref_dir_override)

    for directory, children, files in os.walk(root, followlinks=False):
        current = Path(directory)
        children[:] = sorted(
            name for name in children if name not in EXCLUDED and not (current == root and name in ROOT_ONLY_EXCLUDED)
        )
        for filename in sorted(files):
            path = Path(directory) / filename
            rel = path.relative_to(root).as_posix()

            try:
                resolved = path.resolve()
            except OSError as exc:
                errors.append(f"{rel}: cannot resolve path: {exc}")
                continue
            if not resolved.is_relative_to(root):
                errors.append(f"{rel}: symlink escapes repository root")
                continue

            for pattern in FORBIDDEN_FILE_PATTERNS:
                if pattern.search(rel):
                    worktree_forbidden_rels.add(rel)
                    errors.append(f"{rel}: forbidden sensitive or database file in repository")

            suffix = path.suffix.lower()
            if not _is_text_rel_path(rel):
                continue

            try:
                raw_bytes = path.read_bytes()
            except OSError as exc:
                errors.append(f"{rel}: cannot read file: {exc}")
                continue

            worktree_digests[rel] = hashlib.sha256(raw_bytes).digest()
            hygiene_errors, text = _scan_text_hygiene(rel, raw_bytes, forbidden_terms)
            errors.extend(hygiene_errors)
            if text is None:
                continue

            if suffix == ".md":
                documents[rel] = text
                if FRONTMATTER_START_RE.match(text):
                    errors.append(f"{rel}: YAML frontmatter ('---' at start of file) is forbidden")
                if rel.startswith("docs/") and rel != "docs/README.md":
                    if not KEBAB_MD_RE.match(path.name):
                        errors.append(f"{rel}: docs Markdown filename must use lowercase kebab-case.md")

    errors.extend(
        check_git_index_snapshot(
            root,
            forbidden_terms,
            worktree_digests=worktree_digests,
            worktree_forbidden_rels=worktree_forbidden_rels,
        )
    )

    if "CLAUDE.md" in documents or check_layout:
        claude_text = documents.get("CLAUDE.md")
        if claude_text is not None and claude_text.rstrip("\r\n") != "@AGENTS.md":
            errors.append("CLAUDE.md: must contain strictly '@AGENTS.md' (single line)")

    for rel, text in sorted(documents.items()):
        prose_no_code = strip_code_blocks_and_spans(text)

        if REF_LINK_DEF_RE.search(prose_no_code) or REF_LINK_USE_RE.search(prose_no_code):
            errors.append(f"{rel}: reference-style Markdown links are forbidden; use inline relative links")

        for match in INLINE_LINK_RE.finditer(prose_no_code):
            target = match.group(1).strip().strip("<>")
            if not target:
                errors.append(f"{rel}: empty Markdown link target")
                continue

            parsed = urlsplit(target)
            scheme = parsed.scheme.lower()
            if scheme == "file":
                errors.append(f"{rel}: file:// links are forbidden: {target}")
                continue
            if scheme in {"http", "https", "mailto"}:
                continue
            if scheme:
                errors.append(f"{rel}: unsupported link scheme in {target!r}")
                continue
            if parsed.netloc:
                errors.append(f"{rel}: network-path relative link is forbidden: {target}")
                continue
            if "\\" in target or parsed.path.startswith("/"):
                errors.append(f"{rel}: use portable forward-slash relative link: {target}")
                continue

            dest = ((root / rel).parent / unquote(parsed.path)).resolve() if parsed.path else (root / rel).resolve()
            if not dest.is_relative_to(root):
                errors.append(f"{rel}: link escapes repository root: {target}")
                continue
            if not dest.exists():
                errors.append(f"{rel}: broken relative link target: {target}")
                continue

            if parsed.fragment:
                anchor_target: Path | None = None
                if dest.is_file() and dest.suffix.lower() == ".md":
                    anchor_target = dest
                elif dest.is_dir() and (dest / "README.md").is_file():
                    anchor_target = dest / "README.md"

                if anchor_target is not None:
                    target_rel = anchor_target.relative_to(root).as_posix()
                    if target_rel not in anchor_cache:
                        anchor_cache[target_rel] = collect_anchors(documents.get(target_rel, ""))
                    wanted = unquote(parsed.fragment).strip().lower()
                    if wanted not in anchor_cache[target_rel]:
                        errors.append(f"{rel}: missing anchor #{parsed.fragment} in {target}")

    errors.extend(_check_toolchain_lockfile_parity(root, documents))
    errors.extend(_check_schema_and_manifest_parity(root, documents))
    errors.extend(_check_anti_ghost_dependencies(root, documents))
    errors.extend(_check_bilingual_readme_parity(root, documents))

    return errors, len(documents), info_msg


def _readme_targets(documents: dict[str, str]) -> list[tuple[str, str]]:
    """Return present root README documents in deterministic order."""
    return [(rel, documents[rel]) for rel in ("README.md", "README.en.md") if rel in documents]


def _normalize_pkg_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip().lower())


def _read_locked_python_versions(root: Path) -> tuple[str | None, str | None, str | None]:
    """Return (py_from_dotfile, py_from_pyproject, raw_requires_python)."""
    py_dotfile: str | None = None
    dot_path = root / ".python-version"
    if dot_path.is_file():
        try:
            raw = dot_path.read_text(encoding="utf-8-sig").strip()
            mm = re.match(r"^(\d+\.\d+)", raw)
            if mm:
                py_dotfile = mm.group(1)
        except (OSError, UnicodeDecodeError):
            pass

    py_pyproject: str | None = None
    raw_req: str | None = None
    pyproject_path = root / "pyproject.toml"
    if pyproject_path.is_file():
        try:
            data = tomllib.loads(pyproject_path.read_text(encoding="utf-8-sig"))
            req = data.get("project", {}).get("requires-python")
            if isinstance(req, str) and req.strip():
                raw_req = req.strip()
                mm = re.search(r"(\d+\.\d+)", raw_req)
                if mm:
                    py_pyproject = mm.group(1)
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, AttributeError):
            pass

    return py_dotfile, py_pyproject, raw_req


def _read_pinned_uv_version(root: Path) -> str | None:
    fetch_uv_path = root / "scripts" / "fetch_uv.py"
    if not fetch_uv_path.is_file():
        return None
    try:
        text = fetch_uv_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    m = UV_VERSION_CONST_RE.search(text)
    return m.group(1) if m else None


def _check_toolchain_lockfile_parity(root: Path, documents: dict[str, str]) -> list[str]:
    """Verify README.md and README.en.md match .python-version, pyproject.toml, and fetch_uv.py."""
    errors: list[str] = []
    targets = _readme_targets(documents)
    if not targets:
        return errors

    py_dotfile, py_pyproject, raw_req = _read_locked_python_versions(root)
    if py_dotfile and py_pyproject and py_dotfile != py_pyproject:
        errors.append(f".python-version ({py_dotfile}) disagrees with pyproject.toml requires-python ({raw_req})")
    expected_py = py_dotfile or py_pyproject
    pinned_uv = _read_pinned_uv_version(root)

    for rel, text in targets:
        unquoted = unquote(text)
        if expected_py is not None:
            matched_py = [m.group(1) for m in PYTHON_VERSION_REF_RE.finditer(unquoted)]
            if expected_py not in matched_py:
                errors.append(
                    f"{rel}: toolchain mismatch — must mention locked Python {expected_py} "
                    "(from .python-version / pyproject.toml)"
                )
            for ver in sorted({v for v in matched_py if v != expected_py}):
                errors.append(f"{rel}: stale Python version '{ver}' (locked version is Python {expected_py})")

        if pinned_uv is not None:
            matched_uv = [m.group(1) for m in UV_VERSION_REF_RE.finditer(unquoted)]
            for ver in sorted({v for v in matched_uv if v != pinned_uv}):
                errors.append(f"{rel}: stale uv version '{ver}' (scripts/fetch_uv.py pins uv {pinned_uv})")
            if "fetch_uv.py" in text and pinned_uv not in matched_uv:
                errors.append(f"{rel}: mentions scripts/fetch_uv.py without pinned uv {pinned_uv}")

    return errors


def _extract_wield_schema_version(root: Path) -> int | None:
    db_path = root / "packages" / "wield-app" / "src" / "wield" / "core" / "db.py"
    if not db_path.is_file():
        return None
    try:
        text = db_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    m = LATEST_SCHEMA_CONST_RE.search(text)
    return int(m.group(1)) if m else None


def _parse_tool_manifests(manifest_path: Path) -> list[dict[str, str]]:
    """Extract ToolManifest(tool_id, stage, standalone_mode, process_layer) via stdlib ast."""
    if not manifest_path.is_file():
        return []
    try:
        tree = ast.parse(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return []
    found: list[dict[str, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
        if name != "ToolManifest":
            continue
        entry: dict[str, str] = {}
        for kw in node.keywords:
            if (
                kw.arg in {"tool_id", "stage", "standalone_mode", "process_layer"}
                and isinstance(kw.value, ast.Constant)
                and isinstance(kw.value.value, str)
            ):
                entry[kw.arg] = kw.value.value
        if "tool_id" in entry and "stage" in entry:
            found.append(entry)
    return found


def _extract_mvp1_section(text: str) -> str:
    """Return the active MVP-1 section body if explicitly headed, otherwise active non-fenced text."""
    lines = strip_fenced_code(text).splitlines()
    captured: list[str] = []
    active_level: int | None = None
    for line in lines:
        heading = re.match(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$", line)
        if heading:
            lvl = len(heading.group(1))
            title = heading.group(2)
            if active_level is not None and lvl <= active_level:
                break
            if active_level is None and MVP1_ACTIVE_HEADING_RE.search(title) and not PLANNED_HEADING_RE.search(title):
                active_level = lvl
                continue
        if active_level is not None:
            captured.append(line)
    if captured:
        return "\n".join(captured)
    return "\n".join(line for _, line in _iter_active_readme_lines(strip_fenced_code(text)))


def _check_schema_and_manifest_parity(root: Path, documents: dict[str, str]) -> list[str]:
    """Verify storage schema version and ToolManifest parity across READMEs and design/reference specs.

    Positive presence of internal `tool_id` identifiers is enforced against
    `docs/reference/cli-and-channels.md` and `docs/design/architecture.md` (where
    manifest specs live), while user-facing `README.md` / `README.en.md` still
    fail closed on wrong schema versions, premature non-MVP-1 `tool_id`s in
    active sections, or mismatched module/standalone counts.
    """
    errors: list[str] = []
    targets = _readme_targets(documents)
    manifest_spec_rels = ("docs/reference/cli-and-channels.md", "docs/design/architecture.md")
    present_manifest_specs = [(rel, documents[rel]) for rel in manifest_spec_rels if rel in documents]
    design_and_ref_docs = [
        (rel, text) for rel, text in sorted(documents.items()) if rel.startswith(("docs/design/", "docs/reference/"))
    ]
    if not targets and not design_and_ref_docs:
        return errors

    schema_ver = _extract_wield_schema_version(root)
    manifest_path = root / "packages" / "wield-sdk" / "src" / "wield" / "sdk" / "manifest.py"
    manifests = _parse_tool_manifests(manifest_path)

    all_tool_ids = [m["tool_id"] for m in manifests]
    mvp1_dock_ids = [
        m["tool_id"]
        for m in manifests
        if m.get("stage") == "MVP-1" and m.get("standalone_mode", "dock_only") != "headless_daemon"
    ]
    planned_ids = [m["tool_id"] for m in manifests if m.get("stage") != "MVP-1"]
    standalone_count = sum(1 for m in manifests if m.get("standalone_mode", "dock_only") != "dock_only")

    for rel, text in targets:
        non_fenced = strip_fenced_code(text)
        if schema_ver is not None:
            for line_no, line in enumerate(non_fenced.splitlines(), start=1):
                for m in SCHEMA_VERSION_REF_RE.finditer(line):
                    found = int(m.group(1) or m.group(2) or m.group(3))
                    if found != schema_ver:
                        errors.append(
                            f"{rel}:{line_no}: schema version mismatch — found v{found}, "
                            f"but live source LATEST_SCHEMA_VERSION is {schema_ver}"
                        )

        if manifests:
            mvp1_text = _extract_mvp1_section(text)
            for tid in planned_ids:
                if re.search(rf"(?<![A-Za-z0-9_]){re.escape(tid)}(?![A-Za-z0-9_])", mvp1_text):
                    errors.append(
                        f"{rel}: active MVP-1 section lists non-MVP-1 tool_id '{tid}' (stage != MVP-1 in manifest.py)"
                    )

            for line_no, line in enumerate(non_fenced.splitlines(), start=1):
                if mvp1_dock_ids:
                    for m in DOCK_ZONE_COUNT_RE.finditer(line):
                        found_zones = int(m.group(1) or m.group(2))
                        if found_zones != len(mvp1_dock_ids):
                            errors.append(
                                f"{rel}:{line_no}: dock module count mismatch — found {found_zones}, "
                                f"but manifest.py registers {len(mvp1_dock_ids)} MVP-1 UI tool(s)"
                            )
                if standalone_count:
                    for m in STANDALONE_TOOL_COUNT_RE.finditer(line):
                        found_standalone = int(m.group(1))
                        if found_standalone != standalone_count:
                            errors.append(
                                f"{rel}:{line_no}: standalone tool_id count mismatch — found {found_standalone}, "
                                f"but manifest.py defines {standalone_count} standalone tool(s)"
                            )

    if schema_ver is not None:
        for rel, text in design_and_ref_docs:
            non_fenced = strip_fenced_code(text)
            for line_no, line in enumerate(non_fenced.splitlines(), start=1):
                for m in SCHEMA_VERSION_REF_RE.finditer(line):
                    found = int(m.group(1) or m.group(2) or m.group(3))
                    if found != schema_ver:
                        errors.append(
                            f"{rel}:{line_no}: schema version mismatch — found v{found}, "
                            f"but live source LATEST_SCHEMA_VERSION is {schema_ver}"
                        )

    if manifests:
        for rel, text in present_manifest_specs:
            for tid in all_tool_ids:
                if not re.search(rf"(?<![A-Za-z0-9_]){re.escape(tid)}(?![A-Za-z0-9_])", text):
                    errors.append(f"{rel}: manifest spec missing registered tool_id '{tid}' (from manifest.py)")
            non_fenced = strip_fenced_code(text)
            for line_no, line in enumerate(non_fenced.splitlines(), start=1):
                if mvp1_dock_ids:
                    for m in DOCK_ZONE_COUNT_RE.finditer(line):
                        found_zones = int(m.group(1) or m.group(2))
                        if found_zones != len(mvp1_dock_ids):
                            errors.append(
                                f"{rel}:{line_no}: dock module count mismatch — found {found_zones}, "
                                f"but manifest.py registers {len(mvp1_dock_ids)} MVP-1 UI tool(s)"
                            )
                if standalone_count:
                    for m in STANDALONE_TOOL_COUNT_RE.finditer(line):
                        found_standalone = int(m.group(1))
                        if found_standalone != standalone_count:
                            errors.append(
                                f"{rel}:{line_no}: standalone tool_id count mismatch — found {found_standalone}, "
                                f"but manifest.py defines {standalone_count} standalone tool(s)"
                            )

    return errors


def _collect_installed_python_packages(root: Path) -> set[str]:
    """Collect normalized package names from uv.lock and workspace pyproject.toml files."""
    installed: set[str] = set()
    lock_path = root / "uv.lock"
    if lock_path.is_file():
        try:
            lock_text = lock_path.read_text(encoding="utf-8-sig")
            for name in UV_LOCK_NAME_RE.findall(lock_text):
                installed.add(_normalize_pkg_name(name))
        except (OSError, UnicodeDecodeError):
            pass

    pyprojects: list[Path] = []
    root_pyproject = root / "pyproject.toml"
    if root_pyproject.is_file():
        pyprojects.append(root_pyproject)
    packages_dir = root / "packages"
    if packages_dir.is_dir():
        for child in sorted(packages_dir.iterdir()):
            cand = child / "pyproject.toml"
            if cand.is_file():
                pyprojects.append(cand)

    for path in pyprojects:
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            continue
        project = data.get("project", {})
        if isinstance(project, dict):
            deps = project.get("dependencies", [])
            if isinstance(deps, list):
                for spec in deps:
                    if isinstance(spec, str) and (m := REQ_SPEC_NAME_RE.match(spec)):
                        installed.add(_normalize_pkg_name(m.group(1)))
            opt_deps = project.get("optional-dependencies", {})
            if isinstance(opt_deps, dict):
                for group in opt_deps.values():
                    if isinstance(group, list):
                        for spec in group:
                            if isinstance(spec, str) and (m := REQ_SPEC_NAME_RE.match(spec)):
                                installed.add(_normalize_pkg_name(m.group(1)))
        dep_groups = data.get("dependency-groups", {})
        if isinstance(dep_groups, dict):
            for group in dep_groups.values():
                if isinstance(group, list):
                    for spec in group:
                        if isinstance(spec, str) and (m := REQ_SPEC_NAME_RE.match(spec)):
                            installed.add(_normalize_pkg_name(m.group(1)))
    return installed


def _iter_active_readme_lines(text: str) -> list[tuple[int, str]]:
    """Return (line_no, line) pairs outside planned/roadmap sections and planned table rows."""
    active: list[tuple[int, str]] = []
    fence: str | None = None
    planned_level: int | None = None

    for line_no, line in enumerate(text.splitlines(), start=1):
        if fence is None:
            fence_match = FENCE_OPEN_RE.match(line)
            if fence_match:
                fence = fence_match.group(1)
                continue
            heading_match = re.match(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$", line)
            if heading_match:
                lvl = len(heading_match.group(1))
                title = heading_match.group(2)
                if planned_level is not None and lvl <= planned_level:
                    planned_level = None
                if PLANNED_HEADING_RE.search(title) and not ACTIVE_HEADING_RE.search(title):
                    planned_level = lvl
                    continue
            if planned_level is not None:
                continue
            if line.lstrip().startswith("|") and PLANNED_TABLE_ROW_RE.search(line):
                continue
            active.append((line_no, line))
        else:
            stripped = line.strip()
            if len(stripped) >= len(fence) and set(stripped) == {fence[0]}:
                fence = None
                continue
            if planned_level is not None:
                continue
            if MERMAID_PLANNED_NODE_RE.search(line):
                continue
            active.append((line_no, line))
    return active


def _check_anti_ghost_dependencies(root: Path, documents: dict[str, str]) -> list[str]:
    """Ensure active README sections do not list uninstalled packages (ctranslate2, llama-server)."""
    errors: list[str] = []
    targets = _readme_targets(documents)
    if not targets:
        return errors
    if not ((root / "pyproject.toml").is_file() or (root / "uv.lock").is_file()):
        return errors

    installed = _collect_installed_python_packages(root)
    uninstalled_ghosts = [pkg for pkg in GHOST_PYTHON_PACKAGES if _normalize_pkg_name(pkg) not in installed]
    if not uninstalled_ghosts:
        return errors

    ghost_patterns = [
        (pkg, re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(pkg)}(?![A-Za-z0-9_-])", re.I)) for pkg in uninstalled_ghosts
    ]
    for rel, text in targets:
        for line_no, line in _iter_active_readme_lines(text):
            for pkg, pat in ghost_patterns:
                if pat.search(line):
                    errors.append(
                        f"{rel}:{line_no}: active section references uninstalled package "
                        f"'{pkg}' (not present in pyproject.toml/uv.lock)"
                    )
    return errors


def _normalize_rel_target(raw_target: str) -> str:
    """Strip angle brackets, query/fragment, and leading './' from a relative link target."""
    cleaned = raw_target.strip().strip("<>")
    parsed = urlsplit(cleaned)
    if parsed.scheme or parsed.netloc:
        return ""
    path_part = unquote(parsed.path).replace("\\", "/")
    while path_part.startswith("./"):
        path_part = path_part[2:]
    return path_part


def _extract_readme_links(text: str) -> list[tuple[str, str]]:
    """Extract (label, raw_target) for Markdown and HTML anchor links outside code blocks/spans."""
    prose = strip_code_blocks_and_spans(text)
    links: list[tuple[str, str]] = []
    for m in MARKDOWN_LINK_RE.finditer(prose):
        links.append((m.group(1).strip(), m.group(2).strip().strip("<>")))
    for m in HTML_A_LINK_RE.finditer(prose):
        label = HTML_TAG_STRIP_RE.sub("", m.group(2)).strip()
        links.append((label, m.group(1).strip()))
    return links


def _extract_docs_assets(text: str) -> set[str]:
    """Extract normalized docs/assets/* paths from Markdown links/images and HTML src/srcset."""
    prose = strip_code_blocks_and_spans(text)
    assets: set[str] = set()

    def maybe_add(raw: str) -> None:
        norm = _normalize_rel_target(raw)
        if norm.startswith("docs/assets/"):
            assets.add(norm)

    for m in INLINE_LINK_RE.finditer(prose):
        maybe_add(m.group(1))
    for m in HTML_SRC_ATTR_RE.finditer(prose):
        for candidate in m.group(1).split(","):
            tokens = candidate.strip().split()
            if tokens:
                maybe_add(tokens[0])
    return assets


def _check_bilingual_readme_parity(root: Path, documents: dict[str, str]) -> list[str]:
    """Verify structural, switcher, image-asset, and (zh-CN) link parity when README.en.md exists."""
    errors: list[str] = []
    if "README.en.md" not in documents:
        return errors
    if "README.md" not in documents:
        errors.append("README.en.md: exists without primary README.md")
        return errors

    zh_text = documents["README.md"]
    en_text = documents["README.en.md"]

    # (a) Exact same H2 heading count
    zh_h2 = H2_HEADING_RE.findall(strip_fenced_code(zh_text))
    en_h2 = H2_HEADING_RE.findall(strip_fenced_code(en_text))
    if len(zh_h2) != len(en_h2):
        errors.append(f"README.en.md: H2 heading count mismatch with README.md ({len(en_h2)} vs {len(zh_h2)})")

    # (b) Mutual language switcher links
    zh_links = _extract_readme_links(zh_text)
    en_links = _extract_readme_links(en_text)
    if not any(_normalize_rel_target(target) == "README.en.md" for _, target in zh_links):
        errors.append("README.md: missing language switcher link to README.en.md")
    if not any(_normalize_rel_target(target) == "README.md" for _, target in en_links):
        errors.append("README.en.md: missing language switcher link to README.md")

    # (c) Identical referenced docs/assets/* image set (all existing on disk)
    zh_assets = _extract_docs_assets(zh_text)
    en_assets = _extract_docs_assets(en_text)
    if zh_assets != en_assets:
        missing_in_en = sorted(zh_assets - en_assets)
        extra_in_en = sorted(en_assets - zh_assets)
        parts: list[str] = []
        if missing_in_en:
            parts.append(f"missing in README.en.md: {', '.join(missing_in_en)}")
        if extra_in_en:
            parts.append(f"extra in README.en.md: {', '.join(extra_in_en)}")
        errors.append(f"README.en.md: docs/assets image set mismatch with README.md ({'; '.join(parts)})")

    for asset_rel in sorted(zh_assets | en_assets):
        dest = (root / asset_rel).resolve()
        if not dest.is_relative_to(root) or not dest.is_file():
            errors.append(f"README.en.md: referenced docs/assets file does not exist on disk: {asset_rel}")

    # (d) Every link in README.en.md pointing to a Chinese-only docs/ markdown file carries (zh-CN)
    for label, raw_target in en_links:
        norm = _normalize_rel_target(raw_target)
        if not norm:
            continue
        dest = (root / norm).resolve()
        if not dest.is_relative_to(root) or not dest.is_file():
            continue
        target_rel = dest.relative_to(root).as_posix()
        if not (target_rel.startswith("docs/") and target_rel.endswith(".md")):
            continue
        if target_rel.endswith(".en.md"):
            continue
        target_text = documents.get(target_rel)
        if target_text is None:
            continue
        if CJK_RE.search(target_text) and "(zh-CN)" not in label:
            errors.append(
                f"README.en.md: link to Chinese-only doc '{target_rel}' must carry '(zh-CN)' "
                f"in link text (got {label!r})"
            )

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root directory (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--ref-dir",
        type=str,
        default=None,
        help="Optional external reference index directory override.",
    )
    parser.add_argument(
        "--no-layout-check",
        action="store_true",
        help="Skip required M1 file tree check (for isolated fixture tests).",
    )
    args = parser.parse_args(argv)

    try:
        errors, md_count, info_msg = check(
            args.root,
            ref_dir_override=args.ref_dir,
            check_layout=not args.no_layout_check,
        )
    except (OSError, ValueError, TypeError) as exc:
        print(f"FAIL: check_docs internal error: {exc}", file=sys.stderr)
        return 1

    if info_msg:
        print(info_msg)
    if errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
        return 1

    print(f"PASS: {md_count} Markdown document(s) passed layout, link, anchor, and hygiene checks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
