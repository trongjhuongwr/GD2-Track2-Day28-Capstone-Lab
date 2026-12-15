#!/usr/bin/env python3
"""Idempotently initialize .env from .env.example with random >= 24-char secrets."""

from __future__ import annotations

import argparse
import base64
import os
import secrets
from pathlib import Path

LEAVE_EMPTY_KEYS = {"LLM_API_KEY"}
FERNET_KEYS = {"AIRFLOW_FERNET_KEY"}
PREFIXED_KEYS = {
    "LITELLM_MASTER_KEY": "sk-litellm-",
    "LITELLM_AGENT_KEY": "sk-litellm-",
    "LITELLM_RESEARCH_KEY": "sk-litellm-",
    "LITELLM_PIPELINE_KEY": "sk-litellm-",
    "LANGFUSE_INIT_PROJECT_PUBLIC_KEY": "pk-lf-",
    "LANGFUSE_INIT_PROJECT_SECRET_KEY": "sk-lf-",
}


def generate_secret_for_key(key: str) -> str:
    if key in LEAVE_EMPTY_KEYS:
        return ""
    if key in FERNET_KEYS:
        return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
    if key == "LANGFUSE_ENCRYPTION_KEY":
        return secrets.token_hex(32)
    prefix = PREFIXED_KEYS.get(key, "")
    return f"{prefix}{secrets.token_hex(16)}"


def parse_env_lines(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip()
    return values


def init_env_file(example_path: Path, env_path: Path) -> Path:
    existing = parse_env_lines(env_path.read_text(encoding="utf-8")) if env_path.exists() else {}
    out_lines: list[str] = []

    for raw in example_path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or "=" not in raw:
            out_lines.append(raw)
            continue
        key, default_val = raw.split("=", 1)
        key = key.strip()
        default_val = default_val.strip()

        if key in existing and existing[key]:
            val = existing[key]
        elif default_val:
            val = default_val
        else:
            val = generate_secret_for_key(key)
        out_lines.append(f"{key}={val}")

    env_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(env_path, 0o600)
    return env_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Initialize .env idempotently.")
    parser.add_argument("--example", type=Path, default=Path(".env.example"))
    parser.add_argument("--env", type=Path, default=Path(".env"))
    args = parser.parse_args()

    out = init_env_file(args.example, args.env)
    print(f"Initialized {out} cleanly (no secrets printed).")


if __name__ == "__main__":
    main()
