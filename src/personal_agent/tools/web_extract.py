"""Zero-dependency HTML-to-Markdown extractor, charset sniffer, and payload classifier."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin

SKIP_TAGS = frozenset(
    {
        "script",
        "style",
        "noscript",
        "svg",
        "template",
        "iframe",
        "canvas",
        "head",
        "nav",
        "header",
        "footer",
        "aside",
        "form",
        "button",
        "select",
        "textarea",
        "input",
        "dialog",
    }
)

BLOCK_TAGS = frozenset(
    {
        "p",
        "div",
        "section",
        "article",
        "main",
        "blockquote",
        "ul",
        "ol",
        "li",
        "tr",
        "table",
        "dt",
        "dd",
        "dl",
        "figure",
        "figcaption",
    }
)

HEADING_TAGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}

# HTML5 void elements never receive handle_endtag() in html.parser.
VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)

_AD_CLASS_RE = re.compile(
    r"(?:^|[-_])(ads?|advert|advertisement|sponsored|promo|cookie[-_]?(?:banner|notice)|headerlink)(?:$|[-_])"
)
_CHARSET_ALIASES = {"gb2312": "gb18030", "gbk": "gb18030", "gb_2312-80": "gb18030"}
_BINARY_EXACT_TYPES = frozenset(
    {
        "application/pdf",
        "application/octet-stream",
        "application/zip",
        "application/gzip",
        "application/x-gzip",
        "application/x-tar",
        "application/wasm",
    }
)
_BINARY_PREFIXES = ("image/", "audio/", "video/", "font/")


class BinaryContentError(ValueError):
    """Raised when fetched content is binary rather than readable text/HTML/JSON."""


@dataclass(frozen=True, slots=True)
class ExtractedContent:
    """Normalized extracted text and metadata for a fetched payload."""

    kind: str  # "html" | "json" | "text"
    title: str
    text: str
    encoding: str
    is_spa: bool = False


def decode_html_bytes(raw: bytes, content_type: str = "") -> tuple[str, str]:
    """Decode raw bytes using Content-Type charset -> <meta> sniff -> UTF-8 -> gb18030."""
    charset: str | None = None
    m_ct = re.search(r"charset\s*=\s*['\"]?([a-zA-Z0-9._-]+)", content_type, re.I)
    if m_ct:
        charset = m_ct.group(1).strip().lower()

    if not charset:
        head = raw[:8192].decode("ascii", errors="ignore")
        m_meta = re.search(
            r"<meta[^>]+charset\s*=\s*['\"]?\s*([a-zA-Z0-9._-]+)",
            head,
            re.I,
        )
        if m_meta:
            charset = m_meta.group(1).strip().lower()

    candidates: list[str] = []
    if charset:
        candidates.append(_CHARSET_ALIASES.get(charset, charset))
    for fb in ("utf-8", "gb18030", "cp1252"):
        if fb not in candidates:
            candidates.append(fb)

    for enc in candidates:
        try:
            decoded = raw.decode(enc, errors="strict")
            if enc == "utf-8" and decoded.startswith("\ufeff"):
                decoded = decoded.lstrip("\ufeff")
            return decoded, enc
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8(replace)"


def detect_payload_kind(raw: bytes, content_type: str = "") -> str:
    """Classify payload as 'json', 'binary', 'html', or 'text'."""
    ct = content_type.split(";")[0].strip().lower()
    if ct == "application/json" or ct.endswith("+json"):
        return "json"
    if ct.startswith(_BINARY_PREFIXES) or ct in _BINARY_EXACT_TYPES:
        return "binary"
    if b"\x00" in raw[:4096]:
        return "binary"
    if "html" in ct or "xml" in ct:
        return "html"
    if not ct:
        head = raw[:1024].lstrip().lower()
        if head.startswith((b"{", b"[")):
            return "json"
        if b"<html" in head or b"<!doctype" in head or b"<body" in head:
            return "html"
    return "html" if not ct else "text"


def detect_spa_shell(html_text: str, extracted_md: str, raw_bytes: int) -> bool:
    """Detect client-rendered JS SPA shells that contain minimal static HTML content."""
    scripts = len(re.findall(r"<script[\s>]", html_text, re.I))
    has_noscript = "<noscript" in html_text.lower()
    has_mount = bool(re.search(r'<div[^>]+id=["\'](?:root|app|__next)["\']', html_text, re.I))
    md_chars = len(extracted_md.strip())
    return (md_chars < 200 and scripts >= 2 and (has_mount or has_noscript)) or (
        raw_bytes < 30_000 and md_chars < 120 and scripts >= 3
    )


def _is_skippable_element(tag: str, attrs_d: dict[str, str]) -> bool:
    if tag in SKIP_TAGS:
        return True
    if attrs_d.get("aria-hidden", "").lower() == "true" or "hidden" in attrs_d:
        return True
    style = attrs_d.get("style", "").replace(" ", "").lower()
    if "display:none" in style or "visibility:hidden" in style:
        return True
    cls = attrs_d.get("class", "").lower()
    if cls:
        for token in cls.split():
            if _AD_CLASS_RE.search(token):
                return True
    return False


class _MarkdownExtractor(HTMLParser):
    """Stdlib HTMLParser converting main HTML content into clean Markdown."""

    def __init__(self, base_url: str = "", prefer_main: bool = True) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.prefer_main = prefer_main

        self._title_parts: list[str] = []
        self._in_title = False
        self._title_done = False

        self._skip_stack: list[str] = []
        self._in_pre = False
        self._in_code = False
        self._pre_lang = ""
        self._pre_buf: list[str] = []

        self._list_stack: list[tuple[str, int]] = []
        self._blockquote_depth = 0

        self._link_href: str | None = None
        self._link_buf: list[str] = []
        self._in_link = False

        self._heading_level = 0
        self._heading_buf: list[str] = []

        self._in_row = False
        self._row_cells: list[str] = []
        self._in_cell = False
        self._cell_buf: list[str] = []

        self._out: list[str] = []
        self._main_stack: list[str] = []
        self._main_chunks: list[str] = []
        self._has_main = False

    def _emit(self, text: str) -> None:
        if self._in_pre:
            self._pre_buf.append(text)
        elif self._in_link:
            self._link_buf.append(text)
        elif self._heading_level:
            self._heading_buf.append(text)
        elif self._in_cell:
            self._cell_buf.append(text)
        else:
            self._out.append(text)
            if self._main_stack:
                self._main_chunks.append(text)

    @staticmethod
    def _detect_code_lang(attrs_dict: dict[str, str]) -> str:
        cls = attrs_dict.get("class", "")
        m = re.search(r"(?:language|lang|highlight)-([a-zA-Z0-9_+-]+)", cls)
        return m.group(1) if m else ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attrs_d = {k.lower(): (v or "") for k, v in attrs}

        if tag == "title" and not self._title_done:
            self._in_title = True

        if self._skip_stack:
            if tag not in VOID_TAGS:
                self._skip_stack.append(tag)
            return

        if _is_skippable_element(tag, attrs_d):
            if tag not in VOID_TAGS:
                self._skip_stack.append(tag)
            return

        if tag in ("main", "article") or attrs_d.get("role") == "main":
            if not self._main_stack:
                self._has_main = True
            self._main_stack.append(tag)
        elif self._main_stack and tag not in VOID_TAGS:
            self._main_stack.append(tag)

        if self._in_pre:
            if tag == "code" and not self._pre_lang:
                self._pre_lang = self._detect_code_lang(attrs_d)
            if tag == "br":
                self._pre_buf.append("\n")
            return

        if tag == "pre":
            self._in_pre = True
            self._pre_lang = self._detect_code_lang(attrs_d)
            self._pre_buf = []
            return

        if tag == "code":
            self._in_code = True
            self._emit("`")
            return

        if tag in HEADING_TAGS:
            self._emit("\n\n")
            self._heading_level = HEADING_TAGS[tag]
            self._heading_buf = []
            return

        if tag == "a":
            href = attrs_d.get("href", "").strip()
            if href and not href.startswith(("#", "javascript:", "mailto:")):
                abs_url = urljoin(self.base_url, href) if self.base_url else href
                self._in_link = True
                self._link_href = abs_url
                self._link_buf = []
            return

        if tag in ("ul", "ol"):
            self._emit("\n")
            self._list_stack.append((tag, 0))
            return

        if tag == "li":
            indent = "  " * max(0, len(self._list_stack) - 1)
            if self._list_stack:
                kind, cnt = self._list_stack[-1]
                cnt += 1
                self._list_stack[-1] = (kind, cnt)
                bullet = f"{cnt}. " if kind == "ol" else "- "
            else:
                bullet = "- "
            self._emit(f"\n{indent}{bullet}")
            return

        if tag == "blockquote":
            self._blockquote_depth += 1
            self._emit("\n\n> ")
            return

        if tag == "tr":
            self._in_row = True
            self._row_cells = []
            return

        if tag in ("td", "th") and self._in_row:
            self._in_cell = True
            self._cell_buf = []
            return

        if tag == "br":
            self._emit("\n")
        elif tag == "hr":
            self._emit("\n\n---\n\n")
        elif tag in ("strong", "b"):
            self._emit("**")
        elif tag in ("em", "i"):
            self._emit("*")
        elif tag in BLOCK_TAGS:
            self._emit("\n\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title" and self._in_title:
            self._in_title = False
            self._title_done = True

        if self._skip_stack:
            if tag in self._skip_stack:
                while self._skip_stack:
                    if self._skip_stack.pop() == tag:
                        break
            return

        if self._main_stack and tag in self._main_stack:
            while self._main_stack:
                if self._main_stack.pop() == tag:
                    break

        if tag == "pre" and self._in_pre:
            code_text = "".join(self._pre_buf).strip("\n")
            lang = self._pre_lang
            self._in_pre = False
            self._pre_lang = ""
            self._pre_buf = []
            if code_text.strip():
                self._emit(f"\n\n```{lang}\n{code_text}\n```\n\n")
            return

        if self._in_pre:
            return

        if tag == "code" and self._in_code:
            self._in_code = False
            self._emit("`")
            return

        if tag in HEADING_TAGS and self._heading_level:
            text = " ".join("".join(self._heading_buf).split()).rstrip("¶# ")
            lvl = self._heading_level
            self._heading_level = 0
            self._heading_buf = []
            if text:
                self._emit(f"\n\n{'#' * lvl} {text}\n\n")
            return

        if tag == "a" and self._in_link:
            text = " ".join("".join(self._link_buf).split())
            href = self._link_href or ""
            self._in_link = False
            self._link_href = None
            self._link_buf = []
            if text and href:
                self._emit(f"[{text}]({href})")
            elif text:
                self._emit(text)
            return

        if tag in ("ul", "ol") and self._list_stack:
            self._list_stack.pop()
            self._emit("\n")
            return

        if tag == "blockquote" and self._blockquote_depth > 0:
            self._blockquote_depth -= 1
            self._emit("\n\n")
            return

        if tag in ("td", "th") and self._in_cell:
            cell = " ".join("".join(self._cell_buf).split())
            self._row_cells.append(cell)
            self._in_cell = False
            self._cell_buf = []
            return

        if tag == "tr" and self._in_row:
            if any(self._row_cells):
                self._emit("\n| " + " | ".join(self._row_cells) + " |")
            self._in_row = False
            self._row_cells = []
            return

        if tag in ("strong", "b"):
            self._emit("**")
        elif tag in ("em", "i"):
            self._emit("*")
        elif tag in BLOCK_TAGS:
            self._emit("\n\n")

    def handle_data(self, data: str) -> None:
        if self._in_title and not self._title_done:
            self._title_parts.append(data)
        if self._skip_stack:
            return
        if self._in_pre:
            self._pre_buf.append(data)
            return
        if not data:
            return
        collapsed = re.sub(r"[ \t\r\n]+", " ", data)
        if collapsed == " " and (
            (self._out and self._out[-1].endswith(("\n", " ")))
            or self._heading_level
            or self._in_link
        ):
            if self._out and self._out[-1].endswith("\n"):
                return
        self._emit(collapsed)

    @property
    def title(self) -> str:
        return " ".join("".join(self._title_parts).split())

    def get_markdown(self) -> str:
        if self.prefer_main and self._has_main:
            main_text = self._clean("".join(self._main_chunks))
            if len(main_text) >= 200:
                return main_text
        return self._clean("".join(self._out))

    @staticmethod
    def _clean(raw: str) -> str:
        lines = [line.rstrip() for line in raw.splitlines()]
        out_lines: list[str] = []
        in_fence = False
        blank_run = 0
        for line in lines:
            if line.startswith("```"):
                in_fence = not in_fence
                blank_run = 0
                out_lines.append(line)
                continue
            if in_fence:
                out_lines.append(line)
                continue
            stripped = line.strip()
            if not stripped:
                blank_run += 1
                if blank_run <= 1:
                    out_lines.append("")
            else:
                blank_run = 0
                out_lines.append(stripped)
        return "\n".join(out_lines).strip()


def extract_markdown(html_text: str, base_url: str = "") -> tuple[str, str]:
    """Extract (title, markdown) from decoded HTML text."""
    parser = _MarkdownExtractor(base_url=base_url, prefer_main=True)
    parser.feed(html_text)
    parser.close()
    return parser.title, parser.get_markdown()


def extract_content(raw: bytes, content_type: str = "", url: str = "") -> ExtractedContent:
    """Decode and extract HTML/JSON/text payloads; raise BinaryContentError for binary data."""
    kind = detect_payload_kind(raw, content_type)
    if kind == "binary":
        ct = content_type.split(";")[0].strip() or "application/octet-stream"
        raise BinaryContentError(f"Binary content rejected ({ct}, {len(raw)} bytes)")

    decoded, encoding = decode_html_bytes(raw, content_type)
    if kind == "json":
        try:
            obj = json.loads(decoded)
            pretty = json.dumps(obj, indent=2, ensure_ascii=False)
        except json.JSONDecodeError:
            pretty = decoded
        return ExtractedContent(kind="json", title="", text=pretty, encoding=encoding)

    if kind == "text":
        return ExtractedContent(kind="text", title="", text=decoded, encoding=encoding)

    title, md = extract_markdown(decoded, base_url=url)
    is_spa = detect_spa_shell(decoded, md, len(raw))
    return ExtractedContent(
        kind="html",
        title=title,
        text=md,
        encoding=encoding,
        is_spa=is_spa,
    )
