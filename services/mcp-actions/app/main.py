"""mcp-actions: idempotent ERP write tool (create_credit_request)."""

from __future__ import annotations

import hashlib
import os
import re
from typing import Any

import psycopg

from shared.mcp_server import ToolDef, create_mcp_app

ACCOUNT_ID_RE = re.compile(r"^C-\d+$")
MAX_REQUESTED_VND = 5_000_000_000


def _pg_dsn() -> str:
    return (
        f"host={os.environ.get('PG_HOST', 'postgres')} "
        f"port={os.environ.get('PG_PORT', '5432')} "
        f"dbname={os.environ.get('PG_DB', 'capstone')} "
        f"user={os.environ.get('PG_APP_USER', 'agent_app')} "
        f"password={os.environ.get('PG_APP_PASSWORD', '')}"
    )


def derive_request_id(idempotency_key: str) -> str:
    """Derive deterministic R-<num> identifier from idempotency_key."""
    digest = hashlib.sha256(idempotency_key.encode("utf-8")).digest()
    num = 10_000_000 + (int.from_bytes(digest[:5], "big") % 90_000_000)
    return f"R-{num}"


def validate_credit_request_args(args: dict[str, Any]) -> tuple[str, int, str, str]:
    account_id = str(args.get("account_id", "")).strip()
    if not ACCOUNT_ID_RE.match(account_id):
        raise ValueError("account_id must match C-<digits>")

    try:
        requested_vnd = int(args.get("requested_vnd", 0))
    except (TypeError, ValueError) as exc:
        raise ValueError("requested_vnd must be an integer") from exc

    if requested_vnd <= 0 or requested_vnd > MAX_REQUESTED_VND:
        raise ValueError(f"requested_vnd must be between 1 and {MAX_REQUESTED_VND}")

    reason = str(args.get("reason", "")).strip()
    if not reason:
        raise ValueError("reason must not be empty")

    idempotency_key = str(args.get("idempotency_key", "")).strip()
    if not (8 <= len(idempotency_key) <= 80):
        raise ValueError("idempotency_key length must be between 8 and 80 characters")

    return account_id, requested_vnd, reason, idempotency_key


def handle_create_credit_request(args: dict[str, Any], _claims: dict[str, Any]) -> dict[str, Any]:
    account_id, requested_vnd, reason, idempotency_key = validate_credit_request_args(args)
    request_id = derive_request_id(idempotency_key)

    with psycopg.connect(_pg_dsn()) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM crm.accounts WHERE id = %s", (account_id,))
            if cur.fetchone() is None:
                raise ValueError(f"Account '{account_id}' does not exist in crm.accounts")

            cur.execute(
                """
                INSERT INTO erp.credit_requests
                    (id, account_id, requested_vnd, reason, status, idempotency_key, updated_at)
                VALUES (%s, %s, %s, %s, 'submitted', %s, now())
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING id, status
                """,
                (request_id, account_id, requested_vnd, reason, idempotency_key),
            )
            inserted = cur.fetchone()
            if inserted is not None:
                conn.commit()
                return {
                    "request_id": inserted[0],
                    "status": inserted[1],
                    "created": True,
                    "idempotent_replay": False,
                }

            cur.execute(
                "SELECT id, status FROM erp.credit_requests WHERE idempotency_key = %s",
                (idempotency_key,),
            )
            existing = cur.fetchone()
            conn.commit()
            if existing is None:
                raise RuntimeError("Idempotent lookup failed after ON CONFLICT")
            return {
                "request_id": existing[0],
                "status": existing[1],
                "created": False,
                "idempotent_replay": True,
            }


TOOLS = [
    ToolDef(
        name="create_credit_request",
        description=(
            "Tạo yêu cầu nâng hạn mức tín dụng trong ERP (trạng thái submitted, idempotent). "
            "CHỈ dùng cho analyst/admin sau khi người duyệt xác nhận; 0 < requested_vnd <= 5.000.000.000."
        ),
        input_schema={
            "type": "object",
            "required": ["account_id", "requested_vnd", "reason", "idempotency_key"],
            "properties": {
                "account_id": {"type": "string", "description": "Mã khách hàng dạng C-xxxx."},
                "requested_vnd": {"type": "integer", "minimum": 1, "maximum": MAX_REQUESTED_VND},
                "reason": {"type": "string", "minLength": 1},
                "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 80},
            },
        },
        handler=handle_create_credit_request,
    )
]

app = create_mcp_app("mcp-actions", TOOLS)
