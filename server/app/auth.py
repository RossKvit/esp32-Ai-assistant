"""Перевірка токена пристрою."""

import secrets
from typing import Annotated

from fastapi import Depends, Header

from app.config import Settings, get_settings
from app.contracts import AppError


async def require_token(
    settings: Annotated[Settings, Depends(get_settings)],
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    """Залежність FastAPI: пропускає лише запити з правильним Authorization: Bearer."""
    scheme, _, token = (authorization or "").partition(" ")
    # Starlette декодує заголовки як latin-1, тож це повертає байти, які надіслав клієнт.
    # Порівнюємо саме байти: з не-ASCII рядками compare_digest кидає TypeError.
    received = token.strip().encode("latin-1")
    expected = settings.device_token.get_secret_value().encode()
    if scheme.lower() != "bearer" or not secrets.compare_digest(received, expected):
        # Відповідь однакова для всіх причин, щоб не підказувати, що саме не так.
        raise AppError(401, "unauthorized", "Потрібен правильний токен пристрою")
