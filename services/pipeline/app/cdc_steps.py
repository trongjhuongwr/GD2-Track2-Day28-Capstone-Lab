"""CDC -> Bronze -> Silver -> Contract -> Gold -> Publish pipeline steps."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb
import psycopg
import pyarrow as pa
import yaml
from kafka import KafkaConsumer, TopicPartition

from app.config import Settings
from app.envelope import validate_cdc_envelope
from app.lineage import LineageTracker
from app.metrics import (
    PIPELINE_CDC_DELAY_SECONDS,
    PIPELINE_CONTRACT_FAILURES_TOTAL,
    PIPELINE_GOLD_VERSION,
    PIPELINE_PUBLISHED_SECONDS,
    PIPELINE_STEPS_TOTAL,
)
from app.storage import LakeStorage

BRONZE_SCHEMA = pa.schema(
    [
        ("topic", pa.string()),
        ("partition_id", pa.int32()),
        ("offset_id", pa.int64()),
        ("key_id", pa.string()),
        ("op", pa.string()),
        ("after_json", pa.string()),
        ("source_ms", pa.int64()),
    ]
)

ACCOUNTS_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("display_name", pa.string()),
        ("region", pa.string()),
        ("segment", pa.string()),
        ("status", pa.string()),
        ("credit_vnd", pa.int64()),
        ("updated_at", pa.string()),
    ]
)

ORDERS_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("account_id", pa.string()),
        ("amount_vnd", pa.int64()),
        ("status", pa.string()),
        ("updated_at", pa.string()),
    ]
)

CREDIT_REQUESTS_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("account_id", pa.string()),
        ("requested_vnd", pa.int64()),
        ("reason", pa.string()),
        ("status", pa.string()),
        ("idempotency_key", pa.string()),
        ("updated_at", pa.string()),
    ]
)


class ContractViolationError(Exception):
    """Raised when one or more ODCS contract checks return violations (> 0)."""

    def __init__(self, message: str, failed: list[dict[str, Any]]) -> None:
        super().__init__(message)
        self.message = message
        self.failed = failed


def _safe_json_loads(raw: bytes | str | None) -> Any:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    return json.loads(raw)


def build_silver_tables_duckdb(bronze_arrow: pa.Table | None) -> dict[str, pa.Table]:
    """Deduplicate bronze CDC events in DuckDB and emit typed Silver Arrow tables."""
    empty_result = {
        "accounts": pa.Table.from_pylist([], schema=ACCOUNTS_SCHEMA),
        "orders": pa.Table.from_pylist([], schema=ORDERS_SCHEMA),
        "credit_requests": pa.Table.from_pylist([], schema=CREDIT_REQUESTS_SCHEMA),
    }
    if bronze_arrow is None or bronze_arrow.num_rows == 0:
        return empty_result

    con = duckdb.connect(database=":memory:")
    try:
        con.register("bronze_cdc", bronze_arrow)
        con.execute(
            """
            CREATE TEMP VIEW latest_cdc AS
            SELECT topic, key_id, op, after_json
            FROM (
                SELECT
                    topic,
                    key_id,
                    op,
                    after_json,
                    ROW_NUMBER() OVER (
                        PARTITION BY topic, key_id
                        ORDER BY offset_id DESC, partition_id DESC
                    ) AS rn
                FROM bronze_cdc
            ) t
            WHERE rn = 1 AND op <> 'd' AND after_json IS NOT NULL
            """
        )

        accounts_tbl = con.execute(
            """
            SELECT
                CAST(json_extract_string(after_json, '$.id') AS VARCHAR) AS id,
                CAST(json_extract_string(after_json, '$.display_name') AS VARCHAR) AS display_name,
                CAST(json_extract_string(after_json, '$.region') AS VARCHAR) AS region,
                CAST(json_extract_string(after_json, '$.segment') AS VARCHAR) AS segment,
                CAST(json_extract_string(after_json, '$.status') AS VARCHAR) AS status,
                CAST(json_extract(after_json, '$.credit_vnd') AS BIGINT) AS credit_vnd,
                COALESCE(CAST(json_extract_string(after_json, '$.updated_at') AS VARCHAR), '') AS updated_at
            FROM latest_cdc
            WHERE topic = 'vin.crm.accounts'
            ORDER BY id
            """
        ).fetch_arrow_table()

        orders_tbl = con.execute(
            """
            SELECT
                CAST(json_extract_string(after_json, '$.id') AS VARCHAR) AS id,
                CAST(json_extract_string(after_json, '$.account_id') AS VARCHAR) AS account_id,
                CAST(json_extract(after_json, '$.amount_vnd') AS BIGINT) AS amount_vnd,
                CAST(json_extract_string(after_json, '$.status') AS VARCHAR) AS status,
                COALESCE(CAST(json_extract_string(after_json, '$.updated_at') AS VARCHAR), '') AS updated_at
            FROM latest_cdc
            WHERE topic = 'vin.erp.orders'
            ORDER BY id
            """
        ).fetch_arrow_table()

        requests_tbl = con.execute(
            """
            SELECT
                CAST(json_extract_string(after_json, '$.id') AS VARCHAR) AS id,
                CAST(json_extract_string(after_json, '$.account_id') AS VARCHAR) AS account_id,
                CAST(json_extract(after_json, '$.requested_vnd') AS BIGINT) AS requested_vnd,
                CAST(json_extract_string(after_json, '$.reason') AS VARCHAR) AS reason,
                CAST(json_extract_string(after_json, '$.status') AS VARCHAR) AS status,
                CAST(json_extract_string(after_json, '$.idempotency_key') AS VARCHAR) AS idempotency_key,
                COALESCE(CAST(json_extract_string(after_json, '$.updated_at') AS VARCHAR), '') AS updated_at
            FROM latest_cdc
            WHERE topic = 'vin.erp.credit_requests'
            ORDER BY id
            """
        ).fetch_arrow_table()

        return {
            "accounts": accounts_tbl if accounts_tbl.num_rows > 0 else empty_result["accounts"],
            "orders": orders_tbl if orders_tbl.num_rows > 0 else empty_result["orders"],
            "credit_requests": (
                requests_tbl if requests_tbl.num_rows > 0 else empty_result["credit_requests"]
            ),
        }
    finally:
        con.close()


def evaluate_contract_duckdb(
    contract_path: Path,
    views: dict[str, pa.Table],
) -> tuple[bool, list[dict[str, Any]], list[dict[str, Any]]]:
    """Evaluate all ODCS SQL checks in a YAML contract against DuckDB views."""
    spec = yaml.safe_load(contract_path.read_text(encoding="utf-8"))
    checks = spec.get("checks", [])

    con = duckdb.connect(database=":memory:")
    try:
        for view_name, arrow_tbl in views.items():
            con.register(view_name, arrow_tbl)

        results: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for chk in checks:
            violations = int(con.execute(chk["sql"]).fetchone()[0])
            entry = {
                "name": chk["name"],
                "dataset": chk["dataset"],
                "severity": chk.get("severity", "error"),
                "violations": violations,
                "passed": violations == 0,
            }
            results.append(entry)
            if violations > 0:
                failed.append(entry)
        return (len(failed) == 0, results, failed)
    finally:
        con.close()


def build_gold_tables_duckdb(
    accounts_arrow: pa.Table,
    orders_arrow: pa.Table,
    requests_arrow: pa.Table,
) -> tuple[pa.Table, pa.Table]:
    """Compute Gold account_facts and region_summary in DuckDB.

    Official team definition (docs/TEAM-CONTRACTS.md):
      - confirmed_order_count: count of orders with status IN ('confirmed', 'paid')
      - confirmed_total_vnd: sum of amount_vnd for orders with status IN ('confirmed', 'paid')
      - open_credit_requests: count of credit_requests with status = 'submitted'
    """
    con = duckdb.connect(database=":memory:")
    try:
        con.register("silver_accounts", accounts_arrow)
        con.register("silver_orders", orders_arrow)
        con.register("silver_credit_requests", requests_arrow)

        account_facts = con.execute(
            """
            WITH order_agg AS (
                SELECT
                    account_id,
                    CAST(COUNT(*) FILTER (WHERE status IN ('confirmed', 'paid')) AS INTEGER) AS confirmed_order_count,
                    CAST(COALESCE(SUM(amount_vnd) FILTER (WHERE status IN ('confirmed', 'paid')), 0) AS BIGINT) AS confirmed_total_vnd
                FROM silver_orders
                GROUP BY account_id
            ),
            req_agg AS (
                SELECT
                    account_id,
                    CAST(COUNT(*) FILTER (WHERE status = 'submitted') AS INTEGER) AS open_credit_requests
                FROM silver_credit_requests
                GROUP BY account_id
            )
            SELECT
                a.id AS account_id,
                a.display_name,
                a.region,
                a.segment,
                a.status,
                a.credit_vnd,
                COALESCE(o.confirmed_order_count, 0) AS confirmed_order_count,
                CAST(COALESCE(o.confirmed_total_vnd, 0) AS BIGINT) AS confirmed_total_vnd,
                COALESCE(r.open_credit_requests, 0) AS open_credit_requests,
                a.updated_at
            FROM silver_accounts a
            LEFT JOIN order_agg o ON a.id = o.account_id
            LEFT JOIN req_agg r ON a.id = r.account_id
            ORDER BY a.id
            """
        ).fetch_arrow_table()

        con.register("gold_account_facts_view", account_facts)
        region_summary = con.execute(
            """
            SELECT
                region,
                CAST(COUNT(*) AS INTEGER) AS account_count,
                CAST(COALESCE(SUM(credit_vnd), 0) AS BIGINT) AS total_credit_vnd,
                CAST(COALESCE(SUM(confirmed_order_count), 0) AS INTEGER) AS confirmed_order_count,
                CAST(COALESCE(SUM(confirmed_total_vnd), 0) AS BIGINT) AS confirmed_total_vnd,
                CAST(COALESCE(SUM(open_credit_requests), 0) AS INTEGER) AS open_credit_requests
            FROM gold_account_facts_view
            GROUP BY region
            ORDER BY region
            """
        ).fetch_arrow_table()

        return account_facts, region_summary
    finally:
        con.close()


def _max_offsets_by_partition(bronze_arrow: pa.Table | None) -> dict[tuple[str, int], int]:
    if bronze_arrow is None or bronze_arrow.num_rows == 0:
        return {}
    con = duckdb.connect(database=":memory:")
    try:
        con.register("bronze_cdc", bronze_arrow)
        rows = con.execute(
            "SELECT topic, partition_id, MAX(offset_id) FROM bronze_cdc GROUP BY topic, partition_id"
        ).fetchall()
        return {(str(t), int(p)): int(o) for t, p, o in rows}
    finally:
        con.close()


def run_bronze(
    settings: Settings,
    storage: LakeStorage,
    lineage: LineageTracker,
    airflow_run_id: str,
) -> dict[str, Any]:
    run_id = lineage.emit(
        event_type="START",
        job_name="cdc_to_bronze",
        airflow_run_id=airflow_run_id,
        inputs=list(settings.cdc_topics),
    )
    try:
        existing = storage.read_delta_arrow("bronze/cdc")
        max_offsets = _max_offsets_by_partition(existing)

        consumer = KafkaConsumer(
            bootstrap_servers=[s.strip() for s in settings.kafka_bootstrap_servers.split(",")],
            enable_auto_commit=False,
            auto_offset_reset="earliest",
            consumer_timeout_ms=1500,
        )

        valid_rows: list[dict[str, Any]] = []
        quarantined_rows: list[dict[str, Any]] = []

        try:
            for topic in settings.cdc_topics:
                partitions = consumer.partitions_for_topic(topic)
                if not partitions:
                    continue
                tps = [TopicPartition(topic, p) for p in sorted(partitions)]
                consumer.assign(tps)
                end_map = consumer.end_offsets(tps)

                pending_targets: dict[TopicPartition, int] = {}
                for tp in tps:
                    last_seen = max_offsets.get((topic, tp.partition), -1)
                    end_offset = end_map.get(tp, 0)
                    next_offset = last_seen + 1
                    if end_offset > next_offset:
                        consumer.seek(tp, next_offset)
                        pending_targets[tp] = end_offset - 1

                if not pending_targets:
                    continue

                deadline = time.monotonic() + 10.0
                while pending_targets and time.monotonic() < deadline:
                    polled = consumer.poll(timeout_ms=500, max_records=500)
                    if not polled:
                        break
                    for tp, records in polled.items():
                        for rec in records:
                            try:
                                key_obj = _safe_json_loads(rec.key)
                            except Exception:
                                key_obj = None
                            try:
                                val_obj = _safe_json_loads(rec.value)
                            except Exception as exc:
                                val_obj = f"__invalid_json__:{exc}"

                            status, payload = validate_cdc_envelope(topic, key_obj, val_obj)
                            if status == "valid":
                                assert isinstance(payload, dict)
                                valid_rows.append(
                                    {
                                        "topic": topic,
                                        "partition_id": int(rec.partition),
                                        "offset_id": int(rec.offset),
                                        "key_id": payload["key_id"],
                                        "op": payload["op"],
                                        "after_json": payload["after_json"],
                                        "source_ms": payload["source_ms"],
                                    }
                                )
                            elif status == "invalid":
                                PIPELINE_CONTRACT_FAILURES_TOTAL.labels(stage="bronze_envelope").inc()
                                quarantined_rows.append(
                                    {
                                        "topic": topic,
                                        "partition": int(rec.partition),
                                        "offset": int(rec.offset),
                                        "reason": str(payload),
                                    }
                                )

                            target_end = pending_targets.get(tp)
                            if target_end is not None and rec.offset >= target_end:
                                pending_targets.pop(tp, None)
        finally:
            consumer.close()

        if quarantined_rows:
            storage.write_json(
                f"quarantine/bronze_envelope_{int(time.time())}.json",
                {"airflow_run_id": airflow_run_id, "records": quarantined_rows},
            )

        if valid_rows:
            batch_tbl = pa.Table.from_pylist(valid_rows, schema=BRONZE_SCHEMA)
            storage.write_delta_arrow("bronze/cdc", batch_tbl, mode="append")

        changed = len(valid_rows) > 0
        lineage.emit(
            event_type="COMPLETE",
            job_name="cdc_to_bronze",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            inputs=list(settings.cdc_topics),
            outputs=[("bronze/cdc", len(valid_rows))],
        )
        # Always increment ok heartbeat even when changed=False (PipelineStalled SLO)
        PIPELINE_STEPS_TOTAL.labels(step="bronze", outcome="ok").inc()
        return {
            "step": "bronze",
            "changed": changed,
            "rows": len(valid_rows),
            "quarantined": len(quarantined_rows),
        }
    except Exception as exc:
        PIPELINE_STEPS_TOTAL.labels(step="bronze", outcome="failed").inc()
        lineage.emit(
            event_type="FAIL",
            job_name="cdc_to_bronze",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            error_message=str(exc),
        )
        raise


def run_silver(
    settings: Settings,
    storage: LakeStorage,
    lineage: LineageTracker,
    airflow_run_id: str,
) -> dict[str, Any]:
    run_id = lineage.emit(
        event_type="START",
        job_name="bronze_to_silver",
        airflow_run_id=airflow_run_id,
        inputs=["bronze/cdc"],
    )
    try:
        bronze_tbl = storage.read_delta_arrow("bronze/cdc")
        silver_tables = build_silver_tables_duckdb(bronze_tbl)

        counts: dict[str, int] = {}
        outputs: list[tuple[str, int]] = []
        for name, arrow_tbl in silver_tables.items():
            storage.write_delta_arrow(f"silver/{name}", arrow_tbl, mode="overwrite")
            counts[name] = int(arrow_tbl.num_rows)
            outputs.append((f"silver/{name}", int(arrow_tbl.num_rows)))

        lineage.emit(
            event_type="COMPLETE",
            job_name="bronze_to_silver",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            inputs=["bronze/cdc"],
            outputs=outputs,
        )
        PIPELINE_STEPS_TOTAL.labels(step="silver", outcome="ok").inc()
        return {"step": "silver", "changed": True, "counts": counts}
    except Exception as exc:
        PIPELINE_STEPS_TOTAL.labels(step="silver", outcome="failed").inc()
        lineage.emit(
            event_type="FAIL",
            job_name="bronze_to_silver",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            error_message=str(exc),
        )
        raise


def run_contract(
    settings: Settings,
    storage: LakeStorage,
    lineage: LineageTracker,
    airflow_run_id: str,
) -> dict[str, Any]:
    run_id = lineage.emit(
        event_type="START",
        job_name="contract_check",
        airflow_run_id=airflow_run_id,
        inputs=["silver/accounts", "silver/orders", "silver/credit_requests"],
    )
    try:
        accounts = storage.read_delta_arrow("silver/accounts") or pa.Table.from_pylist([], schema=ACCOUNTS_SCHEMA)
        orders = storage.read_delta_arrow("silver/orders") or pa.Table.from_pylist([], schema=ORDERS_SCHEMA)
        requests = storage.read_delta_arrow("silver/credit_requests") or pa.Table.from_pylist(
            [], schema=CREDIT_REQUESTS_SCHEMA
        )

        ok, results, failed = evaluate_contract_duckdb(
            settings.contracts_dir / "silver_contract.yaml",
            {
                "silver_accounts": accounts,
                "silver_orders": orders,
                "silver_credit_requests": requests,
            },
        )
        report = {
            "airflow_run_id": airflow_run_id,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "ok": ok,
            "checks_total": len(results),
            "failed_count": len(failed),
            "results": results,
        }
        safe_run_slug = re.sub(r"[^A-Za-z0-9._-]+", "_", airflow_run_id)
        storage.write_json(f"contracts/{safe_run_slug}.json", report)
        storage.write_json("contracts/latest.json", report)

        if not ok:
            PIPELINE_CONTRACT_FAILURES_TOTAL.labels(stage="silver_contract").inc(len(failed))
            storage.write_json(
                f"quarantine/silver_contract_{safe_run_slug}.json",
                {
                    "airflow_run_id": airflow_run_id,
                    "failed": failed,
                    "checked_at": report["checked_at"],
                },
            )
            PIPELINE_STEPS_TOTAL.labels(step="contract", outcome="failed").inc()
            lineage.emit(
                event_type="FAIL",
                job_name="contract_check",
                airflow_run_id=airflow_run_id,
                ol_run_id=run_id,
                error_message=f"Contract failed: {[f['name'] for f in failed]}",
            )
            raise ContractViolationError(
                message="Silver data contract validation failed; Gold publish blocked.",
                failed=failed,
            )

        lineage.emit(
            event_type="COMPLETE",
            job_name="contract_check",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            inputs=["silver/accounts", "silver/orders", "silver/credit_requests"],
            outputs=[("contracts/latest.json", len(results))],
        )
        PIPELINE_STEPS_TOTAL.labels(step="contract", outcome="ok").inc()
        return {"step": "contract", "changed": True, "ok": True, "checks": len(results)}
    except ContractViolationError:
        raise
    except Exception as exc:
        PIPELINE_STEPS_TOTAL.labels(step="contract", outcome="failed").inc()
        lineage.emit(
            event_type="FAIL",
            job_name="contract_check",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            error_message=str(exc),
        )
        raise


def run_gold(
    settings: Settings,
    storage: LakeStorage,
    lineage: LineageTracker,
    airflow_run_id: str,
) -> dict[str, Any]:
    run_id = lineage.emit(
        event_type="START",
        job_name="silver_to_gold",
        airflow_run_id=airflow_run_id,
        inputs=["silver/accounts", "silver/orders", "silver/credit_requests"],
    )
    try:
        accounts = storage.read_delta_arrow("silver/accounts") or pa.Table.from_pylist([], schema=ACCOUNTS_SCHEMA)
        orders = storage.read_delta_arrow("silver/orders") or pa.Table.from_pylist([], schema=ORDERS_SCHEMA)
        requests = storage.read_delta_arrow("silver/credit_requests") or pa.Table.from_pylist(
            [], schema=CREDIT_REQUESTS_SCHEMA
        )

        account_facts, region_summary = build_gold_tables_duckdb(accounts, orders, requests)
        facts_version = storage.write_delta_arrow("gold/account_facts", account_facts, mode="overwrite")
        region_version = storage.write_delta_arrow("gold/region_summary", region_summary, mode="overwrite")

        lineage.emit(
            event_type="COMPLETE",
            job_name="silver_to_gold",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            inputs=["silver/accounts", "silver/orders", "silver/credit_requests"],
            outputs=[
                ("gold/account_facts", account_facts.num_rows),
                ("gold/region_summary", region_summary.num_rows),
            ],
        )
        PIPELINE_STEPS_TOTAL.labels(step="gold", outcome="ok").inc()
        return {
            "step": "gold",
            "changed": True,
            "gold_version": facts_version,
            "region_version": region_version,
            "account_facts_rows": account_facts.num_rows,
            "region_summary_rows": region_summary.num_rows,
        }
    except Exception as exc:
        PIPELINE_STEPS_TOTAL.labels(step="gold", outcome="failed").inc()
        lineage.emit(
            event_type="FAIL",
            job_name="silver_to_gold",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            error_message=str(exc),
        )
        raise


def run_publish(
    settings: Settings,
    storage: LakeStorage,
    lineage: LineageTracker,
    airflow_run_id: str,
) -> dict[str, Any]:
    run_id = lineage.emit(
        event_type="START",
        job_name="publish_gold",
        airflow_run_id=airflow_run_id,
        inputs=["gold/account_facts", "gold/region_summary"],
    )
    try:
        info = storage.delta_table_info("gold/account_facts")
        if not info["exists"] or info["version"] is None:
            raise RuntimeError("gold/account_facts does not exist yet")

        gold_version = int(info["version"])
        facts_tbl = storage.read_delta_arrow("gold/account_facts")
        assert facts_tbl is not None
        rows = facts_tbl.to_pylist()
        active_ids = [r["account_id"] for r in rows]

        with psycopg.connect(settings.pg_dsn) as conn:
            with conn.cursor() as cur:
                if active_ids:
                    cur.execute(
                        "DELETE FROM serving.account_features WHERE NOT (account_id = ANY(%s))",
                        (active_ids,),
                    )
                else:
                    cur.execute("DELETE FROM serving.account_features")

                upsert_sql = """
                    INSERT INTO serving.account_features (
                        account_id, display_name, region, segment, status, credit_vnd,
                        confirmed_order_count, confirmed_total_vnd, open_credit_requests,
                        gold_version, updated_at
                    ) VALUES (
                        %(account_id)s, %(display_name)s, %(region)s, %(segment)s, %(status)s, %(credit_vnd)s,
                        %(confirmed_order_count)s, %(confirmed_total_vnd)s, %(open_credit_requests)s,
                        %(gold_version)s, COALESCE(NULLIF(%(updated_at)s, '')::timestamptz, now())
                    )
                    ON CONFLICT (account_id) DO UPDATE SET
                        display_name = EXCLUDED.display_name,
                        region = EXCLUDED.region,
                        segment = EXCLUDED.segment,
                        status = EXCLUDED.status,
                        credit_vnd = EXCLUDED.credit_vnd,
                        confirmed_order_count = EXCLUDED.confirmed_order_count,
                        confirmed_total_vnd = EXCLUDED.confirmed_total_vnd,
                        open_credit_requests = EXCLUDED.open_credit_requests,
                        gold_version = EXCLUDED.gold_version,
                        updated_at = EXCLUDED.updated_at
                """
                params = [{**r, "gold_version": gold_version} for r in rows]
                if params:
                    cur.executemany(upsert_sql, params)
            conn.commit()

        bronze_tbl = storage.read_delta_arrow("bronze/cdc")
        cdc_delay_seconds = 0.0
        now_epoch = time.time()
        if bronze_tbl is not None and bronze_tbl.num_rows > 0:
            con = duckdb.connect(database=":memory:")
            try:
                con.register("b", bronze_tbl)
                max_ms = con.execute("SELECT MAX(source_ms) FROM b").fetchone()[0]
                if max_ms is not None:
                    cdc_delay_seconds = max(0.0, round(now_epoch - (float(max_ms) / 1000.0), 3))
            finally:
                con.close()

        manifest = {
            "gold_version": gold_version,
            "published_at": datetime.now(timezone.utc).isoformat(),
            "published_epoch": now_epoch,
            "cdc_delay_seconds": cdc_delay_seconds,
            "account_facts_rows": len(rows),
        }
        storage.write_json("manifests/latest.json", manifest)

        PIPELINE_GOLD_VERSION.set(gold_version)
        PIPELINE_PUBLISHED_SECONDS.set(now_epoch)
        PIPELINE_CDC_DELAY_SECONDS.set(cdc_delay_seconds)
        PIPELINE_STEPS_TOTAL.labels(step="publish", outcome="ok").inc()

        lineage.emit(
            event_type="COMPLETE",
            job_name="publish_gold",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            inputs=["gold/account_facts"],
            outputs=[("serving.account_features", len(rows))],
        )
        return {"step": "publish", "changed": True, **manifest}
    except Exception as exc:
        PIPELINE_STEPS_TOTAL.labels(step="publish", outcome="failed").inc()
        lineage.emit(
            event_type="FAIL",
            job_name="publish_gold",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            error_message=str(exc),
        )
        raise
