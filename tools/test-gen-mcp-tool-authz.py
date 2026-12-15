#!/usr/bin/env python3
"""Tests for tools/gen-mcp-tool-authz.py.

Hermetic: writes a throwaway repo tree (placeholder servers and tools, no
real backend names) and runs the generator against it.
Run: tools/test-gen-mcp-tool-authz.py
"""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

SCRIPT = Path(__file__).resolve().parent / "gen-mcp-tool-authz.py"
OUT = "kubernetes/apps/mcp-system/mcp-gateway/app/authorizationpolicy-tool-authz.yaml"


def reg(name, prefix=None):
    spec = {"targetRef": {"group": "gateway.networking.k8s.io", "kind": "HTTPRoute", "name": name}}
    if prefix is not None:
        spec["prefix"] = prefix
    return {"apiVersion": "mcp.kuadrant.io/v1", "kind": "MCPServerRegistration",
            "metadata": {"name": name}, "spec": spec}


def vs(name, tools):
    return {"apiVersion": "mcp.kuadrant.io/v1", "kind": "MCPVirtualServer",
            "metadata": {"name": name}, "spec": {"tools": tools}}


def route(name, sets):
    return {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "HTTPRoute",
            "metadata": {"name": name},
            "spec": {"hostnames": ["mcp.${SECRET_DOMAIN}"],
                     "rules": [{"filters": [{"type": "RequestHeaderModifier",
                                             "requestHeaderModifier": {"set": [
                                                 {"name": k, "value": v} for k, v in sets]}}]}]}}


def base_tree():
    return {
        "apps/mcp-system/alpha/mcp/mcpserverregistration.yaml": [reg("alpha-tools", "alpha_")],
        "apps/mcp-system/beta/mcp/mcpserverregistration.yaml": [reg("beta-tools", "beta_")],
        "apps/mcp-system/betarw/mcp/mcpserverregistration.yaml": [reg("betarw-tools", "beta_rw_")],
        "apps/mcp-system/home/mcp/mcpserverregistration.yaml": [reg("home-tools")],
        "apps/mcp-system/mcp-gateway/app/mcpvirtualserver-one.yaml": [
            vs("one", ["alpha_read", "beta_rw_get", "beta_list", "home_lights"])],
        "apps/mcp-system/mcp-gateway/app/mcpvirtualserver-two.yaml": [vs("two", ["alpha_read"])],
        "apps/mcp-system/mcp-gateway/app/httproute-one.yaml": [
            route("mcp-gateway-one", [("X-Mcp-Virtualserver", "mcp-system/one"), ("X-Mcp-Consumer", "one")])],
        "apps/mcp-system/mcp-gateway/app/httproute-two.yaml": [
            route("mcp-gateway-two", [("X-Mcp-Virtualserver", "mcp-system/two"), ("X-Mcp-Consumer", "two")])],
    }


class GenTest(unittest.TestCase):
    def run_gen(self, tree, *args, keep=None):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        root = Path(d)
        for rel, docs in tree.items():
            p = root / "kubernetes" / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("".join("---\n" + yaml.safe_dump(doc, sort_keys=False) for doc in docs))
        res = subprocess.run([sys.executable, str(SCRIPT), "--root", str(root), *args],
                             capture_output=True, text=True, check=False)
        out = root / OUT
        policies = {}
        if out.exists():
            for doc in yaml.safe_load_all(out.read_text()):
                if doc:
                    policies[doc["metadata"]["name"]] = doc
        if keep is not None:
            keep.append(root)
        return res, policies

    def when(self, rule):
        return {w["key"]: w for w in rule["when"]}

    def test_generates_expected_rules(self):
        res, pol = self.run_gen(base_tree())
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(sorted(pol), ["mcp-tool-authz-one", "mcp-tool-authz-two",
                                       "mcp-tool-authz-unknown-consumer"])
        for p in pol.values():
            self.assertEqual(p["metadata"]["annotations"], {"istio.io/dry-run": "true"})
            self.assertEqual(p["spec"]["action"], "DENY")
            self.assertEqual(p["spec"]["targetRefs"][0]["name"], "mcp-gateway")
        unknown = self.when(pol["mcp-tool-authz-unknown-consumer"]["spec"]["rules"][0])
        self.assertEqual(unknown["request.headers[x-mcp-consumer]"]["notValues"], ["one", "two"])
        self.assertEqual(unknown["request.headers[x-mcp-method]"]["values"],
                         ["tools/call", "prompts/get", "resources/read"])

        rules = pol["mcp-tool-authz-one"]["spec"]["rules"]
        server_rule = self.when(rules[0])
        self.assertEqual(server_rule["request.headers[x-mcp-consumer]"]["values"], ["one"])
        self.assertEqual(server_rule["request.headers[x-mcp-servername]"]["notValues"],
                         ["mcp-system/alpha-tools", "mcp-system/beta-tools", "mcp-system/betarw-tools",
                          "mcp-system/home-tools", "mcpBroker"])
        tool_rules = {self.when(r)["request.headers[x-mcp-servername]"]["values"][0]:
                      self.when(r)["request.headers[x-mcp-toolname]"]["notValues"] for r in rules[1:]}
        # longest prefix wins (beta_rw_ over beta_); the unprefixed server keeps the full name
        self.assertEqual(tool_rules, {
            "mcp-system/alpha-tools": ["read"],
            "mcp-system/beta-tools": ["list"],
            "mcp-system/betarw-tools": ["get"],
            "mcp-system/home-tools": ["home_lights"],
        })
        for r in rules[1:]:
            self.assertEqual(self.when(r)["request.headers[x-mcp-method]"]["values"], ["tools/call"])

    def test_check_mode(self):
        keep = []
        res, _ = self.run_gen(base_tree(), keep=keep)
        self.assertEqual(res.returncode, 0)
        root = keep[0]
        ok = subprocess.run([sys.executable, str(SCRIPT), "--root", str(root), "--check"],
                            capture_output=True, text=True, check=False)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        vsf = root / "kubernetes/apps/mcp-system/mcp-gateway/app/mcpvirtualserver-two.yaml"
        vsf.write_text("---\n" + yaml.safe_dump(vs("two", ["alpha_read", "alpha_write"])))
        stale = subprocess.run([sys.executable, str(SCRIPT), "--root", str(root), "--check"],
                               capture_output=True, text=True, check=False)
        self.assertEqual(stale.returncode, 1)
        self.assertIn("stale", stale.stderr)

    def test_route_without_consumer_header_fails(self):
        tree = base_tree()
        tree["apps/mcp-system/mcp-gateway/app/httproute-two.yaml"] = [
            route("mcp-gateway-two", [("X-Mcp-Virtualserver", "mcp-system/two")])]
        res, _ = self.run_gen(tree)
        self.assertEqual(res.returncode, 2)
        self.assertIn("sets only one", res.stderr)

    def test_two_unprefixed_registrations_fail(self):
        tree = base_tree()
        tree["apps/mcp-system/other/mcp/mcpserverregistration.yaml"] = [reg("other-tools")]
        res, _ = self.run_gen(tree)
        self.assertEqual(res.returncode, 2)
        self.assertIn("more than one unprefixed", res.stderr)

    def test_wildcard_tool_name_fails(self):
        tree = base_tree()
        tree["apps/mcp-system/mcp-gateway/app/mcpvirtualserver-two.yaml"] = [vs("two", ["alpha_*"])]
        res, _ = self.run_gen(tree)
        self.assertEqual(res.returncode, 2)
        self.assertIn("wildcard", res.stderr)

    def test_unowned_tool_fails_without_unprefixed_registration(self):
        tree = base_tree()
        del tree["apps/mcp-system/home/mcp/mcpserverregistration.yaml"]
        res, _ = self.run_gen(tree)
        self.assertEqual(res.returncode, 2)
        self.assertIn("matches no registration prefix", res.stderr)

    def test_consumer_with_missing_virtual_server_fails(self):
        tree = base_tree()
        del tree["apps/mcp-system/mcp-gateway/app/mcpvirtualserver-two.yaml"]
        res, _ = self.run_gen(tree)
        self.assertEqual(res.returncode, 2)
        self.assertIn("not in the repo", res.stderr)

    def test_output_passes_double_quote_style(self):
        keep = []
        self.run_gen(base_tree(), keep=keep)
        text = (keep[0] / OUT).read_text()
        self.assertIn('istio.io/dry-run: "true"', text)
        self.assertNotIn("'", text.split("---", 1)[1])


if __name__ == "__main__":
    unittest.main()
