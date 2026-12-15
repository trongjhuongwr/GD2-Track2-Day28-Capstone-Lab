"""Prometheus metrics for agent-api."""

from __future__ import annotations

from prometheus_client import Counter, Histogram

AGENT_CHATS_TOTAL = Counter(
    "day28_agent_chats_total",
    "Total chat requests processed by outcome",
    ["outcome"],
)

AGENT_CHAT_SECONDS = Histogram(
    "day28_agent_chat_seconds",
    "Latency of chat turns in seconds",
    buckets=(0.5, 1.0, 2.0, 5.0, 10.0, 15.0, 20.0, 30.0, 60.0, 120.0),
)

AGENT_TOOL_DENIED_TOTAL = Counter(
    "day28_agent_tool_denied_total",
    "Total denied tool invocations by tool and role",
    ["tool", "role"],
)
