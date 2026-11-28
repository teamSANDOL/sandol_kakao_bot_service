"""Authentication Service Module."""

from typing import Any
import base64
import hashlib
import hmac
import json
import secrets
import time
from datetime import datetime, timezone, timedelta

import jwt
from jwt import InvalidTokenError
from diskcache import FanoutCache  # type: ignore[import-untyped]
from fastapi import HTTPException
from httpx import AsyncClient, HTTPError, HTTPStatusError, RequestError, Response
from keycloak import KeycloakOpenID
from keycloak.exceptions import KeycloakError
from pydantic import HttpUrl, TypeAdapter
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from kakao_chatbot import Payload

from app.config import Config, logger
from app.config.config import CACHE_DIR
from app.schemas.auth import IssueLinkReq, IssueLinkRes, LoginCallbackReq
from app.models.users import User
from app.services.keycloak_http import (
    SERVER_ERROR_MIN_STATUS,
    AdminTokenCache,
    build_async_client,
    call_with_retry,
    describe_error,
    is_unavailable,
)
from app.utils.kakao import KakaoError
from app.utils.security import decrypt_token, encrypt_token

_NONCE_CACHE = FanoutCache(directory=CACHE_DIR, shards=8)


def get_keycloak_client() -> KeycloakOpenID:
    """KeycloakOpenID 인스턴스를 생성합니다 (서비스 -> Keycloak 내부 주소 사용)."""
    return KeycloakOpenID(
        server_url=Config.KC_INTERNAL_URL,
        realm_name=Config.KC_REALM,
        client_id=Config.KC_CLIENT_ID,
        client_secret_key=Config.KC_CLIENT_SECRET,
        timeout=Config.KC_HTTP_TIMEOUT_SECONDS,
    )


_ADMIN_TOKEN_CACHE = AdminTokenCache()


async def _admin_get_user(token: str, keycloak_sub: str) -> Response:
    url = f"{Config.KC_INTERNAL_URL}admin/realms/{Config.KC_REALM}/users/{keycloak_sub}"

    async def get() -> Response:
        async with build_async_client() as client:
            response = await client.get(
                url, headers={"Authorization": f"Bearer {token}"}
            )
        if response.status_code >= SERVER_ERROR_MIN_STATUS:
            response.raise_for_status()
        return response

    return await call_with_retry(get, operation="admin_get_user")


async def keycloak_user_exists(keycloak_sub: str) -> bool | None:
    """Keycloak Admin API로 사용자의 존재 여부를 확인합니다.

    관리자 토큰은 캐시를 재사용하고, 401이면 1회 재발급해 다시 시도합니다.

    Returns:
        bool | None: 존재하면 True, 없으면 False, 권한/인증/연결 문제면 None.
    """
    try:
        token = await _ADMIN_TOKEN_CACHE.get()
        response = await _admin_get_user(token, keycloak_sub)
        if response.status_code == Config.HttpStatus.UNAUTHORIZED:
            await _ADMIN_TOKEN_CACHE.invalidate(token)
            token = await _ADMIN_TOKEN_CACHE.get()
            response = await _admin_get_user(token, keycloak_sub)
    except (HTTPError, KeycloakError) as exc:
        logger.error(
            "Keycloak admin lookup failed for sub=%s (%s)",
            keycloak_sub,
            describe_error(exc),
        )
        return None

    status_code = response.status_code
    if status_code == Config.HttpStatus.NOT_FOUND:
        return False
    if status_code == Config.HttpStatus.OK:
        return True
    logger.warning(
        "Keycloak admin lookup not usable for sub=%s status=%s",
        keycloak_sub,
        status_code,
    )
    return None


def canonical_json(data: dict[str, Any]) -> str:
    """HMAC 서명을 위한 정규화 JSON 문자열."""
    return json.dumps(data, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


def sign_payload(payload: LoginCallbackReq, secret: str) -> str:
    """HMAC-SHA256 서명 생성."""
    canonical_payload = canonical_json(payload.model_dump())
    mac = hmac.new(
        secret.encode("utf-8"),
        canonical_payload.encode("utf-8"),
        hashlib.sha256,
    )
    return base64.urlsafe_b64encode(mac.digest()).decode().rstrip("=")


def verify_relay_signature(header_sig: str | None, payload: LoginCallbackReq) -> None:
    """X-Relay-Signature 헤더를 검증합니다."""
    if header_sig is None:
        raise HTTPException(
            status_code=Config.HttpStatus.UNAUTHORIZED,
            detail="Missing X-Relay-Signature header",
        )

    secret = Config.RELAY_CLIENT_SECRETS
    expect = sign_payload(payload, secret)
    if not hmac.compare_digest(header_sig, expect):
        raise HTTPException(
            status_code=Config.HttpStatus.UNAUTHORIZED,
            detail="Invalid X-Relay-Signature header",
        )


def verify_timestamp(ts: int, tolerance: int = Config.NONCE_TTL_SECONDS) -> None:
    """타임스탬프가 허용 범위인지 검증합니다."""
    now = int(time.time())
    if abs(now - ts) > tolerance:
        raise HTTPException(
            status_code=Config.HttpStatus.UNAUTHORIZED,
            detail="Timestamp is out of acceptable range",
        )


def mark_nonce_once(nonce: str) -> None:
    """nonce를 1회용으로 체크합니다."""
    if not nonce:
        raise HTTPException(status_code=400, detail="missing_nonce")

    was_added = _NONCE_CACHE.add(
        key=nonce,
        value=int(time.time()),
        expire=Config.NONCE_TTL_SECONDS,
    )

    if not was_added:
        raise HTTPException(status_code=400, detail="reused_nonce")


RELAY_REQUEST_SIGNATURE_VERSION = "SANDOL-RELAY-HMAC-V1"
ISSUE_LINK_PATH = "/issue_login_link"


def build_relay_request_headers(
    secret: str, client_key: str, path: str, body: bytes
) -> dict[str, str]:
    """auth-relay 서버 간 API 요청 서명 헤더를 만듭니다.

    canonical 문자열(auth-relay README의 요청 서명 규약과 동일):
    버전, 메서드(POST), relay 기준 경로, timestamp, nonce, client_key,
    본문 SHA-256 hex를 줄바꿈으로 이어 HMAC-SHA256(base64url, 패딩 제거)으로 서명한다.
    """
    ts = str(int(time.time()))
    nonce = secrets.token_urlsafe(24)
    canonical = "\n".join(
        [
            RELAY_REQUEST_SIGNATURE_VERSION,
            "POST",
            path,
            ts,
            nonce,
            client_key,
            hashlib.sha256(body).hexdigest(),
        ]
    )
    mac = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256)
    return {
        "Content-Type": "application/json",
        "X-Relay-Client-Key": client_key,
        "X-Relay-Timestamp": ts,
        "X-Relay-Nonce": nonce,
        "X-Relay-Request-Signature": base64.urlsafe_b64encode(mac.digest())
        .decode()
        .rstrip("="),
    }


def expected_keycloak_issuer() -> str:
    return f"{Config.KC_SERVER_URL}realms/{Config.KC_REALM}"


def audience_matches(aud_claim: Any, expected_aud: str) -> bool:
    if isinstance(aud_claim, str):
        return aud_claim == expected_aud
    if isinstance(aud_claim, list):
        return expected_aud in aud_claim
    return False


def validate_login_callback_claims(payload: LoginCallbackReq) -> None:
    expected_issuer = expected_keycloak_issuer()

    if payload.issuer != expected_issuer:
        raise HTTPException(
            status_code=Config.HttpStatus.UNAUTHORIZED,
            detail="invalid_callback_issuer",
        )
    if payload.aud != Config.KC_CLIENT_ID:
        raise HTTPException(
            status_code=Config.HttpStatus.UNAUTHORIZED,
            detail="invalid_callback_audience",
        )
    if payload.client_key != Config.KC_CLIENT_ID:
        raise HTTPException(
            status_code=Config.HttpStatus.UNAUTHORIZED,
            detail="invalid_callback_client_key",
        )


def extract_keycloak_sub(decrypted_access_token: str) -> str:
    """Access Token에서 Keycloak `sub` 값을 추출합니다."""
    try:
        token_payload: dict[str, object] = jwt.decode(
            decrypted_access_token,
            options={
                "verify_signature": False,
                "verify_exp": False,
                "verify_aud": False,
                "verify_iss": False,
            },
        )
    except InvalidTokenError as exc:
        raise HTTPException(
            status_code=Config.HttpStatus.UNAUTHORIZED,
            detail="invalid_access_token_payload",
        ) from exc

    exp_claim = token_payload.get("exp")
    if not isinstance(exp_claim, int):
        raise HTTPException(
            status_code=Config.HttpStatus.UNAUTHORIZED,
            detail="invalid_access_token_exp",
        )
    if exp_claim <= int(time.time()):
        raise HTTPException(
            status_code=Config.HttpStatus.UNAUTHORIZED,
            detail="expired_access_token",
        )

    issuer_claim = token_payload.get("iss")
    if issuer_claim != expected_keycloak_issuer():
        raise HTTPException(
            status_code=Config.HttpStatus.UNAUTHORIZED,
            detail="invalid_access_token_issuer",
        )

    azp_claim = token_payload.get("azp")
    aud_claim = token_payload.get("aud")
    client_matches = False

    if isinstance(azp_claim, str):
        client_matches = azp_claim == Config.KC_CLIENT_ID
    else:
        client_matches = audience_matches(aud_claim, Config.KC_CLIENT_ID)

    if not client_matches:
        # logger.debug(
        #     "Access token client claims do not match expected client_id: azp=%s aud=%s (expected %s)",
        #     azp_claim,
        #     aud_claim,
        #     Config.KC_CLIENT_ID,
        # )
        raise HTTPException(
            status_code=Config.HttpStatus.UNAUTHORIZED,
            detail="invalid_access_token_audience",
        )

    keycloak_sub = token_payload.get("sub")
    if not isinstance(keycloak_sub, str) or not keycloak_sub:
        # logger.debug(
        #     "Access token missing valid 'sub' claim: %s", token_payload
        # )
        raise HTTPException(
            status_code=Config.HttpStatus.UNAUTHORIZED,
            detail="missing_access_token_sub",
        )
    return keycloak_sub


def get_expiry_datetime(expires_in: int) -> datetime:
    """현재 시간 기준 expires_in 초 후의 만료 시각을 계산합니다.

    Offline Token의 경우 expires_in=0으로 반환되며, 이는 무제한을 의미합니다.
    이 경우 충분히 긴 기간(10년)을 설정합니다.
    """
    if expires_in == 0:
        # Offline Token: 무제한 (10년으로 설정)
        return datetime.now(timezone.utc) + timedelta(days=365 * 10)
    return datetime.now(timezone.utc) + timedelta(seconds=expires_in)


def _extract_oauth_error_code(response_body: bytes | str | None) -> str | None:
    """Keycloak 오류 응답 본문에서 OAuth error 코드를 꺼냅니다. 파싱 불가면 None."""
    if not response_body:
        return None
    try:
        parsed = json.loads(response_body)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    code = parsed.get("error")
    return code if isinstance(code, str) else None


async def request_token_refresh(
    refresh_token: str, *, keycloak_sub: str | None = None
) -> dict[str, Any]:
    """Keycloak 클라이언트를 사용해 Refresh Token으로 토큰을 갱신합니다."""
    kc: KeycloakOpenID = get_keycloak_client()

    try:
        # python-keycloak이 내부에서 /token 엔드포인트를 호출
        # refresh token 회전 때문에 요청이 닿은 뒤의 재시도는 위험해 연결 실패만 재시도한다.
        token_data: dict[str, Any] = await call_with_retry(
            lambda: kc.a_refresh_token(refresh_token),
            operation="token_refresh",
            idempotent=False,
        )
        logger.debug(
            "Token refresh via Keycloak client succeeded for keycloak_sub=%s",
            keycloak_sub,
        )
        return token_data

    except KeycloakError as exc:
        # python-keycloak 공통 예외
        body = (
            exc.response_body.decode()
            if isinstance(exc.response_body, (bytes, bytearray))
            else exc.response_body
        )
        logger.error(
            "Keycloak token refresh failed via client "
            "(status_code=%s) for keycloak_sub=%s: %s",
            exc.response_code,
            keycloak_sub,
            body,
        )

        if exc.response_code == Config.HttpStatus.BAD_REQUEST:
            error_code = _extract_oauth_error_code(exc.response_body)
            if error_code == "invalid_grant":
                # Keycloak은 세션 없음·토큰 만료·issuer 불일치를 모두 invalid_grant로 응답
                raise HTTPException(
                    status_code=Config.HttpStatus.UNAUTHORIZED,
                    detail="인증 세션이 만료되었습니다. 다시 로그인해주세요.",
                ) from exc
            # invalid_client 등은 설정 오류일 수 있어 세션 만료로 단정하지 않는다.
            logger.warning(
                "Keycloak token refresh rejected without invalid_grant "
                "(status_code=%s, error=%s) for keycloak_sub=%s",
                exc.response_code,
                error_code,
                keycloak_sub,
            )
            raise HTTPException(
                status_code=Config.HttpStatus.SERVICE_UNAVAILABLE,
                detail="토큰 갱신이 일시적으로 거부되었습니다.",
            ) from exc

        if is_unavailable(exc):
            raise HTTPException(
                status_code=Config.HttpStatus.SERVICE_UNAVAILABLE,
                detail="인증 서버 연결이 원활하지 않습니다.",
            ) from exc
        raise HTTPException(
            status_code=Config.HttpStatus.INTERNAL_SERVER_ERROR,
            detail="토큰 갱신 중 서버 오류가 발생했습니다.",
        ) from exc

    except Exception as exc:  # noqa: BLE001
        logger.error("Token refresh via Keycloak client failed: %s", exc)
        raise HTTPException(
            status_code=Config.HttpStatus.INTERNAL_SERVER_ERROR,
            detail="토큰 갱신 요청 중 오류가 발생했습니다.",
        ) from exc


async def generate_login_link(payload: Payload, client: AsyncClient) -> IssueLinkRes:
    """로그인 링크를 auth-relay로부터 발급받습니다."""
    chatbot_user_id = payload.user_id
    if chatbot_user_id is None:
        raise KakaoError("사용자 정보를 확인할 수 없습니다. 잠시 후 다시 시도해주세요.")

    try:
        callback_url = TypeAdapter(HttpUrl).validate_python(Config.LOGIN_CALLBACK_URL)
    except Exception as exc:  # noqa: BLE001
        raise KakaoError(
            "로그인 링크를 준비하는 중 오류가 발생했습니다. 잠시 후 다시 시도해주세요."
        ) from exc

    request_payload = IssueLinkReq(
        chatbot_user_id=chatbot_user_id,
        callback_url=callback_url,
        client_key=Config.KC_CLIENT_ID,
        redirect_after=Config.LOGIN_REDIRECT_AFTER,
    )
    payload_dict = request_payload.model_dump(mode="json")
    logger.debug(payload_dict)
    # 서명한 바이트를 그대로 보낸다(재직렬화하면 본문 해시가 달라진다).
    body = json.dumps(payload_dict, separators=(",", ":")).encode("utf-8")
    if Config.RELAY_ISSUE_LINK_SECRET:
        headers = build_relay_request_headers(
            Config.RELAY_ISSUE_LINK_SECRET,
            request_payload.client_key,
            ISSUE_LINK_PATH,
            body,
        )
    else:
        # 비밀 미설정: 기동 시 ERROR를 1회 남겼으므로 요청마다는 DEBUG로만 남긴다.
        logger.debug("issue_login_link sent unsigned (no RELAY_ISSUE_LINK_SECRET)")
        headers = {"Content-Type": "application/json"}
    try:
        response = await client.post(
            f"{Config.AUTH_RELAY_URL}{ISSUE_LINK_PATH}",
            content=body,
            headers=headers,
        )
        response.raise_for_status()
    except HTTPStatusError as exc:
        logger.error(
            "Auth relay login link issuance failed: %s - %s",
            exc.response.status_code,
            exc.response.text,
        )
        raise KakaoError(
            "로그인 링크를 생성하지 못했습니다. 잠시 후 다시 시도해주세요."
        ) from exc
    except RequestError as exc:
        # 공개 HTTPS 경로에서는 DNS·TLS·타임아웃 실패가 생길 수 있다.
        logger.error("Auth relay login link request error: %s", type(exc).__name__)
        raise KakaoError(
            "로그인 링크를 생성하지 못했습니다. 잠시 후 다시 시도해주세요."
        ) from exc

    try:
        return IssueLinkRes.model_validate(response.json())
    except Exception as exc:  # noqa: BLE001
        raise KakaoError(
            "로그인 링크 응답을 처리하는 중 오류가 발생했습니다. 잠시 후 다시 시도해주세요."
        ) from exc


def _kakao_identity_matches(
    *,
    db_user: "User",
    kakao_id: str,
    plusfriend_user_key: str | None,
) -> bool:
    """비교 규칙입니다.

    - 입력 plusfriend_user_key와 DB plusfriend_user_key가 둘 다 있으면 그것만으로 비교한다 (kakao_id 무시)
    - 그 외에는 kakao_id로 비교한다
    """
    if plusfriend_user_key and db_user.plusfriend_user_key:
        return db_user.plusfriend_user_key == plusfriend_user_key
    return db_user.kakao_id == kakao_id


def _normalize_to_utc(dt: datetime) -> datetime:
    """Datetime 객체를 UTC 기준으로 변환합니다."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _has_active_login_session(user: User) -> bool:
    """기존 매핑이 재로그인 없이 사용 가능한 활성 세션인지 확인합니다."""
    if (
        not user.keycloak_id
        or not user.refresh_token
        or not user.refresh_token_expires_at
    ):
        return False

    refresh_expires_at = _normalize_to_utc(user.refresh_token_expires_at)
    if refresh_expires_at <= datetime.now(timezone.utc):
        return False

    try:
        decrypt_token(user.refresh_token)
    except (ValueError, RuntimeError):
        return False

    return True


async def _has_active_remote_login_session(user: User) -> bool:
    """Keycloak에 refresh token을 확인해 기존 매핑이 실제로 활성 상태인지 판단합니다.

    Returns:
        bool: invalid_grant(401)일 때만 False(stale, 매핑 교체 허용)이다.
            invalid_grant가 아닌 400(invalid_client 등)·5xx·네트워크 오류는
            원인을 알 수 없으므로 True(계정 충돌 유지, fail-closed)로 본다.
    """
    if not _has_active_login_session(user):
        return False

    refresh_token = user.refresh_token
    if refresh_token is None:
        return False

    try:
        decrypted_refresh_token = decrypt_token(refresh_token)
    except (ValueError, RuntimeError):
        logger.warning(
            "Treating Kakao-Keycloak mapping as stale because refresh token decryption failed for sub=%s",
            user.keycloak_id,
        )
        return False

    try:
        token_response = await request_token_refresh(
            decrypted_refresh_token,
            keycloak_sub=user.keycloak_id,
        )
    except HTTPException as exc:
        if exc.status_code == Config.HttpStatus.UNAUTHORIZED:
            logger.info(
                "Treating Kakao-Keycloak mapping as stale because remote refresh session is no longer valid for sub=%s",
                user.keycloak_id,
            )
            return False

        logger.warning(
            "Preserving Kakao-Keycloak conflict because remote refresh validation failed unexpectedly for sub=%s status=%s",
            user.keycloak_id,
            exc.status_code,
        )
        return True

    try:
        user.access_token = encrypt_token(str(token_response["access_token"]))
        user.refresh_token = encrypt_token(str(token_response["refresh_token"]))
        user.access_token_expires_at = get_expiry_datetime(
            int(token_response["expires_in"])
        )
        user.refresh_token_expires_at = get_expiry_datetime(
            int(token_response["refresh_expires_in"])
        )
    except (KeyError, ValueError, RuntimeError) as exc:
        logger.warning(
            "Preserving Kakao-Keycloak conflict because refreshed token payload could not be persisted for sub=%s: %s",
            user.keycloak_id,
            exc,
            exc_info=True,
        )
        return True

    return True


async def map_keycloak_user(
    db: AsyncSession,
    kakao_id: str,
    keycloak_sub: str,  # OIDC/JWT의 sub (경계에서만 sub라고 부름)
    decrypted_access_token: str,
    decrypted_refresh_token: str,
    expires_in: int,
    refresh_expires_in: int,
    plusfriend_user_key: str | None = None,
) -> "User":
    """Keycloak 계정과 카카오 사용자를 매핑하고 토큰/만료 시각을 갱신합니다.

    충돌 규칙을 검증한 뒤 기존 사용자 레코드를 갱신하거나 신규 사용자를 생성합니다.

    Args:
        db (AsyncSession): 비동기 DB 세션.
        kakao_id (str): 카카오 사용자 식별자.
        keycloak_sub (str): Keycloak 토큰의 sub 값.
        decrypted_access_token (str): 평문 액세스 토큰.
        decrypted_refresh_token (str): 평문 리프레시 토큰.
        expires_in (int): 액세스 토큰 만료까지의 초 단위 값.
        refresh_expires_in (int): 리프레시 토큰 만료까지의 초 단위 값.
        plusfriend_user_key (str | None): 카카오 plusfriend 식별자.

    Returns:
        User: 갱신 또는 생성된 사용자 레코드.
    """
    encrypted_access_token = encrypt_token(decrypted_access_token)
    encrypted_refresh_token = encrypt_token(decrypted_refresh_token)
    access_expires_at = get_expiry_datetime(expires_in)
    refresh_expires_at = get_expiry_datetime(refresh_expires_in)

    try:
        async with db.begin():
            # 후보 조회: sub / kakao_id / (있으면) plusfriend_user_key
            conds = [User.keycloak_id == keycloak_sub, User.kakao_id == kakao_id]
            if plusfriend_user_key:
                conds.append(User.plusfriend_user_key == plusfriend_user_key)

            stmt = select(User).where(or_(*conds))
            result = await db.execute(stmt)
            rows = list(result.scalars().all())

            user_by_keycloak = next(
                (u for u in rows if u.keycloak_id == keycloak_sub), None
            )

            # "카카오 측 매칭"은 plusfriend_user_key 우선으로 잡는다(있으면)
            user_by_pf = (
                next(
                    (u for u in rows if u.plusfriend_user_key == plusfriend_user_key),
                    None,
                )
                if plusfriend_user_key
                else None
            )
            user_by_kakao = next((u for u in rows if u.kakao_id == kakao_id), None)

            user_by_kakao_identity = user_by_pf or user_by_kakao

            # 케이스 1) 둘 다 같은 레코드로 매칭 (정상)
            if (
                user_by_keycloak
                and user_by_kakao_identity
                and user_by_keycloak.id == user_by_kakao_identity.id
            ):
                u = user_by_keycloak
                u.access_token = encrypted_access_token
                u.refresh_token = encrypted_refresh_token
                u.access_token_expires_at = access_expires_at
                u.refresh_token_expires_at = refresh_expires_at
                # 식별자 값은 저장은 해두되, 비교는 위 규칙대로 처리
                u.kakao_id = kakao_id
                u.plusfriend_user_key = plusfriend_user_key
                await db.flush()
                await db.refresh(u)
                return u

            # 케이스 2) keycloak_sub는 있는데, "카카오 사용자"가 불일치
            if user_by_keycloak and not _kakao_identity_matches(
                db_user=user_by_keycloak,
                kakao_id=kakao_id,
                plusfriend_user_key=plusfriend_user_key,
            ):
                raise HTTPException(
                    status_code=409,
                    detail="해당 Keycloak 계정은 이미 다른 카카오 계정과 연결되어 있습니다.",
                )

            # 케이스 3) 카카오 사용자는 있는데, keycloak_sub가 불일치
            if (
                user_by_kakao_identity
                and user_by_kakao_identity.keycloak_id != keycloak_sub
            ):
                if await _has_active_remote_login_session(user_by_kakao_identity):
                    # 여기서도 ‘카카오 사용자’ 자체는 이미 user_by_kakao_identity로 결정된 상태
                    raise HTTPException(
                        status_code=409,
                        detail="해당 카카오 계정은 이미 다른 Keycloak 계정과 연결되어 있습니다.",
                    )

                logger.info(
                    "Replacing stale Kakao-Keycloak mapping for kakao_id=%s old_sub=%s new_sub=%s",
                    user_by_kakao_identity.kakao_id,
                    user_by_kakao_identity.keycloak_id,
                    keycloak_sub,
                )

            # 케이스 4) 한쪽만 존재: 충돌이 아니라면 같은 사용자로 보고 붙여서 갱신
            existing_user = user_by_keycloak or user_by_kakao_identity

            # 케이스 5) 완전 신규
            if existing_user is None:
                new_user = User(
                    keycloak_id=keycloak_sub,
                    kakao_id=kakao_id,
                    plusfriend_user_key=plusfriend_user_key,
                    app_user_id=None,
                    kakao_admin=False,
                    access_token=encrypted_access_token,
                    refresh_token=encrypted_refresh_token,
                    access_token_expires_at=access_expires_at,
                    refresh_token_expires_at=refresh_expires_at,
                )
                db.add(new_user)
                await db.flush()
                await db.refresh(new_user)
                return new_user

            # (추가 안전장치) 혹시라도 sub가 있는데 카카오 불일치면 위에서 이미 차단됨
            existing_user.keycloak_id = keycloak_sub
            existing_user.kakao_id = kakao_id
            existing_user.plusfriend_user_key = plusfriend_user_key
            existing_user.access_token = encrypted_access_token
            existing_user.refresh_token = encrypted_refresh_token
            existing_user.access_token_expires_at = access_expires_at
            existing_user.refresh_token_expires_at = refresh_expires_at
            await db.flush()
            await db.refresh(existing_user)
            return existing_user

    except IntegrityError as exc:
        logger.error("IntegrityError while mapping user: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=409,
            detail="이미 다른 계정에 의해 매핑이 생성되었거나 충돌이 발생했습니다. 다시 시도해주세요.",
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "Failed to map Keycloak user to Kakao user in DB: %s", exc, exc_info=True
        )
        raise HTTPException(
            status_code=Config.HttpStatus.INTERNAL_SERVER_ERROR,
            detail="Failed to map user in database",
        ) from exc
