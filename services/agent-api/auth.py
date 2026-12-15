"""JWT authentication and role verification for agent-api."""

from __future__ import annotations

import hmac
import time
from dataclasses import dataclass

import jwt
from fastapi import Depends, Header, HTTPException

from config import (
    ADMIN_PASSWORD,
    ANALYST_PASSWORD,
    JWT_ISSUER,
    JWT_SECRET,
    JWT_TTL_SECONDS,
    VIEWER_PASSWORD,
)


@dataclass(frozen=True)
class UserClaims:
    sub: str
    role: str
    token: str


_USER_PASSWORDS: dict[str, tuple[str, str]] = {
    "viewer": ("viewer", VIEWER_PASSWORD),
    "analyst": ("analyst", ANALYST_PASSWORD),
    "admin": ("admin", ADMIN_PASSWORD),
}


def authenticate_user(username: str, password: str) -> tuple[str, str]:
    """Verify username/password and return (access_token, role)."""
    entry = _USER_PASSWORDS.get(username)
    if not entry:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    role, expected_password = entry
    if not expected_password or not hmac.compare_digest(
        password.encode("utf-8"), expected_password.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="Invalid credentials")

    if not JWT_SECRET:
        raise HTTPException(status_code=503, detail="JWT secret not configured")

    now = int(time.time())
    payload = {
        "iss": JWT_ISSUER,
        "sub": username,
        "role": role,
        "iat": now,
        "exp": now + JWT_TTL_SECONDS,
    }
    token = jwt.encode(payload, JWT_SECRET, algorithm="HS256")
    return token, role


def decode_token(token: str) -> UserClaims:
    """Verify HS256 JWT with issuer vin-day28 and required claims."""
    if not JWT_SECRET:
        raise HTTPException(status_code=503, detail="JWT secret not configured")
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "HS256":
            raise HTTPException(status_code=401, detail=f"Disallowed JWT algorithm: {header.get('alg')}")
        payload = jwt.decode(
            token,
            JWT_SECRET,
            algorithms=["HS256"],
            issuer=JWT_ISSUER,
            options={"require": ["exp", "sub", "role", "iss", "iat"]},
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail=f"Invalid token: {exc}") from exc

    sub = str(payload.get("sub", ""))
    role = str(payload.get("role", ""))
    if not sub or role not in {"viewer", "analyst", "admin", "research"}:
        raise HTTPException(status_code=401, detail="Invalid token claims")
    return UserClaims(sub=sub, role=role, token=token)


def get_current_user(authorization: str | None = Header(default=None)) -> UserClaims:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    token = authorization[len("Bearer ") :].strip()
    return decode_token(token)
