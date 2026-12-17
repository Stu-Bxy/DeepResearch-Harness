from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
import json
import os
import secrets

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from core.config import BACKEND_DIR

AUTH_USERNAME = os.getenv("AUTH_USERNAME", "local-user")
AUTH_PASSWORD = os.getenv("AUTH_PASSWORD", "")
AUTH_SECRET = os.getenv("AUTH_SECRET", "")
ACCESS_TOKEN_TTL = timedelta(hours=12)
bearer_scheme = HTTPBearer(auto_error=False)


def _auth_is_configured() -> bool:
    return bool(AUTH_PASSWORD) and len(AUTH_SECRET.encode("utf-8")) >= 32


def _encode_part(value: bytes) -> str:
    return urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _decode_part(value: str) -> bytes:
    return urlsafe_b64decode(value + "=" * (-len(value) % 4))


def issue_access_token(user_id: str) -> tuple[str, int]:
    if not _auth_is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="请在 backend/.env 配置 AUTH_PASSWORD 和至少 32 字节的 AUTH_SECRET",
        )
    now = datetime.now(timezone.utc)
    expires = now + ACCESS_TOKEN_TTL
    payload = _encode_part(
        json.dumps(
            {"sub": user_id, "iat": int(now.timestamp()), "exp": int(expires.timestamp())},
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signature = _encode_part(
        hmac.new(AUTH_SECRET.encode("utf-8"), payload.encode("ascii"), sha256).digest()
    )
    return f"{payload}.{signature}", int(ACCESS_TOKEN_TTL.total_seconds())


def authenticate_user(username: str, password: str) -> str:
    if not _auth_is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="服务端尚未配置身份认证，请配置 backend/.env",
        )
    valid_username = secrets.compare_digest(username, AUTH_USERNAME)
    valid_password = secrets.compare_digest(password, AUTH_PASSWORD)
    if not (valid_username and valid_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="用户名或密码错误",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return AUTH_USERNAME


def get_current_user_id(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> str:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="请先登录",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        payload_part, signature = credentials.credentials.split(".", maxsplit=1)
        expected_signature = _encode_part(
            hmac.new(
                AUTH_SECRET.encode("utf-8"), payload_part.encode("ascii"), sha256
            ).digest()
        )
        if not _auth_is_configured() or not hmac.compare_digest(signature, expected_signature):
            raise ValueError("Invalid token signature")
        payload = json.loads(_decode_part(payload_part))
        if payload["exp"] <= datetime.now(timezone.utc).timestamp():
            raise ValueError("Expired token")
        if payload.get("sub") != AUTH_USERNAME:
            raise ValueError("Unknown user")
    except (ValueError, KeyError, json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="登录已失效，请重新登录",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return payload["sub"]
