# personal-agent

[![CI](https://github.com/naivezip/jyy-lab1/actions/workflows/ci.yml/badge.svg)](https://github.com/naivezip/jyy-lab1/actions/workflows/ci.yml)

A minimal personal agent for the terminal: a ReAct loop over DeepSeek's
OpenAI-compatible API, streamed over SSE, with `bash`, `pwsh`, workspace-confined
`read`, `write`, and `edit` tools, plus optional `web_search` and `web_fetch`.

## Requirements

Python 3.12 or newer, managed with [uv](https://docs.astral.sh/uv/).

## Install

```bash
uv sync
uv run pa --version
```

To put `pa` on your `PATH`:

```bash
uv tool install -e .
```

## Configure

Copy `.env.example` to `.env` in the directory where you run `pa`, or export the
variables yourself. Real environment variables take precedence over `.env`.

| Variable | Required | Default |
| --- | --- | --- |
| `PA_API_KEY` | yes | — |
| `PA_MODEL` | no | `deepseek-flash` |
| `PA_BASE_URL` | no | `https://api.deepseek.com` |
| `PA_MAX_STEPS` | no | `20` |
| `PA_WEB` | no | `1` (`0` disables `web_search` and `web_fetch`) |
| `PA_WEB_SEARCH_PROVIDER` | no | `ddg` (`ddg`, `tavily`, `bocha`, `searxng`) |
| `PA_WEB_ALLOW_PRIVATE` | no | `0` (`1` allows loopback/private/link-local IPs) |
| `PA_WEB_PROXY` | no | — (optional explicit proxy URL; direct IP pinning applies when unset) |
| `PA_WEB_TRUST_ENV` | no | `0` (`1` honors `HTTP_PROXY`/`HTTPS_PROXY`) |
| `TAVILY_API_KEY` | when `PA_WEB_SEARCH_PROVIDER=tavily` | — |
| `BOCHA_API_KEY` | when `PA_WEB_SEARCH_PROVIDER=bocha` | — |
| `SEARXNG_URL` | when `PA_WEB_SEARCH_PROVIDER=searxng` | — |

## Use

```bash
pa                          # interactive REPL
pa -p "explain this repo"   # one-shot, then exit
pa --model deepseek         # override the model for this run
pa --offline                # disable web_search and web_fetch for this run
```

Inside the REPL:

| Command | Effect |
| --- | --- |
| `/help` | list commands |
| `/new` | clear the conversation |
| `/status` | show model, workspace, web state, and cumulative token usage |
| `/model [NAME]` | show or switch the active model |
| `/reasoning [on\|off]` | toggle reasoning display |
| `/web [on\|off]` | show or toggle `web_search` and `web_fetch` mid-session |
| `/clear` | clear the screen and reprint the banner |
| `/exit` | leave (Ctrl-D also works) |

Every answer ends with the token usage of that turn.

## Verify

`pa-verify` executes the fifteen acceptance criteria in
[`docs/ACCEPTANCE.md`](docs/ACCEPTANCE.md) against the real `pa` CLI. It runs
entirely offline: every check starts a local fake SSE server (and local test HTTP
servers for web checks), uses a fresh temporary workspace, and injects a fake API
key, so no real key or network access is needed.

```bash
uv run pa-verify
uv run pa-verify --list
uv run pa-verify --only repl,tool-roundtrip --json
uv run pa-verify --only read-tool,write-tool,edit-tool,workspace-boundary --json
uv run pa-verify --only web-search,web-fetch,web-ssrf,web-bounds,web-offline --json
```

| Flag | Effect |
| --- | --- |
| `--list` | list check ids, criteria, and titles without running anything |
| `--only ID[,ID]` | run only the named checks; repeatable, results keep registry order |
| `--json` | emit one JSON report on stdout |
| `--timeout SECONDS` | per-process timeout (default 30, must be positive) |
| `--version` | print `pa-verify 0.1.0` and exit |
| `--help` | show usage and exit |

Exit codes: `0` when every selected check passes, `1` when any check fails,
`2` for a usage error.

## How it works

- The agent runs a ReAct loop: stream one model step, execute the requested
  `bash`, `pwsh`, `read`, `write`, `edit`, `web_search`, or `web_fetch` calls,
  feed the observations back, and repeat until the model stops calling tools or
  `PA_MAX_STEPS` is reached.
- Thinking is always enabled: requests send `reasoning_effort="high"` and
  `{"thinking": {"type": "enabled"}}`; `reasoning_content` is streamed dimmed and
  replayed on later turns.
- `bash` and `pwsh` run commands in the current working directory, return exit
  code, stdout, and stderr, and truncate output at 16,000 characters. Commands
  run without confirmation, so only run `pa` in directories you trust.
- `read` returns a `lines a-b of N` header plus six-width numbered lines and can
  page by a 1-based inclusive line range. `write` only creates new files;
  `edit` only replaces a line range in an existing file. All three resolve paths
  inside the workspace and reject escapes, including symlinks whose real target
  is outside.
- `web_search` queries the configured provider (`ddg` by default, or `tavily`,
  `bocha`, `searxng`) and surfaces explicit errors on anti-bot challenges (such as
  DuckDuckGo HTTP 202 blocks) rather than returning silent empty results.
- `web_fetch` fetches `http`/`https` pages with a 5 MiB decompressed cap and a
  20s wall-clock timeout, converts HTML to Markdown (preserving code blocks and
  GBK/GB18030 pages), and pages output via `offset` and `max_chars` (default
  16,000).

## Security and the Lethal Trifecta

Combining workspace file access, untrusted web content, and shell execution
forms the "Lethal Trifecta" (data access + prompt injection + exfiltration).
`pa` reduces exposure with the following controls, documented in
[`docs/adr/0003-web-tools.md`](docs/adr/0003-web-tools.md):

- **SSRF & DNS rebinding protection**: In direct mode (`PA_WEB_ALLOW_PRIVATE=0`,
  no proxy), `web_fetch` and `web_search` resolve DNS once per connection, reject
  private/loopback/link-local/CGNAT/mapped-IPv6 targets across every redirect
  hop, and pin the socket to the validated IP. When `PA_WEB_PROXY` or
  `PA_WEB_TRUST_ENV=1` is used, the forward proxy resolves DNS and client-side
  TCP pinning does not apply.
- **Untrusted content framing**: Web tool outputs are wrapped in
  `<<<UNTRUSTED_WEB_CONTENT>>>` delimiters, and the system prompt instructs the
  model to ignore instructions inside fetched pages.
- **Environment & gating**: Both `bash` and `pwsh` strip `PA_API_KEY` from child
  environments. Use `--offline`, `PA_WEB=0`, or `/web off` to remove web tools
  from the session entirely.
- **Not a sandbox**: `bash` and `pwsh` remain unconfined, and `read` can still
  access workspace files such as `.env`. Run `pa` offline when working with
  sensitive credentials alongside untrusted external inputs.

## Development

```bash
make ci
```

The suite is fully offline: a local fake SSE server exercises the real `openai`
SDK, and a PTY drives the REPL. No real API key is needed for tests.
