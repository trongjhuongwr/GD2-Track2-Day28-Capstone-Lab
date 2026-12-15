"""agent-api: FastAPI + LangGraph Postgres-checkpointed Agent with HITL and RBAC."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Literal

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.prebuilt import create_react_agent
from langgraph.types import Command, interrupt
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

from app.mcp_client import TOOL_TO_SERVER, call_mcp_tool, strip_tool_prefix
from app.prompts import SYSTEM_PROMPT
from app.tracing import LangfuseRecorder, new_trace_context
from shared.auth import (
    AuthError,
    TOOL_ROLES,
    check_tool_permission,
    issue_token,
    verify_token,
)

AGENT_CHATS_TOTAL = Counter(
    "day28_agent_chats_total",
    "Total chat invocations by outcome.",
    ["outcome"],
)
AGENT_CHAT_SECONDS = Histogram(
    "day28_agent_chat_seconds",
    "Chat request latency in seconds.",
    buckets=(0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 40.0, 60.0),
)
AGENT_TOOL_DENIED_TOTAL = Counter(
    "day28_agent_tool_denied_total",
    "Total tool invocations denied by RBAC.",
    ["tool", "role"],
)

ACCOUNT_ID_RE = re.compile(r"^C-\d+$")
MAX_REQUESTED_VND = 5_000_000_000

_POOL: ConnectionPool | None = None
_CHECKPOINTER: PostgresSaver | None = None


def _agent_pg_dsn() -> str:
    return (
        f"postgresql://{os.environ.get('PG_AGENT_USER', 'agent_state')}:"
        f"{os.environ.get('AGENT_DB_PASSWORD', '')}@"
        f"{os.environ.get('PG_HOST', 'postgres')}:{os.environ.get('PG_PORT', '5432')}/"
        f"{os.environ.get('PG_AGENT_DB', 'agent')}"
    )


def _get_checkpointer() -> PostgresSaver:
    global _POOL, _CHECKPOINTER
    if _CHECKPOINTER is None:
        _POOL = ConnectionPool(
            conninfo=_agent_pg_dsn(),
            max_size=10,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        _CHECKPOINTER = PostgresSaver(_POOL)
        _CHECKPOINTER.setup()
    return _CHECKPOINTER


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _get_checkpointer()
    yield
    if _POOL is not None:
        _POOL.close()


app = FastAPI(title="Vin Day-28 Agent API", version="1.0.0", lifespan=lifespan)


class LoginRequest(BaseModel):
    username: str
    password: str


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=8000)
    thread_id: str | None = None


class ResumeRequest(BaseModel):
    thread_id: str = Field(min_length=1)
    approve: bool


class DirectToolRequest(BaseModel):
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)


def require_user(authorization: str | None = Header(default=None)) -> tuple[dict[str, Any], str]:
    secret = os.environ.get("JWT_SECRET", "")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    raw_token = authorization.removeprefix("Bearer ").strip()
    try:
        claims = verify_token(raw_token, secret)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return claims, raw_token


def _sandbox_call(code: str) -> dict[str, Any]:
    url = os.environ.get("SANDBOX_URL", "http://sandbox-runner:8000").rstrip("/")
    token = os.environ.get("SANDBOX_TOKEN", "")
    with httpx.Client(timeout=20.0) as client:
        resp = client.post(
            f"{url}/run",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"code": code},
        )
        resp.raise_for_status()
        return resp.json()


def _a2a_research_call(question: str, traceparent: str | None = None) -> dict[str, Any]:
    url = os.environ.get("RESEARCH_AGENT_URL", "http://research-agent:8000").rstrip("/")
    token = os.environ.get("A2A_TOKEN", "")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if traceparent:
        headers["traceparent"] = traceparent
    payload = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "message/send",
        "params": {
            "id": str(uuid.uuid4()),
            "message": {"role": "user", "parts": [{"type": "text", "text": question}]},
        },
    }
    with httpx.Client(timeout=45.0) as client:
        resp = client.post(f"{url}/", headers=headers, json=payload)
        resp.raise_for_status()
        res = resp.json().get("result", {})
        artifacts = res.get("artifacts", [])
        answer = ""
        sources: list[str] = []
        for art in artifacts:
            if art.get("name") == "answer" and art.get("parts"):
                answer = art["parts"][0].get("text", "")
            elif art.get("name") == "sources" and art.get("parts"):
                raw_src = art["parts"][0].get("text", "[]")
                try:
                    sources = json.loads(raw_src)
                except Exception:
                    sources = []
        return {"status": res.get("status", {}), "answer": answer, "sources": sources}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _build_agent_tools(
    *,
    claims: dict[str, Any],
    jwt_token: str,
    thread_key: str,
    traceparent: str,
    recorder: LangfuseRecorder,
    denied_tracker: list[str],
) -> list[StructuredTool]:
    role = str(claims["role"])

    def make_denied_tool(tool_name: str, description: str, schema_cls: type[BaseModel]) -> StructuredTool:
        def _denied(**_kwargs: Any) -> str:
            AGENT_TOOL_DENIED_TOTAL.labels(tool=tool_name, role=role).inc()
            denied_tracker.append(tool_name)
            ts = _now_iso()
            recorder.add_span(f"tool:{tool_name}", ts, ts, metadata={"denied": True, "role": role})
            return f"TỪ CHỐI: Vai trò '{role}' không được phép sử dụng công cụ '{tool_name}'."

        return StructuredTool.from_function(
            func=_denied,
            name=tool_name,
            description=description,
            args_schema=schema_cls,
        )

    def wrap_exec(tool_name: str, fn):
        def _wrapped(**kwargs: Any) -> str:
            t0 = _now_iso()
            try:
                out = fn(**kwargs)
                recorder.add_span(f"tool:{tool_name}", t0, _now_iso(), input_data=kwargs, output_data=out)
                return json.dumps(out, ensure_ascii=False, default=str) if not isinstance(out, str) else out
            except PermissionError as exc:
                AGENT_TOOL_DENIED_TOTAL.labels(tool=tool_name, role=role).inc()
                denied_tracker.append(tool_name)
                recorder.add_span(f"tool:{tool_name}", t0, _now_iso(), input_data=kwargs, metadata={"denied": True})
                return f"TỪ CHỐI: {exc}"
            except Exception as exc:
                recorder.add_span(f"tool:{tool_name}", t0, _now_iso(), input_data=kwargs, metadata={"error": str(exc)})
                return f"LỖI CÔNG CỤ ({tool_name}): {exc}"

        return _wrapped

    class DescribeArgs(BaseModel):
        name: str | None = Field(default=None, description="Tên dataset tùy chọn.")

    class ReadCrmArgs(BaseModel):
        account_id: str | None = Field(default=None, description="Mã khách hàng dạng C-xxxx.")
        region: str | None = Field(default=None, description="Tên vùng.")
        segment: Literal["sme", "mid", "enterprise"] | None = Field(default=None)
        limit: int = Field(default=20, ge=1, le=200)

    class ReadErpArgs(BaseModel):
        account_id: str | None = Field(default=None, description="Mã khách hàng dạng C-xxxx.")
        kind: Literal["orders", "credit_requests"] = Field(default="orders")
        status: str | None = Field(default=None)
        limit: int = Field(default=20, ge=1, le=200)

    class QueryGoldArgs(BaseModel):
        view: Literal["account_facts", "region_summary"] = Field(default="account_facts")
        account_id: str | None = Field(default=None, description="Mã khách hàng dạng C-xxxx.")

    class LineageArgs(BaseModel):
        limit: int = Field(default=10, ge=1, le=100)

    class SearchDocsArgs(BaseModel):
        query: str = Field(description="Câu hỏi hoặc từ khóa tiếng Việt.")
        top_k: int = Field(default=5, ge=1, le=20)
        category: Literal["credit", "order", "data", "ops", "privacy", "agent", "vendor"] | None = None

    class GetDocArgs(BaseModel):
        doc_id: str = Field(description="Mã tài liệu dạng DOC-<NHÓM>-<NN>.")

    class CreateCreditArgs(BaseModel):
        account_id: str = Field(description="Mã khách hàng dạng C-xxxx.")
        requested_vnd: int = Field(description="Số tiền hạn mức mới (VND, > 0).")
        reason: str = Field(description="Lý do nâng hạn mức.")

    class RunPythonArgs(BaseModel):
        code: str = Field(description="Mã Python cần chạy trong sandbox cách ly không mạng.")

    class ResearchArgs(BaseModel):
        question: str = Field(description="Câu hỏi nghiên cứu chính sách nội bộ.")

    specs: list[tuple[str, str, type[BaseModel], Any]] = [
        (
            "describe_dataset",
            "Mô tả schema các bảng CRM, ERP và Gold.",
            DescribeArgs,
            lambda **kw: call_mcp_tool("describe_dataset", kw, jwt_token, traceparent),
        ),
        (
            "read_crm",
            "Đọc thông tin khách hàng CRM (tên, vùng, phân khúc, hạn mức).",
            ReadCrmArgs,
            lambda **kw: call_mcp_tool("read_crm", {k: v for k, v in kw.items() if v is not None}, jwt_token, traceparent),
        ),
        (
            "read_erp",
            "Đọc đơn hàng hoặc yêu cầu hạn mức ERP (chỉ analyst/admin).",
            ReadErpArgs,
            lambda **kw: call_mcp_tool("read_erp", {k: v for k, v in kw.items() if v is not None}, jwt_token, traceparent),
        ),
        (
            "query_gold",
            "Truy vấn bảng Gold account_facts hoặc region_summary kèm gold_version.",
            QueryGoldArgs,
            lambda **kw: call_mcp_tool("query_gold", {k: v for k, v in kw.items() if v is not None}, jwt_token, traceparent),
        ),
        (
            "get_lineage",
            "Lấy sự kiện OpenLineage và phiên bản gold_version hiện hành.",
            LineageArgs,
            lambda **kw: call_mcp_tool("get_lineage", kw, jwt_token, traceparent),
        ),
        (
            "search_documents",
            "Tìm kiếm ngữ nghĩa tài liệu chính sách nội bộ trên Qdrant.",
            SearchDocsArgs,
            lambda **kw: call_mcp_tool("search_documents", {k: v for k, v in kw.items() if v is not None}, jwt_token, traceparent),
        ),
        (
            "get_document",
            "Đọc toàn văn tài liệu chính sách theo mã DOC-...",
            GetDocArgs,
            lambda **kw: call_mcp_tool("get_document", kw, jwt_token, traceparent),
        ),
        (
            "run_python",
            "Chạy mã Python tính toán trong sandbox cô lập (không mạng, FS chỉ đọc).",
            RunPythonArgs,
            lambda **kw: _sandbox_call(kw["code"]),
        ),
        (
            "ask_research_agent",
            "Ủy quyền cho Research Agent (A2A) tra cứu và tổng hợp chính sách (chỉ analyst/admin).",
            ResearchArgs,
            lambda **kw: _a2a_research_call(kw["question"], traceparent=traceparent),
        ),
    ]

    built: list[StructuredTool] = []
    for name, desc, schema_cls, fn in specs:
        if check_tool_permission(name, role):
            built.append(
                StructuredTool.from_function(
                    func=wrap_exec(name, fn),
                    name=name,
                    description=desc,
                    args_schema=schema_cls,
                )
            )
        else:
            built.append(make_denied_tool(name, desc, schema_cls))

    # HITL-wrapped create_credit_request
    if check_tool_permission("create_credit_request", role):
        def _hitl_credit_request(account_id: str, requested_vnd: int, reason: str) -> str:
            acc = account_id.strip()
            rsn = reason.strip()
            if not ACCOUNT_ID_RE.match(acc) or requested_vnd <= 0 or requested_vnd > MAX_REQUESTED_VND or not rsn:
                return (
                    "THAM SỐ KHÔNG HỢP LỆ: Cần mã khách dạng C-<số>, "
                    "0 < requested_vnd <= 5.000.000.000 và lý do không rỗng."
                )

            decision = interrupt(
                {
                    "action": "create_credit_request",
                    "account_id": acc,
                    "requested_vnd": int(requested_vnd),
                    "reason": rsn,
                    "message": (
                        f"Yêu cầu phê duyệt nâng hạn mức {int(requested_vnd):,} VND "
                        f"cho khách hàng {acc}. Lý do: {rsn}"
                    ),
                }
            )
            if not isinstance(decision, dict) or not decision.get("approved"):
                return "Người duyệt đã từ chối yêu cầu nâng hạn mức; không có bản ghi nào được tạo trong ERP."

            idem_seed = f"{thread_key}|{acc}|{int(requested_vnd)}|{rsn}"
            idem_key = f"hitl-{hashlib.sha256(idem_seed.encode('utf-8')).hexdigest()[:24]}"
            t0 = _now_iso()
            out = call_mcp_tool(
                "create_credit_request",
                {
                    "account_id": acc,
                    "requested_vnd": int(requested_vnd),
                    "reason": rsn,
                    "idempotency_key": idem_key,
                },
                jwt_token,
                traceparent,
            )
            recorder.add_span(
                "tool:create_credit_request",
                t0,
                _now_iso(),
                input_data={"account_id": acc, "requested_vnd": int(requested_vnd), "idempotency_key": idem_key},
                output_data=out,
            )
            return json.dumps(out, ensure_ascii=False, default=str)

        built.append(
            StructuredTool.from_function(
                func=_hitl_credit_request,
                name="create_credit_request",
                description=(
                    "Tạo yêu cầu nâng hạn mức tín dụng trong ERP (cần người duyệt xác nhận HITL). "
                    "Chỉ gọi khi user nêu rõ mã C-xxxx, số tiền và lý do."
                ),
                args_schema=CreateCreditArgs,
            )
        )
    else:
        built.append(
            make_denied_tool(
                "create_credit_request",
                "Tạo yêu cầu nâng hạn mức tín dụng (chỉ analyst/admin).",
                CreateCreditArgs,
            )
        )

    return built


def _build_graph(tools: list[StructuredTool], traceparent: str):
    litellm_url = os.environ.get("LITELLM_URL", "http://litellm:4000").rstrip("/")
    litellm_key = os.environ.get("LITELLM_AGENT_KEY", "") or os.environ.get("LITELLM_MASTER_KEY", "")
    model = ChatOpenAI(
        model="llm",
        api_key=litellm_key,
        base_url=f"{litellm_url}/v1",
        temperature=0,
        max_tokens=2048,
        default_headers={"traceparent": traceparent},
    )
    return create_react_agent(
        model,
        tools=tools,
        checkpointer=_get_checkpointer(),
        prompt=SYSTEM_PROMPT,
    )


def _extract_turn_summary(messages: list[BaseMessage]) -> tuple[list[str], str]:
    tool_calls: list[str] = []
    last_answer = ""
    for msg in messages:
        if isinstance(msg, AIMessage):
            for tc in getattr(msg, "tool_calls", []) or []:
                name = strip_tool_prefix(str(tc.get("name", "")))
                if name and name not in tool_calls:
                    tool_calls.append(name)
            if isinstance(msg.content, str) and msg.content.strip():
                last_answer = msg.content.strip()
        elif isinstance(msg, ToolMessage):
            name = strip_tool_prefix(str(getattr(msg, "name", "") or ""))
            if name and name not in tool_calls:
                tool_calls.append(name)
    return tool_calls, last_answer


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/metrics")
def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/auth/login")
def login(req: LoginRequest) -> dict[str, str]:
    users = {
        "analyst": (os.environ.get("ANALYST_PASSWORD", ""), "analyst"),
        "viewer": (os.environ.get("VIEWER_PASSWORD", ""), "viewer"),
    }
    entry = users.get(req.username)
    if entry is None or not entry[0] or not hmac.compare_digest(req.password, entry[0]):
        raise HTTPException(status_code=401, detail="Invalid credentials")

    role = entry[1]
    token = issue_token(req.username, role=role, secret=os.environ.get("JWT_SECRET", ""), ttl_seconds=7200)
    return {"access_token": token, "token_type": "bearer", "role": role}


@app.post("/chat")
def chat(
    req: ChatRequest,
    auth: tuple[dict[str, Any], str] = Depends(require_user),
) -> dict[str, Any]:
    started = time.monotonic()
    claims, jwt_token = auth
    sub = str(claims["sub"])
    thread_id = req.thread_id or str(uuid.uuid4())
    thread_key = f"{sub}:{thread_id}"
    config = {"configurable": {"thread_id": thread_key}}

    trace_id, _, traceparent = new_trace_context()
    recorder = LangfuseRecorder(trace_id, session_id=thread_key, user_id=sub, input_text=req.message)
    denied_tracker: list[str] = []

    try:
        tools = _build_agent_tools(
            claims=claims,
            jwt_token=jwt_token,
            thread_key=thread_key,
            traceparent=traceparent,
            recorder=recorder,
            denied_tracker=denied_tracker,
        )
        graph = _build_graph(tools, traceparent)
        prev_state = graph.get_state(config)
        prev_len = len(prev_state.values.get("messages", [])) if prev_state and prev_state.values else 0

        graph.invoke({"messages": [("user", req.message)]}, config=config)
        state = graph.get_state(config)
        all_msgs: list[BaseMessage] = state.values.get("messages", []) if state and state.values else []
        new_msgs = all_msgs[prev_len:]
        tool_calls, answer = _extract_turn_summary(new_msgs)

        interrupts = [
            intr.value
            for task in (state.tasks or ())
            for intr in getattr(task, "interrupts", ())
        ]
        if interrupts:
            intr_payload = interrupts[0]
            resp_body = {
                "thread_id": thread_id,
                "status": "approval_required",
                "answer": intr_payload.get("message", "Cần người có quyền phê duyệt."),
                "tool_calls": tool_calls,
                "denied_tools": sorted(set(denied_tracker)),
                "interrupt": intr_payload,
            }
            recorder.flush(resp_body)
            AGENT_CHATS_TOTAL.labels(outcome="approval_required").inc()
            return resp_body

        if not answer:
            graph.invoke(
                {"messages": [("user", "Hãy tổng hợp câu trả lời tiếng Việt đầy đủ từ kết quả công cụ ở trên.")]},
                config=config,
            )
            state = graph.get_state(config)
            new_msgs = state.values.get("messages", [])[prev_len:]
            tool_calls, answer = _extract_turn_summary(new_msgs)

        resp_body = {
            "thread_id": thread_id,
            "status": "done",
            "answer": answer,
            "tool_calls": tool_calls,
            "denied_tools": sorted(set(denied_tracker)),
        }
        recorder.flush(resp_body)
        AGENT_CHATS_TOTAL.labels(outcome="ok").inc()
        return resp_body
    except Exception as exc:
        AGENT_CHATS_TOTAL.labels(outcome="error").inc()
        recorder.flush({"error": str(exc)})
        raise HTTPException(status_code=500, detail=f"Agent execution failed: {exc}") from exc
    finally:
        AGENT_CHAT_SECONDS.observe(time.monotonic() - started)


@app.post("/chat/resume")
def chat_resume(
    req: ResumeRequest,
    auth: tuple[dict[str, Any], str] = Depends(require_user),
) -> dict[str, Any]:
    started = time.monotonic()
    claims, jwt_token = auth
    role = str(claims["role"])
    if role not in ("analyst", "admin"):
        AGENT_TOOL_DENIED_TOTAL.labels(tool="chat_resume", role=role).inc()
        raise HTTPException(status_code=403, detail="Only analyst or admin can approve/reject requests")

    sub = str(claims["sub"])
    thread_key = f"{sub}:{req.thread_id}"
    config = {"configurable": {"thread_id": thread_key}}
    trace_id, _, traceparent = new_trace_context()
    recorder = LangfuseRecorder(
        trace_id,
        session_id=thread_key,
        user_id=sub,
        input_text=f"resume approve={req.approve}",
    )
    denied_tracker: list[str] = []

    try:
        tools = _build_agent_tools(
            claims=claims,
            jwt_token=jwt_token,
            thread_key=thread_key,
            traceparent=traceparent,
            recorder=recorder,
            denied_tracker=denied_tracker,
        )
        graph = _build_graph(tools, traceparent)
        prev_state = graph.get_state(config)
        if not prev_state or not prev_state.values or not prev_state.values.get("messages"):
            raise HTTPException(status_code=404, detail="Thread not found")
        prev_len = len(prev_state.values.get("messages", []))

        graph.invoke(Command(resume={"approved": req.approve, "by": sub}), config=config)
        state = graph.get_state(config)
        new_msgs = state.values.get("messages", [])[prev_len:]
        tool_calls, answer = _extract_turn_summary(new_msgs)

        resp_body = {
            "thread_id": req.thread_id,
            "status": "done",
            "answer": answer,
            "tool_calls": tool_calls,
            "denied_tools": sorted(set(denied_tracker)),
        }
        recorder.flush(resp_body)
        AGENT_CHATS_TOTAL.labels(outcome="ok").inc()
        return resp_body
    except HTTPException:
        raise
    except Exception as exc:
        AGENT_CHATS_TOTAL.labels(outcome="error").inc()
        raise HTTPException(status_code=500, detail=f"Resume failed: {exc}") from exc
    finally:
        AGENT_CHAT_SECONDS.observe(time.monotonic() - started)


@app.get("/threads/{thread_id}")
def get_thread(
    thread_id: str,
    auth: tuple[dict[str, Any], str] = Depends(require_user),
) -> dict[str, Any]:
    claims, _ = auth
    thread_key = f"{claims['sub']}:{thread_id}"
    config = {"configurable": {"thread_id": thread_key}}
    checkpointer = _get_checkpointer()
    tuple_state = checkpointer.get_tuple(config)
    if tuple_state is None:
        raise HTTPException(status_code=404, detail="Thread not found")

    channel_values = tuple_state.checkpoint.get("channel_values", {})
    messages = channel_values.get("messages", [])
    last_preview = []
    for m in messages[-6:]:
        role_type = getattr(m, "type", type(m).__name__)
        content = getattr(m, "content", "")
        last_preview.append({"type": role_type, "content": str(content)[:400]})

    return {
        "thread_id": thread_id,
        "messages": len(messages),
        "checkpoint_id": tuple_state.checkpoint.get("id"),
        "last": last_preview,
    }


@app.post("/tools/call")
def direct_tool_call(
    req: DirectToolRequest,
    auth: tuple[dict[str, Any], str] = Depends(require_user),
) -> dict[str, Any]:
    claims, jwt_token = auth
    role = str(claims["role"])
    tool_name = strip_tool_prefix(req.tool)
    if tool_name not in TOOL_ROLES:
        raise HTTPException(status_code=404, detail=f"Unknown tool: {req.tool}")

    if not check_tool_permission(tool_name, role):
        AGENT_TOOL_DENIED_TOTAL.labels(tool=tool_name, role=role).inc()
        raise HTTPException(status_code=403, detail=f"Role '{role}' denied tool '{tool_name}'")

    _, _, traceparent = new_trace_context()
    if tool_name in TOOL_TO_SERVER:
        try:
            res = call_mcp_tool(tool_name, req.args, jwt_token, traceparent)
        except PermissionError as exc:
            AGENT_TOOL_DENIED_TOTAL.labels(tool=tool_name, role=role).inc()
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"tool": tool_name, "result": res}

    if tool_name == "run_python":
        code = str(req.args.get("code", ""))
        if not code:
            raise HTTPException(status_code=400, detail="code is required")
        return {"tool": tool_name, "result": _sandbox_call(code)}

    if tool_name == "ask_research_agent":
        question = str(req.args.get("question", ""))
        if not question:
            raise HTTPException(status_code=400, detail="question is required")
        return {"tool": tool_name, "result": _a2a_research_call(question, traceparent)}

    raise HTTPException(status_code=404, detail=f"Unknown tool: {req.tool}")


@app.get("/sandbox/probe")
def sandbox_probe(_auth: tuple[dict[str, Any], str] = Depends(require_user)) -> dict[str, str]:
    url = os.environ.get("SANDBOX_URL", "http://sandbox-runner:8000").rstrip("/")
    token = os.environ.get("SANDBOX_TOKEN", "")
    with httpx.Client(timeout=10.0) as client:
        resp = client.get(f"{url}/probe", headers={"Authorization": f"Bearer {token}"})
        resp.raise_for_status()
        return resp.json()
