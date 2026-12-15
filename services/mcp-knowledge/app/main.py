"""mcp-knowledge: Qdrant semantic document search with mandatory query-level RBAC filter."""

from __future__ import annotations

import os
import re
from typing import Any

import httpx

from shared.auth import ALLOWED_DOC_ROLES
from shared.mcp_server import ToolDef, create_mcp_app

DOC_ID_RE = re.compile(r"^DOC-[A-Z0-9]+-[0-9]+$")


def _qdrant_headers() -> dict[str, str]:
    return {
        "api-key": os.environ.get("QDRANT_API_KEY", ""),
        "Content-Type": "application/json",
    }


def _qdrant_url() -> str:
    return os.environ.get("QDRANT_URL", "http://qdrant:6333").rstrip("/")


def _embed_query(text: str) -> list[float]:
    embed_base = os.environ.get("EMBED_API_BASE", "http://litellm:4000").rstrip("/")
    embed_key = os.environ.get("EMBED_API_KEY", "")
    headers = {"Content-Type": "application/json"}
    if embed_key:
        headers["Authorization"] = f"Bearer {embed_key}"

    with httpx.Client(timeout=30.0) as client:
        resp = client.post(
            f"{embed_base}/v1/embeddings",
            headers=headers,
            json={"model": "embed", "input": [text]},
        )
        resp.raise_for_status()
        vec = resp.json()["data"][0]["embedding"]
    if len(vec) != 384:
        raise RuntimeError(f"Expected 384-dim query vector, got {len(vec)}")
    return vec


def build_role_filter(role: str, category: str | None = None, doc_id: str | None = None) -> dict[str, Any]:
    """Build Qdrant filter enforcing min_role <= caller role directly inside Qdrant."""
    allowed_roles = ALLOWED_DOC_ROLES.get(role, ["viewer"])
    must: list[dict[str, Any]] = [
        {"key": "min_role", "match": {"any": allowed_roles}},
    ]
    if category:
        must.append({"key": "category", "match": {"value": category}})
    if doc_id:
        must.append({"key": "doc_id", "match": {"value": doc_id}})
    return {"must": must}


def handle_search_documents(args: dict[str, Any], claims: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query", "")).strip()
    if not query:
        raise ValueError("query must not be empty")
    top_k = int(args.get("top_k", 5))
    if top_k < 1 or top_k > 20:
        raise ValueError("top_k must be between 1 and 20")
    category = args.get("category")
    if category and category not in ("credit", "order", "data", "ops", "privacy", "agent", "vendor"):
        raise ValueError(f"Unsupported category: {category}")

    role = str(claims["role"])
    q_filter = build_role_filter(role, category=category)
    vector = _embed_query(query)

    with httpx.Client(timeout=20.0) as client:
        resp = client.post(
            f"{_qdrant_url()}/collections/docs/points/search",
            headers=_qdrant_headers(),
            json={
                "vector": vector,
                "limit": top_k,
                "filter": q_filter,
                "with_payload": True,
            },
        )
        resp.raise_for_status()
        hits = []
        for item in resp.json().get("result", []):
            pl = item.get("payload") or {}
            hits.append(
                {
                    "doc_id": pl.get("doc_id") or pl.get("id"),
                    "title": pl.get("title"),
                    "category": pl.get("category"),
                    "min_role": pl.get("min_role"),
                    "score": round(float(item.get("score", 0.0)), 4),
                    "content": pl.get("content"),
                }
            )
    return {"query": query, "allowed_roles": ALLOWED_DOC_ROLES.get(role, ["viewer"]), "hits": hits}


def handle_get_document(args: dict[str, Any], claims: dict[str, Any]) -> dict[str, Any]:
    doc_id = str(args.get("doc_id", "")).strip()
    if not DOC_ID_RE.match(doc_id):
        raise ValueError("doc_id must match DOC-<GROUP>-<NUM>")
    role = str(claims["role"])
    q_filter = build_role_filter(role, doc_id=doc_id)

    with httpx.Client(timeout=20.0) as client:
        resp = client.post(
            f"{_qdrant_url()}/collections/docs/points/scroll",
            headers=_qdrant_headers(),
            json={"limit": 1, "filter": q_filter, "with_payload": True, "with_vector": False},
        )
        resp.raise_for_status()
        pts = resp.json().get("result", {}).get("points", [])
    if not pts:
        return {"found": False, "doc_id": doc_id, "error": "Document not found or access denied for role"}
    pl = pts[0].get("payload") or {}
    return {
        "found": True,
        "doc_id": pl.get("doc_id") or pl.get("id"),
        "title": pl.get("title"),
        "category": pl.get("category"),
        "min_role": pl.get("min_role"),
        "content": pl.get("content"),
    }


TOOLS = [
    ToolDef(
        name="search_documents",
        description=(
            "Tìm kiếm ngữ nghĩa trong tài liệu chính sách nội bộ trên Qdrant (tự động lọc theo quyền vai trò)."
        ),
        input_schema={
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "description": "Câu hỏi hoặc từ khóa tiếng Việt."},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
                "category": {
                    "type": "string",
                    "enum": ["credit", "order", "data", "ops", "privacy", "agent", "vendor"],
                },
            },
        },
        handler=handle_search_documents,
    ),
    ToolDef(
        name="get_document",
        description="Lấy toàn văn một tài liệu chính sách theo mã doc_id (vd. DOC-CREDIT-01).",
        input_schema={
            "type": "object",
            "required": ["doc_id"],
            "properties": {
                "doc_id": {"type": "string", "description": "Mã tài liệu dạng DOC-<NHÓM>-<NN>."},
            },
        },
        handler=handle_get_document,
    ),
]

app = create_mcp_app("mcp-knowledge", TOOLS)
