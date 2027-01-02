# MCP Gateway Access & Identity Design

Status: **Proposal — 2026-10-01; partially overtaken by events.**
Supersedes, for *current* consumers, the scope of the abandoned
[per-tool-authz proposal](mcp_tool_authz_design.md) (whose subject,
`opencode`, no longer exists). That doc is retained as a postmortem and
its hard constraints carry forward here unchanged.

> ⚠️ **Decision 3 has been reversed.** This doc recommended keeping the
> kagent fleet on *direct* broker access. The fleet was subsequently
> migrated to consume tools **through the gateway** (all 17 agents now
> use the single `mcp-gateway` `RemoteMCPServer`) — see
> [kagent MCP-gateway migration](kagent_mcp_gateway_migration.md).
> Decision 1a (`open-webui` onto a bearer token) also landed (#14657).
>
> **2026-12-10: `open-webui` has its own scoped route.** Open WebUI dials
> `https://mcp.${SECRET_DOMAIN}/openwebui/mcp` (HTTPRoute
> `mcp-gateway-openwebui`). The route rewrites the path to the broker's `/mcp`
> and **sets** `X-Mcp-Virtualserver: mcp-system/openwebui` server-side, so the
> client cannot pick a wider virtual server. Its SecurityPolicy
> (`mcp-gateway-openwebui-jwt`) validates the same Authelia JWT and admits only
> `sub=mcp-openwebui`, Open WebUI's own client (Decision 2's identity split, open
> question 1). The `openwebui` MCPVirtualServer lists only read tools: time,
> memory reads, Prometheus and Grafana metric queries, Home Assistant reads,
> Paperless reads, the music library and NetBox reads. It deliberately has no
> web search, URL fetch or Loki log query: next to private reads, a tool that
> reaches the internet is an exfiltration path for a prompt-injected chat. Open WebUI's old direct
> CNP egress to `mcp-system:8080` was removed.
>
> **Limit:** a virtual server filters `tools/list` only. The broker does not
> check it on `tools/call` (upstream `docs/design/security-architecture.md`), so
> a client that already knows a tool name outside its set can still call it.
> Per-tool call enforcement is stage 3, shipped in dry-run 2026-12-14 and
> enforced since stage 4 on 2026-12-27 (see
> [Call-time authorization](#call-time-authorization-stage-3)), so a call
> outside the set now gets 403. Open WebUI
> admins can also read the route's bearer token from the tool-server config,
> so treat the token as reaching every tool, writes included. The broker
> also falls back to the full catalog for a virtual server it doesn't know. The
> edge refuses any request whose header is not a known virtual server (see
> [Edge virtual-server allowlist](#edge-virtual-server-allowlist)), and the
> mcp-conformance canary flags any scoped profile that lists more tools than its
> virtual server declares.
>
> **2026-12-14: per-consumer identities live; the general route is gone.** The
> kagent fleet, the laptop and mcp-conformance have their own Authelia clients,
> and each consumer dials its own route that pins its virtual server, the same
> shape as Open WebUI. The general `/mcp` route (`mcp-gateway-internal`) and
> its SecurityPolicy (`mcp-gateway-jwt`) were removed, so `/mcp` on the edge
> returns 404. See [Per-consumer identities](#per-consumer-identities).
>
> **2026-12-14: call-time authorization in dry-run (stage 3).** An Istio
> `AuthorizationPolicy` on the `mcp-gateway` Istio Gateway records every
> `tools/call` a consumer makes outside its virtual server, keyed on a consumer
> header its route sets. It denies nothing yet. See
> [Call-time authorization (stage 3)](#call-time-authorization-stage-3).
>
> **2026-12-20: one tool denied for real, ahead of stage 4.** `esphome_set_secret`
> gets a 403 on every consumer route. That's one enforced policy with one exact
> rule, next to the dry-run ones. mcp-conformance Check F proves the 403 on
> every route, every run. See
> [Enforced deny ahead of stage 4](#enforced-deny-ahead-of-stage-4).
>
> **2026-12-27: stage 4, call-time authorization enforced.** The stage 3
> policies lost their `istio.io/dry-run` annotation after a 7-day soak with no
> real call denied. A `tools/call` outside the consumer's virtual server now
> gets 403 `RBAC: access denied`. Two alerts watch it. See
> [Stage 4: what flips](#stage-4-what-flips).

Owner: home-ops
Last updated: 2026-12-20

## Edge virtual-server allowlist

**Why.** The broker fails open on a virtual server it does not know: an absent,
misspelled, not-yet-loaded or comma-joined `X-Mcp-Virtualserver` returns the whole
federated catalog (`internal/broker/filtered_tools_handler.go`,
`applyVirtualServerFilter`). A client that drops the header, or a typo in one,
silently gets every tool. The mcp-conformance probe only *detects* this after the
fact. The edge can refuse it before the request reaches the broker.

**What.** The general route accepts `/mcp*` only when the header exactly equals
one of three virtual servers: `mcp-system/kagent`, `mcp-system/laptop` and
`mcp-system/openwebui`. The fourth virtual server, `mcp-system/concierge`, was
deleted on 2026-12-13: no client sent its header (the laptop `lovenet-concierge`
entry it was made for is gone). Any other request, whether the header is absent,
unknown or comma-joined, matches no rule and gets **404**.

There is one rule per value, and each rule **sets** the header to its own value
before forwarding. A request can carry the header twice. Envoy routes it when
one of the values matches, but the broker reads the *last* value, so
`kagent` followed by an unknown or empty value returned the whole catalog
(1,266 tools) through the canary's first version. Overwriting the header means
the broker only ever sees a single allowlisted value. A request that names two
allowlisted values gets one of them, which is no more than it could ask for
directly. `/openwebui/mcp` is unaffected: its route sets the header server-side.
A new virtual server must be added to the route's match list in the same PR
that creates it, or its clients get 404.

Two side effects to know. A request with no matching header gets 404 whether or
not it carries a valid token, so the `401` an unauthenticated client used to see
now only appears when the header is valid. Header values are compared exactly,
so a trailing space or different case is a 404, not a fall-through.

**Status (2026-12-13).** Cutover applied to `mcp-gateway-internal`. The canary
was proven first and then removed. The allowlist is enforced at the edge only: a
client that dials the broker Service inside the cluster does not pass through it.

**Retired (2026-12-14).** The general route, and this allowlist with it, was
removed in stage 2, step 7 of [Per-consumer identities](#per-consumer-identities).
Every consumer now dials a route that sets its own virtual server, so no client
chooses the header any more. The rest of this section is the history of the
allowlist.

**Rollout.** Two PRs, so the behaviour was proven live before it could cut anyone
off:

1. *Canary.* An additive HTTPRoute, `mcp-gateway-vsgate-canary`,
   served `https://mcp.${SECRET_DOMAIN}/vsgate/mcp`, rewrote the path to the
   broker's `/mcp`, and carried the allowlist. Its SecurityPolicy
   (`mcp-gateway-vsgate-canary-jwt`) was a copy of `mcp-gateway-jwt`. No consumer
   used this path, so nothing changed for anyone. The cases to prove: each of the
   three valid headers returns 200 with its expected tool count; no header, an
   unknown value, a comma-joined value and `concierge` return 404; and a valid
   header followed by an unknown or empty second header returns the first
   value's tool count, never the whole catalog.

   Thirteen cases ran. `kagent`, `laptop` and `openwebui` returned 200 with 206,
   600 and 70 tools. `concierge`, no header, an unknown value, a comma-joined
   value and the wrong case returned 404. Every two-header case returned a single
   allowlisted set. Two findings shaped the cutover. First, the API server
   rejects `ReplacePrefixMatch` on a rule with more than one match, and the first
   canary passed every offline check yet broke the Kustomization on apply, so
   each value got its own rule. Second, without the header overwrite, `kagent`
   followed by an unknown or empty value returned the full 1,266-tool catalog.
2. *Cutover.* The same three rules, minus the path rewrite, moved onto
   `mcp-gateway-internal` (`/mcp`, which also serves `/mcp/stateful`, the path
   kagent uses), the canary route and policy were deleted, and mcp-conformance
   changed as below.

**Conformance.** (Since stage 2, step 5, the probe dials each consumer's own
route; the general-route cases below were replaced at step 7 by a gate that
requires `/mcp` to return 404. See
[Per-consumer identities](#per-consumer-identities).) There is no unscoped session any
more, since the edge refuses it. mcp-conformance now (a) sends eight cases to `/mcp` with a valid token (one
confirm retry before it reports). Five must return 404: no header, an unknown
value, two values comma-joined, the wrong case, and the removed `concierge`
value. Three two-line cases (valid then unknown, valid then empty, unknown then
valid) must return 200 with exactly the first valid value's tool count, as read
by Check A, and fewer tools than the union of the probed catalogs; (b) reads
MCPServerRegistrations and MCPVirtualServers from the Kubernetes API and reports
a registration that a probed virtual server declares tools for but that serves
none in any probed catalog; and (c) reports a scoped profile that lists more
tools than its virtual server declares, or whose virtual server does not exist.
A backend that vanishes from one consumer's catalog but not the others is no
longer caught by (b).

**Rollback.** Revert the cutover PR: the old match-everything `/mcp` rule and
the previous conformance checks come back together.

## Per-consumer identities

**Why.** Until this lands, the laptop, the kagent fleet and mcp-conformance all
mint tokens from one Authelia client, `mcp-gateway`, so every token has
`sub=mcp-gateway`. The general route admits that identity and lets the
`X-Mcp-Virtualserver` header pick the virtual server. Anyone holding one
consumer's token can send another consumer's header value and list that
consumer's tools. Open WebUI already has its own client and route (see the
banner above). This section gives the other consumers the same shape: the
token decides the route, and the route decides the virtual server. The client
has no header to choose.

**What.** Each consumer gets its own Authelia client, HTTPRoute and
SecurityPolicy:

| Consumer | Authelia client (`sub`) | Dials | Route sets virtual server | Admitted `sub` |
|---|---|---|---|---|
| Open WebUI (live) | `mcp-openwebui` | `/openwebui/mcp` | `mcp-system/openwebui` | `mcp-openwebui`, `mcp-conformance` |
| kagent fleet | `mcp-kagent` | `/kagent/mcp/stateful` | `mcp-system/kagent` | `mcp-kagent`, `mcp-conformance` |
| Laptop Claude Code | `mcp-laptop` | `/laptop/mcp/stateful` | `mcp-system/laptop` | `mcp-laptop`, `mcp-conformance` |
| Claude Code CronJobs (unattended, in-cluster) | `mcp-claude-jobs` | `/claude-jobs/mcp/stateful` | `mcp-system/claude-jobs` | `mcp-claude-jobs`, `mcp-conformance` |
| mcp-conformance | `mcp-conformance` | each consumer route | (the route's) | n/a |

Each route rewrites its prefix to the broker's `/mcp` and keeps the rest of the
path, so `/kagent/mcp/stateful` reaches `/mcp/stateful`. Each route **sets**
the header, which overwrites a spoofed value and every extra line. Each
SecurityPolicy validates the Authelia JWT the removed `mcp-gateway-jwt` did
(`aud=mcp-gateway`) and has `defaultAction: Deny` with one allow rule on `sub`.
For a `client_credentials` token Authelia sets `sub` to the client ID
(`Session.GetSubject` in Authelia 4.39 falls back to the client ID when there
is no end user), so the client ID is the identity.

**The Claude Code CronJob lane (`claude-jobs`) is the first unattended consumer.**
Unattended loops previously got no broker access, because the broker had no
per-tool authorization. Stage 4 call-time enforcement (2026-12-27) is what
changes that: the `claude-jobs` virtual server lists 16 tools: eight `flux_*`
read tools (no pod logs), `kubectl_kubectl_get`, `kubectl_kubectl_describe`,
three GitHub issue and PR reads, two memory reads and `notify_notify_rob` (the
recipient-locked email to Rob). A `tools/call` outside that set is denied at the
gateway as it is for every other consumer. The gateway bounds only the lane's
MCP tool surface. The pod also has shell tools and world egress, so the pod's
own permission allowlist and CNP (`ai/claude-jobs`) bound the rest. Pods dial the edge, so the lane's own CNP needs egress to the edge Envoy and no
rule is added in `mcp-system`. The route, SecurityPolicy, virtual server,
generated authz and mcp-conformance profile land first; the Authelia client and
the token rotator follow, so nothing dials the route until then.

**mcp-conformance is admitted on every consumer route.** The probe checks each
consumer's catalog (Check A) and canary calls (Check B) through the path that
consumer really dials. A conformance identity confined to its own virtual
server would lose those per-consumer checks, and the probe is the standing
proof that each virtual server still resolves its tools. This does not widen
exposure: today conformance mints `sub=mcp-gateway` tokens from the shared
client secret, and the general route lets that identity reach every virtual
server, so admitting `mcp-conformance` on every route is the same union, not
a wider one. The broker does not filter `tools/call` by virtual server anyway
(see the limit below). Conformance holds a client secret, which can mint
tokens at will, so a leaked `mcp-conformance-authelia` secret is equivalent to
a leaked `mcp-gateway-authelia` secret today. Give the 1Password item the same
access policy.

This admission is a stage 2 measure only. Once stage 3 enforces `tools/call`
per identity, `mcp-conformance` on every route would be the union of every
consumer's tool set and would defeat that enforcement. Stage 3 must either key
enforcement on the pair (`sub`, route or virtual server), or restrict
conformance to `tools/list` plus its named canary calls. Re-evaluate the
admission when enforcement lands. Stage 3 keys on the route
([Call-time authorization](#call-time-authorization-stage-3)), so conformance
on a route gets that consumer's tools and no more.

**A dedicated conformance virtual server is stage 3, not stage 2.** A canary
virtual server with an out-of-set negative control proves something only once
`tools/call` is enforced per identity. Today the broker would list the control
as absent and still let the probe call it. Build it with the per-tool
enforcement work, where the negative control becomes the regression test.
Stage 3 does without one: Check E sends one negative control through each
consumer's own route instead.

**Limit, unchanged.** This binds an identity to a virtual server for
`tools/list`. It does not stop a token from calling a tool outside its virtual
server by name: the broker does not check the virtual server on `tools/call`.
What stage 2 buys: one consumer's token no longer lists another consumer's
catalog, each consumer can be revoked alone (delete its client) without
touching the others, edge logs attribute requests by route, and per-tool
enforcement later has distinct identities to key on.

The listing isolation is not live when the new routes merge. Until a consumer
flips, its new token still works on the general route, where it can send any
allowlisted header value. Isolation takes effect per consumer, when that
consumer's flip PR adds its `sub` to the general route's deny rule (step 5),
and is complete at step 7.

**Token lifespan.** The new clients reference the existing `mcp-gateway`
custom lifespan (`access_token: 7d`) in
`kubernetes/apps/auth/authelia/app/configmap.yaml`, so no Authelia config
change in Git is needed. Authelia refuses to start when a client names a
lifespan that does not exist, so a per-consumer lifespan must merge (and
Authelia must roll out) **before** any client in 1Password references it.
Editing that ConfigMap restarts Authelia through Reloader.

**Revoking a leaked token.** The tokens are signed JWTs, so Authelia cannot
revoke one before it expires (up to 7 days). Firing that consumer's rotator
mints a replacement, but the leaked token still works. To cut it off, add
its `jti` to a `deny-revoked-<consumer>-tokens` rule above the allow rule in
that consumer's SecurityPolicy, and remove the rule after the token's `exp`.
Rotating the client secret does not help, because tokens already issued stay
valid. The rotators write their Secret with server-side apply. A client-side
`kubectl apply` would keep a copy of the token in the
`last-applied-configuration` annotation, where a metadata-only read leaks it.
That happened on 2026-12-14. `securitypolicy-laptop.yaml` carried a deny
rule for the leaked laptop token's `jti` until it expired on 2026-12-21; the
rule was removed on 2026-12-23.

**Rollout (make before break).** Each step is its own change and is verified
before the next.

1. Rob adds the three clients to the `authelia` 1Password item
   (`OIDC_CLIENTS_YAML`) and creates 1Password items `mcp-kagent-authelia`,
   `mcp-laptop-authelia` and `mcp-conformance-authelia` (fields `client_id`,
   `client_secret`). The ExternalSecret refresh restarts Authelia once (two
   replicas, rolling). Every OIDC login in the cluster depends on Authelia, so
   do it off-peak and clear of the rotators at 23:30, 23:45 and 00:00 EST
   (04:30, 04:45 and 05:00 UTC).
2. This PR: the kagent and laptop routes and SecurityPolicies, and
   `mcp-conformance` admitted on the Open WebUI route. Nothing dials the new
   paths yet, and no token carries the new `sub` values, so nothing changes for
   any consumer.
3. Follow-up PR: the ExternalSecrets read the new 1Password items, so each
   rotator mints from its own client. The secret names the consumers read stay
   the same (`mcp-gateway-jwt-current` for the laptop, `kagent-mcp-gateway-jwt`
   for kagent). This cannot land before step 1: the kagent Kustomization has
   `wait: true`, so an ExternalSecret pointing at a missing item would hold it
   NotReady.
4. Fire each rotator once. Until the first flip, the general route still
   admits every identity except `mcp-openwebui`, so a consumer on a new token
   keeps working on its old URL. That is why `mcp-gateway-jwt` does not deny the new clients yet:
   denying them there would cut kagent off between the token swap and the URL
   change.
5. Flip one consumer at a time to its own route: kagent's RemoteMCPServer URL,
   then the laptop's `lovenet-gateway` URL, then mcp-conformance's profiles
   and edge cases. Each flip PR also adds that consumer's `sub` to the
   `deny-per-route-clients` rule (formerly `deny-openwebui-client`) in
   `securitypolicy.yaml`, and the proof
   includes a 403 for that token on the general route. A flipped consumer has
   already left `/mcp`, so the deny breaks nothing, and it closes the
   cross-consumer window per consumer instead of all at once at step 7.
   The conformance flip ports the edge-gate cases to the per-consumer routes
   (see "Conformance on the per-consumer routes" below). They must be in place
   before step 7, because the general-route cases go away with it. The
   conformance flip is the one that does **not** add its `sub` to the deny
   rule: `mcp-conformance` is admitted on every consumer route, so denying it
   on `/mcp` removes no reach, and the probe still needs `/mcp` to check the
   general route's allowlist while that route exists.
6. After each flip, prove federation: the consumer's route returns its virtual
   server's tool count, a foreign token gets 403 there, and kagent's
   RemoteMCPServer and Agents report discovery and resolved refs.
7. Remove the general route `mcp-gateway-internal` and `mcp-gateway-jwt`.
   `/mcp` then matches no route on the edge and returns 404. The same PR
   deletes the general route's gate (`route: mcp-gateway-internal`) from
   mcp-conformance's `canary-tools.yaml`: its two-line cases expect 200 and
   would then get 404. It is replaced by a gate that sends `/mcp` and
   `/mcp/stateful` with the probe's valid token and a valid header and
   requires 404, so a route that serves `/mcp` again is caught.
8. Retire the `mcp-gateway` client and its 1Password item
   `mcp-gateway-authelia` last.

**Status (2026-12-14).** All eight steps done. The three clients exist, the new
routes are live (#17204), and each rotator mints from its own client (#17206):
the laptop token has `sub=mcp-laptop` and the kagent token `sub=mcp-kagent`.
kagent's RemoteMCPServer dials `/kagent/mcp/stateful` (#17207). The laptop's
Claude Code and opencode entries dial `/laptop/mcp`. mcp-conformance probes
the per-consumer routes and their edge gates (#17213). Before removal the
general route refused `sub=mcp-kagent` (#17208) and `sub=mcp-laptop` (#17212),
and the step 6 matrix passed: each token gets 200 with its own count on its own
route and 403 everywhere else. The general route and `mcp-gateway-jwt` are
removed (#17214). Step 8 retired the shared `mcp-gateway` client: its
ExternalSecret `mcp-gateway-authelia-client` is removed (this change), its
entry is removed from Authelia's `OIDC_CLIENTS_YAML`, and the 1Password item
`mcp-gateway-authelia` is archived (recoverable from the 1Password archive).
The `mcp-gateway` token *lifespan* stays: the per-consumer clients use it.

**Conformance on the per-consumer routes.** mcp-conformance's profiles dial
each consumer's own route: `/kagent/mcp/stateful`, `/laptop/mcp/stateful` and
`/openwebui/mcp`. A profile's `virtualserver` is the set its route must serve.
Its `vs_header` mirrors what the real client sends: the laptop's headersHelper
still sends `mcp-system/laptop`, while kagent and Open WebUI send nothing.
`canary-tools.yaml` holds one edge gate per route (`edge_gates`):

| Route | Cases | Must get |
|---|---|---|
| `mcp-gateway-kagent`, `-laptop`, `-openwebui` | a spoofed header naming another (or an unknown) virtual server; two header lines | 200 with exactly that route's own tool count from Check A |
| same | a path just outside the route's prefix (`/kagent/mcpx`, …) | 404 |
| same | no token; `kagent` also sends an unsigned token | 401 |
| none (the general route, removed at step 7) | `/mcp` and `/mcp/stateful` with a valid token and a valid header; `/mcp` with no header | 404 |

A failing case is confirmed once before it is reported, and the report names
the route. One thing is not probed: the 403 a *foreign* client gets on a
route. `mcp-conformance` is admitted everywhere, and the probe never reads
another consumer's credential (its RBAC has no `secrets` verb). That 403 is
proven by hand at each flip (step 6). An automated version would need a
probe-only Authelia client that every route refuses. That means one more
client and one more Authelia restart, so it is left for stage 3, where
`(sub, route)` keying is reworked anyway.

The probe's code and manifest ship in the `mcp-conformance-scripts`
ConfigMap, which the CronJob mounts. A change takes effect on the next run
(every 15 minutes) and restarts nothing.

**Rollback.** Before step 5, revert the step 2 PR: nothing uses the new routes.
Step 3 reverts on its own: the old shared client still works everywhere. After
a flip, revert that consumer's flip PR: its token still works on the general
route until step 7. After step 7, revert the removal PR to restore the general
route.

## Call-time authorization (stage 3)

**Why.** A virtual server filters `tools/list` only. Any admitted token can
still `tools/call` a tool outside its set if it knows the name. Stage 3 closes
that gap on the call path. It shipped in **dry-run** (Envoy recorded what it
would deny and denied nothing) and stage 4 turned enforcement on after a clean
soak, on 2026-12-27.

**What.** `kubernetes/apps/mcp-system/mcp-gateway/app/authorizationpolicy-tool-authz.yaml`
holds Istio `AuthorizationPolicy` objects (`action: DENY`) that target the
`mcp-gateway` Istio Gateway. `tools/gen-mcp-tool-authz.py` generates the file
from the virtual servers, the registrations and the consumer routes. Never
edit it by hand.

### Why this is not the 2026-08-29 failure

An Istio `AuthorizationPolicy` compiles into Envoy's built-in RBAC HTTP filter.
Nothing is fetched at runtime: there is no wasm module, no OCI pull, no
Authorino and no `FAIL_CLOSE` extension. The
[load-bearing constraint](#the-load-bearing-constraint-from-the-2026-08-29-postmortem)
is about a policy whose *runtime dependency* can fail and take every listener
with it. This policy has no runtime dependency. It still runs on the shared
Envoy, so a wrong rule affects every listener on port 8080 (`mcp` and
`mcps`). That is why it ships in dry-run first and why the conformance probe
checks both directions (below).

### What the rules key on

All four headers are set server-side. A client can send them, but each one is
overwritten before the RBAC filter runs:

| Header | Set by | Value |
|---|---|---|
| `x-mcp-consumer` | the consumer's edge HTTPRoute (`set`, so a client value and any extra lines are replaced) | `kagent`, `laptop`, `openwebui` |
| `x-mcp-method` | the MCP router (ext_proc) | the JSON-RPC method, for example `tools/call` |
| `x-mcp-servername` | the MCP router | `mcp-system/<registration>`, or `mcpBroker` for the broker's own meta-tools |
| `x-mcp-toolname` | the MCP router | the tool name with the registration prefix stripped |

The router's ext_proc filter runs before the RBAC filter: the ext_proc
EnvoyFilter inserts with `INSERT_FIRST`, and in buffered mode the header
mutations it makes in the body phase are visible to later filters. The router
strips `X-Mcp-Virtualserver` before RBAC, which is why the edge route sets a
separate consumer header.

**Keyed on the route, not the token.** Each route admits only its consumer's
Authelia client plus `mcp-conformance`, so the route-derived consumer is the
(`sub`, route) pair that the stage 2 section asked for. A conformance call
through `/kagent/mcp` is evaluated as kagent, through `/laptop/mcp` as the
laptop. Conformance gets no union of every consumer's tools.

### Rules

| Policy | Denies |
|---|---|
| `mcp-tool-authz-unknown-consumer` | `tools/call`, `prompts/get` or `resources/read` whose `x-mcp-consumer` is absent or not a known consumer. An Istio `notValues` matches an absent header. |
| `mcp-tool-authz-<consumer>`, rule 0 | the consumer calling `tools/call`, `prompts/get` or `resources/read` on a server outside its set (`mcpBroker` is always in the set) |
| `mcp-tool-authz-<consumer>`, rules 1..n | the consumer calling `tools/call` on server S with a tool outside its tools for S (one rule per server, as (server, tool) pairs) |

Prompts and resources are not part of a virtual server, so they are scoped by
server only. `initialize`, `tools/list`, `notifications/*` and other methods
are not matched.

### The generator

`tools/gen-mcp-tool-authz.py`:

1. Reads every `MCPServerRegistration` (name, prefix), every
   `MCPVirtualServer`, and every HTTPRoute on `mcp.${SECRET_DOMAIN}` that sets
   both `X-Mcp-Virtualserver` and `X-Mcp-Consumer`. A route that sets only one
   of them is an error.
2. Assigns each federated tool to a server by the longest matching prefix, so
   `health_rw_` beats `health_`. A tool that matches no prefix goes to the one
   unprefixed registration. More than one unprefixed registration, a
   duplicate prefix, a wildcard in a tool name or a tool nobody owns is an
   error.
3. Writes the policies, prefix-stripped. With `DRY_RUN = True` they carry
   the `istio.io/dry-run` annotation; stage 4 set `DRY_RUN = False`.

`--check` fails when the committed file differs from a fresh render. The
pre-commit hook `mcp-tool-authz` and the `Lint` workflow run it, so a
virtual-server edit without a regenerate fails CI. `--live` also compares the
repo registrations and virtual servers with the cluster (warnings only).
Tests: `tools/test-gen-mcp-tool-authz.py`.

The prefix rule is the generator's guess at the broker's routing. Check E3
below proves the guess against the broker's own attribution on every probe run.

### Verification: mcp-conformance Check E

Every 15 minutes, in `mcp-conformance`:

- **E1, negative controls.** One per consumer route
  (`authz_negative_controls` in `canary-tools.yaml`). Each is a read-only
  canary tool *outside* that consumer's virtual server, sent with spoofed
  `X-Mcp-Consumer`, `X-Mcp-Servername` and `X-Mcp-Toolname` naming values the
  consumer *is* allowed. Envoy matches a header if any of its values matches,
  so a surviving client value would turn the deny into an allow. The control
  passes only when the gateway span carries a shadow deny from
  `mcp-tool-authz-<consumer>`. After stage 4 it passes on a 403
  `RBAC: access denied`.
- **E2, no false denies.** Every Check B canary call carries a `traceparent`.
  None of those traces may show a shadow deny, including the router's
  backend-init hairpin.
- **E3, attribution.** `discover_tools` on each route lists tools by server as
  the broker routes them. Any tool the generator would file under a different
  server is a finding.

**No live control for `mcp-tool-authz-unknown-consumer`.** That rule fires on
an absent or unknown consumer header. Every edge route sets the header, and
the probe can reach the gateway only through those routes, so no probe
request can arrive without it. The conformance test
`test_every_edge_route_sets_the_consumer` pins that. The rule is covered in
two other ways. The generator test pins its shape (`notValues` on the
consumer header). A local Envoy 1.40 run of the RBAC config Istio renders for
it (re-run 2026-12-15) gave 403 for a `tools/call` with no, an empty or an
unknown `x-mcp-consumer`, 200 for a known consumer with an allowed pair, and
200 for an `initialize` with no consumer. In production the rule matters for
traffic that bypasses the edge, the path stage 4 gate 2 closes.

The probe reads its own spans from Tempo by trace ID (`/api/traces/<id>`, no
search). A failing verdict is confirmed once on a fresh session before it is
reported. If Tempo is unreachable the check is skipped and logged, not mailed.
The probe sends `User-Agent: mcp-conformance-probe` so the soak query can drop
its deliberate shadow denies.

### Reading the soak

Istio tags the gateway's server span with
`istio.authorization.dry_run.deny_policy.result` (`allowed` or `denied`) and
`istio.authorization.dry_run.deny_policy.name`
(`ns[mcp-system]-policy[mcp-tool-authz-<consumer>]-rule[N]`).
`telemetry-gateway-authz.yaml` adds `mcp.consumer`, `mcp.method`,
`mcp.server` and `mcp.tool` from the four headers.

Daily, in Grafana Explore (Tempo, last 24 hours, table view):

```traceql
{ resource.service.name = "mcp-gateway-istio.mcp-system"
  && span."istio.authorization.dry_run.deny_policy.result" = "denied"
  && span.user_agent != "mcp-conformance-probe"
  && span."mcp.tool" !~ "get_v1_projects|get_flux_instance|get_timestamp" }
| select(span."mcp.consumer", span."mcp.server", span."mcp.tool",
         span."istio.authorization.dry_run.deny_policy.name")
```

The `mcp.tool` filter drops the Check E controls (`canary-tools.yaml`
`authz_negative_controls`). Most of them do not carry the probe's user agent:
the router re-sends them as `mcp-router` or with none, so the user-agent
filter alone leaves them in (found in the 2026-12-27 review).

Tempo's metrics-generator is off, so group the rows by hand (or with
`grafana_search_tempo_traces`). The aggregate counter is in Prometheus:

```promql
sum by (pod) (increase(envoy_http_rbac{namespace="mcp-system", job="mcp-system/mcp-gateway-istio", authz_dry_run_result="denied"}[24h]))
```

Envoy's `rbac.istio_dry_run_deny_.shadow_allowed` / `shadow_denied`
counters reach Prometheus as one metric, `envoy_http_rbac`, with
`authz_dry_run_result` set to `allowed` or `denied`. Both the gateway's own
PodMonitor (`job="mcp-system/mcp-gateway-istio"`) and Istio's cluster-wide
`istio-system/envoy-stats` scrape the same pods, so pin one `job` or every
sum doubles (checked live 2026-12-15).

About 12 an hour come from the three conformance controls. An `allowed`
series above zero proves the policy is attached at all.

How to read a row:

- **A real consumer, a tool it needs.** The virtual server is missing the
  tool. Add it to the virtual server, regenerate, and merge. Stage 4 would
  have broken this call.
- **A real consumer, a tool it should not call.** That is the call stage 4
  exists to stop. Find out why it was made before enforcing.
- **`unknown-consumer`.** A request reached the gateway without a route
  setting the consumer. See the trust gap below.
- **`prompts/get` or `resources/read` on a server outside the set.** Allowed
  by no virtual server today; decide whether that consumer needs the server.

### Reading denies (after stage 4)

Enforced denies count in the same metric with `authz_enforce_result`:

```promql
sum(increase(envoy_http_rbac{namespace="mcp-system", job="mcp-system/mcp-gateway-istio", authz_enforce_result="denied"}[1h]))
```

The conformance probe accounts for about 24 an hour: Check E's 3 controls
plus Check F's 3 enforced-deny calls, every 15 minutes. Anything above that is
a real refused call. Find it in Tempo as a 403 on the gateway span, with the
same control-tool and `esphome_set_secret` exclusions:

```traceql
{ resource.service.name = "mcp-gateway-istio.mcp-system"
  && span.http.status_code = "403"
  && span."mcp.tool" !~ "get_v1_projects|get_flux_instance|get_timestamp|set_secret" }
| select(span."mcp.consumer", span."mcp.server", span."mcp.tool")
```

Read a row as in the soak list above: a missing virtual-server entry is
fixed by adding the tool and regenerating.

**Alerts** (`mcp-system/observability/app/prometheusrule.yaml`, added with
stage 4):

- `MCPGatewayAuthzPolicyDetached` (critical): a gateway pod has ext_proc
  traffic but no RBAC decisions for 30 minutes, held 15 minutes. The policy
  is not attached there, so nothing is refused.
- `MCPGatewayAuthzDenies` (warning): more than 36 enforced denies an hour
  (1.5 times the probe's share) for 2 hours. The stage-3 proposal (more than
  18 an hour of shadow denies) is replaced: the probe alone was already at
  about 24 an hour.

### Known gaps

- **Header trust.** `x-mcp-consumer` is trusted because only the edge Envoy
  should reach the Istio gateway's port 8080. The `allow-host-probes`
  baseline policy admits the host and remote-node identities on every port,
  which let a process on a node reach the gateway directly and send any
  consumer value. Stage 4 gate 2 closed that (#17583, merged 2026-12-25):
  `cnp-ingress-deny.yaml` specs 3 and 4 deny `host` and `remote-node` to the
  gateway's 8080 and the broker's 50051. LAN clients of the gateway's
  `LoadBalancer` IP are not a path: Cilium runs `bpf-lb-mode: dsr` with
  native routing, so they keep their `world` identity, which default-deny
  already drops. What remains:
  - The broker's 8080 stays open to nodes (its readiness probe). In upstream
    v1.2.0 the broker does not forward tool calls, so a node there can list
    the tool catalog (fail-open on an unknown virtual server) and read
    `/status`, but cannot call a tool.
  - The baseline `allow-monitoring-scrape` admits Prometheus on every port,
    including the gateway's 8080. Forging a call that way needs a
    compromised Prometheus.
- **Requests the router does not parse.** A non-JSON or empty body reaches
  the broker with no `x-mcp-*` headers and is not matched. The broker never
  forwards a tool call itself, so this cannot reach a backend. Batch arrays
  get 400 and bodies over the limit get 413 before RBAC.
- **Listing still leaks names.** `discover_tools` shows tool names outside the
  virtual server. That is a listing leak, not a call.
- **Elicitation responses** carry no method and are not matched.

### Enforced deny ahead of stage 4

Some tools no consumer should ever call, whatever the soak shows. Those are
denied now, enforced, instead of waiting for the whole policy to flip.

- **List:** `tools/mcp-tool-authz-enforced-deny.yaml`. Each entry has a
  `tool`, a `reason` and `empty_args_rejected`: where the backend refuses a
  call with arguments `{}` before the tool acts, because Check F sends exactly
  that call every run (see below). Today it holds one tool,
  `esphome_set_secret`, the ESPHome Device Builder's only secrets-writing
  tool.
- **Output:** the generator renders the list into
  `authorizationpolicy-tool-authz-enforced.yaml`: one AuthorizationPolicy,
  `mcp-tool-authz-enforced-deny`, with no `istio.io/dry-run` annotation.
  Each entry becomes one rule with three exact values, `x-mcp-method` =
  `tools/call`, `x-mcp-servername` = the owning registration, and
  `x-mcp-toolname` = the tool minus its prefix. There's no consumer
  condition, so it applies to every route, including traffic that arrives
  with no consumer header.
- **Guards (each one fails the generator, so CI fails):**
  - A listed tool that's in any virtual server. A deny must never take a
    tool away from a consumer that lists it.
  - A tool owned by the unprefixed registration. After a prefix rename, the
    name would otherwise fall to the wrong server and the rule would match
    nothing.
  - A wildcard in a tool name, a missing reason or `empty_args_rejected`,
    or a duplicate entry.
  - The output file missing from the mcp-gateway kustomization, which would
    leave the policy unapplied.
  - The conformance mirror (below) missing from the mcp-conformance
    ConfigMap.
  - `--check` covers all three generated files.
- **Conformance mirror:** the generator also writes
  `mcp-conformance/app/resources/enforced-deny.json`, the same list resolved
  to tool, server and upstream name, and the mcp-conformance ConfigMap ships
  it. Check F reads it, so nothing in the probe names `set_secret`.
- **Same mechanism as stage 3.** The rule keys on the router-set headers that
  Check E's negative controls already prove are overwritten before RBAC. The
  live filter order (`envoy.filters.http.ext_proc` before
  `envoy.filters.http.rbac` on the 8080 listener, stage 4 gate 3) was read
  from `config_dump` on 2026-12-20. Istio renders enforced and dry-run DENY
  policies into the same RBAC filter, as `rules` and `shadow_rules`, so
  adding this leaves the shadow rules unchanged.
- **Gate 2 doesn't block it.** Before gate 2 closed it, the host/remote-node
  path let a node forge `x-mcp-consumer`. That couldn't help a caller bypass
  this rule, because the rule ignores the consumer. The router-set headers are overwritten for
  every caller.

How it was proven before merge (2026-12-20):

- Istio's live rendering of all 61 dry-run rules was reproduced exactly by
  a translation of the generated YAML. That translation, plus this policy,
  ran in a local Envoy: istio/proxyv2 1.32.2 with the production broker
  image as the ext_proc router and the production ESPHome image as the
  backend.
- `esphome_set_secret` got 403 `RBAC: access denied` as laptop, kagent,
  openwebui and with no consumer header. It also got 403 with spoofed
  `x-mcp-toolname`, `x-mcp-servername` and `x-mcp-method` headers.
- `set_secret` on a second registration (the same upstream tool name on a
  different server) was not denied.
- Every other ESPHome call returned 200 for every consumer: `list_devices`,
  `validate_config`, `get_config`, `list_secret_names`, `initialize` and
  `tools/list`.
- The shadow counters were identical with and without the policy.
- With the production policy set alone (no enforced rule), the same
  `set_secret` calls reached the backend.

After merge: a `tools/call` of `esphome_set_secret` through
`/laptop/mcp/stateful` must get 403 `RBAC: access denied`. Read
`envoy_http_rbac` with `authz_enforce_result="denied"` on
`job="mcp-system/mcp-gateway-istio"`, and the
`ns[mcp-system]-policy[mcp-tool-authz-enforced-deny]-rule[0]` key under
`rules` in the RBAC filter's `config_dump`. Check F's own calls count there:
one deny per consumer route per run, so 12 an hour with three routes. A
higher rate means someone else is calling a denied tool.

#### Verification: mcp-conformance Check F

Every 15 minutes, for each tool in the mirror, on each consumer route whose
session opened in Check A, the probe sends `tools/call` with arguments `{}`:

- **403 `RBAC: access denied`:** the deny holds. It also proves the tool is
  still in its backend's catalog. No `tools/list` can show that, because no
  virtual server lists a denied tool, and `discover_tools` is filtered by
  virtual server too. The router answers a name it can't resolve itself
  (`MCP error -32602: Tool not found`, HTTP 200) before the RBAC filter runs,
  so only a tool the router found can get the 403.
- **"Tool not found" while the backend still serves other tools:** finding,
  *enforced-deny tool is gone from its backend*. An upstream rename leaves
  the new name undenied and unlisted, but callable by name. If the whole
  backend is gone, Check A reports it and Check F stays quiet.
- **Anything else** (a 200, the backend's own error, a 5xx): finding,
  *enforced deny not effective*. The policy is missing or detached, or the
  router no longer sets the values the rule matches. The probe's `{}` is
  refused by the backend before the tool acts, so the probe changes nothing
  even then.

A failure is confirmed once on a fresh session before it counts. It's not
held by the previous-run gate. A missing or malformed mirror is a finding
too, so the check can't switch itself off quietly. The calls carry
`User-Agent: mcp-conformance-probe`, so the stage 3 soak query drops their
shadow denies.

How Check F was proven before merge (2026-12-20), against the same local
replica with the production images:

- The probe's own Check F code, pointed at the replica, got 403 on the
  kagent, laptop and Open WebUI routes, with no finding.
- With the enforced policy removed (dry-run policies only), every route
  reported *enforced deny not effective*. The backend answered
  `invalid_args: Missing required argument: name`, and the writable test
  instance's `secrets.yaml` hash didn't change.
- With the list naming a tool the backend doesn't have (a stand-in for an
  upstream rename), every route got "Tool not found" from the router, and
  the probe reported the tool gone from its backend.
- The backend's refusal of `{}` is in its code: in esphome-device-builder
  1.30.2, `ToolRegistry.call` runs `validate_args` before the handler, and
  `set_secret` requires `name` and `value`. The production image is the same
  build.
- A JSON-RPC batch (`[list_devices, set_secret]`, in either order) gets HTTP
  400 `invalid request body` from the router. Batches never reach the RBAC
  filter or a backend, so a batch can't carry a denied call past the rule.

Rollback: revert the PR, or remove the entry and regenerate. That deletes
the policy. It's an xDS push with no restart.

### Stage 4: what flips

Stage 4 does not start until all of these gates hold:

1. **Clean soak.** At least 7 days with no unexplained row in the daily
   query, and Check E green throughout.
2. **Host and remote-node path closed.** *Status: done. #17583 merged 2026-12-25 (`cnp-ingress-deny.yaml` specs 3 and 4). Verified live the same day: SYNs from `host`, `remote-node` and `kube-apiserver` (control-plane, which also carries `remote-node`) sources to the gateway's 8080 and the broker's 50051 were "Policy denied by denylist", the broker's `/readyz` still answered 200, and no probe drops.* Owners: network-operator and
   cypher, in their own PR (not part of stage 3). Add a spec to
   `mcp-gateway/app/cnp-ingress-deny.yaml` on the Istio gateway pod selector
   (`gateway.networking.k8s.io/gateway-name: mcp-gateway`,
   `gateway.istio.io/managed: istio.io-gateway-controller`) with
   `ingressDeny: fromEntities: [host, remote-node]` and `toPorts` 8080/TCP.
   The gateway pods' kubelet probes use 15021, so they are unaffected. For
   the broker, deny 50051/TCP the same way, but **not 8080**: the broker's
   readiness probe is `GET /readyz` on 8080 from the host, so denying 8080
   would take the broker NotReady. The broker's 8080 never sees a tool call
   without passing the gateway, so leaving it open does not weaken the
   policy. Verify with `cilium-dbg monitor --type drop` or Hubble that a
   request from a node to the gateway's 8080 and to its LoadBalancer IP is
   dropped, and that the gateway and broker pods stay Ready.
3. **Filter order proven live.** A `config_dump` from a running
   `mcp-gateway-istio` pod shows `envoy.filters.http.rbac` after the ext_proc
   filter in the 8080 listener's `http_filters`. If RBAC came first it would
   see no router-set headers and the per-tool rules would never match. Dry-run
   would then show no denies at all, which looks like a clean soak.
   Check: `kubectl -n mcp-system exec deploy/mcp-gateway-istio -c istio-proxy
   -- pilot-agent request GET 'config_dump?resource=dynamic_listeners'` and
   read the order of the HTTP filter names.

Then:

1. Set `DRY_RUN = False` in `tools/gen-mcp-tool-authz.py` and regenerate.
   That removes the `istio.io/dry-run` annotation, so the same rules deny.
   Check E's controls then expect a 403.
2. Merge. Rollback is a revert of that PR, which puts the annotation back.

*Status: done 2026-12-27.* The soak review that morning found all three gates
held: 4,433 shadow denies over 7 days, every one a conformance control or a
Check F twin, none from a real kagent, laptop or Open WebUI call (each denied
span read in Tempo); Check E as expected on every run that reported it; the
filter order unchanged on both gateway pods. The flip shipped with the two
alerts in [Reading denies](#reading-denies-after-stage-4).

Risks at the flip: a consumer route that stops setting `X-Mcp-Consumer`
locks that consumer out of every upstream call (the generator refuses such a
route, but a hand edit to the live object would not be caught); an
attribution drift that Check E3 has not yet flagged; legitimate
`prompts/get` or `resources/read` traffic the soak did not see. Istio also
drops a field it cannot apply from a DENY rule (for example on a TCP-only
port), which widens the rule. A dry-run soak shows that as unexpected denies.

### Rollout on merge

- The `proxyStatsMatcher` change in `gateway.yaml` (`.rbac.` counters) is a
  pod-template change: the two `mcp-gateway-istio` pods roll one at a time
  (maxSurge 1, maxUnavailable 0, PDB minAvailable 1).
- The policies and the Telemetry are xDS pushes: a listener update with
  connection drain, no restart. In dry-run they deny nothing.
- The HTTPRoute header additions, the CNPs and the conformance scripts
  restart nothing.

## TL;DR

The MCP gateway federates every server in `mcp-system` (`kubectl_*`,
`omada_*`, `ha_*`, `netbox_*`, `comfyui_*`, …). "Can a policy give different
clients different tools?" splits into **two separable problems**, and
conflating them is what burned the last attempt:

1. **Authentication gap (cheap, safe — recommended now).** The JWT the
   cluster already mints is only enforced on the *external* hostname path.
   In-cluster clients dial the broker Service directly and present **no
   identity at all**. Today `open-webui` reaches the full federated tool
   surface with `auth_type: none`. This is an authn hole, not an authz one,
   and closing it needs no Authorino and no wasm-shim.

2. **Per-tool authorization (expensive, previously caused an outage).**
   Giving *different* clients *different* tools requires Kuadrant/Authorino
   `AuthPolicy`. An earlier implementation
   ([postmortem](mcp_tool_authz_design.md)) attached that policy to the
   shared Istio Gateway and **took the whole MCP path down**. It is viable
   **only on a dedicated Istio `Gateway` object**, and for today's consumer
   set it is probably still disproportionate.

**Recommendation:** do Decision 1 (close the authn door). Treat Decision 2
as gated behind a concrete need for cryptographic, per-client tool
differentiation that does not exist today. Leave the kagent fleet on direct
access (Decision 3) and harden its governance in-repo instead.

## The load-bearing constraint (from the 2026-08-29 postmortem)

Do not re-derive this; it cost a shared-gateway outage to learn:

> Attaching an `AuthPolicy` to the `mcp-gateway` Istio Gateway makes Kuadrant
> install a fail-closed, **gateway-wide** wasm-shim
> (`oci://quay.io/kuadrant/wasm-shim`). A WasmPlugin on a Gateway workload
> applies to **all its listeners**, and under `FAIL_CLOSE` a failed *fetch*
> 5xxes every request. `sectionName` scopes *matching*, not *fault
> isolation* — an additive listener on the same Envoy shares the failure
> domain. Isolation requires a **separate Istio `Gateway` object** (its own
> Envoy).

Any authz design that attaches a policy to the Envoy serving `mcp`/`mcps` is
wrong by construction, regardless of `sectionName`.

## Consumer map as of 2026-10-01 (historical)

Superseded by the status notes at the top. `open-webui` now uses
`/openwebui/mcp` with its own client and the read-tool-only `openwebui` virtual
server, and the kagent fleet goes through the gateway.

| Consumer | Path to tools | Identity / enforcement |
|---|---|---|
| `open-webui` (collab) | **direct → broker Service** `mcp-gateway.mcp-system:8080/mcp` | **`auth_type: none`** — no token, full surface |
| Claude Code laptop shell | external → `mcp.${SECRET_DOMAIN}` → envoy (JWT) → broker | JWT **authn only**, full surface |
| external clients (cloudflared) | → envoy (JWT) → broker | JWT **authn only**, full surface |
| **kagent agents** (ai, `part-of=kagent`) | **direct → each MCP server** `:port`, bypass gateway | per-agent `toolNames` allowlist (**app config**) + L4 CNP |
| kagent controller | direct → each server (reconcile) | L4 CNP only |
| `network-drift` CronJob (ai) | direct → netbox/omada/github/notify | L4 CNP + its own egress pin |

Two shapes of problem: gateway users have **authn but no authz** (full tool
surface once admitted), and the kagent tier **bypasses the gateway
entirely**, with tool scope living in `toolNames` — configuration no central
policy can see or audit. This mirrors the old `opencode` "config, not
enforcement" point: a session/CR can widen its own allowlist.

## Decision 1 — close the authentication side door (recommended)

The JWT `SecurityPolicy` (`securitypolicy.yaml`) binds only to the
`mcp-gateway-internal` HTTPRoute — the external `mcp.${SECRET_DOMAIN}` path
through envoy. The CNP `mcp-gateway-istio-allow` deliberately permits
`fromEntities: cluster` on `:8080`, so in-cluster clients reach the broker
Service directly, below the JWT. `open-webui` does exactly that with
`auth_type: none` (helmrelease.yaml). **The JWT you deploy is trivially
bypassed by anything in-cluster.** Tool ACLs are theater until this is shut.

> **2026-12-10:** `mcp-gateway-jwt` now refuses Open WebUI's own client
> (`sub=mcp-openwebui`, 403) on the general route. That token works only on
> Open WebUI's scoped `/openwebui/mcp` route, so it can't reach the full
> catalog by dialing `/mcp` without the virtual-server header. Every other
> identity is allowed as before.
>
> **2026-12-14:** `mcp-gateway-internal` and `mcp-gateway-jwt` were removed.
> Each consumer route has its own SecurityPolicy that admits only its own client
> (and `mcp-conformance`). See [Per-consumer identities](#per-consumer-identities).

Options, lowest-risk first:

- **1a — route in-cluster clients through the enforced hostname.** Point
  `open-webui` (and any future in-cluster client) at
  `https://mcp.${SECRET_DOMAIN}/mcp` with a bearer token instead of the bare
  broker Service. Reuses the existing envoy `SecurityPolicy`; no new
  components. `open-webui` can carry a token the same way the laptop shell
  does (reuse `mcp-gateway-jwt-current`, or mint it its own client — see
  Decision 2 identities).
- **1b — tighten the CNP** so the broker/istio Service only accepts traffic
  from the envoy gateway, not `fromEntities: cluster`. Forces every client
  onto the enforced path. More blast radius (any client still on the bypass
  breaks at once) — stage behind 1a.

### 1b-ns — same-namespace deny (`cnp-ingress-deny.yaml`)

The cross-namespace bypass is closed (the `fromEntities: cluster` rule was
removed 2026-10-02), but the baseline `allow-intra-namespace` CNP still lets
**every pod in `mcp-system` reach the broker and the Istio gateway pod with no
token**. An unauthenticated `initialize` from an unrelated `mcp-system` pod to
both `mcp-gateway:8080` and `mcp-gateway-istio:8080` returned HTTP 200
(2026-12-13). Because the broker fails open on an absent or unknown
`X-Mcp-Virtualserver` (full catalog) and does not filter `tools/call`, that
path skips the edge JWT and the edge header allowlist entirely.

`mcp-gateway-ingress-deny` (a single CNP; its first two `ingressDeny` specs)
removes it. Cilium deny beats allow, so it overrides the baseline without editing it:

| Target | Only mcp-system source still admitted | Everything else in `mcp-system` |
|---|---|---|
| Broker (`app.kubernetes.io/name=mcp-gateway`) | the Istio gateway pods (`:8080`, ext_proc `:50051`) and `mcp-gateway-controller` (polls `:9090`) | denied |
| Istio gateway pods | the broker (it dials its own private host `mcp-gateway-istio:8080`) and `mcp-gateway-controller` | denied |

The controller exception was added after the first version went live: it
blocked the controller's poll of the broker's `:9090` every few minutes, which
the 9-minute Hubble sample taken before merge had missed. Sample at least an
hour of flows before tightening this policy again.

Other namespaces are untouched because these two specs match only
mcp-system endpoints: the edge Envoy proxies (ns `network`) and Prometheus
(`observability`) keep using their existing allow rules. Specs 3 and 4 (stage
4 gate 2) add a `host`/`remote-node` deny on the gateway's 8080 and the
broker's 50051 only; kubelet probes use the gateway's 15021 and the broker's
8080, so they are unaffected. Rollback is a revert of the PR; Flux removes the CNP.

This is pure authentication: it proves *who* is calling, not *what* they may
call. No Authorino, no wasm-shim, no dedicated gateway. It removes the
largest hole and is a prerequisite for Decision 2 having any meaning.

## Decision 2 — per-tool authorization (gated behind a real need)

This is the "different clients, different tools" ask. The mechanism works;
the deployment shape is the hazard.

### Mechanism (unchanged from the postmortem)

The MCP Router extracts the tool name from the JSON-RPC body and sets
`x-mcp-toolname` **itself** (the client cannot forge it). Authorino
evaluates a predicate against the caller's token claims:

```yaml
authorization:
  tool-access-check:
    patternMatching:
      patterns:
        - predicate: |
            request.headers['x-mcp-toolname'] in (… caller's allowed tools …)
```

`tools/list` filtering is enforced by the same decision via an ES256-signed
"wristband" (`x-authorised-tools`) that Authorino issues and the broker
validates — so a restricted caller cannot even enumerate tools it may not
call.

### Prerequisites specific to this cluster

1. **Enable Kuadrant/Authorino.** Still disabled (`# - kuadrant` in
   `apps/kustomization.yaml`), re-disabled in #13889. Enabling the operator
   alone attaches no policy and is safe; it is the *policy attachment* that
   is dangerous.
2. **A dedicated Istio `Gateway` object** for the authenticated path — its
   own Envoy, so a failed wasm-shim fetch cannot 5xx `mcp`/`mcps`. Not an
   additive listener on the shared gateway (that is the exact 2026-08-29
   failure).
3. **Preload the wasm image into ZOT and pin by digest.** The proximate
   outage trigger was a missing CNP egress for the gateway pod's OCI pull to
   `quay.io:443`. A preloaded, digest-pinned image removes the runtime fetch
   dependency entirely.
4. **Multiple identities.** Done for minting (2026-12-14): Open WebUI
   (`mcp-openwebui`), the laptop rotator (`mcp-laptop`), the kagent rotator
   (`mcp-kagent`) and mcp-conformance (`mcp-conformance`) each mint from their
   own Authelia client. Until a consumer moves to its own route, the general
   route still admits its new identity, so the split is not yet enforced
   there. Previously one Authelia client (`mcp-gateway`) was shared by every
   consumer, and clients that are all the same identity can't be told apart. Give each consumer
   class its own Authelia OIDC client (`mcp-openwebui`, `mcp-claude-laptop`,
   …) so tokens carry a distinct `azp`. Clone the proven
   `mcp-gateway-jwt-rotator` CronJob per client.

### Where the ACL lives

Keep the tool→identity map **in the `AuthPolicy` (GitOps-reviewable)**, not
in an IdP role model. Authelia asserts *which* client via `azp`; Authorino
decides *which tools*. This avoids standing up Keycloak-style client/role
mapping for a handful of homelab consumers:

```yaml
# Illustrative — targetRef MUST be the dedicated gateway, never mcp/mcps.
authorization:
  tool-acl:
    opa:
      rego: |
        client := input.auth.identity.azp
        tool   := input.context.request.http.headers["x-mcp-toolname"]
        allow  { startswith(tool, acl[client][_]) }
        acl := {
          "mcp-openwebui":     ["ha_get_", "music_assistant_", "paperless_get_", "memory_search"],
          "mcp-claude-laptop": [""],   # unrestricted; the operator drives it
          "mcp-external":      ["time_", "search_searxng_"],
        }
```

### Why this is probably not warranted today

The postmortem's second lesson was that the effort was **disproportionate** —
built to constrain one agent that also had a `bash` tool with broad egress,
so it closed the smaller of two doors. The current consumers are no
different: the kagent fleet has `bash` + pinned egress CNPs, and
`open-webui`/the laptop shell are operator-driven. Nobody today needs
*cryptographic, per-client, per-tool* differentiation that the cheaper
controls don't already approximate. Decision 2 should wait for a consumer
that genuinely does (e.g. a semi-trusted external MCP client).

## Decision 3 — the kagent fleet: stay direct, harden governance

> **Reversed (2026-11).** The fleet was migrated *onto* the gateway
> instead — see the banner at the top and
> [kagent_mcp_gateway_migration.md](kagent_mcp_gateway_migration.md).
> The analysis below is retained for its reasoning, not as the decision
> in force.

Moving the 10 agents behind the gateway+policy would make their tool scope a
reviewed GitOps artifact instead of per-CR `toolNames`. Attractive, but
blocked:

- **Statefulness.** Some backends hand out `Mcp-Session-Id` (streamable-HTTP
  session per pod); the Kuadrant broker cannot federate a stateful server
  (home-ops#14362) — which is exactly why Claude Code → kagent already uses a
  *direct* route. Those backends stay direct regardless of policy.
- **Per-agent identity plumbing.** Each agent + the controller + the cron
  would each need an Authelia client and token rotation. Real work for
  marginal gain over the existing L4 CNP + `toolNames`.

**Recommendation:** keep the kagent tier on direct access. Treat the
`toolNames` allowlists as the control surface and govern them in-repo — e.g.
a review check that an agent CR's `toolNames` stays within its declared tier,
and a periodic audit that the live tool set matches Git. This is consistent
with "Git is canonical" without coupling the fleet to the wasm-shim failure
domain.

## Staged plan

| Stage | Action | Risk | Rollback |
|---|---|---|---|
| 1 | Decision 1a — move `open-webui` onto `mcp.${SECRET_DOMAIN}` with a bearer token | Low | revert helmrelease TOOL_SERVER_CONNECTIONS |
| 2 | Decision 1b — tighten broker/istio CNP to envoy-only ingress (cross-namespace done 2026-10-02; same-namespace via `cnp-ingress-deny.yaml`) | Medium (breaks any remaining bypass client) | revert CNP |
| 3 | kagent governance — `toolNames` tier check + live-vs-Git audit | Low | drop the check |
| 4 | *(only if a real need appears)* Decision 2 on a **dedicated** Istio Gateway, ZOT-preloaded digest-pinned wasm, per-client identities | **High — prior outage** | Flux prune; keep policy off `mcp`/`mcps` at all times |

Stages 1–3 deliver essentially all the realistic security value with none of
the outage risk. Stage 4 is explicitly deferred, not scheduled.

## What this does not solve

Tool-level authz bounds what an agent does **through MCP**. It does not bound
the `bash` tool, which reaches anything the pod's egress CNP allows. The CNP
remains the outer boundary; everything here tightens the inner one. Per
`.agents/instructions/automation-routing.md`, the network-layer answer for
unattended work — read-only surface + scoped RBAC, no mutating broker egress
— is the primary control and is not replaced by any of the above. The
`claude-jobs` consumer is the worked case: a read-only virtual server plus the
notify sink, with call-time authorization enforced. The gateway bounds the MCP
path only; the pod's permission allowlist and its egress CNP remain the outer
boundary for everything else.

## Open questions

1. **Decision 1a token for `open-webui`:** reuse the shared
   `mcp-gateway-jwt-current`, or mint `open-webui` its own client now so the
   identity split exists before any authz work?
2. **Does any in-cluster client other than `open-webui` ride the bypass?**
   Audit before Stage 2 flips the CNP.
3. **`x-mcp-toolname` attribute path** under the current mcp-gateway build —
   confirm against the running broker before trusting any Stage 4 predicate
   (upstream reference abstracts it behind Keycloak role mapping).

## References

- [MCP Tool-Level Authorization Design Proposal — ABANDONED (postmortem)](mcp_tool_authz_design.md)
- [Advanced authentication and authorization for MCP Gateway](https://developers.redhat.com/articles/2025/12/12/advanced-authentication-authorization-mcp-gateway)
- [Kuadrant MCP Gateway request flows](https://docs.kuadrant.io/dev/mcp-gateway/docs/design/flows/)
- Prior effort: #13841 (enable operator) · #13885 (Stages 2–4) · #13887 (revert) · #13889 (re-disable)
