"""Перетворення й перевірка звуку. Усередині сервера звук — лише PCM 16 кГц / 16 біт / моно."""

import io
import wave
from collections.abc import AsyncIterator

import numpy as np

from app.contracts import BYTES_PER_SECOND, SAMPLE_RATE, AppError

SAMPLE_WIDTH = 2  # байтів на відлік
CHANNELS = 1
# Навіть тиха кімната дає більше; менше буває, коли мікрофон від'єднано.
SILENCE_PEAK = 50  # із 32 767


def parse_audio(body: bytes, content_type: str) -> bytes:
    """Повертає PCM із тіла запиту або кидає AppError 415."""
    media_type = content_type.partition(";")[0].strip().lower()
    if media_type == "audio/l16":
        pcm = body
    elif media_type == "audio/wav":
        pcm = _wav_to_pcm(body)
    else:
        raise _unsupported(
            f"Тип «{media_type or 'не вказано'}» не підтримується, потрібен audio/l16 або audio/wav"
        )
    # Непарний байт — імовірно, обірваний кінець потоку: через нього не варто втрачати весь запис.
    return pcm[: len(pcm) - len(pcm) % SAMPLE_WIDTH]


def pcm_to_wav(pcm: bytes) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(CHANNELS)
        wav.setsampwidth(SAMPLE_WIDTH)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)
    return buffer.getvalue()


def duration_seconds(pcm: bytes) -> float:
    return len(pcm) / BYTES_PER_SECOND


def is_silent(pcm: bytes) -> bool:
    """Чи порожній запис. На повну тишу модель вигадує відповідь, спираючись на історію розмови."""
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.int32)
    return samples.size == 0 or int(np.abs(samples).max()) < SILENCE_PEAK


async def read_limited(chunks: AsyncIterator[bytes], max_bytes: int) -> bytes:
    """Збирає потік, але кидає AppError 413, щойно він перевищив max_bytes."""
    body = bytearray()
    async for chunk in chunks:
        # Перевірка до додавання: зайве не потрапляє в пам'ять.
        if len(body) + len(chunk) > max_bytes:
            raise AppError(413, "audio_too_long", "Запис задовгий")
        body += chunk
    return bytes(body)


def _wav_to_pcm(body: bytes) -> bytes:
    try:
        with wave.open(io.BytesIO(body), "rb") as wav:
            rate, width, channels = wav.getframerate(), wav.getsampwidth(), wav.getnchannels()
            pcm = wav.readframes(wav.getnframes())
    except (wave.Error, EOFError, RuntimeError):
        # wave.Error — неправильна структура або стиснений звук, EOFError — файл обірвано,
        # RuntimeError — розмір блока в заголовку виходить за межі файлу.
        raise _unsupported("WAV пошкоджено або звук у ньому не PCM") from None

    problems = []
    if rate != SAMPLE_RATE:
        problems.append(f"частота {rate} Гц замість {SAMPLE_RATE}")
    if width != SAMPLE_WIDTH:
        problems.append(f"{width * 8} біт замість {SAMPLE_WIDTH * 8}")
    if channels != CHANNELS:
        problems.append(f"каналів {channels} замість {CHANNELS}")
    if problems:
        raise _unsupported("Непідтримуваний формат WAV: " + ", ".join(problems))
    return pcm


def _unsupported(message: str) -> AppError:
    return AppError(415, "unsupported_audio", message)
