"""mcp-data: 5 read-only MCP tools for CRM, ERP, Gold, and OpenLineage."""

from __future__ import annotations

import os
from typing import Any

import httpx
import psycopg
from psycopg.rows import dict_row

from shared.mcp_server import ToolDef, create_mcp_app

DATASETS_META = {
    "crm.accounts": {
        "layer": "source_postgres",
        "columns": ["id", "display_name", "region", "segment", "status", "credit_vnd", "updated_at"],
        "description": "Danh sách khách hàng B2B và hạn mức tín dụng hiện tại.",
    },
    "erp.orders": {
        "layer": "source_postgres",
        "columns": ["id", "account_id", "amount_vnd", "status", "updated_at"],
        "description": "Đơn hàng thiết bị văn phòng (draft, confirmed, paid). Chỉ analyst/admin được đọc.",
    },
    "erp.credit_requests": {
        "layer": "source_postgres",
        "columns": ["id", "account_id", "requested_vnd", "reason", "status", "idempotency_key", "updated_at"],
        "description": "Yêu cầu nâng hạn mức tín dụng. Chỉ analyst/admin được đọc.",
    },
    "gold.account_facts": {
        "layer": "lakehouse_gold",
        "columns": [
            "account_id",
            "display_name",
            "region",
            "segment",
            "status",
            "credit_vnd",
            "confirmed_order_count",
            "confirmed_total_vnd",
            "open_credit_requests",
            "gold_version",
        ],
        "description": "Bảng tổng hợp Gold theo khách hàng (confirmed_total_vnd tính trên đơn confirmed + paid).",
    },
    "gold.region_summary": {
        "layer": "lakehouse_gold",
        "columns": [
            "region",
            "account_count",
            "total_credit_vnd",
            "confirmed_order_count",
            "confirmed_total_vnd",
            "open_credit_requests",
        ],
        "description": "Tổng hợp doanh thu và hạn mức theo 8 vùng phân phối.",
    },
}


def _pg_dsn() -> str:
    return (
        f"host={os.environ.get('PG_HOST', 'postgres')} "
        f"port={os.environ.get('PG_PORT', '5432')} "
        f"dbname={os.environ.get('PG_DB', 'capstone')} "
        f"user={os.environ.get('PG_APP_USER', 'agent_app')} "
        f"password={os.environ.get('PG_APP_PASSWORD', '')}"
    )


def _pipeline_headers() -> dict[str, str]:
    token = os.environ.get("PIPELINE_TOKEN", "")
    return {"Authorization": f"Bearer {token}"}


def _pipeline_url() -> str:
    return os.environ.get("PIPELINE_URL", "http://pipeline:8000").rstrip("/")


def handle_describe_dataset(args: dict[str, Any], _claims: dict[str, Any]) -> dict[str, Any]:
    name = args.get("name")
    if name:
        if name not in DATASETS_META:
            raise ValueError(f"Unknown dataset '{name}'. Available: {sorted(DATASETS_META)}")
        return {"dataset": name, **DATASETS_META[name]}
    return {"datasets": DATASETS_META}


def handle_read_crm(args: dict[str, Any], _claims: dict[str, Any]) -> dict[str, Any]:
    account_id = args.get("account_id")
    region = args.get("region")
    segment = args.get("segment")
    limit = int(args.get("limit", 20))
    if limit < 1 or limit > 200:
        raise ValueError("limit must be between 1 and 200")

    clauses: list[str] = []
    params: list[Any] = []
    if account_id:
        clauses.append("id = %s")
        params.append(str(account_id))
    if region:
        clauses.append("region = %s")
        params.append(str(region))
    if segment:
        if segment not in ("sme", "mid", "enterprise"):
            raise ValueError("segment must be sme, mid, or enterprise")
        clauses.append("segment = %s")
        params.append(segment)

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = (
        "SELECT id, display_name, region, segment, status, credit_vnd, updated_at "
        f"FROM crm.accounts {where_sql} ORDER BY id LIMIT %s"
    )
    params.append(limit)

    with psycopg.connect(_pg_dsn(), row_factory=dict_row) as conn:
        rows = conn.execute(sql, params).fetchall()
    return {"count": len(rows), "accounts": rows}


def handle_read_erp(args: dict[str, Any], _claims: dict[str, Any]) -> dict[str, Any]:
    kind = str(args.get("kind", "orders"))
    if kind not in ("orders", "credit_requests"):
        raise ValueError("kind must be 'orders' or 'credit_requests'")
    account_id = args.get("account_id")
    status = args.get("status")
    limit = int(args.get("limit", 20))
    if limit < 1 or limit > 200:
        raise ValueError("limit must be between 1 and 200")

    clauses: list[str] = []
    params: list[Any] = []
    if account_id:
        clauses.append("account_id = %s")
        params.append(str(account_id))
    if status:
        clauses.append("status = %s")
        params.append(str(status))
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    if kind == "orders":
        sql = (
            "SELECT id, account_id, amount_vnd, status, updated_at "
            f"FROM erp.orders {where_sql} ORDER BY updated_at DESC, id DESC LIMIT %s"
        )
    else:
        sql = (
            "SELECT id, account_id, requested_vnd, reason, status, idempotency_key, updated_at "
            f"FROM erp.credit_requests {where_sql} ORDER BY updated_at DESC, id DESC LIMIT %s"
        )
    params.append(limit)

    with psycopg.connect(_pg_dsn(), row_factory=dict_row) as conn:
        rows = conn.execute(sql, params).fetchall()
    return {"kind": kind, "count": len(rows), "records": rows}


def handle_query_gold(args: dict[str, Any], _claims: dict[str, Any]) -> dict[str, Any]:
    view = str(args.get("view", "account_facts"))
    if view not in ("account_facts", "region_summary"):
        raise ValueError("view must be 'account_facts' or 'region_summary'")
    account_id = args.get("account_id")

    with httpx.Client(timeout=15.0) as client:
        if view == "region_summary":
            resp = client.get(f"{_pipeline_url()}/gold/region_summary", headers=_pipeline_headers())
            resp.raise_for_status()
            return resp.json()

        if account_id:
            resp = client.get(
                f"{_pipeline_url()}/facts/{account_id}",
                headers=_pipeline_headers(),
            )
            if resp.status_code == 404:
                raise ValueError(f"Account '{account_id}' not found in Gold")
            resp.raise_for_status()
            return resp.json()

        pub_resp = client.get(f"{_pipeline_url()}/publication", headers=_pipeline_headers())
        pub_resp.raise_for_status()
        gold_version = pub_resp.json()["gold_version"]

    with psycopg.connect(_pg_dsn(), row_factory=dict_row) as conn:
        rows = conn.execute(
            "SELECT account_id, display_name, region, segment, status, credit_vnd, "
            "confirmed_order_count, confirmed_total_vnd, open_credit_requests, gold_version "
            "FROM serving.account_features ORDER BY confirmed_total_vnd DESC LIMIT 20"
        ).fetchall()
    return {"gold_version": gold_version, "count": len(rows), "accounts": rows}


def handle_get_lineage(args: dict[str, Any], _claims: dict[str, Any]) -> dict[str, Any]:
    limit = int(args.get("limit", 10))
    if limit < 1 or limit > 100:
        raise ValueError("limit must be between 1 and 100")

    with httpx.Client(timeout=15.0) as client:
        events_resp = client.get(
            f"{_pipeline_url()}/lineage/events",
            params={"limit": limit},
            headers=_pipeline_headers(),
        )
        events_resp.raise_for_status()
        pub_resp = client.get(f"{_pipeline_url()}/publication", headers=_pipeline_headers())
        gold_version = pub_resp.json().get("gold_version") if pub_resp.status_code == 200 else None
        payload = events_resp.json()
        payload["gold_version"] = gold_version
        return payload


TOOLS = [
    ToolDef(
        name="describe_dataset",
        description=(
            "Mô tả schema và ý nghĩa các bảng dữ liệu CRM, ERP và Lakehouse Gold. "
            "Tham số tùy chọn: name (ví dụ 'crm.accounts', 'gold.account_facts')."
        ),
        input_schema={
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Tên dataset (tùy chọn)."}},
        },
        handler=handle_describe_dataset,
    ),
    ToolDef(
        name="read_crm",
        description=(
            "Đọc thông tin khách hàng từ CRM (tên, vùng, phân khúc, trạng thái, hạn mức tín dụng hiện tại). "
            "Quyền: viewer, analyst, admin."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "account_id": {"type": "string", "description": "Mã khách hàng dạng C-xxxx."},
                "region": {"type": "string", "description": "Tên vùng phân phối."},
                "segment": {"type": "string", "enum": ["sme", "mid", "enterprise"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
            },
        },
        handler=handle_read_crm,
    ),
    ToolDef(
        name="read_erp",
        description=(
            "Đọc đơn hàng (kind='orders') hoặc yêu cầu hạn mức (kind='credit_requests') từ ERP. "
            "CHỈ dành cho analyst và admin; viewer bị từ chối."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "account_id": {"type": "string", "description": "Mã khách hàng dạng C-xxxx."},
                "kind": {"type": "string", "enum": ["orders", "credit_requests"], "default": "orders"},
                "status": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
            },
        },
        handler=handle_read_erp,
    ),
    ToolDef(
        name="query_gold",
        description=(
            "Truy vấn tầng Gold (doanh thu xác nhận confirmed_total_vnd, số đơn xác nhận, số yêu cầu mở) "
            "luôn trả kèm gold_version đã công bố. view='account_facts' hoặc 'region_summary'."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "view": {"type": "string", "enum": ["account_facts", "region_summary"], "default": "account_facts"},
                "account_id": {"type": "string", "description": "Mã khách hàng khi view='account_facts'."},
            },
        },
        handler=handle_query_gold,
    ),
    ToolDef(
        name="get_lineage",
        description=(
            "Lấy danh sách sự kiện OpenLineage của Lakehouse pipeline và phiên bản gold_version hiện hành."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10},
            },
        },
        handler=handle_get_lineage,
    ),
]

app = create_mcp_app("mcp-data", TOOLS)
