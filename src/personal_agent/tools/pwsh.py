"""PowerShell tool: run a pwsh command in the workspace."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from typing import Any

from .bash import DEFAULT_TIMEOUT, MAX_TIMEOUT, MAX_TOOL_OUTPUT, truncate

PWSH_TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "pwsh",
        "description": (
            "Run a PowerShell command with pwsh in the working directory. "
            "Returns the exit code, stdout and stderr."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": (
                        "PowerShell command to run with "
                        "pwsh -NoLogo -NoProfile -NonInteractive -Command"
                    ),
                },
                "timeout": {
                    "type": "integer",
                    "description": (
                        f"Timeout in seconds (default {DEFAULT_TIMEOUT}, max {MAX_TIMEOUT})"
                    ),
                },
            },
            "required": ["command"],
        },
    },
}


def _pwsh_env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("PA_API_KEY", None)
    return env


@dataclass(frozen=True)
class PwshTool:
    cwd: str

    def run(self, arguments: dict[str, Any]) -> tuple[str, bool]:
        """Execute a pwsh command and return (observation, is_error). Never raises."""
        command = arguments.get("command")
        if not isinstance(command, str) or not command.strip():
            return ("pwsh: 'command' must be a non-empty string", True)

        raw_timeout = arguments.get("timeout", DEFAULT_TIMEOUT)
        if isinstance(raw_timeout, bool):
            return ("pwsh: 'timeout' must be an integer", True)
        try:
            timeout = int(raw_timeout)
        except (TypeError, ValueError):
            return ("pwsh: 'timeout' must be an integer", True)
        timeout = max(1, min(timeout, MAX_TIMEOUT))

        wrapped = (
            "[Console]::InputEncoding = [Console]::OutputEncoding = "
            "$OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
            f"{command}"
        )

        try:
            completed = subprocess.run(
                ["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", wrapped],
                cwd=self.cwd,
                env=_pwsh_env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return (f"Command timed out after {timeout}s: {command}", True)
        except OSError as exc:
            return (f"Could not run command: {exc}", True)

        parts = [f"exit code: {completed.returncode}"]
        if completed.stdout:
            parts.append(f"--- stdout ---\n{completed.stdout.rstrip()}")
        if completed.stderr:
            parts.append(f"--- stderr ---\n{completed.stderr.rstrip()}")
        return (truncate("\n".join(parts), MAX_TOOL_OUTPUT), completed.returncode != 0)
