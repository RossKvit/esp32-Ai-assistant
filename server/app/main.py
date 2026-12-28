"""Точка входу FastAPI: з'єднує звук, історію, LLM і синтез у маршрути."""

import asyncio
import logging
import sys
import time
import traceback
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine
from contextlib import aclosing, asynccontextmanager
from http import HTTPStatus

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ValidationError
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.audio import duration_seconds, is_silent, parse_audio, pcm_to_wav, read_limited
from app.auth import require_token
from app.config import ConfigError, Settings, get_settings
from app.contracts import BYTES_PER_SECOND, SAMPLE_RATE, Answer, AppError, Turn
from app.providers.llm import GeminiLLM
from app.providers.tts import PiperTTS
from app.session import SessionStore

MIN_RECORD_SECONDS = 0.3
# Запас на заголовок WAV: afconvert вирівнює початок звуку до 4096 байтів.
WAV_HEADER_BYTES = 8192
MAX_QUESTION_BYTES = 8192
MAX_DEVICE_ID_CHARS = 64
AUDIO_TYPE = f"audio/l16; rate={SAMPLE_RATE}; channels=1"

HTTP_MESSAGES = {404: "Такого маршруту немає", 405: "Цей маршрут не підтримує такий метод"}

logger = logging.getLogger(__name__)

# Перевірка до старту uvicorn: користувач бачить лише пояснення, без traceback.
try:
    get_settings()
except ConfigError as error:
    sys.exit(str(error))


def _setup_logging(level: str) -> None:
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # LOG_LEVEL стосується лише нашого коду: на DEBUG чужі бібліотеки пишуть вміст запитів.
    logging.getLogger("app").setLevel(level)
    for name in ("google_genai", "httpx2"):
        logging.getLogger(name).setLevel(logging.WARNING)


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    _setup_logging(settings.log_level)
    app.state.settings = settings
    app.state.sessions = SessionStore(settings.history_turns, settings.session_ttl_minutes * 60)
    app.state.startup_error = None
    try:
        app.state.llm = GeminiLLM(settings)
        app.state.tts = PiperTTS(settings)
    except ConfigError as error:
        app.state.startup_error = str(error)
        raise
    yield


class RequestLogMiddleware:
    """Один рядок у лозі на запит і відповідь 500 на непередбачену помилку.

    Чистий ASGI, а не @app.middleware: той не дає маршруту дізнатися про від'єднання клієнта.
    """

    def __init__(self, app: ASGIApp):
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(scope, receive, send)
        elif scope["type"] == "http":
            await self._http(scope, receive, send)
        else:
            await self._app(scope, receive, send)

    async def _lifespan(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_plain(message: Message) -> None:
            # Starlette кладе сюди traceback; для помилки налаштувань досить пояснення.
            if message["type"] == "lifespan.startup.failed" and scope["app"].state.startup_error:
                message = {**message, "message": scope["app"].state.startup_error}
            await send(message)

        await self._app(scope, receive, send_plain)

    async def _http(self, scope: Scope, receive: Receive, send: Send) -> None:
        started_at = time.monotonic()
        status = None
        fields = {"id": uuid.uuid4().hex[:8]}
        # Маршрути й обробники помилок дописують сюди свої поля через request.state.log.
        scope.setdefault("state", {})["log"] = fields

        async def send_counted(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self._app(scope, receive, send_counted)
        except ClientDisconnect:
            fields["error"] = "client_disconnected"
        except Exception as error:
            fields["error"] = "internal_error"
            # Без тексту винятку: у ньому може бути розмова або ключ.
            frames = "".join(traceback.format_tb(error.__traceback__))
            logger.error("Непередбачена помилка %s\n%s", type(error).__name__, frames)
            # Якщо відповідь уже почалася, uvicorn обірве з'єднання, і клієнт побачить збій.
            if status is None:
                response = _error_response(500, "internal_error", "Внутрішня помилка сервера")
                await response(scope, receive, send_counted)
        finally:
            fields["total_s"] = time.monotonic() - started_at
            # Docker питає /health кожні 30 с: на INFO це засмічувало б лог.
            level = logging.DEBUG if scope["path"] == "/health" else logging.INFO
            logger.log(
                level,
                "%s %r status=%s %s",
                scope["method"],
                scope["path"],
                status,
                " ".join(
                    f"{name}={value:.2f}" if isinstance(value, float) else f"{name}={value}"
                    for name, value in fields.items()
                ),
            )


# Сторінки /docs вимкнено, бо вони відкривалися б без токена. Без redirect_slashes
# зайва коса риска дає звичайну 404 у JSON, а не переспрямування.
app = FastAPI(
    title="ESP32 AI Assistant",
    lifespan=_lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    redirect_slashes=False,
)
app.add_middleware(RequestLogMiddleware)


def _error_response(
    status: int, code: str, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    return JSONResponse({"error": code, "message": message}, status, headers)


@app.exception_handler(AppError)
async def _on_app_error(request: Request, error: AppError) -> JSONResponse:
    request.state.log["error"] = error.code
    return _error_response(error.status, error.code, error.message)


@app.exception_handler(HTTPException)
async def _on_http_error(request: Request, error: HTTPException) -> JSONResponse:
    code = HTTPStatus(error.status_code).phrase.lower().replace(" ", "_")
    request.state.log["error"] = code
    message = HTTP_MESSAGES.get(error.status_code, "Запит не виконано")
    return _error_response(error.status_code, code, message, error.headers)


async def _unless_disconnected[T](receive: Receive, work: Coroutine[None, None, T]) -> T:
    """Виконує work, але скасовує його й кидає ClientDisconnect, щойно клієнт від'єднався.

    Викликати лише після того, як тіло запиту прочитано: receive забирає його повідомлення.
    """

    async def disconnected() -> None:
        while (await receive())["type"] != "http.disconnect":
            pass

    task = asyncio.create_task(work)
    watcher = asyncio.create_task(disconnected())
    try:
        await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done():
            raise ClientDisconnect
        return task.result()
    finally:
        task.cancel()
        watcher.cancel()
        # Дочекатися скасування: до виходу генератор звуку вже не має виконуватися.
        await asyncio.gather(task, watcher, return_exceptions=True)


async def _wait_for[T](request: Request, work: Coroutine[None, None, T]) -> T:
    """Обмежує час очікування й припиняє роботу, якщо клієнт від'єднався."""
    settings: Settings = request.app.state.settings
    try:
        async with asyncio.timeout(settings.request_timeout_seconds):
            return await _unless_disconnected(request.receive, work)
    except TimeoutError:
        raise AppError(504, "timeout", "Сервер не встиг підготувати відповідь") from None


class SpeechResponse(StreamingResponse):
    """Потік звуку, перший шматок якого вже готовий.

    Стандартний StreamingResponse не закриває генератор, коли клієнт від'єднався.
    """

    def __init__(
        self, first: bytes, rest: AsyncGenerator[bytes, None], on_start: Callable[[], None]
    ):
        super().__init__(rest, media_type=AUDIO_TYPE)
        self._first = first
        self._rest = rest
        self._on_start = on_start

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async with aclosing(self._rest):
            try:
                await _unless_disconnected(receive, self._send_all(send))
            except AppError as error:
                # Код 200 уже надіслано. Виходимо без завершального шматка: uvicorn
                # обірве з'єднання, і клієнт не сплутає уривок із повною відповіддю.
                scope["state"]["log"]["error"] = error.code

    async def _send_all(self, send: Send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.raw_headers,
            }
        )
        self._on_start()
        await send({"type": "http.response.body", "body": self._first, "more_body": True})
        async for chunk in self._rest:
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
            # Шматки одного речення вже готові, тож цикл не робив би пауз: сервер не помітив би
            # від'єднання й затримував би інші запити.
            await asyncio.sleep(0)
        await send({"type": "http.response.body", "body": b"", "more_body": False})


def _device_id(request: Request) -> str:
    """Ідентифікатор без керівних символів, щоб він не міг підробити рядок у лозі."""
    raw = request.headers.get("x-device-id", "")
    printable = "".join(char for char in raw if char.isprintable()).strip()
    device = printable[:MAX_DEVICE_ID_CHARS] or "default"
    request.state.log["device"] = repr(device)
    return device


def _log_transcript(request: Request, turn: Turn) -> None:
    if request.app.state.settings.log_transcripts:
        logger.info(
            "Розмова id=%s: людина %r, асистент %r",
            request.state.log["id"],
            turn.user,
            turn.assistant,
        )


# Токен вимагає весь роутер, тож новий маршрут не залишиться без перевірки.
# Маршрути читають тіло самі: інакше FastAPI розібрав би його ще до перевірки токена.
v1 = APIRouter(prefix="/v1", dependencies=[Depends(require_token)])


@v1.post("/talk")
async def talk(request: Request) -> Response:
    state = request.app.state
    log = request.state.log
    device = _device_id(request)
    max_seconds = state.settings.max_record_seconds

    body = await read_limited(request.stream(), max_seconds * BYTES_PER_SECOND + WAV_HEADER_BYTES)
    received_at = time.monotonic()
    pcm = parse_audio(body, request.headers.get("content-type", ""))
    duration = duration_seconds(pcm)
    log["audio_s"] = duration
    if duration < MIN_RECORD_SECONDS:
        raise AppError(400, "audio_too_short", "Запис закороткий")
    if duration > max_seconds:
        raise AppError(413, "audio_too_long", "Запис задовгий")
    if is_silent(pcm):
        raise AppError(422, "no_speech", "Запис порожній: перевір мікрофон")

    async def prepare() -> tuple[Answer, bytes, AsyncGenerator[bytes, None]]:
        answer = await state.llm.answer_audio(pcm_to_wav(pcm), state.sessions.history(device))
        log["llm_s"] = time.monotonic() - received_at
        if not answer.transcript:
            raise AppError(422, "no_speech", "У записі не чути мови")
        speech = state.tts.stream(answer.reply)
        # Чекаємо на звук до надсилання 200: потім код помилки вже не змінити.
        first = await anext(speech, b"")
        if not first:
            raise AppError(502, "tts_failed", "Синтез не повернув звуку")
        log["first_sound_s"] = time.monotonic() - received_at
        return answer, first, speech

    answer, first, speech = await _wait_for(request, prepare())
    turn = Turn(user=answer.transcript, assistant=answer.reply)
    _log_transcript(request, turn)
    return SpeechResponse(first, speech, on_start=lambda: state.sessions.add(device, turn))


class Question(BaseModel):
    text: str


async def _read_question(request: Request) -> str:
    try:
        body = await read_limited(request.stream(), MAX_QUESTION_BYTES)
    except AppError:
        # read_limited говорить про запис, а тут текст.
        raise AppError(413, "text_too_long", "Текст задовгий") from None
    try:
        text = Question.model_validate_json(body).text.strip()
    except ValidationError:
        text = ""
    if not text:
        raise AppError(422, "invalid_request", 'Потрібен JSON виду {"text": "запитання"}')
    return text


@v1.post("/ask")
async def ask(request: Request) -> dict[str, str]:
    state = request.app.state
    device = _device_id(request)
    text = await _read_question(request)

    started_at = time.monotonic()
    reply = await _wait_for(request, state.llm.answer_text(text, state.sessions.history(device)))
    request.state.log["llm_s"] = time.monotonic() - started_at

    turn = Turn(user=text, assistant=reply)
    _log_transcript(request, turn)
    state.sessions.add(device, turn)
    return {"reply": reply}


@v1.delete("/session", status_code=204)
async def clear_session(request: Request) -> None:
    request.app.state.sessions.clear(_device_id(request))


app.include_router(v1)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
