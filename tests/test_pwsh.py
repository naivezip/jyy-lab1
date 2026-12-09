"""Tests for the pwsh tool contract."""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

import pytest

from personal_agent.tools.bash import MAX_TOOL_OUTPUT
from personal_agent.tools.pwsh import PwshTool

requires_pwsh = pytest.mark.skipif(
    shutil.which("pwsh") is None,
    reason="pwsh executable is not installed",
)


@requires_pwsh
def test_exit_code_stdout_and_stderr(tmp_path: Path) -> None:
    tool = PwshTool(str(tmp_path))

    content, is_error = tool.run(
        {"command": "Write-Output 'out'; [Console]::Error.WriteLine('err'); exit 3"}
    )

    assert is_error is True
    assert "exit code: 3" in content
    assert "--- stdout ---\nout" in content
    assert "--- stderr ---\nerr" in content


@requires_pwsh
def test_success_and_cwd(tmp_path: Path) -> None:
    tool = PwshTool(str(tmp_path))

    content, is_error = tool.run({"command": "Write-Output 'ok'; (Get-Location).Path"})

    assert is_error is False
    assert "exit code: 0" in content
    assert "ok" in content
    assert str(tmp_path) in content


@requires_pwsh
def test_utf8_output(tmp_path: Path) -> None:
    tool = PwshTool(str(tmp_path))

    content, is_error = tool.run({"command": "Write-Output '你好 pwsh'"})

    assert is_error is False
    assert "你好 pwsh" in content


@requires_pwsh
def test_timeout(tmp_path: Path) -> None:
    tool = PwshTool(str(tmp_path))
    started = time.monotonic()

    content, is_error = tool.run({"command": "Start-Sleep -Seconds 5", "timeout": 1})

    assert time.monotonic() - started < 4
    assert is_error is True
    assert "timed out" in content


@requires_pwsh
def test_output_is_truncated(tmp_path: Path) -> None:
    tool = PwshTool(str(tmp_path))

    content, is_error = tool.run({"command": "'x' * 20000"})

    assert is_error is False
    assert "[truncated:" in content
    assert len(content) < MAX_TOOL_OUTPUT + 100


@requires_pwsh
def test_stdin_does_not_block(tmp_path: Path) -> None:
    tool = PwshTool(str(tmp_path))

    content, is_error = tool.run({"command": '$s = [Console]::In.ReadToEnd(); "len=$($s.Length)"'})

    assert is_error is False
    assert "len=0" in content


@requires_pwsh
def test_does_not_leak_api_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PA_API_KEY", "super-secret-test-key")
    tool = PwshTool(str(tmp_path))

    content, is_error = tool.run({"command": 'Write-Output "key=$env:PA_API_KEY"'})

    assert is_error is False
    assert "super-secret-test-key" not in content
    assert "key=" in content


def test_invalid_arguments(tmp_path: Path) -> None:
    tool = PwshTool(str(tmp_path))

    content, is_error = tool.run({"command": ""})
    assert is_error is True
    assert "non-empty" in content

    bad_timeout, is_error = tool.run({"command": "Write-Output 1", "timeout": True})
    assert is_error is True
    assert "integer" in bad_timeout

    bad_timeout2, is_error = tool.run({"command": "Write-Output 1", "timeout": "abc"})
    assert is_error is True
    assert "integer" in bad_timeout2


def test_missing_pwsh_executable_returns_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(*_args: object, **_kwargs: object) -> object:
        raise FileNotFoundError("pwsh not found")

    monkeypatch.setattr(subprocess, "run", fake_run)
    tool = PwshTool(str(tmp_path))

    content, is_error = tool.run({"command": "Write-Output 1"})

    assert is_error is True
    assert "Could not run command" in content
