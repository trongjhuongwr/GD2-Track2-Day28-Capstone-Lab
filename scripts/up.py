#!/usr/bin/env python3
"""Idempotent stack launcher (`make up`) for Vin Day-28 Capstone."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path


def run(cmd: list[str], extra_env: dict[str, str] | None = None) -> None:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(cmd, env=env, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(cmd)}")


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip()
    return values


def main() -> None:
    parser = argparse.ArgumentParser(description="Idempotent bring-up for vin-day28.")
    parser.add_argument(
        "--profiles",
        default="core,data,agents,observability",
        help="Comma-separated compose profiles to start.",
    )
    args = parser.parse_args()
    py = sys.executable

    run([py, "scripts/init_env.py"])
    env = load_env(Path(".env"))
    seed = env.get("DATA_SEED", "282026")

    gen_dir = Path("data/generated")
    if not (gen_dir / "checksums.json").exists():
        run([py, "data/generator.py", "--seed", seed, "--out", str(gen_dir)])

    compose_cmd = ["docker", "compose", "--env-file", ".env"]
    if Path(".llm.env").exists():
        compose_cmd.extend(["--env-file", ".llm.env"])

    for profile in [p.strip() for p in args.profiles.split(",") if p.strip()]:
        compose_cmd.extend(["--profile", profile])

    compose_cmd.extend(["up", "-d", "--build"])
    run(compose_cmd)

    run([py, "scripts/wait_ready.py", "--env-file", ".env"])

    active_profiles = {p.strip() for p in args.profiles.split(",") if p.strip()}
    if "core" in active_profiles:
        run([py, "data/seed_db.py"], extra_env={"PG_ADMIN_PASSWORD": env.get("PG_ADMIN_PASSWORD", "")})
    if "agents" in active_profiles:
        run([py, "scripts/init_litellm_keys.py"])

    print("vin-day28 stack is UP and ready.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
