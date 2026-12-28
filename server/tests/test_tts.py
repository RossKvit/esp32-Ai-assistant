"""Синтез перевіряється на справжньому Piper: модель голосу є в образі."""

import asyncio
import logging

import numpy as np
import pytest

from app.config import ConfigError, get_settings
from app.contracts import BYTES_PER_SECOND, SAMPLE_RATE, AppError
from app.providers.tts import CHUNK_BYTES, MAX_SENTENCE_CHARS, PiperTTS, resample, split_sentences

THREE_SENTENCES = "Привіт! Я твій голосовий помічник. Чим можу допомогти?"


@pytest.fixture(scope="module")
def piper() -> PiperTTS:
    return PiperTTS(get_settings())


@pytest.fixture
def synthesized(piper, monkeypatch) -> list[str]:
    """Речення, які вже синтезовано справжнім Piper, у порядку виклику."""
    calls: list[str] = []
    original = piper._synthesize

    def spy(sentence: str) -> bytes:
        calls.append(sentence)
        return original(sentence)

    monkeypatch.setattr(piper, "_synthesize", spy)
    return calls


async def collect(piper: PiperTTS, text: str) -> list[bytes]:
    return [chunk async for chunk in piper.stream(text)]


async def test_real_voice_gives_plausible_audio(piper):
    chunks = await collect(piper, "Зараз двадцять друга година п'ятнадцять хвилин.")

    assert all(0 < len(chunk) <= CHUNK_BYTES and len(chunk) % 2 == 0 for chunk in chunks)
    pcm = b"".join(chunks)
    assert 2 < len(pcm) / BYTES_PER_SECOND < 5
    samples = np.frombuffer(pcm, dtype="<i2").astype(float)
    assert np.sqrt(np.mean(samples**2)) > 1000


async def test_first_sentence_comes_before_the_rest_is_synthesized(piper, synthesized):
    stream = piper.stream(THREE_SENTENCES)
    await anext(stream)
    assert synthesized == ["Привіт!"]

    async for _ in stream:
        pass
    assert synthesized == ["Привіт!", "Я твій голосовий помічник.", "Чим можу допомогти?"]


async def test_closing_the_stream_stops_synthesis(piper, synthesized):
    stream = piper.stream(THREE_SENTENCES)
    await anext(stream)
    await stream.aclose()
    await asyncio.sleep(0.2)
    assert synthesized == ["Привіт!"]


async def test_event_loop_is_free_during_synthesis(piper):
    task = asyncio.create_task(collect(piper, "Це досить довге речення, поки воно озвучується, сервер працює."))
    ticks = 0
    while not task.done():
        await asyncio.sleep(0.001)
        ticks += 1
    assert ticks > 5


async def test_parallel_requests_to_one_model(piper, monkeypatch):
    # Без випадковості однаковий текст дає однаковий звук, тож змішування запитів було б видно.
    monkeypatch.setattr(piper._voice.config, "noise_scale", 0.0)
    monkeypatch.setattr(piper._voice.config, "noise_w_scale", 0.0)
    texts = [THREE_SENTENCES, "Зараз ранок.", "Надворі йде дощ. Візьми парасольку.", "Так."]
    expected = [await collect(piper, text) for text in texts]

    assert await asyncio.gather(*(collect(piper, text) for text in texts)) == expected


@pytest.mark.parametrize("text", ["", "   \n", "...", "…", "?!", "«»", "😀", "**"])
async def test_nothing_to_say(piper, synthesized, text):
    with pytest.raises(AppError) as caught:
        await collect(piper, text)
    assert (caught.value.status, caught.value.code) == (502, "tts_failed")
    assert synthesized == []


async def test_synthesis_error_becomes_app_error_without_text_in_log(piper, monkeypatch, caplog):
    def broken(sentence: str) -> bytes:
        raise RuntimeError(f"не вдалося: {sentence}")

    monkeypatch.setattr(piper, "_synthesize", broken)
    with pytest.raises(AppError) as caught:
        await collect(piper, "Таємниця.")
    assert (caught.value.status, caught.value.code) == (502, "tts_failed")
    assert "Таємниця" not in caught.value.message
    assert "Таємниця" not in caplog.text


async def test_debug_level_does_not_log_the_text(piper, caplog):
    root = logging.getLogger()
    previous = root.level
    root.setLevel(logging.DEBUG)
    try:
        await collect(piper, "Таємниця.")
    finally:
        root.setLevel(previous)
    assert "Таємниця" not in caplog.text


def test_unknown_voice_is_a_config_error(monkeypatch):
    monkeypatch.setenv("TTS_VOICE", "uk_UA-nobody")
    with pytest.raises(ConfigError, match="uk_UA-nobody"):
        PiperTTS(get_settings())


def test_split_sentences():
    assert split_sentences("Так! Справді? Ну… добре.\nОсь і т. д. та інше.") == [
        "Так!",
        "Справді?",
        "Ну. добре.",
        "Ось і т. д. та інше.",
    ]
    assert split_sentences("Це «Кобзар», **книга** 😀.") == ["Це Кобзар, книга ."]
    assert split_sentences("Температура 3.5 градуса.") == ["Температура 3.5 градуса."]


@pytest.mark.parametrize("text", ["слово " * 200, "одне слово, " * 100, "а" * 1000])
def test_long_sentence_is_split_without_losing_text(text):
    parts = split_sentences(text)
    assert len(parts) > 1
    assert all(len(part) <= MAX_SENTENCE_CHARS for part in parts)
    assert "".join(parts).replace(" ", "") == text.replace(" ", "")


def test_long_sentence_is_split_after_a_comma():
    assert all(part.endswith(",") for part in split_sentences("одне слово, " * 100))


def tone(frequency: float, rate: int) -> np.ndarray:
    return (10_000 * np.sin(2 * np.pi * frequency * np.arange(rate) / rate)).astype(np.int16)


def test_resampling_keeps_pitch_and_duration():
    result = resample(tone(440, 22_050), 22_050)
    assert result.dtype == np.int16
    assert abs(len(result) - SAMPLE_RATE) <= 1
    # Тон триває секунду, тож номер найвищого стовпчика спектра дорівнює частоті в Гц.
    assert abs(int(np.argmax(np.abs(np.fft.rfft(result)))) - 440) <= 1


def test_resampling_filters_out_what_16_khz_cannot_hold():
    # Без фільтра тон 10 кГц перетворився б на чутний призвук 6 кГц.
    result = resample(tone(10_000, 22_050), 22_050)[1000:-1000]
    assert np.abs(result).max() < 100


def test_16_khz_voice_is_left_as_is():
    samples = tone(440, SAMPLE_RATE)
    assert resample(samples, SAMPLE_RATE) is samples
