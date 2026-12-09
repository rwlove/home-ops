# network-policy/baseline

Reusable kustomize Component providing the four baseline
`CiliumNetworkPolicy` (CNP) resources every namespace receives as
the first step of the NetworkPolicy rollout. See the full plan:
`docs/src/networkpolicy_rollout_plan.md`.

## What this provides

| Policy | Purpose |
|---|---|
| `allow-dns` | Egress to CoreDNS in `kube-system`. Includes L7 `dns.matchPattern: "*"` which populates the Cilium FQDN cache used by later `toFQDNs:` overlays. |
| `allow-apiserver` | Egress to `reserved:kube-apiserver` entity, port 6443. **Entity selector, not CIDR** — Cilium 1.19 with `policy-cidr-match-mode=""` silently drops apiserver traffic from CIDR-only rules. |
| `allow-intra-namespace` | Pods in the same namespace can talk to each other (ingress + egress). Covers the bjw-s init-container / sidecar / companion-deployment pattern without per-app rules. |
| `allow-monitoring-scrape` | Ingress from the `observability` namespace's Prometheus pod (`app.kubernetes.io/name: prometheus`). |
| `allow-host-probes` | Ingress from `reserved:host` + `reserved:remote-node` so kubelet liveness/readiness/startup probes work after default-deny lands. Without this, every pod under default-deny goes Unready and restarts in a loop. |

All five ship with `enableDefaultDeny.{ingress,egress}: false` — additive only.
These policies do **not** by themselves trigger default-deny.
That happens when the separate `default-deny` companion policy
lands, ~24h later per the rollout plan.

These are ordinary, **enforced** allow policies. Cilium has no
per-policy audit mode, so there is nothing to soak or flip: an allow
policy is non-disruptive because it only adds permitted flows, and
because `enableDefaultDeny: false` stops it from putting a namespace
into default-deny by itself. (An earlier version of this component
carried a `policy.cilium.io/audit-mode` annotation; it was inert and
was removed.)

## How a namespace includes it

In the namespace's `kustomization.yaml`:

```yaml
---
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: <ns>
components:
  - ../../../components/network-policy/baseline
resources:
  - ./namespace.yaml
  # ...
```

Adjust the relative path to match the namespace's actual depth.

## Rollout lifecycle

The intended progression for a namespace adopting this component.
Every step is enforced from the moment it merges; staged rollouts get
their safety from ordering and Hubble observation, not an audit flag.

1. **PR 1 (this component).** Add the `components:` reference. The
   allow-policies are created and enforced. Because every policy is
   `enableDefaultDeny: false` and nothing denies by default in the
   namespace yet, no traffic changes.
2. **Soak (24h minimum).** Watch the Hubble drops dashboard filtered to
   the namespace. Zero drops attributable to these policies is the
   expected steady state.
3. **PR 2.** Add app-specific overlays (Pattern A/B/C/etc. per the
   rollout plan) for ingress, cross-namespace DB connections,
   external FQDN egress, etc.
4. **PR 3 (`default-deny` companion).** Apply the separate
   `default-deny` CNP. **This is when traffic actually starts
   being dropped.** For a real dry run first, use Cilium's audit mode
   (see below); otherwise watch Hubble `verdict=DROPPED` closely and
   be ready to revert.

The component is shared by every namespace that includes it, so
editing a source file here changes all of them at once. Per-namespace
differences belong in the namespace's own `kustomization.yaml`
`patches:`.

### Real Cilium audit options

Cilium audit mode is per endpoint or cluster-wide, never per policy
(see the Cilium docs, "Policy Audit Mode":
<https://docs.cilium.io/en/stable/security/policy/intro/#policy-audit-mode>):

- Cluster-wide: the `policy-audit-mode` agent option. Too coarse for
  this cluster, and in Cilium 1.19 it was observed not to emit usable
  audit verdicts (see the rollout plan gotchas).
- Per endpoint: `cilium-dbg endpoint config <endpoint-id>
  PolicyAuditMode=Enabled` on the agent hosting the pod. It is runtime
  state, not managed by Git; confirm whether it persists across agent
  restarts before relying on it.

Audited flows show up in Hubble with verdict `AUDIT`.

## Dropping the L7 DNS proxy per-namespace

`allow-dns` ships with an L7 `dns.matchPattern: "*"` rule that proxies
every DNS query through cilium-agent. This is required for `toFQDNs:`
egress rules in app overlays to work — Cilium populates the FQDN cache
from observed proxied queries.

The proxy adds latency (one extra hop per query, plus per-query policy
evaluation). For latency-sensitive auth flows it can be enough to break
things — see `auth/kustomization.yaml` where it broke authelia → LLDAP
during a prior rollout. **If a namespace uses no `toFQDNs:` rules at
all, the L7 proxy is dead weight.**

To opt out per-namespace, strip the `rules:` block via a kustomize JSON
patch in the namespace's `kustomization.yaml`:

```yaml
patches:
  - target:
      group: cilium.io
      version: v2
      kind: CiliumNetworkPolicy
      name: allow-dns
    patch: |
      - op: remove
        path: /spec/egress/0/toPorts/0/rules
```

The L4 DNS allow (UDP/TCP 53 to `kube-dns`) remains in effect. Adding a
`toFQDNs:` rule to any policy in the namespace later will silently fail
to match anything — re-add the L7 proxy first.

## The `default-deny` companion

`default-deny` is intentionally **not** in this component. Bundling
them would put every namespace into default-deny on day one,
before its per-app overlays exist.

The default-deny CNP lives as a separate manifest, applied via a
separate PR in the per-namespace Kustomization, after the baseline
has soaked. See `docs/src/networkpolicy_rollout_plan.md` for the
default-deny policy text (uses `ingressDeny: [{}]` /
`egressDeny: [{}]`).

## What this is NOT

- Not a default-deny. Adding this component does not lock down the
  namespace.
- Not a substitute for app-specific egress rules. Real apps need
  Pattern A/B/C/etc. overlays in addition to the baseline.
- Not appropriate for `kube-system` or `flux-system`. Those
  namespaces are explicitly out of scope (rollout plan decision).
