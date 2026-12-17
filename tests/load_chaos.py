#!/usr/bin/env python3
"""Bonus Load & Chaos test script measuring p50/p95 latency and Prometheus alert transitions."""

from __future__ import annotations

import json
import statistics
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

AGENT_URL = "http://127.0.0.1:28101"
PROM_URL = "http://127.0.0.1:28106"


def load_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip()
    return env


def login(username: str, password: str) -> str:
    req = urllib.request.Request(
        f"{AGENT_URL}/auth/login",
        data=json.dumps({"username": username, "password": password}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))["access_token"]


def single_tool_probe(token: str) -> tuple[bool, float]:
    t0 = time.monotonic()
    req = urllib.request.Request(
        f"{AGENT_URL}/tools/call",
        data=json.dumps({"tool": "read_crm", "args": {"limit": 5}}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            ok = resp.status == 200
    except Exception:
        ok = False
    return ok, (time.monotonic() - t0) * 1000.0


def prom_alerts() -> list[dict]:
    with urllib.request.urlopen(f"{PROM_URL}/api/v1/alerts", timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8")).get("data", {}).get("alerts", [])


def main() -> None:
    env = load_env(Path(".env"))
    token = login("analyst", env["ANALYST_PASSWORD"])

    # 1. Load test: 20 concurrent read_crm tool calls across 4 threads
    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(lambda _: single_tool_probe(token), range(20)))
    latencies = sorted(lat for _, lat in outcomes)
    ok_count = sum(1 for ok, _ in outcomes if ok)
    p50 = statistics.median(latencies)
    p95 = latencies[min(len(latencies) - 1, int(0.95 * len(latencies)))]
    print(f"[LOAD] 20 calls (4 workers): ok={ok_count}/20 p50={p50:.1f}ms p95={p95:.1f}ms")

    compose_base = [
        "docker",
        "compose",
        "--env-file",
        ".env",
        "--profile",
        "core",
        "--profile",
        "data",
        "--profile",
        "agents",
        "--profile",
        "observability",
    ]
    if Path(".llm.env").exists():
        compose_base.extend(["--env-file", ".llm.env"])

    # 2. Chaos test: stop pipeline -> observe ScrapeDown alert -> restart pipeline -> recover
    print("[CHAOS] Stopping pipeline container...")
    subprocess.run([*compose_base, "stop", "pipeline"], check=True)
    fired = False
    for _ in range(18):
        alerts = prom_alerts()
        if any(a.get("labels", {}).get("alertname") == "ScrapeDown" and a.get("labels", {}).get("job") == "pipeline" for a in alerts):
            fired = True
            break
        time.sleep(5)
    print(f"[CHAOS] ScrapeDown(job=pipeline) observed={fired}")

    subprocess.run([*compose_base, "start", "pipeline"], check=True)
    recovered = False
    for _ in range(18):
        alerts = prom_alerts()
        still_down = any(
            a.get("labels", {}).get("alertname") == "ScrapeDown"
            and a.get("labels", {}).get("job") == "pipeline"
            and a.get("state") == "firing"
            for a in alerts
        )
        if not still_down:
            recovered = True
            break
        time.sleep(5)
    print(f"[CHAOS] pipeline alert recovered={recovered}")
    if ok_count < 20 or not fired or not recovered:
        sys.exit(1)


if __name__ == "__main__":
    main()
