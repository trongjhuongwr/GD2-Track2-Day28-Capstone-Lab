"""Regression tests for Agent API approval enforcement (no external services)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "agent-api"))

import main as agent_api  # noqa: E402
from auth import UserClaims  # noqa: E402


class TestDirectToolApproval(unittest.TestCase):
    def setUp(self) -> None:
        # Do not start lifespan: these routes need neither Postgres nor a model.
        self.client = TestClient(agent_api.app)
        self.addCleanup(agent_api.app.dependency_overrides.clear)

    def as_role(self, role: str) -> None:
        agent_api.app.dependency_overrides[agent_api.get_current_user] = (
            lambda: UserClaims(sub=role, role=role, token="test-token")
        )

    def test_direct_write_requires_chat_approval_for_every_role(self) -> None:
        with patch.object(agent_api, "call_mcp_tool", new_callable=AsyncMock) as call:
            for role in ("viewer", "analyst", "admin"):
                self.as_role(role)
                for tool in ("create_credit_request", "mcp_actions-create_credit_request"):
                    with self.subTest(role=role, tool=tool):
                        response = self.client.post("/tools/call", json={"tool": tool, "args": {
                            "account_id": "C-1001", "requested_vnd": 1000000,
                            "reason": "test", "idempotency_key": "test-approval-123",
                        }})
                        self.assertEqual(response.status_code, 403)
            call.assert_not_awaited()

    def test_read_tool_still_works(self) -> None:
        self.as_role("viewer")
        with patch.object(agent_api, "call_mcp_tool", new_callable=AsyncMock,
                          return_value={"records": []}) as call:
            response = self.client.post("/tools/call", json={"tool": "read_crm", "args": {}})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["result"], {"records": []})
        call.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
