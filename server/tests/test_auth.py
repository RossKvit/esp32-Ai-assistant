import httpx
import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from app.auth import require_token
from app.contracts import AppError


async def request(headers: dict[str, str | bytes]) -> httpx.Response:
    # Власний застосунок, а не app.main: той належить іншій тасці.
    app = FastAPI()

    @app.exception_handler(AppError)
    async def on_error(_: Request, error: AppError) -> JSONResponse:
        return JSONResponse({"error": error.code, "message": error.message}, error.status)

    @app.get("/", dependencies=[Depends(require_token)])
    async def index() -> dict[str, bool]:
        return {"ok": True}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get("/", headers=headers)


@pytest.mark.parametrize("scheme", ["Bearer", "bearer"])
async def test_correct_token_accepted(scheme):
    response = await request({"Authorization": f"{scheme} test-device-token"})
    assert response.status_code == 200


async def test_non_ascii_token_accepted(monkeypatch):
    monkeypatch.setenv("DEVICE_TOKEN", "токен")
    response = await request({"Authorization": "Bearer токен".encode()})
    assert response.status_code == 200


async def test_all_failures_look_the_same():
    attempts = [
        {},
        {"Authorization": ""},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer "},
        {"Authorization": "test-device-token"},
        {"Authorization": "Basic test-device-token"},
        {"Authorization": "Bearer wrong"},
        {"Authorization": "Bearer test-device-token-and-more"},
        {"Authorization": "Bearer токен".encode()},
        {"Authorization": b"Bearer \xff\xfe"},
    ]
    responses = [await request(headers) for headers in attempts]

    assert {response.status_code for response in responses} == {401}
    assert len({response.content for response in responses}) == 1
    assert responses[0].json()["error"] == "unauthorized"
    assert "test-device-token" not in responses[0].text
