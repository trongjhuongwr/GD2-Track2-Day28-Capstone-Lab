"""Exercise malformed MCP requests without databases or network calls."""

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "services"))
from shared.auth import issue_token  # noqa: E402
from shared.mcp_server import ToolDef, create_mcp_app  # noqa: E402


class TestMcpRequests(unittest.TestCase):
    def setUp(self) -> None:
        secret = "test-mcp-secret-at-least-32-characters"
        env = patch.dict(os.environ, {"JWT_SECRET": secret})
        env.start()
        self.addCleanup(env.stop)
        self.handler = Mock(return_value={"records": []})
        app = create_mcp_app("test-data", [ToolDef("read_crm", "Read CRM", {}, self.handler)])
        self.client = TestClient(app, raise_server_exceptions=False)
        self.headers = {"Authorization": "Bearer " + issue_token("viewer", "viewer", secret)}

    def test_invalid_request_shapes_return_protocol_errors(self) -> None:
        for body in ([], None, 42, "request", {},
                     {"jsonrpc": "1.0", "method": "tools/list"},
                     {"jsonrpc": "2.0", "method": ["tools/list"]}):
            with self.subTest(body=body):
                response = self.client.post("/mcp", content=json.dumps(body), headers=self.headers)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"]["code"], -32600)
        self.handler.assert_not_called()

    def test_invalid_params_and_arguments_never_reach_handler(self) -> None:
        for params in ([], "bad", 42, {"name": "read_crm", "arguments": []},
                       {"name": "read_crm", "arguments": "bad"},
                       {"name": "read_crm", "arguments": False}):
            with self.subTest(params=params):
                response = self.client.post("/mcp", headers=self.headers, json={
                    "jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params,
                })
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["id"], 7)
                self.assertEqual(response.json()["error"]["code"], -32602)
        self.handler.assert_not_called()

    def test_valid_tool_call(self) -> None:
        response = self.client.post("/mcp", headers=self.headers, json={
            "jsonrpc": "2.0", "id": 8, "method": "tools/call",
            "params": {"name": "read_crm", "arguments": {}},
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["result"]["structuredContent"], {"records": []})
        self.handler.assert_called_once()
