"""Password hashing (scrypt, stdlib) and opaque bearer tokens (only SHA-256 stored)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import TOKEN_TTL_DAYS
from app.models import ApiToken, User

_N, _R, _P = 2**14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(password: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        return False
    _, salt_b64, dk_b64 = stored.split("$")
    dk = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt_b64), n=_N, r=_R, p=_P, dklen=32)
    return hmac.compare_digest(dk, base64.b64decode(dk_b64))


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_token(s: Session, user: User, label: str = "web") -> str:
    token = "twg_" + secrets.token_urlsafe(32)
    s.add(ApiToken(user_id=user.id, token_hash=_digest(token), label=label,
                   expires_at=datetime.now(timezone.utc) + timedelta(days=TOKEN_TTL_DAYS)))
    s.flush()
    return token


def user_for_token(s: Session, token: str | None) -> User | None:
    if not token:
        return None
    row = s.scalar(select(ApiToken).where(ApiToken.token_hash == _digest(token)))
    if row is None:
        return None
    exp = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=timezone.utc)
    if exp < datetime.now(timezone.utc):
        return None
    return s.get(User, row.user_id)


def revoke_token(s: Session, token: str) -> None:
    row = s.scalar(select(ApiToken).where(ApiToken.token_hash == _digest(token)))
    if row:
        s.delete(row)


def bearer_from_header(value: str | None) -> str | None:
    if not value:
        return None
    parts = value.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return None
