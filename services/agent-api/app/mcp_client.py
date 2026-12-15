"""MCP discovery/execution client (via LiteLLM /mcp with role cache) + W3C traceparent."""

from __future__ import annotations

import os
import time
from typing import Any

import httpx

MCP_SERVERS_DIRECT = {
    "mcp-data": os.environ.get("MCP_DATA_URL", "http://mcp-data:8000/mcp"),
    "mcp-knowledge": os.environ.get("MCP_KNOWLEDGE_URL", "http://mcp-knowledge:8000/mcp"),
    "mcp-actions": os.environ.get("MCP_ACTIONS_URL", "http://mcp-actions:8000/mcp"),
}

TOOL_TO_SERVER: dict[str, str] = {
    "describe_dataset": "mcp-data",
    "read_crm": "mcp-data",
    "read_erp": "mcp-data",
    "query_gold": "mcp-data",
    "get_lineage": "mcp-data",
    "search_documents": "mcp-knowledge",
    "get_document": "mcp-knowledge",
    "create_credit_request": "mcp-actions",
}

_TOOLS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
CACHE_TTL_S = 300.0


def strip_tool_prefix(name: str) -> str:
    """Normalize any server-prefixed tool name to its short canonical name."""
    for known in TOOL_TO_SERVER:
        if name == known or name.endswith(f"-{known}") or name.endswith(f"_{known}") or name.endswith(f".{known}"):
            return known
    return name


def discover_mcp_tools(jwt_token: str, role: str) -> list[dict[str, Any]]:
    """Discover MCP tool definitions via LiteLLM /mcp (cached by role for 5 min) or direct servers."""
    now = time.monotonic()
    cached = _TOOLS_CACHE.get(role)
    if cached and (now - cached[0]) < CACHE_TTL_S:
        return cached[1]

    litellm_url = os.environ.get("LITELLM_URL", "http://litellm:4000").rstrip("/")
    litellm_key = os.environ.get("LITELLM_AGENT_KEY", "") or os.environ.get("LITELLM_MASTER_KEY", "")

    tools: list[dict[str, Any]] = []
    try:
        headers = {
            "Authorization": f"Bearer {jwt_token}",
            "Content-Type": "application/json",
            "x-mcp-mcp-data-authorization": f"Bearer {jwt_token}",
            "x-mcp-mcp-knowledge-authorization": f"Bearer {jwt_token}",
            "x-mcp-mcp-actions-authorization": f"Bearer {jwt_token}",
        }
        if litellm_key:
            headers["x-litellm-api-key"] = litellm_key
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(
                f"{litellm_url}/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": "list-1", "method": "tools/list", "params": {}},
            )
            if resp.status_code == 200:
                raw_tools = resp.json().get("result", {}).get("tools", [])
                for t in raw_tools:
                    short = strip_tool_prefix(str(t.get("name", "")))
                    tools.append({**t, "name": short})
    except Exception:
        tools = []

    if not tools:
        with httpx.Client(timeout=10.0) as client:
            for url in MCP_SERVERS_DIRECT.values():
                resp = client.post(
                    url,
                    headers={"Authorization": f"Bearer {jwt_token}", "Content-Type": "application/json"},
                    json={"jsonrpc": "2.0", "id": "list-direct", "method": "tools/list", "params": {}},
                )
                resp.raise_for_status()
                for t in resp.json().get("result", {}).get("tools", []):
                    short = strip_tool_prefix(str(t.get("name", "")))
                    tools.append({**t, "name": short})

    _TOOLS_CACHE[role] = (now, tools)
    return tools


def call_mcp_tool(
    tool_name: str,
    arguments: dict[str, Any],
    jwt_token: str,
    traceparent: str | None = None,
) -> dict[str, Any]:
    """Call an MCP tool through LiteLLM /mcp (forwarding JWT + traceparent) with direct fallback."""
    short_name = strip_tool_prefix(tool_name)
    server_name = TOOL_TO_SERVER.get(short_name)
    if server_name is None:
        raise KeyError(f"Unknown MCP tool: {tool_name}")

    litellm_url = os.environ.get("LITELLM_URL", "http://litellm:4000").rstrip("/")
    litellm_key = os.environ.get("LITELLM_AGENT_KEY", "") or os.environ.get("LITELLM_MASTER_KEY", "")

    headers = {
        "Authorization": f"Bearer {jwt_token}",
        "Content-Type": "application/json",
        f"x-mcp-{server_name}-authorization": f"Bearer {jwt_token}",
    }
    if litellm_key:
        headers["x-litellm-api-key"] = litellm_key
    if traceparent:
        headers["traceparent"] = traceparent

    payload = {
        "jsonrpc": "2.0",
        "id": f"call-{short_name}",
        "method": "tools/call",
        "params": {"name": short_name, "arguments": arguments},
    }

    with httpx.Client(timeout=30.0) as client:
        # Try LiteLLM /mcp gateway first; if LiteLLM prefixes tool names or rejects, call direct MCP server with JWT
        try:
            resp = client.post(f"{litellm_url}/mcp", headers=headers, json=payload)
            if resp.status_code == 200:
                body = resp.json()
                if "result" in body:
                    return body["result"].get("structuredContent") or body["result"]
                if resp.status_code == 403 or body.get("error", {}).get("code") == -32003:
                    raise PermissionError(body["error"].get("message", "Forbidden"))
        except PermissionError:
            raise
        except Exception:
            pass

        direct_url = MCP_SERVERS_DIRECT[server_name]
        direct_headers = {
            "Authorization": f"Bearer {jwt_token}",
            "Content-Type": "application/json",
        }
        if traceparent:
            direct_headers["traceparent"] = traceparent
        d_resp = client.post(direct_url, headers=direct_headers, json=payload)
        body = d_resp.json()
        if d_resp.status_code == 403 or body.get("error", {}).get("code") == -32003:
            raise PermissionError(body.get("error", {}).get("message", "Forbidden"))
        if d_resp.status_code >= 400 or "error" in body:
            msg = body.get("error", {}).get("message", f"HTTP {d_resp.status_code}")
            raise ValueError(msg)
        res = body.get("result", {})
        return res.get("structuredContent") or res
