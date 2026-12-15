"""FastAPI Agent API with LangGraph Postgres checkpointer, HITL, RBAC, Langfuse, and Prometheus."""

from __future__ import annotations

import logging
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Response
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.prebuilt import create_react_agent
from langgraph.types import Command
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

from auth import UserClaims, authenticate_user, get_current_user
from config import (
    AGENT_DB_HOST,
    AGENT_DB_NAME,
    AGENT_DB_PASSWORD,
    AGENT_DB_PORT,
    AGENT_DB_USER,
    ALL_KNOWN_TOOLS,
    LITELLM_API_KEY,
    LITELLM_BASE_URL,
    LLM_MAX_TOKENS,
    LLM_MODEL_ALIAS,
    ROLE_PERMISSIONS,
    SANDBOX_RUNNER_URL,
    SANDBOX_TOKEN,
    redact_secrets,
)
from metrics import AGENT_CHAT_SECONDS, AGENT_CHATS_TOTAL, AGENT_TOOL_DENIED_TOTAL
from prompt import SYSTEM_PROMPT
from tools import (
    build_agent_tools,
    call_mcp_tool,
    call_research_agent,
    call_sandbox_run,
    fetch_mcp_tool_defs,
    normalize_tool_name,
)
from tracing import TraceContext, new_traceparent

logging.basicConfig(
    level="INFO",
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("agent-api")


class _SecretFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)
        return True


logging.getLogger().addFilter(_SecretFilter())

_pool: AsyncConnectionPool | None = None
_checkpointer: AsyncPostgresSaver | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _pool, _checkpointer
    dsn = (
        f"postgresql://{AGENT_DB_USER}:{AGENT_DB_PASSWORD}"
        f"@{AGENT_DB_HOST}:{AGENT_DB_PORT}/{AGENT_DB_NAME}"
    )
    _pool = AsyncConnectionPool(conninfo=dsn, max_size=10, kwargs={"autocommit": True}, open=False)
    await _pool.open()
    _checkpointer = AsyncPostgresSaver(_pool)
    await _checkpointer.setup()
    logger.info("Agent API initialized with Postgres checkpointer on db=%s", AGENT_DB_NAME)
    try:
        yield
    finally:
        if _pool is not None:
            await _pool.close()


app = FastAPI(title="Day28 Agent API", version="1.0.0", lifespan=lifespan)


class LoginRequest(BaseModel):
    username: str
    password: str


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: str


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=16000)
    thread_id: str | None = None


class ResumeRequest(BaseModel):
    thread_id: str = Field(..., min_length=1)
    approve: bool


class ToolCallRequest(BaseModel):
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)


class ChatResponse(BaseModel):
    thread_id: str
    status: str
    answer: str
    tool_calls: list[str]
    denied_tools: list[str]
    interrupt: dict[str, Any] | None = None


def _build_llm(traceparent: str) -> ChatOpenAI:
    return ChatOpenAI(
        model=LLM_MODEL_ALIAS,
        base_url=f"{LITELLM_BASE_URL}/v1",
        api_key=LITELLM_API_KEY or "dummy",
        max_tokens=LLM_MAX_TOKENS,
        temperature=0.0,
        default_headers={"traceparent": traceparent},
    )


def _extract_last_ai_text(messages: list[BaseMessage]) -> str:
    for msg in reversed(messages):
        if isinstance(msg, AIMessage):
            content = msg.content
            if isinstance(content, str) and content.strip():
                return content.strip()
            if isinstance(content, list):
                parts = [
                    p.get("text", "")
                    for p in content
                    if isinstance(p, dict) and p.get("type") == "text"
                ]
                joined = "\n".join(parts).strip()
                if joined:
                    return joined
    return ""


def _extract_interrupt_payload(result: dict[str, Any], state_tasks: Any) -> dict[str, Any] | None:
    raw_interrupts = result.get("__interrupt__")
    if raw_interrupts:
        first = raw_interrupts[0]
        val = getattr(first, "value", first)
        if isinstance(val, dict):
            return val
    if state_tasks:
        for task in state_tasks:
            for intr in getattr(task, "interrupts", ()) or ():
                val = getattr(intr, "value", intr)
                if isinstance(val, dict):
                    return val
    return None


def _collect_tool_names_from_messages(messages: list[BaseMessage], start_idx: int) -> list[str]:
    names: list[str] = []
    for msg in messages[start_idx:]:
        if isinstance(msg, AIMessage) and getattr(msg, "tool_calls", None):
            for tc in msg.tool_calls:
                short = normalize_tool_name(str(tc.get("name", "")))
                if short and short not in names:
                    names.append(short)
        elif isinstance(msg, ToolMessage) and getattr(msg, "name", None):
            short = normalize_tool_name(str(msg.name))
            if short and short not in names:
                names.append(short)
    return names


async def _run_agent_turn(
    *,
    user: UserClaims,
    thread_id: str,
    input_payload: Any,
    user_input_for_trace: str,
) -> ChatResponse:
    if _checkpointer is None:
        raise HTTPException(status_code=503, detail="Checkpointer not ready")

    start = time.monotonic()
    thread_key = f"{user.sub}:{thread_id}"
    trace_id, traceparent = new_traceparent()
    trace_ctx = TraceContext(
        session_id=thread_key,
        user_id=user.sub,
        role=user.role,
        trace_id=trace_id,
        traceparent=traceparent,
        user_input=user_input_for_trace,
    )
    turn_state: dict[str, Any] = {"tool_calls": [], "denied_tools": []}

    try:
        mcp_defs = await fetch_mcp_tool_defs(user, traceparent)
        tools = build_agent_tools(
            user=user,
            thread_key=thread_key,
            mcp_defs=mcp_defs,
            trace_ctx=trace_ctx,
            turn_state=turn_state,
        )
        llm = _build_llm(traceparent)
        agent = create_react_agent(
            llm,
            tools,
            prompt=SYSTEM_PROMPT,
            checkpointer=_checkpointer,
        )
        config = {"configurable": {"thread_id": thread_key}}
        prev_state = await agent.aget_state(config)
        prev_len = len((prev_state.values or {}).get("messages", [])) if prev_state else 0

        result = await agent.ainvoke(input_payload, config=config)
        state = await agent.aget_state(config)
        messages: list[BaseMessage] = (result or {}).get("messages") or (state.values or {}).get("messages", [])

        # Merge tool calls recorded in turn_state and message history since prev_len
        for name in _collect_tool_names_from_messages(messages, prev_len):
            if name not in turn_state["denied_tools"] and name not in turn_state["tool_calls"]:
                turn_state["tool_calls"].append(name)

        interrupt_payload = _extract_interrupt_payload(result or {}, getattr(state, "tasks", None))
        if interrupt_payload is not None:
            answer = str(interrupt_payload.get("message", "Cần phê duyệt trước khi thực hiện."))
            AGENT_CHATS_TOTAL.labels(outcome="approval_required").inc()
            AGENT_CHAT_SECONDS.observe(time.monotonic() - start)
            trace_ctx.finish(answer, "approval_required", turn_state["tool_calls"], turn_state["denied_tools"])
            return ChatResponse(
                thread_id=thread_id,
                status="approval_required",
                answer=answer,
                tool_calls=turn_state["tool_calls"],
                denied_tools=turn_state["denied_tools"],
                interrupt=interrupt_payload,
            )

        answer = _extract_last_ai_text(messages)
        if not answer:
            # Retry once to synthesize answer if model exhausted reasoning tokens
            retry_res = await agent.ainvoke(
                {
                    "messages": [
                        (
                            "user",
                            "Hãy tổng hợp câu trả lời cuối cùng bằng tiếng Việt dựa trên dữ liệu công cụ vừa nhận được.",
                        )
                    ]
                },
                config=config,
            )
            retry_msgs = (retry_res or {}).get("messages", [])
            answer = _extract_last_ai_text(retry_msgs) or "Không thể tổng hợp câu trả lời từ mô hình."

        AGENT_CHATS_TOTAL.labels(outcome="ok").inc()
        AGENT_CHAT_SECONDS.observe(time.monotonic() - start)
        trace_ctx.finish(answer, "done", turn_state["tool_calls"], turn_state["denied_tools"])
        return ChatResponse(
            thread_id=thread_id,
            status="done",
            answer=redact_secrets(answer),
            tool_calls=turn_state["tool_calls"],
            denied_tools=turn_state["denied_tools"],
        )
    except HTTPException:
        AGENT_CHATS_TOTAL.labels(outcome="error").inc()
        raise
    except Exception as exc:
        AGENT_CHATS_TOTAL.labels(outcome="error").inc()
        logger.exception("Chat execution error: %s", redact_secrets(str(exc)))
        trace_ctx.finish(str(exc), "error", turn_state["tool_calls"], turn_state["denied_tools"])
        raise HTTPException(status_code=500, detail=f"Agent error: {redact_secrets(str(exc))}") from exc


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/metrics")
def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/auth/login", response_model=LoginResponse)
def login(req: LoginRequest) -> LoginResponse:
    token, role = authenticate_user(req.username, req.password)
    return LoginResponse(access_token=token, role=role)


@app.post("/chat", response_model=ChatResponse)
async def chat(req: ChatRequest, user: UserClaims = Depends(get_current_user)) -> ChatResponse:
    thread_id = req.thread_id or str(uuid.uuid4())
    return await _run_agent_turn(
        user=user,
        thread_id=thread_id,
        input_payload={"messages": [("user", req.message)]},
        user_input_for_trace=req.message,
    )


@app.post("/chat/resume", response_model=ChatResponse)
async def chat_resume(
    req: ResumeRequest,
    user: UserClaims = Depends(get_current_user),
) -> ChatResponse:
    if user.role not in ("analyst", "admin"):
        raise HTTPException(status_code=403, detail="Only analyst or admin can approve/reject")
    return await _run_agent_turn(
        user=user,
        thread_id=req.thread_id,
        input_payload=Command(resume={"approved": req.approve, "by": user.sub}),
        user_input_for_trace=f"resume approve={req.approve}",
    )


@app.get("/threads/{thread_id}")
async def get_thread(
    thread_id: str,
    user: UserClaims = Depends(get_current_user),
) -> dict[str, Any]:
    if _checkpointer is None:
        raise HTTPException(status_code=503, detail="Checkpointer not ready")
    thread_key = f"{user.sub}:{thread_id}"
    tup = await _checkpointer.aget_tuple({"configurable": {"thread_id": thread_key}})
    if tup is None:
        raise HTTPException(status_code=404, detail="Thread not found")

    channel_values = (tup.checkpoint or {}).get("channel_values") or {}
    msgs: list[BaseMessage] = channel_values.get("messages") or []
    last_items = []
    for m in msgs[-6:]:
        content = m.content if isinstance(m.content, str) else str(m.content)
        last_items.append(
            {
                "type": getattr(m, "type", m.__class__.__name__),
                "content": redact_secrets(content)[:500],
            }
        )

    checkpoint_id = (tup.config or {}).get("configurable", {}).get("checkpoint_id", "")
    return {
        "thread_id": thread_id,
        "messages": len(msgs),
        "checkpoint_id": checkpoint_id,
        "last": last_items,
    }


@app.post("/tools/call")
async def direct_tool_call(
    req: ToolCallRequest,
    user: UserClaims = Depends(get_current_user),
) -> dict[str, Any]:
    tool_name = normalize_tool_name(req.tool)
    if tool_name not in ALL_KNOWN_TOOLS:
        raise HTTPException(status_code=404, detail=f"Unknown tool: {req.tool}")

    allowed = ROLE_PERMISSIONS.get(user.role, set())
    if tool_name not in allowed:
        AGENT_TOOL_DENIED_TOTAL.labels(tool=tool_name, role=user.role).inc()
        raise HTTPException(
            status_code=403,
            detail=f"Role '{user.role}' is not allowed to call '{tool_name}'",
        )

    if tool_name == "create_credit_request":
        raise HTTPException(
            status_code=403,
            detail="Credit requests require approval via /chat and /chat/resume",
        )

    _, traceparent = new_traceparent()
    if tool_name == "run_python":
        code = str(req.args.get("code", ""))
        result = await call_sandbox_run(code)
    elif tool_name == "ask_research_agent":
        question = str(req.args.get("question", ""))
        result = await call_research_agent(question, traceparent=traceparent)
    else:
        result = await call_mcp_tool(tool_name, req.args, user.token, traceparent)

    return {"tool": tool_name, "result": result}


@app.get("/sandbox/probe")
async def sandbox_probe(user: UserClaims = Depends(get_current_user)) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {SANDBOX_TOKEN}"}
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(f"{SANDBOX_RUNNER_URL}/probe", headers=headers)
        resp.raise_for_status()
        return resp.json()
