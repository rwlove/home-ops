"""Tests for mcp_conformance.py: Check D (strict 2025 client), the registry-based
vanished/fail-open checks, and the edge gate.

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
    {"name": "kagent", "path": "/kagent/mcp/stateful", "virtualserver": "mcp-system/kagent", "vs_header": None},
    {"name": "laptop", "path": "/laptop/mcp/stateful", "virtualserver": "mcp-system/laptop",
     "vs_header": "mcp-system/laptop"},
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


REGS = [
    {"registration": "health-tools", "prefix": "health_"},
    {"registration": "healthrw-tools", "prefix": "health_rw_"},
    {"registration": "github-tools", "prefix": "github_"},
    {"registration": "unlisted-tools", "prefix": "unlisted_"},
]


class VanishedBackends(unittest.TestCase):
    def test_backend_missing_from_every_catalog_is_reported(self):
        out = m.vanished_backends({"health_bp", "health_rw_weight"}, REGS, ["github_get_me", "health_bp"])
        self.assertEqual([r["registration"] for r in out], ["github-tools"])

    def test_longer_prefix_does_not_mask_a_vanished_shorter_one(self):
        out = m.vanished_backends({"health_rw_weight"}, REGS, ["health_bp", "health_rw_weight"])
        self.assertEqual([r["registration"] for r in out], ["health-tools"])

    def test_registration_no_virtual_server_lists_is_unobservable(self):
        out = m.vanished_backends({"github_get_me"}, REGS, ["github_get_me"])
        self.assertEqual(out, [])

    def test_all_present(self):
        out = m.vanished_backends({"github_get_me", "health_bp"}, REGS, ["github_get_me", "health_bp"])
        self.assertEqual(out, [])


class FailOpen(unittest.TestCase):
    PROFILES = [
        {"name": "kagent", "virtualserver": "mcp-system/kagent"},
        {"name": "open-webui", "virtualserver": "mcp-system/openwebui"},
    ]

    def test_scoped_set_is_fine(self):
        f = m.virtualserver_fail_open_findings(
            {"kagent": 200, "open-webui": 70}, self.PROFILES,
            {"mcp-system/kagent": ["t"] * 206, "mcp-system/openwebui": ["t"] * 70})
        self.assertEqual(f, [])

    def test_more_tools_than_declared_is_reported(self):
        f = m.virtualserver_fail_open_findings(
            {"kagent": 200, "open-webui": 940}, self.PROFILES,
            {"mcp-system/kagent": ["t"] * 206, "mcp-system/openwebui": ["t"] * 70})
        self.assertEqual(len(f), 1)
        self.assertIn("OPEN WEBUI CHATS", f[0])
        self.assertIn("declares only 70", f[0])

    def test_unknown_virtual_server_is_reported(self):
        f = m.virtualserver_fail_open_findings({"kagent": 940}, self.PROFILES[:1], {"mcp-system/laptop": []})
        self.assertEqual(len(f), 1)
        self.assertIn("does not exist", f[0])

    def test_k8s_read_failure_skips_the_check(self):
        self.assertEqual(m.virtualserver_fail_open_findings({"kagent": 940}, self.PROFILES, None), [])


class EdgeGate(unittest.TestCase):
    GATE = {
        "path": "/mcp", "expect_status": 404,
        "cases": [
            {"name": "no header", "values": []},
            {"name": "two lines", "values": ["mcp-system/kagent", "mcp-system/laptop"]},
        ],
    }

    def setUp(self):
        p = mock.patch("mcp_conformance.log")
        p.start()
        self.addCleanup(p.stop)

    def test_all_refused_is_silent(self):
        probe = mock.Mock(return_value=(404, None))
        self.assertEqual(m.edge_gate_findings("tok", self.GATE, probe, sleep=lambda s: None), [])
        self.assertEqual(probe.call_count, 2)

    def test_open_gate_is_reported_after_a_confirm(self):
        answers = {"no header": 200}
        probe = mock.Mock(side_effect=lambda tok, path, values: (answers.get("no header", 404) if not values else 404, None))
        f = m.edge_gate_findings("tok", self.GATE, probe, sleep=lambda s: None)
        self.assertEqual(len(f), 1)
        self.assertIn("NOT HOLDING", f[0])
        self.assertIn("no header: HTTP 200", f[0])
        self.assertNotIn("two lines", f[0])
        self.assertEqual(probe.call_count, 3, "2 cases + 1 confirm of the failing case only")

    def test_transient_failure_is_not_reported(self):
        seq = iter([(503, None), (404, None), (404, None)])
        f = m.edge_gate_findings("tok", self.GATE, lambda *a: next(seq), sleep=lambda s: None)
        self.assertEqual(f, [])

    def test_transport_error_is_reported(self):
        f = m.edge_gate_findings("tok", self.GATE, lambda *a: (None, "timeout"), sleep=lambda s: None)
        self.assertEqual(len(f), 1)
        self.assertIn("no response (timeout)", f[0])

    def test_no_gate_in_manifest_is_a_noop(self):
        self.assertEqual(m.edge_gate_findings("tok", None), [])

    def test_probe_sends_one_header_line_per_value(self):
        lines = []

        class FakeConn:
            def __init__(self, *a, **k): pass
            def putrequest(self, *a, **k): lines.append(("req", a))
            def putheader(self, k, v): lines.append((k, v))
            def endheaders(self, body): pass
            def getresponse(self):
                r = mock.Mock(status=404)
                r.read.return_value = b""
                return r
            def close(self): pass

        with mock.patch.object(m.http.client, "HTTPSConnection", FakeConn):
            status, err = m.edge_probe("tok", "/mcp", ["mcp-system/kagent", "mcp-system/laptop"])
        self.assertEqual((status, err), (404, None))
        self.assertEqual([v for k, v in lines if k == "X-Mcp-Virtualserver"],
                         ["mcp-system/kagent", "mcp-system/laptop"])
        self.assertEqual(lines[0], ("req", ("POST", "/mcp")))

    def test_two_line_cases_expect_the_first_valid_set(self):
        gate = {"path": "/mcp", "expect_status": 404, "cases": [
            {"name": "valid then unknown", "values": ["mcp-system/kagent", "mcp-system/x"],
             "expect_vs": "mcp-system/kagent"}]}
        kw = dict(sleep=lambda s: None, vs_counts={"mcp-system/kagent": 206}, floor=1266)
        ok = mock.Mock(return_value=(200, 206, None))
        self.assertEqual(m.edge_gate_findings("tok", gate, tools_probe=ok, **kw), [])
        for got, text in [((200, 1266, None), "1266 tools, expected"),
                          ((200, 600, None), "600 tools, expected"),
                          ((404, None, None), "HTTP 404"),
                          ((200, None, None), "no tool list"),
                          ((None, None, "boom"), "no response (boom)")]:
            f = m.edge_gate_findings("tok", gate, tools_probe=lambda *a, got=got: got, **kw)
            self.assertEqual(len(f), 1, got)
            self.assertIn(text, f[0])

    def test_two_line_case_must_be_below_the_catalog(self):
        gate = {"path": "/mcp", "cases": [{"name": "c", "values": ["a", "b"], "expect_vs": "mcp-system/kagent"}]}
        f = m.edge_gate_failures("tok", gate, vs_counts={}, floor=206, tools_probe=lambda *a: (200, 206, None))
        self.assertIn("not fewer than", f[0][1])
        self.assertEqual(m.edge_gate_failures("tok", gate, vs_counts={}, floor=0,
                                              tools_probe=lambda *a: (200, 206, None)), [])

    def test_tools_probe_sends_header_lines_and_counts(self):
        sent = []

        class FakeConn:
            def __init__(self, *a, **k): self.h = []; self.m = None
            def putrequest(self, method, path, **k): self.m = method
            def putheader(self, k, v): self.h.append((k, v))
            def endheaders(self, body):
                self.body = body
            def getresponse(self):
                sent.append((self.m, list(self.h)))
                r = mock.Mock(status=200)
                if self.m == "DELETE":
                    r.read.return_value = b""
                    r.getheaders.return_value = []
                elif b"initialize" in self.body:
                    r.read.return_value = b'{"result": {}}'
                    r.getheaders.return_value = [("Mcp-Session-Id", "s1")]
                else:
                    r.read.return_value = b'data: {"result": {"tools": [{"name": "a"}, {"name": "b"}]}}'
                    r.getheaders.return_value = []
                return r
            def close(self): pass

        with mock.patch.object(m.http.client, "HTTPSConnection", FakeConn):
            self.assertEqual(m.edge_probe_tools("tok", "/mcp", ["mcp-system/kagent", ""]), (200, 2, None))
        self.assertEqual([x[0] for x in sent], ["POST", "POST", "DELETE"])
        for _, hdrs in sent:
            self.assertEqual([v for k, v in hdrs if k == "X-Mcp-Virtualserver"], ["mcp-system/kagent", ""])
        self.assertIn(("Mcp-Session-Id", "s1"), sent[1][1])

    def test_tools_probe_refused_status(self):
        class FakeConn:
            def __init__(self, *a, **k): pass
            def putrequest(self, *a, **k): pass
            def putheader(self, k, v): pass
            def endheaders(self, body): pass
            def getresponse(self):
                r = mock.Mock(status=404)
                r.read.return_value = b""
                r.getheaders.return_value = []
                return r
            def close(self): pass

        with mock.patch.object(m.http.client, "HTTPSConnection", FakeConn):
            self.assertEqual(m.edge_probe_tools("tok", "/mcp", ["x"]), (404, None, None))

    def test_removed_general_route_stays_gone(self):
        """Stage 2 step 7 removed the general route: /mcp and /mcp/stateful with a
        valid token and a valid header must 404, and no gate may still expect the
        general route's allowlist behaviour."""
        gates = load_manifest()["edge_gates"]
        self.assertNotIn("mcp-gateway-internal", [g.get("route") for g in gates])
        gone = [g for g in gates if g["path"] == "/mcp"]
        self.assertEqual(len(gone), 1)
        gate = gone[0]
        self.assertEqual(gate["expect_status"], 404)
        self.assertTrue(gate.get("look"))
        paths = {c.get("path", gate["path"]) for c in gate["cases"]}
        self.assertEqual(paths, {"/mcp", "/mcp/stateful"})
        for c in gate["cases"]:
            self.assertNotIn("expect_vs", c)
            self.assertNotIn("auth", c, "must use the probe's valid token, or a 401 would mask a live route")
        self.assertTrue(any(c["values"] == ["mcp-system/kagent"] for c in gate["cases"]))

    def test_gate_report_uses_its_own_where_to_look(self):
        gate = {"route": "(none)", "look": "LOOK-HERE", "path": "/mcp", "expect_status": 404,
                "cases": [{"name": "c", "values": ["mcp-system/kagent"]}]}
        with mock.patch("mcp_conformance.log"):
            f = m.edge_gate_findings("tok", gate, lambda *a: (200, None), sleep=lambda s: None)
        self.assertEqual(len(f), 1)
        self.assertIn("LOOK-HERE", f[0])
        self.assertIn("c: HTTP 200", f[0])

    def test_every_consumer_route_has_a_complete_gate(self):
        """Each per-consumer route: a spoofed header and two header lines that must
        list exactly the route's own set, a path outside its prefix that must 404,
        and a request without a token that must 401."""
        manifest = load_manifest()
        gates = {g["path"]: g for g in manifest["edge_gates"]}
        for profile in manifest["consumer_profiles"]:
            gate = gates.get(profile["path"])
            self.assertIsNotNone(gate, "no edge gate for %s's route" % profile["name"])
            own = profile["virtualserver"]
            spoofs = [c for c in gate["cases"] if c.get("expect_vs")]
            self.assertTrue(spoofs)
            for c in spoofs:
                self.assertEqual(c["expect_vs"], own, c["name"])
                self.assertNotIn("auth", c)
                self.assertTrue(any(v and v != own for v in c["values"]),
                                "%s: a spoof case must send some other value" % c["name"])
            self.assertTrue(any(len(c["values"]) == 2 for c in spoofs), "no two-line case")
            wrong = [c for c in gate["cases"] if c.get("path") and c.get("expect_status") == 404]
            self.assertTrue(wrong, "no wrong-path case")
            prefix = profile["path"].rsplit("/mcp", 1)[0] + "/mcp"
            for c in wrong:
                self.assertFalse(c["path"] == prefix or c["path"].startswith(prefix + "/"),
                                 "%s is inside the route's prefix" % c["path"])
            self.assertIn(("none", 401), [(c.get("auth"), c.get("expect_status")) for c in gate["cases"]])

    def test_profiles_dial_their_own_routes(self):
        profiles = {p["name"]: p for p in load_manifest()["consumer_profiles"]}
        self.assertEqual(profiles["kagent"]["path"], "/kagent/mcp/stateful")
        self.assertEqual(profiles["laptop"]["path"], "/laptop/mcp/stateful")
        self.assertEqual(profiles["open-webui"]["path"], "/openwebui/mcp")
        for p in profiles.values():
            self.assertNotEqual(p["path"].split("/")[1], "mcp", "%s still uses the general route" % p["name"])
            self.assertIn("vs_header", p)


def load_manifest():
    path = os.path.join(os.path.dirname(__file__), "canary-tools.yaml")
    with open(path) as f:
        return json.load(f)


class PerRouteGate(unittest.TestCase):
    GATE = {
        "route": "mcp-gateway-kagent", "path": "/kagent/mcp/stateful",
        "cases": [
            {"name": "spoof", "values": ["mcp-system/laptop"], "expect_vs": "mcp-system/kagent"},
            {"name": "wrong path", "path": "/kagent/mcpx", "values": [], "expect_status": 404},
            {"name": "no token", "auth": "none", "values": [], "expect_status": 401},
            {"name": "invalid token", "auth": "invalid", "values": [], "expect_status": 401},
        ],
    }
    COUNTS = {"mcp-system/kagent": 206, "mcp-system/laptop": 600}

    def setUp(self):
        p = mock.patch("mcp_conformance.log")
        p.start()
        self.addCleanup(p.stop)

    def answers(self, spoof_count=206):
        seen = []

        def probe(tok, path, values):
            seen.append((tok, path))
            if path == "/kagent/mcpx":
                return 404, None
            return (401, None) if tok in (None, m.INVALID_TOKEN) else (200, None)

        def tools(tok, path, values):
            seen.append((tok, path))
            return 200, spoof_count, None
        return seen, probe, tools

    def test_holding_route_is_silent(self):
        seen, probe, tools = self.answers()
        f = m.edge_gate_findings("tok", self.GATE, probe, sleep=lambda s: None,
                                 vs_counts=self.COUNTS, floor=650, tools_probe=tools)
        self.assertEqual(f, [])
        self.assertEqual(seen, [("tok", "/kagent/mcp/stateful"), ("tok", "/kagent/mcpx"),
                                (None, "/kagent/mcp/stateful"), (m.INVALID_TOKEN, "/kagent/mcp/stateful")])

    def test_spoofed_header_honoured_is_reported_with_the_route(self):
        _, probe, tools = self.answers(spoof_count=600)
        f = m.edge_gate_findings("tok", self.GATE, probe, sleep=lambda s: None,
                                 vs_counts=self.COUNTS, floor=650, tools_probe=tools)
        self.assertEqual(len(f), 1)
        self.assertIn("(mcp-gateway-kagent)", f[0])
        self.assertIn("spoof: 600 tools, expected mcp-system/kagent's 206", f[0])

    def test_detached_security_policy_is_reported(self):
        def probe(tok, path, values):
            return (404, None) if path == "/kagent/mcpx" else (200, None)
        f = m.edge_gate_findings("tok", self.GATE, probe, sleep=lambda s: None,
                                 vs_counts=self.COUNTS, tools_probe=lambda *a: (200, 206, None))
        self.assertEqual(len(f), 1)
        self.assertIn("no token: HTTP 200", f[0])
        self.assertIn("invalid token: HTTP 200", f[0])

    def test_floor_does_not_apply_when_the_route_count_is_known(self):
        """The laptop set can equal the union of the probed catalogs; an exact
        match to Check A's count is the bound that matters then."""
        gate = {"path": "/laptop/mcp/stateful",
                "cases": [{"name": "spoof", "values": ["mcp-system/kagent"], "expect_vs": "mcp-system/laptop"}]}
        self.assertEqual(m.edge_gate_failures("tok", gate, vs_counts={"mcp-system/laptop": 600}, floor=600,
                                              tools_probe=lambda *a: (200, 600, None)), [])

    def test_probe_without_token_sends_no_authorization(self):
        lines = []

        class FakeResp:
            status = 401
            def read(self, n=None): return b""

        class FakeConn:
            def __init__(self, *a, **k): pass
            def putrequest(self, *a, **k): pass
            def putheader(self, k, v): lines.append(k)
            def endheaders(self, body): pass
            def getresponse(self): return FakeResp()
            def close(self): pass

        with mock.patch.object(m.http.client, "HTTPSConnection", FakeConn):
            self.assertEqual(m.edge_probe(None, "/kagent/mcp/stateful", []), (401, None))
        self.assertNotIn("Authorization", lines)


class SentHeader(unittest.TestCase):
    def test_profile_sends_only_its_client_header(self):
        self.assertIsNone(m.sent_header(PROFILES[0]))
        self.assertEqual(m.sent_header(PROFILES[1]), "mcp-system/laptop")

    def test_confirm_retry_sends_the_client_header_not_the_expected_set(self):
        opened = []
        with mock.patch.object(m, "mcp_session", side_effect=lambda t, p, vs: opened.append((p, vs)) or ("s", [], None)), \
                mock.patch.object(m, "call_tool", return_value=(True, 0.1, None)), \
                mock.patch.object(m, "close_session"), mock.patch.object(m, "log"), \
                mock.patch.object(m.time, "sleep"), mock.patch.object(m, "_confirm_budget", [1]):
            m.confirm_retry("tok", PROFILES[0], "x", {}, "first")
        self.assertEqual(opened, [("/kagent/mcp/stateful", None)])


class K8sGetRetry(unittest.TestCase):
    """A throttled (429) or 5xx API read is retried; other errors are not."""

    def _run(self, errors):
        import io
        import urllib.error
        calls = []

        def fake_urlopen(req, timeout=None, context=None):
            calls.append(1)
            if errors:
                code = errors.pop(0)
                raise urllib.error.HTTPError(req.full_url, code, "x", {"Retry-After": "1"}, None)
            return io.BytesIO(b'{"items": []}')

        with mock.patch("builtins.open", mock.mock_open(read_data="tok")), \
                mock.patch.object(m.ssl, "create_default_context"), \
                mock.patch.object(m.urllib.request, "urlopen", side_effect=fake_urlopen), \
                mock.patch.object(m.time, "sleep") as sleep:
            return m.k8s_get("/x"), len(calls), sleep

    def test_429_then_success(self):
        got, n, sleep = self._run([429])
        self.assertEqual((got, n), ({"items": []}, 2))
        sleep.assert_called_once_with(1.0)

    def test_gives_up_after_retries(self):
        import urllib.error
        with self.assertRaises(urllib.error.HTTPError):
            self._run([429, 503, 429])

    def test_403_is_not_retried(self):
        import urllib.error
        with self.assertRaises(urllib.error.HTTPError):
            self._run([403])


if __name__ == "__main__":
    unittest.main()
