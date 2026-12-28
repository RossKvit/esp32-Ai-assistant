import io
import wave

import pytest

from app.audio import duration_seconds, is_silent, parse_audio, pcm_to_wav, read_limited
from app.contracts import AppError

PCM = b"".join(value.to_bytes(2, "little", signed=True) for value in range(-800, 800))


def make_wav(rate: int = 16_000, width: int = 2, channels: int = 1) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setframerate(rate)
        wav.setsampwidth(width)
        wav.setnchannels(channels)
        wav.writeframes(bytes(width * channels * 100))
    return buffer.getvalue()


def assert_unsupported(body: bytes, content_type: str) -> str:
    with pytest.raises(AppError) as caught:
        parse_audio(body, content_type)
    assert (caught.value.status, caught.value.code) == (415, "unsupported_audio")
    return caught.value.message


def test_pcm_wav_round_trip():
    assert parse_audio(pcm_to_wav(PCM), "audio/wav") == PCM


def test_wav_header_matches_contract():
    with wave.open(io.BytesIO(pcm_to_wav(PCM)), "rb") as wav:
        assert (wav.getframerate(), wav.getsampwidth(), wav.getnchannels()) == (16_000, 2, 1)
        assert wav.getnframes() == len(PCM) // 2


@pytest.mark.parametrize(
    "content_type", ["audio/l16", "Audio/L16", "audio/l16; rate=16000; channels=1", " audio/L16 ;x=y"]
)
def test_l16_returned_as_is(content_type):
    assert parse_audio(PCM, content_type) == PCM


def test_wav_content_type_ignores_case_and_parameters():
    assert parse_audio(pcm_to_wav(PCM), "Audio/WAV; codecs=1") == PCM


@pytest.mark.parametrize("content_type", ["", "application/json", "audio/mpeg", "audio/l16x"])
def test_other_content_type_rejected(content_type):
    assert_unsupported(PCM, content_type)


@pytest.mark.parametrize(
    ("wav_format", "explanation"),
    [
        ({"rate": 44_100}, "44100"),
        ({"channels": 2}, "каналів 2"),
        ({"width": 1}, "8 біт"),
    ],
)
def test_other_wav_format_rejected_with_reason(wav_format, explanation):
    assert explanation in assert_unsupported(make_wav(**wav_format), "audio/wav")


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not a wav file at all",
        pcm_to_wav(PCM)[:20],  # обірвано посеред заголовка
        pcm_to_wav(PCM)[:36],  # формат є, звуку немає
        make_wav()[:20] + b"\x55\x00" + make_wav()[22:],  # код формату MP3
        make_wav()[:16] + b"\xff\xff\xff\x7f" + make_wav()[20:],  # неможливий розмір блока
    ],
)
def test_broken_wav_rejected(body):
    assert_unsupported(body, "audio/wav")


def test_wav_without_samples_is_empty_pcm():
    # Формат правильний, тож це не 415: закоротким запис визнає маршрут.
    assert parse_audio(pcm_to_wav(b""), "audio/wav") == b""


def test_odd_trailing_byte_dropped():
    assert parse_audio(PCM + b"\x01", "audio/l16") == PCM
    assert parse_audio(pcm_to_wav(PCM)[:-1], "audio/wav") == PCM[:-2]


def test_duration():
    assert duration_seconds(b"") == 0
    assert duration_seconds(bytes(16_000)) == 0.5


async def test_read_limited_accepts_exact_limit():
    async def chunks():
        yield b"abc"
        yield b""
        yield b"de"

    assert await read_limited(chunks(), 5) == b"abcde"


async def test_read_limited_stops_right_after_limit():
    sent = 0

    async def endless():
        nonlocal sent
        while True:
            sent += 1
            yield bytes(10)

    with pytest.raises(AppError) as caught:
        await read_limited(endless(), 25)
    assert (caught.value.status, caught.value.code) == (413, "audio_too_long")
    assert sent == 3


@pytest.mark.parametrize(
    ("samples", "expected"),
    [([], True), ([0] * 100, True), ([0, 49, -49], True), ([0, 50], False), ([0, -32768], False)],
)
def test_is_silent(samples, expected):
    pcm = b"".join(value.to_bytes(2, "little", signed=True) for value in samples)
    assert is_silent(pcm) is expected
