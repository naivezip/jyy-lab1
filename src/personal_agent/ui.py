"""Terminal rendering, styling, and interactive UI helpers for `pa`."""

from __future__ import annotations

import os
import shutil
import sys
import threading
import time
from dataclasses import dataclass
from typing import TextIO

from . import __version__
from .agent import ToolEnd, ToolStart
from .config import Config
from .llm import StepEnd, Usage
from .tools import get_tool_specs

_WIN_STD_OUTPUT_HANDLE = -11
_WIN_STD_ERROR_HANDLE = -12
_WIN_ENABLE_VT_PROCESSING = 0x0004


def enable_windows_ansi() -> None:
    """Enable ANSI virtual terminal processing on Windows consoles when available."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        for handle_id in (_WIN_STD_OUTPUT_HANDLE, _WIN_STD_ERROR_HANDLE):
            handle = kernel32.GetStdHandle(handle_id)
            if not handle or handle == -1:
                continue
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | _WIN_ENABLE_VT_PROCESSING)
    except Exception:  # noqa: BLE001 - best-effort terminal capability setup
        pass


def supports_color(stream: TextIO) -> bool:
    """Return True when ANSI styling should be emitted to *stream*."""
    if os.environ.get("NO_COLOR"):
        return False
    force = os.environ.get("FORCE_COLOR", "").strip()
    if force and force != "0":
        return True
    if os.environ.get("TERM", "").lower() == "dumb":
        return False
    isatty = getattr(stream, "isatty", None)
    return bool(isatty and isatty())


def supports_unicode(stream: TextIO) -> bool:
    """Return True when *stream* can encode box-drawing and status symbols."""
    encoding = getattr(stream, "encoding", None) or "utf-8"
    try:
        "╭─│╰◆▸✓✗›⠋·".encode(encoding)
    except (LookupError, UnicodeEncodeError):
        return False
    return True


def terminal_width(default: int = 72) -> int:
    """Return a clamped terminal width suitable for banners and rules."""
    cols = shutil.get_terminal_size((default, 24)).columns
    return max(52, min(cols, 88))


@dataclass(frozen=True)
class Symbols:
    top_left: str
    bottom_left: str
    horiz: str
    vert: str
    prompt: str
    continuation: str
    reasoning: str
    tool: str
    ok: str
    err: str
    notice: str
    dot: str
    spinner: tuple[str, ...]


UNICODE_SYMBOLS = Symbols(
    top_left="╭",
    bottom_left="╰",
    horiz="─",
    vert="│",
    prompt="›",
    continuation="·",
    reasoning="◆",
    tool="▸",
    ok="✓",
    err="✗",
    notice="!",
    dot="·",
    spinner=("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"),
)

ASCII_SYMBOLS = Symbols(
    top_left="+",
    bottom_left="+",
    horiz="-",
    vert="|",
    prompt=">",
    continuation=".",
    reasoning="*",
    tool=">",
    ok="ok",
    err="err",
    notice="!",
    dot="|",
    spinner=("|", "/", "-", "\\"),
)


class Theme:
    """Lightweight ANSI styling helper that degrades cleanly when color is off."""

    def __init__(self, color: bool, unicode_ok: bool) -> None:
        self.color = color
        self.symbols = UNICODE_SYMBOLS if unicode_ok else ASCII_SYMBOLS

    def _wrap(self, code: str, text: str) -> str:
        if not self.color or not text:
            return text
        return f"\x1b[{code}m{text}\x1b[0m"

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def dim(self, text: str) -> str:
        return self._wrap("2", text)

    def muted(self, text: str) -> str:
        return self._wrap("90", text)

    def muted_italic(self, text: str) -> str:
        return self._wrap("90;3", text)

    def cyan(self, text: str) -> str:
        return self._wrap("36", text)

    def bold_cyan(self, text: str) -> str:
        return self._wrap("1;36", text)

    def green(self, text: str) -> str:
        return self._wrap("32", text)

    def yellow(self, text: str) -> str:
        return self._wrap("33", text)

    def red(self, text: str) -> str:
        return self._wrap("31", text)

    def bold_red(self, text: str) -> str:
        return self._wrap("1;31", text)

    def code(self, text: str) -> str:
        return self._wrap("33", text)


class Spinner:
    """Thread-safe, delayed terminal spinner that erases itself cleanly."""

    def __init__(
        self,
        stream: TextIO,
        theme: Theme,
        lock: threading.Lock,
        *,
        delay: float = 0.12,
        interval: float = 0.09,
    ) -> None:
        self._stream = stream
        self._theme = theme
        self._lock = lock
        self._delay = delay
        self._interval = interval
        self._stop_event: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self._active = False
        self._drawn = False
        self._label = ""
        self._started = 0.0

    def start(self, label: str) -> None:
        if not self._theme.color:
            return
        self.stop()
        with self._lock:
            self._label = label
            self._started = time.monotonic()
            self._drawn = False
            self._active = True
            stop_event = threading.Event()
            self._stop_event = stop_event
            thread = threading.Thread(
                target=self._run,
                args=(stop_event,),
                name="pa-spinner",
                daemon=True,
            )
            self._thread = thread
            thread.start()

    def stop(self) -> None:
        with self._lock:
            stop_event = self._stop_event
            thread = self._thread
            self._stop_event = None
            self._thread = None
            self._active = False
            if stop_event is not None:
                stop_event.set()
            if self._drawn:
                self._clear_locked()
                self._drawn = False
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.3)

    def _run(self, stop_event: threading.Event) -> None:
        if stop_event.wait(self._delay):
            return
        frames = self._theme.symbols.spinner
        index = 0
        while not stop_event.is_set():
            with self._lock:
                if stop_event.is_set() or not self._active:
                    return
                elapsed = time.monotonic() - self._started
                frame = self._theme.cyan(frames[index % len(frames)])
                suffix = f" ({elapsed:.1f}s)" if elapsed >= 1.0 else ""
                label = self._theme.muted(f"{self._label}{suffix}")
                self._stream.write(f"\r\x1b[2K  {frame} {label}")
                self._stream.flush()
                self._drawn = True
            index += 1
            if stop_event.wait(self._interval):
                return

    def _clear_locked(self) -> None:
        self._stream.write("\r\x1b[2K")
        self._stream.flush()


@dataclass
class SessionStats:
    """Cumulative REPL counters for the current conversation."""

    turns: int = 0
    usage: Usage = Usage()

    def record(self, usage: Usage) -> None:
        self.turns += 1
        self.usage = self.usage + usage

    def reset(self) -> None:
        self.turns = 0
        self.usage = Usage()


def format_banner(config: Config, cwd: str, theme: Theme) -> str:
    """Render the startup header card.

    Preserves the contract checked by tests and `pa-verify`:
    contains `pa <version>`, `<model>`, `<cwd>`, followed by `Type /help for commands.`.
    """
    sym = theme.symbols
    width = terminal_width()
    title = f"pa {__version__}"
    rule_len = max(6, width - len(title) - 4)
    tool_names = [
        str((spec.get("function") or {}).get("name", ""))
        for spec in get_tool_specs(config.web_enabled)
        if isinstance(spec, dict)
    ]
    tools_text = f" {sym.dot} ".join(name for name in tool_names if name)
    web_state = (
        theme.green(f"on ({config.web_search_provider})")
        if config.web_enabled
        else theme.yellow("off")
    )

    top = (
        f"{theme.muted(f'{sym.top_left}{sym.horiz} ')}"
        f"{theme.bold_cyan(title)}"
        f"{theme.muted(f' {sym.horiz * rule_len}')}"
    )
    bar = theme.muted(sym.vert)
    bottom = theme.muted(f"{sym.bottom_left}{sym.horiz * (width - 1)}")

    def row(label: str, value: str) -> str:
        return f"{bar}  {theme.muted(f'{label:<10}')} {value}"

    hint_tail = f"  {sym.dot}  Ctrl-C interrupts  {sym.dot}  Ctrl-D exits"
    lines = [
        top,
        row("model", theme.bold(config.model)),
        row("workspace", cwd),
        row("web", web_state),
        row("tools", theme.dim(tools_text)),
        bottom,
        f"{theme.muted('Type /help for commands.')}{theme.dim(hint_tail)}",
    ]
    return "\n".join(lines)


def format_help(theme: Theme) -> str:
    """Render the /help command summary."""
    commands = (
        ("/help", "show this help"),
        ("/new", "clear the conversation"),
        ("/status", "show model, workspace, and token totals"),
        ("/model [NAME]", "show or switch the active model"),
        ("/reasoning [on|off]", "toggle reasoning display"),
        ("/web [on|off]", "toggle web search and fetch"),
        ("/clear", "clear the screen"),
        ("/exit", "leave (Ctrl-D also works)"),
    )
    lines = [theme.bold("Commands:")]
    for cmd, desc in commands:
        lines.append(f"  {theme.cyan(f'{cmd:<20}')} {desc}")
    lines.append("")
    lines.append(
        theme.muted(
            "Tips: end a line with \\ for multi-line input; press Ctrl-C to interrupt a turn."
        )
    )
    return "\n".join(lines)


def format_status(
    config: Config,
    cwd: str,
    history_len: int,
    stats: SessionStats,
    show_reasoning: bool,
    theme: Theme,
) -> str:
    """Render the /status summary."""
    sym = theme.symbols
    bar = theme.muted(sym.vert)
    messages = max(0, history_len - 1)
    reasoning_state = theme.green("on") if show_reasoning else theme.yellow("off")
    web_state = (
        theme.green(f"on ({config.web_search_provider})")
        if config.web_enabled
        else theme.yellow("off")
    )
    total_tokens = stats.usage.input_tokens + stats.usage.output_tokens
    rows = [
        ("model", theme.bold(config.model)),
        ("workspace", cwd),
        ("base_url", theme.dim(config.base_url)),
        ("max_steps", str(config.max_steps)),
        ("web", web_state),
        ("reasoning", reasoning_state),
        ("turns", f"{stats.turns} ({messages} messages)"),
        (
            "tokens",
            f"input={stats.usage.input_tokens} output={stats.usage.output_tokens} "
            f"(total={total_tokens})",
        ),
    ]
    return "\n".join(f"{bar}  {theme.muted(f'{k:<10}')} {v}" for k, v in rows)


def format_prompt(
    theme: Theme, *, continuation: bool = False, readline_active: bool = False
) -> str:
    """Build the interactive input prompt, wrapping ANSI codes for readline when active."""
    sym = theme.symbols
    if continuation:
        glyph = sym.continuation
        if not theme.color:
            return f"{glyph} "
        code_on, code_off = "\x1b[2m", "\x1b[0m"
    else:
        glyph = sym.prompt
        if not theme.color:
            return f"\n{glyph} "
        code_on, code_off = "\x1b[1;36m", "\x1b[0m"

    if readline_active:
        styled = f"\x01{code_on}\x02{glyph}\x01{code_off}\x02"
    else:
        styled = f"{code_on}{glyph}{code_off}"
    return f"{styled} " if continuation else f"\n{styled} "


def _format_tool_target(event: ToolStart) -> tuple[str, str]:
    """Return (badge, detail) for a tool invocation."""
    args = event.arguments
    if event.name == "bash":
        return "$", str(args.get("command", ""))
    if event.name == "pwsh":
        return "PS>", str(args.get("command", ""))
    if event.name in {"read", "edit"}:
        path = str(args.get("path", ""))
        start = args.get("start")
        end = args.get("end")
        if start is not None and end is not None:
            return event.name, f"{path} (lines {start}-{end})"
        if start is not None:
            return event.name, f"{path} (from line {start})"
        if end is not None:
            return event.name, f"{path} (through line {end})"
        return event.name, path
    if event.name == "write":
        path = str(args.get("path", ""))
        content = args.get("content")
        if isinstance(content, str):
            line_count = content.count("\n") + (0 if content.endswith("\n") or not content else 1)
            return event.name, f"{path} ({line_count} lines)"
        return event.name, path
    if event.name == "web_search":
        return event.name, str(args.get("query", ""))
    if event.name == "web_fetch":
        url = str(args.get("url", ""))
        offset = args.get("offset")
        if offset is not None:
            return event.name, f"{url} (offset={offset})"
        return event.name, url
    path = args.get("path")
    if path is not None:
        return event.name, str(path)
    return event.name, ""


class Renderer:
    """Write streamed agent events to the terminal with clear visual hierarchy."""

    def __init__(
        self,
        stream: TextIO | None = None,
        *,
        color: bool | None = None,
        show_reasoning: bool = True,
        enable_spinner: bool = True,
    ) -> None:
        self._stream = stream or sys.stdout
        self._color = supports_color(self._stream) if color is None else color
        self._unicode = supports_unicode(self._stream)
        self.theme = Theme(self._color, self._unicode)
        self.show_reasoning = show_reasoning

        self._lock = threading.Lock()
        self._spinner = (
            Spinner(self._stream, self.theme, self._lock)
            if enable_spinner and self._color
            else None
        )

        self._reasoning = False
        self._reasoning_hidden_chars = 0
        self._reasoning_at_line_start = True
        self._line_open = False
        self._had_block = False

        # Minimal zero-latency streaming markdown state (TTY only).
        self._text_at_line_start = True
        self._in_code_block = False
        self._style_open = False
        self._fence_buf = ""

        # Turn / tool telemetry.
        self._turn_started: float | None = None
        self._steps = 0
        self._tool_started: dict[str, float] = {}

    def start_turn(self) -> None:
        """Mark the start of a user turn and show an activity indicator on TTY."""
        self._turn_started = time.monotonic()
        self._steps = 0
        self._tool_started.clear()
        self._had_block = False
        self._reset_text_style_state()
        if self._spinner is not None:
            self._spinner.start("Thinking...")

    def text(self, text: str) -> None:
        self._stop_spinner()
        with self._lock:
            if self._reasoning:
                self._close_reasoning_locked()
                if self._color:
                    self._write_locked("\n")
            elif self._had_block and not self._line_open and self._color:
                self._write_locked("\n")
            self._had_block = False

            if not self._color:
                self._write_locked(text)
                self._line_open = not text.endswith("\n")
                return

            self._write_styled_text_locked(text)

    def reasoning(self, text: str) -> None:
        self._stop_spinner()
        with self._lock:
            if not self.show_reasoning:
                self._reasoning = True
                self._reasoning_hidden_chars += len(text)
                return

            if not self._reasoning:
                if self._line_open:
                    self._write_locked("\n")
                    self._line_open = False
                if self._color:
                    if self._had_block:
                        self._write_locked("\n")
                    marker = self.theme.symbols.reasoning
                    self._write_locked(f"  {self.theme.muted(f'{marker} Reasoning')}\n")
                    self._reasoning_at_line_start = True
                self._reasoning = True

            if not self._color:
                self._write_locked(text)
                self._line_open = not text.endswith("\n")
                return

            gutter = self.theme.muted(f"  {self.theme.symbols.vert} ")
            parts: list[str] = []
            for piece in text.splitlines(keepends=True):
                if self._reasoning_at_line_start:
                    parts.append(gutter)
                if piece.endswith("\n"):
                    body = piece[:-1]
                    if body:
                        parts.append(self.theme.muted_italic(body))
                    parts.append("\n")
                    self._reasoning_at_line_start = True
                else:
                    parts.append(self.theme.muted_italic(piece))
                    self._reasoning_at_line_start = False
            self._write_locked("".join(parts))
            self._line_open = not self._reasoning_at_line_start

    def notice(self, text: str) -> None:
        self._stop_spinner()
        with self._lock:
            self._end_line_locked()
            if self._color:
                badge = self.theme.yellow(self.theme.symbols.notice)
                self._write_locked(f"  {badge} {self.theme.yellow(f'[{text}]')}\n")
            else:
                self._write_locked(f"[{text}]\n")
            self._had_block = True

    def tool_start(self, event: ToolStart) -> None:
        self._stop_spinner()
        with self._lock:
            self._end_line_locked()
            self._tool_started[event.call_id] = time.monotonic()
            badge, detail = _format_tool_target(event)
            if self._color:
                marker = self.theme.cyan(self.theme.symbols.tool)
                styled_badge = self.theme.bold_cyan(badge)
                line = (
                    f"  {marker} {styled_badge} {detail}\n"
                    if detail
                    else f"  {marker} {styled_badge}\n"
                )
                self._write_locked(line)
            else:
                if event.name == "bash":
                    self._write_locked(f"$ {event.arguments.get('command', '')}\n")
                elif event.name == "pwsh":
                    self._write_locked(f"PS> {event.arguments.get('command', '')}\n")
                elif event.name in {"web_search", "web_fetch"}:
                    self._write_locked(f"{badge} {detail}\n" if detail else f"{badge}\n")
                else:
                    path = event.arguments.get("path", "")
                    self._write_locked(f"{event.name} {path}\n")
            self._had_block = True
        if self._spinner is not None:
            self._spinner.start(f"Running {event.name}...")

    def tool_end(self, event: ToolEnd) -> None:
        self._stop_spinner()
        with self._lock:
            started = self._tool_started.pop(event.call_id, None)
            elapsed_text = ""
            if started is not None and self._color:
                elapsed = time.monotonic() - started
                elapsed_text = f" {self.theme.muted(f'({elapsed:.2f}s)')}"

            first_line = event.content.splitlines()[0] if event.content else "no output"
            prefix = f"{event.name}: "
            if first_line.startswith(prefix):
                first_line = first_line[len(prefix) :]
            summary = f"[{event.name}: {first_line}]"

            if self._color:
                if event.is_error:
                    icon = self.theme.red(self.theme.symbols.err)
                    body = self.theme.red(summary)
                else:
                    icon = self.theme.green(self.theme.symbols.ok)
                    body = self.theme.dim(summary)
                self._write_locked(f"  {icon} {body}{elapsed_text}\n")
            else:
                self._write_locked(f"{summary}\n")
            self._had_block = True
        if self._spinner is not None:
            self._spinner.start("Thinking...")

    def step_end(self, _event: StepEnd) -> None:
        self._stop_spinner()
        with self._lock:
            self._steps += 1
            self._end_line_locked()

    def usage(self, usage: Usage) -> None:
        self._stop_spinner()
        with self._lock:
            self._end_line_locked()
            core = f"[tokens] input={usage.input_tokens} output={usage.output_tokens}"
            if self._color:
                dot = self.theme.symbols.dot
                extras: list[str] = []
                if self._steps > 0:
                    noun = "step" if self._steps == 1 else "steps"
                    extras.append(f"{self._steps} {noun}")
                if self._turn_started is not None:
                    elapsed = time.monotonic() - self._turn_started
                    extras.append(f"{elapsed:.1f}s")
                line = f"{core} {dot} {f' {dot} '.join(extras)}" if extras else core
                self._write_locked(f"{self.theme.dim(line)}\n")
            else:
                self._write_locked(f"{core}\n")
            self._turn_started = None

    def end_turn(self) -> None:
        self._stop_spinner()
        with self._lock:
            self._end_line_locked()
            self._turn_started = None

    def _stop_spinner(self) -> None:
        if self._spinner is not None:
            self._spinner.stop()

    def _reset_text_style_state(self) -> None:
        self._text_at_line_start = True
        self._in_code_block = False
        self._style_open = False
        self._fence_buf = ""

    def _flush_fence_buf_locked(self) -> None:
        if not self._fence_buf:
            return
        buf = self._fence_buf
        self._fence_buf = ""
        if self._in_code_block:
            self._write_locked(f"\x1b[33m{buf}")
            self._style_open = True
        else:
            self._write_locked(buf)
        self._line_open = True

    def _write_styled_text_locked(self, text: str) -> None:
        out: list[str] = []
        for ch in text:
            if self._text_at_line_start:
                if ch == "`" and len(self._fence_buf) < 3:
                    self._fence_buf += ch
                    if self._fence_buf == "```":
                        self._fence_buf = ""
                        self._in_code_block = not self._in_code_block
                        self._text_at_line_start = False
                        self._style_open = True
                        out.append("\x1b[90m```")
                        self._line_open = True
                    continue
                if self._fence_buf:
                    if self._in_code_block:
                        self._style_open = True
                        out.append(f"\x1b[33m{self._fence_buf}")
                    else:
                        out.append(self._fence_buf)
                    self._fence_buf = ""
                    self._text_at_line_start = False
                else:
                    if ch == "\n":
                        out.append("\n")
                        self._line_open = False
                        continue
                    self._text_at_line_start = False
                    if self._in_code_block:
                        self._style_open = True
                        out.append("\x1b[33m")
                    elif ch == "#":
                        self._style_open = True
                        out.append("\x1b[1;36m")

            if ch == "\n":
                if self._style_open:
                    out.append("\x1b[0m")
                    self._style_open = False
                out.append("\n")
                self._text_at_line_start = True
                self._line_open = False
            else:
                out.append(ch)
                self._line_open = True

        if out:
            self._write_locked("".join(out))

    def _close_reasoning_locked(self) -> None:
        if not self.show_reasoning and self._reasoning_hidden_chars > 0:
            if self._color:
                marker = self.theme.symbols.reasoning
                summary = f"{marker} Reasoning (hidden, {self._reasoning_hidden_chars} chars)"
                self._write_locked(f"  {self.theme.muted(summary)}\n")
            self._reasoning_hidden_chars = 0
        elif self._line_open:
            self._write_locked("\n")
            self._line_open = False
        self._reasoning = False
        self._reasoning_at_line_start = True
        self._had_block = True

    def _end_line_locked(self) -> None:
        self._flush_fence_buf_locked()
        if self._reasoning:
            self._close_reasoning_locked()
        elif self._line_open:
            if self._style_open:
                self._write_locked("\x1b[0m")
                self._style_open = False
            self._write_locked("\n")
            self._line_open = False
        self._in_code_block = False
        self._text_at_line_start = True

    def _write_locked(self, text: str) -> None:
        self._stream.write(text)
        self._stream.flush()
