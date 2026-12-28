"""Налаштування сервера. Беруться лише зі змінних оточення: файл .env передає compose."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigError(Exception):
    """Неправильні налаштування; текст призначено для користувача."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # Рядок «TTS_VOICE=» у .env дає порожнє значення: тоді діє стандартне.
        env_ignore_empty=True,
        # Інакше текст помилки pydantic містив би введені значення, зокрема ключ.
        hide_input_in_errors=True,
    )

    gemini_api_key: SecretStr
    device_token: SecretStr

    llm_model: str = "gemini-3.5-flash-lite"
    tts_voice: str = "uk_UA-tetiana-high"
    voice_dir: Path = Path("/opt/voices")

    max_record_seconds: int = Field(default=30, gt=0)
    history_turns: int = Field(default=10, ge=0)
    session_ttl_minutes: float = Field(default=30, gt=0)
    request_timeout_seconds: float = Field(default=30, gt=0)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_transcripts: bool = False

    @field_validator("gemini_api_key", "device_token")
    @classmethod
    def _not_blank(cls, value: SecretStr) -> SecretStr:
        # Пробіли навколо значення — типовий слід копіювання.
        stripped = value.get_secret_value().strip()
        if not stripped:
            raise ValueError("порожнє значення")
        return SecretStr(stripped)


@lru_cache
def get_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as error:
        problems = []
        for item in error.errors(include_input=False, include_url=False):
            name = str(item["loc"][0]).upper()
            if name in ("GEMINI_API_KEY", "DEVICE_TOKEN"):
                problems.append(f"  {name}: не задано, а без цього значення сервер не працює")
            else:
                problems.append(f"  {name}: неправильне значення ({item['msg']})")
        message = "Сервер не запущено, перевір налаштування в server/.env:\n" + "\n".join(problems)
    # Поза except: початкова помилка не потрапляє в ланцюжок, а з ним і в лог.
    raise ConfigError(message)
