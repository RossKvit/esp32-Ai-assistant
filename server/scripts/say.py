"""Озвучує текст у WAV, щоб послухати голос без сервера, ключа й інтернету.

З папки server/:
  docker run --rm --network none -v "$PWD":/srv esp32-assistant-test \
      python -m scripts.say "Привіт! Як справи?" sample.wav
"""

import argparse
import asyncio
import sys
import time
import wave

from app.config import ConfigError, Settings
from app.contracts import BYTES_PER_SECOND, SAMPLE_RATE, AppError
from app.providers.tts import PiperTTS


async def say(text: str, path: str) -> None:
    # Для синтезу ключі не потрібні, а Settings без них не створюється.
    tts = PiperTTS(Settings(gemini_api_key="unused", device_token="unused"))

    started = time.perf_counter()
    first = None
    pcm = bytearray()
    async for chunk in tts.stream(text):
        if first is None:
            first = time.perf_counter() - started
        pcm += chunk
    total = time.perf_counter() - started

    with wave.open(path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)
    print(f"{path}: {len(pcm) / BYTES_PER_SECOND:.2f} с звуку")
    print(f"До першого шматка {first:.3f} с, увесь синтез {total:.3f} с")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Озвучити текст у WAV")
    parser.add_argument("text", help="текст для озвучення")
    parser.add_argument("output", nargs="?", default="sample.wav", help="файл WAV (sample.wav)")
    args = parser.parse_args()
    try:
        asyncio.run(say(args.text, args.output))
    except (AppError, ConfigError) as error:
        sys.exit(str(error))
