"""Спільне для всіх тестів: підставне оточення, LLM і TTS без інтернету та ключа."""

import os
from collections.abc import AsyncIterator

import pytest

# До імпорту app: app.main перевіряє налаштування вже під час імпорту.
os.environ["GEMINI_API_KEY"] = "test-gemini-key"
os.environ["DEVICE_TOKEN"] = "test-device-token"

from app.config import get_settings  # noqa: E402
from app.contracts import Answer, Turn  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_settings():
    """Тести змінюють оточення через monkeypatch, тож кеш не має переживати тест."""
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class FakeLLM:
    """Підставний LLM. error — виняток, який кине кожен виклик; calls — отримані аргументи."""

    def __init__(
        self,
        answer: Answer = Answer(transcript="Котра година?", reply="Зараз полудень."),
        error: Exception | None = None,
    ):
        self.answer = answer
        self.error = error
        self.calls: list[tuple[bytes | str, list[Turn]]] = []

    async def answer_audio(self, wav: bytes, history: list[Turn]) -> Answer:
        self.calls.append((wav, list(history)))
        if self.error:
            raise self.error
        return self.answer

    async def answer_text(self, text: str, history: list[Turn]) -> str:
        self.calls.append((text, list(history)))
        if self.error:
            raise self.error
        return self.answer.reply


class FakeTTS:
    """Підставний TTS.

    error кидається після error_after шматків: 0 — ще до першого звуку,
    більше — обрив посеред відповіді. closed стає True, коли генератор
    завершено або закрито, тож ним можна перевірити скасування синтезу.
    """

    def __init__(
        self,
        chunks: tuple[bytes, ...] = (b"\x01\x00" * 256, b"\x02\x00" * 256),
        error: Exception | None = None,
        error_after: int = 0,
    ):
        self.chunks = chunks
        self.error = error
        self.error_after = error_after
        self.calls: list[str] = []
        self.closed = False

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        self.calls.append(text)
        try:
            for index, chunk in enumerate(self.chunks):
                if self.error and index == self.error_after:
                    raise self.error
                yield chunk
            if self.error and self.error_after >= len(self.chunks):
                raise self.error
        finally:
            self.closed = True


@pytest.fixture
def fake_llm() -> FakeLLM:
    return FakeLLM()


@pytest.fixture
def fake_tts() -> FakeTTS:
    return FakeTTS()
