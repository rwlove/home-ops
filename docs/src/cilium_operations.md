# Cilium Operations

Day-2 operator runbook for Cilium networking in this cluster: health
checks, CiliumNetworkPolicy (CNP) triage, BGP peering, and metrics
interpretation. This is the **operate** doc — for *design and
rationale* see the links in each section below; this doc does not
restate them.

Related docs, not duplicated here:

- [NetworkPolicy Rollout Plan](networkpolicy_rollout_plan.md) —
  per-namespace rollout status, the rollout lifecycle and retrospective,
  the app-specific allow-pattern catalog (A–H), and the full Cilium
  gotchas list.
- [Egress Restriction Design](egress_restriction_design.md) — the
  detection-first hybrid approach to outbound-to-internet posture,
  Hubble metric caveats, and the egress-anomaly alerting design.
- [Istio mTLS Rollout Design](mtls_rollout_design.md) — mesh mTLS
  scope (`mcp-system` only today) and its relationship to the
  NetworkPolicy layer.
- [`kubernetes/components/network-policy/baseline/README.md`](https://github.com/rwlove/home-ops/blob/main/kubernetes/components/network-policy/baseline/README.md)
  and
  [`kubernetes/components/network-policy/default-deny/README.md`](https://github.com/rwlove/home-ops/blob/main/kubernetes/components/network-policy/default-deny/README.md)
  — the reusable kustomize Components every namespace's CNP set is
  built from.
- [Debugging](debugging.md) § Networking — the quick-check command
  block this doc expands on.

## Cluster topology in one paragraph

Cilium runs in native routing mode (`routingMode: native`,
`autoDirectNodeRoutes: true`) with `kubeProxyReplacement: true` and
`policyDenyResponse: icmp` — a policy-denied connection gets an
immediate ICMP rejection instead of a silent black hole / timeout.
LoadBalancer IPs come from a `CiliumLoadBalancerIPPool` and are
announced to the home router (`brain`) over BGP using the
three-resource model (`CiliumBGPClusterConfig` +
`CiliumBGPPeerConfig` + `CiliumBGPAdvertisement`) — **not** the
retired `CiliumBGPPeeringPolicy`; if you see that kind anywhere it's
drift, not active config (see
`.agents/instructions/schema.correction.md`). Hubble is enabled
cluster-wide with Relay + UI + a Prometheus-scraped metrics
endpoint, which is what backs the drop alerts in
[Metrics interpretation](#metrics-interpretation) below.

Manifests: `kubernetes/apps/kube-system/cilium/app/values.yaml`
(HelmRelease values) and `kubernetes/apps/kube-system/cilium/config/`
(BGP + LB pool CRs).

## Health checks

```sh
# Overall agent + operator + Hubble status (run against any node's agent)
kubectl -n kube-system exec -it ds/cilium -- cilium status --brief

# Full status, including per-feature detail (BPF maps, IPAM, encryption)
kubectl -n kube-system exec -it ds/cilium -- cilium status

# Per-node agent health (all should report OK)
kubectl -n kube-system get pods -l k8s-app=cilium -o wide

# Cilium's own connectivity test suite (safe, read-only against existing
# pods; does not need the full cilium-cli connectivity-test workload)
kubectl -n kube-system exec -it ds/cilium -- cilium-health status
```

### Endpoint and identity state

An "endpoint" is Cilium's per-pod (or per-host-networked-process)
dataplane object; an "identity" is the security label set an
endpoint resolves to for policy matching. Both are worth checking
when a pod's traffic doesn't behave as its CNPs suggest it should.

```sh
# Endpoints on a given node — look for `state` != ready and any
# 0.0.0.0 IPv4 addr (means IPAM hasn't allocated yet)
kubectl -n kube-system exec -it ds/cilium -- cilium endpoint list

# Detail on a single endpoint (policy revision, identity, enforcement mode)
kubectl -n kube-system exec -it ds/cilium -- cilium endpoint get <endpoint-id>

# All identities Cilium has resolved — cross-reference against
# CNP endpointSelectors and toEndpoints/fromEndpoints label matches
kubectl -n kube-system exec -it ds/cilium -- cilium identity list
```

A pod stuck with a stale identity after a label change is the
classic "I updated the CNP selector but nothing changed" trap —
`cilium endpoint get` shows the identity's labels directly; if they
don't match what the pod currently has, force a resync by deleting
the pod (not the CNP).

### Hubble UI and CLI

```sh
# Port-forward Hubble UI (also reachable via its HTTPRoute if the
# gateway path is up — see kubernetes/apps/kube-system/cilium/app/httproute.yaml)
kubectl -n kube-system port-forward svc/hubble-ui 12000:80

# CLI equivalent — live flow tail across the whole cluster
kubectl -n kube-system exec -it ds/cilium -- hubble observe -f

# Scoped to one namespace, denied traffic only (the triage workhorse —
# see CNP troubleshooting below)
kubectl -n kube-system exec -it ds/cilium -- hubble observe \
  --namespace <ns> --verdict DROPPED --last 100
```

## CiliumNetworkPolicy troubleshooting

This cluster's model, in one line: **default-deny per namespace,
additive allow-CNPs punch narrow holes.** Every locked-down namespace
carries the `network-policy/default-deny` Component (deny-all
ingress+egress) plus the `network-policy/baseline` Component (DNS,
apiserver, intra-namespace, monitoring-scrape, host-probes) plus
per-app overlays for anything else. See the component READMEs linked
above for exactly what each baseline policy covers, and the rollout
plan for the full app-pattern catalog (ingress-only web app, web
app + CNPG database, CNPG + Garage backup, camera ingress,
VPN-routed app, etc.) — don't hand-roll a pattern that already exists
there.

### Finding why a flow is dropped

1. **Confirm it's actually a policy drop, not something else**
   (DNS failure, wrong Service selector, upstream app crash). Rule
   these out first — `hubble observe --verdict DROPPED` only shows
   *policy* drops; a `kubectl exec ... curl` connect refused or DNS
   NXDOMAIN is a different failure class.
2. **Tail Hubble scoped to the destination namespace:**

   ```sh
   kubectl -n kube-system exec -it ds/cilium -- hubble observe \
     --namespace <ns> --verdict DROPPED -f
   ```

   Reproduce the failing request from the source pod while this is
   running.
3. **Read the flow's policy attribution.** With
   `hubble-network-policy-correlation-enabled` on (cluster default),
   each denied flow response carries which policy *would* have
   allowed it and why it didn't match — check `egress_allowed_by` /
   `ingress_denied_by` in the flow's verbose output
   (`hubble observe -o json` for the full field set).
4. **Check the reason code.** `hubble_drop_total{reason=...}` and
   the CLI's printed reason distinguish `POLICY_DENIED` from
   dataplane-level drops (e.g. `INVALID_SOURCE_MAC`,
   `MISSED_TAIL_CALL`) that have nothing to do with your CNP.
5. **List the CNPs actually selecting the pod:**

   ```sh
   kubectl get cnp -n <ns> -o yaml | grep -B5 'endpointSelector'
   kubectl -n kube-system exec -it ds/cilium -- cilium policy get
   ```

   Cross-check label selectors against the pod's actual labels
   (`kubectl get pod <pod> -n <ns> --show-labels`) — a selector typo
   is the single most common cause of "the allow rule is right there
   and it's still dropping."

### Policy audit mode

**Cilium has no per-policy audit mode.** The
`policy.cilium.io/audit-mode: "enabled"` annotation that older versions of
this repo put on the baseline CNPs was never a Cilium feature (it is absent
from the cilium-agent binary as of v1.20.5). Policies carrying it were
enforced as ordinary allows from day one, and nothing ever logged
`DROPPED-AUDITED` (that is not a Hubble verdict). The annotation was removed
on 2026-12-08. Do not add it back; a new CNP is enforced the moment it
merges.

What Cilium does offer (docs: "Policy Audit Mode",
<https://docs.cilium.io/en/stable/security/policy/intro/#policy-audit-mode>):

- **Cluster-wide:** the `policy-audit-mode` agent option. Every endpoint
  allows traffic its policy would deny and reports it. Far too coarse for
  this cluster, and in Cilium 1.19 it was observed to turn enforcement off
  without capturing usable audit verdicts (see the rollout plan gotchas).
- **Per endpoint:** `cilium-dbg endpoint config <endpoint-id>
  PolicyAuditMode=Enabled` run in the cilium-agent pod on the pod's node.
  This is runtime state, not managed by Git; confirm whether it persists
  across agent restarts before relying on it.

```sh
# Audited flows appear in Hubble with verdict AUDIT
kubectl -n kube-system exec -it ds/cilium -- hubble observe \
  --namespace <ns> --verdict AUDIT --last 200
```

For a staged rollout of a new default-deny, prefer: (1) land the allow
overlays first (they are additive), (2) enable per-endpoint audit mode on a
canary pod before the deny reaches it, (3) watch for `AUDIT` verdicts, then
(4) land the deny. Without a canary, treat the merge as the enforcement
point and watch `verdict=DROPPED` with a revert ready.

If you're debugging a namespace that's already enforcing and
traffic is silently vanishing with no Hubble drop at all, suspect
the L7 DNS proxy path (`toFQDNs` needs the `allow-dns` L7 rule to
have populated Cilium's FQDN cache from an observed query first) —
see the baseline README's "Dropping the L7 DNS proxy per-namespace"
section for the mechanics and the opt-out patch.

## Breakglass: open one namespace

When a policy mistake locks a workload out and Flux cannot reconcile a fix in
time, the `breakglass` CiliumClusterwideNetworkPolicy
(`kubernetes/apps/kube-system/cilium/config/breakglass.yaml`) opens it with
one `kubectl label`. It admits all ingress and egress (world, cluster, host,
remote-node, kube-apiserver, plus DNS) for every pod in a namespace labelled
`home-ops.io/breakglass=true`.

It is namespace-only on purpose. A pod-label selector would let anything that
can create pods (Flux, and every operator that templates pods) set the label
and bypass network policy. Far fewer subjects can patch a namespace, and a pod
cannot fake a namespace label.

It selects nothing until a label exists, and it is additive: allow rules
union with the workload's own policy, and explicit `ingressDeny` /
`egressDeny` rules still win. It is a deliberate **out-of-GitOps lever**: the
label lives only in the cluster, so Flux does not remove it.

**Needs Robert's OK before use.** Opening a namespace removes its network
isolation; say which namespace and why.

Open the right side. A flow from A to B is checked on A's egress and on B's
ingress. If B's ingress policy rejects A, labelling A's namespace changes
nothing. Label the destination namespace for an ingress lockout, the source
for an egress lockout, or both when unsure.

Labelling a namespace changes the security identity of every pod in it, so
each node recomputes policy for them. Expect a brief blip; avoid it on
`kube-system` or `rook-ceph` unless they are the thing locked out.

```bash
kubectl label namespace <ns> home-ops.io/breakglass=true
```

Then fix the real policy in Git, merge it, and **remove the label**:

```bash
kubectl label namespace <ns> home-ops.io/breakglass-
```

The label stays until removed: `CiliumBreakglassNamespaceActive` (warning)
fires after 2h, from the label allowlist on kube-state-metrics. Check for
leftovers any time with `kubectl get ns -l home-ops.io/breakglass=true`.

**Timing, measured 2026-12-27 on Cilium 1.20.6** (a throwaway namespace with
the `default-deny` and `baseline` components, as a real namespace has):

- Labelling opened ingress and egress about 8 s later. The components' empty
  `ingressDeny` / `egressDeny` rules do not block it.
- Unlabelling closed ingress in about 9 s and egress in about 25 s. Wait 30 s
  and re-test before trusting that the namespace is closed again.
- Unlabelling also cuts connections opened while the label was on: a
  long-lived TCP stream stopped at the same moment new connections were
  refused. Expect clients to reconnect, and to fail if the real fix has not
  landed yet.
- The `kube_namespace_labels` series appears within one scrape, so
  `CiliumBreakglassNamespaceActive` goes pending at once and clears on
  unlabel.

After a Cilium upgrade, check the lever still works:

1. Create two throwaway namespaces. Render the `default-deny` and `baseline`
   components into one of them; leave the other with no policy. Run a small
   HTTP server pod and a client pod in each.
2. Before labelling: cross-namespace traffic in either direction and egress to
   `world` must be refused, while intra-namespace traffic and DNS must work.
   Probe `world` on TCP 443 (for example a public resolver IP). TCP 80 to those
   addresses is blocked upstream of Cilium even from a namespace with no
   policy, so it proves nothing.
3. Label the policed namespace, confirm all three refused flows now pass,
   unlabel it, wait 30 s, and confirm they are refused again.
4. Delete both namespaces.

## BGP peering and LoadBalancer IPs

This cluster peers Cilium's BGP control plane with the home
router (`brain`) to advertise Service `LoadBalancer` IPs onto the
LAN — no MetalLB, no L2 announcements (`l2announcements.enabled:
false` in the HelmRelease values). The config is the
**three-resource model**:

| Resource | Role |
|---|---|
| `CiliumBGPClusterConfig` | Which nodes run a BGP instance, local ASN, peer list |
| `CiliumBGPPeerConfig` | Per-peer address-family + advertisement selector |
| `CiliumBGPAdvertisement` | What gets advertised (labeled `advertise: bgp`) and to which Services |

Manifests: `kubernetes/apps/kube-system/cilium/config/bgp.yaml`.
The advertisement resource in this cluster uses a deliberately
inverted `NotIn` selector (`fakeSelector NotIn
[will-match-and-announce-all-services]`) to advertise **every**
`LoadBalancer` Service's IP rather than requiring per-Service
opt-in labels — read the selector as "advertise all" rather than a
typical scoped rule.

> The older single-resource `CiliumBGPPeeringPolicy` is retired in
> this cluster (see `.agents/instructions/schema.correction.md`). A
> manifest of that kind in Git is drift, not active config — flag it,
> don't reconcile it as-is.

### Checking peer status

```sh
# BGP peer state — Established is healthy; anything else is down
kubectl -n kube-system exec -it ds/cilium -- cilium bgp peers

# Routes actually being advertised right now
kubectl -n kube-system exec -it ds/cilium -- cilium bgp routes advertised ipv4 unicast

# The CRs themselves — check .status for peering/advertisement conditions
kubectl get ciliumbgpclusterconfig -o yaml
kubectl get ciliumbgppeerconfig -o yaml
kubectl get ciliumbgpadvertisement -o yaml
```

Peer identity in this cluster: the router is referred to as
`<router-hostname>` (`brain`) at `<router-ip>` (LAN gateway address),
peering as `<peer-asn>` against Cilium's `<local-asn>`. Treat the
actual ASNs and IP as network-topology detail owned by
`lovenet-network-configuration` / the network operator persona, not
this repo's public docs.

### LoadBalancer IP pool

```sh
# Pool definition + allocation stats
kubectl get ciliumloadbalancerippool -o yaml

# Which Service holds which LB IP
kubectl get svc -A -o wide | grep LoadBalancer
```

Pool is defined at `kubernetes/apps/kube-system/cilium/config/pool.yaml`
as a single CIDR block. If a new `LoadBalancer` Service comes up
`<pending>` for its external IP, check pool exhaustion first
(`kubectl describe ciliumloadbalancerippool` shows allocated vs
total), then check whether `CiliumBGPAdvertisement`'s selector
actually matches the Service — a Service can hold an allocated IP
that never gets advertised if the advertisement's label selector
was narrowed and no longer matches it.

## Metrics interpretation

Hubble metrics are scraped via the `hubble-metrics` Service
(port 9965) into Prometheus. The enabled metric set (see
`kubernetes/apps/kube-system/cilium/app/values.yaml`) includes
`dns`, `drop`, `tcp`, `flow`, `port-distribution`, `icmp`, and
`http`, with `labelsContext=source_namespace,source_pod` added to
`dns` and `drop` specifically so a query or a drop can be attributed
back to the pod that caused it (the default Hubble metric only
attributes to the observing cilium-agent, which is useless for
per-app triage).

### Policy drops

`hubble_drop_total{reason="POLICY_DENIED"}` is the signal behind
`CiliumPolicyDropsSustained` (warning, >0.5 pkt/s sustained 10m) and
`CiliumPolicyDropBurst` (critical, >200 drops in 2m) — both defined
in
`kubernetes/apps/observability/kube-prometheus-stack/app/prometheusrule-cilium-drops.yaml`,
grouped by `destination_namespace`.

**Known false-positive: ICMP on synchronized restarts.** Both alerts
exclude `protocol="ICMPv4"` from their `rate()`/`increase()`
expressions. A namespace-wide rolling restart (e.g. a batch of image
bumps landing at once) produces a burst of denied ICMPv4 — stale
ARP/neighbor-discovery probes hitting pod IPs that were just
reassigned. No CNP in this cluster permits ICMP ingress at all, so
this traffic is always `POLICY_DENIED` and is never itself the "an
app actually can't reach its dependency" signal — that signal is
always TCP/UDP. If you're staring at a drop-rate graph with an ICMP
spike coinciding with a Renovate batch or a mass pod restart, that's
expected noise, not an incident.

When one of these alerts *does* fire on non-ICMP traffic, treat it
as a real regression: check the most recent CNP-touching merge for
the `destination_namespace` in the alert, then follow the
[CNP troubleshooting](#ciliumnetworkpolicy-troubleshooting) flow
above starting from step 2 (tail Hubble scoped to that namespace).

### Who was dropped talking to what (flow export)

The drop metrics say that a pod is being denied, not by whom. Hubble static
flow export (`hubble.export.static` in the Cilium `values.yaml`) writes every
policy-denied flow (`verdict=DROPPED`, reason `POLICY_DENIED` or `POLICY_DENY`)
to the cilium-agent's stdout, where Vector ships it to Loki as
`app="cilium-agent"`. Flows differing only in source port or time are
aggregated every 30s, so a burst is one line per flow key. Each line is JSON
with the flow under `flow`: source and destination namespace, pod, labels,
identity and IP, destination port, `traffic_direction`, `drop_reason_desc` and
`node_name`.

```logql
# Every policy drop in a namespace, parsed (either side)
{app="cilium-agent"} |= "flow_count" | json msg="message" | line_format `{{.msg}}`
  | json | __error__=""
  | flow_source_namespace="<ns>" or flow_destination_namespace="<ns>"

# Who was denied talking to what: counts by pair and port, last 1h
sum by (src, dst, port, dir) (
  count_over_time(
    {app="cilium-agent"} |= "flow_count" | json msg="message" | line_format `{{.msg}}`
    | json | __error__=""
    | label_format src=`{{.flow_source_namespace}}/{{.flow_source_pod_name}}`,
        dst=`{{.flow_destination_namespace}}/{{.flow_destination_pod_name}}`,
        port=`{{.flow_l4_TCP_destination_port}}{{.flow_l4_UDP_destination_port}}`,
        dir=`{{.flow_traffic_direction}}`
    [1h]
  )
)
```

Notes:

- A peer outside the cluster has no pod name; read `flow_IP_destination`.
- Rolling-restart ICMP noise appears here too; add
  `| flow_l4_ICMPv4_type=""` to drop it.
- Vector stores each agent line inside a JSON envelope, with the original line
  in `message`. The first `json` stage extracts it and the second parses the
  flow. `|= "flow_count"` keeps only exported flows: the aggregation adds a
  `flow.aggregate.*_flow_count` field. `drop_reason_desc` does not work as the
  filter, because the agent's startup flag echo (`--hubble-export-allowlist`)
  also contains it. `__error__=""` drops anything that still isn't JSON.
- Counts are aggregated records (one per flow key per 30s), not packets. The
  per-record flow count is in `flow_aggregate_ingress_flow_count` and
  `flow_aggregate_egress_flow_count`.
- Changing the export settings rewrites `cilium-config` and rolls the agent
  DaemonSet (the datapath persists across the restart).

### Useful ad-hoc queries

```promql
# Drop rate by namespace pair, last 5m
sum by (source_namespace, destination_namespace) (
  rate(hubble_drop_total{reason="POLICY_DENIED", protocol!="ICMPv4"}[5m])
)

# DNS query volume by pod (novel-destination / egress-anomaly base signal —
# see egress_restriction_design.md for how this feeds detection alerting)
sum by (source_namespace, source_pod) (rate(hubble_dns_queries_total[5m]))

# BGP session flap detection (if exported — verify metric name against
# the live cilium-agent /metrics before wiring an alert on it)
cilium_bgp_session_state
```

## Common triage flows

| Symptom | First checks |
|---|---|
| Pod can't reach a Service in another namespace | `hubble observe --verdict DROPPED` scoped to the destination namespace; confirm a CNP in that namespace actually has an ingress rule matching the source's identity/labels, not just that one *exists*. |
| Pod can't reach anything external (egress blocked) | Check for `toFQDNs` without the DNS L7 proxy rule (see the DNS L7 proxy note under [Policy audit mode](#policy-audit-mode)); check `cilium policy get` for the pod's endpoint to confirm the expected egress CNP is actually selecting it; rule out the perimeter (brain firewalld) as a separate hop — see `egress_restriction_design.md` § egress inventory. |
| BGP session down / route not advertised | `cilium bgp peers` for session state; if not `Established`, this is very likely a `brain`-side config or reachability issue — hand off to the network-operator persona rather than iterating on the Cilium CRs. If `Established` but a specific Service's IP isn't advertised, check the `CiliumBGPAdvertisement` selector against that Service's labels. |
| LB IP stuck `<pending>` | Pool exhaustion (`describe ciliumloadbalancerippool`) first, advertisement selector mismatch second. |
| Everything in a namespace went Unready right after a netpol change | Missing `allow-host-probes` baseline policy — kubelet probes get denied under default-deny without it. Confirm the `baseline` Component is actually included in that namespace's `kustomization.yaml`. |
| Alert fired but the app seems fine | Check `protocol` label on the underlying `hubble_drop_total` series — an ICMP-only burst during a restart is the known false-positive above, not a real gap. |

## What this is NOT

- Not a design or rollout-status document — see the linked docs at
  the top for rationale, phasing, and the app-pattern catalog.
- Not a substitute for the component READMEs — this doc assumes you
  already know what `baseline` and `default-deny` provide and
  focuses on diagnosing them live.
- Not a guide to Istio/mTLS troubleshooting — that's a separate mesh
  layer scoped to `mcp-system` today; see `mtls_rollout_design.md`.
