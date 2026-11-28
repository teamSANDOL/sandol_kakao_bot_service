"""Keycloak 재시도 판정과 사용자 안내 매핑 테스트."""

import httpx
import pytest
from fastapi import HTTPException
from keycloak.exceptions import KeycloakConnectionError, KeycloakPostError

from app.config import Config
from app.services import auth_service
from app.services.keycloak_http import call_with_retry, is_retriable


def _connection_error(cause: Exception) -> KeycloakConnectionError:
    try:
        raise KeycloakConnectionError("conn") from cause
    except KeycloakConnectionError as exc:
        return exc


def test_connect_error_retriable_even_when_not_idempotent() -> None:
    exc = _connection_error(httpx.ConnectError("x"))
    assert is_retriable(exc, idempotent=False)


def test_read_timeout_only_retriable_when_idempotent() -> None:
    exc = _connection_error(httpx.ReadTimeout("x"))
    assert not is_retriable(exc, idempotent=False)
    assert is_retriable(exc, idempotent=True)


def test_4xx_not_retriable() -> None:
    assert not is_retriable(KeycloakPostError("x", response_code=400), idempotent=True)


@pytest.mark.asyncio
async def test_call_with_retry_retries_once(monkeypatch) -> None:
    monkeypatch.setattr(Config, "KC_RETRY_BACKOFF_SECONDS", 0.0)
    calls = 0

    async def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _connection_error(httpx.ConnectError("x"))
        return "ok"

    assert await call_with_retry(flaky, operation="t") == "ok"
    assert calls == 2


@pytest.mark.asyncio
async def test_refresh_unavailable_maps_to_503(monkeypatch) -> None:
    monkeypatch.setattr(Config, "KC_RETRY_BACKOFF_SECONDS", 0.0)

    async def boom(_: str) -> dict[str, object]:
        raise _connection_error(httpx.ConnectError("x"))

    class _Kc:
        a_refresh_token = staticmethod(boom)

    monkeypatch.setattr(auth_service, "get_keycloak_client", lambda: _Kc())
    with pytest.raises(HTTPException) as info:
        await auth_service.request_token_refresh("rt")
    assert info.value.status_code == 503
