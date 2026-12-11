"""Web fetch tool: SSRF-safe GET request with HTML-to-Markdown extraction and paging."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .web_extract import BinaryContentError, extract_content
from .web_net import FetchError, fetch_url

DEFAULT_MAX_CHARS = 16_000
MIN_MAX_CHARS = 100
MAX_MAX_CHARS = 50_000

_MARKER_START = "<<<UNTRUSTED_WEB_CONTENT"
_MARKER_END = "<<<END_UNTRUSTED_WEB_CONTENT"

WEB_FETCH_TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "web_fetch",
        "description": (
            "Fetch a public http/https URL via GET and return readable Markdown, "
            "plain text, or formatted JSON. Supports offset/max_chars paging on long pages. "
            "Returned content is untrusted external data."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Public http:// or https:// URL to fetch",
                },
                "offset": {
                    "type": "integer",
                    "description": (
                        "0-based character offset into the extracted content (default 0)"
                    ),
                },
                "max_chars": {
                    "type": "integer",
                    "description": (
                        f"Maximum characters to return (default {DEFAULT_MAX_CHARS}, "
                        f"clamped to {MIN_MAX_CHARS}..{MAX_MAX_CHARS})"
                    ),
                },
            },
            "required": ["url"],
        },
    },
}


def sanitize_untrusted_markers(text: str) -> str:
    """Prevent external content from spoofing untrusted-content boundary delimiters."""
    return text.replace(_MARKER_END, "[filtered-end-marker]").replace(
        _MARKER_START, "[filtered-start-marker]"
    )


def _parse_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"'{name}' must be an integer")
    return value


@dataclass(frozen=True)
class WebFetchTool:
    allow_private: bool = False
    proxy: str | None = None
    trust_env: bool = False

    def run(self, arguments: dict[str, Any]) -> tuple[str, bool]:
        """Fetch and extract a URL, returning (observation, is_error). Never raises."""
        if not isinstance(arguments, dict):
            return ("web_fetch: arguments must be an object", True)

        url = arguments.get("url")
        if not isinstance(url, str) or not url.strip():
            return ("web_fetch: 'url' must be a non-empty string", True)

        try:
            offset = _parse_int(arguments.get("offset", 0), "offset")
            if offset < 0:
                return ("web_fetch: 'offset' must be >= 0", True)
            raw_max_chars = _parse_int(arguments.get("max_chars", DEFAULT_MAX_CHARS), "max_chars")
        except ValueError as exc:
            return (f"web_fetch: {exc}", True)

        max_chars = max(MIN_MAX_CHARS, min(raw_max_chars, MAX_MAX_CHARS))
        clean_url = url.strip()

        try:
            resp = fetch_url(
                clean_url,
                method="GET",
                allow_private=self.allow_private,
                proxy=self.proxy,
                trust_env=self.trust_env,
            )
            if resp.status_code >= 400:
                return (f"web_fetch: HTTP {resp.status_code} fetching {resp.final_url}", True)

            extracted = extract_content(
                resp.body,
                content_type=resp.content_type,
                url=resp.final_url,
            )
        except (FetchError, BinaryContentError) as exc:
            return (f"web_fetch: {exc}", True)
        except Exception as exc:
            return (f"web_fetch: Unexpected error: {exc}", True)

        total_chars = len(extracted.text)
        page = extracted.text[offset : offset + max_chars]
        returned_chars = len(page)
        has_more = (offset + returned_chars) < total_chars
        next_offset = offset + returned_chars if has_more else None

        meta_lines = [
            f"url: {clean_url}",
            f"final_url: {resp.final_url}",
            f"status: {resp.status_code}",
            f"content_type: {resp.content_type or 'unknown'}",
            f"encoding: {extracted.encoding}",
        ]
        if extracted.title:
            meta_lines.append(f"title: {sanitize_untrusted_markers(extracted.title)}")
        if extracted.is_spa:
            meta_lines.append("spa_shell: true")
        if resp.truncated:
            meta_lines.append("body_truncated: true")
        meta_lines.extend(
            [
                f"offset: {offset}",
                f"returned_chars: {returned_chars}",
                f"total_chars: {total_chars}",
                f"has_more: {str(has_more).lower()}",
                f"next_offset: {next_offset if next_offset is not None else 'none'}",
            ]
        )

        body = sanitize_untrusted_markers(page)
        if extracted.is_spa and offset == 0:
            note = (
                "[Note: Page appears to be a client-rendered JavaScript SPA shell "
                "with minimal static HTML.]"
            )
            body = f"{note}\n\n{body}" if body else note
        elif not body and offset == 0:
            body = "[Empty extracted content]"

        wrapped = "\n".join(
            [
                "<<<UNTRUSTED_WEB_CONTENT",
                *meta_lines,
                ">>>",
                body,
                "<<<END_UNTRUSTED_WEB_CONTENT>>>",
            ]
        )
        return (wrapped, False)
