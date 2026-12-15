#!/usr/bin/env python3
"""Provision LiteLLM virtual keys with max_budget idempotently."""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

KEY_SPECS = [
    ("LITELLM_AGENT_KEY", "agent-api", 1.0),
    ("LITELLM_RESEARCH_KEY", "research-agent", 0.5),
    ("LITELLM_PIPELINE_KEY", "pipeline-embed", 0.5),
]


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


def ensure_virtual_key(base_url: str, master_key: str, key_value: str, alias: str, budget: float) -> None:
    headers = {
        "Authorization": f"Bearer {master_key}",
        "Content-Type": "application/json",
    }
    info_req = urllib.request.Request(
        f"{base_url}/key/info?key={key_value}",
        headers=headers,
        method="GET",
    )
    try:
        with urllib.request.urlopen(info_req, timeout=10) as resp:
            if resp.status == 200:
                return
    except urllib.error.HTTPError as exc:
        if exc.code not in (400, 404):
            raise

    gen_payload = json.dumps(
        {
            "key": key_value,
            "key_alias": alias,
            "max_budget": budget,
            "models": ["llm", "embed"],
        }
    ).encode("utf-8")
    gen_req = urllib.request.Request(
        f"{base_url}/key/generate",
        data=gen_payload,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(gen_req, timeout=10) as resp:
            if resp.status not in (200, 201):
                raise RuntimeError(f"Unexpected status {resp.status} generating key {alias}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        if "already exists" in body.lower():
            return
        raise RuntimeError(f"Failed creating LiteLLM virtual key {alias}: {exc.code} {body}") from exc


def main() -> None:
    env = load_env(Path(".env"))
    master_key = env.get("LITELLM_MASTER_KEY", "")
    if not master_key:
        raise RuntimeError("LITELLM_MASTER_KEY missing in .env")
    base_url = "http://127.0.0.1:28108"
    for env_var, alias, budget in KEY_SPECS:
        key_val = env.get(env_var, "")
        if not key_val:
            continue
        ensure_virtual_key(base_url, master_key, key_val, alias, budget)
        print(f"[OK] LiteLLM virtual key ensured for {alias} (budget=${budget})")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
