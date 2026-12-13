# Apiserver Audit Logging

Every kube-apiserver writes an audit log to `/var/log/kubernetes/audit.log`
on its node. Vector ships it to Loki as `{app="kube-apiserver-audit"}`.

It answers "who changed this": who scaled, patched or deleted a workload,
changed RBAC, a CRD, a namespace or a network policy, and who read which
secret. Pod admissions also carry the Pod Security Admission
`audit-violations` annotation (see [Pod Security Audit](pod_security_audit.md)).

## Where it is configured

| Piece | Source of truth |
|---|---|
| Policy | `init/audit-policy.yaml`, installed at `/etc/kubernetes/audit-policy.yaml` on each control-plane node by `sync_audit_policy` (`init/nodes.sh`) |
| Flags + volumes | `apiServer.extraArgs` / `apiServer.extraVolumes` in the `kube-system/kubeadm-config` ConfigMap, mirrored in `init/clusterconfiguration.yaml` |
| Shipping | `kube_apiserver_audit_source` → `kube_apiserver_audit_label` in the vector agent (`kubernetes/apps/observability/vector/agent/resources/vector.yaml`) |

| Flag | Value |
|---|---|
| `audit-policy-file` | `/etc/kubernetes/audit-policy.yaml` |
| `audit-log-path` | `/var/log/kubernetes/audit.log` |
| `audit-log-maxsize` | `200` (MB per file) |
| `audit-log-maxbackup` | `3` |
| `audit-log-maxage` | `14` (days) |

`kubeadm init`, `kubeadm join` and `kubeadm upgrade` render the apiserver
manifest from that config. `create-cluster.sh` and
`tools/cluster-upgrade/rolling-upgrade.sh` sync the policy first. The
policy is mounted as a hostPath of type `File`, so an apiserver rendered on
a node without the file stays in `ContainerCreating`.

Until 2026-12 the flags were a hand edit to the static manifest on master1
only. The 2026-08-22 `kubeadm upgrade` re-rendered the manifest and dropped
them, and nothing logged for three and a half months. That is why they now
live in the kubeadm config. Never hand-edit the manifest.

## What the policy logs

Rules are first-match. In order:

1. **Dropped (`None`):** health/version/metrics/OpenAPI URLs, leases, event
   objects, token and subject access reviews (self-reviews such as
   `kubectl auth can-i` still log), kubelet node and pod status
   updates, goldilocks' VPA rewrites, the flux substitution webhook's
   Kustomization patches, and service-account `update`/`patch` writes to
   the `/status` subresource of the listed controller-owned kinds (VPA,
   Flux, Longhorn, Rook, CNPG, ExternalSecrets, KEDA, jobs, deployments).
   A human's status edit and every spec write still log; a kind not in the
   list keeps logging its status writes until it is added.
2. **Secrets, every verb, `Metadata`:** who read or changed which secret,
   never its value.
3. **Interactive access, `Metadata`:** `pods/exec`, `pods/attach`,
   `pods/portforward` and `nodes/proxy`. kubectl opens exec, attach and
   port-forward as a websocket GET, so without this rule step 4 drops them
   (it did until 2026-12-13: only the POST-based SPDY exec was logged).
4. **Dropped:** all other reads (`get`, `list`, `watch`).
5. **`RequestResponse`:** pod create/update, RBAC, CRD and namespace
   lifecycle, `NetworkPolicy` / `CiliumNetworkPolicy` /
   `CiliumClusterwideNetworkPolicy` changes.
6. **Everything else, `Metadata`:** every remaining mutation, including
   workload scale/patch/delete.

The first version logged every read and ran at ~127 MB/h per master
(~3 GB/day). Dropping reads and the noisiest writers brought it to ~66 MB/h
across all three masters. Dropping service-account status writes (2026-12-13)
brought it to ~23 MB/h cluster-wide (Loki,
`sum(bytes_over_time({app="kube-apiserver-audit"}[1h]))`), most of it on the
VIP holder, which serves almost every request. At that rate a 200 MB file
rotates in roughly 9 to 10 hours on the VIP holder and much more slowly on
the others, so the live file plus 3 backups hold under 2 days on the busiest
master; Loki keeps 30.

## Querying

```logql
# Who scaled a deployment
{app="kube-apiserver-audit"} | json
  | objectRef_resource="deployments" and objectRef_subresource="scale"
  | line_format "{{.stageTimestamp}} {{.user_username}} {{.verb}} {{.objectRef_namespace}}/{{.objectRef_name}}"

# Everything one identity changed
{app="kube-apiserver-audit"} | json | user_username="system:serviceaccount:<ns>:<sa>"
```

The `node` label is the apiserver that served the request. Requests
through the VIP all land on the VIP holder, so most events come from one
master at a time.

## Changing the flags

Follow [Changing kube-apiserver Flags](control_plane_flags.md): patch the
ConfigMap, mirror `init/clusterconfiguration.yaml`, dry-run render and diff
on each master, then apply one master at a time with the VIP holder last.
Run `just cluster audit-policy-sync` before the first render.

## Changing the policy

The apiserver reads the policy only when it starts.

1. Edit `init/audit-policy.yaml` and merge it.
2. `just cluster audit-policy-sync` copies it to every control-plane node.
3. Restart each apiserver in the order from
   [Changing kube-apiserver Flags](control_plane_flags.md#3-apply-one-master-at-a-time-the-vip-holder-last)
   (non-holders first, move the VIP, then the former holder). The manifest
   does not change, so restart the container:
   `crictl stop $(crictl ps --name kube-apiserver -q)`. The kubelet starts
   it again with the new policy, ~45s.

An invalid policy stops the apiserver from starting: its log shows a
policy parse error. Fix the file, sync it, and stop the container again.
The other two apiservers keep serving while one is down, which is why the
restart goes one master at a time.

## Verify

On each master after a change:

```sh
ssh root@masterN.${SECRET_DOMAIN} 'tail -n 2 /var/log/kubernetes/audit.log'
```

Then in Loki, `count_over_time({app="kube-apiserver-audit"}[5m])` by
`node` should be non-zero for the VIP holder at least.

`KubeApiserverAuditLogSilent` (warning) fires when an apiserver's
`apiserver_audit_event_total` hasn't moved for 6h. That is the regression
that went unnoticed from 2026-08-22 to 2026-12-09: a manifest re-render
without the audit flags. The window is long because an apiserver that just
restarted holds few connections and can go minutes without an audited
write.
