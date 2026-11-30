"""scripts/reissue_offline_tokens.py 단위 테스트(Keycloak은 httpx MockTransport)."""

import json
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import Config
from app.database import Base
from app.models.users import User
from app.utils.security import decrypt_token, encrypt_token
from scripts import reissue_offline_tokens as script

NEW_ISSUER = "https://auth.example.test/realms/Sandori"
OLD_ISSUER = "https://old.example.test/auth/realms/Sandori"


def make_jwt(**claims: Any) -> str:
    """서명 검증 없이 읽히는 테스트용 JWT를 만든다."""
    return jwt.encode(claims, "k" * 32, algorithm="HS256")


def offline_token(sub: str, /, **override: Any) -> str:
    """기본값이 모두 통과 조건인 Offline refresh token."""
    claims: dict[str, Any] = {
        "typ": "Offline",
        "iss": NEW_ISSUER,
        "azp": Config.KC_CLIENT_ID,
        "sub": sub,
        "exp": int(time.time()) + 1000,
    }
    return make_jwt(**{**claims, **override})


def ok_body(refresh: str) -> dict[str, Any]:
    """token exchange 성공 응답."""
    return {
        "access_token": make_jwt(sub="x"),
        "refresh_token": refresh,
        "expires_in": 300,
        "refresh_expires_in": 0,
    }


@pytest_asyncio.fixture
async def session_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """임시 SQLite DB를 스크립트의 세션 팩토리로 바꾼다."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 't.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(script, "AsyncSessionLocal", factory)
    yield factory
    await engine.dispose()


def patch_keycloak(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
) -> list[dict[str, str]]:
    """Keycloak 호출을 handler로 돌리고 받은 폼 본문을 기록한다."""
    seen: list[dict[str, str]] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        form = dict(item.split("=", 1) for item in request.content.decode().split("&"))
        seen.append(form)
        return handler(request)

    monkeypatch.setattr(
        script,
        "build_async_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(wrapped)),
    )
    return seen


async def add_user(
    factory: async_sessionmaker[AsyncSession],
    n: int,
    refresh: str | None,
) -> None:
    """user_map 행을 추가한다(refresh는 평문, 저장 시 암호화)."""
    async with factory() as db:
        db.add(
            User(
                keycloak_id=f"kc-{n}",
                kakao_id=f"k-{n}",
                refresh_token=encrypt_token(refresh) if refresh else None,
            )
        )
        await db.commit()


async def stored_refresh(factory: async_sessionmaker[AsyncSession], n: int) -> str:
    """저장된 refresh token을 복호화해 돌려준다."""
    async with factory() as db:
        row = (
            await db.execute(select(User).where(User.keycloak_id == f"kc-{n}"))
        ).scalar_one()
    assert row.refresh_token is not None
    return decrypt_token(row.refresh_token)


@pytest.mark.asyncio
async def test_dry_run_counts_without_calling_keycloak(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await add_user(session_factory, 1, offline_token("kc-1", iss=OLD_ISSUER))
    await add_user(session_factory, 2, offline_token("kc-2"))
    await add_user(session_factory, 3, None)
    seen = patch_keycloak(monkeypatch, lambda r: httpx.Response(500))

    result = await script.run(dry_run=True, concurrency=2, issuer=NEW_ISSUER)

    assert result["would_reissue"] == 1
    assert result["skipped_already_new"] == 1
    assert result["skipped_no_token"] == 1
    assert seen == []


@pytest.mark.asyncio
async def test_success_replaces_tokens_and_sends_exchange_form(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await add_user(session_factory, 1, offline_token("kc-1", iss=OLD_ISSUER))
    new_refresh = offline_token("kc-1", jti="new")
    seen = patch_keycloak(
        monkeypatch, lambda r: httpx.Response(200, json=ok_body(new_refresh))
    )

    result = await script.run(dry_run=False, concurrency=2, issuer=NEW_ISSUER)

    assert result["success"] == 1 and result["failed"] == 0
    assert await stored_refresh(session_factory, 1) == new_refresh
    form = seen[0]
    assert form["requested_subject"] == "kc-1"
    assert form["requested_token_type"].endswith("refresh_token")
    assert form["scope"] == "openid+offline_access"
    async with session_factory() as db:
        row = (await db.execute(select(User))).scalar_one()
    assert row.access_token_expires_at is not None
    assert row.refresh_token_expires_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("override", "reason"),
    [
        ({"typ": "Refresh"}, "not_offline_token"),
        ({"iss": OLD_ISSUER}, "issuer_mismatch"),
        ({"azp": "other-client"}, "azp_mismatch"),
        ({"sub": "someone-else"}, "sub_mismatch"),
    ],
)
async def test_invalid_new_token_keeps_old_token(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    override: dict[str, Any],
    reason: str,
) -> None:
    old = offline_token("kc-1", iss=OLD_ISSUER)
    await add_user(session_factory, 1, old)
    bad = offline_token("kc-1", **override)
    patch_keycloak(monkeypatch, lambda r: httpx.Response(200, json=ok_body(bad)))

    result = await script.run(dry_run=False, concurrency=1, issuer=NEW_ISSUER)

    assert result["failed_reasons"] == {reason: 1}
    assert await stored_refresh(session_factory, 1) == old


@pytest.mark.asyncio
async def test_keycloak_error_is_aggregated_by_code_only(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = offline_token("kc-1", iss=OLD_ISSUER)
    await add_user(session_factory, 1, old)
    await add_user(session_factory, 2, offline_token("kc-2", iss=OLD_ISSUER))
    patch_keycloak(
        monkeypatch,
        lambda r: httpx.Response(
            403,
            json={"error": "access_denied", "error_description": "kc-1 secret"},
        ),
    )

    result = await script.run(dry_run=False, concurrency=2, issuer=NEW_ISSUER)

    assert result["failed_reasons"] == {"403_access_denied": 2}
    assert "kc-1" not in json.dumps(result)
    assert await stored_refresh(session_factory, 1) == old


@pytest.mark.asyncio
async def test_rerun_skips_already_reissued(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await add_user(session_factory, 1, offline_token("kc-1", iss=OLD_ISSUER))
    new_refresh = offline_token("kc-1", jti="new")
    seen = patch_keycloak(
        monkeypatch, lambda r: httpx.Response(200, json=ok_body(new_refresh))
    )

    await script.run(dry_run=False, concurrency=1, issuer=NEW_ISSUER)
    second = await script.run(dry_run=False, concurrency=1, issuer=NEW_ISSUER)

    assert second["skipped_already_new"] == 1
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_db_write_error_is_counted_and_run_continues(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old1 = offline_token("kc-1", iss=OLD_ISSUER)
    await add_user(session_factory, 1, old1)
    await add_user(session_factory, 2, offline_token("kc-2", iss=OLD_ISSUER))

    def handler(request: httpx.Request) -> httpx.Response:
        sub = "kc-1" if "kc-1" in request.content.decode() else "kc-2"
        return httpx.Response(200, json=ok_body(offline_token(sub, jti="new")))

    patch_keycloak(monkeypatch, handler)
    real_factory = script.AsyncSessionLocal
    calls = {"n": 0}

    def flaky() -> AsyncSession:
        calls["n"] += 1
        session = real_factory()
        if calls["n"] == 2:  # 1번째는 대상 조회, 2번째가 첫 쓰기
            raise OperationalError("UPDATE", {}, Exception("database is locked"))
        return session

    monkeypatch.setattr(script, "AsyncSessionLocal", flaky)

    result = await script.run(dry_run=False, concurrency=1, issuer=NEW_ISSUER)

    assert result["failed_reasons"] == {"db_write_error": 1}
    assert result["success"] == 1
    assert result["orphan_sessions"] == 1
    assert await stored_refresh(session_factory, 1) == old1
