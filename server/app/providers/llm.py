"""Gemini: голос або текст → текст відповіді."""

import asyncio
import logging

from google import genai
from google.genai import errors, types
from pydantic import BaseModel, ValidationError

from app.config import Settings
from app.contracts import Answer, AppError, Turn
from app.prompts import AUDIO_PROMPT, SYSTEM_PROMPT

logger = logging.getLogger(__name__)

# Паузи перед повторами, секунди. Разом із запитами їх обмежує REQUEST_TIMEOUT_SECONDS.
RETRY_DELAYS = (0.5, 1.5)


class _AudioReply(BaseModel):
    # Без docstring: pydantic додав би його в схему, яку отримує модель.
    transcript: str
    reply: str


class GeminiLLM:
    """Реалізує контракт LLM.

    Використано generateContent, а не новіший Interactions API: той у режимі без
    зберігання вимагає повертати службові кроки моделі (thought) дослівно, а наша
    історія — лише текст. generateContent приймає історію й без них.
    """

    def __init__(self, settings: Settings):
        self._api_key = settings.gemini_api_key.get_secret_value()
        self._model = settings.llm_model
        self._timeout = settings.request_timeout_seconds
        self._client = genai.Client(api_key=self._api_key)

    async def answer_audio(self, wav: bytes, history: list[Turn]) -> Answer:
        text = await self._generate(
            types.Part.from_bytes(data=wav, mime_type="audio/wav"),
            history,
            types.GenerateContentConfig(
                system_instruction=AUDIO_PROMPT,
                response_mime_type="application/json",
                response_json_schema=_AudioReply.model_json_schema(),
            ),
        )
        try:
            parsed = _AudioReply.model_validate_json(text)
        except ValidationError:
            # Сам виняток не логуємо: у ньому є текст розмови.
            logger.error("Gemini повернув JSON не за схемою")
            raise _llm_failed() from None

        transcript = parsed.transcript.strip()
        if not transcript:
            # Відповідь на тишу відкидаємо, навіть якщо модель її вигадала.
            return Answer(transcript="", reply="")
        return Answer(transcript=transcript, reply=_not_empty(parsed.reply))

    async def answer_text(self, text: str, history: list[Turn]) -> str:
        reply = await self._generate(
            types.Part.from_text(text=text),
            history,
            types.GenerateContentConfig(system_instruction=SYSTEM_PROMPT),
        )
        return _not_empty(reply)

    async def _generate(
        self, question: types.Part, history: list[Turn], config: types.GenerateContentConfig
    ) -> str:
        contents = []
        for turn in history:
            contents.append(types.Content(role="user", parts=[types.Part.from_text(text=turn.user)]))
            contents.append(
                types.Content(role="model", parts=[types.Part.from_text(text=turn.assistant)])
            )
        contents.append(types.Content(role="user", parts=[question]))

        try:
            # Обмежує весь виклик; тайм-аут HTTP-клієнта діяв би на кожну операцію окремо.
            async with asyncio.timeout(self._timeout):
                response = await self._request(contents, config)
        except TimeoutError:
            logger.error("Gemini не відповів за %s с", self._timeout)
            raise _timeout() from None
        except errors.APIError as error:
            logger.error("Gemini: помилка %s %s: %s", error.code, error.status, self._redact(error))
            # from None: інакше початкова помилка потрапила б у лог разом із трасуванням.
            if error.code == 429:
                raise AppError(
                    429, "rate_limited", "Вичерпано ліміт запитів до Gemini, спробуй пізніше"
                ) from None
            if error.code == 504:
                raise _timeout() from None
            raise _llm_failed() from None
        except Exception as error:
            # Мережа або несподівана відповідь. Лише тип: у тексті може бути що завгодно.
            logger.error("Gemini: збій запиту (%s)", type(error).__name__)
            raise _llm_failed() from None

        candidate = response.candidates[0] if response.candidates else None
        if candidate is None or candidate.finish_reason != types.FinishReason.STOP:
            # Заблоковано або обірвано: недоговорену відповідь озвучувати не варто.
            feedback = response.prompt_feedback
            logger.error(
                "Gemini не дав повної відповіді: finish_reason=%s, block_reason=%s",
                candidate and candidate.finish_reason,
                feedback and feedback.block_reason,
            )
            raise _llm_failed()
        return response.text or ""

    async def _request(
        self, contents: list[types.Content], config: types.GenerateContentConfig
    ) -> types.GenerateContentResponse:
        """Повторює лише 503: перевантаження Gemini зазвичай минає за секунду."""
        for delay in (*RETRY_DELAYS, None):
            try:
                return await self._client.aio.models.generate_content(
                    model=self._model, contents=contents, config=config
                )
            except errors.APIError as error:
                if error.code != 503 or delay is None:
                    raise
                logger.warning("Gemini перевантажений (503), повтор через %s с", delay)
            await asyncio.sleep(delay)
        raise AssertionError("недосяжно")

    def _redact(self, error: errors.APIError) -> str:
        # На випадок, якщо сервіс процитує ключ у тексті помилки.
        return str(error.message).replace(self._api_key, "***")[:300]


def _not_empty(reply: str) -> str:
    reply = reply.strip()
    if not reply:
        logger.error("Gemini повернув порожню відповідь")
        raise _llm_failed()
    return reply


def _llm_failed() -> AppError:
    return AppError(502, "llm_failed", "Не вдалося отримати відповідь від Gemini")


def _timeout() -> AppError:
    return AppError(504, "timeout", "Gemini не відповів вчасно")
