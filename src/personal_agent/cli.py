"""The `pa` command: streaming REPL and one-shot mode."""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import __version__
from .agent import Agent, ToolEnd, ToolStart
from .config import Config, ConfigError, load_config
from .llm import LLMError, Notice, ReasoningDelta, StepEnd, TextDelta, Usage
from .prompt import build_system_prompt
from .ui import (
    Renderer,
    SessionStats,
    Theme,
    enable_windows_ansi,
    format_banner,
    format_help,
    format_prompt,
    format_status,
    supports_color,
    supports_unicode,
)

SLASH_COMMANDS = (
    "/help",
    "/new",
    "/status",
    "/model",
    "/reasoning",
    "/web",
    "/clear",
    "/exit",
    "/quit",
)

HELP = format_help(Theme(color=False, unicode_ok=False))


@dataclass
class ReplState:
    """Mutable state owned by an interactive REPL loop."""

    agent: Agent
    config: Config
    cwd: str
    history: list[dict[str, Any]]
    renderer: Renderer
    stats: SessionStats


def _configure_readline() -> bool:
    """Enable slash-command tab completion when readline is available on a TTY."""
    if not sys.stdin.isatty():
        return False
    try:
        import readline
    except ImportError:
        return False

    def complete(text: str, state: int) -> str | None:
        if not text.startswith("/"):
            return None
        matches = [cmd for cmd in SLASH_COMMANDS if cmd.startswith(text)]
        return matches[state] if state < len(matches) else None

    try:
        readline.set_completer(complete)
        readline.set_completer_delims(" \t\n")
        readline.parse_and_bind("tab: complete")
    except Exception:  # noqa: BLE001 - readline configuration is best-effort
        return False
    return True


def _stderr_theme() -> Theme:
    return Theme(supports_color(sys.stderr), supports_unicode(sys.stderr))


def _print_error(message: str) -> None:
    theme = _stderr_theme()
    print(f"{theme.bold_red('error:')} {message}", file=sys.stderr)


def _print_interrupted() -> None:
    theme = _stderr_theme()
    print(f"\n{theme.yellow('[interrupted]')}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pa",
        description="A personal agent for the terminal.",
    )
    parser.add_argument(
        "-p",
        "--print",
        dest="prompt",
        metavar="TEXT",
        help="run one prompt and exit",
    )
    parser.add_argument(
        "--model",
        help="override PA_MODEL for this run",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="disable web_search and web_fetch for this run",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"pa {__version__}",
    )
    return parser


def run_turn(
    agent: Agent,
    history: list[dict[str, Any]],
    text: str,
    renderer: Renderer,
    *,
    stats: SessionStats | None = None,
) -> bool:
    """Run one user turn. Return False when the turn failed."""
    start = len(history)
    history.append({"role": "user", "content": text})
    usage = Usage()
    renderer.start_turn()

    try:
        for event in agent.run(history):
            if isinstance(event, TextDelta):
                renderer.text(event.text)
            elif isinstance(event, ReasoningDelta):
                renderer.reasoning(event.text)
            elif isinstance(event, Notice):
                renderer.notice(event.text)
            elif isinstance(event, ToolStart):
                renderer.tool_start(event)
            elif isinstance(event, ToolEnd):
                renderer.tool_end(event)
            elif isinstance(event, StepEnd):
                renderer.step_end(event)
                usage = usage + event.usage
    except LLMError as exc:
        renderer.end_turn()
        del history[start:]
        _print_error(str(exc))
        return False
    except KeyboardInterrupt:
        renderer.end_turn()
        del history[start:]
        _print_interrupted()
        return False

    renderer.usage(usage)
    if stats is not None:
        stats.record(usage)
    return True


def _sync_system_prompt(history: list[dict[str, Any]], cwd: str, web_enabled: bool) -> None:
    system_msg = {
        "role": "system",
        "content": build_system_prompt(cwd, web_enabled=web_enabled),
    }
    if history and history[0].get("role") == "system":
        history[0] = system_msg
    else:
        history.insert(0, system_msg)


def handle_command(line: str, state: ReplState) -> bool:
    """Execute one REPL slash command. Return False to exit the REPL."""
    command, _, argument = line.partition(" ")
    arg = argument.strip()
    theme = state.renderer.theme

    if command == "/help":
        print(format_help(theme))
    elif command == "/new":
        del state.history[1:]
        _sync_system_prompt(state.history, state.cwd, state.config.web_enabled)
        state.stats.reset()
        print(theme.green("New conversation."))
    elif command == "/status":
        print(
            format_status(
                state.config,
                state.cwd,
                len(state.history),
                state.stats,
                state.renderer.show_reasoning,
                theme,
            )
        )
    elif command == "/model":
        if not arg:
            print(f"Current model: {theme.bold(state.config.model)}")
        else:
            state.config = replace(state.config, model=arg)
            state.agent = Agent(state.config, state.cwd)
            print(f"Switched model to {theme.bold(arg)}.")
    elif command == "/reasoning":
        if not arg:
            state.renderer.show_reasoning = not state.renderer.show_reasoning
        elif arg.lower() in {"on", "true", "1", "show"}:
            state.renderer.show_reasoning = True
        elif arg.lower() in {"off", "false", "0", "hide"}:
            state.renderer.show_reasoning = False
        else:
            print(theme.yellow("Usage: /reasoning [on|off]"))
            return True
        label = theme.green("on") if state.renderer.show_reasoning else theme.yellow("off")
        print(f"Reasoning display: {label}.")
    elif command == "/web":
        if not arg:
            label = (
                theme.green(f"on ({state.config.web_search_provider})")
                if state.config.web_enabled
                else theme.yellow("off")
            )
            print(f"Web access: {label}.")
        else:
            lowered = arg.lower()
            if lowered == "on":
                enabled = True
            elif lowered == "off":
                enabled = False
            else:
                print(theme.yellow("Usage: /web [on|off]"))
                return True
            state.config = replace(state.config, web_enabled=enabled)
            state.agent = Agent(state.config, state.cwd)
            _sync_system_prompt(state.history, state.cwd, state.config.web_enabled)
            label = (
                theme.green(f"on ({state.config.web_search_provider})")
                if state.config.web_enabled
                else theme.yellow("off")
            )
            print(f"Web access: {label}.")
    elif command == "/clear":
        if theme.color:
            sys.stdout.write("\x1b[2J\x1b[H")
            sys.stdout.flush()
        print(format_banner(state.config, state.cwd, theme))
    elif command in {"/exit", "/quit"}:
        return False
    else:
        print(theme.yellow(f"Unknown command: {command}. Try /help."))
    return True


def _read_user_input(theme: Theme, *, readline_active: bool) -> str | None:
    """Read a prompt line, supporting trailing backslash continuation."""
    first = input(format_prompt(theme, readline_active=readline_active))
    if not first.endswith("\\"):
        return first

    lines = [first[:-1]]
    cont_prompt = format_prompt(theme, continuation=True, readline_active=readline_active)
    while True:
        try:
            nxt = input(cont_prompt)
        except EOFError:
            break
        if nxt.endswith("\\"):
            lines.append(nxt[:-1])
        else:
            lines.append(nxt)
            break
    return "\n".join(lines)


def run_repl(agent: Agent, history: list[dict[str, Any]], config: Config) -> int:
    renderer = Renderer()
    cwd = str(Path.cwd())
    state = ReplState(
        agent=agent,
        config=config,
        cwd=cwd,
        history=history,
        renderer=renderer,
        stats=SessionStats(),
    )
    readline_active = _configure_readline()
    print(format_banner(state.config, state.cwd, renderer.theme))

    while True:
        try:
            raw = _read_user_input(renderer.theme, readline_active=readline_active)
        except EOFError:
            print()
            return 0
        except KeyboardInterrupt:
            print()
            continue

        if raw is None:
            return 0
        line = raw.strip()
        if not line:
            continue
        if line.startswith("/") and "\n" not in line:
            if not handle_command(line, state):
                return 0
            continue

        try:
            run_turn(state.agent, state.history, line, state.renderer, stats=state.stats)
        except KeyboardInterrupt:
            _print_interrupted()


def main(argv: list[str] | None = None) -> int:
    enable_windows_ansi()
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        config = load_config(args.model, offline=args.offline)
    except ConfigError as exc:
        theme = _stderr_theme()
        print(f"{theme.bold_red('config error:')} {exc}", file=sys.stderr)
        return 2

    cwd = str(Path.cwd())
    agent = Agent(config, cwd)
    history: list[dict[str, Any]] = [
        {"role": "system", "content": build_system_prompt(cwd, web_enabled=config.web_enabled)}
    ]

    if args.prompt is not None:
        return 0 if run_turn(agent, history, args.prompt, Renderer()) else 1
    return run_repl(agent, history, config)


__all__ = [
    "HELP",
    "Renderer",
    "ReplState",
    "build_parser",
    "handle_command",
    "main",
    "run_repl",
    "run_turn",
]


if __name__ == "__main__":
    raise SystemExit(main())
