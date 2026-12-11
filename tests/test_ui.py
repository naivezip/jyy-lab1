"""Tests for terminal UI rendering, spinner safety, and REPL commands."""

from __future__ import annotations

import io
import re
import time
from pathlib import Path
from typing import Any

import pytest

from personal_agent.agent import Agent, ToolEnd, ToolStart
from personal_agent.cli import ReplState, handle_command, run_turn
from personal_agent.config import Config
from personal_agent.llm import Notice, ReasoningDelta, StepEnd, TextDelta, Usage
from personal_agent.ui import (
    Renderer,
    SessionStats,
    Spinner,
    Theme,
    format_banner,
    format_help,
    format_prompt,
    format_status,
    supports_color,
)

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


class _TtyBuffer(io.StringIO):
    def __init__(self, *, tty: bool = True, encoding: str = "utf-8") -> None:
        super().__init__()
        self._tty = tty
        self._encoding = encoding

    def isatty(self) -> bool:
        return self._tty

    @property
    def encoding(self) -> str:
        return self._encoding


def _make_state(tmp_path: Path, *, color: bool = False) -> tuple[ReplState, _TtyBuffer]:
    buf = _TtyBuffer(tty=color)
    config = Config(api_key="test-key", model="deepseek-flash", max_steps=10)
    cwd = str(tmp_path)
    agent = Agent(config, cwd)
    history: list[dict[str, Any]] = [{"role": "system", "content": "sys"}]
    renderer = Renderer(buf, color=color, enable_spinner=False)
    state = ReplState(
        agent=agent,
        config=config,
        cwd=cwd,
        history=history,
        renderer=renderer,
        stats=SessionStats(),
    )
    return state, buf


def test_supports_color_respects_no_color_and_force_color(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tty_stream = _TtyBuffer(tty=True)
    pipe_stream = _TtyBuffer(tty=False)

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    assert supports_color(tty_stream) is True
    assert supports_color(pipe_stream) is False

    monkeypatch.setenv("NO_COLOR", "1")
    assert supports_color(tty_stream) is False

    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert supports_color(pipe_stream) is True

    monkeypatch.delenv("FORCE_COLOR")
    monkeypatch.setenv("TERM", "dumb")
    assert supports_color(tty_stream) is False


def test_banner_preserves_acceptance_contract_in_color_and_plain() -> None:
    config = Config(api_key="k", model="deepseek-flash")
    long_cwd = "/tmp/pa-verify-very-long-workspace-directory-name-1234567890"

    for color, uni in [(True, True), (True, False), (False, True), (False, False)]:
        banner = format_banner(config, long_cwd, Theme(color=color, unicode_ok=uni))
        assert "pa 0.1.0" in banner
        assert "deepseek-flash" in banner
        assert long_cwd in banner
        assert "on (ddg)" in banner
        assert "web_search" in banner
        assert "web_fetch" in banner
        assert "Type /help for commands." in banner
        assert banner.index(long_cwd) < banner.index("Type /help for commands.")

    offline_banner = format_banner(
        Config(api_key="k", model="deepseek-flash", web_enabled=False),
        long_cwd,
        Theme(color=False, unicode_ok=False),
    )
    assert "off" in offline_banner
    assert "web_search" not in offline_banner
    assert "web_fetch" not in offline_banner


def test_plain_renderer_matches_contract() -> None:
    buf = _TtyBuffer(tty=False)
    renderer = Renderer(buf, color=False, enable_spinner=False)

    renderer.start_turn()
    renderer.reasoning("Plan it.")
    renderer.tool_start(ToolStart("c1", "read", {"path": "notes.txt", "start": 2, "end": 3}))
    renderer.tool_end(ToolEnd("c1", "read", "lines 2-3 of 3\n     2\tbeta", is_error=False))
    renderer.tool_start(ToolStart("c2", "web_search", {"query": "python httpx"}))
    renderer.tool_end(ToolEnd("c2", "web_search", "<<<UNTRUSTED_WEB_CONTENT", is_error=False))
    renderer.tool_start(ToolStart("c3", "web_fetch", {"url": "https://example.com", "offset": 100}))
    renderer.tool_end(ToolEnd("c3", "web_fetch", "<<<UNTRUSTED_WEB_CONTENT", is_error=False))
    renderer.text("Hello")
    renderer.text(" world")
    renderer.step_end(StepEnd(message={}, usage=Usage(10, 2), finish_reason="stop"))
    renderer.usage(Usage(10, 2))

    output = buf.getvalue()
    assert "\x1b[" not in output
    assert "Plan it." in output
    assert "read notes.txt" in output
    assert "web_search python httpx" in output
    assert "web_fetch https://example.com (offset=100)" in output
    assert "[read: lines 2-3 of 3]" in output
    assert "Hello world" in output
    assert "[tokens] input=10 output=2" in output


def test_color_renderer_formats_reasoning_tools_errors_and_code_blocks() -> None:
    buf = _TtyBuffer(tty=True)
    renderer = Renderer(buf, color=True, enable_spinner=False)

    renderer.start_turn()
    renderer.reasoning("Step 1\nStep 2")
    renderer.tool_start(ToolStart("c1", "edit", {"path": "app.py", "start": 10, "end": 12}))
    renderer.tool_end(ToolEnd("c1", "edit", "Edited app.py: replaced lines 10-12", is_error=False))
    renderer.tool_start(ToolStart("c2", "bash", {"command": "false"}))
    renderer.tool_end(ToolEnd("c2", "bash", "exit code: 1", is_error=True))
    renderer.text("# Result\n```python\nprint(1)\n```\nDone.")
    renderer.step_end(StepEnd(message={}, usage=Usage(20, 5), finish_reason="stop"))
    renderer.usage(Usage(20, 5))

    raw = buf.getvalue()
    plain = strip_ansi(raw)

    assert "Reasoning" in plain
    assert "Step 1" in plain
    assert "Step 2" in plain
    assert "edit app.py (lines 10-12)" in plain
    assert "[edit: Edited app.py: replaced lines 10-12]" in plain
    assert "[bash: exit code: 1]" in plain
    assert "\x1b[31m" in raw  # error highlighted in red
    assert "\x1b[32m" in raw  # success highlighted in green
    assert "\x1b[33m" in raw  # fenced code tinted
    assert "# Result" in plain
    assert "print(1)" in plain
    assert "Done." in plain
    assert "[tokens] input=20 output=5" in raw  # contiguous even in raw ANSI output
    assert "1 step" in plain


def test_hidden_reasoning_collapses_into_summary() -> None:
    buf = _TtyBuffer(tty=True)
    renderer = Renderer(buf, color=True, show_reasoning=False, enable_spinner=False)

    renderer.start_turn()
    renderer.reasoning("Secret chain of thought")
    renderer.text("Final answer.")
    renderer.end_turn()

    plain = strip_ansi(buf.getvalue())
    assert "Secret chain of thought" not in plain
    assert "Reasoning (hidden, 23 chars)" in plain
    assert "Final answer." in plain


def test_spinner_clears_line_and_stops_cleanly() -> None:
    buf = _TtyBuffer(tty=True)
    theme = Theme(color=True, unicode_ok=True)
    import threading

    spinner = Spinner(buf, theme, threading.Lock(), delay=0.01, interval=0.02)
    spinner.start("Thinking...")
    time.sleep(0.06)
    spinner.stop()
    snapshot = buf.getvalue()
    time.sleep(0.05)

    assert "Thinking..." in strip_ansi(snapshot)
    assert snapshot.endswith("\r\x1b[2K")
    assert buf.getvalue() == snapshot


def test_handle_command_supports_new_repl_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state, _ = _make_state(tmp_path, color=False)
    state.history.append({"role": "user", "content": "hi"})
    state.stats.record(Usage(15, 4))

    assert handle_command("/help", state) is True
    assert "Commands:" in capsys.readouterr().out

    assert handle_command("/status", state) is True
    status_out = capsys.readouterr().out
    assert "deepseek-flash" in status_out
    assert "on (ddg)" in status_out
    assert "input=15 output=4" in status_out

    assert handle_command("/web", state) is True
    assert "on (ddg)" in capsys.readouterr().out

    assert handle_command("/web bogus", state) is True
    assert "Usage: /web [on|off]" in capsys.readouterr().out

    assert handle_command("/web off", state) is True
    assert state.config.web_enabled is False
    assert "off" in capsys.readouterr().out
    assert "disabled" in state.history[0]["content"].lower()

    assert handle_command("/model deepseek-reasoner", state) is True
    assert "deepseek-reasoner" in capsys.readouterr().out
    assert state.config.model == "deepseek-reasoner"
    assert state.config.web_enabled is False

    assert handle_command("/reasoning off", state) is True
    assert state.renderer.show_reasoning is False
    assert "off" in capsys.readouterr().out

    assert handle_command("/reasoning", state) is True
    assert state.renderer.show_reasoning is True
    assert "on" in capsys.readouterr().out

    assert handle_command("/new", state) is True
    assert "New conversation." in capsys.readouterr().out
    assert len(state.history) == 1
    assert "disabled" in state.history[0]["content"].lower()
    assert state.stats.turns == 0

    assert handle_command("/web on", state) is True
    assert state.config.web_enabled is True
    assert "on (ddg)" in capsys.readouterr().out
    assert "seven tools" in state.history[0]["content"].lower()

    assert handle_command("/clear", state) is True
    assert "pa 0.1.0" in capsys.readouterr().out

    assert handle_command("/nope", state) is True
    assert "Unknown command: /nope" in capsys.readouterr().out

    assert handle_command("/exit", state) is False
    assert handle_command("/quit", state) is False


def test_format_prompt_readline_markers() -> None:
    color_theme = Theme(color=True, unicode_ok=True)
    plain_prompt = format_prompt(color_theme, readline_active=False)
    rl_prompt = format_prompt(color_theme, readline_active=True)

    assert "\x01" not in plain_prompt
    assert "\x01" in rl_prompt and "\x02" in rl_prompt

    cont = format_prompt(color_theme, continuation=True, readline_active=False)
    assert not cont.startswith("\n")


def test_run_turn_records_stats_and_renders_events(tmp_path: Path) -> None:
    class _FakeAgent:
        def run(self, history: list[dict[str, Any]]) -> Any:
            yield ReasoningDelta("hmm")
            yield Notice("check")
            yield TextDelta("ok")
            yield StepEnd(
                message={"role": "assistant", "content": "ok"},
                usage=Usage(3, 4),
                finish_reason="stop",
            )

    buf = _TtyBuffer(tty=False)
    renderer = Renderer(buf, color=False, enable_spinner=False)
    stats = SessionStats()
    history: list[dict[str, Any]] = [{"role": "system", "content": "sys"}]

    ok = run_turn(_FakeAgent(), history, "ping", renderer, stats=stats)  # type: ignore[arg-type]

    assert ok is True
    assert stats.turns == 1
    assert stats.usage == Usage(3, 4)
    out = buf.getvalue()
    assert "[check]" in out
    assert "ok" in out
    assert "[tokens] input=3 output=4" in out


def test_format_help_and_status_plain_smoke(tmp_path: Path) -> None:
    theme = Theme(color=False, unicode_ok=False)
    help_text = format_help(theme)
    status_text = format_status(
        Config(api_key="k", model="m"),
        str(tmp_path),
        3,
        SessionStats(turns=1, usage=Usage(5, 6)),
        True,
        theme,
    )
    assert "Commands:" in help_text
    assert "/status" in help_text
    assert "/web [on|off]" in help_text
    assert "on (ddg)" in status_text
    assert "total=11" in status_text
