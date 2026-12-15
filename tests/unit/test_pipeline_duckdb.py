"""Container-level DuckDB/PyArrow unit tests for Silver, Contract (422), Gold, and Lineage.

Run inside the pipeline container once Docker is up:
  docker compose exec -T pipeline python -m unittest /tests/unit/test_pipeline_duckdb.py
"""

from __future__ import annotations

import json
import shutil
import sys
import unittest
from pathlib import Path

import pyarrow as pa

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "services" / "pipeline"))

from data.generator import generate_all  # noqa: E402
from app.cdc_steps import (  # noqa: E402
    BRONZE_SCHEMA,
    build_gold_tables_duckdb,
    build_silver_tables_duckdb,
    evaluate_contract_duckdb,
)


class TestPipelineDuckDB(unittest.TestCase):
    def setUp(self) -> None:
        self.work_dir = ROOT / ".work" / "test_duckdb"
        shutil.rmtree(self.work_dir, ignore_errors=True)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        generate_all(282026, self.work_dir)

    def tearDown(self) -> None:
        shutil.rmtree(self.work_dir, ignore_errors=True)

    def test_silver_dedup_delete_contract_and_gold(self) -> None:
        accounts = json.loads((self.work_dir / "accounts.json").read_text(encoding="utf-8"))
        orders = json.loads((self.work_dir / "orders.json").read_text(encoding="utf-8"))
        reqs = json.loads((self.work_dir / "credit_requests.json").read_text(encoding="utf-8"))

        rows = []
        offset = 1
        for acc in accounts:
            rows.append(
                {
                    "topic": "vin.crm.accounts",
                    "partition_id": 0,
                    "offset_id": offset,
                    "key_id": acc["id"],
                    "op": "r",
                    "after_json": json.dumps(acc, ensure_ascii=False),
                    "source_ms": 1700000000000,
                }
            )
            offset += 1

        # Add a temporary account then delete it
        rows.append(
            {
                "topic": "vin.crm.accounts",
                "partition_id": 0,
                "offset_id": offset,
                "key_id": "C-9999",
                "op": "c",
                "after_json": json.dumps(
                    {
                        "id": "C-9999",
                        "display_name": "Temp Co",
                        "region": "Hà Nội",
                        "segment": "sme",
                        "status": "active",
                        "credit_vnd": 100_000_000,
                        "updated_at": "2026-06-01T00:00:00Z",
                    }
                ),
                "source_ms": 1700000001000,
            }
        )
        offset += 1
        rows.append(
            {
                "topic": "vin.crm.accounts",
                "partition_id": 0,
                "offset_id": offset,
                "key_id": "C-9999",
                "op": "d",
                "after_json": None,
                "source_ms": 1700000002000,
            }
        )
        offset += 1

        for order in orders:
            rows.append(
                {
                    "topic": "vin.erp.orders",
                    "partition_id": 0,
                    "offset_id": offset,
                    "key_id": order["id"],
                    "op": "r",
                    "after_json": json.dumps(order, ensure_ascii=False),
                    "source_ms": 1700000000000,
                }
            )
            offset += 1

        for req in reqs:
            rows.append(
                {
                    "topic": "vin.erp.credit_requests",
                    "partition_id": 0,
                    "offset_id": offset,
                    "key_id": req["id"],
                    "op": "r",
                    "after_json": json.dumps(req, ensure_ascii=False),
                    "source_ms": 1700000000000,
                }
            )
            offset += 1

        bronze_tbl = pa.Table.from_pylist(rows, schema=BRONZE_SCHEMA)
        silver = build_silver_tables_duckdb(bronze_tbl)
        self.assertEqual(silver["accounts"].num_rows, len(accounts))

        silver_contract = ROOT / "services" / "pipeline" / "contracts" / "silver_contract.yaml"
        ok, _, failed = evaluate_contract_duckdb(
            silver_contract,
            {
                "silver_accounts": silver["accounts"],
                "silver_orders": silver["orders"],
                "silver_credit_requests": silver["credit_requests"],
            },
        )
        self.assertTrue(ok, f"Unexpected contract failures: {failed}")

        # Inject segment cap violation and verify contract catches it
        bad_acc = dict(accounts[0])
        bad_acc["credit_vnd"] = 999_000_000_000
        bad_rows = [
            *rows,
            {
                "topic": "vin.crm.accounts",
                "partition_id": 0,
                "offset_id": offset,
                "key_id": bad_acc["id"],
                "op": "u",
                "after_json": json.dumps(bad_acc, ensure_ascii=False),
                "source_ms": 1700000003000,
            },
        ]
        bad_silver = build_silver_tables_duckdb(pa.Table.from_pylist(bad_rows, schema=BRONZE_SCHEMA))
        ok_bad, _, failed_bad = evaluate_contract_duckdb(
            silver_contract,
            {
                "silver_accounts": bad_silver["accounts"],
                "silver_orders": bad_silver["orders"],
                "silver_credit_requests": bad_silver["credit_requests"],
            },
        )
        self.assertFalse(ok_bad)
        self.assertIn("accounts_credit_segment_cap", [f["name"] for f in failed_bad])

        # Verify Gold totals match independent Python calculation
        facts, region_sum = build_gold_tables_duckdb(
            silver["accounts"], silver["orders"], silver["credit_requests"]
        )
        self.assertEqual(facts.num_rows, len(accounts))
        self.assertEqual(region_sum.num_rows, 8)
        expected_confirmed_total = sum(
            o["amount_vnd"] for o in orders if o["status"] in ("confirmed", "paid")
        )
        actual_confirmed_total = sum(r["confirmed_total_vnd"] for r in facts.to_pylist())
        self.assertEqual(actual_confirmed_total, expected_confirmed_total)


if __name__ == "__main__":
    unittest.main(verbosity=2)
