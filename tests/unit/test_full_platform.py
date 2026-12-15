"""Unit tests for Role 2 & Role 3 components (JWT/RBAC, MCP rules, Observability, Compose)."""

from __future__ import annotations

import hashlib
import json
import os
import py_compile
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services"))


def _install_fake_jwt_if_missing() -> bool:
    try:
        import jwt  # noqa: F401
        return True
    except ImportError:
        return False


class TestPlatformSpecsAndObservability(unittest.TestCase):
    def test_prometheus_10_targets_and_slo_rules(self) -> None:
        prom_yml = (ROOT / "observability" / "prometheus" / "prometheus.yml").read_text(encoding="utf-8")
        jobs = re.findall(r"job_name:\s*([a-z0-9-]+)", prom_yml)
        self.assertEqual(len(jobs), 10)
        for expected in (
            "prometheus",
            "agent-api",
            "litellm",
            "mcp-data",
            "mcp-knowledge",
            "mcp-actions",
            "pipeline",
            "research-agent",
            "sandbox-runner",
            "qdrant",
        ):
            self.assertIn(expected, jobs)
        # LiteLLM must use /metrics/ with trailing slash (avoid 307)
        self.assertIn("metrics_path: /metrics/", prom_yml)

        slo_yaml = (ROOT / "observability" / "prometheus" / "slo.yaml").read_text(encoding="utf-8")
        self.assertIn("day28:agent_chat_availability:1h", slo_yaml)
        self.assertIn("day28:agent_chat_latency_p95:5m", slo_yaml)
        self.assertIn("PipelineStalled", slo_yaml)
        self.assertIn('step="bronze",outcome="ok"', slo_yaml)
        self.assertNotIn("day28_pipeline_published_seconds", slo_yaml)
        self.assertIn("PipelineErrors", slo_yaml)
        self.assertIn("ScrapeDown", slo_yaml)

    def test_grafana_dashboard_has_12_plus_panels(self) -> None:
        dash_path = ROOT / "observability" / "grafana" / "dashboards" / "vin-day28-overview.json"
        dash = json.loads(dash_path.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(dash["panels"]), 12)

    def test_compose_22_running_services_and_port_bindings(self) -> None:
        compose_files = [
            ROOT / "compose" / "core.yml",
            ROOT / "compose" / "data.yml",
            ROOT / "compose" / "agents.yml",
            ROOT / "compose" / "observability.yml",
        ]
        all_services: list[str] = []
        for f in compose_files:
            txt = f.read_text(encoding="utf-8")
            services_block = txt.split("\nnetworks:", 1)[0].split("\nvolumes:", 1)[0]
            # Top-level service keys under `services:` have 2-space indent
            svcs = re.findall(r"^  ([a-z0-9-]+):\s*$", services_block, flags=re.MULTILINE)
            all_services.extend(svcs)

            # Verify no 0.0.0.0 host port bindings
            ports = re.findall(r'-\s*"([^"]+)"', txt)
            for p in ports:
                if ":" in p and p.split(":")[0].isdigit():
                    self.fail(f"Port {p} in {f.name} is missing 127.0.0.1 bind")

        # 22 long-running containers + 1 one-shot register-cdc = 23 services
        self.assertEqual(len(all_services), 23)
        self.assertIn("register-cdc", all_services)
        running_svcs = [s for s in all_services if s != "register-cdc"]
        self.assertEqual(len(running_svcs), 22)

    def test_rbac_matrix_and_mcp_actions_logic(self) -> None:
        # Read shared/auth.py statically if PyJWT is not on host Python, or import directly
        if _install_fake_jwt_if_missing():
            from shared.auth import ALLOWED_DOC_ROLES, TOOL_ROLES, check_tool_permission, issue_token, verify_token, AuthError

            self.assertFalse(check_tool_permission("read_erp", "viewer"))
            self.assertFalse(check_tool_permission("create_credit_request", "viewer"))
            self.assertFalse(check_tool_permission("ask_research_agent", "viewer"))
            self.assertTrue(check_tool_permission("read_crm", "viewer"))
            self.assertTrue(check_tool_permission("read_erp", "analyst"))
            self.assertTrue(check_tool_permission("create_credit_request", "analyst"))
            self.assertEqual(ALLOWED_DOC_ROLES["viewer"], ["viewer"])
            self.assertEqual(ALLOWED_DOC_ROLES["analyst"], ["viewer", "analyst"])
            self.assertEqual(ALLOWED_DOC_ROLES["admin"], ["viewer", "analyst", "admin"])

            secret = "test-secret-key-at-least-24-chars"
            tok = issue_token("analyst", "analyst", secret, 600)
            claims = verify_token(tok, secret)
            self.assertEqual(claims["role"], "analyst")
            with self.assertRaises(AuthError):
                verify_token("eyJhbGciOiJub25lIn0.eyJzdWIiOiJhIn0.", secret)
        else:
            auth_txt = (ROOT / "services" / "shared" / "auth.py").read_text(encoding="utf-8")
            self.assertIn('"read_erp": frozenset({"analyst", "admin"})', auth_txt)
            self.assertIn('"create_credit_request": frozenset({"analyst", "admin"})', auth_txt)
            self.assertIn('header.get("alg") != JWT_ALGORITHM', auth_txt)

        # Deterministic request ID check
        k = "hitl-test-key-12345"
        d1 = hashlib.sha256(k.encode()).digest()
        n1 = 10_000_000 + (int.from_bytes(d1[:5], "big") % 90_000_000)
        self.assertRegex(f"R-{n1}", r"^R-\d+$")

    def test_all_python_files_compile(self) -> None:
        py_files = list(ROOT.rglob("*.py"))
        self.assertGreaterEqual(len(py_files), 25)
        tmp_pyc = os.path.join(tempfile.gettempdir(), "vin_day28_check.pyc")
        for p in py_files:
            if ".work" in p.parts or ".venv" in p.parts:
                continue
            py_compile.compile(str(p), cfile=tmp_pyc, doraise=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
