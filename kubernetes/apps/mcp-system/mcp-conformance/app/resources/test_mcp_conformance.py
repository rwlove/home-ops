"""Tests for mcp_conformance.py's Check D (strict 2025 client).

Run from this directory: python3 -m unittest test_mcp_conformance

Regression case: home-ops#15717. On a 2025-06-18 session the broker served
github_get_me with the outputSchema from its 2026 listing, while github-mcp v2
returns no structuredContent on 2025. A TypeScript-SDK client then threw on
every such call, though a plain "did the call succeed" probe stayed green.
Fixed upstream in Kuadrant/mcp-gateway#1695 (v1.2.0).
"""
import json
import os
import unittest
from unittest import mock

os.environ.setdefault("BROKER_HOST", "broker.invalid")
os.environ.setdefault("AUTH_TOKEN_URL", "https://auth.invalid/token")

import mcp_conformance as m  # noqa: E402

SCHEMA = {"type": "object", "properties": {"login": {"type": "string"}}, "required": ["login"]}
PROFILES = [
    {"name": "kagent", "path": "/mcp/stateful", "virtualserver": "mcp-system/kagent"},
    {"name": "laptop", "path": "/mcp/stateful", "virtualserver": "mcp-system/laptop"},
]
BACKENDS = [
    {"registration": "github-tools", "prefix": "github_", "canary": {"tool": "github_get_me", "args": {}}},
    {"registration": "flux-tools", "prefix": "flux_", "canary": {"tool": "flux_get_flux_instance", "args": {}}},
    {"registration": "notify-tools", "prefix": "notify_", "canary": None},
]


class StructuredOutputProblem(unittest.TestCase):
    def test_no_schema_needs_nothing(self):
        self.assertIsNone(m.structured_output_problem({"name": "t"}, {"content": []}))

    def test_schema_without_structured_content(self):
        p = m.structured_output_problem({"outputSchema": SCHEMA}, {"content": [{"type": "text"}]})
        self.assertIn("no structuredContent", p)

    def test_structured_content_not_an_object(self):
        p = m.structured_output_problem({"outputSchema": SCHEMA}, {"structuredContent": ["x"]})
        self.assertIn("not a JSON object", p)

    def test_missing_required_field(self):
        p = m.structured_output_problem({"outputSchema": SCHEMA}, {"structuredContent": {"id": 1}})
        self.assertIn("login", p)

    def test_conforming(self):
        self.assertIsNone(m.structured_output_problem(
            {"outputSchema": SCHEMA}, {"structuredContent": {"login": "x"}}))


class CheckD(unittest.TestCase):
    def setUp(self):
        for target in ("time.sleep", "mcp_conformance.close_session", "mcp_conformance.log"):
            p = mock.patch(target)
            p.start()
            self.addCleanup(p.stop)

    def run_check(self, tools, results, negotiated="2025-06-18"):
        """results: tool -> list of call_tool_result return values, consumed in order."""
        calls = []
        sessions = []

        def fake_open(token, path, vs, version):
            sessions.append((vs, version))
            return "sid-%d" % len(sessions), tools, None, negotiated

        def fake_call(token, path, vs, sid, tool, args, version=None):
            calls.append((tool, version))
            return results[tool].pop(0)

        with mock.patch.object(m, "open_session", side_effect=fake_open), \
                mock.patch.object(m, "call_tool_result", side_effect=fake_call):
            findings = m.check_d_strict_client("tok", PROFILES, BACKENDS)
        return findings, calls, sessions

    def test_15717_regression_is_reported(self):
        tools = [{"name": "github_get_me", "outputSchema": SCHEMA}]
        bare = (True, 0.1, None, {"content": [{"type": "text", "text": "{}"}]})
        findings, calls, sessions = self.run_check(tools, {"github_get_me": [bare, bare]})
        self.assertEqual(len(findings), 1)
        self.assertIn("GITHUB TOOLS BREAK STRICT MCP CLIENTS", findings[0])
        self.assertIn("no structuredContent", findings[0])
        self.assertEqual(calls, [("github_get_me", "2025-06-18")] * 2)
        self.assertTrue(all(s == ("mcp-system/laptop", "2025-06-18") for s in sessions))
        self.assertEqual(len(sessions), 2, "the confirm must run on a fresh session")

    def test_transient_mismatch_is_not_reported(self):
        tools = [{"name": "github_get_me", "outputSchema": SCHEMA}]
        bare = (True, 0.1, None, {"content": []})
        good = (True, 0.1, None, {"structuredContent": {"login": "x"}})
        findings, _, _ = self.run_check(tools, {"github_get_me": [bare, good]})
        self.assertEqual(findings, [])

    def test_tools_without_schema_are_not_called(self):
        tools = [{"name": "github_get_me"}, {"name": "flux_get_flux_instance"}]
        findings, calls, _ = self.run_check(tools, {})
        self.assertEqual((findings, calls), ([], []))

    def test_failed_call_is_left_to_check_b(self):
        tools = [{"name": "github_get_me", "outputSchema": SCHEMA}]
        findings, _, _ = self.run_check(
            tools, {"github_get_me": [(False, 0.1, "http-error 503: x", None)]})
        self.assertEqual(findings, [])

    def test_conforming_call_passes(self):
        tools = [{"name": "github_get_me", "outputSchema": SCHEMA}]
        good = (True, 0.1, None, {"structuredContent": {"login": "x"}})
        findings, calls, _ = self.run_check(tools, {"github_get_me": [good]})
        self.assertEqual((findings, len(calls)), ([], 1))

    def test_broker_refusing_2025_is_reported(self):
        tools = [{"name": "github_get_me", "outputSchema": SCHEMA}]
        findings, calls, _ = self.run_check(tools, {}, negotiated="2026-07-28")
        self.assertEqual(len(findings), 1)
        self.assertIn("NO LONGER SPEAKS MCP 2025-06-18", findings[0])
        self.assertEqual(calls, [])


class OpenSession(unittest.TestCase):
    def test_strict_session_sends_version_and_header(self):
        posts = []

        def fake_post(url, headers, payload, timeout):
            posts.append((dict(headers), payload))
            if payload["method"] == "initialize":
                return {"result": {"protocolVersion": "2025-06-18"}}, {"mcp-session-id": "s1"}, 0.1, None
            return {"result": {"tools": [{"name": "a"}]}}, {}, 0.1, None

        with mock.patch.object(m, "_post", side_effect=fake_post):
            sid, tools, err, negotiated = m.open_session("tok", "/mcp/stateful", "mcp-system/laptop", "2025-06-18")
        self.assertEqual((sid, err, negotiated), ("s1", None, "2025-06-18"))
        self.assertEqual(posts[0][1]["params"]["protocolVersion"], "2025-06-18")
        self.assertEqual(posts[1][0].get("MCP-Protocol-Version"), "2025-06-18")

    def test_default_session_is_unchanged(self):
        posts = []

        def fake_post(url, headers, payload, timeout):
            posts.append((dict(headers), payload))
            if payload["method"] == "initialize":
                return {"result": {}}, {"mcp-session-id": "s1"}, 0.1, None
            return {"result": {"tools": [{"name": "a"}]}}, {}, 0.1, None

        with mock.patch.object(m, "_post", side_effect=fake_post):
            sid, tools, err = m.mcp_session("tok", "/mcp", None)
        self.assertEqual((sid, err), ("s1", None))
        self.assertEqual(posts[0][1]["params"]["protocolVersion"], m.PROTOCOL_VERSION)
        self.assertNotIn("MCP-Protocol-Version", posts[1][0])
        self.assertEqual(json.dumps(tools), json.dumps([{"name": "a"}]))


if __name__ == "__main__":
    unittest.main()
