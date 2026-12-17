"""Configuration, RBAC matrix, and secret redaction for agent-api."""

from __future__ import annotations

import os
import re

JWT_SECRET = os.getenv("JWT_SECRET", "")
JWT_ISSUER = "vin-day28"
JWT_TTL_SECONDS = int(os.getenv("JWT_TTL_SECONDS", "3600"))

ANALYST_PASSWORD = os.getenv("ANALYST_PASSWORD", "")
VIEWER_PASSWORD = os.getenv("VIEWER_PASSWORD", "")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")

AGENT_DB_PASSWORD = os.getenv("AGENT_DB_PASSWORD", "")
AGENT_DB_HOST = os.getenv("AGENT_DB_HOST", "postgres")
AGENT_DB_PORT = int(os.getenv("AGENT_DB_PORT", "5432"))
AGENT_DB_NAME = os.getenv("AGENT_DB_NAME", "agent")
AGENT_DB_USER = os.getenv("AGENT_DB_USER", "agent_state")

LITELLM_BASE_URL = os.getenv("LITELLM_BASE_URL", "http://litellm:4000").rstrip("/")
LITELLM_API_KEY = os.getenv("LITELLM_AGENT_KEY", os.getenv("LITELLM_MASTER_KEY", ""))
LLM_MODEL_ALIAS = os.getenv("LLM_MODEL_ALIAS", "llm")
LLM_MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "3072"))

SANDBOX_RUNNER_URL = os.getenv("SANDBOX_RUNNER_URL", "http://sandbox-runner:8000").rstrip("/")
SANDBOX_TOKEN = os.getenv("SANDBOX_TOKEN", "")

RESEARCH_AGENT_URL = os.getenv("RESEARCH_AGENT_URL", "http://research-agent:8000").rstrip("/")
A2A_TOKEN = os.getenv("A2A_TOKEN", "")

MCP_CACHE_TTL_SECONDS = int(os.getenv("MCP_CACHE_TTL_SECONDS", "300"))

LANGFUSE_HOST = os.getenv("LANGFUSE_HOST", "http://langfuse-web:3000").rstrip("/")
LANGFUSE_PUBLIC_KEY = os.getenv("LANGFUSE_PUBLIC_KEY", "")
LANGFUSE_SECRET_KEY = os.getenv("LANGFUSE_SECRET_KEY", "")

# Direct MCP server fallback URLs (used if LiteLLM /mcp is unavailable or for direct tool routing)
MCP_DATA_URL = os.getenv("MCP_DATA_URL", "http://mcp-data:8000/mcp")
MCP_KNOWLEDGE_URL = os.getenv("MCP_KNOWLEDGE_URL", "http://mcp-knowledge:8000/mcp")
MCP_ACTIONS_URL = os.getenv("MCP_ACTIONS_URL", "http://mcp-actions:8000/mcp")

ROLE_PERMISSIONS: dict[str, set[str]] = {
    "viewer": {
        "describe_dataset",
        "read_crm",
        "query_gold",
        "get_lineage",
        "search_documents",
        "get_document",
        "run_python",
    },
    "analyst": {
        "describe_dataset",
        "read_crm",
        "read_erp",
        "query_gold",
        "get_lineage",
        "search_documents",
        "get_document",
        "create_credit_request",
        "run_python",
        "ask_research_agent",
    },
    "admin": {
        "describe_dataset",
        "read_crm",
        "read_erp",
        "query_gold",
        "get_lineage",
        "search_documents",
        "get_document",
        "create_credit_request",
        "run_python",
        "ask_research_agent",
    },
}

ALL_KNOWN_TOOLS: set[str] = ROLE_PERMISSIONS["admin"]

_SECRET_VALUES = [
    v
    for v in (
        JWT_SECRET,
        ANALYST_PASSWORD,
        VIEWER_PASSWORD,
        ADMIN_PASSWORD,
        AGENT_DB_PASSWORD,
        LITELLM_API_KEY,
        SANDBOX_TOKEN,
        A2A_TOKEN,
        LANGFUSE_SECRET_KEY,
    )
    if v and len(v) >= 6
]

_KEY_PATTERN = re.compile(r"(sk-[A-Za-z0-9_-]{12,}|AIza[0-9A-Za-z_-]{20,}|Bearer\s+[A-Za-z0-9._-]{16,})")


def redact_secrets(text: str) -> str:
    """Remove any known secret values or bearer/API-key patterns from logs/traces."""
    if not text:
        return text
    masked = text
    for secret in _SECRET_VALUES:
        if secret in masked:
            masked = masked.replace(secret, "***REDACTED***")
    masked = _KEY_PATTERN.sub("***REDACTED***", masked)
    return masked
