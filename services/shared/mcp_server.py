"""Reusable Streamable HTTP MCP JSON-RPC 2.0 server with independent JWT verification."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest

from shared.auth import (
    AuthError,
    check_tool_permission,
    extract_bearer_from_headers,
    verify_token,
)

MCP_CALLS_TOTAL = Counter(
    "day28_mcp_calls_total",
    "Total MCP tool calls by server, tool, and outcome.",
    ["server", "tool", "outcome"],
)

MCP_DENIED_TOTAL = Counter(
    "day28_mcp_denied_total",
    "Total MCP tool calls denied by RBAC.",
    ["server", "tool", "role"],
)


@dataclass
class ToolDef:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any], dict[str, Any]], Any]


def create_mcp_app(server_name: str, tools: list[ToolDef]) -> FastAPI:
    app = FastAPI(title=f"Vin Day-28 {server_name}", version="1.0.0")
    tool_map = {t.name: t for t in tools}

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": server_name}

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> JSONResponse:
        jwt_secret = os.environ.get("JWT_SECRET", "")
        token = extract_bearer_from_headers(dict(request.headers), server_name=server_name)
        try:
            claims = verify_token(token, jwt_secret)
        except AuthError as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32001, "message": exc.detail},
                },
            )

        try:
            body = await request.json()
        except Exception:
            return JSONResponse(
                status_code=400,
                content={
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Invalid JSON payload"},
                },
            )

        def protocol_error(code: int, message: str, req_id: Any = None) -> JSONResponse:
            return JSONResponse(status_code=400, content={
                "jsonrpc": "2.0", "id": req_id,
                "error": {"code": code, "message": message},
            })

        if (not isinstance(body, dict) or body.get("jsonrpc") != "2.0"
                or not isinstance(body.get("method"), str) or not body["method"]):
            return protocol_error(-32600, "Invalid JSON-RPC request")

        req_id = body.get("id")
        method = body["method"]
        params = body.get("params", {})
        if not isinstance(params, dict):
            return protocol_error(-32602, "params must be a JSON object", req_id)

        if method == "initialize":
            return JSONResponse(
                status_code=200,
                content={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": server_name, "version": "1.0.0"},
                    },
                },
            )

        if method == "notifications/initialized":
            return JSONResponse(status_code=200, content={"jsonrpc": "2.0", "id": req_id, "result": {}})

        if method == "tools/list":
            listed = [
                {
                    "name": t.name,
                    "description": t.description,
                    "inputSchema": t.input_schema,
                }
                for t in tools
            ]
            return JSONResponse(
                status_code=200,
                content={"jsonrpc": "2.0", "id": req_id, "result": {"tools": listed}},
            )

        if method == "tools/call":
            tool_name = params.get("name")
            args = params.get("arguments", {})
            if not isinstance(tool_name, str) or not tool_name or not isinstance(args, dict):
                return protocol_error(
                    -32602, "Tool name must be a non-empty string and arguments a JSON object", req_id,
                )
            tool = tool_map.get(tool_name)
            if tool is None:
                MCP_CALLS_TOTAL.labels(server=server_name, tool=tool_name or "unknown", outcome="not_found").inc()
                return JSONResponse(
                    status_code=404,
                    content={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                    },
                )

            role = str(claims["role"])
            if not check_tool_permission(tool_name, role):
                MCP_DENIED_TOTAL.labels(server=server_name, tool=tool_name, role=role).inc()
                MCP_CALLS_TOTAL.labels(server=server_name, tool=tool_name, outcome="denied").inc()
                return JSONResponse(
                    status_code=403,
                    content={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32003,
                            "message": f"Forbidden: role '{role}' is not allowed to call '{tool_name}'",
                        },
                    },
                )

            try:
                output = tool.handler(args, claims)
                MCP_CALLS_TOTAL.labels(server=server_name, tool=tool_name, outcome="ok").inc()
                text_payload = json.dumps(output, ensure_ascii=False, default=str)
                safe_output = json.loads(text_payload)
                return JSONResponse(
                    status_code=200,
                    content={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": text_payload}],
                            "structuredContent": safe_output,
                            "isError": False,
                        },
                    },
                )
            except ValueError as exc:
                MCP_CALLS_TOTAL.labels(server=server_name, tool=tool_name, outcome="bad_request").inc()
                return JSONResponse(
                    status_code=400,
                    content={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": str(exc)},
                    },
                )
            except Exception as exc:
                MCP_CALLS_TOTAL.labels(server=server_name, tool=tool_name, outcome="error").inc()
                return JSONResponse(
                    status_code=500,
                    content={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32000, "message": str(exc)},
                    },
                )

        return JSONResponse(
            status_code=400,
            content={
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unsupported MCP method: {method}"},
            },
        )

    return app
