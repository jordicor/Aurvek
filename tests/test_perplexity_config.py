"""Perplexity pricing and limits: unset uses defaults, invalid values fail fast."""

import importlib.util
from pathlib import Path

import pytest

import tools
from tools import perplexity

PERPLEXITY_SOURCE = Path(perplexity.__file__)


def _execute_module_copy():
    # A private copy: validation raises before the copy registers its tool.
    spec = importlib.util.spec_from_file_location("perplexity_config_probe", PERPLEXITY_SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("configured", ["", "   "])
def test_blank_search_context_uses_low_and_its_fee(monkeypatch, configured):
    monkeypatch.setenv("PERPLEXITY_SEARCH_CONTEXT_SIZE", configured)
    monkeypatch.delenv("PERPLEXITY_REQUEST_FEE", raising=False)
    # Let the real registration path run against a disposable test registry.
    monkeypatch.setattr(tools, "tools", [])
    monkeypatch.setattr(tools, "function_handlers", {})
    module = _execute_module_copy()
    assert module.PERPLEXITY_SEARCH_CONTEXT_SIZE == "low"
    assert module.PERPLEXITY_REQUEST_FEE == 0.006


def _configure(monkeypatch, name, configured):
    if configured is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, configured)


@pytest.mark.parametrize("configured", [None, "", "   "])
def test_unset_number_uses_default(monkeypatch, configured):
    _configure(monkeypatch, "PERPLEXITY_REQUEST_FEE", configured)
    assert perplexity._env_non_negative_number("PERPLEXITY_REQUEST_FEE", 0.006) == 0.006


def test_configured_number_is_used(monkeypatch):
    monkeypatch.setenv("PERPLEXITY_REQUEST_FEE", "0.02")
    assert perplexity._env_non_negative_number("PERPLEXITY_REQUEST_FEE", 0.006) == 0.02
    monkeypatch.setenv("PERPLEXITY_REQUEST_FEE", "0")
    assert perplexity._env_non_negative_number("PERPLEXITY_REQUEST_FEE", 0.006) == 0.0


@pytest.mark.parametrize(
    ("configured", "message"),
    [
        ("six cents", "must be a number"),
        ("-0.01", "must be finite and non-negative"),
        ("nan", "must be finite and non-negative"),
        ("inf", "must be finite and non-negative"),
    ],
)
def test_invalid_number_fails_fast(monkeypatch, configured, message):
    monkeypatch.setenv("PERPLEXITY_REQUEST_FEE", configured)
    with pytest.raises(RuntimeError, match=f"PERPLEXITY_REQUEST_FEE {message}"):
        perplexity._env_non_negative_number("PERPLEXITY_REQUEST_FEE", 0.006)


@pytest.mark.parametrize("configured", [None, "", "   "])
def test_unset_integer_uses_default(monkeypatch, configured):
    _configure(monkeypatch, "PERPLEXITY_MAX_OUTPUT_TOKENS", configured)
    assert perplexity._env_integer("PERPLEXITY_MAX_OUTPUT_TOKENS", 4096) == 4096


def test_configured_integer_is_used(monkeypatch):
    monkeypatch.setenv("PERPLEXITY_MAX_OUTPUT_TOKENS", "8000")
    assert perplexity._env_integer("PERPLEXITY_MAX_OUTPUT_TOKENS", 4096) == 8000


@pytest.mark.parametrize("configured", ["lots", "4096.5"])
def test_invalid_integer_fails_fast(monkeypatch, configured):
    monkeypatch.setenv("PERPLEXITY_MAX_OUTPUT_TOKENS", configured)
    with pytest.raises(RuntimeError, match="PERPLEXITY_MAX_OUTPUT_TOKENS must be an integer"):
        perplexity._env_integer("PERPLEXITY_MAX_OUTPUT_TOKENS", 4096)


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("PERPLEXITY_INPUT_COST_PER_MILLION", "three", "PERPLEXITY_INPUT_COST_PER_MILLION must be a number"),
        ("PERPLEXITY_OUTPUT_COST_PER_MILLION", "-1", "PERPLEXITY_OUTPUT_COST_PER_MILLION must be finite and non-negative"),
        ("PERPLEXITY_REQUEST_FEE", "abc", "PERPLEXITY_REQUEST_FEE must be a number"),
        ("PERPLEXITY_SEARCH_CONTEXT_SIZE", "huge", "PERPLEXITY_SEARCH_CONTEXT_SIZE must be low, medium or high"),
        ("PERPLEXITY_MAX_OUTPUT_TOKENS", "many", "PERPLEXITY_MAX_OUTPUT_TOKENS must be an integer"),
        ("PERPLEXITY_MAX_OUTPUT_TOKENS", "0", "PERPLEXITY_MAX_OUTPUT_TOKENS must be between 1 and 128000"),
        ("PERPLEXITY_MAX_OUTPUT_TOKENS", "200000", "PERPLEXITY_MAX_OUTPUT_TOKENS must be between 1 and 128000"),
    ],
)
def test_invalid_module_configuration_fails_at_import(monkeypatch, name, value, message):
    monkeypatch.setenv(name, value)

    with pytest.raises(RuntimeError, match=message):
        _execute_module_copy()
