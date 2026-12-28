"""scripts/talk.py проти підставного HTTP-сервера.

unittest, а не pytest: скрипт працює на Mac із Python 3.10, де бібліотек проєкту немає,
тож той самий тест має запускатися і там:

    python3 -m unittest tests/test_talk_script.py
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "talk.py"
TOKEN = "test-device-token"
QUESTION = bytes(range(256)) * 10  # 2560 байтів: п'ять шматків по 512
ANSWER = b"\x01\x00" * 300 + b"\x02\x00" * 300
AUDIO_TYPE = "audio/l16; rate=16000; channels=1"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def read_body(self) -> tuple[bytes, list[int]]:
        if self.headers.get("Transfer-Encoding") != "chunked":
            return self.rfile.read(int(self.headers["Content-Length"])), []
        body, sizes = b"", []
        while size := int(self.rfile.readline(), 16):
            body += self.rfile.read(size)
            self.rfile.readline()
            sizes.append(size)
        self.rfile.readline()
        return body, sizes

    def write_chunk(self, data: bytes) -> None:
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))

    def do_POST(self):
        mode = self.server.mode
        self.close_connection = True
        if mode != "reject_early":
            body, sizes = self.read_body()
            self.server.requests.append((self.path, dict(self.headers), body, sizes))
        if mode in ("error", "reject_early"):
            payload = json.dumps({"error": "audio_too_long", "message": "Запис задовгий"}).encode()
            self.send_response(413)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if mode == "html":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"hi")
            return
        self.send_response(200)
        self.send_header("Content-Type", AUDIO_TYPE)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        if mode != "empty":
            self.write_chunk(ANSWER[:600])
            if mode == "broken":
                return  # без завершального шматка: обрив посеред відповіді
            time.sleep(0.5)
            self.write_chunk(ANSWER[600:])
        self.wfile.write(b"0\r\n\r\n")


def write_wav(path: Path, pcm: bytes, rate: int = 16_000) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(pcm)


class TalkScriptTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.question = Path(folder.name) / "question.wav"
        self.out = Path(folder.name) / "answer.wav"
        write_wav(self.question, QUESTION)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.mode = "ok"
        self.server.requests = []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def run_script(self, *args: str, token: str | None = TOKEN, url: str | None = None):
        env = {k: v for k, v in os.environ.items() if k != "DEVICE_TOKEN"}
        env["PYTHONIOENCODING"] = "utf-8"
        if token is not None:
            env["DEVICE_TOKEN"] = token
        command = [sys.executable, str(SCRIPT), str(self.question)]
        command += ["--url", url or self.url, "--out", str(self.out), *args]
        result = subprocess.run(command, env=env, capture_output=True, encoding="utf-8", timeout=30)
        output = result.stdout + result.stderr
        self.assertNotIn("Traceback", output)
        self.assertNotIn(TOKEN, output)
        return result

    def saved_pcm(self) -> bytes:
        with wave.open(str(self.out), "rb") as wav:
            self.assertEqual(
                (wav.getframerate(), wav.getsampwidth(), wav.getnchannels()), (16_000, 2, 1)
            )
            return wav.readframes(wav.getnframes())

    def test_plain_sends_wav_and_saves_answer(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        path, headers, body, _ = self.server.requests[0]
        self.assertEqual(path, "/v1/talk")
        self.assertEqual(headers["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(headers["Content-Type"], "audio/wav")
        self.assertEqual(body, self.question.read_bytes())
        self.assertEqual(self.saved_pcm(), ANSWER)

    def test_chunked_sends_raw_pcm_like_esp32(self):
        result = self.run_script("--chunked")
        self.assertEqual(result.returncode, 0, result.stderr)
        _, headers, body, sizes = self.server.requests[0]
        self.assertNotIn("Content-Length", headers)
        self.assertEqual(headers["Content-Type"], "audio/l16")
        self.assertEqual(body, QUESTION)
        self.assertEqual(sizes, [512] * 5)
        self.assertEqual(self.saved_pcm(), ANSWER)

    def test_first_byte_is_reported_before_the_end(self):
        # Підставний сервер чекає 0,5 с між шматками відповіді.
        first, total = map(float, re.findall(r"(\d+\.\d+) с(?: після|\n)", self.run_script().stdout))
        self.assertGreaterEqual(total - first, 0.4)

    def test_server_error_is_readable(self):
        self.server.mode = "error"
        for args in ((), ("--chunked",)):
            result = self.run_script(*args)
            self.assertEqual(result.returncode, 1)
            self.assertIn("413 — audio_too_long: Запис задовгий", result.stderr)
        self.assertFalse(self.out.exists())

    def test_early_rejection_has_no_traceback(self):
        # Чи встигне клієнт прочитати відповідь до розриву, залежить від ОС.
        self.server.mode = "reject_early"
        write_wav(self.question, b"\x00" * 20_000_000)
        for args in ((), ("--chunked",)):
            result = self.run_script(*args)
            self.assertEqual(result.returncode, 1)
            self.assertRegex(result.stderr, "audio_too_long|закрив з'єднання")

    def test_broken_answer_is_saved_but_reported(self):
        self.server.mode = "broken"
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Відповідь неповна", result.stderr)
        self.assertEqual(self.saved_pcm(), ANSWER[:600])

    def test_answer_without_audio_is_error(self):
        for mode, text in (("empty", "не надіслав звуку"), ("html", "text/html")):
            self.server.mode = mode
            result = self.run_script()
            self.assertEqual(result.returncode, 1)
            self.assertIn(text, result.stderr)
        self.assertFalse(self.out.exists())

    def test_bad_token_is_not_sent_or_shown(self):
        for token in (None, "  ", f"{TOKEN}\nx", f"{TOKEN}ї"):
            result = self.run_script(token=token)
            self.assertEqual(result.returncode, 1)
            self.assertIn("DEVICE_TOKEN", result.stderr)
        self.assertEqual(self.server.requests, [])

    def test_chunked_rejects_wrong_format_locally(self):
        write_wav(self.question, QUESTION, rate=44_100)
        result = self.run_script("--chunked")
        self.assertEqual(result.returncode, 1)
        self.assertIn("44100 Гц", result.stderr)
        self.question.write_bytes(b"not a wav")
        self.assertIn("не WAV", self.run_script("--chunked").stderr)
        self.assertEqual(self.server.requests, [])

    def test_bad_address(self):
        # Порт 1 на localhost ніхто не слухає.
        for url, text in (
            ("http://127.0.0.1:1", "Немає з'єднання"),
            ("localhost:8010", "Неправильна адреса"),
            ("http://localhost:abc", "Неправильна адреса"),
        ):
            result = self.run_script(url=url)
            self.assertEqual(result.returncode, 1)
            self.assertIn(text, result.stderr)

    def test_missing_file(self):
        self.question.unlink()
        for args in ((), ("--chunked",)):
            result = self.run_script(*args)
            self.assertEqual(result.returncode, 1)
            self.assertIn("Не вдалося прочитати", result.stderr)


if __name__ == "__main__":
    unittest.main()
