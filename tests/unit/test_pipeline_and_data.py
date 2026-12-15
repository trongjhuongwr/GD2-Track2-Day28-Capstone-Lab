"""Pure-stdlib unit tests for Role 1 deliverables (data, env, contracts, envelope, syntax)."""

from __future__ import annotations

import base64
import json
import os
import py_compile
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "services" / "pipeline"))

from data.generator import SEGMENT_CAPS, generate_all  # noqa: E402
from data.seed_db import build_seed_sql  # noqa: E402
from scripts.init_env import init_env_file, parse_env_lines  # noqa: E402
from app.envelope import validate_cdc_envelope  # noqa: E402


class TestGeneratorAndSeeder(unittest.TestCase):
    def setUp(self) -> None:
        self.work_dir = ROOT / ".work" / "test_gen"
        shutil.rmtree(self.work_dir, ignore_errors=True)
        self.work_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.work_dir, ignore_errors=True)

    def test_determinism_and_constraints(self) -> None:
        out_a = self.work_dir / "a"
        out_b = self.work_dir / "b"
        sums_a = generate_all(282026, out_a)
        sums_b = generate_all(282026, out_b)
        self.assertEqual(sums_a, sums_b)

        sums_diff = generate_all(999999, self.work_dir / "c")
        self.assertNotEqual(sums_a["combined_sha256"], sums_diff["combined_sha256"])

        accounts = json.loads((out_a / "accounts.json").read_text(encoding="utf-8"))
        orders = json.loads((out_a / "orders.json").read_text(encoding="utf-8"))
        reqs = json.loads((out_a / "credit_requests.json").read_text(encoding="utf-8"))
        docs = json.loads((out_a / "documents.json").read_text(encoding="utf-8"))

        self.assertGreaterEqual(len(accounts), 200)
        self.assertGreaterEqual(len(orders), 2000)
        self.assertGreaterEqual(len(reqs), 300)
        self.assertGreaterEqual(len(docs), 40)

        regions = {a["region"] for a in accounts}
        self.assertEqual(len(regions), 8)

        acc_ids = {a["id"] for a in accounts}
        for acc in accounts:
            self.assertRegex(acc["id"], r"^C-\d+$")
            self.assertIn(acc["segment"], SEGMENT_CAPS)
            self.assertIn(acc["status"], {"active", "paused", "pending"})
            self.assertGreaterEqual(acc["credit_vnd"], 0)
            self.assertLessEqual(acc["credit_vnd"], SEGMENT_CAPS[acc["segment"]])
            self.assertEqual(acc["credit_vnd"] % 1_000_000, 0)

        for order in orders:
            self.assertRegex(order["id"], r"^O-\d+$")
            self.assertIn(order["account_id"], acc_ids)
            self.assertIn(order["status"], {"draft", "confirmed", "paid"})
            self.assertGreaterEqual(order["amount_vnd"], 0)

        idem_keys = set()
        for req in reqs:
            self.assertRegex(req["id"], r"^R-\d+$")
            self.assertIn(req["account_id"], acc_ids)
            self.assertIn(req["status"], {"submitted", "approved", "rejected"})
            self.assertGreater(req["requested_vnd"], 0)
            idem_keys.add(req["idempotency_key"])
        self.assertEqual(len(idem_keys), len(reqs))

        doc_ids = {d["id"] for d in docs}
        self.assertIn("DOC-VENDOR-07", doc_ids)
        self.assertTrue(any(d["min_role"] == "analyst" for d in docs))
        self.assertTrue(any(d["min_role"] == "admin" for d in docs))

        sql = build_seed_sql(out_a, reset=True)
        self.assertIn("TRUNCATE erp.credit_requests, erp.orders, crm.accounts", sql)
        self.assertIn("ON CONFLICT (id) DO NOTHING", sql)


class TestInitEnv(unittest.TestCase):
    def setUp(self) -> None:
        self.work_dir = ROOT / ".work" / "test_env"
        shutil.rmtree(self.work_dir, ignore_errors=True)
        self.work_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.work_dir, ignore_errors=True)

    def test_secrets_and_idempotency(self) -> None:
        env_path = self.work_dir / ".env"
        init_env_file(ROOT / ".env.example", env_path)
        parsed_first = parse_env_lines(env_path.read_text(encoding="utf-8"))

        for required_secret in (
            "PG_ADMIN_PASSWORD",
            "CDC_PASSWORD",
            "INGEST_DB_PASSWORD",
            "APP_DB_PASSWORD",
            "JWT_SECRET",
            "PIPELINE_TOKEN",
            "QDRANT_API_KEY",
            "LITELLM_MASTER_KEY",
        ):
            self.assertGreaterEqual(len(parsed_first[required_secret]), 24)

        fernet_bytes = base64.urlsafe_b64decode(parsed_first["AIRFLOW_FERNET_KEY"])
        self.assertEqual(len(fernet_bytes), 32)
        self.assertEqual(parsed_first.get("LLM_API_KEY", ""), "")
        self.assertEqual(parsed_first["LLM_MODEL"], "openrouter/openai/gpt-4o-mini")

        # Re-running must preserve existing secrets
        init_env_file(ROOT / ".env.example", env_path)
        parsed_second = parse_env_lines(env_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed_first, parsed_second)


class TestCdcEnvelopeAndContracts(unittest.TestCase):
    def test_invalid_timestamps_are_quarantined_without_raising(self) -> None:
        for timestamp in ("invalid", {}, [], True, 1.5, float("inf"), -1, 2**63):
            for field in ("source", "envelope"):
                with self.subTest(timestamp=timestamp, field=field):
                    event = {"op": "c", "after": {"id": "C-1001"}}
                    if field == "source":
                        event["source"] = {"ts_ms": timestamp}
                    else:
                        event["ts_ms"] = timestamp
                    status, reason = validate_cdc_envelope("vin.crm.accounts", {"id": "C-1001"}, event)
                    self.assertEqual(status, "invalid")
                    self.assertIn("timestamp", reason)

    def test_missing_and_numeric_string_timestamps_remain_supported(self) -> None:
        for source in ({}, {"ts_ms": "1700000000000"}, {"ts_ms": 0}):
            with self.subTest(source=source):
                status, row = validate_cdc_envelope("vin.crm.accounts", {"id": "C-1001"}, {
                    "op": "c", "after": {"id": "C-1001"}, "source": source,
                })
                self.assertEqual(status, "valid")
                self.assertIsInstance(row["source_ms"], int)
                if source:
                    self.assertEqual(row["source_ms"], int(source["ts_ms"]))

    def test_validate_cdc_envelope(self) -> None:
        status, payload = validate_cdc_envelope("vin.crm.accounts", {"id": "C-1001"}, None)
        self.assertEqual(status, "tombstone")
        self.assertIsNone(payload)

        status, payload = validate_cdc_envelope(
            "vin.crm.accounts",
            {"id": "C-1001"},
            {"op": "u", "after": {"id": "C-1001", "credit_vnd": 100000000}, "source": {"ts_ms": 1700000}},
        )
        self.assertEqual(status, "valid")
        assert isinstance(payload, dict)
        self.assertEqual(payload["key_id"], "C-1001")
        self.assertEqual(payload["source_ms"], 1700000)

        status, payload = validate_cdc_envelope(
            "vin.crm.accounts",
            {"id": "C-1001"},
            {"op": "d", "before": {"id": "C-1001"}, "after": None, "source": {"ts_ms": 1700001}},
        )
        self.assertEqual(status, "valid")

        status, _ = validate_cdc_envelope(
            "vin.crm.accounts",
            {"id": "BAD-1"},
            {"op": "c", "after": {"id": "BAD-1"}},
        )
        self.assertEqual(status, "invalid")

        status, _ = validate_cdc_envelope(
            "vin.erp.orders",
            {"id": "O-10001"},
            {"op": "x", "after": {"id": "O-10001"}},
        )
        self.assertEqual(status, "invalid")

    def test_contract_files_have_required_checks(self) -> None:
        silver_yaml = (ROOT / "services" / "pipeline" / "contracts" / "silver_contract.yaml").read_text(
            encoding="utf-8"
        )
        checks = re.findall(r"^\s*-\s+name:\s+([a-z0-9_]+)", silver_yaml, flags=re.MULTILINE)
        self.assertGreaterEqual(len(checks), 15)
        self.assertIn("accounts_credit_segment_cap", checks)
        self.assertIn("orders_account_fk_exists", checks)

        docs_yaml = (ROOT / "services" / "pipeline" / "contracts" / "docs_contract.yaml").read_text(
            encoding="utf-8"
        )
        doc_checks = re.findall(r"^\s*-\s+name:\s+([a-z0-9_]+)", docs_yaml, flags=re.MULTILINE)
        self.assertGreaterEqual(len(doc_checks), 5)

    def test_python_files_compile(self) -> None:
        py_files = [
            *ROOT.glob("data/*.py"),
            *ROOT.glob("dags/*.py"),
            *ROOT.glob("scripts/*.py"),
            *ROOT.glob("services/pipeline/app/*.py"),
            *ROOT.glob("tests/**/*.py"),
        ]
        self.assertGreater(len(py_files), 10)
        tmp_pyc = os.path.join(tempfile.gettempdir(), "vin_day28_check.pyc")
        for path in py_files:
            py_compile.compile(str(path), cfile=tmp_pyc, doraise=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
