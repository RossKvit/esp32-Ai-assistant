"""Маршрути, помилки, потокова відповідь і логи з підставними LLM і TTS."""

import asyncio
import logging

import pytest
from fastapi.testclient import TestClient

from app import main
from app.audio import pcm_to_wav
from app.config import ConfigError
from app.contracts import Answer, AppError, Turn

TOKEN = "test-device-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
PCM_HEADERS = {**AUTH, "Content-Type": "audio/l16"}
WAV_HEADERS = {**AUTH, "Content-Type": "audio/wav"}
SECOND = b"\x01\x02" * 16_000
SOUND = b"\x01\x00" * 256 + b"\x02\x00" * 256


@pytest.fixture(autouse=True)
def providers(monkeypatch, fake_llm, fake_tts):
    monkeypatch.setattr(main, "GeminiLLM", lambda settings: fake_llm)
    monkeypatch.setattr(main, "PiperTTS", lambda settings: fake_tts)


@pytest.fixture
def client():
    with TestClient(main.app) as client:
        yield client


def talk(client, content=SECOND, **headers):
    return client.post("/v1/talk", content=content, headers={**PCM_HEADERS, **headers})


def assert_error(response, status, code):
    assert response.status_code == status
    assert response.headers["content-type"] == "application/json"
    body = response.json()
    assert body.keys() == {"error", "message"}
    assert body["error"] == code
    assert body["message"]


# --- Успішні запити ---


def test_health_needs_no_token(client, fake_llm):
    response = client.get("/health")
    assert (response.status_code, response.json()) == (200, {"status": "ok"})
    assert fake_llm.calls == []


def test_talk_returns_sound(client, fake_llm, fake_tts):
    response = talk(client)
    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/l16; rate=16000; channels=1"
    assert response.content == SOUND
    assert fake_llm.calls == [(pcm_to_wav(SECOND), [])]
    assert fake_tts.calls == ["Зараз полудень."]
    assert fake_tts.closed


def test_chunked_plain_and_wav_give_same_result(client, fake_llm):
    # Генератор httpx надсилає без Content-Length; шматки навмисно непарні.
    chunks = (SECOND[i : i + 511] for i in range(0, len(SECOND), 511))
    responses = [
        talk(client),
        talk(client, chunks),
        client.post("/v1/talk", content=pcm_to_wav(SECOND), headers=WAV_HEADERS),
    ]
    assert [(r.status_code, r.content) for r in responses] == [(200, SOUND)] * 3
    assert "content-length" not in responses[1].request.headers
    assert {wav for wav, _ in fake_llm.calls} == {pcm_to_wav(SECOND)}


def test_ask(client, fake_llm):
    response = client.post("/v1/ask", json={"text": " Привіт "}, headers=AUTH)
    assert (response.status_code, response.json()) == (200, {"reply": "Зараз полудень."})
    assert fake_llm.calls == [("Привіт", [])]


# --- Таблиця помилок ---


@pytest.mark.parametrize(
    ("content", "status", "code"),
    [
        (b"", 400, "audio_too_short"),
        (b"\0\x10" * 4799, 400, "audio_too_short"),
        (b"\0\x10" * 4800, 200, None),
    ],
)
def test_minimum_duration(client, content, status, code):
    response = talk(client, content)
    if code:
        assert_error(response, status, code)
    else:
        assert response.status_code == status


@pytest.mark.parametrize("method_path", ["POST /v1/talk", "POST /v1/ask", "DELETE /v1/session"])
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}])
def test_unauthorized(client, method_path, headers):
    # Битий JSON: перевірка токена має бути раніше за розбір тіла.
    method, path = method_path.split()
    response = client.request(method, path, content=b"{", headers=headers)
    assert_error(response, 401, "unauthorized")


def test_maximum_duration(client, fake_llm):
    main.app.state.settings.max_record_seconds = 1
    assert talk(client).status_code == 200
    wav = pcm_to_wav(SECOND)
    assert client.post("/v1/talk", content=wav, headers=WAV_HEADERS).status_code == 200
    fake_llm.calls.clear()

    # Ледь довший за межу проходить читання, але не точну перевірку.
    assert_error(talk(client, SECOND + b"\0\0"), 413, "audio_too_long")
    assert_error(talk(client, SECOND * 2), 413, "audio_too_long")
    assert fake_llm.calls == []


def test_unsupported_audio(client):
    assert_error(talk(client, **{"Content-Type": "audio/mpeg"}), 415, "unsupported_audio")
    without_type = client.post("/v1/talk", content=SECOND, headers=AUTH)
    assert_error(without_type, 415, "unsupported_audio")


def test_silent_recording_is_not_sent_to_llm(client, fake_llm):
    response = client.post("/v1/talk", content=bytes(32_000), headers=PCM_HEADERS)
    assert_error(response, 422, "no_speech")
    assert fake_llm.calls == []


def test_no_speech(client, fake_llm, fake_tts):
    fake_llm.answer = Answer(transcript="", reply="")
    assert_error(talk(client), 422, "no_speech")
    assert fake_tts.calls == []


@pytest.mark.parametrize(
    ("status", "code"), [(429, "rate_limited"), (502, "llm_failed"), (504, "timeout")]
)
def test_llm_errors(client, fake_llm, status, code):
    fake_llm.error = AppError(status, code, "Помилка")
    assert_error(talk(client), status, code)
    assert_error(client.post("/v1/ask", json={"text": "?"}, headers=AUTH), status, code)


def test_tts_error_before_first_chunk(client, fake_tts):
    fake_tts.error = AppError(502, "tts_failed", "Помилка")
    assert_error(talk(client), 502, "tts_failed")


def test_tts_without_sound(client, fake_tts):
    fake_tts.chunks = ()
    assert_error(talk(client), 502, "tts_failed")


@pytest.mark.parametrize("slow", ["llm", "tts"])
def test_timeout(client, monkeypatch, fake_llm, fake_tts, slow):
    cancelled = []

    async def hang():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(slow)
            raise

    async def slow_answer(wav, history):
        await hang()

    async def slow_stream(text):
        await hang()
        yield b""

    main.app.state.settings.request_timeout_seconds = 0.05
    if slow == "llm":
        monkeypatch.setattr(fake_llm, "answer_audio", slow_answer)
    else:
        monkeypatch.setattr(fake_tts, "stream", slow_stream)
    assert_error(talk(client), 504, "timeout")
    assert cancelled == [slow]


def test_unknown_routes_and_methods(client):
    assert_error(client.get("/nothing"), 404, "not_found")
    assert_error(client.get("/docs"), 404, "not_found")
    assert_error(client.get("/openapi.json"), 404, "not_found")
    assert_error(client.post("/v1/talk/", headers=AUTH), 404, "not_found")
    response = client.get("/v1/talk")
    assert_error(response, 405, "method_not_allowed")
    assert response.headers["allow"] == "POST"


@pytest.mark.parametrize("body", [b"", b"{", b"[]", b"{}", b'{"text": 5}', b'{"text": "  "}', b"\xff"])
def test_ask_invalid_body(client, fake_llm, body):
    assert_error(client.post("/v1/ask", content=body, headers=AUTH), 422, "invalid_request")
    assert fake_llm.calls == []


def test_ask_too_long(client):
    response = client.post("/v1/ask", json={"text": "a" * 9000}, headers=AUTH)
    assert_error(response, 413, "text_too_long")


def test_unexpected_error_hides_details(client, fake_llm, caplog):
    fake_llm.error = RuntimeError("таємна подробиця")
    response = talk(client)
    assert_error(response, 500, "internal_error")
    assert "таємна" not in response.text + caplog.text
    # Місце помилки в лозі є, інакше її не знайти.
    assert "RuntimeError" in caplog.text
    assert "answer_audio" in caplog.text


# --- Історія ---


def test_history_is_kept_per_device(client, fake_llm):
    turn = Turn("Котра година?", "Зараз полудень.")
    talk(client, **{"X-Device-Id": "a"})
    talk(client, **{"X-Device-Id": "a"})
    talk(client, **{"X-Device-Id": "b"})
    talk(client)
    talk(client, **{"X-Device-Id": "default"})
    assert [history for _, history in fake_llm.calls] == [[], [turn], [], [], [turn]]


def test_ask_shares_history_with_talk(client, fake_llm):
    client.post("/v1/ask", json={"text": "Привіт"}, headers=AUTH)
    talk(client)
    assert fake_llm.calls[1][1] == [Turn("Привіт", "Зараз полудень.")]


def test_failed_requests_do_not_change_history(client, fake_llm, fake_tts):
    error = AppError(502, "llm_failed", "Помилка")
    fake_llm.error = error
    talk(client)
    client.post("/v1/ask", json={"text": "Привіт"}, headers=AUTH)
    fake_llm.error, fake_tts.error = None, error
    talk(client)
    fake_tts.error = None
    talk(client)
    assert fake_llm.calls[-1][1] == []


def test_delete_session(client, fake_llm):
    talk(client, **{"X-Device-Id": "a"})
    talk(client, **{"X-Device-Id": "b"})
    response = client.delete("/v1/session", headers={**AUTH, "X-Device-Id": "a"})
    assert (response.status_code, response.content) == (204, b"")
    talk(client, **{"X-Device-Id": "a"})
    talk(client, **{"X-Device-Id": "b"})
    assert [len(history) for _, history in fake_llm.calls[2:]] == [0, 1]


# --- Поведінка на рівні ASGI: TestClient не вміє від'єднуватися посеред запиту ---


class Connection:
    """Клієнт, який надсилає задані повідомлення й від'єднується, коли встановлено gone."""

    def __init__(self, *messages, headers=PCM_HEADERS):
        self.messages = list(messages)
        self.received = 0
        self.gone = asyncio.Event()
        self.sent = []
        self.scope = {
            "type": "http",
            "method": "POST",
            "path": "/v1/talk",
            "query_string": b"",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        }

    async def receive(self):
        self.received += 1
        if self.messages:
            return self.messages.pop(0)
        await self.gone.wait()
        return {"type": "http.disconnect"}

    async def send(self, message):
        self.sent.append(message)

    async def run(self):
        async with main.app.router.lifespan_context(main.app):
            async with asyncio.timeout(5):
                await main.app(self.scope, self.receive, self.send)

    @property
    def finished(self):
        return bool(self.sent) and self.sent[-1].get("more_body") is False


def body(data=SECOND, more=False):
    return {"type": "http.request", "body": data, "more_body": more}


async def test_body_is_not_read_without_token():
    connection = Connection(body(), headers={"Content-Type": "audio/l16"})
    await connection.run()
    assert connection.sent[0]["status"] == 401
    assert connection.received == 0


async def test_too_long_body_is_not_read_to_the_end():
    # 100 с звуку за межі 30 с.
    connection = Connection(*[body(more=True)] * 100)
    await connection.run()
    assert connection.sent[0]["status"] == 413
    assert connection.received == 31


async def test_first_sound_is_sent_before_synthesis_ends(monkeypatch, fake_tts):
    connection = Connection(body())
    sent_before_second = []

    async def stream(text):
        yield b"\1\0"
        sent_before_second.extend(connection.sent)
        yield b"\2\0"

    monkeypatch.setattr(fake_tts, "stream", stream)
    await connection.run()
    assert [m.get("body") for m in sent_before_second] == [None, b"\1\0"]
    assert connection.finished
    assert all(len(m["body"]) % 2 == 0 for m in connection.sent[1:])


@pytest.mark.parametrize("error", [AppError(502, "tts_failed", "Помилка"), RuntimeError("?")])
async def test_error_mid_stream_leaves_response_unfinished(fake_tts, caplog, error):
    fake_tts.error, fake_tts.error_after = error, 1
    connection = Connection(body())
    await connection.run()
    assert connection.sent[0]["status"] == 200
    assert not connection.finished
    expected = "tts_failed" if isinstance(error, AppError) else "internal_error"
    assert f"error={expected}" in caplog.text


async def test_disconnect_while_uploading(fake_llm, caplog):
    connection = Connection(body(more=True))
    connection.gone.set()
    await connection.run()
    assert connection.sent == []
    assert fake_llm.calls == []
    assert "error=client_disconnected" in caplog.text


async def test_disconnect_cancels_llm(monkeypatch, fake_llm, fake_tts):
    connection = Connection(body())
    cancelled = asyncio.Event()

    async def answer_audio(wav, history):
        connection.gone.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(fake_llm, "answer_audio", answer_audio)
    await connection.run()
    assert cancelled.is_set()
    assert connection.sent == []
    assert fake_tts.calls == []
    assert main.app.state.sessions.history("default") == []


@pytest.mark.parametrize("stuck_in", ["send", "synthesis"])
async def test_disconnect_closes_synthesis(monkeypatch, fake_tts, stuck_in):
    connection = Connection(body())
    closed = []

    async def stream(text):
        try:
            yield b"\1\0"
            if stuck_in == "synthesis":
                connection.gone.set()
                await asyncio.sleep(60)
            yield b"\2\0"
            closed.append("дійшов до кінця")
        finally:
            closed.append("закрито")

    async def send(message):
        connection.sent.append(message)
        if stuck_in == "send" and message.get("body") == b"\2\0":
            connection.gone.set()
            await asyncio.sleep(60)

    monkeypatch.setattr(fake_tts, "stream", stream)
    monkeypatch.setattr(connection, "send", send)
    await connection.run()
    assert closed == ["закрито"]
    assert not connection.finished


# --- Логи ---


@pytest.mark.parametrize("enabled", [False, True])
def test_logs_have_no_secrets(monkeypatch, caplog, fake_llm, enabled):
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("LOG_TRANSCRIPTS", str(enabled))
    caplog.set_level(logging.DEBUG)
    with TestClient(main.app) as client:
        talk(client)
        client.post("/v1/ask", json={"text": "Секретне питання"}, headers=AUTH)
        client.post("/v1/ask", content='{"text": "Секретне', headers=AUTH)
        client.get("/v1/talk", headers={"Authorization": "Bearer wrong-token"})
    for secret in (TOKEN, "test-gemini-key", "wrong-token"):
        assert secret not in caplog.text
    for phrase in ("Котра година?", "Зараз полудень.", "Секретне питання"):
        assert (phrase in caplog.text) is enabled


def test_log_line_has_timings(client, caplog):
    talk(client)
    line = next(r.getMessage() for r in caplog.records if "/v1/talk" in r.getMessage())
    for part in ("status=200", "id=", "device='default'", "audio_s=1.00", "llm_s=", "first_sound_s=", "total_s="):
        assert part in line
    assert "error=" not in line


def test_log_line_has_error_code(client, caplog):
    talk(client, b"")
    assert "status=400" in caplog.text
    assert "error=audio_too_short" in caplog.text


def test_device_id_is_limited_and_cannot_break_log(client, caplog):
    talk(client, **{"X-Device-Id": "a\tb" + "c" * 100})
    assert f"device='ab{'c' * 62}'" in caplog.text


# --- Старт ---


async def test_missing_voice_is_explained_without_traceback(monkeypatch):
    def fail(settings):
        raise ConfigError("Голос не знайдено")

    monkeypatch.setattr(main, "PiperTTS", fail)
    sent = []

    async def receive():
        return {"type": "lifespan.startup"}

    async def send(message):
        sent.append(message)

    with pytest.raises(ConfigError):
        await main.app({"type": "lifespan", "state": {}}, receive, send)
    assert sent == [{"type": "lifespan.startup.failed", "message": "Голос не знайдено"}]
