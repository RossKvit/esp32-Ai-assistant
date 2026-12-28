"""Синтез мови через Piper: текст → PCM 16 кГц / 16 біт / моно."""

import asyncio
import logging
import re
from collections.abc import AsyncIterator

import numpy as np
import soxr
from piper_tts import PiperVoice

from app.config import ConfigError, Settings
from app.contracts import SAMPLE_RATE, AppError

# На рівні DEBUG Piper пише в лог сам текст, тобто обходить LOG_TRANSCRIPTS=false.
logging.getLogger("piper_tts").setLevel(logging.INFO)

_log = logging.getLogger(__name__)

# У ESP32 мало пам'яті. Число парне, тож шматок не розриває 16-бітний відлік.
CHUNK_BYTES = 4096

# Близько 12 с звуку. Довше речення затримало б перший звук, бо Piper віддає його лише цілим.
MAX_SENTENCE_CHARS = 200

# Piper читає ці знаки вголос: «відкриті лапки», «зірочка», емодзі — англійською.
# Квадратні дужки прибираємо, бо [[...]] для нього означає готові фонеми, а не текст.
_UNSPOKEN = re.compile(r'[«»„“”"*`#_\[\]\u2190-\u2bff\ufe0f\u200d\U0001f000-\U0001faff]')
# Три крапки він теж вимовляє словами.
_ELLIPSIS = re.compile(r"…|\.{2,}")
# Мала літера після крапки — зазвичай скорочення («і т. д. та інше»), там не ділимо.
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?![a-zа-яіїєґ])")


def split_sentences(text: str) -> list[str]:
    """Ділить текст на частини для синтезу; ті, де нічого вимовляти, відкидає."""
    text = _ELLIPSIS.sub(".", _UNSPOKEN.sub("", text))
    parts = []
    for line in text.splitlines():
        for sentence in _SENTENCE_END.split(line):
            parts.extend(_split_long(sentence.strip()))
    return [part for part in parts if any(char.isalnum() for char in part)]


def _split_long(sentence: str) -> list[str]:
    parts = []
    while len(sentence) > MAX_SENTENCE_CHARS:
        window = sentence[:MAX_SENTENCE_CHARS]
        # Після коми пауза природна; надто ранню кому пропускаємо, щоб не дробити дрібно.
        cut = max(window.rfind(mark) for mark in (", ", "; ", ": ", " — ", " – ")) + 1
        if cut < MAX_SENTENCE_CHARS // 2:
            cut = window.rfind(" ")
        if cut <= 0:
            cut = MAX_SENTENCE_CHARS
        parts.append(sentence[:cut].strip())
        sentence = sentence[cut:].strip()
    return [*parts, sentence]


def resample(samples: np.ndarray, source_rate: int) -> np.ndarray:
    """Переводить звук у 16 кГц. soxr фільтрує частоти понад 8 кГц, інакше вони дали б призвуки."""
    if source_rate == SAMPLE_RATE:
        return samples
    return soxr.resample(samples, source_rate, SAMPLE_RATE)


class PiperTTS:
    def __init__(self, settings: Settings):
        model = settings.voice_dir / f"{settings.tts_voice}.onnx"
        if not model.is_file():
            raise ConfigError(f"Голос TTS_VOICE={settings.tts_voice} не знайдено в {settings.voice_dir}")
        self._voice = PiperVoice.load(model)

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        spoken = False
        # Наступне речення синтезується лише тоді, коли читач попросив ще: якщо він
        # від'єднався й закрив генератор, решту тексту не озвучуємо.
        for sentence in split_sentences(text):
            try:
                pcm = await asyncio.to_thread(self._synthesize, sentence)
            except Exception as error:
                # Без тексту речення: розмову в лог не пишемо.
                _log.error("Помилка синтезу Piper: %s", type(error).__name__)
                raise AppError(502, "tts_failed", "Не вдалося озвучити відповідь") from error
            for start in range(0, len(pcm), CHUNK_BYTES):
                spoken = True
                yield pcm[start : start + CHUNK_BYTES]
        if not spoken:
            raise AppError(502, "tts_failed", "У відповіді немає тексту для озвучення")

    def _synthesize(self, sentence: str) -> bytes:
        # Власне блокування не потрібне: Piper сам захищає espeak-ng (ESPEAK_LOCK),
        # а InferenceSession.run в onnxruntime дозволяє одночасні виклики.
        return b"".join(
            resample(chunk.audio_int16_array, chunk.sample_rate).astype("<i2").tobytes()
            for chunk in self._voice.synthesize(sentence)
        )
