"""Langfuse tracing and W3C traceparent propagation."""

from __future__ import annotations

import logging
import secrets
from typing import Any

from config import (
    LANGFUSE_HOST,
    LANGFUSE_PUBLIC_KEY,
    LANGFUSE_SECRET_KEY,
    redact_secrets,
)

logger = logging.getLogger("agent-api.tracing")

try:
    from langfuse import Langfuse
except ImportError:  # pragma: no cover
    Langfuse = None  # type: ignore[assignment]


def _build_langfuse_client() -> Any | None:
    if Langfuse is None or not LANGFUSE_PUBLIC_KEY or not LANGFUSE_SECRET_KEY:
        return None
    try:
        return Langfuse(
            public_key=LANGFUSE_PUBLIC_KEY,
            secret_key=LANGFUSE_SECRET_KEY,
            host=LANGFUSE_HOST,
        )
    except Exception as exc:
        logger.warning("Failed to initialize Langfuse client: %s", exc)
        return None


_langfuse_client = _build_langfuse_client()


def new_traceparent() -> tuple[str, str]:
    """Generate a W3C traceparent header and return (trace_id, traceparent)."""
    trace_id = secrets.token_hex(16)
    span_id = secrets.token_hex(8)
    return trace_id, f"00-{trace_id}-{span_id}-01"


class TraceContext:
    """Per-turn Langfuse trace wrapper for agent-chat with CHAT and TOOL spans."""

    def __init__(
        self,
        *,
        session_id: str,
        user_id: str,
        role: str,
        trace_id: str,
        traceparent: str,
        user_input: str,
    ) -> None:
        self.trace_id = trace_id
        self.traceparent = traceparent
        self._trace = None
        self._chat_span = None

        if _langfuse_client is not None:
            try:
                self._trace = _langfuse_client.trace(
                    id=trace_id,
                    name="agent-chat",
                    session_id=session_id,
                    user_id=user_id,
                    input=redact_secrets(user_input),
                    metadata={"role": role, "traceparent": traceparent},
                )
                self._chat_span = self._trace.span(
                    name="CHAT",
                    input=redact_secrets(user_input),
                )
            except Exception as exc:
                logger.warning("Langfuse trace start failed: %s", exc)

    def start_tool_span(self, tool_name: str, args: Any) -> Any | None:
        if self._trace is None:
            return None
        try:
            return self._trace.span(
                name="TOOL",
                input={"tool": tool_name, "args": redact_secrets(str(args))},
                metadata={"tool": tool_name},
            )
        except Exception:
            return None

    def end_tool_span(self, span: Any | None, output: Any, level: str = "DEFAULT") -> None:
        if span is None:
            return
        try:
            span.end(output=redact_secrets(str(output))[:4000], level=level)
        except Exception:
            pass

    def finish(self, output: Any, status: str, tool_calls: list[str], denied_tools: list[str]) -> None:
        safe_out = redact_secrets(str(output))[:4000]
        if self._chat_span is not None:
            try:
                self._chat_span.end(
                    output=safe_out,
                    metadata={
                        "status": status,
                        "tool_calls": tool_calls,
                        "denied_tools": denied_tools,
                    },
                )
            except Exception:
                pass
        if self._trace is not None:
            try:
                self._trace.update(
                    output=safe_out,
                    metadata={
                        "status": status,
                        "tool_calls": tool_calls,
                        "denied_tools": denied_tools,
                    },
                )
            except Exception:
                pass
        if _langfuse_client is not None:
            try:
                _langfuse_client.flush()
            except Exception:
                pass
