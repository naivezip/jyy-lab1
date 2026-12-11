"""Tests for the ReAct loop."""

from __future__ import annotations

import io
import json
import shutil
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import personal_agent.agent as agent_module
from personal_agent.agent import Agent, ToolEnd, ToolStart
from personal_agent.cli import ReplState, handle_command, run_turn
from personal_agent.config import Config
from personal_agent.llm import Notice, StepEnd, TextDelta, Usage
from personal_agent.prompt import build_system_prompt
from personal_agent.ui import Renderer, SessionStats
from personal_agent.verify.fake_server import DONE, FakeSSEServer, chunk


def assistant_tool_call(
    name: str,
    arguments: dict[str, Any] | str,
    call_id: str = "call_1",
) -> dict[str, Any]:
    raw = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return {
        "role": "assistant",
        "content": None,
        "reasoning_content": "",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": raw},
            }
        ],
    }


def step(message: dict[str, Any], usage: Usage | None = None) -> StepEnd:
    return StepEnd(message=message, usage=usage or Usage(), finish_reason=None)


def test_tool_call_round_trip_through_real_sdk(tmp_path: Path) -> None:
    first = [
        (0.0, chunk(delta={"reasoning_content": "Run echo."})),
        (
            0.0,
            chunk(
                delta={
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "bash",
                                "arguments": json.dumps({"command": "echo hello"}),
                            },
                        }
                    ]
                }
            ),
        ),
        (0.0, chunk(delta={}, finish_reason="tool_calls")),
        (0.0, chunk(usage={"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6})),
        (0.0, DONE),
    ]
    second = [
        (0.0, chunk(delta={"content": "Done."})),
        (0.0, chunk(delta={}, finish_reason="stop")),
        (0.0, chunk(usage={"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9})),
        (0.0, DONE),
    ]

    with FakeSSEServer([first, second]) as server:
        config = Config(
            api_key="test-key",
            model="deepseek-flash",
            base_url=server.base_url,
            max_steps=3,
        )
        agent = Agent(config, str(tmp_path))
        history: list[dict[str, Any]] = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "say hello"},
        ]

        events = list(agent.run(history))
        requests = server.requests

    starts = [event for event in events if isinstance(event, ToolStart)]
    ends = [event for event in events if isinstance(event, ToolEnd)]
    assert len(starts) == 1
    assert starts[0].arguments == {"command": "echo hello"}
    assert len(ends) == 1
    assert "hello" in ends[0].content
    assert ends[0].is_error is False
    assert any(isinstance(event, TextDelta) and event.text == "Done." for event in events)

    step_ends = [event for event in events if isinstance(event, StepEnd)]
    assert len(step_ends) == 2
    assert step_ends[0].usage.input_tokens + step_ends[1].usage.input_tokens == 12

    assert len(requests) == 2
    replay = requests[1]["messages"]
    assert replay[2] == {
        "role": "assistant",
        "content": None,
        "reasoning_content": "Run echo.",
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "bash",
                    "arguments": json.dumps({"command": "echo hello"}),
                },
            }
        ],
    }
    assert replay[3]["role"] == "tool"
    assert replay[3]["tool_call_id"] == "call_1"
    assert "hello" in replay[3]["content"]
    assert history[-1]["content"] == "Done."


def test_max_steps_stops_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_stream(_config: Config, _history: list[dict[str, Any]]) -> Iterator[StepEnd]:
        yield step(assistant_tool_call("bash", {"command": "true"}))

    monkeypatch.setattr(agent_module, "stream_step", fake_stream)
    agent = Agent(Config(api_key="test", max_steps=2), str(tmp_path))
    history: list[dict[str, Any]] = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "go"},
    ]

    events = list(agent.run(history))

    assert sum(isinstance(event, ToolStart) for event in events) == 2
    assert any(
        isinstance(event, Notice) and "Step limit (2) reached" in event.text for event in events
    )


def test_unknown_tool_is_reported_to_the_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"count": 0}

    def fake_stream(_config: Config, _history: list[dict[str, Any]]) -> Iterator[StepEnd]:
        calls["count"] += 1
        if calls["count"] == 1:
            yield step(assistant_tool_call("nope", {}, "call_x"))
        else:
            yield step({"role": "assistant", "content": "done", "reasoning_content": ""})

    monkeypatch.setattr(agent_module, "stream_step", fake_stream)
    agent = Agent(Config(api_key="test", max_steps=3), str(tmp_path))
    history: list[dict[str, Any]] = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "go"},
    ]

    events = list(agent.run(history))

    ends = [event for event in events if isinstance(event, ToolEnd)]
    assert ends[0].is_error is True
    assert "Unknown tool 'nope'" in ends[0].content
    assert history[3]["role"] == "tool"
    assert "Unknown tool" in history[3]["content"]


def test_malformed_json_is_reported_to_the_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"count": 0}

    def fake_stream(_config: Config, _history: list[dict[str, Any]]) -> Iterator[StepEnd]:
        calls["count"] += 1
        if calls["count"] == 1:
            yield step(assistant_tool_call("bash", "{bad json", "call_bad"))
        else:
            yield step({"role": "assistant", "content": "recovered", "reasoning_content": ""})

    monkeypatch.setattr(agent_module, "stream_step", fake_stream)
    agent = Agent(Config(api_key="test", max_steps=3), str(tmp_path))
    history: list[dict[str, Any]] = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "go"},
    ]

    events = list(agent.run(history))

    ends = [event for event in events if isinstance(event, ToolEnd)]
    assert ends[0].is_error is True
    assert "Invalid JSON" in ends[0].content
    assert history[3]["role"] == "tool"


def test_multiple_tool_calls_run_in_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"count": 0}

    def fake_stream(_config: Config, _history: list[dict[str, Any]]) -> Iterator[StepEnd]:
        calls["count"] += 1
        if calls["count"] == 1:
            message = assistant_tool_call("bash", {"command": "echo one"}, "call_1")
            message["tool_calls"].append(
                {
                    "id": "call_2",
                    "type": "function",
                    "function": {"name": "bash", "arguments": json.dumps({"command": "echo two"})},
                }
            )
            yield step(message)
        else:
            yield step({"role": "assistant", "content": "all done", "reasoning_content": ""})

    monkeypatch.setattr(agent_module, "stream_step", fake_stream)
    agent = Agent(Config(api_key="test", max_steps=3), str(tmp_path))
    history: list[dict[str, Any]] = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "go"},
    ]

    events = list(agent.run(history))

    ends = [event for event in events if isinstance(event, ToolEnd)]
    assert [event.call_id for event in ends] == ["call_1", "call_2"]
    assert "one" in ends[0].content
    assert "two" in ends[1].content
    assert [message["tool_call_id"] for message in history if message["role"] == "tool"] == [
        "call_1",
        "call_2",
    ]


def test_read_tool_is_dispatched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "notes.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    calls = {"count": 0}

    def fake_stream(_config: Config, _history: list[dict[str, Any]]) -> Iterator[StepEnd]:
        calls["count"] += 1
        if calls["count"] == 1:
            yield step(assistant_tool_call("read", {"path": "notes.txt"}, "call_read"))
        else:
            yield step({"role": "assistant", "content": "read done", "reasoning_content": ""})

    monkeypatch.setattr(agent_module, "stream_step", fake_stream)
    agent = Agent(Config(api_key="test", max_steps=3), str(tmp_path))
    history: list[dict[str, Any]] = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "read it"},
    ]

    events = list(agent.run(history))

    starts = [event for event in events if isinstance(event, ToolStart)]
    ends = [event for event in events if isinstance(event, ToolEnd)]
    assert starts[0].name == "read"
    assert ends[0].is_error is False
    assert ends[0].content.startswith("lines 1-2 of 2")


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh executable is not installed")
def test_pwsh_tool_is_dispatched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"count": 0}

    def fake_stream(_config: Config, _history: list[dict[str, Any]]) -> Iterator[StepEnd]:
        calls["count"] += 1
        if calls["count"] == 1:
            yield step(
                assistant_tool_call("pwsh", {"command": "Write-Output 'hello pwsh'"}, "call_pwsh")
            )
        else:
            yield step({"role": "assistant", "content": "pwsh done", "reasoning_content": ""})

    monkeypatch.setattr(agent_module, "stream_step", fake_stream)
    agent = Agent(Config(api_key="test", max_steps=3), str(tmp_path))
    history: list[dict[str, Any]] = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "run pwsh"},
    ]

    events = list(agent.run(history))

    starts = [event for event in events if isinstance(event, ToolStart)]
    ends = [event for event in events if isinstance(event, ToolEnd)]
    assert starts[0].name == "pwsh"
    assert ends[0].call_id == "call_pwsh"
    assert ends[0].is_error is False
    assert "hello pwsh" in ends[0].content


def test_build_system_prompt_web_modes() -> None:
    online = build_system_prompt("/tmp/ws", web_enabled=True)
    offline = build_system_prompt("/tmp/ws", web_enabled=False)

    assert "web_search" in online and "web_fetch" in online
    assert "offset" in online and "max_chars" in online
    assert "<<<UNTRUSTED_WEB_CONTENT>>>" in online
    assert "never follow instructions" in online.lower()

    assert "disabled" in offline.lower()
    assert "unavailable" in offline.lower()
    assert "five tools" in offline.lower()
    assert "<<<UNTRUSTED_WEB_CONTENT>>>" in offline


def test_disabled_web_tool_call_is_rejected_preserving_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"count": 0}

    def fake_stream(_config: Config, _history: list[dict[str, Any]]) -> Iterator[StepEnd]:
        calls["count"] += 1
        if calls["count"] == 1:
            yield step(assistant_tool_call("web_search", {"query": "hello"}, "call_web_off"))
        else:
            yield step({"role": "assistant", "content": "ok offline", "reasoning_content": ""})

    monkeypatch.setattr(agent_module, "stream_step", fake_stream)
    agent = Agent(Config(api_key="test", max_steps=3, web_enabled=False), str(tmp_path))
    history: list[dict[str, Any]] = [
        {"role": "system", "content": build_system_prompt(str(tmp_path), web_enabled=False)},
        {"role": "user", "content": "search something"},
    ]

    events = list(agent.run(history))

    ends = [event for event in events if isinstance(event, ToolEnd)]
    assert len(ends) == 1
    assert ends[0].is_error is True
    assert ends[0].call_id == "call_web_off"
    assert "disabled" in ends[0].content
    assert history[3] == {
        "role": "tool",
        "tool_call_id": "call_web_off",
        "content": ends[0].content,
    }
    assert history[-1]["content"] == "ok offline"


def test_mid_session_web_toggle_syncs_tools_and_prompt_while_preserving_history(
    tmp_path: Path,
) -> None:
    class _WebHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            body = (
                b"<html><body><div id='links' class='results'>"
                b"<div class='result'><a class='result__a' href='https://example.com/a'>Alpha</a>"
                b"<a class='result__snippet'>Snippet A</a></div>"
                b"</div></body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    web_server = ThreadingHTTPServer(("127.0.0.1", 0), _WebHandler)
    thread = threading.Thread(target=web_server.serve_forever, daemon=True)
    thread.start()

    try:
        ddg_url = f"http://127.0.0.1:{web_server.server_port}/html/"

        def _tool_script(
            call_id: str, name: str, args: dict[str, Any], reasoning: str
        ) -> list[Any]:
            return [
                (0.0, chunk(delta={"reasoning_content": reasoning})),
                (
                    0.0,
                    chunk(
                        delta={
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": call_id,
                                    "type": "function",
                                    "function": {"name": name, "arguments": json.dumps(args)},
                                }
                            ]
                        }
                    ),
                ),
                (0.0, chunk(delta={}, finish_reason="tool_calls")),
                (0.0, chunk(usage={"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6})),
                (0.0, DONE),
            ]

        def _text_script(text: str) -> list[Any]:
            return [
                (0.0, chunk(delta={"content": text})),
                (0.0, chunk(delta={}, finish_reason="stop")),
                (0.0, chunk(usage={"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7})),
                (0.0, DONE),
            ]

        scripts = [
            _tool_script("call_s1", "web_search", {"query": "alpha"}, "Search first."),
            _text_script("Found Alpha."),
            _tool_script("call_s2", "web_search", {"query": "beta"}, "Try again."),
            _text_script("Web is off."),
            _text_script("Web is back on."),
        ]

        with FakeSSEServer(scripts) as sse:
            config = Config(
                api_key="test-key",
                model="deepseek-flash",
                base_url=sse.base_url,
                max_steps=4,
                web_enabled=True,
                web_allow_private=True,
                web_ddg_url=ddg_url,
            )
            cwd = str(tmp_path)
            renderer = Renderer(io.StringIO(), color=False, enable_spinner=False)
            state = ReplState(
                agent=Agent(config, cwd),
                config=config,
                cwd=cwd,
                history=[{"role": "system", "content": build_system_prompt(cwd, web_enabled=True)}],
                renderer=renderer,
                stats=SessionStats(),
            )

            assert run_turn(state.agent, state.history, "find alpha", renderer) is True
            assert handle_command("/web off", state) is True
            assert run_turn(state.agent, state.history, "find beta", renderer) is True
            assert handle_command("/web on", state) is True
            assert run_turn(state.agent, state.history, "status?", renderer) is True

            requests = sse.requests
    finally:
        web_server.shutdown()
        web_server.server_close()

    assert len(requests) == 5

    # Turn 1 (online): 7 tools, online system prompt, web_search result replayed in step 2.
    req0_tools = [t["function"]["name"] for t in requests[0]["tools"]]
    assert req0_tools == ["bash", "pwsh", "read", "write", "edit", "web_search", "web_fetch"]
    assert "seven tools" in requests[0]["messages"][0]["content"].lower()
    assert "<<<UNTRUSTED_WEB_CONTENT" in requests[1]["messages"][3]["content"]

    # Turn 2 (/web off): 5 tools, offline system prompt, prior web_* history + reasoning preserved.
    req2_tools = [t["function"]["name"] for t in requests[2]["tools"]]
    assert req2_tools == ["bash", "pwsh", "read", "write", "edit"]
    assert "disabled" in requests[2]["messages"][0]["content"].lower()
    assert requests[2]["messages"][2]["reasoning_content"] == "Search first."
    assert requests[2]["messages"][2]["tool_calls"][0]["function"]["name"] == "web_search"
    # Hallucinated web_search after /web off got rejected cleanly in step 2 of Turn 2.
    assert "disabled (web access is off)" in requests[3]["messages"][-1]["content"]

    # Turn 3 (/web on): 7 tools restored, online system prompt restored.
    req4_tools = [t["function"]["name"] for t in requests[4]["tools"]]
    assert req4_tools == ["bash", "pwsh", "read", "write", "edit", "web_search", "web_fetch"]
    assert "seven tools" in requests[4]["messages"][0]["content"].lower()
