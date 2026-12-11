"""Hermetic tests for HTML/JSON/binary extraction, charset sniffing, and SPA detection."""

from __future__ import annotations

import pytest

from personal_agent.tools.web_extract import (
    BinaryContentError,
    decode_html_bytes,
    extract_content,
    extract_markdown,
)


def test_decode_html_bytes_charset_meta_and_gbk_fallback() -> None:
    gbk_html = (
        "<html><head><meta http-equiv='Content-Type' content='text/html; charset=gbk'>"
        "<title>中文测试</title></head><body><p>太平洋电脑网</p></body></html>"
    ).encode("gbk")

    # 1. Sniffs <meta charset=gbk> when Content-Type lacks charset
    decoded_meta, enc_meta = decode_html_bytes(gbk_html, "text/html")
    assert enc_meta == "gb18030"
    assert "太平洋电脑网" in decoded_meta
    assert "\ufffd" not in decoded_meta

    # 2. Content-Type charset takes precedence
    decoded_ct, enc_ct = decode_html_bytes(gbk_html, "text/html; charset=gb2312")
    assert enc_ct == "gb18030"
    assert "中文测试" in decoded_ct

    # 3. Bare GB18030 bytes without meta tag still fall back cleanly to gb18030
    bare_gbk = "<p>中文编码回退测试</p>".encode("gb18030")
    decoded_fb, enc_fb = decode_html_bytes(bare_gbk, "text/html")
    assert enc_fb == "gb18030"
    assert "中文编码回退测试" in decoded_fb
    assert "\ufffd" not in decoded_fb

    # 4. UTF-8 BOM stripped
    utf8_bom = b"\xef\xbb\xbf<p>hello</p>"
    decoded_bom, enc_bom = decode_html_bytes(utf8_bom, "text/html")
    assert enc_bom == "utf-8"
    assert decoded_bom == "<p>hello</p>"


def test_extract_markdown_preserves_code_in_lists_links_and_skips_noise() -> None:
    html_doc = """<!doctype html>
    <html>
      <head>
        <title>Docs &amp; Guide</title>
        <meta name="description" content="test">
        <script>var secret = 1;</script>
        <style>.x { color: red; }</style>
      </head>
      <body>
        <header><nav><a href="/nav">Nav Link</a></nav></header>
        <aside>Sidebar junk</aside>
        <main>
          <h1>Async Guide<a class="headerlink" href="#async-guide">¶</a></h1>
          <div class="ad-slot">Buy now!</div>
          <div class="reading-time">2 min read</div>
          <p class="shadow-box">See <a href="/docs/api">API Docs</a> and <strong>ok</strong>.</p>
          <img src="/logo.png" alt="logo">
          <ol>
            <li>First step:
              <pre><code class="language-python"><span class="k">async def</span> say_after(delay):
    <span class="k">await</span> asyncio.sleep(delay)
    print(delay)</code></pre>
            </li>
            <li>Second step with <code>inline_code()</code>.</li>
          </ol>
          <form><input type="text" value="hidden"><button>Submit</button></form>
        </main>
        <footer>Copyright 2026</footer>
      </body>
    </html>"""

    title, md = extract_markdown(html_doc, base_url="https://example.com/guide/")

    assert title == "Docs & Guide"
    assert "Nav Link" not in md
    assert "Sidebar junk" not in md
    assert "Buy now!" not in md
    assert "Copyright 2026" not in md
    assert "var secret" not in md
    assert "Submit" not in md

    assert "# Async Guide" in md
    assert "2 min read" in md
    assert "[API Docs](https://example.com/docs/api)" in md
    assert "**ok**" in md
    assert "`inline_code()`" in md
    expected_code = (
        "```python\n"
        "async def say_after(delay):\n"
        "    await asyncio.sleep(delay)\n"
        "    print(delay)\n"
        "```"
    )
    assert expected_code in md


def test_extract_content_spa_json_and_binary() -> None:
    spa_html = b"""<!doctype html>
    <html><head><title>My App</title>
    <script src="/a.js"></script><script src="/b.js"></script></head>
    <body><div id="root"></div><noscript>Enable JS</noscript></body></html>"""
    spa = extract_content(
        spa_html, content_type="text/html; charset=utf-8", url="https://app.test/"
    )
    assert spa.kind == "html"
    assert spa.is_spa is True
    assert spa.title == "My App"

    json_raw = b'{"name":"pa","items":[1,2]}'
    js = extract_content(json_raw, content_type="application/json", url="https://api.test/info")
    assert js.kind == "json"
    assert '  "name": "pa"' in js.text

    with pytest.raises(BinaryContentError):
        extract_content(b"\x89PNG\r\n\x1a\n\x00\x00\x00", content_type="image/png")

    with pytest.raises(BinaryContentError):
        extract_content(b"abc\x00def", content_type="text/plain")
