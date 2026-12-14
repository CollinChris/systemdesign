"""Environment-based configuration for system_design_app."""

from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DATA_DIR = PROJECT_ROOT / "data"
CONTENT_BANK_PATH = DATA_DIR / "content_bank.json"
STATE_PATH = DATA_DIR / "state.json"

DEFAULT_GEMINI_MODEL = "gemini-flash-latest"
# Free-tier quotas are per model (20 requests/model/day, Sep 2026), so a second
# model is a second budget as well as a fallback for "high demand" 503s.
DEFAULT_GEMINI_FALLBACK_MODEL = "gemini-flash-lite-latest"
# Top up while there is still a week of stock at one send a day, and add
# enough to make the trigger fire rarely rather than every few days.
LOW_STOCK_THRESHOLD = 7
GENERATE_BATCH_SIZE = 10


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


@dataclass(frozen=True)
class Config:
    telegram_bot_token: str
    telegram_chat_id: str
    gemini_api_key: str | None
    gemini_model: str = DEFAULT_GEMINI_MODEL
    gemini_fallback_model: str | None = DEFAULT_GEMINI_FALLBACK_MODEL
    # Asia/Singapore wall-clock time before which a run stands down. None
    # (the default) means any time, which is what a manual run wants.
    send_not_before: dt.time | None = None


def _parse_send_not_before(raw: str) -> dt.time | None:
    if not raw:
        return None
    try:
        hour, minute = raw.split(":")
        return dt.time(int(hour), int(minute))
    except ValueError as exc:
        raise ConfigError(
            f"SEND_NOT_BEFORE must be HH:MM (24-hour, Singapore time), got {raw!r}"
        ) from exc


def load_config(env_file: Path | None = None) -> Config:
    """Load configuration from the environment, reading `.env` first."""
    load_dotenv(dotenv_path=env_file or PROJECT_ROOT / ".env")

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token:
        raise ConfigError("TELEGRAM_BOT_TOKEN is not set")
    if not chat_id:
        raise ConfigError("TELEGRAM_CHAT_ID is not set")

    api_key = os.environ.get("GEMINI_API_KEY", "").strip() or None
    model = os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL
    fallback = (
        os.environ.get("GEMINI_FALLBACK_MODEL", "").strip()
        or DEFAULT_GEMINI_FALLBACK_MODEL
    )

    return Config(
        telegram_bot_token=token,
        telegram_chat_id=chat_id,
        gemini_api_key=api_key,
        gemini_model=model,
        gemini_fallback_model=fallback or None,
        send_not_before=_parse_send_not_before(
            os.environ.get("SEND_NOT_BEFORE", "").strip()
        ),
    )
