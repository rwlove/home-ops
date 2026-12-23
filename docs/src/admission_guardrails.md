# Admission guardrails (ValidatingAdmissionPolicy)

Four native `ValidatingAdmissionPolicy` objects (CEL, no Kyverno or Gatekeeper)
guard the changes that would widen the cluster's attack surface. They live in
`kubernetes/flux/meta/vap-*.yaml`, delivered by `cluster-config` alongside the
[Pod Security default](pod_security_default.md) policy.

**Status (2026-12-23).** All four bindings are `validationActions: [Deny, Audit]`:
a violating request is rejected and recorded in the API server audit log.
`restrict-cluster-admin-bindings`, `restrict-external-gateway-routes` and
`restrict-loadbalancer-services` flipped on 2026-12-17 (#17147), after a
Warn+Audit soak (2026-12-10 to 12-17, including the 12-16 node drains) with zero
violations. `restrict-privileged-workloads` flipped last, on 2026-12-23, because
it sees the most pod churn: its audit trail showed zero violations from 12-12 to
12-23 (about 7,000 audited pod creates a day, the 12-16 node drains included),
and every live privileged, host-namespace or `hostPath` pod was already in an
allowlisted namespace. A server-side dry-run of one deliberate violation per
policy is denied. A Flux-applied violation shows up as a failed Kustomization
apply naming the policy.

Node debug pods (`kubectl debug node/...`, `just k8s node-shell`) are privileged
and use the host namespaces, so they must run in `kube-system`, which the
policy excludes. In any other namespace they are denied. A pod-level
`kubectl debug` with the default profile still works everywhere; `--profile
sysadmin` works only in the namespaces on the privileged allowlist.

| Policy | Guards | Matches |
|---|---|---|
| `restrict-privileged-workloads` | privileged containers, `hostPID`/`hostIPC`, `hostNetwork`, `hostPath` | pod CREATE, `pods/ephemeralcontainers` UPDATE |
| `restrict-external-gateway-routes` | which routes may attach to the external gateway (EXP-4) | HTTPRoute / GRPCRoute CREATE, UPDATE |
| `restrict-cluster-admin-bindings` | who may be bound to `cluster-admin` | ClusterRoleBinding / RoleBinding CREATE, UPDATE |
| `restrict-loadbalancer-services` | where `type: LoadBalancer` Services may exist | Service CREATE, UPDATE |

All four use `failurePolicy: Fail`: these are security gates, and `Ignore`
would let a CEL error silently admit the thing being guarded. The
privileged-workloads policy excludes `kube-system` and `flux-system` from
matching entirely so the CNI and Flux can always recover if a policy bug ever
blocks pod creation.

## Allowlists and why each entry is there

Derived from the live cluster on 2026-12-10, plus Git for workloads that are not
running at that moment. A namespace is on a list only for the class that a
workload there uses.

### Privileged workloads

| Class | Allowed namespaces |
|---|---|
| privileged container, `hostPID`, `hostIPC` | `actions-runner-privileged`, `home`, `longhorn-system`, `network`, `observability`, `rook-ceph`, `storage` |
| `hostNetwork` | `network`, `observability`, `rook-ceph` |
| `hostPath` | the privileged set above, plus `ai`, `ate-system` |

| Namespace | Why |
|---|---|
| `kube-system` (excluded) | Cilium, the GPU stack, node tuning, etcd snapshot/defrag jobs, kube-vip: all four classes |
| `longhorn-system` | instance and engine-image managers and the CSI/share-manager pods are privileged and use hostPath |
| `rook-ceph` | OSDs privileged; CSI node plugins use hostNetwork, hostPID and hostPath; crash collectors use hostPath |
| `observability` | node-exporter (hostNetwork, hostPID, hostPath), smartctl-exporter and the log agent (privileged, hostPath), netdata (hostPath) |
| `network` | multus (hostNetwork, hostPath) and the VPN pod (privileged) |
| `home` | the Frigate, Z-Wave, Zigbee and SDR pods are privileged and mount USB device paths |
| `actions-runner-privileged` | the Docker-in-Docker runner sidecar is privileged by design (scaled to zero between jobs, so not visible live) |
| `storage` | the local-path provisioner's helper pods use hostPath and run privileged (created on demand, so not visible live; from the OpenEBS provisioner source, not observed) |
| `ate-system` | the sandbox node agent mounts host paths |
| `ai` | the agent sandbox pool mounts `/var/lib/ate` (hostPath only, no privileged) |

Hardening candidates the allowlist deliberately does not hide (they are allowed
today, but worth a look): `network/wg-easy` runs privileged, and the `home` USB
workloads are privileged where a device-plugin or narrower capability might do.

### External gateway routes (EXP-4)

The external gateway's HTTPS listener has `allowedRoutes.from: All`, and a
route's own `<name>-public` SecurityPolicy overrides the gateway's default
extAuth. Any namespace could therefore publish an unauthenticated route to the
internet.

The policy allowlists the exact `namespace/name` of every route whose
`parentRefs` name the external gateway:

`auth/authelia`, `collab/obsidian-couchdb`, `flux-system/github-webhook`,
`home/home-assistant`, `media/gonic`, `media/immich`, `network/external` (the
HTTP-to-HTTPS redirect), `observability/kromgo`, `selfhosted/webhook`.

**Why a policy rather than `allowedRoutes.from: Selector`.** A namespace
selector is namespace-granular: labelling `media` for `gonic` would also expose
every future route in `media`. The policy is route-granular, and it leaves the
listener (and so the Envoy data plane) untouched. It only evaluates routes whose
parentRefs name the external gateway, so routes and `-public` SecurityPolicies
for the internal gateway are never matched.

To expose a new app externally, add its `namespace/name` to
`restrict-external-gateway-routes` in the same PR as the route.

### cluster-admin

A binding whose roleRef is the `cluster-admin` ClusterRole must have only these
subjects: the `system:masters` and `kubeadm:cluster-admins` groups, and the
`flux-system` service accounts `kustomize-controller`, `helm-controller` (both via
flux-operator's `cluster-reconciler-flux-system` binding) and `flux-operator`.
These are the four bindings that exist today.

### LoadBalancer Services

Allowed in `databases`, `home`, `mcp-system`, `media`, `network` and
`observability`: exactly the namespaces that hold a LoadBalancer Service today.
Each one takes a Cilium LB-IPAM address advertised over BGP, so a new one is a
deliberate LAN exposure.

## How it was tested

A local kind cluster on the same Kubernetes minor as production (v1.36) with
the policies bound to `[Deny, Audit]`, because a server-side dry run is not a
real admission test. Violating objects were rejected and representative live
objects were admitted: the host-access pods from every allowlisted namespace
(sanitised copies of the live specs), the nine external routes, the four
`cluster-admin` bindings and the fourteen LoadBalancer Services. Edge cases
covered: an allowlisted route name in the wrong namespace, an `external`
gateway reference with no namespace, a route attached to both gateways, a
GRPCRoute, a mixed flux plus unknown subject list, a privileged ephemeral
(debug) container, and a ClusterIP Service patched to LoadBalancer. The shipped
`[Warn, Audit]` form was then re-applied and confirmed to admit the same
violation with a client warning and an audit annotation.

## Watching for violations

Every violation lands in the API server audit log, which Vector ships to Loki as
`{app="kube-apiserver-audit"}` (see [API server audit logging](apiserver_audit_logging.md)).
The annotation key is `validation.policy.admission.k8s.io/validation_failure`.

```logql
# Every violation in the window, with the policy and the message
{app="kube-apiserver-audit"} |= "validation.policy.admission.k8s.io/validation_failure"
  | json
  | line_format "{{.stageTimestamp}} {{.verb}} {{.objectRef_resource}} {{.objectRef_namespace}}/{{.objectRef_name}} {{.user_username}} {{.annotations_validation_policy_admission_k8s_io_validation_failure}}"

# Zero-violation check (an empty result is zero), per policy over 7 days
sum by (policy) (count_over_time({app="kube-apiserver-audit"}
  |= "validation.policy.admission.k8s.io/validation_failure"
  | json
  | line_format "{{.annotations_validation_policy_admission_k8s_io_validation_failure}}"
  | regexp `"policy":"(?P<policy>[^"]+)"` [7d]))
```

Pods created by a controller have an empty `objectRef_name` in the audit event;
the policy message carries the pod name (or `generateName*`) and the namespace.

## Flipping to Deny

Per binding, once its query returns nothing for a full week that includes a
Flux-driven change window and a node drain (so DaemonSet and Job pods are
re-created):

1. Edit `validationActions` in the binding to `[Deny, Audit]` (keep `Audit` so
   rejections stay visible).
2. Land it through Git as usual. Flux applies it with no restart.
3. Verify with a deliberate violation from a scratch namespace.

Suggested order, lowest risk first: `restrict-cluster-admin-bindings`,
`restrict-external-gateway-routes`, `restrict-loadbalancer-services`, then
`restrict-privileged-workloads` last (it sees the most pod churn).

## Rollback

Revert the commit and Flux prunes the policy and binding. For an immediate
stop, edit the binding's `validationActions` back to `[Warn, Audit]`, or
delete the binding with the admin kubeconfig (Flux recreates it from Git on its
next reconcile, so suspend `cluster-config` first if the policy itself is
what is broken).
