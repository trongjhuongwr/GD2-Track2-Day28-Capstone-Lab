#!/usr/bin/env python3
"""Bonus Load & Chaos test: concurrent /chat latency (p50/p95/RPS) + pipeline stop/start alert test."""

from __future__ import annotations

import concurrent.futures
import os
import statistics
import subprocess
import sys
import time

import httpx

AGENT_URL = os.getenv("AGENT_API_URL", "http://127.0.0.1:28101").rstrip("/")
PROM_URL = os.getenv("PROMETHEUS_URL", "http://127.0.0.1:28106").rstrip("/")
ANALYST_PASSWORD = os.getenv("ANALYST_PASSWORD", "")


def _load_env(path: str = ".env") -> dict[str, str]:
    out: dict[str, str] = {}
    if not os.path.exists(path):
        return out
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def main() -> int:
    pw = ANALYST_PASSWORD or _load_env().get("ANALYST_PASSWORD", "")
    if not pw:
        print("ANALYST_PASSWORD missing", file=sys.stderr)
        return 2

    client = httpx.Client(timeout=60.0)
    tok = client.post(f"{AGENT_URL}/auth/login", json={"username": "analyst", "password": pw}).json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    # 1. Concurrent load test on /tools/call & /chat
    concurrency = int(os.getenv("LOAD_CONCURRENCY", "4"))
    total_reqs = int(os.getenv("LOAD_REQUESTS", "12"))
    latencies: list[float] = []
    errors = 0

    def _one_req(idx: int) -> float:
        t0 = time.monotonic()
        with httpx.Client(timeout=60.0) as c:
            r = c.post(
                f"{AGENT_URL}/chat",
                json={"message": f"Đọc thông tin dataset hiện có (lượt tải #{idx})."},
                headers=headers,
            )
            r.raise_for_status()
        return time.monotonic() - t0

    t_start = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        futs = [pool.submit(_one_req, i) for i in range(total_reqs)]
        for fut in concurrent.futures.as_completed(futs):
            try:
                latencies.append(fut.result())
            except Exception as exc:
                errors += 1
                print(f"Load request error: {exc}", file=sys.stderr)
    total_time = time.monotonic() - t_start

    latencies.sort()
    p50 = statistics.median(latencies) if latencies else 0.0
    p95 = latencies[int(0.95 * (len(latencies) - 1))] if latencies else 0.0
    rps = len(latencies) / total_time if total_time > 0 else 0.0

    lines = [
        "=== LOAD TEST ===",
        f"concurrency={concurrency} total={total_reqs} ok={len(latencies)} errors={errors}",
        f"total_seconds={total_time:.2f} throughput_rps={rps:.2f}",
        f"p50_seconds={p50:.2f} p95_seconds={p95:.2f}",
        "",
        "=== CHAOS TEST (stop/start pipeline) ===",
    ]

    # 2. Chaos test: stop pipeline -> observe ScrapeDown/PipelineStalled -> start -> recover
    subprocess.run(["docker", "compose", "stop", "pipeline"], check=True)
    lines.append("Stopped pipeline container.")
    fired = False
    for _ in range(12):
        alerts = client.get(f"{PROM_URL}/api/v1/alerts").json().get("data", {}).get("alerts", [])
        active = [a["labels"].get("alertname") for a in alerts if a.get("state") in ("pending", "firing")]
        if "ScrapeDown" in active or "PipelineStalled" in active:
            lines.append(f"Alert triggered as expected: {active}")
            fired = True
            break
        time.sleep(10)
    if not fired:
        lines.append("WARNING: Alert did not enter pending/firing within 120s.")

    subprocess.run(["docker", "compose", "start", "pipeline"], check=True)
    lines.append("Started pipeline container; waiting for recovery...")
    for _ in range(12):
        alerts = client.get(f"{PROM_URL}/api/v1/alerts").json().get("data", {}).get("alerts", [])
        scrape_down_pipeline = [
            a
            for a in alerts
            if a["labels"].get("alertname") == "ScrapeDown"
            and a["labels"].get("job") == "pipeline"
            and a.get("state") in ("pending", "firing")
        ]
        if not scrape_down_pipeline:
            lines.append("Recovered: ScrapeDown(job=pipeline) cleared.")
            break
        time.sleep(10)

    os.makedirs("evidence", exist_ok=True)
    with open("evidence/bonus-load-chaos.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0 if errors == 0 and fired else 1


if __name__ == "__main__":
    raise SystemExit(main())
