"""Tests for the bash tool contract."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from personal_agent.tools.bash import MAX_TOOL_OUTPUT, BashTool, _bash_env


def test_exit_code_stdout_and_stderr(tmp_path: Path) -> None:
    tool = BashTool(str(tmp_path))

    content, is_error = tool.run({"command": "echo out; echo err >&2; exit 3"})

    assert is_error is True
    assert "exit code: 3" in content
    assert "--- stdout ---\nout" in content
    assert "--- stderr ---\nerr" in content


def test_success(tmp_path: Path) -> None:
    tool = BashTool(str(tmp_path))

    content, is_error = tool.run({"command": "echo ok"})

    assert is_error is False
    assert "exit code: 0" in content
    assert "ok" in content


def test_timeout(tmp_path: Path) -> None:
    tool = BashTool(str(tmp_path))
    started = time.monotonic()

    content, is_error = tool.run({"command": "sleep 2", "timeout": 1})

    assert time.monotonic() - started < 2
    assert is_error is True
    assert "timed out" in content


def test_output_is_truncated(tmp_path: Path) -> None:
    tool = BashTool(str(tmp_path))

    content, _ = tool.run({"command": "head -c 20000 /dev/zero | tr '\\0' x"})

    assert "[truncated:" in content
    assert len(content) < MAX_TOOL_OUTPUT + 100


def test_stdin_is_not_taken_from_the_repl(tmp_path: Path) -> None:
    tool = BashTool(str(tmp_path))

    content, _ = tool.run({"command": 'read -r line; echo "read=$?"'})

    assert "read=1" in content


def test_invalid_arguments(tmp_path: Path) -> None:
    tool = BashTool(str(tmp_path))

    content, is_error = tool.run({"command": ""})

    assert is_error is True
    assert "non-empty" in content


def test_bash_env_strips_api_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PA_API_KEY", "super-secret-test-key")
    monkeypatch.setenv("PA_OTHER_ENV", "visible-value")

    env = _bash_env()
    assert "PA_API_KEY" not in env
    assert env["PA_OTHER_ENV"] == "visible-value"

    tool = BashTool(str(tmp_path))
    real_out, real_err = tool.run({"command": 'printf "key=%s\\n" "$PA_API_KEY"'})
    assert real_err is False
    assert "super-secret-test-key" not in real_out
    assert "key=" in real_out

    captured_envs: list[dict[str, str] | None] = []
    orig_run = subprocess.run

    def spy_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured_envs.append(kwargs.get("env"))  # type: ignore[arg-type]
        return subprocess.CompletedProcess(args=["bash"], returncode=0, stdout="key=\n", stderr="")

    monkeypatch.setattr(subprocess, "run", spy_run)
    content, is_error = tool.run({"command": 'echo "key=$PA_API_KEY"'})
    monkeypatch.setattr(subprocess, "run", orig_run)

    assert is_error is False
    assert "super-secret-test-key" not in content
    assert len(captured_envs) == 1
    assert captured_envs[0] is not None
    assert "PA_API_KEY" not in captured_envs[0]
    assert captured_envs[0]["PA_OTHER_ENV"] == "visible-value"
