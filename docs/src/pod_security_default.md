# Pod Security default for new namespaces

A `MutatingAdmissionPolicy` gives every **new** namespace a default Pod Security
Admission (PSA) level, so a namespace added without a tier is never silently
`privileged`. The per-namespace tiers themselves, and why each sits where it does,
are in [Pod Security Baseline Audit](pod_security_audit.md).

## What it does

`default-pod-security-baseline` (policy + binding) lives in
`kubernetes/flux/meta/pod-security-default.yaml`, delivered by `cluster-config`,
which every tier parent depends on, so it is active before any app namespace is
created.

On namespace **CREATE** it adds `pod-security.kubernetes.io/enforce: baseline` when:

- the namespace has **none** of the `pod-security.kubernetes.io/{enforce,audit,warn}`
  labels, and
- it is not `kube-system`, `kube-public`, `kube-node-lease` or `flux-system`
  (`flux-system` is a deliberate warn/audit-only carve-out, see the audit doc).

It never overwrites or removes a label. Any explicit PSA label, even `warn`
alone, makes the policy stand down.

## Design choices

- **`failurePolicy: Ignore`.** If the CEL ever errors, the namespace is admitted
  unlabelled (the pre-policy behaviour). `Fail` would let a policy bug block
  every namespace create/update, including those Flux needs to repair itself.
- **CREATE only.** Flux server-side-applies namespace manifests every interval.
  Mutating on UPDATE would re-evaluate long-lived namespaces on every unrelated
  write, and any admission-added label would sit outside the manifest in git. On
  CREATE the label is injected once and later applies leave it alone (SSA only
  removes fields the applier previously owned). Existing namespaces are classified
  in git, not by this policy.
- **`baseline`, not `restricted`.** PSA `enforce` only rejects new pods, but pods
  restart constantly, so the default must admit what a normal chart ships.
  `baseline` blocks privileged containers, hostPath, host namespaces and
  dangerous capabilities while admitting ordinary non-hardened apps.

## Opting a namespace into a different level

Set the labels in the namespace's `namespace.yaml`. Explicit labels always win:

```yaml
metadata:
  labels:
    pod-security.kubernetes.io/enforce: restricted   # or privileged
    pod-security.kubernetes.io/enforce-version: latest
    pod-security.kubernetes.io/audit: restricted
    pod-security.kubernetes.io/warn: restricted
```

Before tightening an existing namespace, measure it. This is a server dry-run and
changes nothing; it prints warnings for pods that would violate:

```sh
kubectl label --dry-run=server --overwrite ns <ns> \
  pod-security.kubernetes.io/enforce=restricted
```

Needing `privileged` is legitimate (CSI drivers, node agents, VPN sidecars) but
write it down: pin it explicitly, and say why in a comment next to the label.

## Operating it

- Which namespaces carry the label by default:
  `kubectl get ns -L pod-security.kubernetes.io/enforce`.
- Disable: remove `./pod-security-default.yaml` from
  `kubernetes/flux/meta/kustomization.yaml`. Labels already injected stay on
  their namespaces (they are ordinary labels); remove them in git if wanted.
- A namespace created by an operator or Helm without a PSA label is covered too,
  as long as it is created after the policy exists.

## Rollout inventory (2026-12-06)

Namespaces without an `enforce` label before this change, and what was done:

| Namespace | Baseline violations (server dry-run) | Result |
|---|---|---|
| `ate-system` | yes, hostPath volumes on the node agent DaemonSet | pinned `enforce: privileged` in git, `audit`/`warn: baseline` |
| `podcertificate-controller-system` | none | pinned `enforce: baseline` in git |
| `flux-system` | none (warn/audit `restricted` only, by design) | unchanged, excluded from the policy |
| `cilium-secrets`, `default`, `kube-public`, `kube-node-lease` | none | not git-managed and already existing; the policy does not touch them (CREATE only) |
