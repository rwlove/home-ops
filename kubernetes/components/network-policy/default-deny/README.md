# network-policy/default-deny

Reusable kustomize Component providing the namespace-wide
`default-deny` `CiliumNetworkPolicy`. **This component locks down
the namespace.** Pair it with `network-policy/baseline` + per-app
allow overlays; without those, every pod loses all ingress and
egress.

## What this provides

One CNP, `default-deny`, with `endpointSelector: {}` and
`ingressDeny: [{}]` + `egressDeny: [{}]`. Cilium 1.14+ explicit
deny primitive; relies on `enable-non-default-deny-policies=true`
(set cluster-wide in `cilium-config`).

## How a namespace includes it

In the namespace's `kustomization.yaml`, alongside the baseline
component:

```yaml
---
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: <ns>
components:
  - ../../components/network-policy/baseline
  - ../../components/network-policy/default-deny
resources:
  - ./namespace.yaml
  # ...
```

Adjust the relative path to match the namespace's actual depth.

## Pre-flight before adding to a new namespace

The baseline + per-app overlays must cover every legitimate flow
in the namespace, or those flows will be denied the moment this
component lands. Minimum coverage:

- `allow-dns` (baseline) — pods can resolve names
- `allow-apiserver` (baseline) — pods using kube-clients work
- `allow-intra-namespace` (baseline) — sidecar/init/companion deploys talk
- `allow-monitoring-scrape` (baseline) — Prometheus can scrape `/metrics`
- `allow-host-probes` (baseline) — kubelet liveness/readiness/startup probes work
- Pattern A overlay (per-app) — Envoy Gateway → ingress-served apps
- Pattern B/C/etc. overlays per the rollout plan for DB / S3 / external API needs

See `docs/src/networkpolicy_rollout_plan.md` for the full pattern
catalog and which overlays each app needs.

## Enforcement and dry runs

This component is enforced as soon as it lands: adding it to a
namespace puts that namespace into default-deny immediately. There is
no per-policy audit annotation (`policy.cilium.io/audit-mode` is not a
Cilium feature and was removed from this repo).

For a dry run before applying, use Cilium's real audit mode (docs:
<https://docs.cilium.io/en/stable/security/policy/intro/#policy-audit-mode>):
`cilium-dbg endpoint config <endpoint-id> PolicyAuditMode=Enabled` on a
canary pod's endpoint, then watch Hubble for `AUDIT` verdicts. This is
runtime state, not Git-managed. See
`docs/src/cilium_operations.md` § Policy audit mode and
`docs/src/networkpolicy_rollout_plan.md`.

## What this is NOT

- Not for `kube-system` or `flux-system` — explicitly out of scope.
- Not safe to add without the baseline + per-app overlays. Adding
  this component alone breaks every pod in the namespace.
- Not reversible by Cilium's policy ordering — this CNP composes
  with allows via OR semantics, but if no allow matches a flow,
  the flow is dropped.
