import pytest

from chat.services.warmup import _env_int


@pytest.mark.parametrize("raw_value", [None, "", "   "])
def test_unset_or_blank_warmup_setting_uses_default(monkeypatch, raw_value):
    if raw_value is None:
        monkeypatch.delenv("CHAT_WARMUP_TTL_SECONDS", raising=False)
    else:
        monkeypatch.setenv("CHAT_WARMUP_TTL_SECONDS", raw_value)

    assert _env_int("CHAT_WARMUP_TTL_SECONDS", 45) == 45


def test_valid_warmup_setting_is_used(monkeypatch):
    monkeypatch.setenv("CHAT_WARMUP_CACHE_SIZE", "128")

    assert _env_int("CHAT_WARMUP_CACHE_SIZE", 512) == 128


@pytest.mark.parametrize(
    ("raw_value", "message"),
    [
        ("many", "CHAT_WARMUP_CACHE_SIZE must be an integer"),
        ("1.5", "CHAT_WARMUP_CACHE_SIZE must be an integer"),
        ("0", "CHAT_WARMUP_CACHE_SIZE must be a positive integer"),
        ("-3", "CHAT_WARMUP_CACHE_SIZE must be a positive integer"),
    ],
)
def test_invalid_warmup_setting_fails_fast(monkeypatch, raw_value, message):
    monkeypatch.setenv("CHAT_WARMUP_CACHE_SIZE", raw_value)

    with pytest.raises(RuntimeError, match=message):
        _env_int("CHAT_WARMUP_CACHE_SIZE", 512)
