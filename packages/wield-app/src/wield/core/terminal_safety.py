"""C0/C1 terminal control-character sanitizer for Wield CLI text and JSON outputs.

Zero third-party dependencies (Python 3.12 standard library only) so the light
startup entrypoint can sanitize every diagnostic and JSON payload without
loading heavy UI or media modules.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from typing import Any


def _escape_control_char(ch: str, *, preserve_newlines: bool) -> str:
    code = ord(ch)
    if preserve_newlines and ch in ("\n", "\t"):
        return ch
    if code <= 0x1F or code == 0x7F or 0x80 <= code <= 0x9F:
        return f"\\x{code:02x}"
    if code in (0x2028, 0x2029) or (0x202A <= code <= 0x202E) or (0x2066 <= code <= 0x2069):
        return f"\\u{code:04x}"
    return ch


def sanitize_terminal_text(text: str, *, preserve_newlines: bool = False) -> str:
    """Escape C0 (`U+0000..U+001F`), DEL (`U+007F`), C1 (`U+0080..U+009F`), and bidi controls."""
    if not text:
        return ""
    return "".join(_escape_control_char(ch, preserve_newlines=preserve_newlines) for ch in text)


def sanitize_json_value(value: Any) -> Any:
    """Recursively escape terminal control characters across strings inside JSON payloads."""
    if isinstance(value, str):
        return sanitize_terminal_text(value)
    if isinstance(value, Mapping):
        return {sanitize_terminal_text(str(k)): sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_json_value(item) for item in value]
    return value


def format_safe_json(payload: Mapping[str, Any] | Sequence[Any], *, indent: int | None = None) -> str:
    """Serialize a mapping/sequence to UTF-8 JSON with all C0/C1/DEL control chars escaped."""
    cleaned = sanitize_json_value(payload)
    return json.dumps(cleaned, ensure_ascii=False, indent=indent)
