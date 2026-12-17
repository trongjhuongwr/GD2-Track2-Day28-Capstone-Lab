#!/usr/bin/env python3
"""Verify CP6 Observability: Prometheus 10/10 UP, SLO rules, Grafana panels, Langfuse traces."""

from __future__ import annotations

import base64
import json
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

EVIDENCE_DIR = Path("evidence")


def load_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.exists():
        return env
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip()
    return env


def get_json(url: str, headers: dict[str, str] | None = None) -> dict:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> None:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    env = load_env(Path(".env"))
    lines = [f"=== CP6 Observability Verification ({datetime.now(timezone.utc).isoformat()}) ==="]

    # 1. Prometheus targets 10/10 UP
    targets_data = get_json("http://127.0.0.1:28106/api/v1/targets")
    active = targets_data["data"]["activeTargets"]
    up_jobs = sorted(t["labels"]["job"] for t in active if t["health"] == "up")
    down_jobs = sorted(t["labels"]["job"] for t in active if t["health"] != "up")
    assert len(active) == 10, f"Expected 10 targets, got {len(active)}"
    assert not down_jobs, f"Down Prometheus targets: {down_jobs}"
    lines.append(f"prometheus_targets: {len(up_jobs)}/{len(active)} UP -> {up_jobs}")

    # 2. Prometheus SLO rules loaded
    rules_data = get_json("http://127.0.0.1:28106/api/v1/rules")
    rule_names = [
        r["name"]
        for g in rules_data["data"]["groups"]
        for r in g.get("rules", [])
    ]
    for required in ("day28:agent_chat_availability:1h", "day28:agent_chat_latency_p95:5m", "PipelineStalled", "PipelineErrors", "ScrapeDown"):
        assert required in rule_names, f"Missing SLO rule: {required}"
    lines.append(f"slo_rules_loaded ({len(rule_names)}): {rule_names}")

    # 3. Grafana datasource + dashboard >= 12 panels
    g_creds = base64.b64encode(f"admin:{env['ANALYST_PASSWORD']}".encode("utf-8")).decode("ascii")
    g_headers = {"Authorization": f"Basic {g_creds}"}
    g_health = get_json("http://127.0.0.1:28105/api/health")
    assert g_health.get("database") == "ok"
    dash = get_json("http://127.0.0.1:28105/api/dashboards/uid/vin-day28-overview", headers=g_headers)
    panel_count = len(dash["dashboard"]["panels"])
    assert panel_count >= 12, f"Expected >= 12 Grafana panels, got {panel_count}"
    lines.append(f"grafana: database=ok, dashboard=vin-day28-overview, panels={panel_count}")

    # 4. Langfuse traces
    pub = env["LANGFUSE_INIT_PROJECT_PUBLIC_KEY"]
    sec = env["LANGFUSE_INIT_PROJECT_SECRET_KEY"]
    lf_creds = base64.b64encode(f"{pub}:{sec}".encode("utf-8")).decode("ascii")
    lf_traces = get_json("http://127.0.0.1:28109/api/public/traces?limit=10", headers={"Authorization": f"Basic {lf_creds}"})
    traces_data = lf_traces.get("data", [])
    assert len(traces_data) >= 1, "Expected >= 1 Langfuse trace"
    trace_names = sorted({t.get("name") for t in traces_data if t.get("name")})
    lines.append(f"langfuse: traces_sampled={len(traces_data)}, names={trace_names}")

    out = "\n".join(lines) + "\n"
    (EVIDENCE_DIR / "cp6-observability.txt").write_text(out, encoding="utf-8")
    print(out)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
