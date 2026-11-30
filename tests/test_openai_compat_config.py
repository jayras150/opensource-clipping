"""Env precedence and CLI wiring for the generic OpenAI-compatible provider."""

import os
from types import SimpleNamespace

import pytest

from clipping.config import build_config
from clipping.providers.base import ProviderConfigError
from clipping.providers.config import openai_compat_config_values
from clipping.providers.validation import validate_analysis_config


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    monkeypatch.setattr(os, "environ", {"PYTHON_DOTENV_DISABLED": "1"})


def test_scoped_names_take_precedence_over_generic_ones():
    values = openai_compat_config_values(environ={
        "OPENAI_COMPAT_BASE_URL": "https://scoped.test/v1",
        "OPENAI_BASE_URL": "https://generic.test/v1",
        "OPENAI_COMPAT_MODEL": "scoped-model",
        "OPENAI_COMPAT_API_KEY": "scoped-key",
        "OPENAI_API_KEY": "generic-key",
    })
    assert values["openai_base_url"] == "https://scoped.test"
    assert values["openai_model"] == "scoped-model"
    assert values["api_key_openai_compat"] == "scoped-key"


def test_generic_names_are_the_fallback():
    values = openai_compat_config_values(environ={
        "OPENAI_BASE_URL": "https://generic.test/v1",
        "OPENAI_COMPAT_MODEL": "generic-model",
        "OPENAI_API_KEY": "generic-key",
    })
    assert values["openai_base_url"] == "https://generic.test"
    assert values["api_key_openai_compat"] == "generic-key"
    # A generic cloud key alone never enables the provider: base URL and model
    # are still required.
    with pytest.raises(ProviderConfigError):
        openai_compat_config_values(environ={"OPENAI_API_KEY": "generic-key"})


@pytest.mark.parametrize("environ", [
    {"OPENAI_COMPAT_MODEL": "m"},                     # no base URL
    {"OPENAI_BASE_URL": "https://gateway.test"},      # no model
    {"OPENAI_BASE_URL": "file:///tmp/x", "OPENAI_COMPAT_MODEL": "m"},
    {"OPENAI_COMPAT_BASE_URL": "https://gateway.test", "OPENAI_COMPAT_MODEL": ""},
])
def test_missing_or_invalid_endpoint_configuration_is_rejected(environ):
    with pytest.raises(ProviderConfigError):
        openai_compat_config_values(environ=environ)


def test_optional_key_defaults_to_empty_and_budget_is_validated():
    values = openai_compat_config_values(environ={
        "OPENAI_COMPAT_BASE_URL": "https://gateway.test",
        "OPENAI_COMPAT_MODEL": "any-model",
    })
    assert values["api_key_openai_compat"] == ""
    assert values["openai_max_tokens"] == 4096
    with pytest.raises(ProviderConfigError):
        openai_compat_config_values(
            {"openai_max_tokens": 0},
            environ={"OPENAI_COMPAT_BASE_URL": "https://gateway.test", "OPENAI_COMPAT_MODEL": "m"},
        )


def test_cli_backfills_openai_fields_from_environment(monkeypatch):
    env = {
        "PYTHON_DOTENV_DISABLED": "1",
        "OPENAI_COMPAT_BASE_URL": "https://gateway.test/v1",
        "OPENAI_COMPAT_MODEL": "operator-model",
        "OPENAI_COMPAT_API_KEY": "synthetic-key",
    }
    monkeypatch.setattr(os, "environ", env)
    cfg = build_config(["--url", "https://example.invalid/video", "--ai-provider", "openai"])
    assert cfg.openai_base_url == "https://gateway.test"
    assert cfg.openai_model == "operator-model"
    assert cfg.api_key_openai_compat == "synthetic-key"


def test_cached_only_openai_run_needs_no_endpoint():
    cfg = SimpleNamespace(ai_provider="openai", load_gemini_json=True, voiceover=False)
    # Neither build_config nor validation may demand an endpoint for a cache rerun.
    validate_analysis_config(cfg, check_cache=False)


def test_openai_validation_needs_no_google_or_nvidia_key():
    cfg = SimpleNamespace(
        ai_provider="openai", api_key_gemini="", api_key_nvidia="",
        openai_base_url="https://gateway.test", openai_model="any-model",
    )
    validate_analysis_config(cfg)
    # Voiceover through the endpoint must not require GOOGLE_API_KEY either.
    cfg.voiceover = True
    validate_analysis_config(cfg)


def test_openai_validation_still_requires_endpoint():
    cfg = SimpleNamespace(ai_provider="openai", api_key_gemini="key")
    with pytest.raises(ProviderConfigError):
        validate_analysis_config(cfg)


def test_provider_choices_include_openai():
    with pytest.raises(SystemExit):
        build_config(["--url", "https://example.invalid/video", "--ai-provider", "ollama"])