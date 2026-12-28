"""GeminiLLM: справжній SDK, але замість мережі — підставний HTTP-транспорт.

Так перевіряється й тіло запиту, яке SDK насправді надсилає, і розбір відповіді.
"""

import asyncio
import base64
import json
import logging
import traceback

import httpx2
import pytest
from google import genai
from google.genai import types

from app.config import get_settings
from app.contracts import Answer, AppError, Turn
from app.prompts import AUDIO_PROMPT, SYSTEM_PROMPT
from app.providers.llm import GeminiLLM

KEY = "test-gemini-key"
WAV = b"RIFF\x00\xfb\xff\xfe"


def make_llm(handler) -> GeminiLLM:
    llm = GeminiLLM(get_settings())
    llm._client = genai.Client(
        api_key=KEY,
        http_options=types.HttpOptions(
            httpx_async_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
        ),
    )
    return llm


def respond(text: str | None, finish_reason: str = "STOP", requests: list | None = None):
    """Обробник, що повертає відповідь у форматі generateContent."""

    def handler(request):
        if requests is not None:
            requests.append(request)
        parts = [] if text is None else [{"text": text}]
        return httpx2.Response(
            200,
            json={
                "candidates": [
                    {"content": {"role": "model", "parts": parts}, "finishReason": finish_reason}
                ]
            },
        )

    return handler


def respond_json(transcript: str, reply: str, requests: list | None = None):
    body = json.dumps({"transcript": transcript, "reply": reply}, ensure_ascii=False)
    return respond(body, requests=requests)


def fail(status: int, message: str = "boom"):
    def handler(request):
        return httpx2.Response(
            status, json={"error": {"code": status, "message": message, "status": "SOME_STATUS"}}
        )

    return handler


async def test_audio_answer_and_request():
    requests = []
    llm = make_llm(respond_json(" Котра година? ", " Полудень. ", requests))

    answer = await llm.answer_audio(WAV, [])

    assert answer == Answer(transcript="Котра година?", reply="Полудень.")
    assert requests[0].url.path.endswith("/models/gemini-3.5-flash-lite:generateContent")
    body = json.loads(requests[0].content)
    audio = body["contents"][-1]["parts"][0]["inlineData"]
    assert audio["mime_type"] == "audio/wav"
    # SDK кодує в base64 з алфавітом для URL
    assert base64.urlsafe_b64decode(audio["data"]) == WAV
    assert body["systemInstruction"]["parts"][0]["text"] == AUDIO_PROMPT
    config = body["generationConfig"]
    assert config["responseMimeType"] == "application/json"
    assert config["responseJsonSchema"]["required"] == ["transcript", "reply"]


async def test_text_answer_and_request():
    requests = []
    llm = make_llm(respond(" Привіт! \n", requests=requests))

    assert await llm.answer_text("Привіт", []) == "Привіт!"

    body = json.loads(requests[0].content)
    assert body["contents"] == [{"role": "user", "parts": [{"text": "Привіт"}]}]
    assert body["systemInstruction"]["parts"][0]["text"] == SYSTEM_PROMPT


def test_reply_rules_are_shared():
    """Правила для озвучення (числа словами тощо) однакові для голосу й тексту."""
    assert "двадцять друга година п'ятнадцять хвилин" in SYSTEM_PROMPT
    assert AUDIO_PROMPT.startswith(SYSTEM_PROMPT)


async def test_model_comes_from_settings(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "gemini-test-model")
    requests = []
    await make_llm(respond("Так.", requests=requests)).answer_text("?", [])
    assert "/models/gemini-test-model:" in requests[0].url.path


@pytest.mark.parametrize("invented_reply", ["", "Зараз полудень."])
async def test_silence_gives_empty_answer(invented_reply):
    llm = make_llm(respond_json("  ", invented_reply))
    assert await llm.answer_audio(WAV, []) == Answer(transcript="", reply="")


async def test_history_is_sent_in_order():
    history = [Turn("Хто такий Шевченко?", "Поет."), Turn("Де він народився?", "У Моринцях.")]
    expected = [
        ("user", "Хто такий Шевченко?"),
        ("model", "Поет."),
        ("user", "Де він народився?"),
        ("model", "У Моринцях."),
    ]
    requests = []

    await make_llm(respond_json("А коли?", "Давно.", requests)).answer_audio(WAV, history)
    await make_llm(respond("Давно.", requests=requests)).answer_text("А коли?", history)

    assert len(requests) == 2
    for request in requests:
        contents = json.loads(request.content)["contents"]
        assert [(c["role"], c["parts"][0]["text"]) for c in contents[:-1]] == expected
        assert contents[-1]["role"] == "user"


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (429, (429, "rate_limited")),
        (504, (504, "timeout")),
        (400, (502, "llm_failed")),
        (403, (502, "llm_failed")),
        (404, (502, "llm_failed")),
        (500, (502, "llm_failed")),
        (503, (502, "llm_failed")),
    ],
)
async def test_api_errors(monkeypatch, status, expected):
    monkeypatch.setattr("app.providers.llm.RETRY_DELAYS", ())
    with pytest.raises(AppError) as caught:
        await make_llm(fail(status, "secret google text")).answer_audio(WAV, [])
    assert (caught.value.status, caught.value.code) == expected
    assert "secret google text" not in caught.value.message


def fail_times(count: int, status: int, requests: list):
    """Помилка для перших count запитів, далі звичайна відповідь."""

    def handler(request):
        requests.append(request)
        return (fail(status) if len(requests) <= count else respond("Полудень."))(request)

    return handler


async def test_overload_is_retried(monkeypatch):
    monkeypatch.setattr("app.providers.llm.RETRY_DELAYS", (0, 0))
    requests = []
    assert await make_llm(fail_times(2, 503, requests)).answer_text("Година?", []) == "Полудень."
    assert len(requests) == 3


@pytest.mark.parametrize(("status", "attempts"), [(503, 3), (500, 1), (429, 1)])
async def test_retries_are_limited(monkeypatch, status, attempts):
    monkeypatch.setattr("app.providers.llm.RETRY_DELAYS", (0, 0))
    requests = []
    with pytest.raises(AppError):
        await make_llm(fail_times(99, status, requests)).answer_text("Година?", [])
    assert len(requests) == attempts


async def test_timeout(monkeypatch):
    monkeypatch.setenv("REQUEST_TIMEOUT_SECONDS", "0.05")

    async def handler(request):
        await asyncio.sleep(10)

    with pytest.raises(AppError) as caught:
        await make_llm(handler).answer_text("?", [])
    assert (caught.value.status, caught.value.code) == (504, "timeout")


async def test_cancellation_is_not_swallowed():
    started = asyncio.Event()

    async def handler(request):
        started.set()
        await asyncio.sleep(10)

    task = asyncio.create_task(make_llm(handler).answer_text("?", []))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def _network_down(request):
    raise httpx2.ConnectError("no network")


def _prompt_blocked(request):
    return httpx2.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}})


@pytest.mark.parametrize(
    "handler",
    [
        pytest.param(_network_down, id="network"),
        pytest.param(_prompt_blocked, id="prompt-blocked"),
        pytest.param(respond(None, "SAFETY"), id="reply-blocked"),
        pytest.param(respond('{"transcript": "Привіт", "rep', "MAX_TOKENS"), id="truncated"),
        pytest.param(respond(None), id="no-text"),
        pytest.param(respond("не JSON"), id="broken-json"),
        pytest.param(respond('{"transcript": "Привіт"}'), id="missing-field"),
        pytest.param(respond_json("Привіт", "  "), id="empty-reply"),
        pytest.param(lambda request: httpx2.Response(200, text="<html>"), id="not-api"),
    ],
)
async def test_bad_audio_responses(handler):
    with pytest.raises(AppError) as caught:
        await make_llm(handler).answer_audio(WAV, [])
    assert (caught.value.status, caught.value.code) == (502, "llm_failed")


@pytest.mark.parametrize(
    "handler",
    [
        pytest.param(respond(""), id="empty"),
        pytest.param(respond("Обірва", "MAX_TOKENS"), id="truncated"),
        pytest.param(_prompt_blocked, id="prompt-blocked"),
    ],
)
async def test_bad_text_responses(handler):
    with pytest.raises(AppError) as caught:
        await make_llm(handler).answer_text("?", [])
    assert (caught.value.status, caught.value.code) == (502, "llm_failed")


async def test_key_is_not_leaked(caplog):
    """Навіть якщо Google процитує ключ у помилці, а рівень логів — DEBUG."""
    caplog.set_level(logging.DEBUG)
    sent_keys = []

    def handler(request):
        sent_keys.append(request.headers["x-goog-api-key"])
        assert KEY not in str(request.url)
        return fail(403, f"Consumer 'api_key:{KEY}' has been suspended")(request)

    with pytest.raises(AppError) as caught:
        await make_llm(handler).answer_audio(WAV, [])

    assert sent_keys == [KEY]
    assert "has been suspended" in caplog.text  # причина в логах є, а ключа немає
    assert KEY not in caplog.text
    assert KEY not in caught.value.message
    assert KEY not in "".join(traceback.format_exception(caught.value))


async def test_conversation_is_not_logged(caplog):
    caplog.set_level(logging.DEBUG)
    secret = "таємна розмова"

    await make_llm(respond_json(secret, secret)).answer_audio(WAV, [Turn(secret, secret)])
    with pytest.raises(AppError):
        await make_llm(respond(f'{{"transcript": "{secret}"}}')).answer_audio(WAV, [])

    assert secret not in caplog.text
