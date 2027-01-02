"""Dependency-light output summaries shared by the server and SDK."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from typing import Any

SUMMARY_OUTPUT_TEXT_CHARS = 80
MAX_SUMMARY_OUTPUT_CHARS = 100_000
MAX_READS_PER_REQUEST = 10_000
JSON_STRING_CHUNK_CHARS = 16_384
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def hash_text(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def hash_json(value: Any) -> str:
    """Hash canonical JSON without allocating a second full serialized value."""
    digest = hashlib.sha256()
    for chunk in _json_chunks(value):
        digest.update(chunk.encode())
    return digest.hexdigest()


def _json_chunks(value: Any) -> Iterator[str]:
    """Yield the default canonical JSON shape in bounded string chunks."""
    if isinstance(value, str):
        yield '"'
        for start in range(0, len(value), JSON_STRING_CHUNK_CHARS):
            encoded = json.dumps(value[start : start + JSON_STRING_CHUNK_CHARS])
            yield encoded[1:-1]
        yield '"'
        return
    if value is None or isinstance(value, (bool, int, float)):
        yield json.dumps(value)
        return
    if isinstance(value, (list, tuple)):
        yield "["
        for index, item in enumerate(value):
            if index:
                yield ", "
            yield from _json_chunks(item)
        yield "]"
        return
    if isinstance(value, dict):
        yield "{"
        for index, (key, item) in enumerate(sorted(value.items())):
            if index:
                yield ", "
            yield from _json_chunks(_json_key(key))
            yield ": "
            yield from _json_chunks(item)
        yield "}"
        return
    yield from _json_chunks(str(value))


def _json_key(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return json.dumps(value)
    raise TypeError(f"keys must be str, int, float, bool or None, not {type(value).__name__}")


def normalize_preview_text(value: str, *, preserve_lines: bool = False) -> str:
    text = ANSI_ESCAPE_RE.sub("", value)
    if preserve_lines:
        return text
    return " ".join(text.split())


def _truncate_text(
    value: str | None,
    *,
    limit: int,
    full: bool = False,
    preserve_lines: bool = False,
) -> tuple[str | None, dict[str, Any] | None]:
    if value is None:
        return None, None
    normalized = normalize_preview_text(value, preserve_lines=preserve_lines)
    if full or limit <= 0 or len(normalized) <= limit:
        return normalized, None
    truncated = normalized[: max(limit - 1, 0)].rstrip()
    if truncated and len(normalized) > len(truncated):
        truncated = f"{truncated}…"
    return truncated, {"truncated": True, "total_chars": len(normalized)}


def render_text_preview(
    value: str | None,
    *,
    limit: int,
    full: bool = False,
    preserve_lines: bool = False,
) -> dict[str, Any]:
    text, truncation = _truncate_text(
        value,
        limit=limit,
        full=full,
        preserve_lines=preserve_lines,
    )
    payload: dict[str, Any] = {"text": text}
    if truncation is not None:
        payload.update(truncation)
    return payload


def output_text(output: dict[str, Any]) -> str:
    if output.get("output_type") == "stream":
        text_value = output.get("text", "")
        if isinstance(text_value, list):
            return "".join(str(part) for part in text_value)
        return str(text_value)
    if output.get("output_type") == "error":
        traceback = output.get("traceback") or ()
        if traceback:
            return "\n".join(str(line) for line in traceback)
        return f"{output.get('ename', 'Error')}: {output.get('evalue', '')}".strip()
    data = output.get("data")
    if isinstance(data, dict) and "text/plain" in data:
        text_value = data["text/plain"]
        if isinstance(text_value, list):
            return "".join(str(part) for part in text_value)
        return str(text_value)
    if isinstance(data, dict):
        mime_types = ", ".join(sorted(str(mime_type) for mime_type in data))
        return f"<rich output: {mime_types}>"
    if "text" in output:
        return str(output["text"])
    return normalize_preview_text(json.dumps(output, default=str))


def is_summarized_output(output: dict[str, Any]) -> bool:
    if output.get("summarized") is True:
        return True
    output_type = output.get("output_type")
    if "data_keys" in output:
        return True
    if output.get("truncated") is True or "total_chars" in output:
        return True
    if output_type in {"display_data", "execute_result", "update_display_data"} and not isinstance(
        output.get("data"), dict
    ):
        return True
    if output_type == "error" and "traceback" not in output:
        return True
    return False


def _content_chars(value: Any) -> int:
    if isinstance(value, list) and all(isinstance(part, str) for part in value):
        return sum(len(part) for part in value)
    if isinstance(value, str):
        return len(value)
    return len(json.dumps(value, sort_keys=True, default=str))


def summarize_output(
    output: dict[str, Any],
    *,
    max_chars: int = SUMMARY_OUTPUT_TEXT_CHARS,
    full_output: bool = False,
    preserve_lines: bool = False,
) -> dict[str, Any]:
    if is_summarized_output(output):
        summary = dict(output)
        summary["summarized"] = True
        text_payload = render_text_preview(
            str(summary.get("text", "")),
            limit=max_chars,
            full=full_output,
            preserve_lines=preserve_lines,
        )
        summary["text"] = text_payload["text"]
        if text_payload.get("truncated"):
            summary["truncated"] = True
            summary["total_chars"] = max(
                int(summary.get("total_chars", 0)),
                int(text_payload["total_chars"]),
            )
        return summary

    summary: dict[str, Any] = {
        "output_type": output.get("output_type", "unknown"),
        "summarized": True,
    }
    text_payload = render_text_preview(
        output_text(output),
        limit=max_chars,
        full=full_output,
        preserve_lines=preserve_lines,
    )
    summary["text"] = text_payload["text"]
    if text_payload.get("truncated"):
        summary["truncated"] = True
        summary["total_chars"] = text_payload["total_chars"]
        summary["hint"] = (
            f"truncated, {text_payload['total_chars']} chars total; "
            "use --full-output to see complete text"
        )
    if output.get("output_type") == "stream":
        summary["name"] = output.get("name")
    if output.get("output_type") == "error":
        summary["ename"] = output.get("ename")
        summary["evalue"] = output.get("evalue")
    data = output.get("data")
    if isinstance(data, dict):
        summary["data_keys"] = sorted(data)
        summary["data_sizes"] = {
            mime_type: _content_chars(content) for mime_type, content in sorted(data.items())
        }
    return summary
