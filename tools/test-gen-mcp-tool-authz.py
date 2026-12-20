#!/usr/bin/env python3
"""Tests for tools/gen-mcp-tool-authz.py.

Hermetic: writes a throwaway repo tree (placeholder servers and tools, no
real backend names) and runs the generator against it.
Run: tools/test-gen-mcp-tool-authz.py
"""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

SCRIPT = Path(__file__).resolve().parent / "gen-mcp-tool-authz.py"
OUT = "kubernetes/apps/mcp-system/mcp-gateway/app/authorizationpolicy-tool-authz.yaml"
ENF_OUT = "kubernetes/apps/mcp-system/mcp-gateway/app/authorizationpolicy-tool-authz-enforced.yaml"
DENY_FILE = "tools/mcp-tool-authz-enforced-deny.yaml"
KUST = "apps/mcp-system/mcp-gateway/app/kustomization.yaml"
MIRROR = "kubernetes/apps/mcp-system/mcp-conformance/app/resources/enforced-deny.json"
CONF_KUST = "apps/mcp-system/mcp-conformance/app/kustomization.yaml"
EVIDENCE = "the backend rejects {} before acting (test)"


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
        CONF_KUST: [conformance_kust()],
    }


def conformance_kust(files=("probe.py=./resources/probe.py", "enforced-deny.json=./resources/enforced-deny.json")):
    return {"apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization",
            "configMapGenerator": [{"name": "mcp-conformance-scripts", "files": list(files)}]}


def kust(*resources):
    return {"apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization",
            "resources": list(resources)}


def enforced_tree():
    """base_tree plus an mcp-gateway kustomization that lists the enforced file."""
    tree = base_tree()
    tree[KUST] = [kust("./authorizationpolicy-tool-authz-enforced.yaml", "./authorizationpolicy-tool-authz.yaml")]
    return tree


def deny(*entries):
    return {"deny": [{"tool": t, "reason": "test", "empty_args_rejected": EVIDENCE} for t in entries]}


class GenTest(unittest.TestCase):
    def run_gen(self, tree, *args, keep=None, deny_list=None):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        root = Path(d)
        for rel, docs in tree.items():
            p = root / "kubernetes" / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("".join("---\n" + yaml.safe_dump(doc, sort_keys=False) for doc in docs))
        if deny_list is not None:
            (root / "tools").mkdir(exist_ok=True)
            (root / DENY_FILE).write_text("---\n" + yaml.safe_dump(deny_list, sort_keys=False))
        res = subprocess.run([sys.executable, str(SCRIPT), "--root", str(root), *args],
                             capture_output=True, text=True, check=False)
        out = root / OUT
        policies = {}
        if out.exists():
            for doc in yaml.safe_load_all(out.read_text()):
                if doc:
                    policies[doc["metadata"]["name"]] = doc
        enf = root / ENF_OUT
        if enf.exists():
            for doc in yaml.safe_load_all(enf.read_text()):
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

    def test_mcp_resource_outside_mcp_system_fails(self):
        """The controller can only write in mcp-system, so an MCP resource
        anywhere else must fail here, not silently fail to reconcile."""
        ext = {"apiVersion": "mcp.kuadrant.io/v1", "kind": "MCPGatewayExtension",
               "metadata": {"name": "ext"}, "spec": {}}
        cases = {
            "apps/other/alpha/mcp/mcpserverregistration.yaml": [reg("stray-tools", "stray_")],
            "apps/other/app/mcpvirtualserver.yaml": [vs("stray", ["alpha_read"])],
            "apps/other/app/mcpgatewayextension.yaml": [ext],
        }
        for rel, docs in cases.items():
            with self.subTest(kind=docs[0]["kind"]):
                tree = base_tree()
                tree[rel] = docs
                res, _ = self.run_gen(tree)
                self.assertEqual(res.returncode, 2)
                self.assertIn("must be in mcp-system", res.stderr)
        # An explicit metadata.namespace wins over the directory.
        tree = base_tree()
        stray = reg("stray-tools", "stray_")
        stray["metadata"]["namespace"] = "other"
        tree["apps/mcp-system/stray/mcp/mcpserverregistration.yaml"] = [stray]
        res, _ = self.run_gen(tree)
        self.assertEqual(res.returncode, 2)
        self.assertIn("must be in mcp-system", res.stderr)

    def test_mcp_gateway_extension_in_mcp_system_is_accepted(self):
        tree = base_tree()
        tree["apps/mcp-system/mcp-gateway/app/mcpgatewayextension.yaml"] = [
            {"apiVersion": "mcp.kuadrant.io/v1", "kind": "MCPGatewayExtension",
             "metadata": {"name": "ext"}, "spec": {}}]
        res, _ = self.run_gen(tree)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_unparseable_mcp_file_fails_loudly(self):
        """A virtual server that does not parse must stop generation, not drop
        that consumer's tools from the policy."""
        keep = []
        self.run_gen(base_tree(), keep=keep)
        root = keep[0]
        bad = root / "kubernetes/apps/mcp-system/mcp-gateway/app/mcpvirtualserver-two.yaml"
        bad.write_text("---\napiVersion: mcp.kuadrant.io/v1\nkind: MCPVirtualServer\nmetadata: {name: two\n")
        for extra in ([], ["--check"]):
            res = subprocess.run([sys.executable, str(SCRIPT), "--root", str(root), *extra],
                                 capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("does not parse", res.stderr)

    def test_undecodable_route_file_fails_loudly(self):
        keep = []
        self.run_gen(base_tree(), keep=keep)
        bad = keep[0] / "kubernetes/apps/mcp-system/mcp-gateway/app/httproute-two.yaml"
        bad.write_bytes(b"---\nkind: HTTPRoute\nmetadata:\n  name: \xff\xfe\n")
        res = subprocess.run([sys.executable, str(SCRIPT), "--root", str(keep[0])],
                             capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("not UTF-8", res.stderr)

    def test_unrelated_unparseable_file_is_ignored(self):
        keep = []
        res, _ = self.run_gen(base_tree(), keep=keep)
        self.assertEqual(res.returncode, 0)
        (keep[0] / "kubernetes/apps/other/app").mkdir(parents=True)
        (keep[0] / "kubernetes/apps/other/app/values.yaml").write_text("key: [unclosed\n")
        res = subprocess.run([sys.executable, str(SCRIPT), "--root", str(keep[0]), "--check"],
                             capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_unknown_consumer_rule_matches_an_absent_header(self):
        """No edge route can produce an absent X-Mcp-Consumer (every consumer route
        sets it; mcp-conformance's test_every_edge_route_sets_the_consumer pins
        that), so no live negative control reaches this rule. It is covered by
        its shape: notValues on the consumer header, which Istio renders as
        not_id(or_ids(header exact ...)). Envoy 1.40 evaluates that as a match
        for an absent or empty header (re-verified 2026-12-15 on a local Envoy:
        tools/call with no, an empty or an unknown x-mcp-consumer -> 403;
        kagent with an allowed pair -> 200). See the design doc, Check E."""
        _, pol = self.run_gen(base_tree())
        rule = pol["mcp-tool-authz-unknown-consumer"]["spec"]["rules"]
        self.assertEqual(len(rule), 1)
        w = self.when(rule[0])
        self.assertEqual(set(w), {"request.headers[x-mcp-method]", "request.headers[x-mcp-consumer]"})
        self.assertNotIn("values", w["request.headers[x-mcp-consumer]"])
        self.assertEqual(w["request.headers[x-mcp-consumer]"]["notValues"], ["one", "two"])

    def test_output_passes_double_quote_style(self):
        keep = []
        self.run_gen(base_tree(), keep=keep)
        text = (keep[0] / OUT).read_text()
        self.assertIn('istio.io/dry-run: "true"', text)
        self.assertNotIn("'", text.split("---", 1)[1])


class EnforcedDenyTest(GenTest):
    """The enforced-deny list: exact, consumer-independent, never dry-run, and
    never allowed to take away a tool a virtual server lists."""

    def test_no_deny_file_means_no_enforced_output(self):
        keep = []
        res, pol = self.run_gen(base_tree(), keep=keep)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("mcp-tool-authz-enforced-deny", pol)
        self.assertFalse((keep[0] / ENF_OUT).exists())

    def test_renders_one_exact_enforced_rule_per_tool(self):
        # alpha_write and beta_rw_drop are in no virtual server.
        res, pol = self.run_gen(enforced_tree(), deny_list=deny("alpha_write", "beta_rw_drop"))
        self.assertEqual(res.returncode, 0, res.stderr)
        p = pol["mcp-tool-authz-enforced-deny"]
        self.assertNotIn("annotations", p["metadata"])  # enforced, not dry-run
        self.assertEqual(p["spec"]["action"], "DENY")
        self.assertEqual(p["spec"]["targetRefs"][0]["name"], "mcp-gateway")
        got = [self.when(r) for r in p["spec"]["rules"]]
        for w in got:
            # exact values only: no consumer condition, no notValues, no wildcard
            self.assertEqual(set(w), {"request.headers[x-mcp-method]", "request.headers[x-mcp-servername]",
                                      "request.headers[x-mcp-toolname]"})
            for cond in w.values():
                self.assertNotIn("notValues", cond)
                self.assertEqual(len(cond["values"]), 1)
                self.assertNotIn("*", cond["values"][0])
            self.assertEqual(w["request.headers[x-mcp-method]"]["values"], ["tools/call"])
        pairs = [(w["request.headers[x-mcp-servername]"]["values"][0], w["request.headers[x-mcp-toolname]"]["values"][0])
                 for w in got]
        # longest prefix wins here too: beta_rw_drop belongs to betarw-tools, not beta-tools
        self.assertEqual(pairs, [("mcp-system/alpha-tools", "write"), ("mcp-system/betarw-tools", "drop")])

    def test_dry_run_policies_are_unchanged_by_the_enforced_list(self):
        _, plain = self.run_gen(enforced_tree())
        _, with_deny = self.run_gen(enforced_tree(), deny_list=deny("alpha_write"))
        for name, p in plain.items():
            self.assertEqual(with_deny[name], p)
            self.assertEqual(p["metadata"]["annotations"], {"istio.io/dry-run": "true"})

    def test_tool_in_a_virtual_server_fails(self):
        res, _ = self.run_gen(enforced_tree(), deny_list=deny("alpha_read"))
        self.assertEqual(res.returncode, 2)
        self.assertIn("a deny must never take a tool away", res.stderr)
        self.assertIn("mcp-system/one", res.stderr)

    def test_tool_of_the_unprefixed_registration_fails(self):
        # esphome_set_secret with no esphome_ registration would fall to home-tools
        res, _ = self.run_gen(enforced_tree(), deny_list=deny("esphome_set_secret"))
        self.assertEqual(res.returncode, 2)
        self.assertIn("unprefixed registration", res.stderr)

    def test_bad_entries_fail(self):
        cases = {
            "wildcard": ({"deny": [{"tool": "alpha_*", "reason": "x", "empty_args_rejected": EVIDENCE}]}, "wildcard"),
            "no reason": ({"deny": [{"tool": "alpha_write"}]}, "needs a `reason`"),
            "no evidence": ({"deny": [{"tool": "alpha_write", "reason": "x"}]}, "needs `empty_args_rejected`"),
            "blank evidence": ({"deny": [{"tool": "alpha_write", "reason": "x", "empty_args_rejected": " "}]},
                               "needs `empty_args_rejected`"),
            "duplicate": (deny("alpha_write", "alpha_write"), "listed twice"),
            "not a list": ({"deny": "alpha_write"}, "top-level `deny:` list"),
            "exactly a prefix": (deny("alpha_"), "exactly the prefix"),
        }
        for name, (dl, msg) in cases.items():
            with self.subTest(case=name):
                res, _ = self.run_gen(enforced_tree(), deny_list=dl)
                self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
                self.assertIn(msg, res.stderr)

    def test_enforced_file_must_be_in_the_kustomization(self):
        res, _ = self.run_gen(base_tree(), deny_list=deny("alpha_write"))
        self.assertEqual(res.returncode, 2)
        self.assertIn("would never be applied", res.stderr)

    def test_check_mode_covers_the_enforced_file(self):
        keep = []
        res, _ = self.run_gen(enforced_tree(), keep=keep, deny_list=deny("alpha_write"))
        self.assertEqual(res.returncode, 0, res.stderr)
        root = keep[0]

        def check():
            return subprocess.run([sys.executable, str(SCRIPT), "--root", str(root), "--check"],
                                  capture_output=True, text=True, check=False)

        self.assertEqual(check().returncode, 0)
        (root / DENY_FILE).write_text("---\n" + yaml.safe_dump(deny("alpha_write", "beta_drop")))
        stale = check()
        self.assertEqual(stale.returncode, 1)
        self.assertIn("authorizationpolicy-tool-authz-enforced.yaml is stale", stale.stderr)
        # An emptied list leaves a stale enforced file behind: --check must flag
        # it, and a plain run removes it.
        (root / DENY_FILE).write_text("---\ndeny: []\n")
        leftover = check()
        self.assertEqual(leftover.returncode, 1)
        self.assertIn("lists no tool", leftover.stderr)
        subprocess.run([sys.executable, str(SCRIPT), "--root", str(root)], check=True, capture_output=True)
        self.assertFalse((root / ENF_OUT).exists())
        self.assertEqual(check().returncode, 0)

    def mirror(self, tree, deny_list=None):
        keep = []
        res, _ = self.run_gen(tree, keep=keep, deny_list=deny_list)
        self.assertEqual(res.returncode, 0, res.stderr)
        return keep[0], json.loads((keep[0] / MIRROR).read_text())

    def test_mirror_lists_each_tool_resolved(self):
        """mcp-conformance Check F reads this: it must name the exact server and
        upstream tool the enforced rule matches."""
        _, doc = self.mirror(enforced_tree(), deny("alpha_write", "beta_rw_drop"))
        self.assertEqual(doc["deny"], [
            {"tool": "alpha_write", "server": "mcp-system/alpha-tools", "upstream": "write"},
            {"tool": "beta_rw_drop", "server": "mcp-system/betarw-tools", "upstream": "drop"},
        ])
        self.assertIn("do not edit by hand", doc["_generated"])

    def test_mirror_is_written_empty_without_a_deny_list(self):
        # The ConfigMap always ships the key, so the file always exists.
        _, doc = self.mirror(base_tree())
        self.assertEqual(doc["deny"], [])

    def test_mirror_must_ship_in_the_conformance_configmap(self):
        cases = {
            "entry missing": [conformance_kust(files=("probe.py=./resources/probe.py",))],
            "wrong key": [conformance_kust(files=("deny.json=./resources/enforced-deny.json",))],
        }
        for name, docs in cases.items():
            with self.subTest(case=name):
                tree = enforced_tree()
                tree[CONF_KUST] = docs
                res, _ = self.run_gen(tree, deny_list=deny("alpha_write"))
                self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
                self.assertIn("mcp-conformance would never see the enforced-deny list", res.stderr)
        tree = enforced_tree()
        del tree[CONF_KUST]
        res, _ = self.run_gen(tree, deny_list=deny("alpha_write"))
        self.assertEqual(res.returncode, 2)
        self.assertIn("does not exist", res.stderr)

    def test_check_mode_covers_the_mirror(self):
        root, doc = self.mirror(enforced_tree(), deny("alpha_write"))
        doc["deny"][0]["upstream"] = "write_v2"  # a hand edit
        (root / MIRROR).write_text(json.dumps(doc, indent=2) + "\n")
        stale = subprocess.run([sys.executable, str(SCRIPT), "--root", str(root), "--check"],
                               capture_output=True, text=True, check=False)
        self.assertEqual(stale.returncode, 1)
        self.assertIn("enforced-deny.json is stale", stale.stderr)

    def test_repo_mirror_matches_the_enforced_list(self):
        repo = SCRIPT.resolve().parent.parent
        doc = json.loads((repo / MIRROR).read_text())
        self.assertEqual(doc["deny"], [{"tool": "esphome_set_secret", "server": "mcp-system/esphome-tools",
                                        "upstream": "set_secret"}])

    def test_repo_enforced_list_is_exact_and_listed_nowhere(self):
        """The real repo: the enforced policy denies exactly esphome set_secret
        and every virtual server leaves it out."""
        repo = SCRIPT.resolve().parent.parent
        text = (repo / ENF_OUT).read_text()
        docs = [d for d in yaml.safe_load_all(text) if d]
        self.assertEqual(len(docs), 1)
        rules = docs[0]["spec"]["rules"]
        self.assertEqual([self.when(r) for r in rules], [{
            "request.headers[x-mcp-method]": {"key": "request.headers[x-mcp-method]", "values": ["tools/call"]},
            "request.headers[x-mcp-servername]": {"key": "request.headers[x-mcp-servername]",
                                                  "values": ["mcp-system/esphome-tools"]},
            "request.headers[x-mcp-toolname]": {"key": "request.headers[x-mcp-toolname]", "values": ["set_secret"]},
        }])
        self.assertNotIn("annotations", docs[0]["metadata"])


if __name__ == "__main__":
    unittest.main()
