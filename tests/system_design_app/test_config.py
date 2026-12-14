import datetime as dt
from pathlib import Path

import pytest

from system_design_app.config import ConfigError, load_config


def _write_env(tmp_path: Path, content: str) -> Path:
    env_file = tmp_path / ".env"
    env_file.write_text(content, encoding="utf-8")
    return env_file


def test_load_config_reads_required_and_optional_fields(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    env_file = _write_env(
        tmp_path,
        "TELEGRAM_BOT_TOKEN=abc123\nTELEGRAM_CHAT_ID=999\nGEMINI_API_KEY=test-key\n",
    )

    cfg = load_config(env_file=env_file)

    assert cfg.telegram_bot_token == "abc123"
    assert cfg.telegram_chat_id == "999"
    assert cfg.gemini_api_key == "test-key"
    assert cfg.gemini_model == "gemini-flash-latest"


def test_load_config_missing_token_raises(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    env_file = _write_env(tmp_path, "TELEGRAM_CHAT_ID=999\n")

    with pytest.raises(ConfigError):
        load_config(env_file=env_file)


def test_load_config_blank_gemini_key_is_none(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    env_file = _write_env(
        tmp_path,
        "TELEGRAM_BOT_TOKEN=abc123\nTELEGRAM_CHAT_ID=999\nGEMINI_API_KEY=\n",
    )

    cfg = load_config(env_file=env_file)

    assert cfg.gemini_api_key is None


def _load(tmp_path, monkeypatch, send_not_before: str | None = None):
    """SEND_NOT_BEFORE goes in through the environment, as the workflow sets
    it, so monkeypatch restores it and nothing leaks into later tests."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    if send_not_before is None:
        monkeypatch.delenv("SEND_NOT_BEFORE", raising=False)
    else:
        monkeypatch.setenv("SEND_NOT_BEFORE", send_not_before)
    env_file = _write_env(tmp_path, "TELEGRAM_BOT_TOKEN=abc123\nTELEGRAM_CHAT_ID=999\n")
    return load_config(env_file=env_file)


@pytest.mark.parametrize("unset", [None, "", "  "])
def test_send_not_before_defaults_to_none(tmp_path, monkeypatch, unset):
    assert _load(tmp_path, monkeypatch, unset).send_not_before is None


def test_send_not_before_is_parsed_as_a_time(tmp_path, monkeypatch):
    assert _load(tmp_path, monkeypatch, "12:55").send_not_before == dt.time(12, 55)


@pytest.mark.parametrize("bad", ["1pm", "25:00", "12.55", "12:55:00"])
def test_send_not_before_rejects_anything_but_hh_mm(tmp_path, monkeypatch, bad):
    with pytest.raises(ConfigError, match="SEND_NOT_BEFORE"):
        _load(tmp_path, monkeypatch, bad)
