#!/usr/bin/env python3
"""Надсилає WAV на сервер асистента й зберігає озвучену відповідь.

Лише стандартна бібліотека й синтаксис Python 3.10: скрипт запускають прямо на Mac.

    python3 scripts/talk.py question.wav --out answer.wav
"""

import argparse
import http.client
import json
import os
import sys
import time
import wave
from urllib.parse import urlsplit

SAMPLE_RATE = 16_000
SAMPLE_BYTES = 2
# Стільки ESP32 читає з мікрофона за раз: 256 відліків, 16 мс.
CHUNK_BYTES = 256 * SAMPLE_BYTES
# Більше за REQUEST_TIMEOUT_SECONDS сервера, щоб побачити його власну відповідь 504.
TIMEOUT_SECONDS = 60


class TalkError(Exception):
    """Помилка, текст якої показуємо користувачу без traceback."""


def read_token() -> str:
    token = os.environ.get("DEVICE_TOKEN", "").strip()
    if not token:
        raise TalkError("Не задано змінну оточення DEVICE_TOKEN (див. server/README.md)")
    # Інакше http.client показав би сам токен у тексті своєї помилки.
    if not (token.isascii() and token.isprintable()):
        raise TalkError("DEVICE_TOKEN містить недопустимі символи")
    return token


def parse_url(url: str) -> tuple[str, int, str]:
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        host = None
    if not host or parts.scheme != "http":
        raise TalkError(f"Неправильна адреса {url}: потрібна на зразок http://localhost:8010")
    return host, port or 80, parts.path.rstrip("/") + "/v1/talk"


def read_file(path: str) -> bytes:
    try:
        with open(path, "rb") as file:
            return file.read()
    except OSError as error:
        raise TalkError(f"Не вдалося прочитати {path}: {error.strerror}") from None


def read_pcm(path: str) -> bytes:
    # Без заголовка сервер не може перевірити формат, тож перевіряємо тут.
    try:
        with wave.open(path, "rb") as wav:
            actual = (wav.getframerate(), wav.getsampwidth(), wav.getnchannels())
            pcm = wav.readframes(wav.getnframes())
    except OSError as error:
        raise TalkError(f"Не вдалося прочитати {path}: {error.strerror}") from None
    except (wave.Error, EOFError):
        raise TalkError(f"{path} — не WAV із PCM") from None
    if actual != (SAMPLE_RATE, SAMPLE_BYTES, 1):
        raise TalkError(
            f"{path}: {actual[0]} Гц, {actual[1] * 8} біт, каналів: {actual[2]}. "
            "Потрібно 16000 Гц, 16 біт, моно (команда afconvert є в server/README.md)"
        )
    return pcm


def server_error(response: http.client.HTTPResponse) -> TalkError:
    raw = response.read()
    try:
        body = json.loads(raw)
        text = f"{body['error']}: {body['message']}"
    except (ValueError, KeyError, TypeError):
        # Не наш формат: можливо, на цьому порту інший сервер.
        text = raw[:200].decode("utf-8", "replace").strip() or response.reason
    return TalkError(f"Сервер відповів {response.status} — {text}")


def read_audio(response: http.client.HTTPResponse) -> tuple[bytes, float, str | None]:
    """Повертає звук, момент першого байта й опис обриву, якщо відповідь неповна."""
    audio = bytearray()
    first_byte_at = 0.0
    problem = None
    try:
        # read1 віддає те, що вже надійшло; read чекав би на повний буфер і спотворив би час.
        while chunk := response.read1(4096):
            if not audio:
                first_byte_at = time.monotonic()
            audio += chunk
        # За наявності Content-Length read1 мовчки завершується й на обірваній відповіді.
        if response.length:
            problem = "з'єднання обірвалося"
    except TimeoutError:
        problem = f"немає даних понад {TIMEOUT_SECONDS} с"
    except (http.client.HTTPException, OSError):
        problem = "з'єднання обірвалося"
    if problem is None and len(audio) % SAMPLE_BYTES:
        problem = "непарна кількість байтів"
    return bytes(audio), first_byte_at, problem


def save_wav(path: str, pcm: bytes) -> None:
    try:
        with wave.open(path, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(SAMPLE_BYTES)
            wav.setframerate(SAMPLE_RATE)
            wav.writeframes(pcm[: len(pcm) - len(pcm) % SAMPLE_BYTES])
    except OSError as error:
        raise TalkError(f"Не вдалося записати {path}: {error.strerror}") from None


def talk(path: str, url: str, out: str, chunked: bool) -> None:
    token = read_token()
    host, port, route = parse_url(url)
    headers = {"Authorization": f"Bearer {token}"}
    if chunked:
        pcm = read_pcm(path)
        # Ітератор без Content-Length http.client сам надсилає як Transfer-Encoding: chunked.
        body = (pcm[i : i + CHUNK_BYTES] for i in range(0, len(pcm), CHUNK_BYTES))
        headers["Content-Type"] = "audio/l16"
    else:
        # Файл іде як є: неправильний формат має відхилити сам сервер.
        body = read_file(path)
        headers["Content-Type"] = "audio/wav"

    connection = http.client.HTTPConnection(host, port, timeout=TIMEOUT_SECONDS)
    try:
        try:
            connection.connect()
        except OSError as error:
            raise TalkError(f"Немає з'єднання з {host}:{port}: {error}") from None

        started_at = time.monotonic()
        try:
            try:
                connection.request("POST", route, body=body, headers=headers)
            except (BrokenPipeError, ConnectionResetError):
                # Сервер міг відмовити, не дочитавши запис (401, 413): причина — у відповіді.
                pass
            sent_at = time.monotonic()
            response = connection.getresponse()
            if response.status != 200:
                raise server_error(response)
        except TimeoutError:
            raise TalkError(f"Сервер не відповів за {TIMEOUT_SECONDS} с") from None
        except (http.client.HTTPException, OSError):
            raise TalkError("Сервер закрив з'єднання, не надіславши повної відповіді") from None

        content_type = response.getheader("Content-Type", "")
        if content_type.split(";")[0].strip().lower() != "audio/l16":
            raise TalkError(f"Замість звуку сервер надіслав {content_type or 'невідомий тип'}")
        audio, first_byte_at, problem = read_audio(response)
        finished_at = time.monotonic()
    finally:
        connection.close()

    if len(audio) < SAMPLE_BYTES:
        raise TalkError(f"Сервер не надіслав звуку{': ' + problem if problem else ''}")
    save_wav(out, audio)
    duration = len(audio) / (SAMPLE_RATE * SAMPLE_BYTES)
    print(f"Перший байт звуку: {first_byte_at - sent_at:.2f} с після надсилання запису")
    print(f"Загальний час:     {finished_at - started_at:.2f} с")
    print(f"Відповідь:         {out} ({duration:.1f} с звуку)")
    if problem:
        raise TalkError(f"Відповідь неповна: {problem}. Збережено те, що надійшло")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Надіслати WAV асистенту й зберегти відповідь.",
        epilog="Токен береться лише зі змінної оточення DEVICE_TOKEN.",
    )
    parser.add_argument("wav", help="запис: WAV, 16 кГц, 16 біт, моно")
    parser.add_argument("--url", default="http://localhost:8010", help="адреса сервера (%(default)s)")
    parser.add_argument("--out", default="answer.wav", help="куди зберегти відповідь (%(default)s)")
    parser.add_argument(
        "--chunked", action="store_true", help="надсилати PCM шматками по 16 мс, як ESP32"
    )
    args = parser.parse_args()
    try:
        talk(args.wav, args.url, args.out, args.chunked)
    except TalkError as error:
        print(f"Помилка: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
