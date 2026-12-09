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
| apiserver, controller-manager, scheduler | `feature-gates=ClusterTrustBundle,ClusterTrustBundleProjection,PodCertificateRequest` | APIs the kagent substrate's pod mTLS certificates use |
| apiserver | `runtime-config=certificates.k8s.io/v1alpha1,v1beta1` | Serves those APIs |
| apiserver | `kubelet-certificate-authority=/etc/kubernetes/pki/ca.crt` | Verifies kubelet serving certificates on logs/exec/port-forward (see [Kubelet Tuning](kubelet_tuning.md#serving-certificates)) |
| apiserver | `audit-policy-file`, `audit-log-path`, `audit-log-maxage`, `audit-log-maxbackup`, `audit-log-maxsize` (+ `audit-policy` / `audit-log` extraVolumes) | Audit log (see [Apiserver Audit Logging](apiserver_audit_logging.md)). The policy file must be on the node before rendering: `just cluster audit-policy-sync` |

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
