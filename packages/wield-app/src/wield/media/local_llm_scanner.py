"""Pure-Python GGUF v2/v3 header parser and read-only local LLM weight scanner.

Provides:
- Fast, bounded binary GGUF v2/v3 header parsing (`parse_gguf_header`, `try_parse_gguf_header`)
  that reads only metadata key-value pairs without loading tensor payloads or importing `llama_cpp`
  / `torch` / `PySide6`.
- Safe iterative scanning of both Wield-managed `<models_dir>/llm/` directories and user-mounted
  `[[readonly_model_mounts]]` external directories (Ollama / LM Studio / custom GGUF folders),
  grouping split shards (`*-00001-of-0000N.gguf`) into a single `LocalLlmModelRecord`.
- Symlink-safe traversal (never follows symlinks or escapes scan roots) and a hard read-only
  deletion safety fence (`assert_not_readonly_llm_path` raising `ReadOnlyAssetError`).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import struct
from typing import BinaryIO

from wield.core.config import ReadonlyModelMountEntry
from wield.media.downloader import ASSET_MARKER_FILENAME, ReadOnlyAssetError
from wield.sdk.model_types import ExternalModelMount, LocalLlmModelRecord, ManagedAssetSpec

GGUF_MAGIC = b"GGUF"
SUPPORTED_GGUF_VERSIONS: frozenset[int] = frozenset({2, 3})

# GGUF metadata value type tags (per official ggml GGUF specification).
_GGUF_TYPE_UINT8 = 0
_GGUF_TYPE_INT8 = 1
_GGUF_TYPE_UINT16 = 2
_GGUF_TYPE_INT16 = 3
_GGUF_TYPE_UINT32 = 4
_GGUF_TYPE_INT32 = 5
_GGUF_TYPE_FLOAT32 = 6
_GGUF_TYPE_BOOL = 7
_GGUF_TYPE_STRING = 8
_GGUF_TYPE_ARRAY = 9
_GGUF_TYPE_UINT64 = 10
_GGUF_TYPE_INT64 = 11
_GGUF_TYPE_FLOAT64 = 12

_SCALAR_STRUCTS: dict[int, tuple[str, int]] = {
    _GGUF_TYPE_UINT8: ("<B", 1),
    _GGUF_TYPE_INT8: ("<b", 1),
    _GGUF_TYPE_UINT16: ("<H", 2),
    _GGUF_TYPE_INT16: ("<h", 2),
    _GGUF_TYPE_UINT32: ("<I", 4),
    _GGUF_TYPE_INT32: ("<i", 4),
    _GGUF_TYPE_FLOAT32: ("<f", 4),
    _GGUF_TYPE_BOOL: ("<B", 1),
    _GGUF_TYPE_UINT64: ("<Q", 8),
    _GGUF_TYPE_INT64: ("<q", 8),
    _GGUF_TYPE_FLOAT64: ("<d", 8),
}

_MAX_KV_COUNT = 65_536
_MAX_KEY_BYTES = 1024
_MAX_STRING_CAPTURE_BYTES = 8192
_MAX_TOTAL_ARRAY_STRING_SKIPS = 1_000_000
_MAX_ARRAY_DEPTH = 4

# Official llama.cpp `llama_ftype` -> human-readable quant label mapping.
GGUF_FILE_TYPE_TO_QUANT: dict[int, str] = {
    0: "F32",
    1: "F16",
    2: "Q4_0",
    3: "Q4_1",
    7: "Q8_0",
    8: "Q5_0",
    9: "Q5_1",
    10: "Q2_K",
    11: "Q3_K_S",
    12: "Q3_K_M",
    13: "Q3_K_L",
    14: "Q4_K_S",
    15: "Q4_K_M",
    16: "Q5_K_S",
    17: "Q5_K_M",
    18: "Q6_K",
    19: "IQ2_XXS",
    20: "IQ2_XS",
    21: "Q2_K_S",
    22: "IQ3_XS",
    23: "IQ3_XXS",
    24: "IQ1_S",
    25: "IQ4_NL",
    26: "IQ3_S",
    27: "IQ3_M",
    28: "IQ2_S",
    29: "IQ2_M",
    30: "IQ4_XS",
    31: "IQ1_M",
    32: "BF16",
    36: "TQ1_0",
    37: "TQ2_0",
    38: "MXFP4_MOE",
}

_GGUF_SHARD_RE = re.compile(
    r"^(?P<base>.+)-(?P<index>\d{4,5})-of-(?P<total>\d{4,5})\.gguf$",
    re.IGNORECASE,
)

# Longest quant tokens first so Q4_K_M matches before Q4_K and IQ4_XS before Q4.
_QUANT_TOKENS: tuple[str, ...] = (
    "MXFP4_MOE",
    "UD-Q8_K_XL",
    "UD-Q6_K_XL",
    "UD-Q5_K_XL",
    "UD-Q4_K_XL",
    "UD-Q3_K_XL",
    "UD-Q2_K_XL",
    "UD-IQ3_XXS",
    "UD-IQ2_XXS",
    "UD-IQ2_M",
    "UD-IQ1_M",
    "UD-IQ1_S",
    "IQ2_XXS",
    "IQ3_XXS",
    "IQ2_XS",
    "IQ3_XS",
    "IQ4_XS",
    "IQ4_NL",
    "IQ1_S",
    "IQ1_M",
    "IQ2_S",
    "IQ2_M",
    "IQ3_S",
    "IQ3_M",
    "Q2_K_L",
    "Q2_K_S",
    "Q3_K_XL",
    "Q3_K_L",
    "Q3_K_M",
    "Q3_K_S",
    "Q4_K_XL",
    "Q4_K_L",
    "Q4_K_M",
    "Q4_K_S",
    "Q5_K_XL",
    "Q5_K_L",
    "Q5_K_M",
    "Q5_K_S",
    "Q6_K_L",
    "Q2_K",
    "Q3_K",
    "Q4_K",
    "Q5_K",
    "Q6_K",
    "Q8_0",
    "Q5_1",
    "Q5_0",
    "Q4_1",
    "Q4_0",
    "TQ1_0",
    "TQ2_0",
    "BF16",
    "FP16",
    "F16",
    "FP32",
    "F32",
)
_QUANT_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(" + "|".join(re.escape(tok) for tok in _QUANT_TOKENS) + r")(?:$|[^A-Za-z0-9])",
    re.IGNORECASE,
)
_PARAM_LABEL_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(\d+(?:\.\d+)?x\d+(?:\.\d+)?[BM]|\d+(?:\.\d+)?[BM](?:-A\d+(?:\.\d+)?[BM])?)(?:$|[^A-Za-z0-9])",
    re.IGNORECASE,
)
_SLUG_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_IGNORED_SCAN_DIRS: frozenset[str] = frozenset({".git", ".hg", ".svn", "__pycache__"})
_IGNORED_PART_SUFFIXES: tuple[str, ...] = (".wield.part", ".part", ".tmp", ".crdownload")


class GgufParseError(ValueError):
    """Raised when a file is not a valid, structurally sound GGUF v2/v3 header."""


@dataclass(frozen=True, slots=True)
class GgufHeaderInfo:
    """Metadata extracted solely from a GGUF binary header (zero tensor payload reads)."""

    version: int
    tensor_count: int
    kv_count: int
    architecture: str = ""
    name: str = ""
    size_label: str = ""
    context_length: int = 0
    file_type: int | None = None
    quant_hint: str = ""
    split_index: int | None = None
    split_count: int | None = None


def parse_gguf_shard_name(filename: str) -> tuple[str, int, int] | None:
    """Parse a split GGUF shard name (`<base>-00001-of-00003.gguf`) into `(base, index, total)`."""
    name = Path(filename).name
    match = _GGUF_SHARD_RE.match(name)
    if match is None:
        return None
    base = match.group("base").strip()
    idx = int(match.group("index"))
    total = int(match.group("total"))
    if not base or idx < 1 or total < 2 or idx > total:
        return None
    return base, idx, total


def infer_quant_label_from_filename(filename: str) -> str:
    """Extract normalized uppercase quantization label (e.g. `Q4_K_M`, `Q8_0`) from a GGUF filename."""
    stem = Path(filename).name
    if stem.lower().endswith(".gguf"):
        stem = stem[:-5]
    shard = parse_gguf_shard_name(Path(filename).name)
    if shard is not None:
        stem = shard[0]
    match = _QUANT_RE.search(stem)
    if match is None:
        return ""
    token = match.group(1).upper()
    if token == "FP16":
        return "F16"
    if token == "FP32":
        return "F32"
    return token


def infer_parameter_label(name: str, *, header: GgufHeaderInfo | None = None) -> str:
    """Infer concise parameter-count label (e.g. `4B`, `7B`, `8B`) from GGUF header or filename."""
    if header is not None and header.size_label.strip():
        return header.size_label.strip().upper()
    match = _PARAM_LABEL_RE.search(name)
    if match is None:
        return ""
    return match.group(1).upper()


def estimate_gguf_vram_mib(total_size_bytes: int) -> int:
    """Return a conservative rule-of-thumb VRAM estimate in MiB for a GGUF weight size."""
    size = max(0, int(total_size_bytes))
    if size <= 0:
        return 0
    size_mib = size / (1024.0 * 1024.0)
    return int(round(size_mib * 1.15)) + 512


def _read_exact(handle: BinaryIO, count: int, file_size: int) -> bytes:
    if count < 0:
        raise GgufParseError(f"Negative read size in GGUF header: {count}")
    pos = handle.tell()
    if pos + count > file_size:
        raise GgufParseError(f"Truncated GGUF header: needed {count} bytes at offset {pos}, file size {file_size}")
    data = handle.read(count)
    if len(data) != count:
        raise GgufParseError(f"Unexpected EOF reading GGUF header: expected {count} bytes, got {len(data)}")
    return data


def _skip_exact(handle: BinaryIO, count: int, file_size: int) -> None:
    if count < 0:
        raise GgufParseError(f"Negative skip size in GGUF header: {count}")
    pos = handle.tell()
    target = pos + count
    if target > file_size:
        raise GgufParseError(f"Truncated GGUF header: cannot skip {count} bytes from {pos} (size {file_size})")
    handle.seek(target, os.SEEK_SET)


def _read_u32(handle: BinaryIO, file_size: int) -> int:
    return int(struct.unpack("<I", _read_exact(handle, 4, file_size))[0])


def _read_u64(handle: BinaryIO, file_size: int) -> int:
    return int(struct.unpack("<Q", _read_exact(handle, 8, file_size))[0])


def _read_gguf_string(handle: BinaryIO, file_size: int, *, max_bytes: int) -> str:
    length = _read_u64(handle, file_size)
    if length > max_bytes:
        raise GgufParseError(f"GGUF string length {length} exceeds safe bound {max_bytes}")
    raw = _read_exact(handle, length, file_size)
    return raw.decode("utf-8", errors="replace")


def _skip_gguf_string(handle: BinaryIO, file_size: int) -> None:
    length = _read_u64(handle, file_size)
    _skip_exact(handle, length, file_size)


def _skip_gguf_array(
    handle: BinaryIO,
    file_size: int,
    *,
    budget: list[int],
    depth: int = 0,
) -> None:
    if depth >= _MAX_ARRAY_DEPTH:
        raise GgufParseError(f"GGUF array nesting exceeds max depth {_MAX_ARRAY_DEPTH}")
    elem_type = _read_u32(handle, file_size)
    elem_count = _read_u64(handle, file_size)

    scalar_info = _SCALAR_STRUCTS.get(elem_type)
    if scalar_info is not None:
        _, elem_size = scalar_info
        if elem_count > (file_size // max(1, elem_size)) + 1:
            raise GgufParseError(f"GGUF scalar array length {elem_count} exceeds file bounds")
        _skip_exact(handle, elem_count * elem_size, file_size)
        return

    if elem_type == _GGUF_TYPE_STRING:
        if elem_count > budget[0]:
            raise GgufParseError(f"GGUF string array length {elem_count} exceeds safe skip budget")
        budget[0] -= elem_count
        for _ in range(elem_count):
            _skip_gguf_string(handle, file_size)
        return

    if elem_type == _GGUF_TYPE_ARRAY:
        if elem_count > budget[0]:
            raise GgufParseError(f"GGUF nested array length {elem_count} exceeds safe skip budget")
        budget[0] -= elem_count
        for _ in range(elem_count):
            _skip_gguf_array(handle, file_size, budget=budget, depth=depth + 1)
        return

    raise GgufParseError(f"Unsupported GGUF array element type: {elem_type}")


def _read_or_skip_value(
    handle: BinaryIO,
    file_size: int,
    value_type: int,
    *,
    capture: bool,
    budget: list[int],
) -> object:
    scalar_info = _SCALAR_STRUCTS.get(value_type)
    if scalar_info is not None:
        fmt, size = scalar_info
        if not capture:
            _skip_exact(handle, size, file_size)
            return None
        raw = _read_exact(handle, size, file_size)
        val = struct.unpack(fmt, raw)[0]
        if value_type == _GGUF_TYPE_BOOL:
            return bool(val)
        return val

    if value_type == _GGUF_TYPE_STRING:
        if not capture:
            _skip_gguf_string(handle, file_size)
            return None
        length = _read_u64(handle, file_size)
        if length <= _MAX_STRING_CAPTURE_BYTES:
            return _read_exact(handle, length, file_size).decode("utf-8", errors="replace")
        _skip_exact(handle, length, file_size)
        return ""

    if value_type == _GGUF_TYPE_ARRAY:
        _skip_gguf_array(handle, file_size, budget=budget, depth=0)
        return None

    raise GgufParseError(f"Unsupported GGUF metadata value type: {value_type}")


def parse_gguf_header(path: Path) -> GgufHeaderInfo:
    """Parse GGUF v2/v3 binary header metadata from `path` without loading tensor weights.

    Raises `GgufParseError` for non-GGUF, truncated, unsupported-version, or corrupt headers.
    """
    target = Path(path)
    if not target.is_file():
        raise GgufParseError(f"GGUF file does not exist: {target}")

    try:
        with target.open("rb") as handle:
            file_size = os.fstat(handle.fileno()).st_size
            if file_size < 24:
                raise GgufParseError(f"File too small to be a valid GGUF header ({file_size} bytes)")

            magic = _read_exact(handle, 4, file_size)
            if magic != GGUF_MAGIC:
                raise GgufParseError(f"Invalid GGUF magic header: {magic!r}")

            version = _read_u32(handle, file_size)
            if version not in SUPPORTED_GGUF_VERSIONS:
                raise GgufParseError(f"Unsupported GGUF version: {version} (expected 2 or 3)")

            tensor_count = _read_u64(handle, file_size)
            kv_count = _read_u64(handle, file_size)
            if kv_count > _MAX_KV_COUNT:
                raise GgufParseError(f"GGUF metadata KV count {kv_count} exceeds safe limit {_MAX_KV_COUNT}")

            architecture = ""
            name = ""
            size_label = ""
            file_type: int | None = None
            split_index: int | None = None
            split_count: int | None = None
            context_lengths: dict[str, int] = {}
            budget = [_MAX_TOTAL_ARRAY_STRING_SKIPS]

            wanted_exact = frozenset(
                {
                    "general.architecture",
                    "general.name",
                    "general.size_label",
                    "general.file_type",
                    "split.no",
                    "split.count",
                }
            )

            for _ in range(kv_count):
                key = _read_gguf_string(handle, file_size, max_bytes=_MAX_KEY_BYTES)
                val_type = _read_u32(handle, file_size)
                is_context_key = key.endswith(".context_length")
                should_capture = (key in wanted_exact) or is_context_key
                value = _read_or_skip_value(
                    handle,
                    file_size,
                    val_type,
                    capture=should_capture,
                    budget=budget,
                )
                if not should_capture:
                    continue

                if key == "general.architecture" and isinstance(value, str):
                    architecture = value.strip()
                elif key == "general.name" and isinstance(value, str):
                    name = value.strip()
                elif key == "general.size_label" and isinstance(value, str):
                    size_label = value.strip()
                elif key == "general.file_type" and isinstance(value, int) and not isinstance(value, bool):
                    file_type = int(value)
                elif key == "split.no" and isinstance(value, int) and not isinstance(value, bool):
                    split_index = int(value)
                elif key == "split.count" and isinstance(value, int) and not isinstance(value, bool):
                    split_count = int(value)
                elif is_context_key and isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    context_lengths[key] = int(value)
    except GgufParseError:
        raise
    except OSError as exc:
        raise GgufParseError(f"Failed reading GGUF header from {target}: {exc}") from exc

    context_length = 0
    if architecture:
        context_length = context_lengths.get(f"{architecture}.context_length", 0)
    if context_length <= 0 and context_lengths:
        context_length = next(iter(context_lengths.values()))

    quant_hint = infer_quant_label_from_filename(target.name)
    if not quant_hint and file_type is not None:
        quant_hint = GGUF_FILE_TYPE_TO_QUANT.get(file_type, "")

    return GgufHeaderInfo(
        version=version,
        tensor_count=tensor_count,
        kv_count=kv_count,
        architecture=architecture,
        name=name,
        size_label=size_label,
        context_length=context_length,
        file_type=file_type,
        quant_hint=quant_hint,
        split_index=split_index,
        split_count=split_count,
    )


def try_parse_gguf_header(path: Path) -> GgufHeaderInfo | None:
    """Safely parse GGUF v2/v3 header metadata, returning `None` on corrupt or unreadable files."""
    try:
        return parse_gguf_header(path)
    except (GgufParseError, OSError):
        return None


def _sanitize_slug(raw: str, *, fallback: str = "model") -> str:
    cleaned = _SLUG_UNSAFE_RE.sub("-", raw.strip()).strip(".-").lower()
    return cleaned or fallback


def _is_ignored_temp_file(name_lower: str) -> bool:
    return any(name_lower.endswith(suffix) for suffix in _IGNORED_PART_SUFFIXES)


def _read_sibling_asset_marker(directory: Path) -> dict[str, object]:
    marker = directory / ASSET_MARKER_FILENAME
    if not marker.is_file() or marker.is_symlink():
        return {}
    try:
        raw = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _extract_mount_paths(
    readonly_mounts: Sequence[Path | str | ReadonlyModelMountEntry | ExternalModelMount],
) -> list[Path]:
    resolved_mounts: list[Path] = []
    for item in readonly_mounts:
        raw_path = item.path if isinstance(item, (ReadonlyModelMountEntry, ExternalModelMount)) else item
        raw_str = str(raw_path).strip()
        if not raw_str:
            continue
        try:
            resolved = Path(raw_str).expanduser().resolve()
        except OSError:
            continue
        if resolved not in resolved_mounts:
            resolved_mounts.append(resolved)
    return resolved_mounts


def is_path_within_readonly_mounts(
    path: Path | str,
    readonly_mounts: Sequence[Path | str | ReadonlyModelMountEntry | ExternalModelMount],
) -> bool:
    """Return True if `path` (lexical or resolved) lies within any configured read-only mount."""
    mounts = _extract_mount_paths(readonly_mounts)
    if not mounts:
        return False
    raw = Path(str(path)).expanduser()
    candidates: list[Path] = []
    try:
        candidates.append(raw.resolve())
    except OSError:
        pass
    try:
        candidates.append(Path(os.path.abspath(str(raw))))
    except OSError:
        pass
    for candidate in candidates:
        for mount in mounts:
            if candidate == mount or candidate.is_relative_to(mount):
                return True
    return False


def assert_not_readonly_llm_path(
    path: Path | str,
    readonly_mounts: Sequence[Path | str | ReadonlyModelMountEntry | ExternalModelMount],
) -> None:
    """Hard safety fence: raise `ReadOnlyAssetError` if `path` belongs to a read-only mount."""
    if is_path_within_readonly_mounts(path, readonly_mounts):
        raise ReadOnlyAssetError(f"Refusing to modify or delete file inside read-only mounted model directory: {path}")


def make_readonly_mount_entry(
    path: str | Path,
    *,
    label: str = "",
    existing_ids: Collection[str] = (),
) -> ReadonlyModelMountEntry:
    """Build a validated `ReadonlyModelMountEntry` (`readonly=True`) with a unique `mount_id`."""
    raw = str(path).strip()
    if not raw or "\x00" in raw:
        raise ValueError("Read-only mount path must be a non-empty valid directory path")
    resolved = Path(raw).expanduser().resolve()
    display_label = label.strip() or resolved.name or str(resolved)
    base_id = f"mount-{_sanitize_slug(display_label, fallback='local')[:32]}"
    existing = {item.strip() for item in existing_ids if item.strip()}
    candidate = base_id
    suffix = 2
    while candidate in existing:
        candidate = f"{base_id}-{suffix}"
        suffix += 1
    return ReadonlyModelMountEntry(
        mount_id=candidate,
        path=str(resolved),
        label=display_label,
        readonly=True,
    )


def _iter_safe_gguf_files(
    root: Path,
    *,
    max_depth: int,
    max_entries: int,
) -> list[tuple[Path, int]]:
    """Iteratively discover non-empty `.gguf` files under `root` without ever following symlinks."""
    if not root.exists() or root.is_symlink() or not root.is_dir():
        return []

    root_resolved = root.resolve()
    discovered: list[tuple[Path, int]] = []
    seen_entries = 0
    stack: list[tuple[Path, int]] = [(root_resolved, 0)]

    while stack and seen_entries < max_entries:
        current_dir, depth = stack.pop()
        try:
            with os.scandir(current_dir) as entries:
                sorted_entries = sorted(entries, key=lambda e: e.name.lower())
        except OSError:
            continue

        for entry in sorted_entries:
            seen_entries += 1
            if seen_entries > max_entries:
                break
            try:
                if entry.is_symlink():
                    continue
                name = entry.name
                name_lower = name.lower()
                if entry.is_dir(follow_symlinks=False):
                    if depth >= max_depth:
                        continue
                    if name_lower in _IGNORED_SCAN_DIRS or name_lower.endswith(".wield-staging"):
                        continue
                    child_dir = Path(entry.path).resolve()
                    if not child_dir.is_relative_to(root_resolved):
                        continue
                    stack.append((child_dir, depth + 1))
                elif entry.is_file(follow_symlinks=False):
                    if _is_ignored_temp_file(name_lower) or not name_lower.endswith(".gguf"):
                        continue
                    file_path = Path(entry.path).resolve()
                    if not file_path.is_relative_to(root_resolved):
                        continue
                    size_bytes = max(0, int(entry.stat(follow_symlinks=False).st_size))
                    if size_bytes <= 0:
                        continue
                    discovered.append((file_path, size_bytes))
            except OSError:
                continue

    discovered.sort(key=lambda item: item[0].as_posix().lower())
    return discovered


def scan_gguf_directory(
    root: Path,
    *,
    source: str = "managed",
    readonly: bool = False,
    mount_id: str = "",
    hf_repo_id: str = "",
    license_spdx: str = "",
    managed_spec_by_dir: dict[Path, ManagedAssetSpec] | None = None,
    max_depth: int = 8,
    max_entries: int = 50_000,
) -> list[LocalLlmModelRecord]:
    """Scan a local directory for `.gguf` weights, grouping split shards into single records.

    Hard safety invariant: any scan with a non-empty `mount_id` or `source == "readonly_mount"`
    strictly enforces `readonly=True`. Symlinks are never followed.
    """
    cleaned_mount_id = mount_id.strip()
    effective_source = source.strip() or ("readonly_mount" if cleaned_mount_id else "managed")
    effective_readonly = True if (readonly or cleaned_mount_id or effective_source == "readonly_mount") else False

    files = _iter_safe_gguf_files(root, max_depth=max_depth, max_entries=max_entries)
    if not files:
        return []

    root_resolved = root.resolve()
    shard_groups: dict[tuple[Path, str, int], list[tuple[int, Path, int, str]]] = {}
    singles: list[tuple[Path, int]] = []

    for file_path, size_bytes in files:
        shard_info = parse_gguf_shard_name(file_path.name)
        if shard_info is not None:
            base, shard_idx, shard_total = shard_info
            key = (file_path.parent, base.lower(), shard_total)
            shard_groups.setdefault(key, []).append((shard_idx, file_path, size_bytes, base))
        else:
            singles.append((file_path, size_bytes))

    grouped_items: list[tuple[str, list[Path], int]] = []
    for (_parent_dir, _base_lower, _total), members in shard_groups.items():
        members.sort(key=lambda item: (item[0], item[1].name.lower()))
        display_base = members[0][3]
        shard_paths = [item[1] for item in members]
        total_bytes = sum(item[2] for item in members)
        grouped_items.append((display_base, shard_paths, total_bytes))

    for file_path, size_bytes in singles:
        grouped_items.append((file_path.stem, [file_path], size_bytes))

    grouped_items.sort(key=lambda item: item[1][0].as_posix().lower())

    records: list[LocalLlmModelRecord] = []
    used_ids: set[str] = set()
    marker_cache: dict[Path, dict[str, object]] = {}

    for base_label, shard_paths, total_bytes in grouped_items:
        primary = shard_paths[0]
        header = try_parse_gguf_header(primary)

        quant_label = infer_quant_label_from_filename(primary.name)
        if not quant_label and header is not None:
            quant_label = header.quant_hint

        architecture = header.architecture if header is not None else ""
        context_length = header.context_length if header is not None else 0
        parameter_label = infer_parameter_label(base_label, header=header)

        parent_dir = primary.parent
        marker = marker_cache.get(parent_dir)
        if marker is None:
            marker = _read_sibling_asset_marker(parent_dir)
            marker_cache[parent_dir] = marker

        matched_spec = managed_spec_by_dir.get(parent_dir) if managed_spec_by_dir else None
        eff_repo_id = (
            hf_repo_id.strip()
            or (matched_spec.hf_repo_id if matched_spec is not None else "")
            or str(marker.get("hf_repo_id") or "").strip()
        )
        eff_license = (
            license_spdx.strip()
            or (matched_spec.license_spdx if matched_spec is not None else "")
            or str(marker.get("license_spdx") or "").strip()
        )

        if matched_spec is not None and not effective_readonly:
            display_name = matched_spec.display_name
        elif header is not None and header.name:
            display_name = header.name
            if quant_label and quant_label.lower() not in display_name.lower():
                display_name = f"{display_name} ({quant_label})"
        else:
            display_name = base_label

        try:
            rel_posix = primary.relative_to(root_resolved).as_posix()
        except ValueError:
            rel_posix = primary.name

        if effective_readonly:
            mount_slug = _sanitize_slug(cleaned_mount_id or root_resolved.name, fallback="external")
            rel_slug = _sanitize_slug(base_label if len(shard_paths) > 1 else rel_posix, fallback="gguf")
            base_id = f"mount:{mount_slug}:{rel_slug}"
        elif matched_spec is not None:
            base_id = matched_spec.asset_id
        else:
            marker_aid = str(marker.get("asset_id") or "").strip()
            base_id = marker_aid or f"managed:{_sanitize_slug(rel_posix, fallback='gguf')}"

        model_id = base_id
        suffix = 2
        while model_id in used_ids:
            model_id = f"{base_id}-{suffix}"
            suffix += 1
        used_ids.add(model_id)

        records.append(
            LocalLlmModelRecord(
                model_id=model_id,
                display_name=display_name,
                primary_path=str(primary),
                shard_paths=tuple(str(p) for p in shard_paths),
                quant_label=quant_label,
                size_bytes=total_bytes,
                source=effective_source,
                readonly=effective_readonly,
                mount_id=cleaned_mount_id,
                hf_repo_id=eff_repo_id,
                license_spdx=eff_license,
                architecture=architecture,
                context_length=context_length,
                parameter_label=parameter_label,
            )
        )

    return records


def scan_local_llm_models(
    models_dir: Path,
    readonly_mounts: Sequence[ReadonlyModelMountEntry | ExternalModelMount] = (),
    *,
    managed_specs: Sequence[ManagedAssetSpec] = (),
    max_depth: int = 8,
    max_entries: int = 50_000,
) -> tuple[list[LocalLlmModelRecord], list[ExternalModelMount]]:
    """Scan Wield-managed `<models_dir>/llm/` and all configured read-only external mount directories.

    Returns `(records, mount_summaries)` where every record discovered inside a mounted directory
    is strictly marked `readonly=True` with its `mount_id`.
    """
    models_resolved = models_dir.expanduser().resolve()
    llm_root = models_resolved / "llm"

    managed_spec_by_dir: dict[Path, ManagedAssetSpec] = {}
    for spec in managed_specs:
        raw_rel = spec.relative_target.replace("\\", "/").strip()
        if raw_rel.startswith("models/"):
            sub = raw_rel[len("models/") :]
            if sub:
                managed_spec_by_dir[(models_resolved / sub).resolve()] = spec

    all_records: list[LocalLlmModelRecord] = []
    seen_primary_paths: set[Path] = set()

    managed_records = scan_gguf_directory(
        llm_root,
        source="managed",
        readonly=False,
        mount_id="",
        managed_spec_by_dir=managed_spec_by_dir,
        max_depth=max_depth,
        max_entries=max_entries,
    )

    # Scan read-only external mounts first for fail-closed precedence: if a path belongs
    # to any read-only mount, it MUST always be reported as `readonly=True`.
    mount_records_all: list[LocalLlmModelRecord] = []
    mount_summaries: list[ExternalModelMount] = []
    for entry in readonly_mounts:
        mount_id = entry.mount_id.strip()
        mount_path = Path(entry.path).expanduser()
        label = entry.label.strip() or mount_path.name or entry.path
        enabled = entry.enabled if isinstance(entry, ExternalModelMount) else True

        if enabled and mount_path.is_dir() and not mount_path.is_symlink():
            mount_records = scan_gguf_directory(
                mount_path,
                source="readonly_mount",
                readonly=True,
                mount_id=mount_id,
                max_depth=max_depth,
                max_entries=max_entries,
            )
        else:
            mount_records = []

        total_bytes = sum(max(0, r.size_bytes) for r in mount_records)
        mount_summaries.append(
            ExternalModelMount(
                mount_id=mount_id,
                path=str(mount_path),
                label=label,
                readonly=True,
                enabled=enabled,
                discovered_count=len(mount_records),
                total_size_bytes=total_bytes,
            )
        )
        for rec in mount_records:
            resolved_primary = Path(rec.primary_path).resolve()
            if resolved_primary in seen_primary_paths:
                continue
            seen_primary_paths.add(resolved_primary)
            mount_records_all.append(rec)

    for rec in managed_records:
        resolved_primary = Path(rec.primary_path).resolve()
        if resolved_primary in seen_primary_paths or is_path_within_readonly_mounts(resolved_primary, readonly_mounts):
            continue
        seen_primary_paths.add(resolved_primary)
        all_records.append(rec)

    all_records.extend(mount_records_all)
    return all_records, mount_summaries


__all__ = [
    "GGUF_FILE_TYPE_TO_QUANT",
    "GGUF_MAGIC",
    "GgufHeaderInfo",
    "GgufParseError",
    "SUPPORTED_GGUF_VERSIONS",
    "assert_not_readonly_llm_path",
    "estimate_gguf_vram_mib",
    "infer_parameter_label",
    "infer_quant_label_from_filename",
    "is_path_within_readonly_mounts",
    "make_readonly_mount_entry",
    "parse_gguf_header",
    "parse_gguf_shard_name",
    "scan_gguf_directory",
    "scan_local_llm_models",
    "try_parse_gguf_header",
]
