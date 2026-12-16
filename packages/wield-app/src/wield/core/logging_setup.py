"""Pure-Python desktop `app.log` rotating file logger and bounded tail log reader.

Kept strictly free of `PySide6`, `ctypes`, and `winreg` imports so headless CLI tools,
controllers, and Linux CI tests can configure logging and inspect merged `gateway.log`
+ `app.log` diagnostics safely without GUI dependencies.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import threading
import traceback
from typing import Literal

from wield.sdk.vault_types import redact_secrets_in_text

LogSource = Literal["all", "gateway", "app"]
LogLevelFilter = Literal["all", "warn_error"]

APP_LOG_FILENAME = "app.log"
GATEWAY_LOG_FILENAME = "gateway.log"
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
DEFAULT_APP_LOG_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_APP_LOG_BACKUP_COUNT = 3
_MAX_TAIL_READ_BYTES = 4 * 1024 * 1024
_MIN_TAIL_READ_BYTES = 256 * 1024
_BYTES_PER_LINE_BUDGET = 1024

_HANDLER_TAG_ATTR = "_wield_app_log_handler"
_HANDLER_PATH_ATTR = "_wield_app_log_path"
_CONFIG_LOCK = threading.RLock()

_TIMESTAMP_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:[.,](\d{1,6}))?")
_BRACKET_LEVEL_RE = re.compile(r"\[(CRITICAL|FATAL|ERROR|WARNING|WARN|INFO|DEBUG)\]", re.IGNORECASE)
_PLAIN_LEVEL_RE = re.compile(r"(?:^|\s)(CRITICAL|FATAL|ERROR|WARNING|WARN)(?::|\s)", re.IGNORECASE)
_WARN_ERROR_LEVELS: frozenset[str] = frozenset({"WARNING", "WARN", "ERROR", "CRITICAL", "FATAL"})


class SecretRedactingFilter(logging.Filter):
    """Logging filter scrubbing Bearer tokens, API keys, and embedded URL credentials from records."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered_msg = record.getMessage()
        except Exception:
            rendered_msg = str(record.msg)
        record.msg = redact_secrets_in_text(rendered_msg)
        record.args = None

        if record.exc_text:
            record.exc_text = redact_secrets_in_text(record.exc_text)
        elif record.exc_info:
            exc_type, exc_val, exc_tb = record.exc_info
            if exc_type is not None:
                formatted_exc = "".join(traceback.format_exception(exc_type, exc_val, exc_tb)).rstrip("\n")
                record.exc_text = redact_secrets_in_text(formatted_exc)

        if record.stack_info:
            record.stack_info = redact_secrets_in_text(str(record.stack_info))
        return True


def _is_quiet_environment() -> bool:
    if os.environ.get("WIELD_QUIET", "").strip() == "1":
        return True
    return os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"


def _remove_existing_app_handlers(root_logger: logging.Logger) -> None:
    for handler in list(root_logger.handlers):
        if getattr(handler, _HANDLER_TAG_ATTR, False):
            root_logger.removeHandler(handler)
            with contextlib.suppress(Exception):
                handler.flush()
                handler.close()


def configure_app_logging(
    logs_dir: Path | None,
    *,
    force_in_quiet: bool = False,
    max_bytes: int = DEFAULT_APP_LOG_MAX_BYTES,
    backup_count: int = DEFAULT_APP_LOG_BACKUP_COUNT,
    level: int = logging.INFO,
) -> logging.Handler | None:
    """Attach a UTF-8 `RotatingFileHandler` (`app.log`) to the `"wield"` logger.

    Skips file creation automatically when `WIELD_QUIET=1` or `QT_QPA_PLATFORM=offscreen`
    unless `force_in_quiet=True` is explicitly passed by unit tests.
    """
    if logs_dir is None:
        return None
    if not force_in_quiet and _is_quiet_environment():
        return None

    target_dir = Path(logs_dir).expanduser().resolve()
    log_file = target_dir / APP_LOG_FILENAME
    resolved_key = str(log_file)

    with _CONFIG_LOCK:
        root_logger = logging.getLogger("wield")
        for existing in root_logger.handlers:
            is_managed = bool(getattr(existing, _HANDLER_TAG_ATTR, False))
            if is_managed and getattr(existing, _HANDLER_PATH_ATTR, "") == resolved_key:
                if root_logger.level == logging.NOTSET or root_logger.level > level:
                    root_logger.setLevel(level)
                return existing

        _remove_existing_app_handlers(root_logger)
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                log_file,
                maxBytes=max(4096, int(max_bytes)),
                backupCount=max(0, int(backup_count)),
                encoding="utf-8",
                errors="replace",
            )
            handler.setFormatter(logging.Formatter(LOG_FORMAT))
            handler.addFilter(SecretRedactingFilter())
            setattr(handler, _HANDLER_TAG_ATTR, True)
            setattr(handler, _HANDLER_PATH_ATTR, resolved_key)
        except OSError:
            return None

        root_logger.addHandler(handler)
        if root_logger.level == logging.NOTSET or root_logger.level > level:
            root_logger.setLevel(level)
        return handler


def close_app_logging() -> None:
    """Flush, detach, and close any Wield `app.log` handler attached to the `"wield"` logger."""
    with _CONFIG_LOCK:
        _remove_existing_app_handlers(logging.getLogger("wield"))


@dataclass(frozen=True, slots=True)
class _ParsedLogEntry:
    timestamp_key: str
    has_timestamp: bool
    level: str
    source_rank: int
    order: int
    lines: tuple[str, ...]


def _extract_timestamp_key(line: str) -> str | None:
    match = _TIMESTAMP_PREFIX_RE.match(line)
    if match is None:
        return None
    date_part, time_part, frac_part = match.group(1), match.group(2), match.group(3) or "0"
    frac_padded = frac_part.ljust(6, "0")[:6]
    return f"{date_part} {time_part}.{frac_padded}"


def _extract_level(line: str) -> str:
    match = _BRACKET_LEVEL_RE.search(line)
    if match is not None:
        return match.group(1).upper()
    plain = _PLAIN_LEVEL_RE.search(line)
    if plain is not None:
        return plain.group(1).upper()
    return ""


def _read_bounded_tail_lines(path: Path, *, max_bytes: int) -> list[str]:
    """Read only the bounded tail of `path` in UTF-8 without loading huge log files into memory."""
    if not path.is_file():
        return []
    try:
        file_size = path.stat().st_size
        if file_size <= 0:
            return []
        read_window = min(file_size, max(4096, int(max_bytes)))
        start_offset = file_size - read_window
        with path.open("rb") as handle:
            if start_offset > 0:
                handle.seek(start_offset)
            raw = handle.read(read_window)
    except OSError:
        return []

    if start_offset > 0:
        first_nl = raw.find(b"\n")
        if first_nl >= 0:
            raw = raw[first_nl + 1 :]
        else:
            raw = b""

    if not raw:
        return []
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    return [line for line in text.split("\n") if line]


def _group_log_entries(lines: list[str], *, source_rank: int) -> list[_ParsedLogEntry]:
    entries: list[_ParsedLogEntry] = []
    current_ts: str | None = None
    current_level = ""
    current_lines: list[str] = []
    order = 0

    def _flush() -> None:
        nonlocal current_ts, current_level, current_lines, order
        if not current_lines:
            return
        entries.append(
            _ParsedLogEntry(
                timestamp_key=current_ts or "",
                has_timestamp=current_ts is not None,
                level=current_level,
                source_rank=source_rank,
                order=order,
                lines=tuple(current_lines),
            )
        )
        order += 1
        current_ts = None
        current_level = ""
        current_lines = []

    for line in lines:
        ts = _extract_timestamp_key(line)
        lvl = _extract_level(line)
        if ts is not None:
            _flush()
            current_ts = ts
            current_level = lvl
            current_lines = [line]
        elif current_lines and current_ts is not None and not lvl:
            # Multi-line continuation (e.g., Python traceback) attached to parent log record.
            current_lines.append(line)
        else:
            _flush()
            current_ts = None
            current_level = lvl
            current_lines = [line]

    _flush()
    return entries


def read_recent_logs(
    logs_dir: Path,
    *,
    source: LogSource = "all",
    level: LogLevelFilter = "all",
    query: str = "",
    max_lines: int = 500,
) -> list[str]:
    """Read, merge, and filter recent log lines from `gateway.log` and/or `app.log`.

    Performs bounded binary tail reads (`errors="replace"`) so multi-hundred-MB logs never OOM.
    When `source == "all"`, merges entries from both files sorted chronologically by timestamp prefix.
    """
    limit = int(max_lines)
    if limit <= 0:
        return []

    base_dir = Path(logs_dir)
    if not base_dir.is_dir():
        return []

    if source == "gateway":
        targets: tuple[tuple[Path, int], ...] = ((base_dir / GATEWAY_LOG_FILENAME, 0),)
    elif source == "app":
        targets = ((base_dir / APP_LOG_FILENAME, 1),)
    else:
        targets = (
            (base_dir / GATEWAY_LOG_FILENAME, 0),
            (base_dir / APP_LOG_FILENAME, 1),
        )

    read_budget = min(_MAX_TAIL_READ_BYTES, max(_MIN_TAIL_READ_BYTES, limit * _BYTES_PER_LINE_BUDGET))
    merged_entries: list[_ParsedLogEntry] = []
    for log_path, rank in targets:
        raw_lines = _read_bounded_tail_lines(log_path, max_bytes=read_budget)
        if raw_lines:
            merged_entries.extend(_group_log_entries(raw_lines, source_rank=rank))

    if not merged_entries:
        return []

    if source == "all":
        merged_entries.sort(
            key=lambda entry: (
                0 if entry.has_timestamp else 1,
                entry.timestamp_key,
                entry.source_rank,
                entry.order,
            )
        )

    cleaned_query = query.strip().casefold()
    filtered_lines: list[str] = []
    for entry in merged_entries:
        if level == "warn_error" and entry.level not in _WARN_ERROR_LEVELS:
            continue
        if cleaned_query:
            joined = "\n".join(entry.lines).casefold()
            if cleaned_query not in joined:
                continue
        filtered_lines.extend(entry.lines)

    if len(filtered_lines) > limit:
        return filtered_lines[-limit:]
    return filtered_lines


__all__ = [
    "APP_LOG_FILENAME",
    "DEFAULT_APP_LOG_BACKUP_COUNT",
    "DEFAULT_APP_LOG_MAX_BYTES",
    "GATEWAY_LOG_FILENAME",
    "LOG_FORMAT",
    "LogLevelFilter",
    "LogSource",
    "SecretRedactingFilter",
    "close_app_logging",
    "configure_app_logging",
    "read_recent_logs",
]
