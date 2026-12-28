"""Спільні типи та інтерфейси. Модулі залежать від них, а не один від одного."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol

SAMPLE_RATE = 16_000
BYTES_PER_SECOND = 32_000  # 16 біт, моно


@dataclass(frozen=True)
class Turn:
    """Один обмін репліками в історії розмови."""

    user: str
    assistant: str


@dataclass(frozen=True)
class Answer:
    transcript: str  # порожньо, якщо мови не чути
    reply: str


class AppError(Exception):
    """Помилка, яку сервер повертає клієнту як {"error": code, "message": message}.

    code — англійською, бо ESP32 показує його на OLED, а шрифт не має кирилиці.
    """

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class LLM(Protocol):
    async def answer_audio(self, wav: bytes, history: list[Turn]) -> Answer: ...

    async def answer_text(self, text: str, history: list[Turn]) -> str: ...


class TTS(Protocol):
    # Звичайний def, а не async def: виклик одразу повертає ітератор, без await.
    def stream(self, text: str) -> AsyncIterator[bytes]: ...  # PCM 16 кГц / 16 біт / моно
