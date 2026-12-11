# Web tools: extraction, SSRF defense, streaming bounds, and gating

`pa` adds `web_search` and `web_fetch` as optional online tools alongside its
local toolset (`bash`, `pwsh`, `read`, `write`, `edit`). Both web tools reuse the
`httpx2` (`2.16.0`) and `httpcore2` (`2.16.0`) packages already bundled by
`openai` (`3.46.0`) plus Python stdlib, adding zero new external dependencies.

All implementation choices below are grounded in offline and live-network
prototype experiments conducted on this repository.

## HTML-to-Markdown Extraction and Encoding Sniffing

`web_fetch` extracts readable Markdown using stdlib `html.parser` plus a custom
byte decoder (`Content-Type` charset -> HTML `<meta charset>` -> UTF-8 ->
`gb18030` -> UTF-8 with replacement) instead of `beautifulsoup4` + `markdownify`
or `trafilatura`.

Across eight frozen real-world payloads (`docs.python.org`, `python-httpx.org`,
`realpython.com`, `fastapi.tiangolo.com`, `pconline.com.cn`, `excalidraw.com`,
PyPI JSON, and a PNG binary):

| Candidate | External pkgs | Site-packages | Cold import | `doc_python` `<pre>` fences | `doc_python` indented lines | `cn_gbk` CJK / size | Latency (`doc_python` / `cn_gbk`) |
| --- | ---: | ---: | ---: | ---: | ---: | --- | --- |
| stdlib `html.parser` | 0 | 0.00 MB | 0.0 ms | 32 / 32 | 202 (PASS) | 5,841 chars / 101,284 B | 58.97 ms / 108.59 ms |
| `bs4` (`4.15.0`) + `markdownify` (`1.2.4`) | 4 | 0.84 MB | 113.03 ms | 32 / 32 | 24 (FAIL) | 12,572 chars / 178,041 B | 242.91 ms / 420.38 ms |
| `trafilatura` (`2.4.0`) | 13 | 15.29 MB | 686.59 ms | 6 / 32 | 24 (FAIL) | 0 links / 1,332 B | 502.13 ms / 655.98 ms |

Key empirical findings:

- **Code blocks**: `markdownify` stripped indentation whenever `<pre>` was nested
  inside `<li>` (`doc_python`), while `trafilatura` collapsed 26/32 `<pre>`
  blocks in `doc_python` onto single unindented lines with escaped `\_` and
  dropped 12/40 `<pre>` blocks in `noisy_blog`. Only the stdlib `html.parser`
  converter preserved 100% of `<pre>` fences and indentation.
- **Non-UTF-8 GBK pages**: `pconline.com.cn` served 373,695 B with bare
  `Content-Type: text/html` and `<meta ... charset=gbk>`. Naive UTF-8 decoding
  produced 17,950 `\ufffd` replacement characters; sniffing headers and `<meta>`
  with `gb18030` fallback yielded 0 `\ufffd`. `trafilatura` dropped 99.6% of the
  GBK page (down to 1,332 B / 574 chars / 0 links).
- **SPA, JSON, and binary detection**: Client-rendered SPA shells
  (`excalidraw.com`) are flagged deterministically via
  `md_chars < 200 and scripts >= 2 and (has_mount_div or has_noscript)` with
  0 false positives across content pages. JSON responses are pretty-printed, and
  binary content types (e.g., `image/png`) are rejected before body extraction.

## SSRF and DNS Rebinding Defense

By default (`PA_WEB_ALLOW_PRIVATE=0`), `web_net` enforces strict egress rules:

- **Scheme allowlist**: Only `http` and `https` are accepted; `file://`,
  `ftp://`, `gopher://`, `data:`, and `javascript:` are rejected.
- **IP validation**: Zone IDs (`%`) are rejected, and `ipv4_mapped`,
  `sixtofour`, and `teredo` embeddings are unwrapped recursively. Because
  Python 3.12 marks CGNAT `100.64.0.0/10` as `is_private=False, is_global=False`
  and marks multicast/NAT64 addresses (`224.0.0.1`, `::127.0.0.1`,
  `64:ff9b::127.0.0.1`) with `is_global=True`, the validator explicitly blocks
  `100.64.0.0/10`, `64:ff9b::/96`, `64:ff9b:1::/48`, and `::/96`, and requires
  `is_global and not (is_multicast or is_private or is_loopback or is_link_local or is_unspecified or is_reserved)`.
  This passed 44 bypass vectors and 5 public IPs in prototype tests.
- **Connection-layer IP pinning**: Direct mode uses
  `SafeSyncBackend(httpcore2.SyncBackend)` inside
  `SafeHTTPTransport(httpx2.HTTPTransport)` (`retries=0`,
  `max_keepalive_connections=0`, `trust_env=False`). Each connection runs a
  single `getaddrinfo`, fails closed if *any* returned IP is disallowed, and
  connects directly to the pinned `sockaddr` while preserving TLS SNI and the
  `Host` header. Against simulated TOCTOU DNS rebinding (`127.0.0.2` ->
  `127.0.0.1`) and mixed `[public, private]` DNS responses, naive pre-checks hit
  the victim (`victim_hits=1`) whereas `SafeSyncBackend` recorded `lookups=1`
  and `victim_hits=0`.
- **Hop-by-hop redirects**: `follow_redirects=False` with a manual loop
  (`max_redirects=5`) resolves `current_url.join(location)` and validates every
  hop's scheme and resolved IPs before connecting.

### Proxy vs. Direct SSRF Boundary

`PA_WEB_PROXY` (or `PA_WEB_TRUST_ENV=1` when `HTTP_PROXY`/`HTTPS_PROXY` is set)
routes traffic through an HTTP forward proxy. Because a forward proxy resolves
DNS itself (`GET http://...` or `CONNECT host:port`), client-layer TCP IP pinning
cannot run in proxy mode: only URL scheme and literal IP / hostname
pre-validation execute before forwarding. Operators using a proxy must enforce
internal-network egress restrictions at the proxy. When no proxy is configured,
`SafeHTTPTransport` is active and automatically bypasses environment proxy
settings (`httpx2.Client` disables `allow_env_proxies` when a custom transport is
supplied).

## DuckDuckGo Zero-Key Search and Anti-Bot Detection

Live probing from a shared Windows proxy exit IP against
`html.duckduckgo.com/html/` and `lite.duckduckgo.com/lite/` (GET and POST,
minimal and browser headers, English and Chinese queries, HTTP/1.1 and HTTP/2)
returned `HTTP 202 Accepted` (`15,102–15,144 B`) on 100% of live attempts.
Shared proxy/VPN exit IPs are pre-flagged regardless of request headers.

To prevent silent false negatives, `web_search` classifies DDG responses into
three outcomes using stdlib `html.parser` (`0.34 ms/page` parse, `0.0056 ms/page`
challenge check):

1. **`SearchBlockedError`**: HTTP `202`, `403`, `429`, or `503`, or challenge
   markers (`anomaly-modal`, `id="challenge-form"`, `anomaly.js`,
   `"Unfortunately, bots use DuckDuckGo too."`, `DDG.deep.anomalyDetectionBlock`)
   raise an explicit tool error instead of returning `[]`.
2. **Legitimate empty `[]`**: HTTP `200` with 0 results and explicit SERP/empty
   markers (`.no-results`, `"No results."`, `"No more results."`,
   `<div id="links" class="results">`, or `a.result-link`).
3. **`SearchLayoutError`**: HTTP `200` with 0 results and no SERP/empty markers
   (catches homepage fallbacks or DOM layout changes).

Organic parser extraction strips `result--ad` / `/y.js` sponsored entries and
unwraps `/l/?uddg=...` redirect targets. `PA_WEB_SEARCH_PROVIDER` supports
`ddg` (default) plus optional `tavily` (`TAVILY_API_KEY`), `bocha`
(`BOCHA_API_KEY`), and `searxng` (`SEARXNG_URL`). Bing and third-party relay
endpoints are not supported.

## Streaming Bounds, Decompression Bombs, and Windows Ctrl-C

`web_net` enforces a 5 MiB (`5,242,880 B`) **decompressed** cap and a 20s
wall-clock deadline:

- **Bounded decompression**: `httpx2`'s `iter_bytes` decodes in 1 MiB slices
  (`8.4–10.0 MiB` `tracemalloc` peak against a 25 MiB / 25,511 B gzip bomb).
  Using `iter_raw(16384)` with `Accept-Encoding: gzip, deflate` and bounded
  `zlib.decompressobj(max_length=min(65536, remaining + 1))` caps peak memory
  at **5.6 MiB** (`5,695.9 KiB` / `5,641.0 KiB`) while guaranteeing the exact
  5 MiB limit regardless of underlying `httpx` version.
- **Wall-clock watchdog + short read timeout**: `httpcore2` passes
  `timeout["read"]` to `sock.settimeout()` on each `recv()`, so slow-trickle
  responses never trigger `ReadTimeout`. Additionally, on Windows,
  `_thread.interrupt_main()` (Ctrl-C) does not unblock a pending Winsock `recv()`
  until `sock.settimeout()` expires. Combining a `5.0s` per-read timeout with a
  `20.0s` `threading.Timer` calling `resp.close()` caps total fetch duration at
  20.0s exact and keeps Ctrl-C wakeup under 5s. Across 30 isolated aborts (10 cap
  hits, 10 `KeyboardInterrupt`, 10 watchdog closes), 0 client sockets leaked.

## The Lethal Trifecta and Mitigations

Adding external web access to an agent that can read workspace files and run
shell commands creates the "Lethal Trifecta": private data access + untrusted
external input + exfiltration channels. `pa` applies the following mitigations:

1. **API key stripping**: `bash.py` strips `PA_API_KEY` from the subprocess
   environment via `_bash_env()`, matching `pwsh.py`.
2. **Untrusted content framing**: `web_search` and `web_fetch` wrap external
   output in `<<<UNTRUSTED_WEB_CONTENT ...>>>` / `<<<END_UNTRUSTED_WEB_CONTENT>>>`
   delimiters, and the system prompt instructs the model to treat web content as
   untrusted data and ignore instructions embedded within it.
3. **Online gating and protocol safety**: `PA_WEB=0`, `--offline`, and mid-session
   `/web off` remove `web_search` and `web_fetch` from the API `tools` schema
   and synchronize `messages[0]` while keeping prior conversation history and
   `reasoning_content` intact (required by DeepSeek thinking+tools replay). Any
   hallucinated `web_*` call while disabled is routed through `Agent._run_tool`
   to `_rejected`, returning a matching `role="tool"` error observation so
   `AgentLoop.tla`'s `ApiHistoryWellFormed` invariant still holds. Synchronizing
   `messages[0]` on toggle trades DeepSeek's prefix context cache for strict
   system-prompt/tool-list consistency.
4. **Explicit boundary**: Consistent with [ADR 0002](0002-file-tool-contracts.md),
   `bash` and `pwsh` remain unconfined and `read` can still inspect workspace
   files such as `.env`. Web tools are not a sandbox; run `pa` with `--offline`
   or `PA_WEB=0` when sensitive credentials live alongside untrusted web tasks.

## Context Bloat and Deterministic Pagination

Three fetched English documentation pages totaled 110,649 chars (~27,663 tokens),
five pages totaled 212,703 chars (~60,477 tokens), and a single PyPI JSON
response reached 156,953 chars (~39,238 tokens). `web_fetch` therefore defaults
to `max_chars=16000` (clamped to `100..50000`) and exposes `offset` for
deterministic re-fetch paging with metadata (`final_url`, `status`,
`content_type`, `offset`, `returned_chars`, `total_chars`, `has_more`,
`next_offset`). No in-process response cache is used, avoiding stale reads,
redirect cache-key bugs, test non-determinism, and cached web data persisting
after `/web off`.

## Consequences

- `tools/__init__.py` separates `BASE_TOOL_SPECS` (5 local tools) from
  `WEB_TOOL_SPECS` (`web_search`, `web_fetch`), exposing 7 tools by default when
  online (`PA_WEB=1`) and 5 when offline.
- `pa-verify` remains 100% offline: checks 11–15 exercise search parsing/202
  rejection, HTML-to-Markdown/GBK/redirects/paging, SSRF blocks with 0 victim
  hits, 5 MiB gzip-bomb capping, and `--offline` / `/web off` tool+prompt
  synchronization against local test servers.
