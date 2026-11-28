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


@pytest.mark.parametrize("cause", [httpx.ReadTimeout("x"), httpx.ConnectTimeout("x")])
def test_timeouts_never_retriable(cause: Exception) -> None:
    exc = _connection_error(cause)
    assert not is_retriable(exc, idempotent=False)
    assert not is_retriable(exc, idempotent=True)


def test_direct_httpx_connect_error_is_retriable() -> None:
    try:
        raise httpx.ConnectError("x") from OSError("refused")
    except httpx.ConnectError as exc:
        assert is_retriable(exc, idempotent=False)
        assert is_retriable(exc, idempotent=True)


def test_direct_httpx_timeout_not_retriable() -> None:
    try:
        raise httpx.ReadTimeout("x") from OSError("slow")
    except httpx.ReadTimeout as exc:
        assert not is_retriable(exc, idempotent=True)


def test_5xx_retriable_only_when_idempotent() -> None:
    exc = KeycloakPostError("x", response_code=503)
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


@pytest.mark.asyncio
async def test_retry_skipped_when_it_would_exceed_kakao_budget(monkeypatch) -> None:
    monkeypatch.setattr(Config, "KC_RETRY_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr(Config, "KC_HTTP_TIMEOUT_SECONDS", 3)
    monkeypatch.setattr(Config, "KAKAO_REQUEST_TIMEOUT_SECONDS", 3.0)
    calls = 0

    async def refused() -> str:
        nonlocal calls
        calls += 1
        raise _connection_error(httpx.ConnectError("x"))

    with pytest.raises(KeycloakConnectionError):
        await call_with_retry(refused, operation="t")
    assert calls == 1


def test_default_config_passes_validation() -> None:
    Config._validate()


def test_internal_url_without_scheme_rejected(monkeypatch) -> None:
    monkeypatch.setattr(Config, "KC_INTERNAL_URL", "keycloak:8080/auth/")
    with pytest.raises(ValueError, match="KC_INTERNAL_URL"):
        Config._validate()
