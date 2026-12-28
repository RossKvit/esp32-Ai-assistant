import traceback

import pytest
from fastapi.testclient import TestClient

from app.config import ConfigError, get_settings
from app.contracts import AppError


def test_defaults():
    settings = get_settings()
    assert settings.llm_model == "gemini-3.5-flash-lite"
    assert settings.tts_voice == "uk_UA-tetiana-high"
    assert settings.max_record_seconds == 30
    assert settings.history_turns == 10
    assert settings.session_ttl_minutes == 30
    assert settings.request_timeout_seconds == 30
    assert settings.log_level == "INFO"
    assert settings.log_transcripts is False
    assert get_settings() is settings


def test_values_from_environment(monkeypatch):
    monkeypatch.setenv("MAX_RECORD_SECONDS", "12")
    monkeypatch.setenv("LOG_TRANSCRIPTS", "true")
    monkeypatch.setenv("VOICE_DIR", "/tmp/voices")
    settings = get_settings()
    assert settings.max_record_seconds == 12
    assert settings.log_transcripts is True
    assert str(settings.voice_dir) == "/tmp/voices"


def test_empty_optional_value_means_default(monkeypatch):
    monkeypatch.setenv("TTS_VOICE", "")
    monkeypatch.setenv("HISTORY_TURNS", "")
    settings = get_settings()
    assert settings.tts_voice == "uk_UA-tetiana-high"
    assert settings.history_turns == 10


@pytest.mark.parametrize("name", ["GEMINI_API_KEY", "DEVICE_TOKEN"])
@pytest.mark.parametrize("value", [None, "", "   "])
def test_missing_secret_is_explained(monkeypatch, name, value):
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError) as caught:
        get_settings()
    assert f"{name}: не задано" in str(caught.value)


def test_secrets_do_not_leak(monkeypatch):
    settings = get_settings()
    assert settings.gemini_api_key.get_secret_value() == "test-gemini-key"
    assert "test-gemini-key" not in repr(settings)
    assert "test-device-token" not in repr(settings)

    # Помилка в іншому полі теж не має показувати ключ, навіть у traceback.
    get_settings.cache_clear()
    monkeypatch.setenv("HISTORY_TURNS", "багато")
    with pytest.raises(ConfigError) as caught:
        get_settings()
    text = "".join(traceback.format_exception(caught.value))
    assert "HISTORY_TURNS: неправильне значення" in text
    assert "test-gemini-key" not in text
    assert "test-device-token" not in text


def test_app_error_fields():
    error = AppError(415, "unsupported_audio", "Потрібен WAV 16 кГц")
    assert (error.status, error.code, error.message) == (
        415,
        "unsupported_audio",
        "Потрібен WAV 16 кГц",
    )
    assert str(error) == "Потрібен WAV 16 кГц"


async def test_fakes_return_values_and_errors(fake_llm, fake_tts):
    assert (await fake_llm.answer_audio(b"wav", [])).transcript
    assert await fake_llm.answer_text("Привіт", [])
    assert b"".join([chunk async for chunk in fake_tts.stream("Привіт")])
    assert fake_tts.closed

    fake_llm.error = AppError(429, "rate_limited", "Ліміт")
    with pytest.raises(AppError):
        await fake_llm.answer_text("Привіт", [])

    fake_tts.error, fake_tts.error_after = AppError(502, "tts_failed", "Збій"), 1
    received = []
    with pytest.raises(AppError):
        async for chunk in fake_tts.stream("Привіт"):
            received.append(chunk)
    assert received == [fake_tts.chunks[0]]


def test_health():
    from app.main import app

    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
