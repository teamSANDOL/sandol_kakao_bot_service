"""Keycloak 호출 공통 도구: 재시도 판정과 관리자 토큰 캐시."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

import httpx
from keycloak.exceptions import KeycloakConnectionError, KeycloakError

from app.config import Config, logger

T = TypeVar("T")

SERVER_ERROR_MIN_STATUS = 500


def _root_cause(exc: BaseException) -> BaseException:
    """python-keycloak이 감싼 연결 예외의 원인(httpx 예외)을 반환합니다."""
    return exc.__cause__ if exc.__cause__ is not None else exc


def _status_of(exc: BaseException) -> int | None:
    root = _root_cause(exc)
    if isinstance(root, httpx.HTTPStatusError):
        return root.response.status_code
    code = getattr(exc, "response_code", None)
    return code if isinstance(code, int) else None


def describe_error(exc: BaseException) -> str:
    """로그용 오류 요약입니다. 응답 본문과 토큰은 포함하지 않습니다."""
    return f"{type(_root_cause(exc)).__name__} status={_status_of(exc)}"


def is_unavailable(exc: BaseException) -> bool:
    """Keycloak에 닿지 못했거나 5xx를 받은 경우(서버 쪽 장애)인지 판단합니다."""
    if isinstance(exc, (KeycloakConnectionError, httpx.TransportError)):
        return True
    status = _status_of(exc)
    if status is None:
        return isinstance(exc, KeycloakError)
    return status >= SERVER_ERROR_MIN_STATUS


def is_retriable(exc: BaseException, *, idempotent: bool) -> bool:
    """재시도해도 안전한 실패인지 판단합니다.

    연결 단계 실패는 요청이 서버에 닿기 전이므로 항상 안전하다. 읽기 타임아웃과 5xx는
    서버가 이미 처리했을 수 있어 멱등 호출(idempotent=True)에서만 재시도한다.
    """
    root = _root_cause(exc)
    if isinstance(root, (httpx.ConnectError, httpx.ConnectTimeout)):
        return True
    if not idempotent:
        return False
    if isinstance(root, httpx.TransportError):
        return True
    status = _status_of(exc)
    return status is not None and status >= SERVER_ERROR_MIN_STATUS


async def call_with_retry(
    call: Callable[[], Awaitable[T]], *, operation: str, idempotent: bool = True
) -> T:
    """Keycloak 호출을 짧게(기본 1회) 재시도합니다."""
    attempts = 1 + max(Config.KC_RETRY_COUNT, 0)
    for attempt in range(1, attempts + 1):
        try:
            return await call()
        except (httpx.HTTPError, KeycloakError) as exc:
            if attempt >= attempts or not is_retriable(exc, idempotent=idempotent):
                raise
            logger.warning(
                "Keycloak %s failed (%s); retry %d/%d",
                operation,
                describe_error(exc),
                attempt,
                attempts - 1,
            )
            await asyncio.sleep(Config.KC_RETRY_BACKOFF_SECONDS)
    raise RuntimeError("unreachable")  # pragma: no cover


def build_async_client() -> httpx.AsyncClient:
    """Keycloak 내부 호출용 HTTP 클라이언트를 만듭니다."""
    return httpx.AsyncClient(timeout=Config.KC_HTTP_TIMEOUT_SECONDS)


class AdminTokenCache:
    """client credentials 관리자 토큰을 만료 전까지 재사용합니다."""

    def __init__(self) -> None:
        """빈 캐시로 시작합니다."""
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def _fetch(self) -> tuple[str, float]:
        url = (
            f"{Config.KC_INTERNAL_URL}realms/{Config.KC_REALM}"
            "/protocol/openid-connect/token"
        )
        data = {
            "grant_type": "client_credentials",
            "client_id": Config.KC_CLIENT_ID,
            "client_secret": Config.KC_CLIENT_SECRET or "",
        }

        async def post() -> httpx.Response:
            async with build_async_client() as client:
                response = await client.post(url, data=data)
            if response.status_code >= SERVER_ERROR_MIN_STATUS:
                response.raise_for_status()
            return response

        response = await call_with_retry(post, operation="admin_token")
        response.raise_for_status()
        body = response.json()
        return str(body["access_token"]), float(body.get("expires_in", 0))

    async def get(self) -> str:
        """유효한 관리자 토큰을 반환합니다. 만료 임박이면 새로 받습니다."""
        async with self._lock:
            if self._token and time.monotonic() < self._expires_at:
                return self._token
            token, expires_in = await self._fetch()
            self._token = token
            self._expires_at = (
                time.monotonic() + expires_in - Config.KC_ADMIN_TOKEN_LEEWAY_SECONDS
            )
            return token

    async def invalidate(self, token: str) -> None:
        """401을 받은 토큰을 버립니다. 이미 다른 토큰으로 교체됐다면 건드리지 않습니다."""
        async with self._lock:
            if self._token == token:
                self._token = None
