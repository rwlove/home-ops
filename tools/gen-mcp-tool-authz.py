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
  x-mcp-consumer    kagent | laptop | openwebui | claude-jobs (set by the edge route)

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

Enforced deny (ENFORCED_DENY_FILE, optional): a short list of federated tool
names that every consumer is denied on tools/call NOW, enforced rather than
dry-run, ahead of stage 4. Written to a second file (ENFORCED_OUTPUT) as one
policy, mcp-tool-authz-enforced-deny, with one rule per tool:
  x-mcp-method = tools/call AND x-mcp-servername = <server>
  AND x-mcp-toolname = <tool minus prefix>
All three are exact values; there is no consumer condition, so it applies to
every route. A listed tool must be owned by a prefixed registration (so a
prefix rename fails here instead of silently keying the wrong server), must
not be in any virtual server (a deny must never take a tool away from a
consumer that lists it), and the output file must be in the mcp-gateway
kustomization (so the policy is actually applied). Each is an error.

Every entry also needs `empty_args_rejected`: evidence that the backend
refuses a tools/call of that tool with arguments {} before the tool acts.
mcp-conformance Check F sends exactly that call on every consumer route,
every run, and requires 403. If the deny ever stops matching, the call
reaches the backend, so it must be harmless there.

Conformance mirror (CONFORMANCE_MIRROR): the same list, resolved to
(federated tool, server, upstream tool), as JSON in the mcp-conformance
ConfigMap, so Check F is driven by this file rather than by a hardcoded
name. Always written (an empty list when nothing is denied); the
mcp-conformance kustomization must ship it in its configMapGenerator.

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
  tools/gen-mcp-tool-authz.py            write every output
  tools/gen-mcp-tool-authz.py --check    exit 1 if any output is stale (CI, pre-commit)
  tools/gen-mcp-tool-authz.py --live     also compare the repo's registrations
                                         and virtual servers with the cluster
                                         (kubectl, read-only); drift is a warning

Stage 4 sets DRY_RUN = False and regenerates. Nothing else changes (the
enforced-deny file is enforced in both stages).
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

# Stage 3 shipped the policy in Istio dry-run (shadow) mode; stage 4 (2026-12-27) enforces it.
DRY_RUN = False

OUTPUT = Path("kubernetes/apps/mcp-system/mcp-gateway/app/authorizationpolicy-tool-authz.yaml")
ENFORCED_OUTPUT = Path("kubernetes/apps/mcp-system/mcp-gateway/app/authorizationpolicy-tool-authz-enforced.yaml")
ENFORCED_DENY_FILE = Path("tools/mcp-tool-authz-enforced-deny.yaml")
ENFORCED_POLICY = "mcp-tool-authz-enforced-deny"
CONFORMANCE_MIRROR = Path("kubernetes/apps/mcp-system/mcp-conformance/app/resources/enforced-deny.json")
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


def _policy(name, rules, dry_run=None):
    dry_run = DRY_RUN if dry_run is None else dry_run
    meta = {
        "name": name,
        "labels": {"app.kubernetes.io/part-of": "mcp-gateway", "app.kubernetes.io/component": "tool-authz"},
    }
    if dry_run:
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


def read_enforced(root: Path):
    """The enforced-deny list as [(tool, reason)]. No file means no list."""
    path = root / ENFORCED_DENY_FILE
    if not path.exists():
        return []
    try:
        doc = yaml.safe_load(path.read_text())
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
        raise GenError("%s: cannot read: %s" % (ENFORCED_DENY_FILE, e)) from e
    entries = (doc or {}).get("deny") if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        raise GenError("%s: expected a top-level `deny:` list" % ENFORCED_DENY_FILE)
    out, seen = [], set()
    for e in entries:
        tool = e.get("tool") if isinstance(e, dict) else None
        reason = e.get("reason") if isinstance(e, dict) else None
        if not isinstance(tool, str) or not tool:
            raise GenError("%s: every entry needs a `tool`" % ENFORCED_DENY_FILE)
        if not isinstance(reason, str) or not reason.strip():
            raise GenError("%s: %s needs a `reason`" % (ENFORCED_DENY_FILE, tool))
        evidence = e.get("empty_args_rejected")
        if not isinstance(evidence, str) or not evidence.strip():
            raise GenError("%s: %s needs `empty_args_rejected`: evidence that the backend refuses a call "
                           "with arguments {} before the tool acts (mcp-conformance sends exactly that call "
                           "every run)" % (ENFORCED_DENY_FILE, tool))
        if "*" in tool:
            raise GenError("%s: %r contains '*', which Istio reads as a wildcard" % (ENFORCED_DENY_FILE, tool))
        if tool in seen:
            raise GenError("%s: %s is listed twice" % (ENFORCED_DENY_FILE, tool))
        seen.add(tool)
        out.append((tool, reason))
    return out


def resolve_enforced(registrations, virtualservers, enforced):
    """[(federated tool, server, upstream tool)] for the enforced-deny list."""
    owner = build_mapper(registrations)
    prefixed = {r["server"] for r in registrations if r["prefix"]}
    resolved = []
    for tool, _ in enforced:
        listed = sorted(v for v, tools in virtualservers.items() if tool in tools)
        if listed:
            raise GenError("%s is in %s but also enforced-denied in %s: a deny must never take a tool "
                           "away from a consumer that lists it. Remove one." % (tool, ", ".join(listed), ENFORCED_DENY_FILE))
        server, upstream = owner(tool)
        if server not in prefixed:
            raise GenError("enforced-deny tool %s maps to the unprefixed registration %s; name a tool of a "
                           "prefixed registration so a prefix rename fails here instead of keying the wrong "
                           "server" % (tool, server))
        if not upstream:
            raise GenError("enforced-deny tool %r is exactly the prefix of %s" % (tool, server))
        resolved.append((tool, server, upstream))
    return resolved


def enforced_rules(resolved):
    """One exact (method, server, tool) DENY rule per enforced tool."""
    return [{"when": [
        _when("x-mcp-method", values=["tools/call"]),
        _when("x-mcp-servername", values=[server]),
        _when("x-mcp-toolname", values=[upstream]),
    ]} for _, server, upstream in resolved]


def _kustomization(root: Path, directory: Path, why: str) -> dict:
    kust = root / directory / "kustomization.yaml"
    if not kust.exists():
        raise GenError("%s does not exist, so %s" % (kust.relative_to(root), why))
    try:
        return yaml.safe_load(kust.read_text()) or {}
    except (OSError, yaml.YAMLError) as e:
        raise GenError("%s: cannot read: %s" % (kust.relative_to(root), e)) from e


def check_kustomization(root: Path):
    why = "the enforced deny would never be applied"
    resources = _kustomization(root, ENFORCED_OUTPUT.parent, why).get("resources") or []
    if "./" + ENFORCED_OUTPUT.name not in resources and ENFORCED_OUTPUT.name not in resources:
        raise GenError("%s is not in %s/kustomization.yaml, so %s" % (ENFORCED_OUTPUT.name, ENFORCED_OUTPUT.parent, why))


def check_conformance_kustomization(root: Path):
    """The mirror must ship in the mcp-conformance ConfigMap, under its own name."""
    app = CONFORMANCE_MIRROR.parent.parent
    why = "mcp-conformance would never see the enforced-deny list"
    want = "%s=./%s" % (CONFORMANCE_MIRROR.name, CONFORMANCE_MIRROR.relative_to(app).as_posix())
    for gen in _kustomization(root, app, why).get("configMapGenerator") or []:
        if want in (gen.get("files") or []):
            return
    raise GenError("%s/kustomization.yaml has no configMapGenerator entry %r, so %s" % (app, want, why))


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


ENFORCED_HEADER = """\
# GENERATED by tools/gen-mcp-tool-authz.py from {source} -- do not edit by hand.
# Edit that file and run `tools/gen-mcp-tool-authz.py`. CI and pre-commit run
# it with --check.
#
# ENFORCED, not dry-run, ahead of stage 4. A tools/call to a listed tool gets
# 403 "RBAC: access denied" on every consumer route. Each rule is three exact
# header values the router (ext_proc) sets after parsing the JSON-RPC body:
# x-mcp-method, x-mcp-servername and x-mcp-toolname (the tool name minus its
# registration prefix). Nothing else is matched: no consumer, no wildcard.
#
# Denied tools:
{tools}
#
# Design: docs/src/mcp_gateway_access_design.md ("Enforced deny ahead of stage 4").
"""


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


def render_enforced(enforced, rules) -> str:
    tools = "\n".join("#   %s: %s" % (t, " ".join(r.split())) for t, r in enforced)
    out = ENFORCED_HEADER.format(source=ENFORCED_DENY_FILE, tools=tools)
    return out + "---\n" + SCHEMA + yaml.dump(_policy(ENFORCED_POLICY, rules, dry_run=False), Dumper=_Dumper,
                                               sort_keys=False, default_flow_style=False, width=1000)


def render_mirror(resolved) -> str:
    doc = {
        "_generated": ("GENERATED by tools/gen-mcp-tool-authz.py from %s -- do not edit by hand. "
                       "mcp-conformance Check F calls each tool with arguments {} through every consumer "
                       "route and requires 403 RBAC." % ENFORCED_DENY_FILE),
        "deny": [{"tool": t, "server": s, "upstream": u} for t, s, u in resolved],
    }
    return json.dumps(doc, indent=2) + "\n"


def generate(root: Path):
    """{output path: text, or None for a file that must not exist}."""
    registrations, virtualservers, consumers = read_repo(root)
    out = {OUTPUT: render(build_policies(consumer_sets(registrations, virtualservers, consumers)))}
    enforced = read_enforced(root)
    resolved = resolve_enforced(registrations, virtualservers, enforced)
    if enforced:
        check_kustomization(root)
        out[ENFORCED_OUTPUT] = render_enforced(enforced, enforced_rules(resolved))
    else:
        out[ENFORCED_OUTPUT] = None
    check_conformance_kustomization(root)
    out[CONFORMANCE_MIRROR] = render_mirror(resolved)
    return out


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
        outputs = generate(root)
    except GenError as e:
        print("gen-mcp-tool-authz: ERROR: %s" % e, file=sys.stderr)
        return 2
    stale = False
    for rel, text in outputs.items():
        target = root / rel
        if args.check:
            current = target.read_text() if target.exists() else None
            if current == text:
                continue
            stale = True
            if text is None:
                print("gen-mcp-tool-authz: %s exists but %s lists no tool. Run tools/gen-mcp-tool-authz.py."
                      % (rel, ENFORCED_DENY_FILE), file=sys.stderr)
                continue
            diff = difflib.unified_diff((current or "").splitlines(True), text.splitlines(True),
                                        str(rel), str(rel) + " (generated)", n=1)
            sys.stdout.writelines(list(diff)[:60])
            print("\ngen-mcp-tool-authz: %s is stale. Run tools/gen-mcp-tool-authz.py and commit the result."
                  % rel, file=sys.stderr)
        elif text is None:
            if target.exists():
                target.unlink()
                print("removed %s" % rel)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
            print("wrote %s" % rel)
    if stale:
        return 1
    if args.live:
        try:
            for w in live_drift(root):
                print("gen-mcp-tool-authz: WARN (live): %s" % w, file=sys.stderr)
        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            print("gen-mcp-tool-authz: WARN: live check failed: %s" % e, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
