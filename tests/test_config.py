"""Tests for environment and .env configuration."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from personal_agent.config import (
    DEFAULT_BASE_URL,
    DEFAULT_MAX_STEPS,
    DEFAULT_MODEL,
    Config,
    ConfigError,
    load_config,
)
from personal_agent.tools.web_search import DEFAULT_DDG_URL

PA_VARIABLES = (
    "PA_API_KEY",
    "PA_MODEL",
    "PA_BASE_URL",
    "PA_MAX_STEPS",
    "PA_WEB",
    "PA_WEB_SEARCH_PROVIDER",
    "PA_WEB_ALLOW_PRIVATE",
    "PA_WEB_PROXY",
    "PA_WEB_TRUST_ENV",
    "TAVILY_API_KEY",
    "BOCHA_API_KEY",
    "SEARXNG_URL",
    "PA_WEB_DDG_URL",
)


@pytest.fixture
def clean_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    original = dict(os.environ)
    monkeypatch.chdir(tmp_path)
    for name in PA_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    yield tmp_path
    os.environ.clear()
    os.environ.update(original)


def test_missing_api_key_is_rejected(clean_environment: Path) -> None:
    with pytest.raises(ConfigError, match="PA_API_KEY"):
        load_config()


def test_defaults(clean_environment: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PA_API_KEY", "key")

    config = load_config()

    assert config.api_key == "key"
    assert config.model == DEFAULT_MODEL
    assert config.base_url == DEFAULT_BASE_URL
    assert config.max_steps == DEFAULT_MAX_STEPS
    assert config.web_enabled is True
    assert config.web_search_provider == "ddg"
    assert config.web_allow_private is False
    assert config.web_proxy is None
    assert config.web_trust_env is False
    assert config.tavily_api_key == ""
    assert config.bocha_api_key == ""
    assert config.searxng_url == ""
    assert config.web_ddg_url == DEFAULT_DDG_URL


def test_config_backwards_compat_single_arg() -> None:
    cfg = Config(api_key="only-key")
    assert cfg.api_key == "only-key"
    assert cfg.web_enabled is True
    assert cfg.web_search_provider == "ddg"
    assert cfg.web_ddg_url == DEFAULT_DDG_URL


def test_dotenv_is_loaded(clean_environment: Path) -> None:
    (clean_environment / ".env").write_text(
        "PA_API_KEY=file-key\nPA_MODEL=file-model\nPA_BASE_URL=http://file-host\n",
        encoding="utf-8",
    )

    config = load_config()

    assert config.api_key == "file-key"
    assert config.model == "file-model"
    assert config.base_url == "http://file-host"


def test_real_environment_wins_over_dotenv(
    clean_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (clean_environment / ".env").write_text(
        "PA_API_KEY=file-key\nPA_MODEL=file-model\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PA_MODEL", "env-model")

    assert load_config().model == "env-model"


def test_model_argument_wins(clean_environment: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PA_API_KEY", "key")
    monkeypatch.setenv("PA_MODEL", "env-model")

    assert load_config("cli-model").model == "cli-model"


def test_invalid_max_steps_is_rejected(
    clean_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PA_API_KEY", "key")
    monkeypatch.setenv("PA_MAX_STEPS", "0")

    with pytest.raises(ConfigError, match="PA_MAX_STEPS"):
        load_config()


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", "Yes", "on"])
def test_boolean_env_truthy_values(
    clean_environment: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("PA_API_KEY", "key")
    monkeypatch.setenv("PA_WEB", raw)
    monkeypatch.setenv("PA_WEB_ALLOW_PRIVATE", raw)
    monkeypatch.setenv("PA_WEB_TRUST_ENV", raw)

    cfg = load_config()
    assert cfg.web_enabled is True
    assert cfg.web_allow_private is True
    assert cfg.web_trust_env is True


@pytest.mark.parametrize("raw", ["0", "false", "FALSE", "No", "off"])
def test_boolean_env_falsy_values(
    clean_environment: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("PA_API_KEY", "key")
    monkeypatch.setenv("PA_WEB", raw)
    monkeypatch.setenv("PA_WEB_ALLOW_PRIVATE", raw)
    monkeypatch.setenv("PA_WEB_TRUST_ENV", raw)

    cfg = load_config()
    assert cfg.web_enabled is False
    assert cfg.web_allow_private is False
    assert cfg.web_trust_env is False


@pytest.mark.parametrize("var", ["PA_WEB", "PA_WEB_ALLOW_PRIVATE", "PA_WEB_TRUST_ENV"])
def test_invalid_boolean_env_is_rejected(
    clean_environment: Path, monkeypatch: pytest.MonkeyPatch, var: str
) -> None:
    monkeypatch.setenv("PA_API_KEY", "key")
    monkeypatch.setenv(var, "maybe")

    with pytest.raises(ConfigError, match=var):
        load_config()


def test_offline_flag_forces_web_disabled(
    clean_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PA_API_KEY", "key")
    monkeypatch.setenv("PA_WEB", "1")

    cfg = load_config(offline=True)
    assert cfg.web_enabled is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("ddg", "ddg"), ("TAVILY", "tavily"), (" Bocha ", "bocha"), ("SearXNG", "searxng")],
)
def test_supported_search_providers(
    clean_environment: Path, monkeypatch: pytest.MonkeyPatch, raw: str, expected: str
) -> None:
    monkeypatch.setenv("PA_API_KEY", "key")
    monkeypatch.setenv("PA_WEB_SEARCH_PROVIDER", raw)

    assert load_config().web_search_provider == expected


def test_invalid_search_provider_is_rejected(
    clean_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PA_API_KEY", "key")
    monkeypatch.setenv("PA_WEB_SEARCH_PROVIDER", "bing")

    with pytest.raises(ConfigError, match="PA_WEB_SEARCH_PROVIDER"):
        load_config()


def test_web_keys_proxy_and_urls_are_loaded(
    clean_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PA_API_KEY", "key")
    monkeypatch.setenv("PA_WEB_PROXY", "  http://127.0.0.1:8080  ")
    monkeypatch.setenv("TAVILY_API_KEY", "tv-key")
    monkeypatch.setenv("BOCHA_API_KEY", "bc-key")
    monkeypatch.setenv("SEARXNG_URL", "http://127.0.0.1:8888")
    monkeypatch.setenv("PA_WEB_DDG_URL", "http://127.0.0.1:9999/html/")

    cfg = load_config()
    assert cfg.web_proxy == "http://127.0.0.1:8080"
    assert cfg.tavily_api_key == "tv-key"
    assert cfg.bocha_api_key == "bc-key"
    assert cfg.searxng_url == "http://127.0.0.1:8888"
    assert cfg.web_ddg_url == "http://127.0.0.1:9999/html/"

    monkeypatch.setenv("PA_WEB_PROXY", "   ")
    assert load_config().web_proxy is None
