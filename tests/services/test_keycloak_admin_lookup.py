"""Keycloak 관리자 사용자 조회: 토큰 캐시, 401 재발급, 재시도, 내부 주소."""

import httpx
import pytest

from app.config import Config
from app.services import auth_service, keycloak_http


class _Server:
    def __init__(self, user_statuses: list[int]) -> None:
        self.user_statuses = list(user_statuses)
        self.token_calls = 0
        self.user_calls = 0
        self.urls: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        if request.url.path.endswith("/protocol/openid-connect/token"):
            self.token_calls += 1
            return httpx.Response(
                200,
                json={"access_token": f"t{self.token_calls}", "expires_in": 300},
            )
        self.user_calls += 1
        return httpx.Response(self.user_statuses.pop(0), json={})


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch):
    def install(statuses: list[int]) -> _Server:
        srv = _Server(statuses)
        monkeypatch.setattr(
            keycloak_http,
            "build_async_client",
            lambda: httpx.AsyncClient(transport=httpx.MockTransport(srv.handler)),
        )
        monkeypatch.setattr(
            auth_service, "build_async_client", keycloak_http.build_async_client
        )
        monkeypatch.setattr(
            auth_service, "_ADMIN_TOKEN_CACHE", keycloak_http.AdminTokenCache()
        )
        monkeypatch.setattr(Config, "KC_RETRY_BACKOFF_SECONDS", 0.0)
        return srv

    return install


@pytest.mark.asyncio
async def test_exists_true_and_token_reused(server) -> None:
    srv = server([200, 200])
    assert await auth_service.keycloak_user_exists("s1") is True
    assert await auth_service.keycloak_user_exists("s2") is True
    assert srv.token_calls == 1


@pytest.mark.asyncio
async def test_not_found_false_forbidden_none(server) -> None:
    server([404, 403])
    assert await auth_service.keycloak_user_exists("s") is False
    assert await auth_service.keycloak_user_exists("s") is None


@pytest.mark.asyncio
async def test_401_reissues_token_once(server) -> None:
    srv = server([401, 200])
    assert await auth_service.keycloak_user_exists("s") is True
    assert srv.token_calls == 2


@pytest.mark.asyncio
async def test_persistent_401_returns_none_without_loop(server) -> None:
    srv = server([401, 401])
    assert await auth_service.keycloak_user_exists("s") is None
    assert srv.token_calls == 2


@pytest.mark.asyncio
async def test_5xx_retried_then_succeeds(server) -> None:
    srv = server([503, 200])
    assert await auth_service.keycloak_user_exists("s") is True
    assert srv.user_calls == 2


@pytest.mark.asyncio
async def test_5xx_exhausted_returns_none(server) -> None:
    srv = server([500, 500])
    assert await auth_service.keycloak_user_exists("s") is None
    assert srv.user_calls == 2


@pytest.mark.asyncio
async def test_expired_cached_token_is_refetched(server, monkeypatch) -> None:
    srv = server([200, 200])
    monkeypatch.setattr(Config, "KC_ADMIN_TOKEN_LEEWAY_SECONDS", 1000.0)
    await auth_service.keycloak_user_exists("s")
    await auth_service.keycloak_user_exists("s")
    assert srv.token_calls == 2


@pytest.mark.asyncio
async def test_calls_use_internal_url(server, monkeypatch) -> None:
    monkeypatch.setattr(Config, "KC_INTERNAL_URL", "http://kc-internal:8080/auth/")
    srv = server([200])
    await auth_service.keycloak_user_exists("s")
    assert all(u.startswith("http://kc-internal:8080/auth/") for u in srv.urls)


def test_internal_url_defaults_to_public_url() -> None:
    assert Config.KC_INTERNAL_URL == Config.KC_SERVER_URL
    assert auth_service.expected_keycloak_issuer().startswith(Config.KC_SERVER_URL)
