"""Shared JWT (HS256) authentication and RBAC tool/document authorization."""

from __future__ import annotations

import time
from typing import Any

import jwt
from jwt import InvalidTokenError

JWT_ISSUER = "vin-day28"
JWT_ALGORITHM = "HS256"
VALID_ROLES = frozenset({"viewer", "analyst", "admin", "research"})

TOOL_ROLES: dict[str, frozenset[str]] = {
    "describe_dataset": frozenset({"viewer", "analyst", "admin", "research"}),
    "read_crm": frozenset({"viewer", "analyst", "admin"}),
    "read_erp": frozenset({"analyst", "admin"}),
    "query_gold": frozenset({"viewer", "analyst", "admin"}),
    "get_lineage": frozenset({"viewer", "analyst", "admin"}),
    "search_documents": frozenset({"viewer", "analyst", "admin", "research"}),
    "get_document": frozenset({"viewer", "analyst", "admin", "research"}),
    "create_credit_request": frozenset({"analyst", "admin"}),
    "run_python": frozenset({"viewer", "analyst", "admin"}),
    "ask_research_agent": frozenset({"analyst", "admin"}),
}

ALLOWED_DOC_ROLES: dict[str, list[str]] = {
    "viewer": ["viewer"],
    "analyst": ["viewer", "analyst"],
    "research": ["viewer", "analyst"],
    "admin": ["viewer", "analyst", "admin"],
}


class AuthError(Exception):
    """Authentication or authorization error with HTTP status code."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def issue_token(sub: str, role: str, secret: str, ttl_seconds: int = 3600) -> str:
    """Sign an HS256 JWT token with mandatory iss, sub, role, iat, exp claims."""
    if role not in VALID_ROLES:
        raise ValueError(f"Unsupported role: {role}")
    if not secret:
        raise ValueError("JWT secret must not be empty")
    now = int(time.time())
    payload = {
        "iss": JWT_ISSUER,
        "sub": sub,
        "role": role,
        "iat": now,
        "exp": now + ttl_seconds,
    }
    return jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)


def verify_token(token: str, secret: str) -> dict[str, Any]:
    """Verify an HS256 JWT strictly (rejects alg=none, missing claims, unknown role)."""
    if not secret:
        raise AuthError(500, "JWT secret is not configured")
    if not token:
        raise AuthError(401, "Missing bearer token")

    try:
        header = jwt.get_unverified_header(token)
    except InvalidTokenError as exc:
        raise AuthError(401, f"Malformed token header: {exc}") from exc

    if header.get("alg") != JWT_ALGORITHM:
        raise AuthError(401, f"Disallowed JWT algorithm: {header.get('alg')}")

    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=[JWT_ALGORITHM],
            issuer=JWT_ISSUER,
            options={"require": ["exp", "sub", "role", "iss", "iat"]},
        )
    except InvalidTokenError as exc:
        raise AuthError(401, f"Invalid token: {exc}") from exc

    role = claims.get("role")
    if role not in VALID_ROLES:
        raise AuthError(403, f"Forbidden role: {role!r}")
    if not isinstance(claims.get("sub"), str) or not claims["sub"].strip():
        raise AuthError(401, "Invalid sub claim")
    return claims


def extract_bearer_from_headers(
    headers: dict[str, str],
    server_name: str | None = None,
) -> str:
    """Extract JWT from Authorization or forwarded x-mcp-<server>-authorization headers."""
    lowered = {k.lower(): v for k, v in headers.items()}
    candidates: list[str] = []
    if server_name:
        hyphen_name = server_name.lower().replace("_", "-")
        under_name = server_name.lower().replace("-", "_")
        candidates.extend(
            [
                f"x-mcp-{hyphen_name}-authorization",
                f"x-mcp-{under_name}-authorization",
            ]
        )
    candidates.append("authorization")

    for hdr in candidates:
        raw = lowered.get(hdr, "").strip()
        if not raw:
            continue
        if raw.lower().startswith("bearer "):
            return raw[7:].strip()
        return raw
    return ""


def check_tool_permission(tool_name: str, role: str) -> bool:
    allowed = TOOL_ROLES.get(tool_name)
    if allowed is None:
        return False
    return role in allowed
