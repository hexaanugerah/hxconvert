"""Password hashing, JWT handling and authentication dependencies."""
from datetime import datetime, timedelta, timezone
import uuid

import bcrypt
import jwt
from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.models.user import User

ALGORITHM = "HS256"
ACCESS_COOKIE = "dc_access"
GUEST_COOKIE = "dc_guest"


class AuthError(Exception):
    def __init__(self, message: str = "Not authenticated"):
        self.message = message


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except ValueError:
        return False


def create_access_token(user_id: str, token_version: int = 0) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,
        "ver": int(token_version or 0),
        "iat": now,
        "exp": now + timedelta(minutes=settings.access_token_expire_minutes),
    }
    return jwt.encode(payload, settings.secret_key, algorithm=ALGORITHM)


def decode_access_token(token: str) -> dict | None:
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[ALGORITHM])
    except jwt.PyJWTError:
        return None
    subject = payload.get("sub")
    return payload if isinstance(subject, str) else None


def _token_from_request(request: Request) -> str | None:
    header = request.headers.get("Authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return request.cookies.get(ACCESS_COOKIE)


def get_optional_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    token = _token_from_request(request)
    if not token:
        return None
    payload = decode_access_token(token)
    if not payload:
        return None
    user_id = payload.get("sub")
    user = db.get(User, user_id) if isinstance(user_id, str) else None
    if user is None:
        return None
    try:
        token_version = int(payload.get("ver", 0))
    except (TypeError, ValueError):
        return None
    if int(user.token_version or 0) != token_version:
        # Logged out or the password changed: this token was revoked.
        return None
    return user


def get_current_user(user: User | None = Depends(get_optional_user)) -> User:
    if user is None:
        raise AuthError()
    return user


def cookie_options() -> dict:
    """Shared Set-Cookie attributes for guest and auth cookies.

    ``COOKIE_SAMESITE=lax`` works for local development, the Vercel rewrite
    proxy, and custom domains under one apex. Use ``none`` only when the
    browser calls the API on a different site directly; it is automatically
    paired with ``Secure`` because browsers reject it otherwise.
    """
    return {
        "httponly": True,
        "samesite": settings.cookie_samesite,
        "secure": settings.cookie_is_secure,
        "path": "/",
    }


def get_or_create_guest_id(request: Request, response=None) -> str | None:
    """Return the caller's anonymous session id, or None when anonymous use is disabled."""
    if not settings.allow_anonymous:
        return None
    guest_id = request.cookies.get(GUEST_COOKIE)
    if guest_id:
        try:
            uuid.UUID(guest_id)
            return guest_id
        except ValueError:
            pass
    guest_id = str(uuid.uuid4())
    if response is not None:
        response.set_cookie(
            GUEST_COOKIE,
            guest_id,
            max_age=60 * 60 * 24 * 30,
            **cookie_options(),
        )
    return guest_id
