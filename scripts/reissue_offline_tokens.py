"""issuer 전환 직후 사용자별 offline refresh token을 새 issuer 토큰으로 일괄 교체한다.

Keycloak token exchange v1 직접 impersonation(요청 client = 이 앱의 KC_CLIENT_ID,
requested_subject = keycloak_id, scope "openid offline_access",
requested_token_type = refresh_token)으로 사용자 상호작용 없이 새 토큰을 받는다.
받은 refresh token이 typ=Offline, iss=기대 issuer, azp=KC_CLIENT_ID, sub=keycloak_id일
때만 암호화해 저장하고, 그 밖에는 기존 토큰을 그대로 둔다.

사전 조건: Keycloak에 token-exchange:v1 + admin-fine-grained-authz:v1, 이 client에 대한
impersonation 권한(global_admin 제외 정책 포함). 실행 전 DB 백업 필수.
주의: 실행 중 KC_TOKEN_PURGE_ENABLED=false 로 둔다(refresh 실패로 토큰이 지워지지 않게).

사용(kakao-bot 컨테이너 안에서):
    docker exec -i sandol_kakao_bot_service python - --dry-run < scripts/reissue_offline_tokens.py
    docker exec -i sandol_kakao_bot_service python - < scripts/reissue_offline_tokens.py
    python -m scripts.reissue_offline_tokens [--dry-run] [--concurrency N] [--expected-issuer URL]

출력은 JSON 집계 한 줄뿐이다(토큰·sub·kakao_id 출력 없음). 재실행해도 안전하다
(이미 새 issuer인 토큰은 건너뛴다).
"""

import argparse
import asyncio
import collections
import json
import sys
from typing import Any, cast

import httpx
import jwt
from jwt import InvalidTokenError
from sqlalchemy import CursorResult, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.config import Config
from app.database import AsyncSessionLocal
from app.models.users import User
from app.services.auth_service import expected_keycloak_issuer, get_expiry_datetime
from app.services.keycloak_http import build_async_client
from app.utils.security import decrypt_token, encrypt_token

OFFLINE_TOKEN_TYPE = "Offline"  # noqa: S105
DEFAULT_CONCURRENCY = 2
# 교환은 성공했지만 DB에 반영하지 못한 건: Keycloak에 쓰이지 않는 offline 세션(고아)이 남는다.
ORPHAN_KEYS = frozenset(
    {
        "skipped_concurrent_update",
        "failed:db_write_error",
        "failed:invalid_response",
        "failed:unparsable_refresh_token",
        "failed:not_offline_token",
        "failed:issuer_mismatch",
        "failed:azp_mismatch",
        "failed:sub_mismatch",
    }
)
TOKEN_PATH = "protocol/openid-connect/token"  # noqa: S105


def read_claims(token: str) -> dict[str, Any] | None:
    """서명 검증 없이 JWT 클레임을 읽는다. 파싱 불가면 None."""
    try:
        claims = jwt.decode(
            token,
            options={
                "verify_signature": False,
                "verify_exp": False,
                "verify_aud": False,
                "verify_iss": False,
            },
        )
    except InvalidTokenError:
        return None
    return claims if isinstance(claims, dict) else None


def check_refresh_claims(
    claims: dict[str, Any] | None, *, issuer: str, keycloak_id: str
) -> str | None:
    """새 refresh token이 교체 조건을 만족하는지 본다. 통과면 None, 아니면 사유."""
    if claims is None:
        return "unparsable_refresh_token"
    if claims.get("typ") != OFFLINE_TOKEN_TYPE:
        return "not_offline_token"
    if claims.get("iss") != issuer:
        return "issuer_mismatch"
    if claims.get("azp") != Config.KC_CLIENT_ID:
        return "azp_mismatch"
    if claims.get("sub") != keycloak_id:
        return "sub_mismatch"
    return None


def error_code(response: httpx.Response) -> str:
    """오류 응답에서 OAuth error 코드만 꺼낸다(설명문은 식별자를 담을 수 있어 버린다)."""
    try:
        body = response.json()
    except ValueError:
        body = None
    code = body.get("error") if isinstance(body, dict) else None
    if isinstance(code, str) and code:
        return f"{response.status_code}_{code}"
    return f"http_{response.status_code}"


async def exchange_offline_token(
    client: httpx.AsyncClient, keycloak_id: str
) -> tuple[dict[str, Any] | None, str]:
    """token exchange를 1회 호출한다. 재시도하지 않는다(실패는 집계 후 재실행)."""
    url = f"{Config.KC_INTERNAL_URL}realms/{Config.KC_REALM}/{TOKEN_PATH}"
    data = {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "client_id": Config.KC_CLIENT_ID,
        "client_secret": Config.KC_CLIENT_SECRET or "",
        "requested_subject": keycloak_id,
        "requested_token_type": "urn:ietf:params:oauth:token-type:refresh_token",
        "scope": "openid offline_access",
    }
    try:
        response = await client.post(url, data=data)
    except httpx.HTTPError as exc:
        return None, type(exc).__name__
    if response.status_code != httpx.codes.OK:
        return None, error_code(response)
    try:
        body = response.json()
    except ValueError:
        return None, "invalid_json"
    return (body, "") if isinstance(body, dict) else (None, "invalid_json")


def build_values(body: dict[str, Any]) -> dict[str, Any] | None:
    """교환 응답을 User 컬럼 값으로 바꾼다. 필수 필드가 없으면 None."""
    access = body.get("access_token")
    refresh = body.get("refresh_token")
    expires_in = body.get("expires_in")
    refresh_expires_in = body.get("refresh_expires_in")
    if not (isinstance(access, str) and isinstance(refresh, str)):
        return None
    if not (isinstance(expires_in, int) and isinstance(refresh_expires_in, int)):
        return None
    return {
        "access_token": encrypt_token(access),
        "refresh_token": encrypt_token(refresh),
        "access_token_expires_at": get_expiry_datetime(expires_in),
        "refresh_token_expires_at": get_expiry_datetime(refresh_expires_in),
    }


def classify_existing(enc_refresh: str | None, issuer: str) -> str | None:
    """기존 토큰이 교체 대상이 아니면 집계 키를, 대상이면 None을 돌려준다."""
    if not enc_refresh:
        return "skipped_no_token"
    try:
        old = decrypt_token(enc_refresh)
    except (ValueError, RuntimeError):
        return "failed:decrypt_failed"
    claims = read_claims(old)
    if claims is not None and claims.get("iss") == issuer:
        return "skipped_already_new"
    return None


async def reissue_one(
    client: httpx.AsyncClient,
    write_lock: asyncio.Lock,
    row: tuple[int, str, str],
    issuer: str,
) -> str:
    """한 사용자를 교체한다. 집계 키를 돌려준다."""
    row_id, keycloak_id, enc_refresh = row
    body, reason = await exchange_offline_token(client, keycloak_id)
    if body is None:
        return f"failed:{reason}"
    refresh = body.get("refresh_token")
    claims = read_claims(refresh) if isinstance(refresh, str) else None
    bad = check_refresh_claims(claims, issuer=issuer, keycloak_id=keycloak_id)
    if bad:
        return f"failed:{bad}"
    values = build_values(body)
    if values is None:
        return "failed:invalid_response"
    try:
        async with write_lock:
            async with AsyncSessionLocal() as db:
                # 실행 중 앱이 같은 행을 먼저 갱신했으면 덮어쓰지 않는다.
                result = await db.execute(
                    update(User)
                    .where(User.id == row_id, User.refresh_token == enc_refresh)
                    .values(**values)
                )
                await db.commit()
    except SQLAlchemyError:
        # sqlite locked 등: 기존 토큰은 그대로이므로 건너뛰고 계속 진행한다.
        return "failed:db_write_error"
    updated = cast(CursorResult[Any], result).rowcount
    return "success" if updated == 1 else "skipped_concurrent_update"


async def run(*, dry_run: bool, concurrency: int, issuer: str) -> dict[str, Any]:
    """전체 교체를 실행하고 JSON 직렬화 가능한 집계를 돌려준다."""
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                select(User.id, User.keycloak_id, User.refresh_token).order_by(User.id)
            )
        ).all()

    stats: collections.Counter[str] = collections.Counter()
    targets: list[tuple[int, str, str]] = []
    for row_id, keycloak_id, enc_refresh in rows:
        skipped = classify_existing(enc_refresh, issuer)
        if skipped:
            stats[skipped] += 1
        else:
            targets.append((row_id, keycloak_id, enc_refresh))

    if dry_run:
        stats["would_reissue"] = len(targets)
    else:
        semaphore = asyncio.Semaphore(concurrency)
        write_lock = asyncio.Lock()
        async with build_async_client() as client:

            async def guarded(row: tuple[int, str, str]) -> str:
                async with semaphore:
                    return await reissue_one(client, write_lock, row, issuer)

            outcomes = await asyncio.gather(
                *(guarded(r) for r in targets), return_exceptions=True
            )
            for outcome in outcomes:
                stats[
                    "failed:unexpected_error"
                    if isinstance(outcome, BaseException)
                    else outcome
                ] += 1

    failed = {k[7:]: v for k, v in stats.items() if k.startswith("failed:")}
    summary = {k: v for k, v in stats.items() if not k.startswith("failed:")}
    return {
        "dry_run": dry_run,
        "rows": len(rows),
        **summary,
        "failed": sum(failed.values()),
        "failed_reasons": failed,
        "orphan_sessions": sum(stats[key] for key in ORPHAN_KEYS),
    }


def parse_args(argv: list[str]) -> argparse.Namespace:
    """명령행 인자를 해석한다."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="대상 건수만 센다")
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    parser.add_argument(
        "--expected-issuer",
        default=None,
        help="기본값은 KC_SERVER_URL 기준 issuer",
    )
    return parser.parse_args(argv)


def main(argv: list[str]) -> None:
    """진입점."""
    args = parse_args(argv)
    result = asyncio.run(
        run(
            dry_run=args.dry_run,
            concurrency=max(args.concurrency, 1),
            issuer=args.expected_issuer or expected_keycloak_issuer(),
        )
    )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main(sys.argv[1:])
