"""Magic-link tokens and session JWTs.

- Tokens: 256 bits from `secrets`, delivered once by email; only SHA-256(token) is stored.
- Sessions: a row in auth_sessions + an HS256 JWT (sid, sub, exp) in an HttpOnly cookie. The JWT is
  verified on every request *and* the session row is checked, so sessions can be revoked server-side.
"""
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

import jwt

from .config import get_settings

JWT_ALG = "HS256"
JWT_AUD = "das-session"


def new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def constant_time_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a, b)


def normalize_email(email: str) -> str:
    return email.strip().lower()


def issue_session_jwt(session_id: str, user_id: str, expires_at: datetime) -> str:
    s = get_settings()
    return jwt.encode(
        {"sid": session_id, "sub": user_id, "aud": JWT_AUD, "iat": datetime.now(timezone.utc), "exp": expires_at},
        s.session_secret,
        algorithm=JWT_ALG,
    )


def decode_session_jwt(token: str) -> dict | None:
    s = get_settings()
    try:
        return jwt.decode(token, s.session_secret, algorithms=[JWT_ALG], audience=JWT_AUD)
    except jwt.PyJWTError:
        return None


def session_expiry() -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=get_settings().session_ttl_hours)
