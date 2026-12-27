# Changing kube-apiserver Flags

How to add or change a kube-apiserver flag on the running cluster without
losing it on the next `kubeadm upgrade` and without knocking nodes
NotReady.

## Where flags live

| Stage | Source of truth |
|---|---|
| New cluster (`kubeadm init`) | `apiServer.extraArgs` in `init/clusterconfiguration.yaml` |
| Running cluster | `apiServer.extraArgs` in the `kube-system/kubeadm-config` ConfigMap |
| Per node | `/etc/kubernetes/manifests/kube-apiserver.yaml`, rendered from the ConfigMap |

`kubeadm upgrade` re-renders the manifests from the ConfigMap, so a flag
that only exists in a hand-edited manifest disappears on the next upgrade.
That nearly happened to the kagent pod-certificate feature gates, which
were hand edits on all three components until 2026-12-05, and it did happen
to the audit log flags on 2026-08-22. Never hand-edit the manifest. Change the
ConfigMap, mirror it in `init/clusterconfiguration.yaml`, then render.

The controller-manager and scheduler have the same layout
(`controllerManager.extraArgs`, `scheduler.extraArgs`); render them with
`kubeadm init phase control-plane controller-manager` / `scheduler`.

## Current non-default flags

| Component | Flag | Why |
|---|---|---|
| apiserver | `kubelet-certificate-authority=/etc/kubernetes/pki/ca.crt` | Verifies kubelet serving certificates on logs/exec/port-forward (see [Kubelet Tuning](kubelet_tuning.md#serving-certificates)) |
| apiserver | `audit-policy-file`, `audit-log-path`, `audit-log-maxage`, `audit-log-maxbackup`, `audit-log-maxsize` (+ `audit-policy` / `audit-log` extraVolumes) | Audit log (see [Apiserver Audit Logging](apiserver_audit_logging.md)). The policy file must be on the node before rendering: `just cluster audit-policy-sync` |
| apiserver, controller-manager, scheduler | `profiling=false` | Removes the `/debug/pprof` handlers from the secure ports. Nothing in the repo scrapes pprof. Declared in `init/clusterconfiguration.yaml` (security lockdown 2026-12-10); applied to all three masters 2026-12-13 |
| controller-manager, scheduler | `bind-address=0.0.0.0` | Lets Prometheus scrape :10257 / :10259 from a pod. It also exposes both ports on every node interface; closing that is the host-firewall work in [etcd metrics and the host firewall](#etcd-metrics-and-the-host-firewall) |
| etcd | `listen-metrics-urls=http://0.0.0.0:2381`, `heartbeat-interval=250`, `election-timeout=2500` | Metrics for the kubeEtcd ServiceMonitor; raft timers in [etcd Raft Timer Tuning](etcd_raft_timers.md) |

## Pod-certificate gates (GA in 1.37)

The kagent substrate's pod mTLS certificates use the ClusterTrustBundle,
ClusterTrustBundleProjection and PodCertificateRequest APIs. On 1.36 they were
beta and needed `feature-gates=...=true` on the apiserver, controller-manager,
scheduler and kubelet, plus `runtime-config` for `certificates.k8s.io/v1alpha1`
and `v1beta1`. On 1.37 all three are GA: every component reports
`kubernetes_feature_enabled{stage=""}`, and the resources are served at
`certificates.k8s.io/v1`.

Since 2026-12-27 the gates and the whole `runtime-config` flag are gone from
`init/clusterconfiguration.yaml` and from the `kubeadm-config` and
`kubelet-config` ConfigMaps. A gate set on a GA feature does nothing, and once
Kubernetes deletes a gate, a component that still sets it fails to start. The
running manifests and each node's `/var/lib/kubelet/config.yaml` still carry the
old flags until the 1.38 `kubeadm upgrade` re-renders them from the ConfigMaps.
No component is restarted just for this, because the change makes no
difference to behavior until then. After the re-render the apiserver no longer
serves `certificates.k8s.io/v1beta1`, which 1.40 removes anyway.

### Substrate components pick the API version at startup

The substrate (v1.1.0) checks discovery once, when each process starts, and
uses `certificates.k8s.io/v1` when it is served, falling back to `v1beta1`.
A process that started while the cluster was on 1.36 keeps using `v1beta1`
until it restarts. After the 1.37 upgrade the deployments had restarted, but
the `atelet` pod on spark (a DaemonSet pod, which a drain skips) had not, and
held a v1beta1 ClusterTrustBundle watch. Deleting that pod moved it to v1.

Check before relying on v1beta1 being gone, for example after a substrate
rollback or a node that missed a restart:

```promql
sum by (instance, resource, verb) (
  increase(apiserver_request_total{group="certificates.k8s.io", version!="v1"}[10m])
)
sum by (instance) (
  apiserver_longrunning_requests{group="certificates.k8s.io", version!="v1"}
)
```

Both should be empty or 0. Don't use `apiserver_requested_deprecated_apis` for
this: it stays at 1 for the life of the apiserver process once any client has
made a deprecated request. The client logs it too, as
`v1beta1 ClusterTrustBundle is deprecated` in Loki. The substrate's
`kubectl ate install` preflight still hardcodes v1beta1
(kagent-dev/substrate#218); the Flux HelmRelease doesn't run it.

## etcd metrics and the host firewall

`:2381` serves etcd metrics over plain HTTP on every interface. The only
scraper is the `kubeEtcd` ServiceMonitor in kube-prometheus-stack
(`kubernetes/apps/observability/kube-prometheus-stack/app/helmrelease.yaml`),
which scrapes the three node IPs from a Prometheus pod. The exposure is that
any host on the LAN can read the metrics, and so can any pod.

Options considered:

| Option | Verdict |
|---|---|
| Bind to `127.0.0.1` | Rejected: the scraper is a pod on another node, so every etcd target would go down. |
| `https://` metrics listener with a client certificate | Rejected: etcd runs without auth, so there is no RBAC. A client certificate signed by the etcd CA is not scoped to metrics; it also reads and writes every key, including every Secret. Handing that to Prometheus is a worse trade than open metrics. |
| A proxy in front (kube-rbac-proxy or similar) | Rejected: one more component on the control-plane nodes for a read-only endpoint. |
| Keep plain HTTP, allow only Prometheus with a Cilium host policy | **Chosen.** Needs the Cilium host firewall, which is off today. Until it is on, :2381 stays open on the LAN. |

So `init/clusterconfiguration.yaml` keeps the flag unchanged and says why.
The restriction is a `CiliumClusterwideNetworkPolicy` with a
`nodeSelector` for the control-plane nodes, written when the host firewall
is turned on (plan only; not part of this change). It should admit
`:2381`, `:10257` and `:10259` from the Prometheus pods and nothing else.

## What changed on the running cluster

2026-12-13: `profiling=false` applied to the apiserver, controller-manager
and scheduler on all three masters with the sequence below (master1,
master3, then master2 after moving the VIP), together with the
[audit policy](apiserver_audit_logging.md) status-write drop, so each
apiserver restarted once. The `kubeadm-config` ConfigMap carries the flag,
the render diff was exactly `--profiling=false` on every component, and
`/debug/pprof/` returns 404 on each master. Per-master manifest backups:
`/root/kube-*.yaml.pre-20261213`. The kubelet `seccompDefault` change in
`init/clusterconfiguration.yaml` is separate: see
[Kubelet Tuning](kubelet_tuning.md#seccompdefault).

### Apply sequence for `profiling=false`

The SPOF to name before starting: all kubelets, Flux and every controller
reach the API through the kube-vip VIP, held by one master at a time, and
etcd has three members, so quorum is two. Taking two masters' apiservers
down at once, or restarting a second master's etcd while one is unhealthy,
stops the cluster API. This change never touches etcd, but verify its health
between masters anyway, because an apiserver restart on a master with a
degraded etcd member would compound an existing fault.

Preconditions, checked once before starting:

1. `kubectl get nodes` shows every master Ready, and no alert named
   `etcd*` or `KubeAPI*` is firing.
2. Take an etcd snapshot (see [Debugging](debugging.md#etcd)) and copy it off the node.
3. Save the rollback copies: `kubectl -n kube-system get cm kubeadm-config -o yaml > ~/kubeadm-config.pre.yaml`.
4. Patch the ConfigMap (step 1 below): add `profiling: "false"` under
   `apiServer`, `controllerManager` and `scheduler` `extraArgs`. Then run the
   render-and-compare (step 2) per component. The flag diff must be exactly
   `--profiling=false` and nothing else.

Per master, one at a time, **non-holders first, the VIP holder last**:

1. Back up the three manifests:
   `cp -p /etc/kubernetes/manifests/kube-{apiserver,controller-manager,scheduler}.yaml /root/`
   with a `.pre-profiling` suffix.
2. Render the apiserver, wait for `/readyz` `ok` against that node's own
   address (`kubectl --server=https://<node-ip>:6443 get --raw /readyz`),
   as in step 3 below.
3. Render the controller-manager, then the scheduler
   (`kubeadm init phase control-plane controller-manager --config /tmp/cc.yaml`
   and `... scheduler ...`). Each is leader-elected, so another master's
   instance takes over while this one restarts. Wait for the pod to be
   `Running` and `Ready`:
   `kubectl -n kube-system get pod -l component=kube-controller-manager -o wide`.
4. Verify `profiling` is off:
   `kubectl --server=https://<node-ip>:6443 get --raw /debug/pprof/` must
   return a 404, not an index page.
5. Check etcd before the next master:
   `etcdctl endpoint health --cluster` and `endpoint status --cluster -w table`
   (commands in [Debugging](debugging.md#etcd)). All three members healthy,
   one leader, no recent leader change. If anything is off, stop.
6. Confirm `kubectl logs` against a pod on every node still works (it
   exercises the apiserver-to-kubelet path).

Move the VIP off the holder before applying on it (step 3 of
[Rolling a change out](#rolling-a-change-out)). After the last master:
confirm Flux is reconciling (`flux get kustomizations -A | grep -v True`
shows nothing new) and that the Prometheus control-plane targets are up.

Do not run the three components' renders on two masters at once.

Rollback is the per-master manifest copy described in [Rollback](#rollback),
in the same order; the controller-manager and scheduler manifests restore the
same way.

## Rolling a change out

### 1. Patch the ConfigMap

```sh
kubectl -n kube-system get cm kubeadm-config -o yaml > ~/kubeadm-config.pre.yaml   # rollback
kubectl -n kube-system edit cm kubeadm-config    # apiServer.extraArgs
```

Edit the text. Do not round-trip it through `yq`: `yq` re-indents every
list in the document, which buries the real change in noise.

### 2. Render and compare on each master

```sh
kubectl -n kube-system get cm kubeadm-config \
  -o jsonpath='{.data.ClusterConfiguration}' > /tmp/cc.yaml   # copy to the node
# on the node:
KUBEADM_INIT_DRYRUN_DIR=/tmp/apiserver-dryrun \
  kubeadm init phase control-plane apiserver --config /tmp/cc.yaml --dry-run
diff <(grep -E '^    - --' /etc/kubernetes/manifests/kube-apiserver.yaml | sort) \
     <(grep -E '^    - --' /tmp/apiserver-dryrun/kube-apiserver.yaml | sort)
diff <(grep -vE '^    - --' /etc/kubernetes/manifests/kube-apiserver.yaml) \
     <(grep -vE '^    - --' /tmp/apiserver-dryrun/kube-apiserver.yaml)
```

The dry-run writes the manifest into `KUBEADM_INIT_DRYRUN_DIR`, not to
stdout. Compare the **sorted** flag lists: kubeadm sorts flags, so a
plain `diff` shows reordering as changes. The flag diff must be exactly
your change and the second diff must be empty. If either shows anything
else, stop: the ConfigMap is missing something the node is running.

### 3. Apply one master at a time, the VIP holder last

Each apiserver restart took **42–48s** to become ready again (measured
2026-12-05). That is longer than the node-monitor grace period (~40s). The
kubelets reach the API through the kube-vip VIP, which sends all traffic to
the master holding the `plndr-cp-lock` Lease. Restarting that master's
apiserver in place would cut every kubelet off for those ~45s and risk
nodes going NotReady. So:

1. Find the VIP holder:
   `kubectl -n kube-system get lease plndr-cp-lock -o jsonpath='{.spec.holderIdentity}'`
2. On each **other** master:
   `cp -p /etc/kubernetes/manifests/kube-apiserver.yaml /root/kube-apiserver.yaml.pre-<change>`,
   then `kubeadm init phase control-plane apiserver --config /tmp/cc.yaml`.
   Wait for `kubectl --server=https://<node-ip>:6443 get --raw /readyz` to
   answer `ok` before moving on.
3. Move the VIP: delete the holder's kube-vip pod
   (`kubectl -n kube-system delete pod <kube-vip-pod-on-holder>`). Usually
   another master takes the Lease in about 1–2s, and the DaemonSet
   recreates the deleted pod as a standby. It is a race, though: the other
   candidates retry every 2s (`vip_retryperiod`), and the replacement pod
   on the same master can start in ~1s and take the Lease back (2026-12-09).
   Re-read the holder after ~10s. If it is still the same master, delete
   that master's new kube-vip pod again. Never restart the holder's
   apiserver while it holds the Lease: kube-vip renews through the
   in-cluster `kubernetes` Service, not its local apiserver, so it keeps the
   VIP while its own apiserver is down.
4. Apply on the former holder.

Verify each apiserver individually with `--server=https://<node-ip>:6443`,
for example `kubectl logs` against a pod on every node. That exercises the
apiserver-to-kubelet path, including the certificate check.

## Rollback

Per master, copy the backup back over the manifest. The kubelet restarts
the apiserver from it. Use the same order as the apply: the non-holders
first, then move the VIP off its holder (delete that master's kube-vip pod)
before restoring the holder. A restore restarts the apiserver for ~45s,
just like an apply.

```sh
cp -p /root/kube-apiserver.yaml.pre-<change> /etc/kubernetes/manifests/kube-apiserver.yaml
```

Then restore the ConfigMap from `~/kubeadm-config.pre.yaml` (strip
`resourceVersion`/`uid`/`creationTimestamp` first), or the next
`kubeadm upgrade` will put the change back.
