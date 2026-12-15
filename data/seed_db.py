#!/usr/bin/env python3
"""Idempotent PostgreSQL seeder for crm.accounts, erp.orders, and erp.credit_requests."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


def _sql_literal(value: object) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    escaped = str(value).replace("'", "''")
    return f"'{escaped}'"


def build_seed_sql(data_dir: Path, reset: bool = False) -> str:
    accounts = json.loads((data_dir / "accounts.json").read_text(encoding="utf-8"))
    orders = json.loads((data_dir / "orders.json").read_text(encoding="utf-8"))
    credit_requests = json.loads((data_dir / "credit_requests.json").read_text(encoding="utf-8"))

    lines: list[str] = ["BEGIN;"]
    if reset:
        lines.append("TRUNCATE erp.credit_requests, erp.orders, crm.accounts, serving.account_features;")

    for acc in accounts:
        lines.append(
            "INSERT INTO crm.accounts (id, display_name, region, segment, status, credit_vnd, updated_at) "
            f"VALUES ({_sql_literal(acc['id'])}, {_sql_literal(acc['display_name'])}, "
            f"{_sql_literal(acc['region'])}, {_sql_literal(acc['segment'])}, "
            f"{_sql_literal(acc['status'])}, {_sql_literal(acc['credit_vnd'])}, "
            f"{_sql_literal(acc['updated_at'])}) ON CONFLICT (id) DO NOTHING;"
        )

    for order in orders:
        lines.append(
            "INSERT INTO erp.orders (id, account_id, amount_vnd, status, updated_at) "
            f"VALUES ({_sql_literal(order['id'])}, {_sql_literal(order['account_id'])}, "
            f"{_sql_literal(order['amount_vnd'])}, {_sql_literal(order['status'])}, "
            f"{_sql_literal(order['updated_at'])}) ON CONFLICT (id) DO NOTHING;"
        )

    for req in credit_requests:
        lines.append(
            "INSERT INTO erp.credit_requests "
            "(id, account_id, requested_vnd, reason, status, idempotency_key, updated_at) "
            f"VALUES ({_sql_literal(req['id'])}, {_sql_literal(req['account_id'])}, "
            f"{_sql_literal(req['requested_vnd'])}, {_sql_literal(req['reason'])}, "
            f"{_sql_literal(req['status'])}, {_sql_literal(req['idempotency_key'])}, "
            f"{_sql_literal(req['updated_at'])}) ON CONFLICT (id) DO NOTHING;"
        )

    lines.append("COMMIT;")
    return "\n".join(lines) + "\n"


def run_via_psycopg(sql: str, dsn: str) -> bool:
    try:
        import psycopg  # type: ignore
    except ImportError:
        return False

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
        conn.commit()
    return True


def run_via_docker_psql(sql: str, pg_password: str | None) -> None:
    cmd = ["docker", "compose", "exec", "-T"]
    if pg_password:
        cmd.extend(["-e", f"PGPASSWORD={pg_password}"])
    cmd.extend(["postgres", "psql", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "capstone"])
    proc = subprocess.run(cmd, input=sql, text=True, encoding="utf-8", check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"psql seeding failed with exit code {proc.returncode}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed capstone Postgres tables idempotently.")
    parser.add_argument("--data-dir", type=Path, default=Path("data/generated"))
    parser.add_argument("--reset", action="store_true", help="Truncate tables before seeding.")
    args = parser.parse_args()

    sql = build_seed_sql(args.data_dir, reset=args.reset)
    dsn = os.environ.get("DATABASE_URL")
    if dsn and run_via_psycopg(sql, dsn):
        print("Seeded Postgres capstone DB via psycopg.")
        return

    pg_pw = os.environ.get("PG_ADMIN_PASSWORD")
    run_via_docker_psql(sql, pg_pw)
    print("Seeded Postgres capstone DB via docker compose exec psql.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
