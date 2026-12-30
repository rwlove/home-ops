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
| `shutdownGracePeriodByPodPriority` | 60s / 45s / 20s / 20s by priority band (145s total) | Graceful node shutdown ordered by pod priority: apps stop first, databases next, storage last (see [Graceful node shutdown](#graceful-node-shutdown)). Replaces the flat 120s / 30s pair |
| `systemReserved` / `kubeReserved` | 1Gi + 100m each | Keeps pod requests from claiming the OS's and kubelet's memory; allocatable is 2.4Gi lower per node |
| `evictionHard.memory.available` | 500Mi (was 100Mi) | The kubelet evicts pods before the kernel OOM killer has to step in. Every signal is listed, because setting the map replaces the defaults |
| `serverTLSBootstrap` | true | The :10250 serving certificate comes from the cluster CA and rotates (see [Serving certificates](#serving-certificates)) |
| `eventRecordQPS` / `eventBurst` | 50 / 100 | Explicit pin of the kubelet's v1beta1 defaults, which every node already ran (`configz`, 2026-12-30), so a rebuild or an upstream default change can't move the event rate silently. Leaving them unset does **not** mean unlimited; only `eventRecordQPS: 0` does. No behavior change |
| `seccompDefault` | true (all nodes since 2026-12-13) | Containers with no `seccompProfile` run under the runtime's default profile instead of unconfined (see [seccompDefault](#seccompdefault)) |

master3 overrides the memory reservations (see
[Control-plane override](#control-plane-override)).

Applied fleet-wide on 2026-11-22. Before the reservations, 13 CNPG clusters
had their memory requests lowered (#16341, #16343, #16345) so every node's
requests fit the smaller allocatable.

### Graceful node shutdown

On a systemd shutdown (`systemctl poweroff`/`reboot`, an ACPI power button,
the NUT shutdown on a UPS low-battery event) the kubelet holds a logind
`delay` inhibitor lock and stops pods in bands by priority, lowest band
first. Each band gets its own grace period; a pod lands in the highest band
whose `priority` it meets.

| Band (priority from) | Grace | What lives here |
|---|---|---|
| 0 | 60s | Pods with no PriorityClass: most apps, exporters, the Rook operator and crash collectors |
| 100000 | 45s | `databases-cluster-critical` (100030, every CNPG cluster), `home-`/`media-cluster-critical`, `ai-gpu-critical` (100010 to 100040) |
| 1000000000 | 20s | `longhorn-critical` (1e9: Longhorn managers and instance managers) |
| 2000000000 | 20s | `system-cluster-critical` (2e9) and `system-node-critical` (2000001000): Ceph mons, mgrs and OSDs, Cilium, kube-system, cert-manager, Flux, observability agents |

Total 145s, worst case: the kubelet works through the bands in order, and
a band ends early once its pods have exited. Apps stop first, then
databases together with the home, media and GPU tiers, then Longhorn, then
Ceph and the system pods. Storage goes last, so every app and database has
finished writing to a volume before its backend goes away. If you add a
PriorityClass, put it in a band on purpose: a class between 1e5 and 1e9
lands in the databases band.

`shutdownGracePeriodByPodPriority` and the flat `shutdownGracePeriod` /
`shutdownGracePeriodCriticalPods` are mutually exclusive: the kubelet
(v1.37, `GracefulNodeShutdownBasedOnPodPriority`, on by default) refuses to
start if both are set. Roll out by removing the flat pair and adding the
list in one ConfigMap edit.

The kubelet writes `/etc/systemd/logind.conf.d/99-kubelet.conf` itself,
with `InhibitDelayMaxSec` equal to the total grace (145 with this
config; 120 before), and reloads logind. Nothing in this repo or the
ansible repo sets it, so there is nothing else to change. Verify on a node:

```sh
busctl get-property org.freedesktop.login1 /org/freedesktop/login1 \
  org.freedesktop.login1.Manager InhibitDelayMaxUSec   # t 145000000
systemd-inhibit --list | grep kubelet
grep -A9 shutdownGracePeriodByPodPriority /var/lib/kubelet/config.yaml
```

This only helps a shutdown that goes through systemd. A hard power cut
still kills everything. Pods stopped this way are left behind as `Failed`
with reason `Terminated`. Their controllers replace them, and the pod GC
removes the leftovers.

#### Rolling this out to running nodes

A changed ConfigMap does nothing until each node re-syncs (see
[Rolling a change out](#rolling-a-change-out)). For this change:

1. Back up the ConfigMap (step 1 of the procedure below).
2. `kubectl -n kube-system edit cm kubelet-config`: in the `kubelet` key,
   delete `shutdownGracePeriod` and `shutdownGracePeriodCriticalPods` and
   add the `shutdownGracePeriodByPodPriority` list from
   `init/clusterconfiguration.yaml`. Both edits in the same save. Leaving
   the flat fields in makes every node that re-syncs fail to start its
   kubelet.
3. One node at a time, a canary worker first, mon-hosting workers and the
   masters last, spark included (it uses the same kubeadm path):
   `just cluster kubelet-resync <node>`. The kubelet restart keeps running
   containers up. The script copies the previous file to
   `/var/lib/kubelet/config.yaml.bak`; to roll back, restore that file (or
   revert the ConfigMap) and restart the kubelet.
4. Verify per node: the `configz` check below shows the list and no flat
   fields, and the `busctl` check above reads 145000000.
   `kubectl get --raw /api/v1/nodes/<node>/proxy/configz | jq .kubeletconfig.shutdownGracePeriodByPodPriority`

If a node's kubelet does not start after the resync, check
`journalctl -u kubelet` for `Cannot specify both
shutdownGracePeriodByPodPriority and shutdownGracePeriod`, restore
`config.yaml.bak`, and fix the ConfigMap.

The end-to-end test of the whole shutdown chain is in
[Power outage](power-outage.md#end-to-end-test).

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

### seccompDefault

`seccompDefault: true` makes the kubelet give every container that has no
`seccompProfile` (neither pod nor container level) the runtime's default
profile instead of unconfined. It is a GA kubelet setting, with no feature
gate. It is in `init/clusterconfiguration.yaml` and in the live
`kube-system/kubelet-config` ConfigMap (added 2026-12-13), so any node whose
kubelet config is re-synced or upgraded (`kubelet-resync`,
`kubeadm upgrade node`) picks it up. Rolled out to every node on 2026-12-13
(worker4 canary, then the rest with drains); `configz` reports `true` on all
of them.

What it does and does not change:

- Only containers **created after** the kubelet restarts get the profile. A
  running container keeps whatever it started with, so the effect arrives
  as pods are rescheduled or restarted, not at the resync.
- Containers that set `seccompProfile` explicitly (including
  `Unconfined`) are untouched.
- Privileged containers: the kubelet still hands them the default profile,
  but CRI-O is expected to skip seccomp for a privileged container when
  `privileged_seccomp_profile` is unset (it is unset on the nodes).
  Confirmed on the worker4 canary (2026-12-13): a recreated privileged
  container (node-tuning) reads `Seccomp: 0`, a recreated ordinary one
  (node-feature-discovery worker) reads `Seccomp: 2`.

Audit of running pods on 2026-12-10 (1572 containers, init containers
included):

| Effective seccomp today | Privileged | Containers | After the change |
|---|---|---|---|
| `RuntimeDefault` | no | 996 | Same |
| unset | no | 285 | `RuntimeDefault` (this is the change) |
| unset | yes | 213 | Expected unchanged (privileged); confirm on the canary |
| `Unconfined` (explicit) | no | 67 | Same |
| `Unconfined` (explicit) | yes | 11 | Same |

The 285 are operators, controllers, databases, exporters and the media and
download apps across about 20 namespaces. The 213 privileged
containers are the storage and device daemons (Ceph CSI and OSDs, Longhorn,
the NVIDIA operator DaemonSets, the device bridges in `home`, the VPN, node
exporters and log shippers).

The default profile is the container-tools `seccomp.json`. The syscalls
that matter for the workloads here:

| Syscall | Default profile |
|---|---|
| `io_uring_setup`, `io_uring_enter` | Not allowed |
| `userfaultfd` | Not allowed |
| `perf_event_open` | Only with `CAP_PERFMON` (or `CAP_SYS_ADMIN`) |
| `bpf` | Only with `CAP_BPF` or `CAP_SYS_ADMIN` |
| `ptrace`, `unshare`, `mount`, `pivot_root`, `keyctl`, `clone3`, `process_vm_readv` | Allowed |

(Read from the upstream file; the nodes do not ship a copy, so this is the
reference profile, not a read of the CRI-O binary's built-in default. The
canary confirms the effective behavior.)

Workloads most likely to notice:

| Workload | Why | Expected outcome |
|---|---|---|
| The 6 Dragonfly instances (`databases`) | Uses io_uring when it can | None. The workers already run `kernel.io_uring_disabled=2` (checked on one worker), and the pods log "Switching to epoll". The wardrowbe release already carries `--force_epoll` for this exact reason |
| `netdata-parent` | Can use `perf_event_open` | It only needs the syscall when it holds `CAP_PERFMON`; check it on the canary |
| The 5 download-VPN sidecars and `node-red` | `NET_ADMIN` / `NET_RAW` | Capabilities are not seccomp; the default profile allows the network syscalls they use. Watch the first restart |
| `frigate`, `windmill` workers, the Actions runners | Possible nested containers or `ptrace` | `unshare`, `mount` and `ptrace` are allowed. Frigate is privileged, so exempt. The runner pods that build images live in a separate privileged namespace |

I could not prove "no breakage" from static inspection alone; the rollout
below is the test.

Rollout, one node at a time, **with Rob present** (it restarts the kubelet,
and the drain moves pods):

1. Mirror the setting in the live ConfigMap:
   `kubectl -n kube-system edit cm kubelet-config` and add
   `seccompDefault: true` to the `kubelet` key. Back it up first (step 1 of
   [Rolling a change out](#rolling-a-change-out)).
2. Pick a canary worker that hosts no Ceph mon and no Longhorn replica that
   is the only healthy copy. Ask the storage-operator before draining any
   storage node. Run `just cluster kubelet-resync <canary>`. This does not
   change any running container.
3. Confirm the kubelet took it:
   `kubectl get --raw /api/v1/nodes/<node>/proxy/configz | jq .kubeletconfig.seccompDefault`
   returns `true`.
4. Force new containers on the canary. Every worker runs a Ceph OSD, so a
   drain evicts storage daemons and needs the storage-operator. The checks
   in step 5 only need one new container of each kind, so deleting one
   ordinary and one privileged DaemonSet pod on the node is enough (the
   worker4 canary did this, no drain). The rest of the node's containers
   pick the profile up as they restart.
5. Canary checks, on the node, for one pod of each kind:
   - an ordinary unset-profile pod: `grep Seccomp: /proc/<pid>/status`
     reads `2` (filter);
   - a privileged pod (a Longhorn manager, or the node-tuning DaemonSet):
     reads `0`. If it reads `2`, privileged containers are being
     filtered; stop and set CRI-O `privileged_seccomp_profile` to
     `unconfined` through a drop-in under `init/` before continuing.
6. Watch for 30 minutes: `kubectl get pods -A --field-selector spec.nodeName=<node>`
   for restarts, and `Operation not permitted` / `Function not implemented`
   in the container logs of the pods that landed there.
7. Next, the rest, one node at a time, each a drain, `kubelet-resync`,
   uncordon. The 2026-12-13 rollout used this order (least to most
   storage-bearing, the mon nodes last among the workers, masters last):
   spark, worker4, worker7, worker6, worker5, worker1, worker2, worker3,
   master3, master2, master1. Per node:
   - **Promote CNPG primaries off the node first**
     (`kubectl cnpg promote <cluster> <replica> -n databases`, a ready
     replica on another node). Every `-primary` PDB allows 0 disruptions,
     so the drain otherwise hangs. Each switchover is a ~20s write pause
     for that app. Never `--force` or `--disable-eviction`.
   - Drain with `--ignore-daemonsets --delete-emptydir-data`. The Longhorn
     instance-manager PDB holds the drain for a minute or two until the
     node no longer has any volume's last replica (`node-drain-policy:
     block-if-contains-last-replica`); that is expected. Rook sets `noout`
     for the drained OSD's failure domain itself.
   - Keep each node out under 10 minutes: Longhorn starts rebuilding
     replicas after `replica-replenishment-wait-interval` (600s) and Rook
     fails a mon over after 600s. Nodes were out 10s to 200s.
   - Gate before the next node, not a timer: Ceph `HEALTH_OK`, all PGs
     `active+clean`, 8/8 OSDs, mon quorum 3, no `noout`; every attached
     Longhorn volume `healthy`; every CNPG cluster at its full instance
     count; no cordoned nodes; nothing `Pending` for over 2 minutes; etcd
     3/3. Gates went green 0 to 7 minutes after uncordon.
   - Device-bound pods (Frigate's Coral, the Z-Wave and Zigbee sticks, the
     SDR) are down while their node is out.
   - Expect two transient side effects. On a GPU node, a pod scheduled in
     the second after the kubelet restart can be rejected with
     `UnexpectedAdmissionError` (the device plugin has not re-registered);
     its controller replaces it, so delete the leftover. And after a drain,
     a freshly uncordoned node can take a large share of the evicted pods
     at once; on 2026-12-13 its image pulls stalled for ~5 minutes and
     then recovered on their own. The Pending gate holds the next node
     until it clears.
8. Rollback: remove the line from the ConfigMap, `kubelet-resync` the node,
   and drain it again. Containers created while it was on keep the filter
   until restarted.

## Memory QoS (inert cluster-wide; piloted on worker7)

On 1.37 the `MemoryQoS` feature gate is Beta and on by default
(`kubernetes_feature_enabled{name="MemoryQoS",stage="BETA"} 1` on the
apiserver and kubelets). The gate alone changes nothing. Two kubelet fields
decide what it writes:

| Field | Value here | Effect |
|---|---|---|
| `memoryThrottlingFactor` | unset (null on 1.37) | The kubelet writes no `memory.high` |
| `memoryReservationPolicy` | `None` | The kubelet writes no `memory.min` / `memory.low` |

Checked on worker7 on 2026-12-30: the kubelet `configz` shows
`memoryReservationPolicy: None` and no throttling factor, and for pods with a
memory request and limit every pod and container cgroup reads `memory.min` 0,
`memory.high` max, `memory.max` = the limit. So pods get no early reclaim
pressure and no protected memory today.

The pilot runs on worker7, starting 2026-12-30. Its kubelet gets the patch
`init/patches/memoryqos-pilot/kubeletconfiguration1+merge.yaml` because
worker7 is listed in `MEMORYQOS_PILOT` in `init/nodes.sh`. Any re-sync
(`just cluster kubelet-resync worker7`) keeps the patch:

```yaml
memoryThrottlingFactor: 0.9
memoryReservationPolicy: TieredReservation   # memory.min for Guaranteed, memory.low for Burstable
```

After a re-sync, read the cgroup files again. For Burstable containers,
`memory.high` should equal request + factor x (limit - request). To widen the
pilot, add nodes to `MEMORYQOS_PILOT`. To end it, remove worker7 from the list
and re-sync worker7.

Risk: `memory.high` throttles a container as it nears the limit instead of
OOM-killing it, which shows up as latency on memory-heavy pods (Ollama,
LightRAG, the databases) before it shows up as a kill. Pilot on a worker with
that in mind, and watch `container_memory_working_set_bytes` against limits
after the restart.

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
