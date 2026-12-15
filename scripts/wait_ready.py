#!/usr/bin/env python3
"""Wait for all Day28 services (core, data, agents, observability) to become ready."""

from __future__ import annotations

import sys
import time
import urllib.error
import urllib.request

HTTP_TARGETS: list[tuple[str, str]] = [
    ("airflow", "http://127.0.0.1:28102/health"),
    ("minio", "http://127.0.0.1:28103/minio/health/live"),
    ("grafana", "http://127.0.0.1:28105/api/health"),
    ("prometheus", "http://127.0.0.1:28106/-/ready"),
    ("qdrant", "http://127.0.0.1:28107/healthz"),
    ("litellm", "http://127.0.0.1:28108/health/liveliness"),
    ("langfuse-web", "http://127.0.0.1:28109/api/public/health"),
    ("research-agent", "http://127.0.0.1:28111/health"),
    ("mcp-data", "http://127.0.0.1:28112/health"),
    ("mcp-knowledge", "http://127.0.0.1:28113/health"),
    ("mcp-actions", "http://127.0.0.1:28114/health"),
    ("connect", "http://127.0.0.1:28115/connectors"),
    ("pipeline", "http://127.0.0.1:28116/health"),
    ("agent-api", "http://127.0.0.1:28101/health"),
]


def check_url(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            return 200 <= resp.status < 400
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        return False


def main() -> int:
    timeout_s = int(sys.argv[1]) if len(sys.argv) > 1 else 240
    deadline = time.monotonic() + timeout_s
    pending = dict(HTTP_TARGETS)

    while pending and time.monotonic() < deadline:
        for name, url in list(pending.items()):
            if check_url(url):
                print(f"[READY] {name} ({url})")
                del pending[name]
        if pending:
            time.sleep(3)

    if pending:
        print(f"[TIMEOUT] Services not ready: {', '.join(pending.keys())}", file=sys.stderr)
        return 1

    print("All HTTP services are ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
