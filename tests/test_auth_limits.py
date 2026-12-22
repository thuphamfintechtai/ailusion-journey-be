import logging

import pytest
from fakeredis import FakeAsyncRedis
from httpx import AsyncClient, Response

from app.core.config import settings
from app.models.user import User
from app.services import auth_service, email_service
from tests.conftest import login

LOGIN_URL = "/api/v1/auth/login"
FORGOT_URL = "/api/v1/auth/forgot-password"


async def wrong(client: AsyncClient, email: str, address: str = "1.1.1.1") -> Response:
    return await client.post(
        LOGIN_URL,
        json={"email": email, "password": "wrong-Passw0rd"},
        headers={"CF-Connecting-IP": address},
    )


async def right(client: AsyncClient, user: User, address: str) -> Response:
    return await client.post(
        LOGIN_URL,
        json={"email": user.email, "password": "Str0ng-password!"},
        headers={"CF-Connecting-IP": address},
    )


async def test_guessing_a_password_is_stopped_only_for_the_guesser(
    client: AsyncClient, user: User
) -> None:
    for _ in range(10):
        assert (await wrong(client, user.email)).status_code == 401
    blocked = await wrong(client, user.email.upper())
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "too_many_requests"
    assert "15 phút" in blocked.json()["detail"]
    assert int(blocked.headers["Retry-After"]) > 0
    # The owner, elsewhere, still gets in.
    assert (await right(client, user, "2.2.2.2")).status_code == 200


async def test_signing_in_clears_earlier_mistakes(client: AsyncClient, user: User) -> None:
    for _ in range(3):
        for _ in range(9):
            assert (await wrong(client, user.email)).status_code == 401
        assert (await right(client, user, "1.1.1.1")).status_code == 200


async def test_trying_many_accounts_from_one_address_is_stopped(client: AsyncClient) -> None:
    codes = [(await wrong(client, f"u{i}@example.com")).status_code for i in range(51)]
    assert codes[:50] == [401] * 50 and codes[50] == 429


async def test_forgot_password_limited_per_email(client: AsyncClient) -> None:
    codes = [
        (await client.post(FORGOT_URL, json={"email": "a@example.com"})).status_code
        for _ in range(6)
    ]
    assert codes == [202] * 5 + [429]


async def test_forgot_password_without_smtp_says_so_and_never_logs_the_link(
    client: AsyncClient,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", "")
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    for email in (user.email, "nobody@example.com"):
        resp = await client.post(FORGOT_URL, json={"email": email})
        assert resp.status_code == 503 and resp.json()["code"] == "email_unavailable"
    with caplog.at_level(logging.DEBUG):
        await email_service.send_password_reset_email(user.email, "secret-token")
    assert "secret-token" not in caplog.text


async def test_refresh_token_survives_a_database_failure(
    client: AsyncClient, user: User, redis: FakeAsyncRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    tokens = await login(client, user.email)
    body = {"refresh_token": tokens["refresh_token"]}
    real = auth_service.get_token_user

    async def down(*_: object) -> User:
        raise auth_service.UnauthorizedError("pretend the database is down")

    monkeypatch.setattr(auth_service, "get_token_user", down)
    assert (await client.post("/api/v1/auth/refresh", json=body)).status_code == 401
    monkeypatch.setattr(auth_service, "get_token_user", real)
    assert (await client.post("/api/v1/auth/refresh", json=body)).status_code == 200
