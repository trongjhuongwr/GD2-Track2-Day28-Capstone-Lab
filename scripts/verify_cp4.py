#!/usr/bin/env python3
"""Verify CP1-AI (LiteLLM llm & 384d embed + metrics) and CP4 (JWT, MCPs, A2A, Qdrant)."""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
import uuid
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


def http_req(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: dict | None = None,
    timeout: float = 45.0,
) -> tuple[int, str]:
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        hdrs.setdefault("Content-Type", "application/json")
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", errors="replace")


def main() -> None:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    env = load_env(Path(".env"))
    agent_url = "http://127.0.0.1:28101"
    litellm_url = "http://127.0.0.1:28108"
    a2a_url = "http://127.0.0.1:28111"
    mcp_data_url = "http://127.0.0.1:28112/mcp"
    mcp_know_url = "http://127.0.0.1:28113/mcp"
    mcp_act_url = "http://127.0.0.1:28114/mcp"

    lines = [f"=== CP1-AI & CP4 Verification ({datetime.now(timezone.utc).isoformat()}) ==="]

    # 1. LiteLLM health, bad key -> 401, chat alias llm, embed 384d, /metrics/
    h_code, _ = http_req("GET", f"{litellm_url}/health/liveliness")
    assert h_code == 200, f"LiteLLM health failed: {h_code}"
    bad_code, _ = http_req(
        "POST",
        f"{litellm_url}/v1/chat/completions",
        headers={"Authorization": "Bearer sk-invalid-key-12345"},
        body={"model": "llm", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert bad_code == 401, f"Expected 401 on invalid LiteLLM key, got {bad_code}"

    master_key = env["LITELLM_MASTER_KEY"]
    c_code, c_raw = http_req(
        "POST",
        f"{litellm_url}/v1/chat/completions",
        headers={"Authorization": f"Bearer {master_key}"},
        body={"model": "llm", "messages": [{"role": "user", "content": "Trả lời đúng 1 từ: OK"}], "max_tokens": 32},
    )
    assert c_code == 200, f"LiteLLM chat failed: {c_code} {c_raw}"
    e_code, e_raw = http_req(
        "POST",
        f"{litellm_url}/v1/embeddings",
        headers={"Authorization": f"Bearer {master_key}"},
        body={"model": "embed", "input": ["Điều kiện nâng hạn mức tín dụng"]},
    )
    assert e_code == 200, f"LiteLLM embed failed: {e_code} {e_raw}"
    emb_dim = len(json.loads(e_raw)["data"][0]["embedding"])
    assert emb_dim == 384, f"Expected 384 dims, got {emb_dim}"

    m_code, m_raw = http_req(
        "GET",
        f"{litellm_url}/metrics/",
        headers={"Authorization": f"Bearer {master_key}"},
    )
    assert m_code == 200 and "litellm_" in m_raw, f"LiteLLM /metrics/ check failed: {m_code}"
    lines.append(f"litellm: health={h_code}, bad_key={bad_code}, llm_chat={c_code}, embed_dim={emb_dim}, metrics=litellm_*")

    # 2. Login viewer & analyst for 2-layer JWT checks
    _, a_raw = http_req("POST", f"{agent_url}/auth/login", body={"username": "analyst", "password": env["ANALYST_PASSWORD"]})
    analyst_jwt = json.loads(a_raw)["access_token"]
    _, v_raw = http_req("POST", f"{agent_url}/auth/login", body={"username": "viewer", "password": env["VIEWER_PASSWORD"]})
    viewer_jwt = json.loads(v_raw)["access_token"]

    # 3. tools/list across all 3 MCP servers
    all_tools: list[str] = []
    for url in (mcp_data_url, mcp_know_url, mcp_act_url):
        code, raw = http_req(
            "POST",
            url,
            headers={"Authorization": f"Bearer {analyst_jwt}"},
            body={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert code == 200, f"tools/list failed on {url}: {code} {raw}"
        all_tools.extend(t["name"] for t in json.loads(raw)["result"]["tools"])
    assert len(all_tools) >= 8
    lines.append(f"mcp_tools ({len(all_tools)}): {all_tools}")

    # 4. Direct MCP RBAC check: viewer calling read_erp -> 403
    d_code, d_raw = http_req(
        "POST",
        mcp_data_url,
        headers={"Authorization": f"Bearer {viewer_jwt}"},
        body={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_erp", "arguments": {"kind": "orders"}}},
    )
    assert d_code == 403, f"Expected direct MCP 403 for viewer read_erp, got {d_code} {d_raw}"
    lines.append(f"mcp_direct_rbac_viewer_read_erp: HTTP {d_code}")

    # 5. Qdrant semantic search & min_role filtering check
    q_code, q_raw = http_req(
        "POST",
        mcp_know_url,
        headers={"Authorization": f"Bearer {viewer_jwt}"},
        body={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "search_documents", "arguments": {"query": "Ai được phê duyệt hạn mức tín dụng?", "top_k": 5}},
        },
    )
    assert q_code == 200, f"mcp-knowledge search failed: {q_code} {q_raw}"
    q_hits = json.loads(q_raw)["result"]["structuredContent"]["hits"]
    assert len(q_hits) >= 1 and all(h["min_role"] == "viewer" for h in q_hits)
    lines.append(f"mcp_knowledge_search: top_doc={q_hits[0]['doc_id']} (min_role_filtered=viewer_only)")

    # 6. Direct MCP create_credit_request idempotency check (2 calls with same key -> 1 row)
    idem_key = f"cp4-verify-{uuid.uuid4().hex[:12]}"
    req_body = {
        "jsonrpc": "2.0",
        "id": 4,
        "method": "tools/call",
        "params": {
            "name": "create_credit_request",
            "arguments": {
                "account_id": "C-1001",
                "requested_vnd": 100_000_000,
                "reason": "CP4 idempotency self-check",
                "idempotency_key": idem_key,
            },
        },
    }
    i1_code, i1_raw = http_req("POST", mcp_act_url, headers={"Authorization": f"Bearer {analyst_jwt}"}, body=req_body)
    i2_code, i2_raw = http_req("POST", mcp_act_url, headers={"Authorization": f"Bearer {analyst_jwt}"}, body=req_body)
    assert i1_code == 200 and i2_code == 200
    r1 = json.loads(i1_raw)["result"]["structuredContent"]
    r2 = json.loads(i2_raw)["result"]["structuredContent"]
    assert r1["created"] is True and r2["created"] is False and r2["idempotent_replay"] is True
    assert r1["request_id"] == r2["request_id"]
    lines.append(f"mcp_actions_idempotency: request_id={r1['request_id']}, first_created=True, replay=True")

    # 7. A2A agent card public + POST requires A2A_TOKEN
    card_code, card_raw = http_req("GET", f"{a2a_url}/.well-known/agent-card.json")
    assert card_code == 200 and "skills" in json.loads(card_raw)
    unauth_a2a, _ = http_req("POST", f"{a2a_url}/", body={"jsonrpc": "2.0", "id": "x", "method": "message/send", "params": {}})
    assert unauth_a2a in (401, 403), f"Expected 401/403 without A2A_TOKEN, got {unauth_a2a}"
    a2a_code, a2a_raw = http_req(
        "POST",
        f"{a2a_url}/",
        headers={"Authorization": f"Bearer {env['A2A_TOKEN']}"},
        body={
            "jsonrpc": "2.0",
            "id": "cp4-a2a",
            "method": "message/send",
            "params": {"message": {"role": "user", "parts": [{"type": "text", "text": "Trần hạn mức theo phân khúc là bao nhiêu?"}]}},
        },
    )
    assert a2a_code == 200
    a2a_res = json.loads(a2a_raw)["result"]
    assert a2a_res["status"]["state"] == "completed"
    lines.append(f"a2a_research: card=200(public), unauth={unauth_a2a}, task_state=completed")

    out = "\n".join(lines) + "\n"
    (EVIDENCE_DIR / "cp4-gateway-mcp.txt").write_text(out, encoding="utf-8")
    print(out)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
