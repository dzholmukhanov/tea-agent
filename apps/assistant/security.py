"""Prompt injection defenses and untrusted-content wrapping for tea-agent."""

from __future__ import annotations

import json
import re
from typing import Any

UNTRUSTED_TOOL_PREFIXES: tuple[str, ...] = (
    "gmail.",
    "pdf.",
    "pdf-parser.",
    "pdf_parser.",
    "web.",
    "scrape.",
)

# Matches any opening or closing <untrusted_content ...> tag variant (case-insensitive)
_TAG_PATTERN = re.compile(
    r"<\s*(/?)\s*untrusted_content(?:\b([^>]*))?>",
    re.IGNORECASE,
)

# Restrict source attribute to safe characters so attribute injection is impossible
_UNSAFE_SOURCE_CHARS = re.compile(r"[^A-Za-z0-9._:/-]")

UNTRUSTED_TEXT_FIELDS: frozenset[str] = frozenset(
    {
        "body",
        "body_text",
        "content",
        "description",
        "html",
        "sender",
        "snippet",
        "subject",
        "text",
        "title",
    }
)


def sanitize_source_label(source: str) -> str:
    """Sanitize the ``source`` attribute value for untrusted-content tags."""
    cleaned = _UNSAFE_SOURCE_CHARS.sub("_", str(source).strip())
    return cleaned or "external"


def wrap_untrusted_content(source: str, text: str) -> str:
    """Wrap external text in explicit ``<untrusted_content>`` delimiters.

    Any embedded ``<untrusted_content>`` or ``</untrusted_content>`` tags
    (including case or whitespace variants) inside ``text`` are escaped so
    untrusted input cannot break out of the boundary.
    """
    safe_source = sanitize_source_label(source)
    escaped_text = _TAG_PATTERN.sub(
        lambda m: f"&lt;{m.group(0)[1:-1]}&gt;",
        str(text),
    )
    return f'<untrusted_content source="{safe_source}">{escaped_text}</untrusted_content>'


def is_untrusted_tool(tool_name: str, result: Any = None) -> bool:
    """Return True when a tool or its payload originates from untrusted content."""
    lowered = tool_name.strip().lower()
    if any(lowered.startswith(prefix) for prefix in UNTRUSTED_TOOL_PREFIXES):
        return True
    return isinstance(result, dict) and result.get("untrusted") is True


def wrap_tool_result_if_untrusted(tool_name: str, result: Any) -> Any:
    """Recursively wrap string fields of untrusted tool results."""
    if not is_untrusted_tool(tool_name, result):
        return result
    return _wrap_nested_value(tool_name, result)


def _wrap_nested_value(source: str, value: Any) -> Any:
    if isinstance(value, str):
        return wrap_untrusted_content(source, value)
    if isinstance(value, list):
        return [_wrap_nested_value(source, item) for item in value]
    if isinstance(value, dict):
        wrapped: dict[str, Any] = {}
        for key, val in value.items():
            if isinstance(val, str) and key in UNTRUSTED_TEXT_FIELDS:
                wrapped[key] = wrap_untrusted_content(f"{source}:{key}", val)
            elif isinstance(val, (dict, list)):
                wrapped[key] = _wrap_nested_value(source, val)
            else:
                wrapped[key] = val
        return wrapped
    return value


def format_untrusted_tool_output(tool_name: str, result: Any) -> str:
    """Serialize a tool result as text, fencing untrusted outputs safely."""
    serialized = json.dumps(result, ensure_ascii=False, sort_keys=True)
    if is_untrusted_tool(tool_name, result):
        return wrap_untrusted_content(tool_name, serialized)
    return serialized
