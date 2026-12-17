"""MCP tool discovery/invocation, local tools (sandbox, A2A), RBAC wrapping, and HITL."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import uuid
from typing import Any

import httpx
from langchain_core.tools import StructuredTool
from langgraph.types import interrupt
from pydantic import BaseModel, Field, create_model

from auth import UserClaims
from config import (
    A2A_TOKEN,
    ALL_KNOWN_TOOLS,
    LITELLM_API_KEY,
    LITELLM_BASE_URL,
    MCP_ACTIONS_URL,
    MCP_CACHE_TTL_SECONDS,
    MCP_DATA_URL,
    MCP_KNOWLEDGE_URL,
    RESEARCH_AGENT_URL,
    ROLE_PERMISSIONS,
    SANDBOX_RUNNER_URL,
    SANDBOX_TOKEN,
    redact_secrets,
)
from metrics import AGENT_TOOL_DENIED_TOTAL
from tracing import TraceContext

logger = logging.getLogger("agent-api.tools")

_ACCOUNT_ID_RE = re.compile(r"^C-\d+$")
MAX_REQUESTED_VND = 5_000_000_000

# Cache of MCP tool definitions per role: role -> (expires_at, list[dict])
_MCP_TOOLS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
# Map short_name -> raw_name returned by LiteLLM /mcp (pre-seeded so /tools/call works cold)
_RAW_NAME_MAP: dict[str, str] = {
    "describe_dataset": "mcp_data-describe_dataset",
    "read_crm": "mcp_data-read_crm",
    "read_erp": "mcp_data-read_erp",
    "query_gold": "mcp_data-query_gold",
    "get_lineage": "mcp_data-get_lineage",
    "search_documents": "mcp_knowledge-search_documents",
    "get_document": "mcp_knowledge-get_document",
    "create_credit_request": "mcp_actions-create_credit_request",
}

_DIRECT_MCP_MAP: dict[str, str] = {
    "describe_dataset": MCP_DATA_URL,
    "read_crm": MCP_DATA_URL,
    "read_erp": MCP_DATA_URL,
    "query_gold": MCP_DATA_URL,
    "get_lineage": MCP_DATA_URL,
    "search_documents": MCP_KNOWLEDGE_URL,
    "get_document": MCP_KNOWLEDGE_URL,
    "create_credit_request": MCP_ACTIONS_URL,
}


def normalize_tool_name(raw_name: str) -> str:
    """Strip gateway prefixes (e.g. mcp_data-read_crm -> read_crm)."""
    if raw_name in ALL_KNOWN_TOOLS:
        return raw_name
    for sep in ("-", ":", "/", "."):
        if sep in raw_name:
            candidate = raw_name.split(sep, 1)[-1]
            if candidate in ALL_KNOWN_TOOLS:
                return candidate
    return raw_name


def _parse_mcp_response(resp: httpx.Response) -> dict[str, Any]:
    """Parse JSON or SSE streamable-HTTP MCP response."""
    content_type = resp.headers.get("content-type", "")
    text = resp.text.strip()
    if "text/event-stream" in content_type or text.startswith("event:") or text.startswith("data:"):
        last_data: dict[str, Any] = {}
        for line in text.splitlines():
            if line.startswith("data:"):
                payload = line[len("data:") :].strip()
                if payload and payload != "[DONE]":
                    try:
                        last_data = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
        if last_data:
            return last_data
    return resp.json()


async def _mcp_jsonrpc(
    url: str,
    method: str,
    params: dict[str, Any],
    user_jwt: str,
    traceparent: str,
) -> dict[str, Any]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {user_jwt}",
        "x-mcp-mcp-data-authorization": f"Bearer {user_jwt}",
        "x-mcp-mcp-knowledge-authorization": f"Bearer {user_jwt}",
        "x-mcp-mcp-actions-authorization": f"Bearer {user_jwt}",
        "traceparent": traceparent,
    }
    if LITELLM_API_KEY and url.startswith(LITELLM_BASE_URL):
        headers["x-litellm-api-key"] = LITELLM_API_KEY

    body = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": method,
        "params": params,
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(url, json=body, headers=headers)
        resp.raise_for_status()
        data = _parse_mcp_response(resp)
        if "error" in data and data["error"]:
            raise RuntimeError(f"MCP error: {data['error']}")
        return data.get("result", data)


async def fetch_mcp_tool_defs(user: UserClaims, traceparent: str) -> list[dict[str, Any]]:
    """Fetch MCP tool schemas via LiteLLM /mcp with per-role 5-minute TTL cache."""
    now = time.monotonic()
    cached = _MCP_TOOLS_CACHE.get(user.role)
    if cached and cached[0] > now:
        return cached[1]

    mcp_url = f"{LITELLM_BASE_URL}/mcp"
    tools: list[dict[str, Any]] = []
    try:
        res = await _mcp_jsonrpc(mcp_url, "tools/list", {}, user.token, traceparent)
        tools = list(res.get("tools", []))
    except Exception as exc:
        logger.warning("Failed to list tools from LiteLLM /mcp: %s", redact_secrets(str(exc)))
        # Fallback: query direct MCP servers if gateway /mcp list failed
        for server_url in dict.fromkeys(_DIRECT_MCP_MAP.values()):
            try:
                res = await _mcp_jsonrpc(server_url, "tools/list", {}, user.token, traceparent)
                tools.extend(res.get("tools", []))
            except Exception as sub_exc:
                logger.warning("Direct MCP list failed for %s: %s", server_url, sub_exc)

    for t in tools:
        raw = str(t.get("name", ""))
        short = normalize_tool_name(raw)
        if raw and short:
            _RAW_NAME_MAP[short] = raw

    if tools:
        _MCP_TOOLS_CACHE[user.role] = (now + MCP_CACHE_TTL_SECONDS, tools)
    return tools


async def call_mcp_tool(
    short_name: str,
    args: dict[str, Any],
    user_jwt: str,
    traceparent: str,
) -> Any:
    """Invoke an MCP tool via LiteLLM /mcp (with fallback to direct MCP server)."""
    raw_name = _RAW_NAME_MAP.get(short_name, short_name)
    mcp_url = f"{LITELLM_BASE_URL}/mcp"
    try:
        res = await _mcp_jsonrpc(
            mcp_url,
            "tools/call",
            {"name": raw_name, "arguments": args},
            user_jwt,
            traceparent,
        )
    except Exception as exc:
        direct_url = _DIRECT_MCP_MAP.get(short_name)
        if not direct_url:
            raise
        logger.warning("LiteLLM /mcp call failed for %s (%s), trying direct %s", short_name, exc, direct_url)
        res = await _mcp_jsonrpc(
            direct_url,
            "tools/call",
            {"name": short_name, "arguments": args},
            user_jwt,
            traceparent,
        )

    # Extract text content from MCP CallToolResult
    if isinstance(res, dict) and "content" in res and isinstance(res["content"], list):
        texts = [c.get("text", "") for c in res["content"] if isinstance(c, dict) and "text" in c]
        joined = "\n".join(texts).strip()
        if res.get("isError"):
            raise RuntimeError(joined or "MCP tool returned error")
        try:
            return json.loads(joined)
        except json.JSONDecodeError:
            return joined
    return res


async def call_sandbox_run(code: str) -> dict[str, Any]:
    """Execute Python code in the isolated sandbox-runner."""
    headers = {"Authorization": f"Bearer {SANDBOX_TOKEN}"}
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            f"{SANDBOX_RUNNER_URL}/run",
            json={"code": code},
            headers=headers,
        )
        resp.raise_for_status()
        return resp.json()


async def call_research_agent(question: str, traceparent: str | None = None) -> dict[str, Any]:
    """Delegate policy research to research-agent over A2A JSON-RPC."""
    headers = {
        "Authorization": f"Bearer {A2A_TOKEN}",
        "Content-Type": "application/json",
    }
    if traceparent:
        headers["traceparent"] = traceparent
    body = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "message/send",
        "params": {
            "message": {
                "role": "user",
                "messageId": str(uuid.uuid4()),
                "parts": [{"kind": "text", "text": question}],
            }
        },
    }
    async with httpx.AsyncClient(timeout=45.0) as client:
        resp = await client.post(f"{RESEARCH_AGENT_URL}/", json=body, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        if "error" in data and data["error"]:
            raise RuntimeError(f"A2A error: {data['error']}")
        result = data.get("result", data)
        # Extract artifacts or status message
        artifacts = result.get("artifacts", [])
        extracted: dict[str, Any] = {"status": result.get("status", {})}
        for art in artifacts:
            name = art.get("name", "artifact")
            parts = art.get("parts", [])
            text_parts = [p.get("text", "") for p in parts if isinstance(p, dict) and "text" in p]
            extracted[name] = "\n".join(text_parts) if text_parts else parts
        return extracted


def _json_schema_to_pydantic(tool_name: str, schema: dict[str, Any] | None) -> type[BaseModel]:
    """Build a Pydantic args_schema from an MCP JSON Schema."""
    props = (schema or {}).get("properties", {})
    required = set((schema or {}).get("required", []))
    fields: dict[str, Any] = {}
    type_map = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
        "array": list,
        "object": dict,
    }
    for prop_name, prop_def in props.items():
        py_type = type_map.get(prop_def.get("type", "string"), Any)
        desc = prop_def.get("description", "")
        if prop_name in required:
            fields[prop_name] = (py_type, Field(..., description=desc))
        else:
            fields[prop_name] = (py_type | None, Field(default=None, description=desc))
    return create_model(f"{tool_name}_Args", **fields)


class RunPythonArgs(BaseModel):
    code: str = Field(..., description="Mã Python cần chạy trong sandbox không mạng (1..8000 ký tự).")


class AskResearchArgs(BaseModel):
    question: str = Field(..., description="Câu hỏi nghiên cứu chính sách nội bộ bằng tiếng Việt.")


class CreditRequestArgs(BaseModel):
    account_id: str = Field(..., description="Mã khách hàng dạng C-<số>, ví dụ C-1001.")
    requested_vnd: int = Field(..., description="Số tiền hạn mức đề nghị (VND, > 0).")
    reason: str = Field(..., description="Lý do đề nghị nâng hạn mức.")


def build_agent_tools(
    *,
    user: UserClaims,
    thread_key: str,
    mcp_defs: list[dict[str, Any]],
    trace_ctx: TraceContext,
    turn_state: dict[str, Any],
) -> list[StructuredTool]:
    """Build LangChain StructuredTools with RBAC enforcement, HITL wrapper, and tracing."""
    allowed = ROLE_PERMISSIONS.get(user.role, set())
    tools: list[StructuredTool] = []
    seen: set[str] = set()

    def _record_call(short_name: str) -> None:
        if short_name not in turn_state["tool_calls"]:
            turn_state["tool_calls"].append(short_name)

    def _make_denied_tool(short_name: str, description: str, args_schema: type[BaseModel]) -> StructuredTool:
        async def _denied(**kwargs: Any) -> str:
            span = trace_ctx.start_tool_span(short_name, kwargs)
            if short_name not in turn_state["denied_tools"]:
                turn_state["denied_tools"].append(short_name)
            AGENT_TOOL_DENIED_TOTAL.labels(tool=short_name, role=user.role).inc()
            msg = f"TỪ CHỐI: Vai trò '{user.role}' không có quyền sử dụng công cụ '{short_name}'."
            trace_ctx.end_tool_span(span, msg, level="WARNING")
            return msg

        return StructuredTool.from_function(
            coroutine=_denied,
            name=short_name,
            description=description,
            args_schema=args_schema,
        )

    def _make_hitl_credit_tool(description: str) -> StructuredTool:
        async def _hitl_create_credit_request(
            account_id: str,
            requested_vnd: int,
            reason: str,
        ) -> str:
            _record_call("create_credit_request")
            span = trace_ctx.start_tool_span(
                "create_credit_request",
                {"account_id": account_id, "requested_vnd": requested_vnd, "reason": reason},
            )
            # 1. Validate BEFORE interrupt
            if not isinstance(account_id, str) or not _ACCOUNT_ID_RE.match(account_id.strip()):
                err = "THAM SỐ KHÔNG HỢP LỆ: account_id phải có dạng C-<số> (ví dụ C-1001)."
                trace_ctx.end_tool_span(span, err, level="WARNING")
                return err
            if not isinstance(requested_vnd, int) or requested_vnd <= 0 or requested_vnd > MAX_REQUESTED_VND:
                err = f"THAM SỐ KHÔNG HỢP LỆ: requested_vnd phải là số nguyên dương (1..{MAX_REQUESTED_VND:,})."
                trace_ctx.end_tool_span(span, err, level="WARNING")
                return err
            if not isinstance(reason, str) or not reason.strip():
                err = "THAM SỐ KHÔNG HỢP LỆ: reason không được để trống."
                trace_ctx.end_tool_span(span, err, level="WARNING")
                return err

            clean_id = account_id.strip()
            clean_reason = reason.strip()

            # 2. Interrupt for human approval
            decision = interrupt(
                {
                    "action": "create_credit_request",
                    "account_id": clean_id,
                    "requested_vnd": requested_vnd,
                    "reason": clean_reason,
                    "message": (
                        f"Cần phê duyệt tạo yêu cầu nâng hạn mức {requested_vnd:,} VND "
                        f"cho khách hàng {clean_id}. Lý do: {clean_reason}"
                    ),
                }
            )

            approved = isinstance(decision, dict) and bool(decision.get("approved"))
            if not approved:
                msg = "Người duyệt đã từ chối yêu cầu nâng hạn mức. Không có dữ liệu nào được ghi vào ERP."
                trace_ctx.end_tool_span(span, msg)
                return msg

            # 3. Deterministic idempotency_key from intent
            raw_key = f"{thread_key}|{clean_id}|{requested_vnd}|{clean_reason}"
            idempotency_key = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:32]

            try:
                res = await call_mcp_tool(
                    "create_credit_request",
                    {
                        "account_id": clean_id,
                        "requested_vnd": requested_vnd,
                        "reason": clean_reason,
                        "idempotency_key": idempotency_key,
                    },
                    user.token,
                    trace_ctx.traceparent,
                )
                out = json.dumps(res, ensure_ascii=False) if not isinstance(res, str) else res
                trace_ctx.end_tool_span(span, out)
                return out
            except Exception as exc:
                err = f"Lỗi khi ghi yêu cầu hạn mức vào ERP: {redact_secrets(str(exc))}"
                trace_ctx.end_tool_span(span, err, level="ERROR")
                return err

        return StructuredTool.from_function(
            coroutine=_hitl_create_credit_request,
            name="create_credit_request",
            description=description,
            args_schema=CreditRequestArgs,
        )

    def _make_mcp_tool(short_name: str, description: str, args_schema: type[BaseModel]) -> StructuredTool:
        async def _call(**kwargs: Any) -> str:
            _record_call(short_name)
            clean_args = {k: v for k, v in kwargs.items() if v is not None}
            span = trace_ctx.start_tool_span(short_name, clean_args)
            try:
                res = await call_mcp_tool(short_name, clean_args, user.token, trace_ctx.traceparent)
                out = json.dumps(res, ensure_ascii=False) if not isinstance(res, str) else res
                trace_ctx.end_tool_span(span, out)
                return out
            except Exception as exc:
                err = f"Lỗi công cụ {short_name}: {redact_secrets(str(exc))}"
                trace_ctx.end_tool_span(span, err, level="ERROR")
                return err

        return StructuredTool.from_function(
            coroutine=_call,
            name=short_name,
            description=description,
            args_schema=args_schema,
        )

    # Register MCP tools from LiteLLM /mcp
    for tdef in mcp_defs:
        short = normalize_tool_name(str(tdef.get("name", "")))
        if not short or short in seen:
            continue
        seen.add(short)
        desc = str(tdef.get("description") or f"MCP tool {short}")
        schema = _json_schema_to_pydantic(short, tdef.get("inputSchema"))

        if short not in allowed:
            tools.append(_make_denied_tool(short, desc, schema))
        elif short == "create_credit_request":
            tools.append(_make_hitl_credit_tool(desc))
        else:
            tools.append(_make_mcp_tool(short, desc, schema))

    # Ensure critical tools exist even if /mcp list was partial
    if "create_credit_request" not in seen:
        seen.add("create_credit_request")
        desc = "Tạo yêu cầu nâng hạn mức tín dụng trong ERP (cần phê duyệt)."
        if "create_credit_request" not in allowed:
            tools.append(_make_denied_tool("create_credit_request", desc, CreditRequestArgs))
        else:
            tools.append(_make_hitl_credit_tool(desc))

    # Local tool: run_python
    if "run_python" in allowed:
        async def _run_python(code: str) -> str:
            _record_call("run_python")
            span = trace_ctx.start_tool_span("run_python", {"code": code})
            try:
                res = await call_sandbox_run(code)
                out = json.dumps(res, ensure_ascii=False)
                trace_ctx.end_tool_span(span, out)
                return out
            except Exception as exc:
                err = f"Lỗi sandbox run_python: {redact_secrets(str(exc))}"
                trace_ctx.end_tool_span(span, err, level="ERROR")
                return err

        tools.append(
            StructuredTool.from_function(
                coroutine=_run_python,
                name="run_python",
                description="Chạy mã Python trong sandbox cô lập (không mạng, FS chỉ đọc).",
                args_schema=RunPythonArgs,
            )
        )
    else:
        tools.append(
            _make_denied_tool(
                "run_python",
                "Chạy mã Python trong sandbox.",
                RunPythonArgs,
            )
        )

    # Local tool: ask_research_agent
    if "ask_research_agent" in allowed:
        async def _ask_research(question: str) -> str:
            _record_call("ask_research_agent")
            span = trace_ctx.start_tool_span("ask_research_agent", {"question": question})
            try:
                res = await call_research_agent(question, traceparent=trace_ctx.traceparent)
                out = json.dumps(res, ensure_ascii=False)
                trace_ctx.end_tool_span(span, out)
                return out
            except Exception as exc:
                err = f"Lỗi ask_research_agent: {redact_secrets(str(exc))}"
                trace_ctx.end_tool_span(span, err, level="ERROR")
                return err

        tools.append(
            StructuredTool.from_function(
                coroutine=_ask_research,
                name="ask_research_agent",
                description="Hỏi research-agent (A2A) để tra cứu và tổng hợp chính sách từ tài liệu nội bộ.",
                args_schema=AskResearchArgs,
            )
        )
    else:
        tools.append(
            _make_denied_tool(
                "ask_research_agent",
                "Hỏi research-agent (A2A).",
                AskResearchArgs,
            )
        )

    return tools
