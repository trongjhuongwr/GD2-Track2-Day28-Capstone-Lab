#!/usr/bin/env python3
"""Automated self-verification for CP1-Core, CP2-CDC, and CP3-Lakehouse."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

EVIDENCE_DIR = Path("evidence")


def load_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip()
    return env


def compose_cmd(env_file: Path) -> list[str]:
    cmd = ["docker", "compose", "--env-file", str(env_file)]
    if Path(".llm.env").exists():
        cmd.extend(["--env-file", ".llm.env"])
    return cmd


def exec_psql(base: list[str], pg_pw: str, sql: str) -> str:
    proc = subprocess.run(
        [*base, "exec", "-T", "-e", f"PGPASSWORD={pg_pw}", "postgres", "psql", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "capstone", "-At", "-c", sql],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"psql error: {proc.stderr.strip()}")
    return proc.stdout.strip()


def api_call(method: str, url: str, token: str | None = None, body: dict | None = None) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"raw": raw}
        return int(exc.code), parsed


def verify_cp1(base: list[str], env: dict[str, str]) -> str:
    lines = [f"=== CP1 Core Verification ({datetime.now(timezone.utc).isoformat()}) ==="]
    pg_pw = env["PG_ADMIN_PASSWORD"]

    r = subprocess.run(
        [*base, "exec", "-T", "postgres", "pg_isready", "-U", "postgres", "-d", "capstone"],
        capture_output=True,
        text=True,
        check=True,
    )
    lines.append(f"pg_isready: {r.stdout.strip()}")

    ext = exec_psql(base, pg_pw, "SELECT extname || ':' || extversion FROM pg_extension WHERE extname='vector';")
    assert ext.startswith("vector:"), f"pgvector missing: {ext}"
    lines.append(f"pgvector: {ext}")

    counts = exec_psql(
        base,
        pg_pw,
        "SELECT (SELECT count(*) FROM crm.accounts), (SELECT count(*) FROM erp.orders), (SELECT count(*) FROM erp.credit_requests);",
    )
    lines.append(f"seed_counts (accounts|orders|credit_requests): {counts}")

    q_unauth_req = urllib.request.Request("http://127.0.0.1:28107/collections")
    try:
        urllib.request.urlopen(q_unauth_req, timeout=5)
        raise AssertionError("Qdrant should reject missing api-key")
    except urllib.error.HTTPError as exc:
        assert exc.code in (401, 403), f"Expected 401/403, got {exc.code}"
        lines.append(f"qdrant_unauth_status: {exc.code}")

    q_auth_req = urllib.request.Request(
        "http://127.0.0.1:28107/collections",
        headers={"api-key": env["QDRANT_API_KEY"]},
    )
    with urllib.request.urlopen(q_auth_req, timeout=5) as resp:
        assert resp.status == 200
        lines.append(f"qdrant_auth_status: {resp.status}")

    out = "\n".join(lines) + "\n"
    (EVIDENCE_DIR / "cp1-core.txt").write_text(out, encoding="utf-8")
    return out


def verify_cp2(base: list[str], env: dict[str, str]) -> str:
    lines = [f"=== CP2 CDC & Determinism Verification ({datetime.now(timezone.utc).isoformat()}) ==="]
    work_a = Path(".work/cp2_a")
    work_b = Path(".work/cp2_b")
    shutil.rmtree(work_a, ignore_errors=True)
    shutil.rmtree(work_b, ignore_errors=True)
    try:
        subprocess.run([sys.executable, "data/generator.py", "--seed", "282026", "--out", str(work_a)], check=True, capture_output=True)
        subprocess.run([sys.executable, "data/generator.py", "--seed", "282026", "--out", str(work_b)], check=True, capture_output=True)
        c_a = json.loads((work_a / "checksums.json").read_text(encoding="utf-8"))
        c_b = json.loads((work_b / "checksums.json").read_text(encoding="utf-8"))
        assert c_a == c_b, "Generator checksums differ for identical seed!"
        lines.append(f"determinism_combined_sha256: {c_a['combined_sha256']}")
    finally:
        shutil.rmtree(work_a, ignore_errors=True)
        shutil.rmtree(work_b, ignore_errors=True)

    with urllib.request.urlopen("http://127.0.0.1:28115/connectors/day28-postgres-cdc/status", timeout=5) as resp:
        status = json.loads(resp.read().decode("utf-8"))
        lines.append(f"debezium_status: {status['connector']['state']} tasks={[t['state'] for t in status['tasks']]}")

    topics_proc = subprocess.run(
        [*base, "exec", "-T", "kafka", "/opt/kafka/bin/kafka-topics.sh", "--bootstrap-server", "localhost:9092", "--list"],
        capture_output=True,
        text=True,
        check=True,
    )
    topics = sorted(t.strip() for t in topics_proc.stdout.splitlines() if t.strip().startswith("vin."))
    assert len(topics) == 3, f"Expected 3 vin.* topics, got {topics}"
    lines.append(f"kafka_vin_topics: {topics}")

    out = "\n".join(lines) + "\n"
    (EVIDENCE_DIR / "cp2-cdc.txt").write_text(out, encoding="utf-8")
    return out


def verify_cp3(base: list[str], env: dict[str, str]) -> str:
    lines = [f"=== CP3 Lakehouse & Contract Verification ({datetime.now(timezone.utc).isoformat()}) ==="]
    pg_pw = env["PG_ADMIN_PASSWORD"]
    token = env["PIPELINE_TOKEN"]
    p_url = "http://127.0.0.1:28116"

    def run_cdc_cycle(tag: str) -> tuple[dict, dict, int, dict, dict | None, dict | None]:
        _, b = api_call("POST", f"{p_url}/steps/bronze", token, {"airflow_run_id": f"{tag}-b"})
        _, s = api_call("POST", f"{p_url}/steps/silver", token, {"airflow_run_id": f"{tag}-s"})
        c_code, c = api_call("POST", f"{p_url}/steps/contract", token, {"airflow_run_id": f"{tag}-c"})
        if c_code != 200:
            return b, s, c_code, c, None, None
        _, g = api_call("POST", f"{p_url}/steps/gold", token, {"airflow_run_id": f"{tag}-g"})
        _, p = api_call("POST", f"{p_url}/steps/publish", token, {"airflow_run_id": f"{tag}-p"})
        return b, s, c_code, c, g, p

    # 1. Initial publish & replay idempotency
    b1, _, c1_code, _, _, p1 = run_cdc_cycle("cp3-init")
    assert c1_code == 200 and p1 is not None
    v1 = p1["gold_version"]
    lines.append(f"1_initial_publish: bronze_rows={b1['rows']}, gold_version={v1}")

    b_replay, _, _, _, _, _ = run_cdc_cycle("cp3-replay")
    assert b_replay["changed"] is False and b_replay["rows"] == 0, f"Replay not idempotent: {b_replay}"
    lines.append(f"2_replay_idempotent: changed={b_replay['changed']}, rows={b_replay['rows']}")

    # 2. Live CDC update -> gold_version increments
    orig_credit = int(exec_psql(base, pg_pw, "SELECT credit_vnd FROM crm.accounts WHERE id='C-1001';"))
    new_credit = orig_credit + 1_000_000 if orig_credit < 400_000_000 else orig_credit - 1_000_000
    exec_psql(base, pg_pw, f"UPDATE crm.accounts SET credit_vnd={new_credit}, updated_at=now() WHERE id='C-1001';")
    time.sleep(2)
    _, _, c2_code, _, _, p2 = run_cdc_cycle("cp3-update")
    assert c2_code == 200 and p2 is not None and p2["gold_version"] > v1
    _, fact_after = api_call("GET", f"{p_url}/facts/C-1001", token)
    assert fact_after["credit_vnd"] == new_credit
    lines.append(f"3_cdc_update: old_v={v1} -> new_v={p2['gold_version']}, C-1001 credit_vnd={fact_after['credit_vnd']}")

    # 3. Contract violation -> 422, Gold version unchanged; fix -> Gold publishes
    exec_psql(base, pg_pw, "UPDATE crm.accounts SET credit_vnd=999000000000, updated_at=now() WHERE id='C-1001';")
    time.sleep(2)
    _, _, c3_code, c3_body, _, _ = run_cdc_cycle("cp3-bad-contract")
    assert c3_code == 422, f"Expected 422 on contract violation, got {c3_code}: {c3_body}"
    _, pub_during_fail = api_call("GET", f"{p_url}/publication", token)
    assert pub_during_fail["gold_version"] == p2["gold_version"], "Gold changed despite contract failure!"
    lines.append(f"4_contract_blocked: http={c3_code}, failed={[f['name'] for f in c3_body.get('failed', [])]}, gold_version_held={pub_during_fail['gold_version']}")

    exec_psql(base, pg_pw, f"UPDATE crm.accounts SET credit_vnd={orig_credit}, updated_at=now() WHERE id='C-1001';")
    time.sleep(2)
    _, _, c4_code, _, _, p4 = run_cdc_cycle("cp3-recover")
    assert c4_code == 200 and p4 is not None and p4["gold_version"] > p2["gold_version"]
    lines.append(f"5_contract_recovered: gold_version={p4['gold_version']}")

    # 4. Delete propagation -> deleted account disappears from Gold & serving
    exec_psql(
        base,
        pg_pw,
        "INSERT INTO crm.accounts (id, display_name, region, segment, status, credit_vnd) "
        "VALUES ('C-9999', 'Công ty Xóa Thử Nghiệm', 'Hà Nội', 'sme', 'active', 100000000) "
        "ON CONFLICT (id) DO NOTHING;",
    )
    time.sleep(2)
    run_cdc_cycle("cp3-del-add")
    add_code, _ = api_call("GET", f"{p_url}/facts/C-9999", token)
    assert add_code == 200

    exec_psql(base, pg_pw, "DELETE FROM crm.accounts WHERE id='C-9999';")
    time.sleep(2)
    run_cdc_cycle("cp3-del-remove")
    del_code, _ = api_call("GET", f"{p_url}/facts/C-9999", token)
    assert del_code == 404, f"Expected 404 after delete, got {del_code}"
    lines.append("6_delete_propagation: C-9999 added (200) -> deleted -> Gold/facts (404)")

    _, tables = api_call("GET", f"{p_url}/tables", token)
    _, events = api_call("GET", f"{p_url}/lineage/events?limit=5", token)
    lines.append(f"7_tables_count: {len(tables.get('tables', []))}, recent_lineage_events: {len(events.get('events', []))}")

    out = "\n".join(lines) + "\n"
    (EVIDENCE_DIR / "cp3-lakehouse.txt").write_text(out, encoding="utf-8")
    return out


def main() -> None:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    env_file = Path(".env")
    if not env_file.exists():
        raise RuntimeError(".env not found; run `make up` first.")
    env = load_env(env_file)
    base = compose_cmd(env_file)

    print(verify_cp1(base, env))
    print(verify_cp2(base, env))
    print(verify_cp3(base, env))
    print("All CP1-CP3 checks passed and saved to evidence/.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
