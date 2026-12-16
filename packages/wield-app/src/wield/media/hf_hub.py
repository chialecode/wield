"""Pure-Python Hugging Face Hub Search & Tree API client guarded by Offline Privacy Lock.

Uses `OfflineGuardedTransport` with `trust_env=False` and explicit `NetworkConfig` proxy routing
so searching and inspecting Hugging Face ASR repositories respects both Offline Privacy Lock
and user proxy/HF endpoint preferences without pulling in heavy SDK dependencies.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import PurePosixPath
import re
from urllib.parse import quote, urlsplit

import httpx

from wield.core.config import NetworkConfig
from wield.media.asset_catalog import (
    OFFICIAL_HUGGINGFACE_BASE,
    detect_sherpa_engine_from_files,
    select_gguf_hf_files,
    select_runtime_hf_files,
    validate_hf_repo_id,
    validate_http_url,
)
from wield.media.llm_catalog import is_permissive_llm_license, llm_license_notice_zh
from wield.media.local_llm_scanner import (
    estimate_gguf_vram_mib,
    infer_quant_label_from_filename,
    parse_gguf_shard_name,
)
from wield.media.network import (
    AssetDownloadError,
    OfflineGuardedTransport,
    OfflinePrivacyBlockedError,
    assert_url_allowed_by_privacy_lock,
)
from wield.sdk.model_types import GgufQuantVariant, HfRepoFileEntry, HfSearchModelSummary

HF_HUB_USER_AGENT = "wield-hf-hub-client/1"
_HF_EXPAND_FIELDS: tuple[str, ...] = (
    "downloads",
    "likes",
    "tags",
    "lastModified",
    "cardData",
    "siblings",
    "createdAt",
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_NON_MODEL_URL_ROOTS: frozenset[str] = frozenset({"datasets", "spaces", "docs", "models", "organizations", "settings"})
_RECOMMENDED_GGUF_QUANT_ORDER: dict[str, tuple[int, str]] = {
    "Q4_K_M": (0, "推荐 · 均衡质量与显存占用"),
    "Q5_K_M": (1, "推荐 · 更高精度与细节"),
    "Q8_0": (2, "推荐 · 近无损 8-bit 量化"),
}


def group_gguf_quant_variants(
    files: Sequence[HfRepoFileEntry],
    *,
    include_mmproj: bool = False,
) -> tuple[GgufQuantVariant, ...]:
    """Group Hugging Face `.gguf` files (including split shards) into ordered `GgufQuantVariant` entries.

    Auto-groups `*-00001-of-0000N.gguf` shards into a single variant with summed `total_size_bytes`,
    marks recommended `Q4_K_M` / `Q5_K_M` / `Q8_0` variants, and estimates conservative VRAM in MiB.
    """
    gguf_files = select_gguf_hf_files(files, include_mmproj=include_mmproj)
    if not gguf_files:
        return ()

    shard_groups: dict[tuple[str, str, int], list[tuple[int, HfRepoFileEntry, str]]] = {}
    singles: list[HfRepoFileEntry] = []

    for entry in gguf_files:
        posix = PurePosixPath(entry.path.replace("\\", "/").strip())
        parent_lower = "" if str(posix.parent) == "." else str(posix.parent).lower()
        shard = parse_gguf_shard_name(posix.name)
        if shard is not None:
            base, idx, total = shard
            key = (parent_lower, base.lower(), total)
            shard_groups.setdefault(key, []).append((idx, entry, base))
        else:
            singles.append(entry)

    raw_variants: list[tuple[str, tuple[HfRepoFileEntry, ...], int, int | None, str]] = []
    for (parent_lower, _base_lower, expected_total), members in shard_groups.items():
        members.sort(key=lambda item: (item[0], item[1].path.lower()))
        ordered_files = tuple(item[1] for item in members)
        base_name = members[0][2]
        label = infer_quant_label_from_filename(ordered_files[0].path) or base_name
        total_bytes = sum(max(0, f.size_bytes) for f in ordered_files)
        raw_variants.append((label, ordered_files, total_bytes, expected_total, parent_lower))

    for entry in singles:
        posix = PurePosixPath(entry.path.replace("\\", "/").strip())
        parent_lower = "" if str(posix.parent) == "." else str(posix.parent).lower()
        label = infer_quant_label_from_filename(posix.name) or posix.stem
        raw_variants.append((label, (entry,), max(0, entry.size_bytes), None, parent_lower))

    # Disambiguate rare duplicate quant labels in the same repo (e.g. different subdirectories or variants).
    label_counts: dict[str, int] = {}
    for label, *_rest in raw_variants:
        label_counts[label.upper()] = label_counts.get(label.upper(), 0) + 1

    built: list[tuple[int, int, str, GgufQuantVariant]] = []
    seen_labels: set[str] = set()
    for base_label, ordered_files, total_bytes, expected_total, parent_lower in raw_variants:
        upper = base_label.upper()
        rec_info = _RECOMMENDED_GGUF_QUANT_ORDER.get(upper)
        recommended = rec_info is not None
        priority = rec_info[0] if rec_info is not None else 10

        display_label = base_label
        if label_counts.get(upper, 0) > 1:
            qualifier = parent_lower or PurePosixPath(ordered_files[0].path).stem
            candidate = f"{base_label} ({qualifier})"
            suffix = 2
            while candidate.lower() in seen_labels:
                candidate = f"{base_label} ({qualifier} #{suffix})"
                suffix += 1
            display_label = candidate
        seen_labels.add(display_label.lower())

        note_parts: list[str] = []
        if rec_info is not None:
            note_parts.append(rec_info[1])
        if len(ordered_files) > 1:
            if expected_total is not None and len(ordered_files) != expected_total:
                note_parts.append(f"{len(ordered_files)}/{expected_total} 分片（分片不完整）")
            else:
                note_parts.append(f"{len(ordered_files)} 分片")
        elif expected_total is not None and expected_total > 1:
            note_parts.append(f"1/{expected_total} 分片（缺少其余分片）")

        variant = GgufQuantVariant(
            quant_label=display_label,
            files=ordered_files,
            total_size_bytes=total_bytes,
            recommended=recommended,
            estimated_vram_mib=estimate_gguf_vram_mib(total_bytes),
            notes=" · ".join(note_parts),
        )
        built.append((priority, total_bytes, display_label.lower(), variant))

    built.sort(key=lambda item: (item[0], item[1], item[2]))
    return tuple(item[3] for item in built)


class HuggingFaceHubError(AssetDownloadError):
    """Raised when a Hugging Face Hub API request fails or returns unexpected data."""


def _coerce_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return default
    return default


def parse_hf_query_or_repo(raw: str) -> tuple[str | None, str]:
    """Classify user input as either a direct `(repo_id, "")` or free-text `(None, query)`.

    Detects:
    - Direct slugs: `csukuangfj/sherpa-onnx-whisper-turbo`
    - Full URLs: `https://huggingface.co/owner/repo`, `https://huggingface.co/owner/repo/tree/main`
    - Free-text search terms: `sherpa-onnx zh int8`
    """
    cleaned = raw.strip()
    if not cleaned:
        return None, ""

    if cleaned.lower().startswith(("http://", "https://")):
        parsed = urlsplit(cleaned)
        parts = [seg for seg in parsed.path.split("/") if seg]
        if len(parts) >= 2 and parts[0].lower() not in _NON_MODEL_URL_ROOTS:
            candidate = f"{parts[0]}/{parts[1]}"
            if _REPO_SLUG_RE.match(candidate) and ".." not in candidate:
                return candidate, ""
        return None, cleaned

    stripped_slug = cleaned.strip("/")
    if _REPO_SLUG_RE.match(stripped_slug) and ".." not in stripped_slug:
        return stripped_slug, ""

    return None, cleaned


def _extract_license_spdx(item: Mapping[str, object], tags: Sequence[str]) -> str:
    card_data = item.get("cardData")
    if isinstance(card_data, Mapping):
        card_license = card_data.get("license")
        if isinstance(card_license, str) and card_license.strip():
            return card_license.strip()
        if isinstance(card_license, Sequence) and not isinstance(card_license, str | bytes):
            for lic in card_license:
                if isinstance(lic, str) and lic.strip():
                    return lic.strip()

    fallback_license = ""
    for tag in tags:
        lower = tag.lower()
        if lower.startswith("license:"):
            val = tag[len("license:") :].strip()
            if val and val.lower() != "other":
                return val
            if val:
                fallback_license = val
    return fallback_license


def _parse_model_summary(
    item: Mapping[str, object],
    *,
    tree_files: tuple[HfRepoFileEntry, ...] = (),
) -> HfSearchModelSummary:
    repo_id = str(item.get("id") or item.get("modelId") or "").strip()
    author = str(item.get("author") or "").strip()
    if not author and "/" in repo_id:
        author = repo_id.partition("/")[0]

    raw_tags = item.get("tags")
    tags: tuple[str, ...] = (
        tuple(str(t) for t in raw_tags if isinstance(t, str) and t.strip())
        if isinstance(raw_tags, Sequence) and not isinstance(raw_tags, str | bytes)
        else ()
    )
    license_spdx = _extract_license_spdx(item, tags)
    last_modified = str(item.get("lastModified") or item.get("createdAt") or "").strip()
    downloads = max(0, _coerce_int(item.get("downloads"), 0))
    likes = max(0, _coerce_int(item.get("likes"), 0))

    sibling_paths: list[str] = []
    sibling_entries: list[HfRepoFileEntry] = []
    raw_siblings = item.get("siblings")
    if isinstance(raw_siblings, Sequence) and not isinstance(raw_siblings, str | bytes):
        for sib in raw_siblings:
            if not isinstance(sib, Mapping):
                continue
            rfilename = str(sib.get("rfilename") or "").strip()
            if not rfilename:
                continue
            sibling_paths.append(rfilename)
            lfs_obj = sib.get("lfs")
            if isinstance(lfs_obj, Mapping):
                raw_oid = str(lfs_obj.get("sha256") or lfs_obj.get("oid") or "").strip().lower()
                sha256 = raw_oid if _SHA256_HEX_RE.match(raw_oid) else ""
                size_b = max(0, _coerce_int(lfs_obj.get("size"), _coerce_int(sib.get("size"), 0)))
                sibling_entries.append(HfRepoFileEntry(path=rfilename, size_bytes=size_b, sha256=sha256, lfs=True))
            else:
                size_b = max(0, _coerce_int(sib.get("size"), 0))
                sibling_entries.append(HfRepoFileEntry(path=rfilename, size_bytes=size_b, sha256="", lfs=False))

    all_paths = [entry.path for entry in tree_files] if tree_files else sibling_paths
    detected_engine = detect_sherpa_engine_from_files(all_paths, repo_id=repo_id)
    has_gguf_signal = any(p.lower().endswith(".gguf") for p in all_paths) or any(t.lower() == "gguf" for t in tags)
    if not detected_engine and has_gguf_signal:
        detected_engine = "gguf"

    if tree_files:
        effective_files = tree_files
    elif detected_engine == "gguf":
        effective_files = select_gguf_hf_files(sibling_entries)
    else:
        effective_files = select_runtime_hf_files(sibling_entries, detected_engine=detected_engine)

    if detected_engine == "gguf":
        variants = group_gguf_quant_variants(effective_files)
        if variants:
            estimated_size = variants[0].total_size_bytes
        else:
            estimated_size = sum(max(0, f.size_bytes) for f in effective_files)
    else:
        estimated_size = sum(max(0, f.size_bytes) for f in effective_files)

    return HfSearchModelSummary(
        repo_id=repo_id,
        author=author,
        downloads=downloads,
        likes=likes,
        license_spdx=license_spdx,
        last_modified=last_modified,
        tags=tags,
        detected_engine=detected_engine,
        estimated_size_bytes=estimated_size,
        files=effective_files,
    )


def _parse_tree_entries(raw_items: object) -> tuple[HfRepoFileEntry, ...]:
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, str | bytes):
        raise HuggingFaceHubError("Unexpected Hugging Face tree response format (expected JSON array)")
    parsed: list[HfRepoFileEntry] = []
    for entry in raw_items:
        if not isinstance(entry, Mapping):
            continue
        entry_type = str(entry.get("type") or "").strip().lower()
        if entry_type and entry_type != "file":
            continue
        rel_path = str(entry.get("path") or "").strip()
        if not rel_path:
            continue
        lfs_obj = entry.get("lfs")
        if isinstance(lfs_obj, Mapping):
            raw_oid = str(lfs_obj.get("oid") or lfs_obj.get("sha256") or "").strip().lower()
            sha256 = raw_oid if _SHA256_HEX_RE.match(raw_oid) else ""
            size_bytes = max(0, _coerce_int(lfs_obj.get("size"), _coerce_int(entry.get("size"), 0)))
            parsed.append(HfRepoFileEntry(path=rel_path, size_bytes=size_bytes, sha256=sha256, lfs=True))
        else:
            size_bytes = max(0, _coerce_int(entry.get("size"), 0))
            parsed.append(HfRepoFileEntry(path=rel_path, size_bytes=size_bytes, sha256="", lfs=False))
    parsed.sort(key=lambda item: item.path)
    return tuple(parsed)


class HuggingFaceHubClient:
    """Offline-Privacy-Lock guarded Hugging Face Hub Search & Tree API client."""

    def __init__(
        self,
        *,
        privacy_lock_getter: Callable[[], bool] | None = None,
        network_config_getter: Callable[[], NetworkConfig] | None = None,
        hf_endpoint_getter: Callable[[], str] | None = None,
        allowed_lan_hosts: Collection[str] = (),
        timeout_sec: float = 15.0,
        inner_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._privacy_lock_getter: Callable[[], bool] = (
            privacy_lock_getter if privacy_lock_getter is not None else (lambda: False)
        )
        self._network_config_getter = network_config_getter
        self._hf_endpoint_getter = hf_endpoint_getter
        self._allowed_lan_hosts = frozenset(item.strip().lower() for item in allowed_lan_hosts if item.strip())
        self._timeout_sec = float(timeout_sec)
        self._inner_transport = inner_transport

    def _base_url(self) -> str:
        raw_endpoint = self._hf_endpoint_getter().strip() if self._hf_endpoint_getter is not None else ""
        if raw_endpoint:
            return validate_http_url(raw_endpoint.rstrip("/"))
        return OFFICIAL_HUGGINGFACE_BASE

    def _build_client(self) -> httpx.Client:
        transport = OfflineGuardedTransport(
            privacy_lock_getter=self._privacy_lock_getter,
            inner_transport=self._inner_transport,
            network_config_getter=self._network_config_getter,
            allowed_lan_hosts=self._allowed_lan_hosts,
        )
        return httpx.Client(
            transport=transport,
            trust_env=False,
            follow_redirects=True,
            timeout=httpx.Timeout(self._timeout_sec),
            headers={"User-Agent": HF_HUB_USER_AGENT, "Accept": "application/json"},
        )

    def _get_json(self, url: str, *, params: Sequence[tuple[str, str]] = ()) -> object:
        assert_url_allowed_by_privacy_lock(
            url,
            privacy_lock=self._privacy_lock_getter(),
            allowed_lan_hosts=self._allowed_lan_hosts,
        )
        try:
            with self._build_client() as client:
                response = client.get(url, params=list(params) if params else None)
        except OfflinePrivacyBlockedError:
            raise
        except httpx.HTTPError as exc:
            raise HuggingFaceHubError(f"Network error querying Hugging Face Hub ({url}): {exc}") from exc

        if response.status_code != 200:
            raise HuggingFaceHubError(f"Hugging Face Hub returned HTTP {response.status_code} for {url}")
        try:
            return response.json()
        except ValueError as exc:
            raise HuggingFaceHubError(f"Invalid JSON returned by Hugging Face Hub ({url}): {exc}") from exc

    def search_models(
        self,
        query: str,
        *,
        limit: int = 20,
        sort: str = "downloads",
    ) -> list[HfSearchModelSummary]:
        """Search Hugging Face models or directly inspect a pasted `owner/repo` / HF URL."""
        direct_repo, free_query = parse_hf_query_or_repo(query)
        if direct_repo is not None:
            try:
                return [self.fetch_repo_summary(direct_repo)]
            except HuggingFaceHubError:
                # Fall back to free-text search if the direct slug lookup returned 404.
                free_query = direct_repo

        base = self._base_url()
        url = f"{base}/api/models"
        params: list[tuple[str, str]] = [
            ("limit", str(max(1, min(100, int(limit))))),
            ("sort", sort.strip() or "downloads"),
            ("direction", "-1"),
        ]
        if free_query:
            params.append(("search", free_query))
        for field in _HF_EXPAND_FIELDS:
            params.append(("expand[]", field))

        payload = self._get_json(url, params=params)
        if not isinstance(payload, Sequence) or isinstance(payload, str | bytes):
            raise HuggingFaceHubError("Unexpected Hugging Face search response format (expected JSON array)")

        results: list[HfSearchModelSummary] = []
        for item in payload:
            if isinstance(item, Mapping):
                summary = _parse_model_summary(item)
                if summary.repo_id:
                    results.append(summary)
        return results

    def search_gguf_repos(
        self,
        query: str,
        *,
        limit: int = 20,
        sort: str = "downloads",
    ) -> list[HfSearchModelSummary]:
        """Search Hugging Face GGUF LLM repositories (`filter=gguf`) or directly inspect a pasted repo/URL."""
        direct_repo, free_query = parse_hf_query_or_repo(query)
        if direct_repo is not None:
            try:
                return [self.fetch_repo_summary(direct_repo)]
            except HuggingFaceHubError:
                free_query = direct_repo

        base = self._base_url()
        url = f"{base}/api/models"
        params: list[tuple[str, str]] = [
            ("filter", "gguf"),
            ("limit", str(max(1, min(100, int(limit))))),
            ("sort", sort.strip() or "downloads"),
            ("direction", "-1"),
        ]
        if free_query:
            params.append(("search", free_query))
        for field in _HF_EXPAND_FIELDS:
            params.append(("expand[]", field))

        payload = self._get_json(url, params=params)
        if not isinstance(payload, Sequence) or isinstance(payload, str | bytes):
            raise HuggingFaceHubError("Unexpected Hugging Face GGUF search response format (expected JSON array)")

        results: list[HfSearchModelSummary] = []
        for item in payload:
            if not isinstance(item, Mapping):
                continue
            summary = _parse_model_summary(item)
            if not summary.repo_id:
                continue
            if not summary.detected_engine:
                summary = HfSearchModelSummary(
                    repo_id=summary.repo_id,
                    author=summary.author,
                    downloads=summary.downloads,
                    likes=summary.likes,
                    license_spdx=summary.license_spdx,
                    last_modified=summary.last_modified,
                    tags=summary.tags,
                    detected_engine="gguf",
                    estimated_size_bytes=summary.estimated_size_bytes,
                    files=summary.files,
                )
            results.append(summary)
        return results

    def fetch_gguf_variants(
        self,
        repo_id: str,
        *,
        include_mmproj: bool = False,
    ) -> tuple[GgufQuantVariant, ...]:
        """Fetch repository tree for `repo_id` and group `.gguf` files (with LFS SHA-256s) by quant variant."""
        all_entries = self.fetch_repo_tree(repo_id, include_all=True)
        return group_gguf_quant_variants(all_entries, include_mmproj=include_mmproj)

    def list_gguf_repo_variants(
        self,
        repo_id: str,
        *,
        include_mmproj: bool = False,
    ) -> tuple[HfSearchModelSummary, tuple[GgufQuantVariant, ...]]:
        """Fetch both repository summary metadata (incl. license) and grouped GGUF quantization variants."""
        summary = self.fetch_repo_summary(repo_id)
        variants = group_gguf_quant_variants(summary.files, include_mmproj=include_mmproj)
        return summary, variants

    def fetch_repo_tree(
        self,
        repo_id: str,
        *,
        include_all: bool = False,
    ) -> tuple[HfRepoFileEntry, ...]:
        """Fetch recursive repository file tree (`tree/main?recursive=1`) with LFS sizes & SHA-256s."""
        validated = validate_hf_repo_id(repo_id)
        owner, _, repo = validated.partition("/")
        base = self._base_url()
        url = f"{base}/api/models/{quote(owner, safe='')}/{quote(repo, safe='')}/tree/main"
        payload = self._get_json(url, params=[("recursive", "1")])
        all_entries = _parse_tree_entries(payload)
        if include_all:
            return all_entries
        detected = detect_sherpa_engine_from_files([e.path for e in all_entries], repo_id=validated)
        if detected:
            return select_runtime_hf_files(all_entries, detected_engine=detected)
        gguf_files = select_gguf_hf_files(all_entries)
        if gguf_files:
            return gguf_files
        return select_runtime_hf_files(all_entries, detected_engine="")

    def fetch_repo_summary(self, repo_id: str) -> HfSearchModelSummary:
        """Fetch repository metadata and runtime file tree for an exact `owner/repo`."""
        validated = validate_hf_repo_id(repo_id)
        owner, _, repo = validated.partition("/")
        base = self._base_url()
        url = f"{base}/api/models/{quote(owner, safe='')}/{quote(repo, safe='')}"
        params = [("expand[]", field) for field in _HF_EXPAND_FIELDS]
        payload = self._get_json(url, params=params)
        if not isinstance(payload, Mapping):
            raise HuggingFaceHubError(f"Unexpected metadata payload for Hugging Face repo {validated!r}")
        all_tree = self.fetch_repo_tree(validated, include_all=True)
        detected = detect_sherpa_engine_from_files([e.path for e in all_tree], repo_id=validated)
        if detected:
            runtime_files = select_runtime_hf_files(all_tree, detected_engine=detected)
        else:
            gguf_files = select_gguf_hf_files(all_tree)
            if gguf_files:
                detected = "gguf"
                runtime_files = gguf_files
            else:
                runtime_files = select_runtime_hf_files(all_tree, detected_engine="")
        summary = _parse_model_summary(payload, tree_files=runtime_files)
        if not summary.repo_id:
            if detected == "gguf":
                variants = group_gguf_quant_variants(runtime_files)
                est_size = (
                    variants[0].total_size_bytes if variants else sum(max(0, f.size_bytes) for f in runtime_files)
                )
            else:
                est_size = sum(max(0, f.size_bytes) for f in runtime_files)
            return HfSearchModelSummary(
                repo_id=validated,
                author=owner,
                downloads=summary.downloads,
                likes=summary.likes,
                license_spdx=summary.license_spdx,
                last_modified=summary.last_modified,
                tags=summary.tags,
                detected_engine=detected or summary.detected_engine,
                estimated_size_bytes=est_size,
                files=runtime_files,
            )
        if detected and not summary.detected_engine:
            return HfSearchModelSummary(
                repo_id=summary.repo_id,
                author=summary.author,
                downloads=summary.downloads,
                likes=summary.likes,
                license_spdx=summary.license_spdx,
                last_modified=summary.last_modified,
                tags=summary.tags,
                detected_engine=detected,
                estimated_size_bytes=summary.estimated_size_bytes,
                files=summary.files,
            )
        return summary


__all__ = [
    "HF_HUB_USER_AGENT",
    "HuggingFaceHubClient",
    "HuggingFaceHubError",
    "group_gguf_quant_variants",
    "is_permissive_llm_license",
    "llm_license_notice_zh",
    "parse_hf_query_or_repo",
]
