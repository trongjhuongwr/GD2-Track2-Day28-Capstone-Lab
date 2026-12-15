"""Langfuse ingestion tracing + W3C traceparent propagation (bonus trace correlation)."""

from __future__ import annotations

import base64
import os
import secrets
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx


def new_trace_context() -> tuple[str, str, str]:
    """Return (trace_id_32hex, root_span_id_16hex, w3c_traceparent)."""
    trace_id = secrets.token_hex(16)
    span_id = secrets.token_hex(8)
    traceparent = f"00-{trace_id}-{span_id}-01"
    return trace_id, span_id, traceparent


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class LangfuseRecorder:
    """Lightweight Langfuse trace & span recorder using /api/public/ingestion."""

    def __init__(self, trace_id: str, session_id: str, user_id: str, input_text: str) -> None:
        self.trace_id = trace_id
        self.session_id = session_id
        self.user_id = user_id
        self.input_text = input_text
        self.start_time = _now_iso()
        self.events: list[dict[str, Any]] = [
            {
                "id": str(uuid.uuid4()),
                "type": "trace-create",
                "timestamp": self.start_time,
                "body": {
                    "id": self.trace_id,
                    "name": "agent-chat",
                    "sessionId": self.session_id,
                    "userId": self.user_id,
                    "timestamp": self.start_time,
                    "input": {"message": input_text},
                },
            }
        ]
        self.chat_span_id = str(uuid.uuid4())

    def add_span(
        self,
        name: str,
        start_time: str,
        end_time: str,
        input_data: Any = None,
        output_data: Any = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.events.append(
            {
                "id": str(uuid.uuid4()),
                "type": "span-create",
                "timestamp": end_time,
                "body": {
                    "id": str(uuid.uuid4()),
                    "traceId": self.trace_id,
                    "name": name,
                    "startTime": start_time,
                    "endTime": end_time,
                    "input": input_data,
                    "output": output_data,
                    "metadata": metadata or {},
                },
            }
        )

    def flush(self, output_data: Any) -> None:
        end_time = _now_iso()
        self.events.append(
            {
                "id": str(uuid.uuid4()),
                "type": "trace-create",
                "timestamp": end_time,
                "body": {
                    "id": self.trace_id,
                    "name": "agent-chat",
                    "sessionId": self.session_id,
                    "userId": self.user_id,
                    "output": output_data,
                },
            }
        )
        self.add_span(
            name="CHAT",
            start_time=self.start_time,
            end_time=end_time,
            input_data={"message": self.input_text},
            output_data=output_data,
        )

        host = os.environ.get("LANGFUSE_HOST", "").rstrip("/")
        pub = os.environ.get("LANGFUSE_PUBLIC_KEY", "")
        sec = os.environ.get("LANGFUSE_SECRET_KEY", "")
        if not (host and pub and sec):
            return

        creds = base64.b64encode(f"{pub}:{sec}".encode("utf-8")).decode("ascii")
        try:
            with httpx.Client(timeout=5.0) as client:
                client.post(
                    f"{host}/api/public/ingestion",
                    headers={
                        "Authorization": f"Basic {creds}",
                        "Content-Type": "application/json",
                    },
                    json={"batch": self.events},
                )
        except Exception:
            pass
