"""Runtime configuration loaded from the environment and the local .env."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from .tools.web_search import DEFAULT_DDG_URL, SUPPORTED_PROVIDERS

DEFAULT_MODEL = "deepseek-flash"
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MAX_STEPS = 20
REASONING_EFFORT = "high"


class ConfigError(Exception):
    """Raised when required configuration is missing or invalid."""


@dataclass(frozen=True)
class Config:
    api_key: str
    model: str = DEFAULT_MODEL
    base_url: str = DEFAULT_BASE_URL
    max_steps: int = DEFAULT_MAX_STEPS
    reasoning_effort: str = REASONING_EFFORT
    web_enabled: bool = True
    web_search_provider: str = "ddg"
    web_allow_private: bool = False
    web_proxy: str | None = None
    web_trust_env: bool = False
    tavily_api_key: str = ""
    bocha_api_key: str = ""
    searxng_url: str = ""
    web_ddg_url: str = DEFAULT_DDG_URL


def _load_dotenv() -> None:
    path = Path.cwd() / ".env"
    if path.is_file():
        load_dotenv(path, override=False)


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    lowered = raw.lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be a boolean (1/0, true/false, yes/no, on/off), got {raw!r}")


def load_config(model: str | None = None, *, offline: bool = False) -> Config:
    _load_dotenv()

    api_key = os.environ.get("PA_API_KEY", "").strip()
    if not api_key:
        raise ConfigError("PA_API_KEY is not set. Copy .env.example to .env and fill in the key.")

    max_steps = _int("PA_MAX_STEPS", DEFAULT_MAX_STEPS)
    if max_steps < 1:
        raise ConfigError("PA_MAX_STEPS must be at least 1")

    web_enabled = _bool("PA_WEB", True)
    if offline:
        web_enabled = False

    provider = os.environ.get("PA_WEB_SEARCH_PROVIDER", "").strip().lower() or "ddg"
    if provider not in SUPPORTED_PROVIDERS:
        supported = ", ".join(SUPPORTED_PROVIDERS)
        raise ConfigError(f"PA_WEB_SEARCH_PROVIDER must be one of ({supported}), got {provider!r}")

    return Config(
        api_key=api_key,
        model=(model or os.environ.get("PA_MODEL", "").strip() or DEFAULT_MODEL),
        base_url=os.environ.get("PA_BASE_URL", "").strip() or DEFAULT_BASE_URL,
        max_steps=max_steps,
        web_enabled=web_enabled,
        web_search_provider=provider,
        web_allow_private=_bool("PA_WEB_ALLOW_PRIVATE", False),
        web_proxy=os.environ.get("PA_WEB_PROXY", "").strip() or None,
        web_trust_env=_bool("PA_WEB_TRUST_ENV", False),
        tavily_api_key=os.environ.get("TAVILY_API_KEY", "").strip(),
        bocha_api_key=os.environ.get("BOCHA_API_KEY", "").strip(),
        searxng_url=os.environ.get("SEARXNG_URL", "").strip(),
        web_ddg_url=os.environ.get("PA_WEB_DDG_URL", "").strip() or DEFAULT_DDG_URL,
    )
