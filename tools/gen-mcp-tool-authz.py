#!/usr/bin/env python3
"""Generate the MCP gateway call-time authorization policy (stage 3).

Reads, from the repo manifests:
  - every MCPServerRegistration under kubernetes/ (name, namespace, prefix),
  - every MCPVirtualServer (the tools each consumer may list),
  - the per-consumer edge HTTPRoutes on mcp.${SECRET_DOMAIN} (the routes that
    SET both `X-Mcp-Virtualserver` and `X-Mcp-Consumer`), which bind a
    consumer name to its virtual server,
and writes one Istio AuthorizationPolicy file for the mcp-gateway Istio
Gateway (OUTPUT below). Design and soak: docs/src/mcp_gateway_access_design.md,
"Call-time authorization (stage 3)".

The policy is a set of DENY rules on headers the router (ext_proc) sets after
it parses the JSON-RPC body, plus the consumer header the edge route sets:

  x-mcp-method      tools/call | prompts/get | resources/read | ...
  x-mcp-servername  <namespace>/<registration name>, or mcpBroker for the
                    broker's own meta-tools
  x-mcp-toolname    the upstream tool name: the federated name minus the
                    registration's prefix
  x-mcp-consumer    kagent | laptop | openwebui (set by the edge route)

Policies (one AuthorizationPolicy each, so the shadow policy id in a trace
names the consumer):
  mcp-tool-authz-unknown-consumer
      rule 0: an upstream-routed method whose consumer is not a known one
      (including no header at all).
  mcp-tool-authz-<consumer>
      rule 0: an upstream-routed method to a server outside the consumer's
      server set (the servers its virtual server lists tools from, plus
      mcpBroker).
      rule 1..n: a tools/call to server S whose tool is not in the
      consumer's tool set for S. One rule per server, sorted by name.

The upstream-routed methods are the ones the router sends to a backend:
tools/call, prompts/get and resources/read. initialize, tools/list and the
router's own backend-init hairpin (which it rewrites to
`x-mcp-method: initialize`) never match.

Tool -> server mapping: the longest registration prefix the federated name
starts with (health_rw_ beats health_); a name no prefix matches belongs to
the single unprefixed registration. Two unprefixed registrations, a name
no registration can own, or a tool name containing `*` (Istio reads a
leading or trailing `*` as a wildcard) is an error. mcp-conformance
cross-checks this mapping against the live catalog every run.

Usage:
  tools/gen-mcp-tool-authz.py            write OUTPUT
  tools/gen-mcp-tool-authz.py --check    exit 1 if OUTPUT is stale (CI, pre-commit)
  tools/gen-mcp-tool-authz.py --live     also compare the repo's registrations
                                         and virtual servers with the cluster
                                         (kubectl, read-only); drift is a warning

Stage 4 sets DRY_RUN = False and regenerates. Nothing else changes.
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

# Stage 3 ships the policy in Istio dry-run (shadow) mode; stage 4 flips this.
DRY_RUN = True

OUTPUT = Path("kubernetes/apps/mcp-system/mcp-gateway/app/authorizationpolicy-tool-authz.yaml")
GATEWAY = "mcp-gateway"
POLICY_PREFIX = "mcp-tool-authz-"
UNKNOWN_CONSUMER_POLICY = POLICY_PREFIX + "unknown-consumer"
BROKER_SERVER = "mcpBroker"
UPSTREAM_METHODS = ["tools/call", "prompts/get", "resources/read"]
VS_HEADER = "x-mcp-virtualserver"
CONSUMER_HEADER = "x-mcp-consumer"
MCP_HOST = "mcp.${SECRET_DOMAIN}"
# The controller's write RBAC is a Role bound in this namespace only (the
# post-render patch in mcp-gateway/app/helmrelease.yaml, tracked in #17495).
# It writes in the namespace of every extension, registration and virtual
# server, so one placed anywhere else would fail to reconcile silently.
MCP_NAMESPACE = "mcp-system"
MCP_KINDS = ("MCPGatewayExtension", "MCPServerRegistration", "MCPVirtualServer")


class GenError(Exception):
    pass


# A file holding one of the kinds the policy is generated from. Matched on the
# raw bytes so that a file that does not decode is still recognised.
_KIND_RE = re.compile(rb"""["']?kind["']?\s*:\s*["']?(MCPGatewayExtension|MCPServerRegistration|MCPVirtualServer|HTTPRoute)\b""")


def load_docs(root: Path):
    """Yield (path, doc) for every YAML document under root/kubernetes in a
    file that declares an MCPServerRegistration, MCPVirtualServer or HTTPRoute.

    Such a file that cannot be read, decoded or parsed is a GenError, never a
    skip: silently dropping a virtual server or a consumer route would render a
    policy that is missing (or wrongly denies) a whole consumer."""
    for path in sorted((root / "kubernetes").rglob("*.yaml")):
        try:
            raw = path.read_bytes()
        except OSError as e:
            raise GenError("%s: cannot read: %s" % (path, e)) from e
        if not _KIND_RE.search(raw):
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as e:
            raise GenError("%s: declares an MCP or HTTPRoute kind but is not UTF-8: %s" % (path, e)) from e
        try:
            docs = list(yaml.safe_load_all(text))
        except yaml.YAMLError as e:
            raise GenError("%s: declares an MCP or HTTPRoute kind but does not parse: %s" % (path, e)) from e
        for doc in docs:
            if isinstance(doc, dict):
                yield path, doc


def namespace_of(root: Path, path: Path, doc: dict) -> str:
    ns = (doc.get("metadata") or {}).get("namespace")
    if ns:
        return ns
    parts = path.relative_to(root / "kubernetes").parts
    if len(parts) >= 2 and parts[0] == "apps":
        return parts[1]
    raise GenError("%s: cannot tell the namespace of %s" % (path, doc["metadata"]["name"]))


def read_repo(root: Path):
    """Return (registrations, virtualservers, consumers).

    registrations: list of {"server": "<ns>/<name>", "prefix": str}
    virtualservers: {"<ns>/<name>": [federated tool names]}
    consumers: {consumer: "<ns>/<vs name>"} from the edge routes.
    """
    registrations, virtualservers, consumers = [], {}, {}
    for path, doc in load_docs(root):
        kind = doc.get("kind")
        meta = doc.get("metadata") or {}
        spec = doc.get("spec") or {}
        if kind in MCP_KINDS and namespace_of(root, path, doc) != MCP_NAMESPACE:
            raise GenError(
                "%s: %s %s is in namespace %r; every MCP resource must be in %s, the only "
                "namespace the controller can write in (see #17495)"
                % (path, kind, meta.get("name"), namespace_of(root, path, doc), MCP_NAMESPACE))
        if kind == "MCPServerRegistration":
            ns = namespace_of(root, path, doc)
            registrations.append({"server": "%s/%s" % (ns, meta["name"]), "prefix": spec.get("prefix") or ""})
        elif kind == "MCPVirtualServer":
            ns = namespace_of(root, path, doc)
            virtualservers["%s/%s" % (ns, meta["name"])] = list(spec.get("tools") or [])
        elif kind == "HTTPRoute" and MCP_HOST in (spec.get("hostnames") or []):
            for rule in spec.get("rules") or []:
                sets = {}
                for f in rule.get("filters") or []:
                    if f.get("type") == "RequestHeaderModifier":
                        for h in (f.get("requestHeaderModifier") or {}).get("set") or []:
                            sets[h["name"].lower()] = h["value"]
                if VS_HEADER in sets or CONSUMER_HEADER in sets:
                    if VS_HEADER not in sets or CONSUMER_HEADER not in sets:
                        raise GenError(
                            "%s: route %s sets only one of X-Mcp-Virtualserver / X-Mcp-Consumer; "
                            "every consumer route must set both (a route without the consumer header "
                            "is denied every tools/call once the policy is enforced)" % (path, meta["name"]))
                    consumer = sets[CONSUMER_HEADER]
                    if consumer in consumers and consumers[consumer] != sets[VS_HEADER]:
                        raise GenError("consumer %r is bound to two virtual servers" % consumer)
                    consumers[consumer] = sets[VS_HEADER]
    if not registrations:
        raise GenError("no MCPServerRegistration found under %s/kubernetes" % root)
    if not consumers:
        raise GenError("no consumer route (setting X-Mcp-Consumer) found")
    return registrations, virtualservers, consumers


def build_mapper(registrations):
    prefixed = sorted((r for r in registrations if r["prefix"]), key=lambda r: (-len(r["prefix"]), r["server"]))
    unprefixed = [r["server"] for r in registrations if not r["prefix"]]
    if len(unprefixed) > 1:
        raise GenError("more than one unprefixed registration (%s): tool ownership is ambiguous"
                       % ", ".join(sorted(unprefixed)))
    seen = {}
    for r in prefixed:
        if r["prefix"] in seen:
            raise GenError("prefix %r is used by %s and %s" % (r["prefix"], seen[r["prefix"]], r["server"]))
        seen[r["prefix"]] = r["server"]

    def owner(tool: str):
        for r in prefixed:
            if tool.startswith(r["prefix"]):
                return r["server"], tool[len(r["prefix"]):]
        if unprefixed:
            return unprefixed[0], tool
        raise GenError("tool %r matches no registration prefix and there is no unprefixed registration" % tool)

    return owner


def consumer_sets(registrations, virtualservers, consumers):
    """{consumer: {server: sorted upstream tool names}}"""
    owner = build_mapper(registrations)
    out = {}
    for consumer, vs in sorted(consumers.items()):
        if vs not in virtualservers:
            raise GenError("consumer %r routes to virtual server %s, which is not in the repo" % (consumer, vs))
        per_server = {}
        for tool in virtualservers[vs]:
            if "*" in tool:
                raise GenError("tool %r in %s contains '*', which Istio reads as a wildcard" % (tool, vs))
            server, upstream = owner(tool)
            if not upstream:
                raise GenError("tool %r in %s is exactly the prefix of %s" % (tool, vs, server))
            per_server.setdefault(server, set()).add(upstream)
        out[consumer] = {s: sorted(t) for s, t in sorted(per_server.items())}
    return out


def _when(key, values=None, not_values=None):
    w = {"key": "request.headers[%s]" % key}
    if values is not None:
        w["values"] = list(values)
    if not_values is not None:
        w["notValues"] = list(not_values)
    return w


def _policy(name, rules):
    meta = {
        "name": name,
        "labels": {"app.kubernetes.io/part-of": "mcp-gateway", "app.kubernetes.io/component": "tool-authz"},
    }
    if DRY_RUN:
        meta["annotations"] = {"istio.io/dry-run": "true"}
    return {
        "apiVersion": "security.istio.io/v1",
        "kind": "AuthorizationPolicy",
        "metadata": meta,
        "spec": {
            "targetRefs": [{"group": "gateway.networking.k8s.io", "kind": "Gateway", "name": GATEWAY}],
            "action": "DENY",
            "rules": rules,
        },
    }


def build_policies(sets):
    known = sorted(sets)
    docs = [_policy(UNKNOWN_CONSUMER_POLICY, [{"when": [
        _when("x-mcp-method", values=UPSTREAM_METHODS),
        _when(CONSUMER_HEADER, not_values=known),
    ]}])]
    for consumer in known:
        servers = sets[consumer]
        rules = [{"when": [
            _when(CONSUMER_HEADER, values=[consumer]),
            _when("x-mcp-method", values=UPSTREAM_METHODS),
            _when("x-mcp-servername", not_values=sorted([BROKER_SERVER] + list(servers))),
        ]}]
        for server, tools in servers.items():
            rules.append({"when": [
                _when(CONSUMER_HEADER, values=[consumer]),
                _when("x-mcp-method", values=["tools/call"]),
                _when("x-mcp-servername", values=[server]),
                _when("x-mcp-toolname", not_values=tools),
            ]})
        docs.append(_policy(POLICY_PREFIX + consumer, rules))
    return docs


HEADER = """\
# GENERATED by tools/gen-mcp-tool-authz.py -- do not edit by hand.
# Regenerate after changing an MCPVirtualServer, an MCPServerRegistration
# prefix or a consumer edge route: `tools/gen-mcp-tool-authz.py`. CI and
# pre-commit run it with --check.
#
# Call-time authorization for the MCP gateway (stage 3): Istio DENY rules on
# the mcp-gateway Istio Gateway, keyed on the X-Mcp-Consumer header the edge
# route sets and the x-mcp-* headers the router sets after parsing the
# JSON-RPC body. A tool a consumer's virtual server does not list is denied
# on tools/call, not just hidden from tools/list.
#
# {mode}
#
# Design, rule semantics and how to read the soak:
# docs/src/mcp_gateway_access_design.md ("Call-time authorization (stage 3)").
"""

MODE_DRY = ("istio.io/dry-run: \"true\": SHADOW MODE. Nothing is denied. Envoy records\n"
            "# what it would deny (shadow stats, trace tags). Stage 4 removes the\n"
            "# annotation by setting DRY_RUN = False in the generator.")
MODE_ENFORCED = "ENFORCED. A matching request gets 403 \"RBAC: access denied\"."


SCHEMA = ("# yaml-language-server: $schema=https://raw.githubusercontent.com/datreeio/CRDs-catalog/"
          "main/security.istio.io/authorizationpolicy_v1.json\n")


class _Dumper(yaml.SafeDumper):
    """SafeDumper that quotes with double quotes (the repo's yamllint rule)."""

    def choose_scalar_style(self):
        style = super().choose_scalar_style()
        return '"' if style == "'" else style


def render(docs) -> str:
    out = HEADER.format(mode=MODE_DRY if DRY_RUN else MODE_ENFORCED)
    for d in docs:
        out += "---\n" + SCHEMA + yaml.dump(d, Dumper=_Dumper, sort_keys=False,
                                            default_flow_style=False, width=1000)
    return out


def generate(root: Path) -> str:
    registrations, virtualservers, consumers = read_repo(root)
    return render(build_policies(consumer_sets(registrations, virtualservers, consumers)))


def live_drift(root: Path) -> list[str]:
    registrations, virtualservers, _ = read_repo(root)
    warnings = []

    def kget(kind):
        out = subprocess.run(["kubectl", "get", kind, "-A", "-o", "json"], capture_output=True, text=True, check=True)
        return json.loads(out.stdout).get("items", [])

    live_regs = {"%s/%s" % (i["metadata"]["namespace"], i["metadata"]["name"]): (i.get("spec") or {}).get("prefix") or ""
                 for i in kget("mcpserverregistrations.mcp.kuadrant.io")}
    repo_regs = {r["server"]: r["prefix"] for r in registrations}
    for s in sorted(set(live_regs) | set(repo_regs)):
        if s not in repo_regs:
            warnings.append("registration %s is live but not in the repo" % s)
        elif s not in live_regs:
            warnings.append("registration %s is in the repo but not live (not merged or not reconciled yet?)" % s)
        elif live_regs[s] != repo_regs[s]:
            warnings.append("registration %s prefix: repo %r, live %r" % (s, repo_regs[s], live_regs[s]))
    live_vs = {"%s/%s" % (i["metadata"]["namespace"], i["metadata"]["name"]): sorted((i.get("spec") or {}).get("tools") or [])
               for i in kget("mcpvirtualservers.mcp.kuadrant.io")}
    for v in sorted(set(live_vs) | set(virtualservers)):
        if sorted(virtualservers.get(v, [])) != live_vs.get(v, []):
            warnings.append("virtual server %s differs between the repo and the cluster" % v)
    return warnings


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    ap.add_argument("--root", default=".", help="repo root (default: .)")
    ap.add_argument("--check", action="store_true", help="exit 1 if the generated file is stale")
    ap.add_argument("--live", action="store_true", help="also compare repo CRs with the live cluster")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        text = generate(root)
    except GenError as e:
        print("gen-mcp-tool-authz: ERROR: %s" % e, file=sys.stderr)
        return 2
    target = root / OUTPUT
    if args.check:
        current = target.read_text() if target.exists() else ""
        if current != text:
            diff = difflib.unified_diff(current.splitlines(True), text.splitlines(True),
                                        str(OUTPUT), str(OUTPUT) + " (generated)", n=1)
            sys.stdout.writelines(list(diff)[:60])
            print("\ngen-mcp-tool-authz: %s is stale. Run tools/gen-mcp-tool-authz.py and commit the result."
                  % OUTPUT, file=sys.stderr)
            return 1
    else:
        target.write_text(text)
        print("wrote %s" % OUTPUT)
    if args.live:
        try:
            for w in live_drift(root):
                print("gen-mcp-tool-authz: WARN (live): %s" % w, file=sys.stderr)
        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            print("gen-mcp-tool-authz: WARN: live check failed: %s" % e, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
