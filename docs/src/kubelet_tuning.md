# Kubelet Tuning

The cluster-wide kubelet settings, why each one is set, and how to roll a
change out to running nodes.

## Where the settings live

| Stage | Source of truth |
|---|---|
| New cluster (`kubeadm init`) | The `KubeletConfiguration` document in `init/clusterconfiguration.yaml` |
| Running cluster | The kubeadm-managed `kube-system/kubelet-config` ConfigMap |
| Per node | `/var/lib/kubelet/config.yaml`, rendered from the ConfigMap plus any kubeadm patch in `/etc/kubernetes/patches` |
| Per-node overrides | `init/patches/<group>/`, assigned to nodes in `init/nodes.sh` (`SMALL_CONTROL_PLANE`) |

Nobody edits a node's `/etc/kubernetes/patches` by hand.
`sync_kubelet_patches` (`init/nodes.sh`) rewrites it from git on every join
and every re-sync. kubeadm finds it through committed config files, not a
flag: `init/joinconfiguration-control-plane.yaml` at join and
`init/upgradeconfiguration.yaml` at re-sync. A rebuild from scratch
(`just cluster create`) reproduces the overrides.

The ConfigMap is not Flux-reconciled. Editing it changes nothing until each
node re-syncs. Keep `init/clusterconfiguration.yaml` in step with it, or a
rebuild silently drops the tuning.

## Current non-default settings

| Setting | Value | Why |
|---|---|---|
| `imageGCHighThresholdPercent` / `imageGCLowThresholdPercent` | 72 / 62 | Disk-pressure backstop (see [failure mode runbooks](failure_mode_runbooks.md)) |
| `imageMaximumGCAge` | 48h | Removes dangling image digests that threshold GC never reaches |
| `serializeImagePulls` / `maxParallelImagePulls` | false / 3 | With serial pulls, one multi-GB image blocked every other pod start on the node (p99 pull 440–1593s on several workers) |
| `shutdownGracePeriod` / `shutdownGracePeriodCriticalPods` | 120s / 30s | Graceful node shutdown: regular pods get 90s, then critical pods 30s, on reboot or UPS poweroff |
| `systemReserved` / `kubeReserved` | 1Gi + 100m each | Keeps pod requests from claiming the OS's and kubelet's memory; allocatable is 2.4Gi lower per node |
| `evictionHard.memory.available` | 500Mi (was 100Mi) | The kubelet evicts pods before the kernel OOM killer has to step in. Every signal is listed, because setting the map replaces the defaults |
| `serverTLSBootstrap` | true | The :10250 serving certificate comes from the cluster CA and rotates (see [Serving certificates](#serving-certificates)) |

master3 overrides the memory reservations (see
[Control-plane override](#control-plane-override)).

Applied fleet-wide on 2026-11-22. Before the reservations, 13 CNPG clusters
had their memory requests lowered (#16341, #16343, #16345) so every node's
requests fit the smaller allocatable.

### Graceful node shutdown

The kubelet writes `/etc/systemd/logind.conf.d/99-kubelet.conf`
(`InhibitDelayMaxSec=120`) and takes a `delay` inhibitor lock on
`shutdown`. Verify on a node:

```sh
busctl get-property org.freedesktop.login1 /org/freedesktop/login1 \
  org.freedesktop.login1.Manager InhibitDelayMaxUSec   # t 120000000
systemd-inhibit --list | grep kubelet
```

This only helps a shutdown that goes through systemd (`systemctl
poweroff`/`reboot`, an ACPI power button, a UPS client calling
`shutdown`). A hard power cut still kills everything. Pods stopped
this way are left behind as `Failed` with reason `Terminated`. Their
controllers replace them, and the pod GC removes the leftovers.

### Control-plane override

master3 is a ~10Gi VM that runs only the control plane and
DaemonSets. master2 had the same override while it was a VM and dropped it
when it moved to bare metal (MS-01, 192.168.4.15). With the cluster-wide reservations, their pod memory sat about
790Mi above the 500Mi `allocatableMemory.available` threshold, and every
kube-apiserver spike evicted kube-vip (about 100 evictions in a day on
master3, 2026-11-23). Static pods are exempt from eviction, so the
reservation protected nothing there. They run `kubeReserved.memory: 0` and
`systemReserved.memory: 512Mi` instead, from
`init/patches/small-control-plane/kubeletconfiguration+merge.yaml`. master1 (bare metal, ~30Gi,
schedulable) keeps the cluster-wide values.

kube-vip also carries `priorityClassName: system-node-critical` and a 64Mi
memory request, so it is no longer the first pod evicted under pressure.

### Serving certificates

Without `serverTLSBootstrap`, each kubelet serves :10250 with a self-signed
certificate. It creates that certificate when the node joins and never
renews it, so a year later it expires with no warning. With
`serverTLSBootstrap: true`, the kubelet sends a `kubernetes.io/kubelet-serving`
CSR, the cluster CA signs it, and the kubelet rotates it before it expires.

`kubelet-csr-approver` (`kubernetes/apps/kube-system/kubelet-csr-approver/`)
approves these CSRs. It checks that each DNS name starts with the
requesting node's own name and matches `(master|worker)<n>` or `spark`, and
that every IP falls inside `providerIpPrefixes` (the node subnets
192.168.1.0/24 and 192.168.4.0/24). A node with any other name has its CSR
denied, so widen `providerRegex` before joining it. A node on a new subnet
needs its range added.

Those IP prefixes are the real security boundary. The signer uses the
cluster CA, the same one that signs the API server, and the approver skips
its name checks for a CSR that carries only IP addresses. Any IP inside the
prefixes is therefore one a stolen node credential could get a
cluster-trusted certificate for. They must never include the API VIP.

A node has no serving certificate until its first CSR is approved (normally
a few seconds after the kubelet starts with `serverTLSBootstrap`). Until
then :10250 does not serve, so `kubectl logs`/`exec` and metrics scrapes for
that node fail. Later restarts reuse the stored certificate. If the approver
is down, run `just cluster approve-csrs --dry-run`, then without
`--dry-run`. It is stricter than the approver: each DNS name must equal the
node name, and each IP must equal that node's InternalIP. It approves only
kubelet CSRs that pass, and lists everything else with the reason. Approve
anything it skips by name only after inspecting it
(`kubectl get csr <name> -o yaml`). A blind `kubectl certificate approve`
on every pending CSR would also approve a request for `system:masters`, or
a serving certificate that names the API server.

The kubelet stops serving a certificate once it has expired, so a renewal
that keeps failing takes that node's :10250 down. The
`KubeletServerCertificateExpiration` and
`KubeletServerCertificateRenewalErrors` alerts cover this.

Rolled out to every node on 2026-12-04. Because the certificates are now
CA-signed, every client of :10250 verifies them:

- metrics-server checks against the in-cluster CA (it connects by
  InternalIP, which is in the certificate);
- the Prometheus kubelet ServiceMonitor checks against the
  `kube-root-ca.crt` ConfigMap;
- the API server (`--kubelet-certificate-authority`, since 2026-12-05,
  see [Changing kube-apiserver Flags](control_plane_flags.md)) checks on
  `kubectl logs`/`exec`/`port-forward`.

If you roll a node back to a self-signed certificate, all of these fail
for that node until it has a CA-signed one again. To roll back
`serverTLSBootstrap`, do it in this order:

1. Turn verification off first: revert `--kubelet-certificate-authority`
   (per [Changing kube-apiserver Flags](control_plane_flags.md#rollback))
   and the metrics-server and ServiceMonitor change (#16682).
2. Then restore each node's `/var/lib/kubelet/config.yaml.pre-serving-tls`.
   Also delete `/var/lib/kubelet/pki/kubelet.{crt,key}` so the kubelet
   generates a fresh self-signed pair. The bring-up pair on master1 and
   worker2-4 expires 2026-12-07, and the kubelet reuses whatever pair is on
   disk, even an expired one.
3. Restart the kubelet.

Check a node's certificate (the issuer should be `CN=kubernetes`):

```sh
openssl s_client -connect <node-ip>:10250 </dev/null 2>/dev/null \
  | openssl x509 -noout -issuer -enddate
```

## Rolling a change out

1. Back up the ConfigMap:
   `kubectl -n kube-system get cm kubelet-config -o yaml > kubelet-config.backup.yaml`
2. Edit the `kubelet` key of the ConfigMap. Mirror the change in
   `init/clusterconfiguration.yaml`.
3. Re-sync one node at a time. A canary worker with no Ceph mon goes first,
   mon-hosting workers go last, then the masters one at a time:

   ```sh
   just cluster kubelet-resync <short-node-name>
   ```

   It syncs the node's patches directory from git, then runs
   `kubeadm upgrade node phase kubelet-config --config
   /etc/kubernetes/upgradeconfiguration.yaml`. Then it restarts the kubelet
   and prints the resulting reservations. Do not run `kubeadm upgrade node`
   by hand without that config file. A bare run skips the patches and
   silently reverts master3 to the cluster-wide values.

   Restarting the kubelet does not touch running containers. CRI-O and
   containerd are separate daemons, and static pods (etcd, apiserver)
   keep running.
4. Verify each node before moving on:

   ```sh
   kubectl get node <node>    # Ready
   kubectl get --raw /api/v1/nodes/<node>/proxy/configz | jq .kubeletconfig
   ```

   Check that the Running pod count is unchanged, that the CephCluster
   reports `HEALTH_OK` (after mon hosts), and that
   `kubectl get --raw /readyz/etcd` is `ok` (after masters).

### Trap: shrinking allocatable

Any change that lowers node allocatable is a different class of change:
`systemReserved`, `kubeReserved`, or a higher `evictionHard` memory or
disk threshold. On restart the kubelet re-admits the pods bound to the
node against the new allocatable. If the sum of requests no longer fits,
it can reject running pods (`OutOfmemory` / `OutOfcpu`). Before any such
change, confirm on every node that the sum of memory requests stays below
the new allocatable. Count only Running/Pending pods: kube-state-metrics
also reports the requests of Completed pods (such as a finished CronJob),
which the kubelet ignores at admission:

```promql
sum by (node)(kube_pod_container_resource_requests{resource="memory"}
  * on(namespace,pod) group_left()
    (max by (namespace,pod)(kube_pod_status_phase{phase=~"Running|Pending"}) == 1))
  / sum by (node)(kube_node_status_allocatable{resource="memory"})
```

Check CPU requests the same way; reserving CPU shrinks CPU allocatable too.

### Trap: do not cordon to make room

`kubectl cordon` adds the `node.kubernetes.io/unschedulable` taint. Before
2026-11-22 the descheduler's `RemovePodsViolatingNodeTaints` plugin treated
that taint as a violation and evicted every pod on the node, including CNPG
primaries (five failed over). The taint is now in the plugin's
`excludedTaints`. Even so, to free room on one node, delete the specific
pods you want moved instead of cordoning.
