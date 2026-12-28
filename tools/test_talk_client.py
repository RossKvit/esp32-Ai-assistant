"""Перевіряє HTTP-клієнт прошивки (src/talk_client.cpp) на Mac із підставним сервером.

python3 tools/test_talk_client.py
"""

import os
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORK = Path(tempfile.mkdtemp())
AUDIO = bytes(range(256)) * 20  # 5120 байтів
REPLY = bytes(reversed(range(256))) * 30
OK = b"HTTP/1.1 200 OK\r\ncontent-type: audio/l16\r\ntransfer-encoding: chunked\r\n\r\n"


def chunked(data: bytes, size: int) -> bytes:
    parts = [data[i : i + size] for i in range(0, len(data), size)]
    return b"".join(b"%x\r\n%s\r\n" % (len(p), p) for p in parts) + b"0\r\n\r\n"


def read_request(conn) -> tuple[bytes, bytes]:
    raw = b""
    while not raw.endswith(b"0\r\n\r\n"):
        data = conn.recv(4096)
        if not data:
            break
        raw += data
    head, _, rest = raw.partition(b"\r\n\r\n")
    body = b""
    while rest:
        size, _, rest = rest.partition(b"\r\n")
        n = int(size, 16)
        body, rest = body + rest[:n], rest[n + 2 :]
        if n == 0:
            break
    return head, body


def run(handler, cancel_ms=0, audio=AUDIO, pace=0):
    server = socket.create_server(("127.0.0.1", 0))
    seen = {}

    def serve():
        conn, _ = server.accept()
        with conn:
            try:
                handler(conn, seen)
            except OSError as error:
                seen["error"] = error

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    (WORK / "in").write_bytes(audio)
    (WORK / "out").write_bytes(b"")
    started = time.monotonic()
    result = subprocess.run(
        [WORK / "talk", "127.0.0.1", str(server.getsockname()[1]), WORK / "in", WORK / "out", str(pace), str(cancel_ms)],
        capture_output=True, text=True, timeout=10,
    )
    seen["seconds"] = time.monotonic() - started
    server.close()
    thread.join(5)
    return result.stdout.strip(), (WORK / "out").read_bytes(), seen


def answer(payload: bytes, piece: int = 0, delay: float = 0):
    def handler(conn, seen):
        seen["head"], seen["body"] = read_request(conn)
        for i in range(0, len(payload), piece or len(payload)):
            conn.sendall(payload[i : i + (piece or len(payload))])
            time.sleep(delay)

    return handler


def check(name, condition, details=""):
    print(("✓ " if condition else "✗ ") + name, "" if condition else details)
    return condition


def main() -> bool:
    subprocess.run(
        ["c++", "-std=c++17", "-Wall", "-Wextra", "-fsanitize=undefined", "-g",
         ROOT / "tools/talk_host.cpp", ROOT / "src/talk_client.cpp", "-o", WORK / "talk"], check=True)
    os.environ["DEVICE_TOKEN"] = "test-token"
    ok = True

    out, body, seen = run(answer(OK + chunked(REPLY, 1000)))
    ok &= check("звук і відповідь доходять без змін", out.startswith("complete") and body == REPLY and seen["body"] == AUDIO, out)
    ok &= check("заголовки", b"Authorization: Bearer test-token" in seen["head"] and b"audio/l16" in seen["head"], seen["head"])

    out, body, _ = run(answer(OK + chunked(REPLY[:900], 7), piece=1))
    ok &= check("відповідь по одному байту", out.startswith("complete") and body == REPLY[:900], out)

    out, body, _ = run(answer(OK + chunked(REPLY, 1000)[:-5]))
    ok &= check("обрив без завершального шматка помітно", out.startswith("broken") and body == REPLY, out)

    out, _, _ = run(answer(OK + chunked(REPLY, 1000)[:1500]))
    ok &= check("обрив посеред шматка помітно", out.startswith("broken"), out)

    error = b'{"error":"no_speech","message":"..."}'
    head = b"HTTP/1.1 422 Unprocessable Content\r\nContent-Length: %d\r\n\r\n" % len(error)
    out, _, _ = run(answer(head + error))
    ok &= check("код помилки прочитано", out.startswith("status 422 no_speech"), out)

    def reject(conn, seen):  # як 401: відповідь ще до кінця запису
        conn.recv(200)
        body = b'{"error":"unauthorized"}'
        conn.sendall(b"HTTP/1.1 401 Unauthorized\r\ncontent-length: %d\r\n\r\n%s" % (len(body), body))
        conn.shutdown(socket.SHUT_WR)
        while conn.recv(4096):
            pass

    out, _, _ = run(reject, pace=5)
    ok &= check("дострокова відмова", out.startswith("status 401 unauthorized"), out)

    def silent(conn, seen):
        read_request(conn)
        time.sleep(3)

    out, _, seen = run(silent, cancel_ms=500)
    ok &= check("скасування під час очікування", out.startswith("status 0") and seen["seconds"] < 1.2, f"{out} {seen}")

    def stalled(conn, seen):  # сервер не читає: буфери TCP переповнюються
        time.sleep(3)

    out, _, seen = run(stalled, cancel_ms=500, audio=bytes(8_000_000))
    ok &= check("скасування під час надсилання", seen["seconds"] < 1.5, f"{out} {seen}")

    result = subprocess.run([WORK / "talk", "127.0.0.1", "1", WORK / "in", WORK / "out", "0", "0"], capture_output=True, text=True)
    ok &= check("сервер вимкнено", result.stdout.startswith("open failed"), result.stdout)
    print("готово:", WORK / "talk")
    return ok


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)
