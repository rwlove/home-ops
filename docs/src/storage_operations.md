# Storage Operations

Day-2 health checks and troubleshooting for the cluster's three
in-cluster storage backends — Rook/Ceph, Longhorn, and Garage — plus
generic PVC troubleshooting. This is the **operate a healthy cluster**
page. It is not a disaster-recovery runbook: for restore procedures see
[`rook_ceph_dr.md`](rook_ceph_dr.md), [`longhorn_restore.md`](longhorn_restore.md),
and [`garage_restore.md`](garage_restore.md). For CNPG/Postgres storage
concerns (PGData sizing, Barman ObjectStore recency) see
`cnpg_operations.md`. For choosing a storage class for a new
workload, see `.agents/instructions/storage-class.instructions.md` in
the repo — that decision tree isn't repeated here.

## Rook/Ceph (`ceph-block`)

Deployment: `kubernetes/apps/rook-ceph/rook-ceph/`. Three StorageClasses
come out of the `rook-ceph-cluster` HelmRelease: `ceph-block` (RBD,
3-way replicated, the cluster default), `ceph-filesystem` (CephFS), and
`ceph-bucket` (RGW-backed object storage). `ceph-block` is what almost
every app-level PVC in this cluster uses.

### Ceph CLI — the toolbox

The cluster HelmRelease enables the `rook-ceph-tools` deployment
(`toolbox.enabled: true`, added 2026-12-05 for the chassis
failure-domain change). Run `ceph` there:

```bash
kubectl -n rook-ceph exec deploy/rook-ceph-tools -- ceph -s
```

If the toolbox is down, a mon pod works with explicit connection flags:

```bash
MON=$(kubectl get pod -n rook-ceph -l app=rook-ceph-mon -o name | head -1)
kubectl exec -n rook-ceph "$MON" -c mon -- bash -c "
  ceph --conf /etc/ceph/ceph.conf --keyring /etc/ceph/keyring-store/keyring \
    -m \"\$ROOK_CEPH_MON_HOST\" -s
"
```

If the `kubectl rook-ceph` krew plugin is installed locally, it wraps
the same mechanics more conveniently:

```bash
kubectl rook-ceph -n rook-ceph -- ceph -s
kubectl rook-ceph -n rook-ceph -- ceph osd tree
```

### Health checks

```bash
# Overall cluster health
kubectl rook-ceph -n rook-ceph -- ceph -s
kubectl rook-ceph -n rook-ceph -- ceph health detail

# OSD tree — up/down/in/out per OSD, per-host layout
kubectl rook-ceph -n rook-ceph -- ceph osd tree
kubectl rook-ceph -n rook-ceph -- ceph osd status

# Mon quorum
kubectl rook-ceph -n rook-ceph -- ceph mon stat
kubectl rook-ceph -n rook-ceph -- ceph quorum_status

# Pool capacity / usage
kubectl rook-ceph -n rook-ceph -- ceph df
kubectl rook-ceph -n rook-ceph -- ceph osd pool stats

# OSD pods + which node each lives on
kubectl -n rook-ceph get pods -l app=rook-ceph-osd -o wide

# PG state (recovery/backfill in progress, degraded/misplaced counts)
kubectl rook-ceph -n rook-ceph -- ceph pg stat
```

The cluster runs 9 OSDs across `master1`, `master2`, `worker1`-`worker3` and
the beast VMs `worker4`-`worker7` (one device per node) with `ceph-block` at `replicated size: 3` and
`ceph-filesystem` the same. `ceph-bucket` (RGW) is erasure-coded
(2 data + 1 coding chunk). Losing a single OSD is fully tolerated;
don't lose a second one during the recovery window.

Read-only Prometheus alternative (no exec needed):

```bash
# Ceph health status as a Prometheus alert
kubectl -n observability get prometheusrules prometheus-ceph-rules -o yaml
```

Ceph dashboard (visual OSD tree, pool graphs, PG state) is reachable at
`rook.${SECRET_DOMAIN}`; password via `just k8s ceph-password`.

### Capacity

`ceph df` is the source of truth for pool-level usage. Before approving
any change that grows `ceph-block` footprint (new large PVC, volume
expansion), confirm free capacity in the target pool is comfortably
above the request — this is a 9-OSD cluster with no automatic
node-add path, so headroom doesn't self-correct.

### If Ceph looks unhealthy

Don't improvise past a `HEALTH_WARN`/`HEALTH_ERR` — check
[`failure_mode_runbooks.md`](failure_mode_runbooks.md) first for the
"Stuck CSI RBD unmap (Ceph PG ghost-stuck)" runbook, which covers the
specific ghost-PG failure mode this cluster has hit more than once
(mount stuck `ContainerCreating`, `rbd unmap` returns `EBUSY` with no
holders). For OSD loss, mon quorum loss, or full-cluster loss, that's
DR territory — go to [`rook_ceph_dr.md`](rook_ceph_dr.md).

### Ceph image upgrades — no cordoned OSD hosts

The CephCluster lists its storage nodes explicitly (`useAllNodes: false`),
and Rook drops any **unschedulable (cordoned)** node from that list on each
reconcile. A Ceph image bump merged while an OSD host is cordoned upgrades
every other daemon, marks the CephCluster `Ready` at the new version, and
silently leaves that host's OSD on the old image. The operator logs only a
warning:

```text
op-osd: not updating OSD <n> on node "<host>". node no longer exists in the storage spec.
```

RGW then stays on the old image too: the object-store controller waits for
the lowest OSD version to reach the target (`waiting for ceph upgrade to
finish`). Uncordoning the node afterwards does **not** trigger a new
reconcile. Hit on 2026-12-27 (20.2.4 → 20.2.5, osd.0 on a host cordoned for
a mon failover).

- **Before merging:** `kubectl get nodes` shows no OSD host
  `SchedulingDisabled`. Uncordon it first, or plan the nudge below.
- **Done means `ceph versions` shows one version for every daemon type.**
  CephCluster `Ready` at the new version is not enough.
- **If a host was skipped:** uncordon it, then restart the operator, which is
  stateless and has no spec change, so there's no GitOps drift:

  ```sh
  kubectl -n rook-ceph delete pod -l app=rook-ceph-operator
  ```

  The skipped OSD then restarts on the new image, followed by RGW.

## Longhorn

Deployment: `kubernetes/apps/longhorn-system/longhorn/`. This is the
cluster-destruction-survivable tier, reserved for irreplaceable data
(per `storage-class.instructions.md`) — media-library metadata, HA's
local store, similar. Backup target:
`nfs://beast:/mnt/mass_storage/longhorn-backups`.

### Node and replica health

```bash
# Per-node Longhorn node state (scheduling, disk pressure)
kubectl get nodes.longhorn.io -n longhorn-system

# Per-node replica state — load-bearing during drains
kubectl get replicas.longhorn.io -n longhorn-system -o wide

# Volume detail (state, robustness, engine image)
kubectl -n longhorn-system get volumes.longhorn.io
kubectl -n longhorn-system get volumes.longhorn.io <volume-name> -o yaml
```

A healthy volume reports `state: attached` and `robustness: healthy`.
`robustness: degraded` means a replica is missing or rebuilding — not
an outage by itself, but a SPOF until it clears. `faulted` needs
investigation before it becomes data loss.

These states are alerted (`LonghornVolumeFaulted`, `LonghornVolumeDegraded`,
`LonghornVolumeDegradedPersistent`, plus node and disk alerts); see
[hardware and storage health alerts](observability_runbook.md#hardware-and-storage-health-alerts).

```bash
# Backup target reachability
kubectl -n longhorn-system get backuptarget default
# Should show Available=True
```

If `Available` is `False`, the NFS export on beast is unreachable —
check from a worker node:

```bash
ssh beast 'ls /mnt/mass_storage/longhorn-backups/'
```

### Degraded-volume triage

1. Identify the affected volume:
   `kubectl -n longhorn-system get volumes.longhorn.io | grep -v healthy`.
2. Check replica placement —
   `kubectl get replicas.longhorn.io -n longhorn-system -l longhornvolume=<volume>`.
   A replica stuck `Failed` or `Error` on a specific node points at
   node-level disk pressure or a dead device.
3. Longhorn normally self-heals a degraded volume by rebuilding a
   replacement replica automatically (`replicaAutoBalance:
   best-effort` is set cluster-wide). Give it time before intervening.
4. If a node is unreachable, use the eviction pattern to drain its
   replicas onto healthy nodes:

   ```bash
   kubectl patch -n longhorn-system nodes.longhorn.io <node> \
     --type=merge -p '{"spec":{"allowScheduling":false,"evictionRequested":true}}'
   # wait for the node's replica count to reach 0, then:
   kubectl patch -n longhorn-system nodes.longhorn.io <node> \
     --type=merge -p '{"spec":{"allowScheduling":true,"evictionRequested":false}}'
   ```

If `longhorn-manager-X` crash-loops with `bind: address already in
use`, an orphaned daemon process survived a bad shutdown on the host —
see [`debugging.md`](debugging.md) → Longhorn.

### Backup-recency verification — how the labeling actually works

Recurring jobs live at
[`kubernetes/apps/longhorn-system/longhorn/config/recurring-jobs.yaml`](https://github.com/rwlove/home-ops/blob/main/kubernetes/apps/longhorn-system/longhorn/config/recurring-jobs.yaml):

| Job | Schedule | Task | Groups | Retain |
|---|---|---|---|---|
| `daily-snapshots` | `0 0 * * *` (daily, 00:00 UTC) | snapshot | `default`, `daily-snapshot`, `weekly-snapshot` | 7 |
| `weekly-backups` | `0 0 * * 5` (Fridays, 00:00 UTC) | backup | `default`, `weekly-backup` | 4 |
| `monthly-backups` | `0 0 1 * *` (1st of month, 00:00 UTC) | backup | `default`, `monthly-backup` | 12 |
| `weekly-filesystem-trim` | `0 3 * * 0` (Sundays, 03:00 UTC) | filesystem-trim | `weekly-filesystem-trim` **only** (deliberately **not** `default`) | 0 |

> `weekly-filesystem-trim` is **opt-in**, not in `default`: it hard-fails on
> the first detached volume it hits and poisons the whole sweep, so only
> reliably-attached volumes carry its group label. See `longhorn_restore.md`
> for the detached-volume / migration-orphan gotcha.

**Recurring-job labels live on the Volume CR, not the PV.** Longhorn's
job selection matches `recurring-job-group.longhorn.io/<group>` labels
on the *Volume* custom resource. A label on the PV does nothing —
labels don't propagate PV → Volume CR.

**`default` is what actually protects almost everything.** Longhorn
auto-applies the `default` recurring-job group to any Volume CR that
carries no explicit recurring-job labels at all, and every job above
lists `default` in its `groups`. In practice this means most volumes
in this cluster get daily snapshots + weekly backups + monthly
backups + weekly trim without any per-volume labeling. The named groups
(`daily-snapshot`, `weekly-snapshot`, `weekly-backup`, `monthly-backup`)
exist so that a volume whose CR *does* carry one of those labels
(typically after a manual restore that copied PV labels onto the new
Volume CR) still gets picked up by a real job instead of silently
falling out of `default` — check for exactly this after any manual
Volume CR recreation.

**Detached volumes are still covered.** `allowRecurringJobWhileVolumeDetached:
true` is set in the Longhorn HelmRelease `defaultSettings`. A detached
or scale-to-zero volume gets auto-attached, the recurring job runs,
then it detaches again. Don't design around the old "detached volumes
never get backed up" limitation — that gap was closed cluster-wide.
One side effect: if a workload starts while its volume is mid-job, it
waits for the auto-attach/detach cycle to finish — only relevant to a
volume that was already detached when the job fired.

To check a specific volume's actual last-backup timestamp:

```bash
kubectl -n longhorn-system get volumes.longhorn.io <volume-name> \
  -o jsonpath='{.status.lastBackupAt}{"\n"}'
```

Or via Prometheus — `LonghornVolumeBackupStale` (in
`kubernetes/apps/longhorn-system/longhorn/app/prometheus-rule.yaml`)
fires when an actively-used volume (PVC exists, a pod referenced it in
the last 7 days) has gone >14 days without a completed backup:

```bash
kubectl -n observability get prometheusrules longhorn-backup-rules -o yaml
```

An orphaned or parked volume (no PVC, or no pod using its PVC recently)
is deliberately excluded from that alert — a frozen volume's last
backup stays a valid recovery point no matter how old it gets.

### Instance-manager CPU reservation (`guaranteed-instance-manager-cpu`)

Set in `kubernetes/apps/longhorn-system/longhorn/app/helmrelease.yaml`
(`defaultSettings.guaranteedInstanceManagerCPU`, per-data-engine JSON:
`{"v1":"5","v2":"12"}`). It is the percent of node allocatable CPU
requested by **each** instance-manager pod; it is a request, not a limit.

**Changing it does not restart anything on merge.** It is a Longhorn
Danger Zone setting: the Setting CR shows `status.applied: false` until
every v1 engine in the cluster is stopped (all volumes detached), then
longhorn-manager deletes every instance-manager pod at once and recreates
them with the new request. A node-level `instanceManagerCPURequest`
overrides it (master1 has one). Apply it only in a full Longhorn
maintenance window (scale down all Longhorn consumers, including the
Home Assistant RWX share-managers), or let it ride the next engine-image /
instance-manager upgrade, where the new instance-manager pod picks it up.

```sh
# Value + applied state
kubectl -n longhorn-system get settings.longhorn.io guaranteed-instance-manager-cpu \
  -o jsonpath='{.value}{"  applied="}{.status.applied}{"\n"}'
# Per-node request actually on the pods
kubectl -n longhorn-system get pods -l longhorn.io/component=instance-manager \
  -o custom-columns=NODE:.spec.nodeName,CPU:.spec.containers[0].resources.requests.cpu
```

### After an engine upgrade: retire the old instance managers

A Longhorn bump that ships a new engine image is not done when every
engine reports the new image. A live engine upgrade swaps the binary, but
the engine **process** stays in the old instance manager until its volume
detaches. The old instance manager survives indefinitely, and its PDB can
block a node drain. After every upgrade, check that no instance manager on an
old image still hosts engines:

```sh
# Instance managers by image, with their engine count (expect one image)
kubectl -n longhorn-system get instancemanagers.longhorn.io -o json \
  | jq -r '.items[] | "\(.spec.nodeID) \(.spec.image) engines=\(.status.instanceEngines|length)"'
# Which volumes' engines live in a given instance manager
kubectl -n longhorn-system get engines.longhorn.io -o json \
  | jq -r '.items[] | select(.status.instanceManagerName=="<im-name>") | .spec.volumeName'
```

To move a volume, restart its workload so the volume detaches and
reattaches into the current instance manager. A rollout restart is not
enough if the new pod comes back on the **same node**, which always happens
for a node-pinned workload (e.g. `zwave-js-ui` and its USB stick). The
VolumeAttachment is per node, so the volume never detaches. Instead, scale
the workload to 0, wait for
`kubectl -n longhorn-system get volumes.longhorn.io <vol> -o jsonpath='{.status.state}'`
to read `detached`, then scale it back. Once the old instance manager hosts
nothing, Longhorn removes it within seconds.

### When a node dies — `node-down-pod-deletion-policy`

Set in `kubernetes/apps/longhorn-system/longhorn/app/helmrelease.yaml`
(`defaultSettings.nodeDownPodDeletionPolicy:
delete-both-statefulset-and-deployment-pod`). The Longhorn default is
`do-nothing`.

**What happens when a node goes down.** Kubernetes taints the node
(`not-ready` / `unreachable`) and, after the default 300 s toleration,
marks its pods for deletion. A pod on a dead node can never finish
terminating, because its kubelet is gone. Before this setting a
StatefulSet pod stayed `Terminating` forever (a Deployment's replacement
sat in `ContainerCreating`), and the RWO Longhorn volume stayed attached
to the dead node (`Multi-Attach` / stuck attach), so the app was down
until a human ran `kubectl delete pod --force`. Now Longhorn force-deletes
those already-terminating StatefulSet and Deployment pods itself. The
volume detaches and reattaches on a healthy node, and the app comes back
roughly 5 to 6 minutes after the node dies, without intervention.

**What it does not do.**

- It changes nothing on a healthy node. It acts only on pods that
  Kubernetes has already marked for deletion on a node whose Ready
  condition is false or unknown. A planned drain on a healthy node is
  unaffected (that path is `node-drain-policy`, below).
- It is a hot setting: applying it restarts no pod and touches no mount.
- RWX volumes (the Home Assistant ones) are served by a Longhorn
  `share-manager` pod that Longhorn recovers itself; the policy only
  affects the consuming workload pods.
- CNPG clusters are not involved: their PGData is on `ceph-block`, not
  Longhorn.

Companion settings, unchanged (live values at time of writing):

| Setting | Value | Interaction |
|---|---|---|
| `node-drain-policy` | `block-if-contains-last-replica` | Governs planned drains only; this policy governs unplanned node loss. |
| `auto-delete-pod-when-volume-detached-unexpectedly` | `true` | Restarts a pod whose volume detached while the node is healthy; complementary, not overlapping. |
| `replica-replenishment-wait-interval` | `600` | After 10 min with a replica missing, Longhorn rebuilds it elsewhere. Pod recovery (about 5 min) comes first and runs on the surviving replicas (2 replicas default, 3 for irreplaceable volumes). |

**Residual risk: a partition can lose writes.** The setting cannot tell a
dead node from a network-partitioned one (kubelet unreachable, host still
running). On a partition the old container keeps running after its pod
object is force-deleted, and it keeps writing through the replica on its
own node (`defaultDataLocality: best-effort` makes a local replica the
normal case). The replacement pod starts on the other replicas. When the
partition heals, Longhorn keeps the new side, and writes the old pod
acknowledged during the partition are lost. Upstream tracks this as
[longhorn/longhorn#11271](https://github.com/longhorn/longhorn/issues/11271).
With `do-nothing` the same partition is an outage with no data loss; with
this setting it is a recovery that can drop the partition-window writes.
On a node that is really dead, the setting is a pure win.

The force-delete removes the **whole pod**, not just its Longhorn volume.
Pods that also mount other storage:

- **Ceph RBD (RWO):** ceph-csi refuses to map an image that still has a
  watcher, so the replacement should hang in `ContainerCreating` until the
  old node is fenced, rather than write alongside it (not exercised here).
- **NFS:** no guard. On a partition, the old and new pods both write to the
  same export until the old node is fenced.
- **hostPath:** the replacement lands on another node and does not see the
  old node's data.

Pods with several Longhorn volumes recover more slowly: Longhorn deletes
one VolumeAttachment per pass
([longhorn/longhorn#14858](https://github.com/longhorn/longhorn/issues/14858)).

**Check the setting and apply state:**

```sh
kubectl -n longhorn-system get settings.longhorn.io node-down-pod-deletion-policy \
  -o jsonpath='{.value}{"  applied="}{.status.applied}{"\n"}'
```

**Opt out.** Set `nodeDownPodDeletionPolicy: do-nothing` in the HelmRelease
(or `delete-deployment-pod`, which keeps StatefulSets fenced) and merge.
Flux updates the ConfigMap and longhorn-manager syncs the Setting CR.
**Do not just delete the key:** longhorn-manager skips settings absent from
the ConfigMap, so the live Setting would stay at the old value. The
ConfigMap wins over the UI: longhorn-manager re-applies the ConfigMap value
whenever the live value differs, so a UI edit does not stick.

### Capacity

```bash
kubectl get nodes.longhorn.io -n longhorn-system -o yaml | \
  yq '.items[] | .metadata.name + ": " + (.status.diskStatus | to_entries[] | .value.storageAvailable | tostring)'
```

Or use the Longhorn UI (`longhorn.${SECRET_DOMAIN}`) → Node page, which
renders per-node/per-disk usage directly.
`storageMinimalAvailablePercentage: 10` is the cluster-wide floor —
Longhorn stops scheduling new replicas to a disk below that threshold.

## Garage (S3)

Deployment: `kubernetes/apps/storage/garage/`, namespace `storage`,
Deployment `garage` (one replica, `Recreate`). Exposed at
`s3.${SECRET_DOMAIN}` externally and
`garage.storage.svc.cluster.local:3900` (S3 API) /
`:3903` (admin API) in-cluster. Substrate:

- **Object data:** NFS on brain (`/mnt/kubernetes/garage/data`), a static
  PV/PVC pair in `kubernetes/apps/storage/garage/app/nfs-pvc.yaml`.
- **Metadata (LMDB):** the ceph-block RWO PVC `garage-meta-ceph`
  (`meta-pvc.yaml`), with `metadata_fsync = true`. LMDB must not run on
  NFS, so it moved off brain on 2026-12-21.
- **Metadata snapshots** (every 6h, last two kept): NFS on brain,
  `/mnt/kubernetes/garage/meta/snapshots`, mounted at `/meta-snapshots`.
  The root of that volume still holds the pre-migration metadata.

This cluster runs Garage as a **single-node deployment**
(`replication_factor = 1` in `resources/configuration.toml`) — layout
health checks below are simple accordingly; there's no multi-node
quorum to reason about.

### Health and layout checks

```bash
# Pod health
kubectl -n storage get pods -l app.kubernetes.io/name=garage

# Garage's own status — node health, layout, capacity as Garage sees it
kubectl -n storage exec deploy/garage -c app -- /garage status

# Bucket listing
kubectl -n storage exec deploy/garage -c app -- /garage bucket list

# Per-bucket size/object count
kubectl -n storage exec deploy/garage -c app -- /garage bucket info <bucket-name>

# Cluster layout (node roles, assigned capacity)
kubectl -n storage exec deploy/garage -c app -- /garage layout show
```

Prometheus scrapes Garage's own metrics from the admin port (3903,
`/metrics`) every minute through a ServiceMonitor in the HelmRelease. The
endpoint needs the metrics token from `garage-secret` and answers 403
without it. Useful series: `cluster_healthy`, `cluster_connected_nodes`,
`block_resync_queue_length`, `block_resync_errored_blocks` and
`garage_local_disk_avail` (per volume, `data` and `metadata`), plus
`api_s3_request_counter` by endpoint. Example query:
`garage_local_disk_avail{volume="data"}`.

`garage repair --yes scrub` is available for metadata corruption
symptoms (`lmdb error: MDB_CORRUPTED` in logs) — that's DR territory,
covered in [`garage_restore.md`](garage_restore.md).

### Capacity — two different numbers, don't confuse them

**Garage's own capacity setting** (what `garage layout show` reports,
configured per-node in Garage's layout) is separate from **the
underlying NFS filesystem capacity** on brain
(`/mnt/mass_storage`, RAID6). Garage can report headroom against its
configured layout capacity while the underlying brain filesystem is
actually tight, or vice versa. Check both before approving growth:

```bash
# Garage's view
kubectl -n storage exec deploy/garage -c app -- /garage layout show

# The actual filesystem underneath
ssh brain 'df -h /mnt/mass_storage'
```

### Known consumers

Per the CiliumNetworkPolicy in
`kubernetes/apps/storage/garage/app/helmrelease.yaml`, in-cluster S3
clients reaching Garage directly (no envoy hop) are namespace-scoped:
`databases` (CNPG Barman ObjectStores — 20+ clusters), `media`
(offsite-backup rclone CronJob), and `collab` (offsite-backup rclone
CronJob). External S3 traffic comes in via the internal Envoy gateway
at `s3.${SECRET_DOMAIN}`.

## PVC troubleshooting

### Pending PVC

```bash
kubectl -n <ns> describe pvc <pvc-name>
```

Check the events at the bottom. Common causes:

- **No matching StorageClass** — `storageClassName` in the PVC spec
  doesn't exist. `kubectl get storageclass` to confirm the real name
  (`ceph-block`, `ceph-filesystem`, `ceph-bucket`, or an app-specific
  Longhorn/NFS class declared per-app).
- **Ceph pool capacity exhausted** — the CSI provisioner will report
  this in events; cross-check with `ceph df` above.
- **Provisioner pod stuck** — check the relevant CSI provisioner
  Deployment is `Running`
  (`kubectl -n rook-ceph get pods -l app=csi-rbdplugin-provisioner`
  for `ceph-block`; `kubectl -n longhorn-system get pods -l
  app=longhorn-manager` for Longhorn).
- **Static PV/PVC name/namespace mismatch** — for NFS or other
  statically-provisioned PVs (Garage's substrate, per-app Longhorn
  PVs), the PVC's `volumeName` must exactly match an existing,
  unbound PV. `kubectl get pv <name> -o yaml` to check
  `spec.claimRef`.

### Pod stuck mounting a PVC

```bash
kubectl -n <ns> describe pod <pod> | grep -A5 -E 'FailedMount|FailedAttachVolume'
```

- **Multi-attach error** (`Volume is already exclusively attached to
  one node`) — a RWO PVC's previous pod didn't detach cleanly. Confirm
  the old pod is actually gone (`kubectl get pods -A -o wide | grep
  <pvc-name>`), then let the CSI driver's attach/detach cycle finish;
  forcing it early risks a dirty volume.
- **Node affinity mismatch** — for a statically-bound PV with
  `nodeAffinity` (some NFS PVs pin a node), a pod scheduled elsewhere
  can't mount it. Check `spec.nodeAffinity` on the PV against the
  pod's actual node.
- **Ceph RBD ghost-stuck PG** — if the mount hangs specifically with
  `rpc error: code = Aborted ... an operation with the given Volume ID
  ... already exists`, that's the known failure mode in
  [`failure_mode_runbooks.md`](failure_mode_runbooks.md) → "Stuck CSI
  RBD unmap." Don't improvise past that; the runbook has the
  confirm-then-recover sequence.

### Changing an immutable PVC field

`storageClassName`, `accessModes`, and `resources.requests.storage`
(downward) are immutable once a PVC is bound. Editing them in place —
even via a Flux-managed manifest change — doesn't recreate the PVC;
Flux does a server-side **patch** on the same-named object, which
Kubernetes rejects, and the failure **blocks the entire Kustomization**
containing that PVC (every other object in it stops applying too,
`ReconciliationFailed`, `last_applied_revision` pinned to the old
commit).

The fix is a **new PVC with a distinct name**, not an in-place edit:

1. Add the new PVC (new storage class / access mode / size) under a
   **different `metadata.name`**.
2. Repoint the consumer's `persistence.<x>.existingClaim` (or
   `volumeName`, for static PVs) to the new name.
3. Remove the old PVC/PV from Git — Flux prunes it once nothing
   references it.
4. If the old PV's reclaim policy is `Retain`, its backing data is
   orphaned, not deleted — reclaim manually once you've confirmed the
   new claim is serving correctly.

Growing a PVC's size **upward** on the same storage class doesn't hit
this — `resources.requests.storage` can increase in place (`ceph-block`
and `ceph-filesystem` both have `allowVolumeExpansion: true`); only
storage-class/access-mode changes, or a size *decrease*, need the
distinct-name migration above.

## Capacity checks before approving growth

Before approving any PVC creation or volume-size increase, confirm
free capacity in the target backend is comfortably above the request:

| Backend | Check |
|---|---|
| `ceph-block` / `ceph-filesystem` / `ceph-bucket` | `ceph df` via a mon pod (see above) |
| Longhorn | Node page in the UI, or the `diskStatus` query above |
| Garage | `garage layout show` **and** `ssh brain 'df -h /mnt/mass_storage'` — both numbers, not just one |
| Direct NFS (beast/brain) | `ssh <host> 'df -h /mnt/mass_storage'` |

## See also

- [`rook_ceph_dr.md`](rook_ceph_dr.md), [`longhorn_restore.md`](longhorn_restore.md),
  [`garage_restore.md`](garage_restore.md) — restore procedures for
  each backend
- [`failure_mode_runbooks.md`](failure_mode_runbooks.md) — named,
  recurring failure modes including the stuck-CSI-RBD-unmap runbook
- [`debugging.md`](debugging.md) — general cluster-wide triage
  (events, logs, Flux state) this page doesn't repeat
- `.agents/instructions/storage-class.instructions.md` — which
  storage class to pick for a new workload
