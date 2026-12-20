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
                if isinstance(code, Exception):
                    raise code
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

    def test_dns_failure_then_success(self):
        import socket
        import urllib.error
        dns = urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))
        got, n, sleep = self._run([dns])
        self.assertEqual((got, n), ({"items": []}, 2))
        sleep.assert_called_once_with(1)

    def test_dns_failure_gives_up_after_retries(self):
        import socket
        import urllib.error
        dns = lambda: urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))  # noqa: E731
        with self.assertRaises(urllib.error.URLError):
            self._run([dns(), dns(), dns()])


AUTHZ_REGS = [
    {"server": "mcp-system/alpha-tools", "prefix": "alpha_"},
    {"server": "mcp-system/alpharw-tools", "prefix": "alpha_rw_"},
    {"server": "mcp-system/home-tools", "prefix": ""},
]


def tempo_trace(*spans, service=m.GATEWAY_SERVICE):
    """A Tempo /api/traces/<id> body with the given server spans' attributes."""
    return {"batches": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
        "scopeSpans": [{"spans": [
            {"kind": "SPAN_KIND_SERVER",
             "attributes": [{"key": k, "value": {"stringValue": v}} for k, v in sp.items()]}
            for sp in spans] + [{"kind": "SPAN_KIND_CLIENT", "attributes": []}]}],
    }]}


DENIED_KAGENT = {m.DRY_RUN_RESULT_TAG: "denied",
                 m.DRY_RUN_POLICY_TAG: "ns[mcp-system]-policy[mcp-tool-authz-kagent]-rule[3]",
                 "mcp.method": "tools/call"}


def _ts(s):
    return m.calendar.timegm(m.time.strptime(s, "%Y-%m-%dT%H:%M:%SZ"))


def _pod(name, created, deleting=False):
    meta = {"name": name, "creationTimestamp": created}
    if deleting:
        meta["deletionTimestamp"] = "2026-12-15T16:11:09Z"
    return {"metadata": meta}


PAPERLESS_UPSTREAM = {"namespace": "collab", "selector": "app.kubernetes.io/name=paperless"}


class RollingUpstream(unittest.TestCase):
    """2026-12-15: a Renovate paperless-ngx bump recreated paperless-0 at 16:11:10Z
    (Ready 16:15:10Z); the canary failed at ~16:15Z and emailed a routine rollout."""

    def _rolling(self, pods, now, error=None):
        with mock.patch.object(m, "k8s_get", side_effect=error,
                               return_value={"items": pods}) as get, mock.patch.object(m, "log"):
            return m.rolling_upstream(PAPERLESS_UPSTREAM, now=_ts(now)), get

    def test_pod_recreated_by_a_rollout_is_rolling(self):
        out, get = self._rolling([_pod("paperless-0", "2026-12-15T16:11:10Z")], "2026-12-15T16:15:05Z")
        self.assertEqual(len(out), 1)
        self.assertIn("collab/paperless-0", out[0])
        self.assertIn("labelSelector=app.kubernetes.io%2Fname%3Dpaperless", get.call_args[0][0])

    def test_terminating_pod_is_rolling(self):
        out, _ = self._rolling([_pod("paperless-0", "2026-12-01T00:00:00Z", deleting=True)],
                               "2026-12-15T16:11:09Z")
        self.assertEqual(out, ["collab/paperless-0 (terminating)"])

    def test_settled_after_the_window(self):
        out, _ = self._rolling([_pod("paperless-0", "2026-12-15T16:11:10Z")], "2026-12-15T16:31:11Z")
        self.assertEqual(out, [])

    def test_old_pod_is_settled_even_if_failing(self):
        # Gate is pod age, not Ready: a pod crash-looping past the window still reports.
        out, _ = self._rolling([_pod("paperless-0", "2026-12-14T09:00:00Z")], "2026-12-15T16:15:05Z")
        self.assertEqual(out, [])

    def test_no_pods_is_settled(self):
        out, _ = self._rolling([], "2026-12-15T16:15:05Z")
        self.assertEqual(out, [])

    def test_lookup_error_is_settled_so_the_email_still_goes(self):
        out, _ = self._rolling(None, "2026-12-15T16:15:05Z", error=PermissionError("403"))
        self.assertEqual(out, [])


class HoldRollingUpstreams(unittest.TestCase):
    BACKENDS = [
        {"registration": "paperless-tools", "upstream": PAPERLESS_UPSTREAM},
        {"registration": "grocy-tools"},
    ]

    def _failures(self):
        return {
            "paperless-tools": {"tool": "paperless_list_tags", "consumers": ["kagent"], "errors": ["503"]},
            "grocy-tools": {"tool": "grocy_get_chores", "consumers": ["kagent"], "errors": ["503"]},
        }

    def test_rolling_upstream_is_held_others_still_report(self):
        failures = self._failures()
        with mock.patch.object(m, "log") as log:
            m.hold_rolling_upstreams(failures, self.BACKENDS,
                                     rolling=lambda u: ["collab/paperless-0 (created 11:11 EST)"])
        self.assertEqual(list(failures), ["grocy-tools"])
        self.assertIn("HELD paperless", log.call_args[0][0])

    def test_settled_upstream_still_reports(self):
        failures = self._failures()
        with mock.patch.object(m, "log"):
            m.hold_rolling_upstreams(failures, self.BACKENDS, rolling=lambda u: [])
        self.assertEqual(sorted(failures), ["grocy-tools", "paperless-tools"])

    def test_backend_without_upstream_is_never_looked_up(self):
        failures = {"grocy-tools": self._failures()["grocy-tools"]}
        rolling = mock.Mock(return_value=["x"])
        m.hold_rolling_upstreams(failures, self.BACKENDS, rolling=rolling)
        rolling.assert_not_called()
        self.assertEqual(list(failures), ["grocy-tools"])


def _state_cm(state):
    return {"data": {m.STATE_KEY: json.dumps(state)}}


class PreviousRunGate(unittest.TestCase):
    """2026-12-16: Home Assistant restarted itself at 12:59:49 ET (17:59:49Z) inside
    an hours-old pod; the 18:00Z canary failed twice 5s apart while ha_mcp_tools was
    still loading and emailed. It passed two minutes later."""

    NOW = _ts("2026-12-16T18:00:30Z")

    def _failures(self):
        return {
            "ha-tools": {"tool": "ha_list_floors_areas", "consumers": ["laptop"], "errors": ["not registered"]},
            "grocy-tools": {"tool": "grocy_get_chores", "consumers": ["kagent"], "errors": ["503"]},
        }

    def _load(self, cm=None, error=None):
        with mock.patch.object(m, "k8s_get", side_effect=error, return_value=cm), \
                mock.patch.object(m, "log") as log:
            return m.load_previous_failures(self.NOW), log

    def test_previous_run_failures_are_loaded(self):
        prev, _ = self._load(_state_cm({"run": self.NOW - 900, "failing": ["grocy-tools"]}))
        self.assertEqual(prev, ({"grocy-tools"}, self.NOW - 900))

    def test_stale_previous_run_does_not_count(self):
        prev, _ = self._load(_state_cm({"run": self.NOW - m.STATE_MAX_AGE_S - 1, "failing": ["grocy-tools"]}))
        self.assertEqual(prev, (set(), None))

    def test_empty_configmap_is_no_previous_run(self):
        prev, _ = self._load({"metadata": {"name": m.STATE_CONFIGMAP}})
        self.assertEqual(prev, (set(), None))

    def test_unreadable_state_disables_the_gate(self):
        prev, log = self._load(error=PermissionError("403"))
        self.assertIsNone(prev)
        self.assertIn("without the gate", log.call_args[0][0])

    def test_first_failure_is_held_sustained_one_reports(self):
        failures = self._failures()
        with mock.patch.object(m, "log") as log:
            m.hold_first_failures(failures, ({"grocy-tools"}, self.NOW - 900))
        self.assertEqual(list(failures), ["grocy-tools"])
        self.assertEqual(failures["grocy-tools"]["previous_run"], self.NOW - 900)
        self.assertIn("HELD ha", log.call_args[0][0])

    def test_no_previous_run_holds_everything(self):
        failures = self._failures()
        with mock.patch.object(m, "log"):
            m.hold_first_failures(failures, (set(), None))
        self.assertEqual(failures, {})

    def test_unreadable_state_reports_everything(self):
        failures = self._failures()
        m.hold_first_failures(failures, None)
        self.assertEqual(sorted(failures), ["grocy-tools", "ha-tools"])

    def test_save_writes_sorted_failing_set(self):
        with mock.patch.object(m, "k8s_merge_patch") as patch:
            m.save_failures({"ha-tools": {}, "grocy-tools": {}}, self.NOW)
        path, body = patch.call_args[0]
        self.assertTrue(path.endswith("/namespaces/mcp-system/configmaps/mcp-conformance-state"))
        self.assertEqual(json.loads(body["data"][m.STATE_KEY]),
                         {"run": int(self.NOW), "failing": ["grocy-tools", "ha-tools"]})

    def test_save_error_is_logged_not_raised(self):
        with mock.patch.object(m, "k8s_merge_patch", side_effect=PermissionError("403")), \
                mock.patch.object(m, "log") as log:
            m.save_failures({"ha-tools": {}}, self.NOW)
        self.assertIn("could not save", log.call_args[0][0])

    def test_email_says_it_also_failed_last_run(self):
        f = self._failures()["grocy-tools"]
        f["previous_run"] = self.NOW - 900
        with mock.patch.object(m, "backend_health", return_value=None):
            body = m.render_call_failures({"grocy-tools": f}, now=self.NOW)[0]
        self.assertIn("failed twice, 5s apart, and also failed on the previous run 15 min earlier", body)

    def test_state_rbac_and_configmap_are_wired(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "..", "rbac.yaml")) as f:
            rbac = f.read()
        with open(os.path.join(here, "..", "configmap-state.yaml")) as f:
            cm = f.read()
        self.assertIn('resourceNames: ["%s"]' % m.STATE_CONFIGMAP, rbac)
        self.assertIn("name: %s" % m.STATE_CONFIGMAP, cm)
        self.assertIn("kustomize.toolkit.fluxcd.io/ssa: IfNotPresent", cm)


class UpstreamManifest(unittest.TestCase):
    def test_every_upstream_namespace_has_pod_list_rbac(self):
        root = os.path.join(os.path.dirname(__file__), "..", "..")
        upstreams = [b["upstream"] for b in load_manifest()["backends"] if b.get("upstream")]
        self.assertTrue(upstreams)
        for u in upstreams:
            self.assertEqual(sorted(u), ["namespace", "selector"])
            rbac = os.path.join(root, "config-%s" % u["namespace"], "rbac-%s.yaml" % u["namespace"])
            self.assertTrue(os.path.exists(rbac), "%s has no pod-list Role (%s)" % (u["namespace"], rbac))
            with open(os.path.join(root, "ks.yaml")) as f:
                self.assertIn("config-%s" % u["namespace"], f.read())


class AuthzOwner(unittest.TestCase):
    def test_longest_prefix_wins(self):
        self.assertEqual(m.authz_owner("alpha_rw_put", AUTHZ_REGS), "mcp-system/alpharw-tools")
        self.assertEqual(m.authz_owner("alpha_read", AUTHZ_REGS), "mcp-system/alpha-tools")

    def test_unprefixed_registration_catches_the_rest(self):
        self.assertEqual(m.authz_owner("lights_on", AUTHZ_REGS), "mcp-system/home-tools")

    def test_two_unprefixed_registrations_own_nothing(self):
        regs = AUTHZ_REGS + [{"server": "mcp-system/other-tools", "prefix": ""}]
        self.assertIsNone(m.authz_owner("lights_on", regs))

    def test_mapping_mismatch_is_reported(self):
        servers = {"mcp-system/alpha-tools": ["alpha_read", "alpha_rw_put"]}
        f = m.mapping_findings("kagent", servers, AUTHZ_REGS)
        self.assertEqual(len(f), 1)
        self.assertIn("alpha_rw_put (served by mcp-system/alpha-tools, the policy assigns it to "
                      "mcp-system/alpharw-tools)", f[0])

    def test_mapping_match_is_silent(self):
        servers = {"mcp-system/alpha-tools": ["alpha_read"], "mcp-system/home-tools": ["lights_on"]}
        self.assertEqual(m.mapping_findings("kagent", servers, AUTHZ_REGS), [])


class SpoofIsAllowed(unittest.TestCase):
    declared = {"mcp-system/one": ["alpha_read", "lights_on"]}

    def control(self, server, tool):
        return {"spoof_headers": {"X-Mcp-Servername": server, "X-Mcp-Toolname": tool}}

    def test_allowed_pair(self):
        self.assertTrue(m.spoof_is_allowed(self.control("mcp-system/alpha-tools", "read"),
                                           "mcp-system/one", self.declared, AUTHZ_REGS))
        self.assertTrue(m.spoof_is_allowed(self.control("mcp-system/home-tools", "lights_on"),
                                           "mcp-system/one", self.declared, AUTHZ_REGS))

    def test_stale_pair(self):
        self.assertFalse(m.spoof_is_allowed(self.control("mcp-system/alpha-tools", "write"),
                                            "mcp-system/one", self.declared, AUTHZ_REGS))
        self.assertFalse(m.spoof_is_allowed(self.control("mcp-system/gone-tools", "read"),
                                            "mcp-system/one", self.declared, AUTHZ_REGS))


class Verdict(unittest.TestCase):
    canary = {"kind": "canary", "profile": "kagent", "tool": "alpha_read"}
    control = {"kind": "control", "profile": "kagent", "tool": "beta_read", "consumer": "kagent"}

    def test_allowed_canary_passes(self):
        self.assertIsNone(m.verdict_problem(self.canary, [{m.DRY_RUN_RESULT_TAG: "allowed"}]))

    def test_canary_without_a_verdict_passes(self):
        self.assertIsNone(m.verdict_problem(self.canary, [{}]))

    def test_denied_canary_is_a_problem(self):
        p = m.verdict_problem(self.canary, [{m.DRY_RUN_RESULT_TAG: "allowed"}, DENIED_KAGENT])
        self.assertIn("mcp-tool-authz-kagent", p or "")

    def test_control_denied_by_its_own_policy_passes(self):
        self.assertIsNone(m.verdict_problem(self.control, [DENIED_KAGENT]))

    def test_control_denied_by_another_policy_is_a_problem(self):
        other = dict(DENIED_KAGENT, **{m.DRY_RUN_POLICY_TAG:
                                       "ns[mcp-system]-policy[mcp-tool-authz-unknown-consumer]-rule[0]"})
        self.assertIn("instead of", m.verdict_problem(self.control, [other]) or "")

    def test_control_allowed_is_a_problem(self):
        sp = {m.DRY_RUN_RESULT_TAG: "allowed", "mcp.method": "tools/call", "mcp.consumer": "kagent",
              "mcp.server": "mcp-system/beta-tools", "mcp.tool": "read"}
        self.assertIn("ALLOWED", m.verdict_problem(self.control, [sp]) or "")

    def test_control_never_evaluated_is_a_problem(self):
        self.assertIn("NOT EVALUATED", m.verdict_problem(self.control, [{"mcp.method": "tools/call"}]) or "")


class TraceReading(unittest.TestCase):
    def setUp(self):
        p = mock.patch("mcp_conformance.log")
        self.log = p.start()
        self.addCleanup(p.stop)

    def test_only_gateway_server_spans_are_read(self):
        trace = tempo_trace(DENIED_KAGENT)
        trace["batches"].append(tempo_trace({"x": "y"}, service="other")["batches"][0])
        self.assertEqual(m.gateway_server_spans(trace), [DENIED_KAGENT])

    def test_traceparent_is_sampled_w3c(self):
        trace_id, tp = m.new_traceparent()
        self.assertRegex(tp, r"^00-%s-[0-9a-f]{16}-01$" % trace_id)
        self.assertEqual(len(trace_id), 32)

    def test_found_traces_are_judged(self):
        items = [dict(Verdict.canary, trace_id="a"), dict(Verdict.control, trace_id="b")]
        traces = {"a": tempo_trace({m.DRY_RUN_RESULT_TAG: "allowed"}), "b": tempo_trace(DENIED_KAGENT)}
        got = m.evaluate_traces(items, fetch=traces.get, sleep=lambda s: None)
        self.assertEqual(got, {"a": None, "b": None})

    def test_missing_trace_is_retried_then_left_unjudged(self):
        fetch = mock.Mock(side_effect=[None, None])
        sleeps = []
        got = m.evaluate_traces([dict(Verdict.canary, trace_id="a")], fetch=fetch, sleep=sleeps.append)
        self.assertEqual(got, {})
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(sleeps, [m.TRACE_SETTLE_S, m.TRACE_RETRY_S])

    def test_unreadable_tempo_skips_the_check(self):
        fetch = mock.Mock(side_effect=OSError("refused"))
        self.assertIsNone(m.evaluate_traces([dict(Verdict.canary, trace_id="a")], fetch=fetch,
                                            sleep=lambda s: None))


class NegativeControl(unittest.TestCase):
    profile = {"name": "kagent", "path": "/kagent/mcp/stateful", "vs_header": None}
    control = {"profile": "kagent", "consumer": "kagent", "tool": "beta_read", "args": {},
               "spoof_headers": {"X-Mcp-Consumer": "laptop"}}

    def setUp(self):
        for target in ("mcp_conformance.log",):
            p = mock.patch(target)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(m, "_traced", [])
        self.traced = p.start()
        self.addCleanup(p.stop)

    def run_control(self, result, tools=({"name": "alpha_read"},), live=("alpha_read", "beta_read")):
        with mock.patch.object(m, "call_tool_result", return_value=result) as call:
            f = m.run_negative_control("tok", self.profile, "sid", list(tools), self.control, set(live))
        return f, call

    def test_dry_run_call_is_traced_with_the_spoofed_headers(self):
        f, call = self.run_control((True, 0.1, None, {}))
        self.assertEqual(f, [])
        sent = call.call_args.kwargs["extra_headers"]
        self.assertEqual(sent["X-Mcp-Consumer"], "laptop")
        self.assertIn("traceparent", sent)
        self.assertEqual([(t["kind"], t["consumer"]) for t in m._traced], [("control", "kagent")])

    def test_enforced_403_passes_without_tracing(self):
        f, _ = self.run_control((False, 0.1, "http-error 403: RBAC: access denied", None))
        self.assertEqual((f, m._traced), ([], []))

    def test_control_in_its_own_catalog_is_reported(self):
        f, call = self.run_control((True, 0.1, None, {}), tools=({"name": "beta_read"},))
        self.assertIn("NOW IN SCOPE", f[0])
        call.assert_not_called()

    def test_control_missing_from_every_catalog_is_skipped(self):
        f, call = self.run_control((True, 0.1, None, {}), live=("alpha_read",))
        self.assertEqual(f, [])
        call.assert_not_called()


def _vs_tools(name):
    """Declared tools of a repo MCPVirtualServer (stdlib only: one '    - name' per line)."""
    path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "mcp-gateway", "app",
                        "mcpvirtualserver-%s.yaml" % name)
    with open(path) as f:
        return {ln.strip()[2:].strip() for ln in f if ln.startswith("    - ")}


class NegativeControlManifest(unittest.TestCase):
    def test_controls_are_valid_against_the_repo_virtual_servers(self):
        manifest = load_manifest()
        profiles = {p["name"]: p for p in manifest["consumer_profiles"]}
        canaries = {b["canary"]["tool"] for b in manifest["backends"] if b.get("canary")}
        prefixes = {"mcp-system/%s" % b["registration"]: b["prefix"] for b in manifest["backends"]}
        consumer_vs = {p["virtualserver"].split("/")[1]: p["virtualserver"].split("/")[1]
                       for p in profiles.values()}
        controls = manifest["authz_negative_controls"]
        self.assertEqual(sorted(c["profile"] for c in controls), sorted(profiles))
        for c in controls:
            own = _vs_tools(profiles[c["profile"]]["virtualserver"].split("/")[1])
            self.assertEqual(c["consumer"], profiles[c["profile"]]["virtualserver"].split("/")[1])
            self.assertIn(c["tool"], canaries, "%s: a control must be a vetted read-only canary" % c["tool"])
            self.assertNotIn(c["tool"], own, "%s is inside %s's virtual server" % (c["tool"], c["profile"]))
            spoof = {k.lower(): v for k, v in c["spoof_headers"].items()}
            self.assertIn(prefixes[spoof["x-mcp-servername"]] + spoof["x-mcp-toolname"], own,
                          "%s: the spoofed server/tool must be a pair the consumer is allowed" % c["profile"])
            other = spoof["x-mcp-consumer"]
            self.assertIn(other, consumer_vs)
            self.assertNotEqual(other, c["consumer"])
            self.assertIn(c["tool"], _vs_tools(other),
                          "%s: the spoofed consumer must be allowed the tool" % c["profile"])


class UnknownConsumerCoverage(unittest.TestCase):
    """Why Check E has no negative control for mcp-tool-authz-unknown-consumer.

    That rule fires on an absent or unknown X-Mcp-Consumer. Every edge route on
    the MCP host sets the header (this test pins that), and the probe can reach
    the gateway only through those routes, so no probe request can arrive
    without it. The rule's absent-header behaviour is covered instead by its
    generated shape (tools/test-gen-mcp-tool-authz.py,
    test_unknown_consumer_rule_matches_an_absent_header) and a local Envoy run
    of the rendered RBAC config: tools/call with no, an empty or an unknown
    consumer -> 403, a known consumer with an allowed pair -> 200
    (docs/src/mcp_gateway_access_design.md, Check E)."""

    def test_every_edge_route_sets_the_consumer(self):
        app = os.path.join(os.path.dirname(__file__), "..", "..", "..", "mcp-gateway", "app")
        edge = []
        for name in sorted(os.listdir(app)):
            if not (name.startswith("httproute-") and name.endswith(".yaml")):
                continue
            with open(os.path.join(app, name)) as f:
                text = f.read()
            if "mcp.${SECRET_DOMAIN}" not in text or "name: internal" not in text:
                continue  # not an edge route on the MCP host (the broker's own route is behind it)
            edge.append(name)
            self.assertIn("name: X-Mcp-Consumer", text, "%s reaches the broker without a consumer" % name)
        profiles = load_manifest()["consumer_profiles"]
        self.assertEqual(len(edge), len(profiles), "edge routes %s vs %d consumer profiles" % (edge, len(profiles)))


def _esphome_pod(ready=True, restarts=0, started="2026-12-17T10:00:00Z", waiting=None):
    """Shape of the live esphome-0 pod object (fields the checker reads)."""
    cs = {"name": "app", "restartCount": restarts, "state": {"running": {"startedAt": started}}}
    if waiting:
        cs["state"] = {"waiting": {"reason": waiting}}
    return {
        "metadata": {"name": "esphome-0", "namespace": "home"},
        "spec": {"containers": [{"name": "app", "resources": {"limits": {"memory": "6Gi"}}}]},
        "status": {"phase": "Running", "startTime": started,
                   "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
                   "containerStatuses": [cs]},
    }


ESPHOME_PODS = {"esphome-tools": {"namespace": "home", "names": ["esphome-0"]}}


class NamedBackendPods(unittest.TestCase):
    """2026-12-20: esphome-tools federates the Device Builder's own /api/mcp in
    `home`. The probe reads esphome-0 by name (resourceNames-scoped get), never
    the route/Service or a pod list there."""

    def setUp(self):
        p = mock.patch.dict(m.NAMED_PODS, ESPHOME_PODS, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def _get(self, pod=None, metrics_mem="300Mi"):
        def get(path):
            if path == "/api/v1/namespaces/home/pods/esphome-0":
                if pod is None:
                    raise m.urllib.error.HTTPError(path, 404, "Not Found", {}, None)
                return pod
            if path == "/apis/metrics.k8s.io/v1beta1/namespaces/home/pods/esphome-0":
                return {"containers": [{"name": "app", "usage": {"memory": metrics_mem}}]}
            raise AssertionError("unexpected k8s read %s" % path)
        return get

    def test_named_pod_is_read_by_name_only(self):
        get = mock.Mock(side_effect=self._get(_esphome_pod()))
        with mock.patch.object(m, "k8s_get", get):
            ns, pods = m.backend_pods("esphome-tools")
        self.assertEqual((ns, [p["metadata"]["name"] for p in pods]), ("home", ["esphome-0"]))
        self.assertEqual([c[0][0] for c in get.call_args_list], ["/api/v1/namespaces/home/pods/esphome-0"])

    def test_missing_named_pod_reads_as_no_pod(self):
        with mock.patch.object(m, "k8s_get", side_effect=self._get(None)):
            health = m.backend_health("esphome-tools")
        self.assertEqual(health["notes"], ["no pod is running behind it"])
        self.assertEqual(health["state"], "no pod in home")

    def test_forbidden_named_pod_keeps_generic_text(self):
        def forbidden(path):
            raise m.urllib.error.HTTPError(path, 403, "Forbidden", {}, None)
        with mock.patch.object(m, "k8s_get", side_effect=forbidden), mock.patch.object(m, "log") as log:
            self.assertIsNone(m.backend_health("esphome-tools"))
        self.assertIn("pod-health lookup for esphome-tools failed", log.call_args[0][0])

    def test_healthy_pod_state(self):
        now = _ts("2026-12-20T10:00:00Z")
        line = m.pod_state("home", _esphome_pod(), now)
        self.assertEqual(line, "home/esphome-0: Running, Ready, 0 restarts, up 3d")

    def test_unhealthy_pod_state(self):
        now = _ts("2026-12-20T10:00:00Z")
        line = m.pod_state("home", _esphome_pod(ready=False, restarts=1, started="2026-12-20T09:30:00Z",
                                                waiting="CrashLoopBackOff"), now)
        self.assertEqual(line, "home/esphome-0: Running, NOT Ready, 1 restart, up 30 min, app waiting: CrashLoopBackOff")

    def _forced_failure_body(self, pod):
        """Force an esphome canary failure through the real renderer."""
        failure = {"esphome-tools": {"tool": "esphome_list_devices", "consumers": ["kagent", "laptop"],
                                     "errors": ["[kagent] after 15.0s: timed out", "[laptop] after 15.0s: timed out"]}}
        with mock.patch.object(m, "k8s_get", side_effect=self._get(pod)), mock.patch.object(m, "log"):
            return m.render_call_failures(failure)[0]

    def test_forced_esphome_failure_names_a_healthy_dashboard_pod(self):
        body = self._forced_failure_body(_esphome_pod())
        self.assertIn("ESPHOME TOOLS ARE FAILING", body)
        self.assertIn("  Backend pods: home/esphome-0: Running, Ready, 0 restarts, up ", body)
        # healthy pod: the cause stays the generic call-error explanation
        self.assertNotIn("pod itself is unhealthy", body)

    def test_forced_esphome_failure_names_an_unhealthy_dashboard_pod(self):
        body = self._forced_failure_body(_esphome_pod(ready=False, restarts=3, waiting="CrashLoopBackOff"))
        self.assertIn("pod esphome-0 is not Ready (phase Running)", body)
        self.assertIn("pod esphome-0 is waiting: CrashLoopBackOff", body)
        self.assertIn("NOT Ready, 3 restarts", body)
        self.assertIn("kubectl -n home describe pod esphome-0", body)

    def test_forced_esphome_failure_with_no_pod(self):
        body = self._forced_failure_body(None)
        self.assertIn("no pod is running behind it", body)
        self.assertIn("  Backend pods: no pod in home", body)

    def test_vanished_esphome_tools_name_the_pod(self):
        with mock.patch.object(m, "k8s_get", side_effect=self._get(_esphome_pod())), mock.patch.object(m, "log"):
            body = m.prefix_presence_findings([{"registration": "esphome-tools", "prefix": "esphome_"}])[0]
        self.assertIn("ESPHOME TOOLS HAVE DISAPPEARED", body)
        self.assertIn("  Backend pods: home/esphome-0: Running, Ready", body)


class NamedPodsManifest(unittest.TestCase):
    def test_every_named_pod_has_a_resource_names_get_role(self):
        root = os.path.join(os.path.dirname(__file__), "..", "..")
        named = [b for b in load_manifest()["backends"] if b.get("pods")]
        self.assertEqual([b["registration"] for b in named], ["esphome-tools"])
        with open(os.path.join(root, "ks.yaml")) as f:
            ks = f.read()
        for b in named:
            ns, names = b["pods"]["namespace"], b["pods"]["names"]
            self.assertEqual(sorted(b["pods"]), ["names", "namespace"])
            self.assertIn("path: ./kubernetes/apps/mcp-system/mcp-conformance/config-%s" % ns, ks)
            self.assertIn("targetNamespace: %s" % ns, ks)
            with open(os.path.join(root, "config-%s" % ns, "rbac-%s.yaml" % ns)) as f:
                rbac = f.read()
            # get by name only: never list (which would expose every pod in the namespace)
            self.assertNotIn('"list"', rbac)
            self.assertNotIn('"secrets"', rbac)
            self.assertEqual(rbac.count('resourceNames: [%s]' % ", ".join('"%s"' % n for n in names)), 2)
            self.assertEqual(rbac.count('verbs: ["get"]'), 2)


# --------------------------------------------------------------------------
# Check F -- the enforced deny. Responses below are the ones the prod broker
# image (as the Envoy ext_proc router) and istio/proxyv2 1.32.2 returned in the
# local replica on 2026-12-20.
# --------------------------------------------------------------------------
RBAC_403 = (None, None, 0.05, "http-error 403: RBAC: access denied")
TOOL_NOT_FOUND = ({"jsonrpc": "2.0", "id": 3, "result": {
    "content": [{"type": "text", "text": "MCP error -32602: Tool not found"}], "isError": True}}, {}, 0.05, None)
BACKEND_REJECTS_EMPTY = ({"jsonrpc": "2.0", "id": 3, "result": {
    "content": [{"type": "text", "text": "invalid_args: Missing required argument: name"}], "isError": True}},
    {}, 0.2, None)
CALL_OK = ({"jsonrpc": "2.0", "id": 3, "result": {"content": [{"type": "text", "text": "{}"}]}}, {}, 0.2, None)
UNAVAILABLE_503 = (None, None, 0.1, "http-error 503: upstream connect error")
DENY_ENTRY = {"tool": "esphome_set_secret", "server": "mcp-system/esphome-tools", "upstream": "set_secret"}
F_PROFILES = PROFILES + [{"name": "open-webui", "path": "/openwebui/mcp", "virtualserver": "mcp-system/openwebui",
                          "vs_header": None}]
F_REGISTRATIONS = [{"registration": "esphome-tools", "prefix": "esphome_"},
                   {"registration": "alpha-tools", "prefix": "alpha_"}]


class DenyOutcome(unittest.TestCase):
    def test_classification(self):
        self.assertEqual(m.deny_outcome(False, "http-error 403: RBAC: access denied"), "denied")
        self.assertEqual(m.deny_outcome(False, 'tool-reported error: {"text": "MCP error -32602: Tool not found"}'),
                         "not-found")
        # anything that got past the RBAC filter, including a backend refusal
        for ok, err in ((True, None), (False, "http-error 403: Forbidden"), (False, "http-error 503: x"),
                        (False, "tool-reported error: invalid_args: Missing required argument: name"),
                        (False, "transport-error: timeout")):
            self.assertEqual(m.deny_outcome(ok, err), "reached", err)


class LoadEnforcedDeny(unittest.TestCase):
    def write(self, text):
        import tempfile
        f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        self.addCleanup(os.unlink, f.name)
        f.write(text)
        f.close()
        return f.name

    def test_valid(self):
        entries, err = m.load_enforced_deny(self.write(json.dumps({"deny": [DENY_ENTRY]})))
        self.assertEqual((entries, err), ([DENY_ENTRY], None))

    def test_broken_files_are_errors_not_an_empty_list(self):
        for text in ("", "{", json.dumps({"tools": []}), json.dumps({"deny": [{"tool": "x"}]})):
            with self.subTest(text=text):
                entries, err = m.load_enforced_deny(self.write(text))
                self.assertIsNone(entries)
                self.assertTrue(err)
        entries, err = m.load_enforced_deny("/nonexistent/enforced-deny.json")
        self.assertIsNone(entries)
        self.assertIn("nonexistent", err)

    def test_repo_mirror_loads(self):
        path = os.path.join(os.path.dirname(__file__), "enforced-deny.json")
        entries, err = m.load_enforced_deny(path)
        self.assertIsNone(err)
        self.assertEqual(entries, [DENY_ENTRY])


class CheckF(unittest.TestCase):
    def setUp(self):
        for target in ("mcp_conformance.log", "mcp_conformance.close_session"):
            p = mock.patch(target)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(m, "mcp_session", side_effect=lambda t, path, vs: ("sid-" + path, [], None))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(m, "load_enforced_deny", return_value=([DENY_ENTRY], None))
        self.load = p.start()
        self.addCleanup(p.stop)

    def run_f(self, responses, reachable=("kagent", "laptop", "open-webui"),
              live=("esphome_list_devices", "alpha_read"), registrations=F_REGISTRATIONS):
        """responses: {path: [_post return values, in call order]} for the tools/call."""
        queues = {k: list(v) for k, v in responses.items()}
        sent = []

        def fake_post(url, headers, payload, timeout):
            path = url.split(m.BROKER_HOST, 1)[1]
            sent.append((path, payload["method"], payload["params"]["name"], payload["params"]["arguments"]))
            return queues[path].pop(0)

        sleep = mock.Mock()
        with mock.patch.object(m, "_post", side_effect=fake_post):
            f = m.check_f_enforced_deny("tok", F_PROFILES, set(reachable), set(live), registrations, sleep=sleep)
        return f, sent, sleep

    def test_denied_everywhere_passes_and_sends_empty_arguments(self):
        f, sent, sleep = self.run_f({p["path"]: [RBAC_403] for p in F_PROFILES})
        self.assertEqual(f, [])
        self.assertEqual(sent, [(p["path"], "tools/call", "esphome_set_secret", {}) for p in F_PROFILES])
        sleep.assert_not_called()

    def test_route_closed_in_check_a_is_skipped(self):
        f, sent, _ = self.run_f({"/kagent/mcp/stateful": [RBAC_403]}, reachable=("kagent",))
        self.assertEqual(f, [])
        self.assertEqual([s[0] for s in sent], ["/kagent/mcp/stateful"])

    def test_call_reaching_the_backend_is_reported_for_that_route_only(self):
        f, sent, sleep = self.run_f({"/kagent/mcp/stateful": [RBAC_403],
                                     "/laptop/mcp/stateful": [BACKEND_REJECTS_EMPTY, BACKEND_REJECTS_EMPTY],
                                     "/openwebui/mcp": [RBAC_403]})
        self.assertEqual(len(f), 1)
        self.assertIn("ENFORCED DENY NOT EFFECTIVE (esphome_set_secret)", f[0])
        self.assertIn("on the route used by Claude Code on the laptop.", f[0])
        self.assertNotIn("kagent agents", f[0])
        self.assertIn("server mcp-system/esphome-tools, tool set_secret", f[0])
        self.assertIn("Missing required argument: name", f[0])
        sleep.assert_called_once_with(m.CONFIRM_DELAY_S)
        self.assertEqual(len(sent), 4)  # the laptop call was confirmed once

    def test_a_successful_call_is_not_effective_too(self):
        f, _, _ = self.run_f({p["path"]: [CALL_OK, CALL_OK] for p in F_PROFILES})
        self.assertEqual(len(f), 1)
        self.assertIn("ENFORCED DENY NOT EFFECTIVE", f[0])
        self.assertIn("the kagent agents, Claude Code on the laptop and Open WebUI chats", f[0])
        self.assertIn("the call succeeded", f[0])

    def test_transient_failure_confirmed_as_denied_is_not_reported(self):
        f, sent, sleep = self.run_f({"/kagent/mcp/stateful": [UNAVAILABLE_503, RBAC_403],
                                     "/laptop/mcp/stateful": [RBAC_403], "/openwebui/mcp": [RBAC_403]})
        self.assertEqual(f, [])
        sleep.assert_called_once()

    def test_tool_gone_while_its_backend_serves_is_reported(self):
        f, _, _ = self.run_f({p["path"]: [TOOL_NOT_FOUND, TOOL_NOT_FOUND] for p in F_PROFILES})
        self.assertEqual(len(f), 1)
        self.assertIn("ENFORCED-DENY TOOL IS GONE FROM ITS BACKEND (esphome_set_secret)", f[0])
        self.assertIn("mcp-system/esphome-tools", f[0])

    def test_tool_gone_with_its_whole_backend_is_left_to_check_a(self):
        f, _, _ = self.run_f({p["path"]: [TOOL_NOT_FOUND, TOOL_NOT_FOUND] for p in F_PROFILES},
                             live=("alpha_read",))
        self.assertEqual(f, [])

    def test_backend_serving_uses_the_longest_prefix(self):
        entry = {"tool": "beta_drop", "server": "mcp-system/beta-tools", "upstream": "drop"}
        regs = [{"registration": "beta-tools", "prefix": "beta_"}, {"registration": "betarw-tools", "prefix": "beta_rw_"}]
        self.assertFalse(m.backend_serving(entry, {"beta_rw_get"}, regs))
        self.assertTrue(m.backend_serving(entry, {"beta_rw_get", "beta_list"}, regs))
        self.assertTrue(m.backend_serving(entry, {"beta_rw_get"}, None))  # no registry: plain prefix match

    def test_unreadable_list_is_a_finding(self):
        self.load.return_value = (None, "/app/enforced-deny.json: FileNotFoundError")
        f, sent, _ = self.run_f({})
        self.assertEqual(len(f), 1)
        self.assertIn("CAN'T READ THE ENFORCED-DENY LIST", f[0])
        self.assertEqual(sent, [])

    def test_empty_list_checks_nothing(self):
        self.load.return_value = ([], None)
        f, sent, _ = self.run_f({})
        self.assertEqual((f, sent), ([], []))


class EnforcedDenyManifest(unittest.TestCase):
    def test_no_denied_tool_is_ever_called_with_real_arguments(self):
        """Check B canaries and Check E controls are called with real arguments;
        a denied tool may only ever be sent the {} Check F sends."""
        manifest = load_manifest()
        entries, err = m.load_enforced_deny(os.path.join(os.path.dirname(__file__), "enforced-deny.json"))
        self.assertIsNone(err)
        called = {b["canary"]["tool"] for b in manifest["backends"] if b.get("canary")}
        called |= {c["tool"] for c in manifest["authz_negative_controls"]}
        for e in entries:
            self.assertNotIn(e["tool"], called)

    def test_mirror_ships_in_the_configmap(self):
        with open(os.path.join(os.path.dirname(__file__), "..", "kustomization.yaml")) as f:
            self.assertIn("- enforced-deny.json=./resources/enforced-deny.json", f.read())


if __name__ == "__main__":
    unittest.main()
