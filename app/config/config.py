"""FastAPI 앱의 설정을 정의하는 모듈입니다.

이 모듈은 환경 변수를 로드하고, 로깅을 설정하며, FastAPI 애플리케이션의 설정 값을 관리하는 Config 클래스를 제공합니다.
또한, meal_types.json 파일에서 식사 유형을 불러오는 기능도 포함되어 있습니다.
"""

import logging
import os

from dotenv import load_dotenv
from pytz import timezone

from app.validators.redirects import normalize_optional_relative_path

# 환경 변수 로딩
load_dotenv()

CONFIG_DIR = os.path.dirname(__file__)
DEFAULT_CACHE_DIR = os.path.abspath(os.path.join(CONFIG_DIR, "..", "..", ".cache"))
CACHE_DIR = os.getenv("CACHE_DIR", DEFAULT_CACHE_DIR)
# 카카오 플랫폼이 일반 스킬 응답을 기다리는 상한이며 서버 처리 예산과 구분한다.
KAKAO_PLATFORM_TIMEOUT_SECONDS = 5.0

# 로깅 설정
logger = logging.getLogger("sandol_kakao_bot_service")
logger.setLevel(logging.DEBUG)  # 모든 로그 기록

console_handler = logging.StreamHandler()
if os.getenv("DEBUG", "False").lower() == "true":
    console_handler.setLevel(logging.DEBUG)  # DEBUG 이상 출력
else:
    # DEBUG 모드가 아닐 때는 INFO 이상만 출력
    console_handler.setLevel(logging.INFO)  # INFO 이상만 출력
console_formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
console_handler.setFormatter(console_formatter)

logger.addHandler(console_handler)


class Config:
    """FastAPI 설정 값을 관리하는 클래스입니다.

    이 클래스는 환경 변수에서 설정 값을 로드하고, 기본 값을 제공합니다.
    또한, meal_types.json 파일에서 식사 유형을 불러오는 기능도 포함되어 있습니다.
    """

    debug = os.getenv("DEBUG", "False").lower() == "true"

    KAKAO_REQUEST_TIMEOUT_SECONDS = float(
        os.getenv("KAKAO_REQUEST_TIMEOUT_SECONDS", "4.0")
    )
    DOWNSTREAM_HTTP_TIMEOUT_SECONDS = float(
        os.getenv("DOWNSTREAM_HTTP_TIMEOUT_SECONDS", "3.0")
    )
    DOWNSTREAM_HTTP_CONNECT_TIMEOUT_SECONDS = float(
        os.getenv("DOWNSTREAM_HTTP_CONNECT_TIMEOUT_SECONDS", "1.0")
    )

    BASE_URL = os.getenv("BASE_URL", "https://sandol.sio2.kr/kakao-bot").rstrip("/")

    DATABASE_URL = os.getenv(
        "DATABASE_URL", "sqlite+aiosqlite:///./kakao_bot_service.db"
    )
    MEAL_SERVICE_URL = os.getenv(
        "MEAL_SERVICE_URL", "http://meal-service:80/meal"
    ).rstrip("/")
    STATIC_INFO_SERVICE_URL = os.getenv(
        "STATIC_INFO_SERVICE_URL", "http://static-info-service:80/static-info"
    ).rstrip("/")
    NOTICE_SERVICE_URL = os.getenv(
        "NOTICE_SERVICE_URL", "http://notice-notification:8081/notice-notification"
    ).rstrip("/")
    CLASSROOM_TIMETABLE_SERVICE_URL = os.getenv(
        "CLASSROOM_TIMETABLE_SERVICE_URL",
        "http://classroom-timetable-service:80/classroom-timetable",
    ).rstrip("/")
    AUTH_RELAY_URL = os.getenv("AUTH_RELAY_URL", "http://auth-relay:8000/relay").rstrip(
        "/"
    )
    LOGIN_CALLBACK_URL = os.getenv("LOGIN_CALLBACK_URL", f"{BASE_URL}/users/callback")
    LOGIN_REDIRECT_AFTER = normalize_optional_relative_path(
        os.getenv("LOGIN_REDIRECT_AFTER")
    )

    # 도움말 블록 ID. 빈 값이면 "도움말" 발화(message 액션)로 대체한다.
    HELP_BLOCK_ID = os.getenv("HELP_BLOCK_ID", "67218b3757cc8a7ef532157e").strip()

    # 학교 이북 주간 식단표. 이미지를 못 가져올 때 안내할 웹 주소이자 meal-service 크롤러의 원본이다.
    WEEKLY_MENU_URL = os.getenv(
        "WEEKLY_MENU_URL", "https://ibook.tukorea.ac.kr/Viewer/menu02"
    )

    KC_SERVER_URL = (
        os.getenv("KC_SERVER_URL", "https://sandol.sio2.kr/auth/").rstrip("/") + "/"
    )
    KC_CLIENT_ID = os.getenv("KC_CLIENT_ID", "sandol-kakao-bot")
    KC_REALM = os.getenv("KC_REALM", "Sandori")
    KC_CLIENT_SECRET = os.getenv("KC_CLIENT_SECRET")
    KC_ADMIN_ROLE = os.getenv("KC_ADMIN_ROLE", "global_admin")
    # 카카오 응답 예산(5초)을 넘기지 않도록 Keycloak 클라이언트 HTTP 타임아웃을 제한한다.
    # DB 조회·JWT 디코딩 등 나머지 처리 시간을 남겨두기 위해 예산보다 짧게 잡는다.
    # python-keycloak의 timeout 파라미터가 int만 받으므로 초 단위 정수로 둔다.
    KC_HTTP_TIMEOUT_SECONDS = int(os.getenv("KC_HTTP_TIMEOUT_SECONDS", "3"))
    # 서비스 -> Keycloak 내부 호출 주소(/auth 포함). 비면 KC_SERVER_URL을 그대로 쓴다.
    # issuer 검증과 사용자에게 보이는 로그인·로그아웃 URL은 항상 KC_SERVER_URL(공개) 기준이다.
    KC_INTERNAL_URL = (
        os.getenv("KC_INTERNAL_URL", "").strip().rstrip("/") + "/"
        if os.getenv("KC_INTERNAL_URL", "").strip()
        else KC_SERVER_URL
    )
    # Keycloak 호출 실패(연결·타임아웃·5xx) 시 추가 재시도 횟수와 대기 시간.
    KC_RETRY_COUNT = int(os.getenv("KC_RETRY_COUNT", "1"))
    KC_RETRY_BACKOFF_SECONDS = float(os.getenv("KC_RETRY_BACKOFF_SECONDS", "0.2"))
    # 관리자 토큰을 만료 이 초만큼 앞서 새로 받는다.
    KC_ADMIN_TOKEN_LEEWAY_SECONDS = float(
        os.getenv("KC_ADMIN_TOKEN_LEEWAY_SECONDS", "30")
    )
    # false면 invalid_grant여도 저장된 토큰을 지우지 않는다(재로그인 안내만 한다).
    KC_TOKEN_PURGE_ENABLED = (
        os.getenv("KC_TOKEN_PURGE_ENABLED", "true").lower() == "true"
    )

    ADMIN_PANEL_ENABLED = os.getenv("ADMIN_PANEL_ENABLED", "true").lower() == "true"
    ADMIN_SESSION_TTL_SECONDS = int(os.getenv("ADMIN_SESSION_TTL_SECONDS", "3600"))

    TIMEZONE = os.getenv("TIMEZONE", "Asia/Seoul")
    TZ = timezone(TIMEZONE)

    TOKEN_ENCRYPTION_KEY = os.getenv("TOKEN_ENCRYPTION_KEY")

    RELAY_CLIENT_SECRETS = os.getenv("RELAY_CLIENT_SECRETS", "")
    # auth-relay issue_login_link 요청 서명 비밀(relay의 <CLIENT>__ISSUE_LINK_SECRET과 같은 값)
    RELAY_ISSUE_LINK_SECRET = os.getenv("RELAY_ISSUE_LINK_SECRET", "")
    NONCE_TTL_SECONDS = int(os.getenv("NONCE_TTL_SECONDS", "300"))

    @classmethod
    def _validate(cls) -> None:
        if not 0 < cls.KAKAO_REQUEST_TIMEOUT_SECONDS < KAKAO_PLATFORM_TIMEOUT_SECONDS:
            raise ValueError(
                "KAKAO_REQUEST_TIMEOUT_SECONDS must be greater than 0 and less than "
                f"{KAKAO_PLATFORM_TIMEOUT_SECONDS:g}."
            )
        if not 0 < cls.KC_HTTP_TIMEOUT_SECONDS < cls.KAKAO_REQUEST_TIMEOUT_SECONDS:
            raise ValueError(
                "KC_HTTP_TIMEOUT_SECONDS must be greater than 0 and less than "
                "KAKAO_REQUEST_TIMEOUT_SECONDS."
            )
        if not cls.KC_INTERNAL_URL.startswith(("http://", "https://")):
            raise ValueError("KC_INTERNAL_URL must start with http:// or https://.")
        for name in (
            "DOWNSTREAM_HTTP_TIMEOUT_SECONDS",
            "DOWNSTREAM_HTTP_CONNECT_TIMEOUT_SECONDS",
        ):
            if not 0 < getattr(cls, name) < cls.KAKAO_REQUEST_TIMEOUT_SECONDS:
                raise ValueError(
                    f"{name} must be greater than 0 and less than "
                    "KAKAO_REQUEST_TIMEOUT_SECONDS."
                )
        if not cls.TOKEN_ENCRYPTION_KEY:
            raise RuntimeError("TOKEN_ENCRYPTION_KEY environment variable must be set.")
        if not cls.debug and not cls.KC_CLIENT_SECRET:
            raise RuntimeError(
                "KC_CLIENT_SECRET environment variable must be set when DEBUG is false."
            )
        if not cls.debug and not cls.RELAY_CLIENT_SECRETS:
            raise RuntimeError(
                "RELAY_CLIENT_SECRETS environment variable must be set and non-empty "
                "when DEBUG is false."
            )
        if not cls.debug and not cls.RELAY_ISSUE_LINK_SECRET:
            # 비밀 주입 전 재배포도 기동은 막지 않는다. 요청은 서명 없이 나가므로
            # relay가 warn이면 통과, enforce면 401이 되어 이 로그로 원인을 찾는다.
            logger.error(
                "RELAY_ISSUE_LINK_SECRET is not set: issue_login_link requests "
                "will be sent unsigned."
            )

    class HttpStatus:
        """HTTP 상태 코드를 정의하는 클래스입니다."""

        OK = 200
        CREATED = 201
        NO_CONTENT = 204
        BAD_REQUEST = 400
        UNAUTHORIZED = 401
        FORBIDDEN = 403
        NOT_FOUND = 404
        CONFLICT = 409
        INTERNAL_SERVER_ERROR = 500
        BAD_GATEWAY = 502
        SERVICE_UNAVAILABLE = 503


Config._validate()
